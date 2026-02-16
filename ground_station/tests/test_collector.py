import asyncio
import copy
import json
import struct
import uuid
from pathlib import Path

import pytest

from aegis_ground.collector import Collector, MemorySink
from aegis_ground.protocol import Protocol, frame, read_frame

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = json.loads((ROOT / "protocols/fixtures/valid-messages.json").read_text())
TOKEN = EXAMPLES[0]["payload"]["token"]
IDENTITY = "AEGIS-SAT-001"


@pytest.fixture(scope="module")
def protocol():
    return Protocol(ROOT / "protocols/schemas")


def message(kind, sequence, boot, telemetry_sequence=None):
    index = {"hello": 0, "telemetry": 2, "heartbeat": 3}[kind]
    value = copy.deepcopy(EXAMPLES[index])
    value["boot_id"] = boot
    value["sequence"] = sequence
    if telemetry_sequence is not None:
        value["payload"]["telemetry_sequence"] = telemetry_sequence
        value["payload"]["simulation_time_us"] = telemetry_sequence * 1_000_000
    return value


async def wait_for(predicate, seconds=2):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


async def connect(protocol, port, boot, sequence=1):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(frame(protocol.encode(message("hello", sequence, boot))))
    await writer.drain()
    ack = protocol.decode(
        await read_frame(reader, asyncio.get_running_loop().time() + 1)
    )
    assert ack["message_type"] == "hello_ack"
    assert ack["payload"]["spacecraft_boot_id"] == boot
    return reader, writer


