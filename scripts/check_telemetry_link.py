"""Run independent C++ sender/Python collector processes and compare actual model readings."""

import argparse
import asyncio
import json
import os
import secrets
import socket
import sys
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


async def check(binary: Path) -> None:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    token = secrets.token_hex(32)
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("AEGIS_")
    }
    environment.update(AEGIS_SPACECRAFT_TOKEN=token, AEGIS_TELEMETRY_PORT=str(port))
    collector = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "aegis_ground",
        "--collect",
        cwd=ROOT,
        env=environment,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    events: deque[dict] = deque(maxlen=2000)
    ready = asyncio.Event()
    complete = asyncio.Event()

    async def read_events() -> None:
        assert collector.stderr is not None
        async for line in collector.stderr:
            if len(line) > 4096 or token.encode() in line:
                raise RuntimeError("unsafe_collector_diagnostic")
            event = json.loads(line)
            events.append(event)
            if event["event"] == "collector_ready":
                ready.set()
            if sum(item["event"] == "telemetry_received" for item in events) >= 20:
                complete.set()

    reader = asyncio.create_task(read_events())
    client = None
    try:
        await asyncio.wait_for(ready.wait(), 10)
        client = await asyncio.create_subprocess_exec(
            str(binary),
            "--stream",
            "--port",
            str(port),
            "--samples",
            "20",
            "--telemetry-hz",
            "10",
            cwd=ROOT,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(client.communicate(), 20)
        if client.returncode or stdout or token.encode() in stderr:
            raise RuntimeError("sender_failed")
        await asyncio.wait_for(complete.wait(), 5)
        baseline = await asyncio.create_subprocess_exec(
            str(binary),
            "--simulate",
            "--steps",
            "20",
            "--telemetry-hz",
            "10",
            cwd=ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        raw, _ = await asyncio.wait_for(baseline.communicate(), 5)
        expected = [json.loads(line) for line in raw.splitlines()]
        received = [item for item in events if item["event"] == "telemetry_received"]
        if len(received) != 20:
            raise RuntimeError("unexpected_received_count")
        for actual, reference in zip(received, expected, strict=True):
            for field in ("telemetry_sequence", "battery_percent", "temperature_c"):
                if actual[field] != reference[field]:
                    raise RuntimeError("received_state_did_not_match_simulator")
        print(
            "Independent-process telemetry link passed: 20 validated model snapshots, exact replay comparison"
        )
    finally:
        if client is not None and client.returncode is None:
            client.kill()
            await client.wait()
        if collector.returncode is None:
            collector.terminate()
            try:
                await asyncio.wait_for(collector.wait(), 3)
            except TimeoutError:
                collector.kill()
                await collector.wait()
        await asyncio.gather(reader, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(check(args.binary.resolve(strict=True)))


if __name__ == "__main__":
    main()
