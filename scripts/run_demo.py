"""Run the real two-minute dashboard walkthrough in an owned disposable database."""

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine, select

from aegis_ground.runtime import environment
from aegis_ground.security import SecurityStore
from aegis_ground.storage import (
    Database,
    alerts,
    commands,
    database_url,
    migrate,
    telemetry,
)
from check_pipeline import ROOT, free_port, stop


def source_revision() -> str | None:
    """Read optional checkout metadata without requiring Git for the walkthrough."""
    try:
        if not (ROOT / ".git").exists():
            return None
        result = subprocess.run(
            ["git", "--git-dir", str(ROOT / ".git"), "rev-parse", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None


async def run(args):
    if args.output.exists():
        raise ValueError("choose_a_new_output_directory")
    args.output.mkdir(parents=True)
    source = database_url(environment(args.env_file)["AEGIS_DATABASE_URL"])
    target = source.set(database="aegis_test_" + uuid.uuid4().hex)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    database = Database(target)
    children, drains, diagnostics = [], [], []
    collector_ready, browser_ready = asyncio.Event(), asyncio.Event()
    password, admin_password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    token, capability = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    collector_port, api_port = free_port(), free_port()
    while collector_port == api_port:
        api_port = free_port()
    origin = f"https://127.0.0.1:{api_port}"
    env = dict(
        os.environ,
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_BIND_HOST="127.0.0.1",
        AEGIS_API_PORT=str(api_port),
        AEGIS_TELEMETRY_PORT=str(collector_port),
        AEGIS_ENABLE_COMMANDS="1",
        AEGIS_COMMAND_TOKEN=capability,
        AEGIS_SPACECRAFT_TOKEN=token,
    )
    created = False
    report = {
        "accepted": False,
        "purpose": "walkthrough, not a performance benchmark",
        "source_revision": source_revision(),
    }

    async def spawn(label, *command, browser=False, native=False):
        child_env = (
            env
            if not (browser or native)
            else {
                key: value
                for key, value in env.items()
                if not key.startswith("AEGIS_")
                or (native and key == "AEGIS_SPACECRAFT_TOKEN")
            }
        )
        child = await asyncio.create_subprocess_exec(
            *command,
            cwd=ROOT,
            env=child_env,
            stdin=asyncio.subprocess.PIPE if browser else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if browser else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        children.append(child)

        async def drain(stream):
            async for line in stream:
                if len(line) > 16384:
                    raise RuntimeError("diagnostic_line_bound")
                try:
                    event = json.loads(line)
                except ValueError:
                    diagnostics.append(line.decode(errors="replace")[:1000])
                    diagnostics[:] = diagnostics[-24:]
                    continue
                if event.get("event") == "collector_ready":
                    collector_ready.set()
                if event.get("event") == "demo_ready":
                    browser_ready.set()
                if event.get("event") == "demo_stage":
                    print(json.dumps(event), flush=True)

        drains.append(asyncio.create_task(drain(child.stderr)))
        if browser:
            drains.append(asyncio.create_task(drain(child.stdout)))
        return child

    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target.database))
            )
        created = True
        migrate(target)
        store = SecurityStore(database)
        await store.create_account(
            "demo_admin", admin_password, "administrator", bootstrap=True
        )
        raw, _ = await store.login("demo_admin", admin_password, None)
        await store.create_account("operator", password, "operator", raw=raw)
        await store.logout(raw)
        with tempfile.TemporaryDirectory(prefix="aegis-demo-") as directory:
            cert, key = Path(directory) / "cert.pem", Path(directory) / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=DNS:localhost,IP:127.0.0.1",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                ],
                check=True,
                capture_output=True,
                timeout=20,
            )
            key.chmod(0o600)
            await spawn("collector", sys.executable, "-m", "aegis_ground", "--collect")
            await asyncio.wait_for(collector_ready.wait(), 20)
            await spawn(
                "api",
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
            async with httpx.AsyncClient(
                base_url=origin, verify=False, trust_env=False, timeout=3
            ) as http:
                async with asyncio.timeout(25):
                    while True:
                        try:
                            if (
                                await http.get("/api/v1/auth/session")
                            ).status_code == 401:
                                break
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.2)
            browser = await spawn(
                "browser",
                args.node,
                str(ROOT / "dashboard/browser/demo.mjs"),
                origin,
                str(args.output.resolve()),
                browser=True,
            )
            browser.stdin.write(
                json.dumps(
                    {
                        "username": "operator",
                        "password": password,
                        "record": args.record,
                        "headed": args.headed,
                    }
                ).encode()
            )
            await browser.stdin.drain()
            browser.stdin.close()
            await asyncio.wait_for(browser_ready.wait(), 30)
            await spawn(
                "simulator",
                str(args.binary),
                "--stream",
                "--port",
                str(collector_port),
                "--config",
                "simulator/scenarios/recovery.conf",
                "--faults",
                "simulator/scenarios/demo.faults",
                "--samples",
                "700",
                "--enable-commands",
                native=True,
            )
            await asyncio.wait_for(browser.wait(), 160)
            if browser.returncode:
                raise RuntimeError("browser_walkthrough_failed")
            async with database.engine.connect() as connection:
                readings = (
                    (
                        await connection.execute(
                            select(telemetry).order_by(telemetry.c.telemetry_sequence)
                        )
                    )
                    .mappings()
                    .all()
                )
                outcomes = (await connection.execute(select(commands))).mappings().all()
                faults = (await connection.execute(select(alerts))).mappings().all()
            states = [row["status"] for row in outcomes]
            if (
                len(readings) < 400
                or states.count("applied") != 2
                or "rejected" not in states
                or "unknown" not in states
            ):
                raise RuntimeError("walkthrough_ledger_incomplete")
            if not any(
                row["subsystem"] == "thermal"
                and row["status"] == "resolved"
                and row["recovery"]
                for row in faults
            ):
                raise RuntimeError("physical_recovery_not_verified")
            replay = subprocess.run(
                [
                    str(args.binary),
                    "--simulate",
                    "--config",
                    "simulator/scenarios/recovery.conf",
                    "--faults",
                    "simulator/scenarios/demo.faults",
                    "--steps",
                    "1400",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            reference = {
                row["telemetry_sequence"]: row
                for row in map(json.loads, replay.stdout.splitlines())
            }
            for row in readings:
                expected = dict(reference[row["telemetry_sequence"]])
                expected.pop("spacecraft_id")
                if row["payload"] != expected:
                    raise RuntimeError("model_replay_mismatch")
            report.update(
                accepted=True,
                model_readings_replayed=len(readings),
                command_states=states,
                resolved_thermal_alerts=sum(
                    row["subsystem"] == "thermal" and row["status"] == "resolved"
                    for row in faults
                ),
                video_requested=args.record,
            )
    finally:
        for child in reversed(children):
            await stop(child)
        await asyncio.gather(*drains, return_exceptions=True)
        await database.close()
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(target.database))
                )
        admin.dispose()
        safe = json.dumps(diagnostics)
        for value in (
            password,
            admin_password,
            token,
            capability,
            target.render_as_string(hide_password=False),
        ):
            safe = safe.replace(value, "[redacted]")
        (args.output / "diagnostics.json").write_text(safe)
        report["cleanup_complete"] = all(
            child.returncode is not None for child in children
        )
        (args.output / "report.json").write_text(json.dumps(report, indent=2))
    print(
        "Walkthrough passed; model data, command outcomes and physical recovery verified"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--node", default="node")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()
    args.binary = args.binary.resolve(strict=True)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
