"""Bounded, authenticated loopback telemetry collector; no command execution."""

import asyncio
import hmac
import ipaddress
import re
import socket
import uuid
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from typing import Protocol as TypingProtocol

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
        self.boot_id = str(uuid.uuid4())
        self.metrics: Counter[str] = Counter()
        self.histories: dict[str, OrderedDict[str, StreamState]] = {
            key: OrderedDict() for key in tokens
        }
        self.active: dict[str, asyncio.StreamWriter] = {}
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._out_sequences: Counter[str] = Counter()
        self.server: asyncio.Server | None = None

    def event(self, name: str, **values: Any) -> None:
        if self.emit is not None:
            try:
                self.emit({"event": name, **values})
            except Exception:
                self.metrics["diagnostic_drops"] += 1

    async def start(self, host: str = "127.0.0.1", port: int = 9100) -> int:
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError("collector_requires_loopback")
        self.server = await asyncio.start_server(
            self._accept, host, port, limit=MAX_PAYLOAD + 4, backlog=16
        )
        actual_port = int(self.server.sockets[0].getsockname()[1])
        self.event("collector_ready", host=host, port=actual_port, boot_id=self.boot_id)
        return actual_port

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if len(self._writers) >= self.connection_limit:
            self.metrics["connection_limit_rejections"] += 1
            writer.close()
            return
        self._writers.add(writer)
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
        self, identity: str, stream: StreamState, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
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
            if expected is None or not hmac.compare_digest(
                expected, hello["payload"]["token"]
            ):
                raise ProtocolError("unauthorized")
            if identity in self.active:
                raise ProtocolError("busy")
            history = self.histories[identity]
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
            await write_frame(
                writer,
                self._envelope(
                    identity,
                    "hello_ack",
                    {
                        "accepted": True,
                        "spacecraft_boot_id": boot,
                        "capabilities": ["telemetry-v1", "heartbeat-v1"],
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
            while True:
                incoming_telemetry = False
                message = self.protocol.decode(
                    await read_frame(reader, last_valid + self.timeout)
                )
                incoming_telemetry = message["message_type"] == "telemetry"
                if incoming_telemetry:
                    self.metrics["telemetry_frames_received"] += 1
                if (
                    message["spacecraft_id"] != identity
                    or message["boot_id"] != boot
                    or message["source"] != "spacecraft"
                ):
                    raise ProtocolError("identity_changed")
                if message["message_type"] not in ("telemetry", "heartbeat"):
                    raise ProtocolError("unexpected_message")
                if not stream.wire(message, self.metrics):
                    continue
                last_valid = loop.time()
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

    async def disconnect_all(self) -> None:
        for writer in list(self._writers):
            writer.close()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
