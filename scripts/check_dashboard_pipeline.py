"""Actual C++/collector/API/React/Chrome demonstration in a disposable database."""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine

from aegis_ground.runtime import environment
from aegis_ground.storage import database_url, migrate
from check_pipeline import ROOT, free_port, stop


async def run(
    binary: Path,
    env_file: Path,
    output: Path,
    node: str,
) -> None:
    values = environment(env_file)
    source = database_url(values["AEGIS_DATABASE_URL"])
    name = "aegis_test_" + uuid.uuid4().hex
    target = source.set(database=name)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    output.mkdir(parents=True, exist_ok=True)
    port, api_port = free_port(), free_port()
    while port == api_port:
        api_port = free_port()
    base = f"http://127.0.0.1:{api_port}"
    operator = secrets.token_urlsafe(32)
    spacecraft_token = secrets.token_urlsafe(32)
    env = dict(
        os.environ,
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_SPACECRAFT_TOKEN=spacecraft_token,
        AEGIS_COMMAND_TOKEN=operator,
        AEGIS_ENABLE_COMMANDS="1",
        AEGIS_TELEMETRY_PORT=str(port),
        AEGIS_API_PORT=str(api_port),
    )
    children, drains, diagnostics = [], [], []
    browser_ready, normal_verified = asyncio.Event(), asyncio.Event()
    created = False
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)

        async def spawn(*args, native=False, browser=False):
            process_env = env
            if native or browser:
                process_env = {
                    key: value
                    for key, value in env.items()
                    if not key.startswith("AEGIS_")
                    or (native and key == "AEGIS_SPACECRAFT_TOKEN")
                }
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=ROOT,
                env=process_env,
                stdout=asyncio.subprocess.PIPE
                if browser
                else asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            children.append(process)

            async def drain(stream, is_browser=False):
                async for line in stream:
                    if len(line) > 16384:
                        raise RuntimeError("diagnostic_bound_exceeded")
                    try:
                        event = json.loads(line)
                    except ValueError:
                        if is_browser and len(diagnostics) < 20:
                            diagnostics.append(line.decode(errors="replace")[:1000])
                        continue
                    if event.get("stage") == "browser_ready":
                        browser_ready.set()
                    if event.get("stage") == "normal_verified":
                        normal_verified.set()
                    if len(diagnostics) < 100 and (
                        is_browser
                        or event.get("event")
                        in ("collector_stopped", "stream_complete")
                    ):
                        diagnostics.append(event)

            drains.append(asyncio.create_task(drain(process.stderr, browser)))
            if browser:
                drains.append(asyncio.create_task(drain(process.stdout, True)))
            return process

        await spawn(sys.executable, "-m", "aegis_ground", "--collect")
        await spawn(
            sys.executable,
            "-m",
            "aegis_ground",
            "--api",
            "--test-read-api",
            "--dashboard-dir",
            "dashboard/dist",
        )
        async with httpx.AsyncClient(
            base_url=base, timeout=5, trust_env=False
        ) as client:
            async with asyncio.timeout(30):
                while True:
                    try:
                        if (
                            await client.get("/api/v1/health/ready")
                        ).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.2)
            script = str(ROOT / "dashboard/browser/real.mjs")
            destination = str(output.resolve())
            if node.endswith(".exe") and sys.platform != "win32":
                script = subprocess.check_output(
                    ["wslpath", "-w", script], text=True
                ).strip()
                destination = subprocess.check_output(
                    ["wslpath", "-w", destination], text=True
                ).strip()
            browser = await spawn(node, script, base, destination, browser=True)
            await asyncio.wait_for(browser_ready.wait(), 30)
            normal = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--telemetry-hz",
                "5",
                "--enable-commands",
                native=True,
            )

            async def submit(lifetime=10):
                reading = (
                    await client.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")
                ).json()
                response = await client.post(
                    "/api/v1/spacecraft/AEGIS-SAT-001/commands",
                    headers={"X-AEGIS-Command-Token": operator},
                    json={
                        "command_id": str(uuid.uuid4()),
                        "target_boot_id": reading["boot_id"],
                        "name": "request_status",
                        "arguments": {},
                        "expires_at": (datetime.now(UTC) + timedelta(seconds=lifetime))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    },
                )
                response.raise_for_status()
                return response.json()

            async with asyncio.timeout(20):
                while (
                    await client.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")
                ).status_code != 200:
                    await asyncio.sleep(0.1)
            await submit()
            await asyncio.wait_for(normal_verified.wait(), 25)
            await stop(normal)
            faulted = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--enable-commands",
                "--config",
                "simulator/scenarios/recovery.conf",
                "--faults",
                "simulator/scenarios/recovery.faults",
                native=True,
            )

            async def uncertain_command():
                async with asyncio.timeout(25):
                    while True:
                        response = await client.get(
                            "/api/v1/spacecraft/AEGIS-SAT-001/latest"
                        )
                        if (
                            response.status_code == 200
                            and 8_500_000
                            <= response.json()["simulation_time_us"]
                            < 16_000_000
                        ):
                            return await submit(3)
                        await asyncio.sleep(0.5)

            uncertainty = asyncio.create_task(uncertain_command())
            try:
                async with asyncio.timeout(100):
                    await browser.wait()
                command = await uncertainty
                if browser.returncode:
                    raise RuntimeError(
                        "Browser verification failed; inspect ignored diagnostics"
                    )
                final = await client.get(
                    f"/api/v1/command-activity/{command['command_id']}"
                )
                assert final.json()["status"] == "unknown"
                await stop(faulted)
            finally:
                uncertainty.cancel()
                await asyncio.gather(uncertainty, return_exceptions=True)
    finally:
        for process in reversed(children):
            await stop(process)
        await asyncio.gather(*drains, return_exceptions=True)
        (output / "process-report.json").write_text(json.dumps(diagnostics, indent=2))
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()
    print("Real React/C++/collector/API/PostgreSQL browser demonstration passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, default=Path("outputs/phase7-browser"))
    parser.add_argument(
        "--node", default=shutil.which("node") or "/tmp/aegis-node/bin/node"
    )
    args = parser.parse_args()
    asyncio.run(
        run(
            args.binary.resolve(strict=True),
            args.env_file,
            args.output,
            args.node,
        )
    )


if __name__ == "__main__":
    main()
