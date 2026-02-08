"""Real Linux C++ sender against the Python collector, including injected outages."""

import asyncio
import json
import os
import secrets
import socket
from pathlib import Path

import pytest

from aegis_ground.collector import Collector, MemorySink
from aegis_ground.protocol import Protocol

ROOT = Path(__file__).resolve().parents[2]
BINARY = os.environ.get("AEGIS_SIMULATOR_BINARY")
pytestmark = pytest.mark.skipif(
    not BINARY, reason="Set AEGIS_SIMULATOR_BINARY for Linux live networking"
)


async def launch(port, token, *, samples=20, capacity=256):
    return await asyncio.create_subprocess_exec(
        BINARY,
        "--stream",
        "--port",
        str(port),
        "--samples",
        str(samples),
        "--telemetry-hz",
        "10",
        "--queue-capacity",
        str(capacity),
        cwd=ROOT,
        env=dict(os.environ, AEGIS_SPACECRAFT_TOKEN=token),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def finish(process):
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
        assert process.returncode == 0
        assert stdout == b""
        events = [json.loads(line) for line in stderr.splitlines()]
        return events[-1]
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def wait_for(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


def test_cpp_model_telemetry_continuously_reaches_collector():
    async def scenario():
        token = secrets.token_hex(32)
        sink = MemorySink()
        collector = Collector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": token}, sink
        )
        port = await collector.start(port=0)
        try:
            process = await launch(port, token)
            result = await finish(process)
            await wait_for(lambda: sink.total == 20)
            assert result["generated"] == 20
            assert result["frames_sent"] == 20
            assert result["dropped_telemetry"] == 0
            assert collector.metrics["telemetry_gaps"] == 0
            assert [
                msg["payload"]["telemetry_sequence"] for msg in sink.messages
            ] == list(range(1, 21))
            assert (
                sink.messages[0]["payload"]["battery_percent"]
                != sink.messages[-1]["payload"]["battery_percent"]
            )
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_cpp_reconnects_after_unexpected_disconnect_with_same_boot():
    async def scenario():
        token = secrets.token_hex(32)
        sink = MemorySink()
        collector = Collector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": token}, sink
        )
        port = await collector.start(port=0)
        try:
            process = await launch(port, token, samples=30)
            await wait_for(lambda: sink.total >= 5)
            await collector.disconnect_all()
            result = await finish(process)
            await wait_for(
                lambda: sink.messages[-1]["payload"]["telemetry_sequence"] == 30
            )
            assert result["reconnects"] >= 1
            assert collector.metrics["handshakes"] >= 2
            assert len({value["boot_id"] for value in sink.messages}) == 1
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_delayed_listener_overflow_is_bounded_and_physics_stays_deterministic():
    async def scenario():
        reservation = socket.socket()
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
        token = secrets.token_hex(32)
        sink = MemorySink()
        collector = Collector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": token}, sink
        )
        process = await launch(port, token, samples=20, capacity=2)
        try:
            await asyncio.sleep(0.85)
            reservation.close()
            await collector.start(port=port)
            result = await finish(process)
            await wait_for(
                lambda: sink.messages
                and sink.messages[-1]["payload"]["telemetry_sequence"] == 20
            )
            assert result["generated"] == 20
            assert result["dropped_telemetry"] > 0
            assert collector.metrics["telemetry_gaps"] > 0
            baseline = await asyncio.create_subprocess_exec(
                BINARY,
                "--simulate",
                "--steps",
                "20",
                "--telemetry-hz",
                "10",
                cwd=ROOT,
                stdout=asyncio.subprocess.PIPE,
            )
            output, _ = await asyncio.wait_for(baseline.communicate(), 5)
            expected = [json.loads(line) for line in output.splitlines()]
            for message in sink.messages:
                payload = message["payload"]
                reference = expected[payload["telemetry_sequence"] - 1]
                del reference["spacecraft_id"]
                assert payload == reference
        finally:
            reservation.close()
            if process.returncode is None:
                process.kill()
                await process.wait()
            await collector.close()

    asyncio.run(scenario())


def test_cpp_detects_silent_ground_peer_and_recovers():
    class OnceSilentCollector(Collector):
        calls = 0

        async def _heartbeats(self, identity, stream, writer):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(60)
            else:
                await super()._heartbeats(identity, stream, writer)

    async def scenario():
        token = secrets.token_hex(32)
        sink = MemorySink()
        collector = OnceSilentCollector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": token}, sink
        )
        port = await collector.start(port=0)
        try:
            process = await launch(port, token, samples=70)
            result = await finish(process)
            await wait_for(
                lambda: sink.messages[-1]["payload"]["telemetry_sequence"] == 70
            )
            assert result["reconnects"] >= 1
            assert collector.calls >= 2
        finally:
            await collector.close()

    asyncio.run(scenario())


def test_restarting_cpp_process_changes_boot_and_restarts_telemetry_counter():
    async def scenario():
        token = secrets.token_hex(32)
        sink = MemorySink()
        collector = Collector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": token}, sink
        )
        port = await collector.start(port=0)
        try:
            first = await finish(await launch(port, token, samples=5))
            await wait_for(lambda: sink.total == 5 and not collector.active)
            second = await finish(await launch(port, token, samples=5))
            await wait_for(lambda: sink.total == 10)
            assert first["boot_id"] != second["boot_id"]
            assert collector.metrics["simulator_restarts"] == 1
            assert [
                item["payload"]["telemetry_sequence"] for item in sink.messages
            ] == [1, 2, 3, 4, 5] * 2
        finally:
            await collector.close()

    asyncio.run(scenario())
