"""Real HTTPS/session/React/command/C++ acceptance using an owned test database."""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine, func, select

from aegis_ground.runtime import environment
from aegis_ground.security import SecurityStore
from aegis_ground.security_schema import audit_events
from aegis_ground.storage import Database, commands, database_url, migrate, telemetry
from check_pipeline import ROOT, free_port, stop


async def run(binary: Path, env_file: Path, output: Path, node: str) -> None:
    source = database_url(environment(env_file)["AEGIS_DATABASE_URL"])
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
    while api_port == port:
        api_port = free_port()
    base = f"https://127.0.0.1:{api_port}"
    capability, spacecraft_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    passwords = {
        role: secrets.token_urlsafe(24)
        for role in ("administrator", "observer", "operator")
    }
    env = dict(
        os.environ,
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_COMMAND_TOKEN=capability,
        AEGIS_SPACECRAFT_TOKEN=spacecraft_token,
        AEGIS_ENABLE_COMMANDS="1",
        AEGIS_API_PORT=str(api_port),
        AEGIS_TELEMETRY_PORT=str(port),
    )
    children, drains, diagnostics = [], [], []
    operator_ready = asyncio.Event()
    created = False
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)
        database = Database(target)
        try:
            store = SecurityStore(database)
            await store.create_account(
                "administrator",
                passwords["administrator"],
                "administrator",
                bootstrap=True,
            )
            raw, _ = await store.login(
                "administrator", passwords["administrator"], None
            )
            for role in ("observer", "operator"):
                await store.create_account(role, passwords[role], role, raw=raw)
            await store.logout(raw)
        finally:
            await database.close()

        with tempfile.TemporaryDirectory(prefix="aegis-tls-") as folder:
            cert, key = Path(folder) / "cert.pem", Path(folder) / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=DNS:localhost,IP:127.0.0.1",
                ],
                check=True,
                capture_output=True,
                timeout=15,
            )
            key.chmod(0o600)

            async def spawn(*args, native=False, browser=False):
                process_env = (
                    env
                    if not (native or browser)
                    else {
                        key: value
                        for key, value in env.items()
                        if not key.startswith("AEGIS_")
                        or (native and key == "AEGIS_SPACECRAFT_TOKEN")
                    }
                )
                process = await asyncio.create_subprocess_exec(
                    *args,
                    cwd=ROOT,
                    env=process_env,
                    stdin=asyncio.subprocess.PIPE
                    if browser
                    else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE
                    if browser
                    else asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                children.append(process)

                async def drain(stream, browser_output=False):
                    async for line in stream:
                        if len(line) > 16384:
                            raise RuntimeError("diagnostic_bound_exceeded")
                        if browser_output:
                            try:
                                if (
                                    json.loads(line).get("stage")
                                    == "operator_ready_for_restart"
                                ):
                                    operator_ready.set()
                            except (ValueError, AttributeError):
                                pass
                        if browser_output and len(diagnostics) >= 100:
                            diagnostics.pop(0)
                        if len(diagnostics) < (100 if browser_output else 60):
                            diagnostics.append(line.decode(errors="replace")[:1000])

                drains.append(asyncio.create_task(drain(process.stderr, browser)))
                if browser:
                    drains.append(asyncio.create_task(drain(process.stdout, True)))
                return process

            await spawn(sys.executable, "-m", "aegis_ground", "--collect")
            api_arguments = (
                sys.executable,
                "-m",
                "aegis_ground",
                "--api",
                "--tls-cert",
                str(cert),
                "--tls-key",
                str(key),
                "--dashboard-dir",
                "dashboard/dist",
            )
            api = await spawn(*api_arguments)
            simulator = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--telemetry-hz",
                "5",
                "--enable-commands",
                native=True,
            )
            async with httpx.AsyncClient(
                base_url=base, verify=False, trust_env=False, timeout=5
            ) as client:
                async with asyncio.timeout(20):
                    while True:
                        try:
                            if (
                                await client.get("/api/v1/auth/session")
                            ).status_code == 401:
                                break
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.2)
                browser = await spawn(
                    node,
                    str(ROOT / "dashboard/browser/security.mjs"),
                    base,
                    str(output.resolve()),
                    browser=True,
                )
                browser.stdin.write(json.dumps(passwords).encode())
                await browser.stdin.drain()
                browser.stdin.close()

                async def restart_api():
                    await asyncio.wait_for(operator_ready.wait(), 30)
                    await stop(api)
                    await asyncio.sleep(0.6)
                    return await spawn(*api_arguments)

                restarting = asyncio.create_task(restart_api())
                try:
                    async with asyncio.timeout(100):
                        await browser.wait()
                        restarted = await restarting
                        assert restarted.pid != api.pid
                finally:
                    if not restarting.done():
                        restarting.cancel()
                    await asyncio.gather(restarting, return_exceptions=True)
                if browser.returncode != 0:
                    raise RuntimeError(
                        "security_browser_failed; inspect ignored diagnostics"
                    )
                database = Database(target)
                try:
                    async with database.engine.connect() as connection:
                        before = await connection.scalar(
                            select(func.count()).select_from(telemetry)
                        )
                    await asyncio.sleep(1.5)
                    async with database.engine.connect() as connection:
                        after = await connection.scalar(
                            select(func.count()).select_from(telemetry)
                        )
                        states = list(
                            (
                                await connection.execute(select(commands.c.status))
                            ).scalars()
                        )
                        events = list(
                            (
                                await connection.execute(select(audit_events.c.event))
                            ).scalars()
                        )
                    assert (
                        after > before
                        and states.count("applied") >= 5
                        and "rejected" in states
                    )
                    assert (
                        "command_submitted" in events
                        and "logout" in events
                        and "request_rejected" in events
                    )
                    (output / "pipeline-report.json").write_text(
                        json.dumps(
                            {
                                "accepted": True,
                                "telemetry_before": before,
                                "telemetry_after_logout": after,
                                "states": states,
                                "audit_events": len(events),
                                "transport": "local_https",
                                "ingestion_independent": True,
                                "api_restarted_with_live_session": True,
                            },
                            indent=2,
                        )
                    )
                finally:
                    await database.close()
            await stop(simulator)
    finally:
        for child in reversed(children):
            await stop(child)
        await asyncio.gather(*drains, return_exceptions=True)
        report = json.dumps(diagnostics, indent=2)
        disclosed = any(
            value in report
            for value in [capability, spacecraft_token, *passwords.values()]
        )
        for value in (capability, spacecraft_token, *passwords.values()):
            report = report.replace(value, "[redacted]")
        (output / "process-report.json").write_text(report)
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()
        assert not disclosed, "sensitive_diagnostic_disclosure"
    print("Real HTTPS operator/React/C++ security pipeline passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, default=Path("outputs/phase8-browser"))
    parser.add_argument(
        "--node", default=shutil.which("node") or "/tmp/aegis-node/bin/node"
    )
    args = parser.parse_args()
    asyncio.run(
        run(args.binary.resolve(strict=True), args.env_file, args.output, args.node)
    )


if __name__ == "__main__":
    main()
