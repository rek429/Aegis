"""Bounded loopback collector with explicitly enabled durable command dispatch."""

import asyncio
import hmac
import ipaddress
import re
import socket
import time
import uuid
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from typing import Protocol as TypingProtocol

from aegis_ground.commands import CommandStore
from aegis_ground.protocol import (
    MAX_PAYLOAD,
    Checkpoint,
    Message,
    Protocol,
    ProtocolError,
    canonical_digest,
    read_frame,
    write_frame,
)
from aegis_ground.storage import save_timing
from aegis_ground.timing import CLOCK_NAME, elapsed_time


class Sink(TypingProtocol):
    async def begin_stream(self, identity: str, boot_id: str) -> Checkpoint | None: ...
    async def save(self, message: Message) -> bool: ...
    async def touch(
        self, identity: str, boot_id: str, collector_boot: str, connected: bool
    ) -> None: ...


class MemorySink:
    def __init__(self, capacity: int = 128) -> None:
        if not 1 <= capacity <= 256:
            raise ValueError("invalid_memory_capacity")
        self.messages: deque[Message] = deque(maxlen=capacity)
        self.total = 0

    async def save(self, message: Message) -> bool:
        self.messages.append(message)
        self.total += 1
        return True

    async def begin_stream(self, identity: str, boot_id: str) -> Checkpoint | None:
        return None

    async def touch(
        self, identity: str, boot_id: str, collector_boot: str, connected: bool
    ) -> None:
        return None


@dataclass
class StreamState:
    last_wire: int = 0
    last_telemetry: int = 0
    last_simulation_us: int = 0
    wire_hashes: OrderedDict[int, str] = field(default_factory=OrderedDict)
    telemetry_hashes: OrderedDict[int, str] = field(default_factory=OrderedDict)

    @staticmethod
    def remember(cache: OrderedDict[int, str], sequence: int, digest: str) -> None:
        cache[sequence] = digest
        if len(cache) > 256:
            cache.popitem(last=False)

    def wire(self, message: Message, metrics: Counter[str]) -> bool:
        sequence: int = message["sequence"]
        digest = canonical_digest(message)
        if sequence in self.wire_hashes:
            if self.wire_hashes[sequence] != digest:
                raise ProtocolError("conflicting_duplicate")
            metrics["wire_duplicates"] += 1
            return False
        if sequence <= self.last_wire:
            metrics["out_of_order"] += 1
            raise ProtocolError("out_of_order")
        metrics["wire_gaps"] += sequence - self.last_wire - 1
        self.last_wire = sequence
        self.remember(self.wire_hashes, sequence, digest)
        return True

    def telemetry(self, payload: Message, metrics: Counter[str]) -> bool:
        sequence: int = payload["telemetry_sequence"]
        digest = canonical_digest(payload)
        if sequence in self.telemetry_hashes:
            if self.telemetry_hashes[sequence] != digest:
                raise ProtocolError("conflicting_telemetry")
            metrics["telemetry_duplicates"] += 1
            return False
        if (
            sequence <= self.last_telemetry
            or payload["simulation_time_us"] <= self.last_simulation_us
        ):
            metrics["out_of_order"] += 1
            raise ProtocolError("out_of_order")
        metrics["telemetry_gaps"] += sequence - self.last_telemetry - 1
        self.last_telemetry = sequence
        self.last_simulation_us = payload["simulation_time_us"]
        self.remember(self.telemetry_hashes, sequence, digest)
        return True