def test_partial_combined_duplicate_and_distinct_gap_counters(protocol):
    async def scenario():
        sink = MemorySink()
        collector = Collector(protocol, {IDENTITY: TOKEN}, sink)
        port = await collector.start(port=0)
        try:
            boot = str(uuid.uuid4())
            _, writer = await connect(protocol, port, boot)
            first = frame(protocol.encode(message("telemetry", 2, boot, 1)))
            for byte in first:
                writer.write(bytes([byte]))
                await writer.drain()
            heartbeat = message("heartbeat", 3, boot)
            third = message("telemetry", 4, boot, 3)
            writer.write(
                frame(protocol.encode(heartbeat)) + frame(protocol.encode(third))
            )
            writer.write(frame(protocol.encode(third)))
            duplicate_payload = message("telemetry", 5, boot, 3)
            writer.write(frame(protocol.encode(duplicate_payload)))
            await writer.drain()
            await wait_for(lambda: collector.metrics["telemetry_duplicates"] == 1)
            assert sink.total == 2
            assert collector.metrics["telemetry_gaps"] == 1
            assert collector.metrics["wire_gaps"] == 0
            assert collector.metrics["wire_duplicates"] == 1
            assert collector.metrics["heartbeats_received"] == 1
            writer.close()
            await writer.wait_closed()
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_failed_handshake_does_not_hide_durable_checkpoint_on_retry(protocol):
    class RecoveringSink(MemorySink):
        failures = 1

        async def begin_stream(self, identity, boot):
            if self.failures:
                self.failures -= 1
                raise OSError("temporary_database_disconnect")
            return 20, 10, 10_000_000

    async def scenario():
        sink = RecoveringSink()
        collector = Collector(protocol, {IDENTITY: TOKEN}, sink)
        port = await collector.start(port=0)
        boot = str(uuid.uuid4())
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(frame(protocol.encode(message("hello", 21, boot))))
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 1) == b""
            writer.close()
            await writer.wait_closed()
            assert not collector.histories[IDENTITY]
            _, writer = await connect(protocol, port, boot, 22)
            writer.write(frame(protocol.encode(message("telemetry", 23, boot, 11))))
            await writer.drain()
            await wait_for(lambda: sink.total == 1)
            assert collector.metrics["telemetry_gaps"] == 0
            assert collector.metrics["wire_gaps"] == 1
            writer.close()
            await writer.wait_closed()
        finally:
            await collector.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure",
    [
        "length",
        "json",
        "version",
        "token",
        "changed_identity",
        "out_of_order",
        "conflict",
    ],
)
def test_bad_clients_cannot_crash_collector(protocol, failure):
    async def scenario():
        collector = Collector(protocol, {IDENTITY: TOKEN})
        port = await collector.start(port=0)
        try:
            boot = str(uuid.uuid4())
            if failure in ("length", "json", "version", "token"):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                if failure == "length":
                    writer.write(struct.pack("!I", 16385))
                elif failure == "json":
                    writer.write(frame(b"not json"))
                else:
                    bad = message("hello", 1, boot)
                    if failure == "version":
                        bad["protocol_version"] = 99
                    else:
                        bad["payload"]["token"] = "x" * 32
                    writer.write(frame(json.dumps(bad).encode()))
            else:
                reader, writer = await connect(protocol, port, boot)
                if failure == "changed_identity":
                    bad = message("heartbeat", 2, str(uuid.uuid4()))
                    writer.write(frame(protocol.encode(bad)))
                else:
                    first = message("telemetry", 3, boot, 1)
                    writer.write(frame(protocol.encode(first)))
                    bad = message("heartbeat", 2, boot)
                    if failure == "conflict":
                        bad = copy.deepcopy(first)
                        bad["payload"]["battery_percent"] = 50
                    writer.write(frame(protocol.encode(bad)))
            await writer.drain()
            await wait_for(lambda: collector.metrics["protocol_rejections"] >= 1)
            async with asyncio.timeout(1):
                while await reader.read(4096):
                    pass
            writer.close()
            await writer.wait_closed()
            # A valid new connection still succeeds after each rejected input.
            _, valid = await connect(protocol, port, str(uuid.uuid4()))
            valid.close()
            await valid.wait_closed()
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_reconnect_preserves_boot_counters_and_restart_creates_new_stream(protocol):
    async def scenario():
        sink = MemorySink()
        collector = Collector(protocol, {IDENTITY: TOKEN}, sink)
        port = await collector.start(port=0)
        try:
            first_boot = str(uuid.uuid4())
            _, writer = await connect(protocol, port, first_boot)
            writer.write(frame(protocol.encode(message("telemetry", 2, first_boot, 1))))
            await writer.drain()
            await wait_for(lambda: sink.total == 1)
            writer.close()
            await writer.wait_closed()
            await wait_for(lambda: IDENTITY not in collector.active)
            _, writer = await connect(protocol, port, first_boot, sequence=3)
            writer.write(frame(protocol.encode(message("telemetry", 4, first_boot, 2))))
            await writer.drain()
            await wait_for(lambda: sink.total == 2)
            assert collector.metrics["simulator_restarts"] == 0
            writer.close()
            await writer.wait_closed()
            await wait_for(lambda: IDENTITY not in collector.active)
            new_boot = str(uuid.uuid4())
            _, writer = await connect(protocol, port, new_boot)
            writer.write(frame(protocol.encode(message("telemetry", 2, new_boot, 1))))
            await writer.drain()
            await wait_for(lambda: sink.total == 3)
            assert collector.metrics["simulator_restarts"] == 1
            assert collector.metrics["telemetry_gaps"] == 0
            writer.close()
            await writer.wait_closed()
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_heartbeat_keeps_peer_alive_but_silent_and_partial_clients_expire(protocol):
    async def scenario():
        collector = Collector(
            protocol, {IDENTITY: TOKEN}, timeout=0.15, heartbeat_interval=0.03
        )
        port = await collector.start(port=0)
        try:
            boot = str(uuid.uuid4())
            reader, writer = await connect(protocol, port, boot)
            for sequence in range(2, 8):
                writer.write(
                    frame(protocol.encode(message("heartbeat", sequence, boot)))
                )
                await writer.drain()
                await asyncio.sleep(0.04)
            assert collector.metrics["stale_connections"] == 0
            assert collector.metrics["heartbeats_sent"] > 0
            assert (
                protocol.decode(
                    await read_frame(reader, asyncio.get_running_loop().time() + 1)
                )["source"]
                == "ground"
            )
            await wait_for(lambda: collector.metrics["stale_connections"] == 1)
            writer.close()
            await writer.wait_closed()
            _, partial = await asyncio.open_connection("127.0.0.1", port)
            partial.write(b"\x00\x00")
            await partial.drain()
            await wait_for(lambda: collector.metrics["stale_connections"] == 2)
            partial.close()
            await partial.wait_closed()
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_limits_and_logs_do_not_retain_tokens(protocol):
    async def scenario():
        events = []
        collector = Collector(
            protocol, {IDENTITY: TOKEN}, connection_limit=1, emit=events.append
        )
        port = await collector.start(port=0)
        try:
            _, writer = await connect(protocol, port, str(uuid.uuid4()))
            reader2, writer2 = await asyncio.open_connection("127.0.0.1", port)
            async with asyncio.timeout(1):
                assert await reader2.read() == b""
            assert collector.metrics["connection_limit_rejections"] == 1
            writer2.close()
            await writer2.wait_closed()
            writer.close()
            await writer.wait_closed()
            assert TOKEN not in json.dumps(events)
            assert len(collector._writers) <= 1
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_failed_sink_is_bounded_and_does_not_claim_saved_data(protocol):
    class FailedSink(MemorySink):
        async def save(self, _):
            raise OSError("synthetic storage failure")

    async def scenario():
        collector = Collector(protocol, {IDENTITY: TOKEN}, FailedSink())
        port = await collector.start(port=0)
        try:
            boot = str(uuid.uuid4())
            _, writer = await connect(protocol, port, boot)
            writer.write(frame(protocol.encode(message("telemetry", 2, boot, 1))))
            await writer.drain()
            await wait_for(lambda: collector.metrics["storage_failures"] == 1)
            assert collector.metrics["samples_saved"] == 0
            assert collector.metrics["telemetry_storage_failures"] == 1
            assert collector.metrics["connection_storage_rejections"] == 1
            assert collector.metrics["protocol_rejections"] == 0
            writer.close()
            await writer.wait_closed()
        finally:
            await collector.close()

    asyncio.run(scenario())
