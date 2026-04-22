"""A real collector process crash must not turn acceptance into success."""

import asyncio
import json
import os
import secrets
import sys
from pathlib import Path

import httpx
import pytest
from test_command_link import FrameProxy
from test_commands import IDENTITY, ORIGIN, TOKEN, request

from aegis_ground.api import create_app
from aegis_ground.commands import CommandStore
from aegis_ground.protocol import Protocol
from aegis_ground.storage import Database

ROOT = Path(__file__).resolve().parents[2]


def test_killed_collector_recovers_unknown_command_without_automatic_reissue(
    isolated_database, monkeypatch
):
    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    if not binary:
        pytest.skip("Set Linux simulator binary for process-crash verification")
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from check_pipeline import free_port, stop

    async def scenario():
        observer = Database(isolated_database)
        protocol = Protocol(ROOT / "protocols/schemas")
        store = CommandStore(observer, protocol)
        secret = secrets.token_hex(32)
        collector_port = free_port()
        proxy = FrameProxy(collector_port)
        proxy.drop = "applied"
        port = await proxy.start()
        env = dict(
            os.environ,
            AEGIS_DATABASE_URL=isolated_database.render_as_string(hide_password=False),
            AEGIS_SPACECRAFT_TOKEN=secret,
            AEGIS_ENABLE_COMMANDS="1",
            AEGIS_COMMAND_TOKEN=TOKEN,
            AEGIS_TELEMETRY_PORT=str(collector_port),
            AEGIS_API_PORT=str(free_port()),
        )
        children, readers = [], []
        ready = asyncio.Event()

        async def spawn(*args):
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=ROOT,
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            children.append(process)

            async def drain():
                async for line in process.stderr:
                    if len(line) > 4096:
                        raise RuntimeError("diagnostic_bound")
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("event") == "collector_ready":
                        ready.set()

            readers.append(asyncio.create_task(drain()))
            return process

        async def wait(getter, condition):
            async with asyncio.timeout(20):
                while True:
                    row = await getter()
                    if condition(row):
                        return row
                    await asyncio.sleep(0.025)

        try:
            collector = await spawn(sys.executable, "-m", "aegis_ground", "--collect")
            await asyncio.wait_for(ready.wait(), 30)
            await spawn(
                binary,
                "--stream",
                "--port",
                str(port),
                "--samples",
                "0",
                "--telemetry-hz",
                "10",
                "--enable-commands",
            )
            first = await wait(
                lambda: observer.latest(IDENTITY), lambda row: row is not None
            )
            boot = str(first["boot_id"])
            app = create_app(
                isolated_database.render_as_string(hide_password=False),
                command_token=TOKEN,
                operator_origin=None,
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app),
                    base_url=ORIGIN,
                    headers={"X-AEGIS-Command-Token": TOKEN},
                ) as client,
            ):
                body = await request(observer, boot, "set_mode", {"mode": "safe"})
                response = await client.post(
                    f"/api/v1/spacecraft/{IDENTITY}/commands", json=body
                )
                assert response.status_code == 201
                accepted = await wait(
                    lambda: store.get(body["command_id"]),
                    lambda row: row["status"] == "accepted",
                )
                collector.kill()
                await collector.wait()  # No graceful task cleanup.
                ready.clear()
                await spawn(sys.executable, "-m", "aegis_ground", "--collect")
                await asyncio.wait_for(ready.wait(), 30)
                unknown = await wait(
                    lambda: store.get(body["command_id"]),
                    lambda row: row["status"] == "unknown",
                )
                assert unknown["reason_code"] == "collector_restarted"
                assert unknown["result"] is None
                assert unknown["attempt_count"] == accepted["attempt_count"]
                await wait(
                    lambda: observer.latest(IDENTITY),
                    lambda row: row is not None and row["payload"]["mode"] == "safe",
                )
                result = (
                    await client.get(f"/api/v1/commands/{body['command_id']}")
                ).json()
                assert result["status"] == "unknown"  # Telemetry alone is not an ACK.
                assert result["target_boot_id"] == boot
        finally:
            for process in reversed(children):
                await stop(process)
            await asyncio.gather(*readers, return_exceptions=True)
            await proxy.close()
            await observer.close()

    asyncio.run(scenario())
