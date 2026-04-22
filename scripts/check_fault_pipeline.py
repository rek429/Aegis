"""Replay actual C++ faults through independent collector/API processes and PostgreSQL."""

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
    port, api_port = free_port(), free_port()
    while port == api_port:
        api_port = free_port()
    origin = f"http://127.0.0.1:{api_port}"
    token = secrets.token_urlsafe(32)
    child_env = dict(os.environ, **values)
    child_env.update(
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_TELEMETRY_PORT=str(port),
        AEGIS_API_PORT=str(api_port),
        AEGIS_ENABLE_COMMANDS="1",
        AEGIS_COMMAND_TOKEN=token,
    )
    processes, readers = [], []
    ready = asyncio.Event()
    observed: dict[str, dict] = {}
    command_results: dict[str, dict] = {}
    diagnostics: list[dict] = []
    sink_timings: dict[int, float] = {}
    created = False
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)

        async def spawn(*arguments):
            env = child_env
            if arguments[0] == str(binary):
                env = {
                    key: value
                    for key, value in child_env.items()
                    if not key.startswith("AEGIS_") or key == "AEGIS_SPACECRAFT_TOKEN"
                }
            process = await asyncio.create_subprocess_exec(
                *arguments,
                cwd=ROOT,
                env=env,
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
                    if (
                        event.get("event") == "telemetry_received"
                        and len(sink_timings) < 512
                    ):
                        sink_timings[event["telemetry_sequence"]] = event[
                            "receipt_to_sink_seconds"
                        ]
                    if event.get("event") == "collector_ready":
                        ready.set()
                    if event.get("event") in ("collector_stopped", "stream_complete"):
                        diagnostics.append(event)

            readers.append(asyncio.create_task(drain()))
            return process

        await spawn(sys.executable, "-m", "aegis_ground", "--collect")
        await asyncio.wait_for(ready.wait(), 30)
        await spawn(sys.executable, "-m", "aegis_ground", "--api", "--test-read-api")
        async with httpx.AsyncClient(
            base_url=origin, timeout=5, trust_env=False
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
                    await asyncio.sleep(0.1)
            start = time.monotonic()
            simulator = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--enable-commands",
                "--config",
                "simulator/scenarios/recovery.conf",
                "--faults",
                "simulator/scenarios/recovery.faults",
            )
            submissions = set()
            samples: dict[int, dict] = {}
            async with asyncio.timeout(65):
                while time.monotonic() - start < 43:
                    latest = await client.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")
                    if latest.status_code == 200:
                        reading = latest.json()
                        samples[reading["simulation_time_us"]] = reading
                    response = await client.get(
                        "/api/v1/spacecraft/AEGIS-SAT-001/alerts"
                    )
                    response.raise_for_status()
                    for alert in response.json():
                        key = alert["id"]
                        if key not in observed:
                            observed[key] = {
                                "first_visible_elapsed_s": time.monotonic() - start,
                                "first": alert,
                            }
                        observed[key]["final"] = alert
                        if (
                            alert["status"] == "resolved"
                            and "resolved_visible_elapsed_s" not in observed[key]
                        ):
                            observed[key]["resolved_visible_elapsed_s"] = (
                                time.monotonic() - start
                            )
                    # Submit using observed simulation time so startup delay cannot move a test
                    # out of its configured fault window. The bounds allow scheduler noise.
                    sim_s = max(samples, default=0) / 1_000_000
                    choices = [
                        (
                            2.4,
                            "failed_clear",
                            "clear_fault",
                            {"fault_id": "temperature_outside_nominal"},
                            5,
                        ),
                        (5.1, "delayed", "request_status", {}, 8),
                        (8.5, "uncertain", "request_status", {}, 3),
                        (18.2, "healthy", "request_status", {}, 5),
                    ]
                    for threshold, label, command, arguments, lifetime in choices:
                        if (
                            sim_s < threshold
                            or label in submissions
                            or latest.status_code != 200
                        ):
                            continue
                        body = {
                            "command_id": str(uuid.uuid4()),
                            "target_boot_id": reading["boot_id"],
                            "name": command,
                            "arguments": arguments,
                            "expires_at": (
                                datetime.now(UTC) + timedelta(seconds=lifetime)
                            )
                            .isoformat()
                            .replace("+00:00", "Z"),
                        }
                        result = await client.post(
                            "/api/v1/spacecraft/AEGIS-SAT-001/commands",
                            json=body,
                            headers={"X-AEGIS-Command-Token": token},
                        )
                        result.raise_for_status()
                        submissions.add(label)
                        command_results[label] = {
                            "id": body["command_id"],
                            "submitted_simulation_s": sim_s,
                            "submitted_elapsed_s": time.monotonic() - start,
                        }
                    for item in command_results.values():
                        result = await client.get(
                            f"/api/v1/commands/{item['id']}",
                            headers={"X-AEGIS-Command-Token": token},
                        )
                        result.raise_for_status()
                        item["final"] = result.json()
                    if (
                        "operator_ack" not in submissions
                        and command_results.get("failed_clear", {})
                        .get("final", {})
                        .get("status")
                        == "rejected"
                    ):
                        hot = next(
                            (
                                item["final"]
                                for item in observed.values()
                                if item["final"]["fault_type"] == "hot_temperature"
                                and item["final"]["status"] == "active"
                            ),
                            None,
                        )
                        if hot is not None:
                            result = await client.post(
                                f"/api/v1/alerts/{hot['id']}/acknowledge",
                                params={
                                    "command_id": command_results["failed_clear"]["id"]
                                },
                                headers={"X-AEGIS-Command-Token": token},
                            )
                            result.raise_for_status()
                            submissions.add("operator_ack")
                    if simulator.returncode is not None:
                        raise RuntimeError("simulator_stopped_unexpectedly")
                    await asyncio.sleep(0.1)
            history = await client.get(
                "/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=500"
            )
            history.raise_for_status()
            rows = history.json()["items"]
            expected = {
                "low_voltage",
                "solar_malfunction",
                "thermal_malfunction",
                "hot_temperature",
                "sensor_invalid",
                "communication_stale",
                "telemetry_stale",
                "telemetry_gap",
            }
            detected = {item["final"]["fault_type"] for item in observed.values()}
            assert detected == expected, (
                f"unexpected/missed fault rules: {detected ^ expected}"
            )
            assert all(
                item["final"]["status"] == "resolved" for item in observed.values()
            )
            assert "operator_ack" in submissions
            assert command_results["failed_clear"]["final"]["status"] == "rejected"
            assert command_results["uncertain"]["final"]["status"] == "unknown"
            assert command_results["uncertain"]["final"]["result"] is None
            assert command_results["delayed"]["final"]["status"] == "applied"
            assert command_results["healthy"]["final"]["status"] == "applied"
            # Exact expected physical faults start at 2s; none may exist in normal baseline.
            assert not any(
                item["first"]["evidence"].get("simulation_time_us", 2_000_000)
                < 2_000_000
                for item in observed.values()
            )
            for item in observed.values():
                detail = await client.get(f"/api/v1/alerts/{item['final']['id']}")
                detail.raise_for_status()
                item["events"] = detail.json()["events"]
            # The generation window suppresses model samples 140..159 at 5 Hz.
            # A queued stream can stay fresh, but durable sequence-loss evidence
            # must still cover those actual missing samples.
            assert not set(range(140, 160)).intersection(
                row["telemetry_sequence"] for row in rows
            )
            gap_evidence = [
                event["evidence"]["measurement"]
                for item in observed.values()
                if item["first"]["fault_type"] == "telemetry_gap"
                for event in item["events"]
                if event["state"] == "active"
            ]
            assert any(
                item["missing_from"] <= 140 and item["missing_through"] >= 159
                for item in gap_evidence
            )
            physical = {
                "low_voltage": (2_000_000, 5_000_000),
                "solar_malfunction": (2_000_000, 5_000_000),
                "thermal_malfunction": (2_000_000, 4_000_000),
                "hot_temperature": (2_000_000, 4_000_000),
                "sensor_invalid": (3_000_000, 4_000_000),
            }
            for item in observed.values():
                fault = item["first"]["fault_type"]
                # The list row has the latest evidence. Use the immutable creation
                # event for the first detection, even if API polling missed that sample.
                evidence = next(
                    event["evidence"]
                    for event in reversed(item["events"])
                    if event["state"] == "active"
                )
                if fault in physical:
                    activation, ended = physical[fault]
                    sequence = evidence["telemetry_sequence"]
                    assert sequence in sink_timings
                    item["measurements"] = {
                        "fault_activation_simulation_us": activation,
                        "first_detected_abnormal_simulation_us": evidence[
                            "simulation_time_us"
                        ],
                        "detection_utc": item["first"]["detected_at"],
                        "receipt_through_alert_commit_elapsed_s": sink_timings[
                            sequence
                        ],
                        "recovery_initiated_simulation_us": ended,
                        "recovery_complete_simulation_us": item["final"]["recovery"][
                            "simulation_time_us"
                        ],
                    }
            await stop(simulator)
            return {
                "accepted": True,
                "scenario": "recovery",
                "clock": "model simulation_us; local elapsed monotonic from simulator spawn, 100ms polling",
                "elapsed_s": time.monotonic() - start,
                "telemetry_rows": len(rows),
                "alerts": list(observed.values()),
                "commands": command_results,
                "generation_loss_alert_verified": True,
                "false_positive_types": sorted(detected - expected),
                "missed_detection_types": sorted(expected - detected),
                "diagnostics": diagnostics,
            }
    finally:
        for process in reversed(processes):
            await stop(process)
        await asyncio.gather(*readers, return_exceptions=True)
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = asyncio.run(run(args.binary.resolve(strict=True), args.env_file))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(
        json.dumps(
            {
                "accepted": report["accepted"],
                "alerts": len(report["alerts"]),
                "telemetry_rows": report["telemetry_rows"],
                "elapsed_s": report["elapsed_s"],
            }
        )
    )


if __name__ == "__main__":
    main()
