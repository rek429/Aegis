"""Verify C++ -> TCP -> collector -> disposable PostgreSQL -> independent HTTP API."""

import argparse
import asyncio
import json
import os
import socket
import sys
import uuid
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine

from aegis_ground.runtime import environment
from aegis_ground.storage import database_url, migrate

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return int(reservation.getsockname()[1])


async def stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            process.kill()
            await process.wait()


async def run(binary: Path, env_file: Path | None) -> None:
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
    processes: list[asyncio.subprocess.Process] = []
    readers: list[asyncio.Task[None]] = []
    observed: list[dict] = []
    telemetry_port, api_port = free_port(), free_port()
    while api_port == telemetry_port:
        api_port = free_port()
    child_env = dict(os.environ, **values)
    child_env.update(
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_TELEMETRY_PORT=str(telemetry_port),
        AEGIS_API_PORT=str(api_port),
    )
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        migrate(target)
        ready = asyncio.Event()

        async def drain(
            process: asyncio.subprocess.Process, collect: bool = False
        ) -> None:
            assert process.stderr is not None
            async for line in process.stderr:
                if len(line) > 4096:
                    raise RuntimeError("oversized_process_diagnostic")
                if collect:
                    event = json.loads(line)
                    if event["event"] == "collector_ready":
                        ready.set()
                    if event["event"] == "telemetry_received" and len(observed) < 100:
                        observed.append(event)

        async def spawn(
            *args: str, collect: bool = False
        ) -> asyncio.subprocess.Process:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=ROOT,
                env=child_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            processes.append(process)
            readers.append(asyncio.create_task(drain(process, collect)))
            return process

        await spawn(sys.executable, "-m", "aegis_ground", "--collect", collect=True)
        await asyncio.wait_for(ready.wait(), 10)
        api = await spawn(
            sys.executable, "-m", "aegis_ground", "--api", "--test-read-api"
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{api_port}", timeout=2, trust_env=False
        ) as http:

            async def wait_ready() -> None:
                async with asyncio.timeout(10):
                    while True:
                        try:
                            if (
                                await http.get("/api/v1/health/ready")
                            ).status_code == 200:
                                return
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.05)

            await wait_ready()
            sender = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(telemetry_port),
                "--samples",
                "20",
                "--telemetry-hz",
                "10",
            )
            await asyncio.wait_for(sender.wait(), 20)
            if sender.returncode:
                raise RuntimeError("sender_failed")
            async with asyncio.timeout(10):
                while True:
                    page = (
                        await http.get(
                            "/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=100"
                        )
                    ).json()
                    if len(page.get("items", [])) == 20:
                        break
                    await asyncio.sleep(0.05)
            rows = page["items"]
            if sorted(row["telemetry_sequence"] for row in rows) != list(range(1, 21)):
                raise RuntimeError("stored_sequence_integrity_failed")
            baseline = await asyncio.create_subprocess_exec(
                str(binary),
                "--simulate",
                "--steps",
                "20",
                "--telemetry-hz",
                "10",
                cwd=ROOT,
                stdout=asyncio.subprocess.PIPE,
            )
            data, _ = await asyncio.wait_for(baseline.communicate(), 5)
            expected = [json.loads(line) for line in data.splitlines()]
            for row in rows:
                reference = expected[row["telemetry_sequence"] - 1]
                del reference["spacecraft_id"]
                if row["payload"] != reference:
                    raise RuntimeError("stored_payload_does_not_match_model")
            await stop(api)
            await spawn(
                sys.executable, "-m", "aegis_ground", "--api", "--test-read-api"
            )
            await wait_ready()
            latest = (await http.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")).json()
            if latest["telemetry_sequence"] != 20:
                raise RuntimeError("api_restart_lost_persistent_state")
            print(
                "Complete pipeline passed: 20 exact model payloads stored once and read through HTTP; API restart preserved state"
            )
    finally:
        for process in reversed(processes):
            await stop(process)
        await asyncio.gather(*readers, return_exceptions=True)
        # Drop only this newly created, random, project-prefixed test database.
        if name.startswith("aegis_test_") and len(name) == 43:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name))
                )
        admin.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.binary.resolve(strict=True), args.env_file))


if __name__ == "__main__":
    main()
