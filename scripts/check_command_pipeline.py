"""Independent FastAPI -> PostgreSQL -> collector -> C++ command demonstration."""

import argparse
import asyncio
import json
import os
import secrets
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine

from aegis_ground.runtime import environment
from aegis_ground.storage import database_url, migrate
from check_pipeline import ROOT, free_port, stop
from check_sustained_pipeline import percentiles


async def run(binary: Path, env_file: Path | None) -> dict:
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
    readers: list[asyncio.Task] = []
    ready = asyncio.Event()
    diagnostics: list[dict] = []
    results: list[dict] = []
    latencies: list[float] = []
    port, api_port = free_port(), free_port()
    while port == api_port:
        api_port = free_port()
    origin = f"http://127.0.0.1:{api_port}"
    operator_token = secrets.token_urlsafe(32)
    child_env = dict(os.environ, **values)
    child_env.update(
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_TELEMETRY_PORT=str(port),
        AEGIS_API_PORT=str(api_port),
        AEGIS_ENABLE_COMMANDS="1",
        AEGIS_COMMAND_TOKEN=operator_token,
    )
    created = False
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)

        async def spawn(*arguments):
            process_environment = child_env
            if arguments[0] == str(binary):
                process_environment = {
                    key: value
                    for key, value in child_env.items()
                    if not key.startswith("AEGIS_") or key == "AEGIS_SPACECRAFT_TOKEN"
                }
            process = await asyncio.create_subprocess_exec(
                *arguments,
                cwd=ROOT,
                env=process_environment,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            processes.append(process)

            async def drain():
                async for line in process.stderr:
                    if len(line) > 4096:
                        raise RuntimeError("diagnostic_bound_exceeded")
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("event") == "collector_ready":
                        ready.set()
                    if (
                        event.get("event") in ("stream_complete", "collector_stopped")
                        and len(diagnostics) < 8
                    ):
                        diagnostics.append(event)

            readers.append(asyncio.create_task(drain()))
            return process

        # A short absent-listener interval deliberately latches an unsent-queue overflow.
        await spawn(
            str(binary),
            "--stream",
            "--port",
            str(port),
            "--samples",
            "0",
            "--telemetry-hz",
            "1",
            "--queue-capacity",
            "2",
            "--enable-commands",
        )
        await asyncio.sleep(3.3)
        await spawn(sys.executable, "-m", "aegis_ground", "--collect")
        await asyncio.wait_for(ready.wait(), 30)
        await spawn(sys.executable, "-m", "aegis_ground", "--api", "--test-read-api")
        async with httpx.AsyncClient(
            base_url=origin,
            timeout=5,
            trust_env=False,
            limits=httpx.Limits(keepalive_expiry=2),
        ) as http:
            async with asyncio.timeout(30):
                while True:
                    try:
                        row = await http.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")
                        if row.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.1)
            boot = row.json()["boot_id"]
            headers = {"X-AEGIS-Command-Token": operator_token, "Origin": origin}

            async def submit(command, args=None):
                body = {
                    "command_id": str(uuid.uuid4()),
                    "target_boot_id": boot,
                    "expires_at": (datetime.now(UTC) + timedelta(seconds=40))
                    .isoformat(timespec="microseconds")
                    .replace("+00:00", "Z"),
                    "name": command,
                    "arguments": {} if args is None else args,
                }
                tick = time.monotonic()
                response = await http.post(
                    "/api/v1/spacecraft/AEGIS-SAT-001/commands",
                    headers=headers,
                    json=body,
                )
                if response.status_code != 201:
                    raise RuntimeError("command_submission_failed")
                async with asyncio.timeout(15):
                    while True:
                        response = await http.get(
                            f"/api/v1/commands/{body['command_id']}", headers=headers
                        )
                        response.raise_for_status()
                        status = response.json()
                        if status["status"] in (
                            "applied",
                            "rejected",
                            "unknown",
                            "timed_out",
                        ):
                            break
                        await asyncio.sleep(0.05)
                latencies.append(time.monotonic() - tick)
                status["observed_terminal_seconds"] = latencies[-1]
                results.append(status)
                return body, status

            probe = {
                "command_id": str(uuid.uuid4()),
                "target_boot_id": boot,
                "name": "request_status",
                "arguments": {},
                "expires_at": (datetime.now(UTC) + timedelta(seconds=40))
                .isoformat()
                .replace("+00:00", "Z"),
            }
            unauthorized = await http.post(
                "/api/v1/spacecraft/AEGIS-SAT-001/commands", json=probe
            )
            forbidden = await http.post(
                "/api/v1/spacecraft/AEGIS-SAT-001/commands",
                headers={**headers, "Origin": "http://untrusted.invalid"},
                json=probe,
            )
            if unauthorized.status_code != 401 or forbidden.status_code != 403:
                raise RuntimeError("command_security_boundary_failed")
            _, before = await submit("request_diagnostics")
            if (
                before["status"] != "applied"
                or not before["result"]["telemetry_overflow_latched"]
            ):
                raise RuntimeError("overflow_diagnostic_not_latched")
            _, status = await submit("request_status")
            if (
                status["result"]["mode"] != "nominal"
                or status["result"]["physics_step_us"] != 100000
            ):
                raise RuntimeError("status_does_not_match_simulator")
            mode_body, mode = await submit("set_mode", {"mode": "safe"})
            if mode["status"] != "applied" or mode["result"]["mode"] != "safe":
                raise RuntimeError("mode_not_applied")
            replay = await http.post(
                "/api/v1/spacecraft/AEGIS-SAT-001/commands",
                headers=headers,
                json=mode_body,
            )
            if replay.status_code != 201 or replay.json()["id"] != mode["id"]:
                raise RuntimeError("command_idempotency_failed")
            _, rate = await submit("set_telemetry_rate", {"hz": 5})
            if (
                rate["status"] != "applied"
                or rate["result"]["telemetry_rate_hz"] != 5
                or rate["result"]["physics_step_us"] != 100000
            ):
                raise RuntimeError("rate_or_physics_step_incorrect")
            async with asyncio.timeout(10):
                while True:
                    history = (
                        await http.get(
                            "/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=10"
                        )
                    ).json()["items"]
                    changed = sorted(
                        (r for r in history if r["payload"]["telemetry_rate_hz"] == 5),
                        key=lambda r: r["telemetry_sequence"],
                    )
                    if len(changed) >= 6:
                        break
                    await asyncio.sleep(0.1)
            for a, b in zip(changed, changed[1:]):
                if b["simulation_time_us"] - a["simulation_time_us"] != 200000:
                    raise RuntimeError("changed_rate_not_visible_in_model_samples")
            if any(
                r["payload"]["mode"] != "safe" or r["payload"]["load_power_w"] != 8
                for r in changed
            ):
                raise RuntimeError("mode_did_not_change_actual_model_load")
            _, cleared = await submit("clear_fault", {"fault_id": "telemetry_overflow"})
            _, after = await submit("request_diagnostics")
            if (
                cleared["status"] != "applied"
                or after["result"]["telemetry_overflow_latched"]
                or after["result"]["telemetry_drops"]
                != before["result"]["telemetry_drops"]
            ):
                raise RuntimeError("clear_fault_did_not_preserve_drop_evidence")
            _, unsupported = await submit("clear_fault", {"fault_id": "low_battery"})
            if (
                unsupported["status"] != "rejected"
                or unsupported["reason_code"] != "unsupported"
            ):
                raise RuntimeError("unsupported_fault_not_rejected")
            for value in results:
                states = [event["to_status"] for event in value["events"]]
                if value["status"] == "applied" and states != [
                    "queued",
                    "sent",
                    "accepted",
                    "applied",
                ]:
                    raise RuntimeError("inaccurate_command_lifecycle")
                if not 1 <= value["attempt_count"] <= 3:
                    raise RuntimeError("command_retry_bound_exceeded")
            if sorted(
                value["result"]["applied_commands"]
                for value in results
                if value["status"] == "applied"
            ) != list(range(1, 7)):
                raise RuntimeError("command_executed_more_than_once_within_boot")
            public_history = (
                await http.get(
                    "/api/v1/spacecraft/AEGIS-SAT-001/commands?limit=100",
                    headers=headers,
                )
            ).json()["items"]
            if len(public_history) != 7:
                raise RuntimeError("unexpected_command_row_count")
        for process in processes:
            await stop(process)
        await asyncio.gather(*readers)
        return {
            "commands": results,
            "unique_commands": 7,
            "applied": 6,
            "rejected": 1,
            "verified_model_mode": "safe",
            "verified_model_load_w": 8,
            "verified_telemetry_rate_hz": 5,
            "physics_step_us": 100000,
            "command_observed_latency_seconds": percentiles(latencies),
            "applied_observed_latency_seconds": percentiles(
                [
                    row["observed_terminal_seconds"]
                    for row in results
                    if row["status"] == "applied"
                ]
            ),
            "unauthorized_status": 401,
            "untrusted_origin_status": 403,
            "diagnostics": diagnostics,
            "limitations": "local bearer tokens, no TLS; in-boot deduplication only; no exactly-once crash guarantee",
        }
    finally:
        for process in processes:
            await stop(process)
        await asyncio.gather(*readers, return_exceptions=True)
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output_already_exists")
    report = asyncio.run(
        asyncio.wait_for(run(args.binary.resolve(strict=True), args.env_file), 100)
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    print(
        "Independent command pipeline passed: six applied operations, one supported-schema rejection, real mode/rate/load changes, and preserved physics step"
    )


if __name__ == "__main__":
    main()
