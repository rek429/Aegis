"""Actual secured three-spacecraft fault/restart/outage acceptance; owned resources only."""

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine, func, select, update

from aegis_ground.protocol import Protocol, frame, read_frame
from aegis_ground.runtime import environment
from aegis_ground.security import SecurityStore
from aegis_ground.security_schema import sessions
from aegis_ground.timing import CLOCK_NAME, elapsed_time
from aegis_ground.storage import (
    Database,
    alerts,
    commands,
    database_url,
    migrate,
    telemetry,
)
from check_pipeline import ROOT, free_port, stop
from check_recovery_pipeline import DatabaseProxy
from browser_bridge import start_server, worker_command


async def run(binary, env_file, output, node, host_node=None):
    if output.exists():
        raise ValueError("output_already_exists")
    output.mkdir(parents=True)
    source = database_url(environment(env_file)["AEGIS_DATABASE_URL"])
    name = "aegis_test_" + uuid.uuid4().hex
    target = source.set(database=name)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    database = Database(target)
    sql_proxy = DatabaseProxy(source.host, source.port or 5432)
    collector_port, api_port = free_port(), free_port()
    while collector_port == api_port:
        api_port = free_port()
    transport = DatabaseProxy("127.0.0.1", collector_port)
    identities = [f"AEGIS-SAT-{index:03}" for index in range(1, 4)]
    tokens = {
        identity: secrets.token_urlsafe(32) for identity in [*identities, "AEGIS-PROBE"]
    }
    password, capability = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    origin = f"https://127.0.0.1:{api_port}"
    children, readers, summaries, diagnostics, measurements = [], [], {}, [], {}
    ready, browser_expire = asyncio.Event(), asyncio.Event()
    sim_starts = {}
    created = False
    browser_server = None
    started = elapsed_time()
    report = {
        "accepted": False,
        "revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "started_utc": datetime.now(UTC).isoformat(),
        "dirty_tree": bool(
            subprocess.check_output(["git", "status", "--porcelain"], text=True).strip()
        ),
    }
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)
        store = SecurityStore(database)
        await store.create_account(
            "administrator", password, "administrator", bootstrap=True
        )
        raw, _ = await store.login("administrator", password, None)
        await store.create_account("operator", password, "operator", raw=raw)
        await store.logout(raw)
        sql_port, tcp_port = await sql_proxy.start(), await transport.start()
        env = dict(
            os.environ,
            AEGIS_DATABASE_URL=target.set(port=sql_port).render_as_string(
                hide_password=False
            ),
            AEGIS_SPACECRAFT_TOKEN=tokens[identities[0]],
            AEGIS_ENABLE_COMMANDS="1",
            AEGIS_COMMAND_TOKEN=capability,
            AEGIS_TELEMETRY_PORT=str(collector_port),
            AEGIS_API_PORT=str(api_port),
        )
        with tempfile.TemporaryDirectory(prefix="aegis-failures-") as folder:
            local = Path(folder)
            credentials = local / "credentials.json"
            credentials.write_text(json.dumps(tokens))
            credentials.chmod(0o600)
            cert, key = local / "cert.pem", local / "key.pem"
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
                capture_output=True,
                check=True,
                timeout=15,
            )
            key.chmod(0o600)

            async def spawn(label, *argv, identity=None, browser=False):
                child_env = env
                if identity or browser:
                    child_env = {
                        key: value
                        for key, value in env.items()
                        if not key.startswith("AEGIS_")
                    }
                    if identity:
                        child_env["AEGIS_SPACECRAFT_TOKEN"] = tokens[identity]
                child = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=ROOT,
                    env=child_env,
                    stdin=asyncio.subprocess.PIPE
                    if browser
                    else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE
                    if browser
                    else asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                children.append(child)
                if identity:
                    sim_starts[identity] = elapsed_time()

                async def drain(stream, priority=False):
                    async for line in stream:
                        if len(line) > 16384:
                            raise RuntimeError("diagnostic_bound")
                        try:
                            event = json.loads(line)
                        except ValueError:
                            if priority or len(diagnostics) < 12:
                                diagnostics.append(line.decode(errors="replace")[:1000])
                                diagnostics[:] = diagnostics[-50:]
                            continue
                        if event.get("event") == "collector_ready":
                            ready.set()
                        if event.get("event") in {
                            "stream_complete",
                            "collector_stopped",
                        }:
                            summaries[label] = event
                        if event.get("event") == "expire_browser_session":
                            browser_expire.set()

                readers.append(asyncio.create_task(drain(child.stderr, browser)))
                if browser:
                    readers.append(asyncio.create_task(drain(child.stdout, True)))
                return child

            collector_args = (
                sys.executable,
                "-m",
                "aegis_ground",
                "--collect",
                "--spacecraft-credentials",
                str(credentials),
            )
            api_args = (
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
            collector = await spawn("collector-original", *collector_args)
            await asyncio.wait_for(ready.wait(), 20)
            api = await spawn("api-original", *api_args)
            configs = {}
            for identity in identities:
                config = local / (identity + ".conf")
                config.write_text(
                    (ROOT / "simulator/scenarios/recovery.conf").read_text()
                    + f"\nspacecraft_id={identity}\n"
                )
                configs[identity] = config
            senders = {
                identity: await spawn(
                    identity,
                    str(binary),
                    "--stream",
                    "--port",
                    str(tcp_port),
                    "--config",
                    str(configs[identity]),
                    "--faults",
                    "simulator/scenarios/recovery.faults",
                    "--queue-capacity",
                    "2",
                    "--enable-commands",
                    identity=identity,
                )
                for identity in identities
            }
            scenario_started = elapsed_time()

            async def wait_for(predicate, timeout=15):
                async with asyncio.timeout(timeout):
                    while True:
                        value = await predicate()
                        if value:
                            return value
                        await asyncio.sleep(0.05)

            async def fresh_after(moment):
                rows = [await database.latest(identity) for identity in identities]
                return (
                    rows
                    if all(
                        row
                        and row["simulation_time_us"]
                        >= max(
                            moment - sim_starts[identity],
                            elapsed_time() - sim_starts[identity] - 0.75,
                        )
                        * 1_000_000
                        for identity, row in zip(identities, rows, strict=True)
                    )
                    else None
                )

            async with httpx.AsyncClient(
                base_url=origin,
                verify=False,
                trust_env=False,
                timeout=8,
                headers={"Origin": origin},
            ) as http:

                async def api_ready():
                    try:
                        return (
                            await http.get("/api/v1/health/live")
                        ).status_code == 200
                    except httpx.TransportError:
                        return False

                await wait_for(api_ready)

                async def login():
                    response = await http.post(
                        "/api/v1/auth/login",
                        json={"username": "operator", "password": password},
                    )
                    response.raise_for_status()
                    return response.json()["csrf"]

                csrf = await login()

                async def submit(lifetime=20, value=None):
                    reading = await database.latest(identities[0])
                    payload = value or {
                        "command_id": str(uuid.uuid4()),
                        "target_boot_id": str(reading["boot_id"]),
                        "name": "request_status",
                        "arguments": {},
                        "expires_at": (datetime.now(UTC) + timedelta(seconds=lifetime))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                    response = await http.post(
                        f"/api/v1/operator/spacecraft/{identities[0]}/commands",
                        json=payload,
                        headers={"X-AEGIS-CSRF": csrf},
                    )
                    response.raise_for_status()
                    return payload, response.json()

                async def simulation_at(microseconds):
                    row = await database.latest(identities[0])
                    return (
                        row
                        if row and row["simulation_time_us"] >= microseconds
                        else None
                    )

                await wait_for(lambda: simulation_at(5_200_000))
                tick = elapsed_time()
                _, delayed = await submit()

                async def command_state(identity, status):
                    async with database.engine.connect() as connection:
                        row = (
                            (
                                await connection.execute(
                                    select(commands).where(
                                        commands.c.command_id == uuid.UUID(identity)
                                    )
                                )
                            )
                            .mappings()
                            .one()
                        )
                    return dict(row) if row["status"] == status else None

                await wait_for(lambda: command_state(delayed["command_id"], "applied"))
                measurements["delayed_ack_applied_seconds"] = elapsed_time() - tick
                await wait_for(lambda: simulation_at(8_500_000))
                tick = elapsed_time()
                lost_payload, lost = await submit(3)
                unknown = await wait_for(
                    lambda: command_state(lost["command_id"], "unknown"), 10
                )
                measurements["lost_ack_unknown_seconds"] = elapsed_time() - tick

                async def faults_recovered():
                    async with database.engine.connect() as connection:
                        rows = [
                            dict(row)
                            for row in (
                                await connection.execute(
                                    select(alerts).where(
                                        alerts.c.fault_type == "hot_temperature"
                                    )
                                )
                            ).mappings()
                        ]
                    return (
                        rows
                        if len(rows) == 3
                        and all(row["status"] == "resolved" for row in rows)
                        else None
                    )

                recovered = await wait_for(faults_recovered, 40)
                measurements["all_three_thermal_recoveries_observed_seconds"] = (
                    elapsed_time() - scenario_started
                )
                await wait_for(lambda: simulation_at(40_000_000), 15)
                original_boots = {
                    identity: str((await database.latest(identity))["boot_id"])
                    for identity in identities
                }
                interruption = elapsed_time()
                transport.disconnect()

                async def disconnected():
                    rows = await database.spacecraft()
                    return all(
                        not row["connected"] for row in rows if row["id"] in identities
                    )

                await wait_for(disconnected, 7)
                detected = elapsed_time()
                await asyncio.sleep(1)
                restored = elapsed_time()
                tick = elapsed_time()
                transport.enabled = True
                await wait_for(lambda: fresh_after(restored))
                measurements["tcp_restore_to_all_fresh_seconds"] = elapsed_time() - tick
                measurements["tcp_detected_to_all_fresh_seconds"] = (
                    elapsed_time() - detected
                )
                measurements["tcp_injection_to_detection_seconds"] = (
                    detected - interruption
                )
                tick = elapsed_time()
                crashed_at = elapsed_time()
                collector.kill()
                await collector.wait()
                ready.clear()
                collector = await spawn("collector-restarted", *collector_args)
                await asyncio.wait_for(ready.wait(), 15)
                await wait_for(lambda: fresh_after(crashed_at))
                measurements["collector_crash_to_fresh_seconds"] = elapsed_time() - tick
                current_boots = [
                    str((await database.latest(identity))["boot_id"])
                    for identity in identities
                ]
                if any(
                    boot != original_boots[identity]
                    for identity, boot in zip(identities, current_boots, strict=True)
                ):
                    raise RuntimeError("collector_restart_changed_boot")
                tick = elapsed_time()
                await stop(api)
                api = await spawn("api-restarted", *api_args)
                await wait_for(api_ready)
                if (await http.get("/api/v1/auth/session")).status_code != 200:
                    raise RuntimeError("session_lost_on_api_restart")
                measurements["api_restart_with_session_seconds"] = elapsed_time() - tick
                sql_proxy.disconnect()
                outage = elapsed_time()
                unavailable = await http.get("/api/v1/spacecraft")
                assert (
                    unavailable.status_code == 503
                    and "password" not in unavailable.text.lower()
                )
                assert (await http.get("/api/v1/health/live")).status_code == 200
                await asyncio.sleep(max(0, 18 - (elapsed_time() - outage)))
                restored = elapsed_time()
                tick = elapsed_time()
                sql_proxy.enabled = True
                await wait_for(lambda: fresh_after(restored), 15)
                measurements["database_outage_seconds"] = tick - outage
                measurements["database_restore_to_all_fresh_seconds"] = (
                    elapsed_time() - tick
                )
                await stop(senders[identities[0]])
                tick = elapsed_time()
                config = local / "restarted.conf"
                config.write_text(
                    f"spacecraft_id={identities[0]}\nstep_us=100000\ntelemetry_hz=5\n"
                )
                senders[identities[0]] = await spawn(
                    "restarted-spacecraft",
                    str(binary),
                    "--stream",
                    "--port",
                    str(tcp_port),
                    "--config",
                    str(config),
                    "--queue-capacity",
                    "2",
                    "--enable-commands",
                    identity=identities[0],
                )

                async def new_boot():
                    row = await database.latest(identities[0])
                    return (
                        row
                        if row and str(row["boot_id"]) != original_boots[identities[0]]
                        else None
                    )

                await wait_for(new_boot)
                measurements["simulator_restart_to_new_boot_seconds"] = (
                    elapsed_time() - tick
                )
                _, old = await submit(value=lost_payload)
                if (
                    old["status"] != "unknown"
                    or old["attempt_count"] != unknown["attempt_count"]
                ):
                    raise RuntimeError("uncertain_command_replayed")
                _, new = await submit()
                applied = await wait_for(
                    lambda: command_state(new["command_id"], "applied")
                )
                assert applied["result"]["applied_commands"] == 1
                protocol = Protocol(ROOT / "protocols/schemas")
                reader, writer = await asyncio.open_connection("127.0.0.1", tcp_port)
                fixtures = json.loads(
                    (ROOT / "protocols/fixtures/valid-messages.json").read_text()
                )
                hello = fixtures[0]
                hello.update(
                    spacecraft_id="AEGIS-PROBE",
                    boot_id=str(uuid.uuid4()),
                    sent_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                )
                hello["payload"]["token"] = tokens["AEGIS-PROBE"]
                writer.write(frame(protocol.encode(hello)))
                await writer.drain()
                await read_frame(reader, asyncio.get_running_loop().time() + 5)
                writer.write(frame(b'{"message_type":"telemetry"'))
                await writer.drain()
                await asyncio.wait_for(reader.read(), 7)
                writer.close()
                await writer.wait_closed()
                async with database.engine.connect() as connection:
                    assert (
                        await connection.scalar(
                            select(func.count())
                            .select_from(telemetry)
                            .where(telemetry.c.spacecraft_id == "AEGIS-PROBE")
                        )
                        == 0
                    )
                if host_node:
                    browser_server = await start_server(node, 60)
                browser = await spawn(
                    "browser",
                    *worker_command(
                        node,
                        host_node,
                        ROOT / "dashboard/browser/failures.mjs",
                        origin,
                        output,
                    ),
                    browser=True,
                )
                browser.stdin.write(
                    json.dumps(
                        {
                            "username": "operator",
                            "password": password,
                            "browser_endpoint": browser_server.endpoint
                            if browser_server
                            else None,
                        }
                    ).encode()
                )
                await browser.stdin.drain()
                browser.stdin.close()
                await asyncio.wait_for(browser_expire.wait(), 25)
                async with database.engine.begin() as connection:
                    await connection.execute(
                        update(sessions).values(expires_at=func.clock_timestamp())
                    )
                async with asyncio.timeout(35):
                    await browser.wait()
                if browser.returncode:
                    raise RuntimeError("secured_failure_browser_failed")
                csrf = await login()
                recovery_keys = (
                    "tcp_restore_to_all_fresh_seconds",
                    "tcp_detected_to_all_fresh_seconds",
                    "collector_crash_to_fresh_seconds",
                    "api_restart_with_session_seconds",
                    "database_restore_to_all_fresh_seconds",
                    "simulator_restart_to_new_boot_seconds",
                )
                if any(measurements[key] >= 10 for key in recovery_keys):
                    raise RuntimeError("recovery_target_exceeded")
                for child in senders.values():
                    await stop(child)
                await stop(api)
                await stop(collector)
                await asyncio.gather(*readers)
                async with database.engine.connect() as connection:
                    ledger = [
                        {
                            "spacecraft_id": row[0],
                            "boot_id": str(row[1]),
                            "persisted": row[2],
                            "max_sequence": row[3],
                        }
                        for row in (
                            await connection.execute(
                                select(
                                    telemetry.c.spacecraft_id,
                                    telemetry.c.boot_id,
                                    func.count(),
                                    func.max(telemetry.c.telemetry_sequence),
                                ).group_by(
                                    telemetry.c.spacecraft_id, telemetry.c.boot_id
                                )
                            )
                        )
                    ]
                    all_alerts = [
                        dict(row)
                        for row in (await connection.execute(select(alerts))).mappings()
                    ]
                sender_summaries = [
                    event
                    for event in summaries.values()
                    if event.get("event") == "stream_complete"
                ]
                assert len(sender_summaries) == 4 and all(
                    event["queue_high_water"] <= 2 for event in sender_summaries
                )
                assert any(event["dropped_telemetry"] > 0 for event in sender_summaries)
                assert all(row["spacecraft_id"] in tokens for row in all_alerts)
                assert all(
                    row["fault_type"] in {"telemetry_stale", "communication_stale"}
                    for row in all_alerts
                    if row["spacecraft_id"] == "AEGIS-PROBE"
                )
                browser_report = json.loads(
                    (output / "browser-report.json").read_text()
                )
                if browser_report["websocket_fresh_recovery_seconds"] >= 10:
                    raise RuntimeError("websocket_recovery_target_exceeded")
                if host_node and not browser_report.get("timing", {}).get(
                    "native_host"
                ):
                    raise RuntimeError("native_browser_clock_required")
                report.update(
                    accepted=True,
                    measurement_clock=CLOCK_NAME,
                    measurements=measurements,
                    ledger=ledger,
                    sender_summaries=sender_summaries,
                    generated=sum(event["generated"] for event in sender_summaries),
                    transmitted=sum(event["frames_sent"] for event in sender_summaries),
                    persisted=sum(row["persisted"] for row in ledger),
                    intentional_generation_suppression=sum(
                        event["generation_suppressed"] for event in sender_summaries
                    ),
                    queue_drops=sum(
                        event["dropped_telemetry"] for event in sender_summaries
                    ),
                    thermal_recovery_evidence=[
                        {
                            "spacecraft_id": row["spacecraft_id"],
                            "boot_id": str(row["boot_id"]),
                            "recovery": row["recovery"],
                        }
                        for row in recovered
                    ],
                    old_uncertain_command_stayed_unknown=True,
                    first_new_boot_execution_counter=applied["result"][
                        "applied_commands"
                    ],
                    browser=browser_report,
                    crashed_collector_summary="unobservable after SIGKILL; durable ledger and simulator summaries used",
                    elapsed_seconds=elapsed_time() - started,
                )
    except BaseException as exc:
        report.update(
            accepted=False,
            error_type=type(exc).__name__,
            partial_measurements=measurements,
        )
        raise
    finally:
        if browser_server is not None:
            await browser_server.close()
        for child in reversed(children):
            await stop(child)
        await asyncio.gather(*readers, return_exceptions=True)
        await database.close()
        await transport.close()
        await sql_proxy.close()
        safe = json.dumps(diagnostics)
        for value in (
            password,
            capability,
            *tokens.values(),
            browser_server.endpoint if browser_server else "unused-no-browser-server",
            target.render_as_string(hide_password=False),
        ):
            safe = safe.replace(value, "[redacted]")
        (output / "diagnostics.json").write_text(safe)
        try:
            if created:
                with admin.connect() as connection:
                    connection.connection.driver_connection.execute(
                        sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                    )
            report["cleanup_complete"] = all(
                child.returncode is not None for child in children
            )
        except BaseException as exc:
            report.update(
                accepted=False,
                cleanup_complete=False,
                teardown_error_type=type(exc).__name__,
            )
            raise
        finally:
            admin.dispose()
            (output / "report.json").write_text(json.dumps(report, indent=2))
    print("Authenticated multi-spacecraft failure matrix passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--node", default="node")
    parser.add_argument("--host-node")
    args = parser.parse_args()
    asyncio.run(
        run(
            args.binary.resolve(strict=True),
            args.env_file,
            args.output,
            args.node,
            args.host_node,
        )
    )


if __name__ == "__main__":
    main()