class Collector:
    def __init__(
        self,
        protocol: Protocol,
        tokens: Mapping[str, str],
        sink: Sink | None = None,
        *,
        timeout: float = 5.0,
        heartbeat_interval: float = 1.0,
        connection_limit: int = 16,
        emit: Callable[[Message], None] | None = None,
        command_store: CommandStore | None = None,
        health_store: Any = None,
        authenticator: Callable[[str, str], Awaitable[tuple[bool, bool] | None]]
        | None = None,
    ) -> None:
        if not 1 <= len(tokens) <= 16 or not 1 <= connection_limit <= 16:
            raise ValueError("invalid_collector_limits")
        if not 0.01 <= heartbeat_interval < timeout <= 5:
            raise ValueError("invalid_deadlines")
        for identity, token in tokens.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", identity) or not re.fullmatch(
                r"[A-Za-z0-9_-]{32,128}", token
            ):
                raise ValueError("invalid_provisioned_identity")
        self.protocol = protocol
        self.tokens = dict(tokens)
        self.sink: Sink = sink if sink is not None else MemorySink()
        self.timeout = timeout
        self.heartbeat_interval = heartbeat_interval
        self.connection_limit = connection_limit
        self.emit = emit
        self.command_store = command_store
        self.health_store = health_store
        self.authenticator = authenticator
        self._health_task: asyncio.Task[None] | None = None
        self._maintenance_task: asyncio.Task[None] | None = None
        self.boot_id = str(uuid.uuid4())
        self.metrics: Counter[str] = Counter()
        self.histories: dict[str, OrderedDict[str, StreamState]] = {
            key: OrderedDict() for key in tokens
        }
        self.active: dict[str, asyncio.StreamWriter] = {}
        self._writers: set[asyncio.StreamWriter] = set()
        self._write_locks: dict[asyncio.StreamWriter, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._dispatch_tasks: set[asyncio.Task[None]] = set()
        self._closing = False
        self._out_sequences: Counter[str] = Counter()
        self.server: asyncio.Server | None = None

    def event(self, name: str, **values: Any) -> None:
        if self.emit is not None:
            try:
                self.emit({"event": name, **values})
            except Exception:
                self.metrics["diagnostic_drops"] += 1

    async def start(self, host: str = "127.0.0.1", port: int = 9100) -> int:
        self._closing = False
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError("collector_requires_loopback")
        self.server = await asyncio.start_server(
            self._accept, host, port, limit=MAX_PAYLOAD + 4, backlog=16
        )
        actual_port = int(self.server.sockets[0].getsockname()[1])
        self.event("collector_ready", host=host, port=actual_port, boot_id=self.boot_id)
        if self.command_store is not None:
            self._maintenance_task = asyncio.create_task(self._maintain_commands())
        if self.health_store is not None:
            self._health_task = asyncio.create_task(self._maintain_health())
        return actual_port

    async def _maintain_health(self) -> None:
        while True:
            try:
                await self.health_store.maintain(list(self.histories))
            except Exception:
                self.metrics["health_maintenance_failures"] += 1
                self.event("health_storage_unavailable")
            await asyncio.sleep(0.5)

    async def _maintain_commands(self) -> None:
        assert self.command_store is not None
        while True:
            try:
                await self.command_store.maintain(self.boot_id)
            except Exception:
                self.metrics["command_maintenance_failures"] += 1
                self.event("command_storage_unavailable")
            await asyncio.sleep(0.5)

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self._closing or len(self._writers) >= self.connection_limit:
            self.metrics["connection_limit_rejections"] += 1
            writer.close()
            return
        self._writers.add(writer)
        self._write_locks[writer] = asyncio.Lock()
        transport_socket = writer.get_extra_info("socket")
        if transport_socket is not None:
            transport_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32_768)
        task = asyncio.create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _envelope(self, identity: str, kind: str, payload: Message) -> bytes:
        self._out_sequences[identity] += 1
        return self.protocol.encode(
            {
                "protocol_version": 1,
                "message_type": kind,
                "spacecraft_id": identity,
                "source": "ground",
                "boot_id": self.boot_id,
                "sequence": self._out_sequences[identity],
                "sent_at": datetime.now(UTC)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z"),
                "payload": payload,
            }
        )

    async def _heartbeats(
        self,
        identity: str,
        stream: StreamState,
        writer: asyncio.StreamWriter,
    ) -> None:
        write_lock = self._write_locks[writer]
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                async with write_lock:
                    raw = self._envelope(
                        identity,
                        "heartbeat",
                        {
                            "last_telemetry_sequence": stream.last_telemetry,
                            "dropped_telemetry": 0,
                        },
                    )
                    await write_frame(
                        writer, raw, asyncio.get_running_loop().time() + self.timeout
                    )
                self.metrics["heartbeats_sent"] += 1
        except (ConnectionError, TimeoutError):
            writer.close()

    async def _dispatch(
        self,
        identity: str,
        boot: str,
        writer: asyncio.StreamWriter,
        write_lock: asyncio.Lock,
    ) -> None:
        assert self.command_store is not None
        try:
            while not self._closing:
                async with asyncio.timeout(self.timeout):
                    attempt = await self.command_store.claim(
                        identity, boot, self.boot_id
                    )
                    if attempt is not None and not self._closing:
                        async with write_lock:
                            if await self.command_store.authorized(
                                attempt["attempt_id"], identity, boot, self.boot_id
                            ):
                                if self._closing:
                                    return
                                raw = self._envelope(
                                    identity, "command", attempt["payload"]
                                )
                                sequence = self._out_sequences[identity]
                                await write_frame(
                                    writer,
                                    raw,
                                    asyncio.get_running_loop().time() + self.timeout,
                                )
                                self.event(
                                    "command_wire_written",
                                    spacecraft_id=identity,
                                    command_id=attempt["payload"]["command_id"],
                                    monotonic_seconds=asyncio.get_running_loop().time(),
                                    raw_monotonic_seconds=elapsed_time(),
                                    measurement_clock=CLOCK_NAME,
                                )
                            else:
                                continue
                        await self.command_store.written(
                            attempt["attempt_id"], sequence
                        )
                        self.metrics["command_attempts_written"] += 1
                await asyncio.sleep(0.1)
        except Exception:
            self.metrics["command_dispatch_failures"] += 1
            self.event("command_dispatch_interrupted", spacecraft_id=identity)
            writer.close()

    async def _touch(self, identity: str, boot: str) -> None:
        try:
            async with asyncio.timeout(self.timeout):
                await self.sink.touch(identity, boot, self.boot_id, True)
        except Exception as exc:
            self.metrics["storage_failures"] += 1
            raise ProtocolError("storage_unavailable") from exc

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        identity: str | None = None
        heartbeat_task: asyncio.Task[None] | None = None
        dispatcher_task: asyncio.Task[None] | None = None
        write_lock = self._write_locks[writer]
        incoming_telemetry = False
        loop = asyncio.get_running_loop()
        last_valid = loop.time()
        try:
            hello = self.protocol.decode(
                await read_frame(reader, last_valid + self.timeout)
            )
            if hello["message_type"] != "hello":
                raise ProtocolError("invalid_handshake")
            identity = hello["spacecraft_id"]
            assert identity is not None
            expected = self.tokens.get(identity)
            decision = None
            if self.authenticator is not None:
                async with asyncio.timeout(self.timeout):
                    decision = await self.authenticator(
                        identity, hello["payload"]["token"]
                    )
            authenticated, commands_allowed = (
                decision
                if decision is not None
                else (
                    expected is not None
                    and hmac.compare_digest(expected, hello["payload"]["token"]),
                    True,
                )
            )
            if not authenticated:
                raise ProtocolError("unauthorized")
            if identity in self.active:
                raise ProtocolError("busy")
            if identity not in self.histories and len(self.histories) >= 16:
                raise ProtocolError("identity_limit")
            history = self.histories.setdefault(identity, OrderedDict())
            boot = hello["boot_id"]
            if history and boot in history and boot != next(reversed(history)):
                raise ProtocolError("retired_boot")
            try:
                async with asyncio.timeout(self.timeout):
                    checkpoint = await self.sink.begin_stream(identity, boot)
            except ProtocolError:
                raise
            except Exception as exc:
                self.metrics["storage_failures"] += 1
                raise ProtocolError("storage_unavailable") from exc
            # Failed storage handshakes must not create empty cached streams or
            # evict valid history. Merge durable evidence on every reconnect;
            # process-local accepted-but-uncommitted high-water marks stay valid.
            if boot not in history:
                if history:
                    self.metrics["simulator_restarts"] += 1
                if len(history) == 4:
                    history.popitem(last=False)
                history[boot] = StreamState()
            history.move_to_end(boot)
            stream = history[boot]
            if checkpoint is not None:
                stream.last_wire = max(stream.last_wire, checkpoint[0])
                if checkpoint[1] > stream.last_telemetry:
                    stream.last_telemetry, stream.last_simulation_us = checkpoint[1:]
            if not stream.wire(hello, self.metrics):
                raise ProtocolError("duplicate_handshake")
            self.active[identity] = writer
            await self._touch(identity, boot)
            command_capable = (
                self.command_store is not None
                and commands_allowed
                and "commands-v1" in hello["payload"]["capabilities"]
            )
            capabilities = ["telemetry-v1", "heartbeat-v1"]
            if command_capable:
                capabilities.append("commands-v1")
            await write_frame(
                writer,
                self._envelope(
                    identity,
                    "hello_ack",
                    {
                        "accepted": True,
                        "spacecraft_boot_id": boot,
                        "capabilities": capabilities,
                    },
                ),
                loop.time() + self.timeout,
            )
            self.metrics["handshakes"] += 1
            last_valid = loop.time()
            self.event("handshake_accepted", spacecraft_id=identity, boot_id=boot)
            heartbeat_task = asyncio.create_task(
                self._heartbeats(identity, stream, writer)
            )
            if command_capable:
                dispatcher_task = asyncio.create_task(
                    self._dispatch(identity, boot, writer, write_lock)
                )
                self._dispatch_tasks.add(dispatcher_task)
                dispatcher_task.add_done_callback(self._dispatch_tasks.discard)
            while True:
                incoming_telemetry = False
                raw = await read_frame(reader, last_valid + self.timeout)
                frame_received_adjusted = loop.time()
                frame_received = elapsed_time()
                message = self.protocol.decode(raw)
                incoming_telemetry = message["message_type"] == "telemetry"
                if incoming_telemetry:
                    self.metrics["telemetry_frames_received"] += 1
                if (
                    message["spacecraft_id"] != identity
                    or message["boot_id"] != boot
                    or message["source"] != "spacecraft"
                ):
                    raise ProtocolError("identity_changed")
                allowed = (
                    ("telemetry", "heartbeat", "command_ack")
                    if command_capable
                    else ("telemetry", "heartbeat")
                )
                if message["message_type"] not in allowed:
                    raise ProtocolError("unexpected_message")
                if not stream.wire(message, self.metrics):
                    continue
                last_valid = loop.time()
                if message["message_type"] == "command_ack":
                    self.event(
                        "command_wire_ack",
                        spacecraft_id=identity,
                        command_id=message["payload"]["command_id"],
                        status=message["payload"]["status"],
                        monotonic_seconds=frame_received_adjusted,
                        raw_monotonic_seconds=frame_received,
                        measurement_clock=CLOCK_NAME,
                    )
                    assert self.command_store is not None
                    try:
                        async with asyncio.timeout(self.timeout):
                            known = await self.command_store.acknowledge(
                                identity, boot, message
                            )
                    except ProtocolError:
                        raise
                    except Exception as exc:
                        self.metrics["storage_failures"] += 1
                        raise ProtocolError("storage_unavailable") from exc
                    self.metrics[
                        "command_acks" if known else "unsolicited_command_acks"
                    ] += 1
                    await self._touch(identity, boot)
                    continue
                if message["message_type"] == "heartbeat":
                    self.metrics["heartbeats_received"] += 1
                    await self._touch(identity, boot)
                    continue
                if not stream.telemetry(message["payload"], self.metrics):
                    continue
                self.metrics["telemetry_received"] += 1
                receipt = loop.time()
                try:
                    async with asyncio.timeout(self.timeout):
                        inserted = await self.sink.save(message)
                except Exception as exc:
                    self.metrics["storage_failures"] += 1
                    self.metrics["telemetry_storage_failures"] += 1
                    raise ProtocolError("storage_unavailable") from exc
                self.metrics["samples_saved" if inserted else "storage_duplicates"] += 1
                self.event(
                    "telemetry_received",
                    spacecraft_id=identity,
                    boot_id=boot,
                    telemetry_sequence=message["payload"]["telemetry_sequence"],
                    battery_percent=message["payload"]["battery_percent"],
                    temperature_c=message["payload"]["temperature_c"],
                    receipt_to_sink_seconds=loop.time() - receipt,
                    frame_to_commit_seconds=elapsed_time() - frame_received,
                    measurement_clock=CLOCK_NAME,
                    envelope_to_commit_seconds=time.time()
                    - datetime.fromisoformat(
                        message["sent_at"].replace("Z", "+00:00")
                    ).timestamp(),
                    save_transaction=save_timing.get(),
                )
        except ProtocolError as exc:
            if str(exc) == "storage_unavailable":
                self.metrics["connection_storage_rejections"] += 1
            else:
                self.metrics["protocol_rejections"] += 1
                if incoming_telemetry:
                    self.metrics["telemetry_protocol_rejections"] += 1
            self.event("connection_rejected", reason=str(exc))
        except TimeoutError:
            self.metrics["stale_connections"] += 1
            self.event("connection_stale", spacecraft_id=identity)
        except (asyncio.IncompleteReadError, ConnectionError):
            self.metrics["disconnects"] += 1
            self.event("connection_closed", spacecraft_id=identity)
        except Exception:
            self.metrics["internal_errors"] += 1
            self.event("connection_rejected", reason="collector_internal_failure")
        finally:
            if dispatcher_task is not None:
                dispatcher_task.cancel()
                await asyncio.gather(dispatcher_task, return_exceptions=True)
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            if identity is not None and self.active.get(identity) is writer:
                writer.close()
                try:
                    async with asyncio.timeout(self.timeout):
                        await self.sink.touch(identity, boot, self.boot_id, False)
                except Exception:
                    self.metrics["connection_state_write_failures"] += 1
                del self.active[identity]
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (ConnectionError, TimeoutError):
                pass
            self._writers.discard(writer)
            self._write_locks.pop(writer, None)

    async def disconnect_all(self) -> None:
        for writer in list(self._writers):
            writer.close()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        # Quiesce producers before awaiting transaction/maintenance cleanup.
        # Client rollback can delay its finally block, so cancel child dispatchers
        # directly rather than letting them retry while cleanup is pending.
        self._closing = True
        if self.server is not None:
            self.server.close()
        # Newer asyncio servers wait for client transports too. Close/cancel
        # clients before awaiting the listening server's complete shutdown.
        for writer in list(self._writers):
            writer.close()
        tasks = set(self._tasks) | self._dispatch_tasks
        for background in (self._health_task, self._maintenance_task):
            if background is not None:
                tasks.add(background)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.server is not None:
            await self.server.wait_closed()
