"""Bounded, wall-paced, authenticated whole-system measurement in owned databases."""

import argparse
import asyncio
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine, func, select, text

from aegis_ground.runtime import environment
from aegis_ground.security import SecurityStore
from aegis_ground.timing import CLOCK_NAME, elapsed_time
from aegis_ground.storage import (
    Database,
    command_attempts,
    commands,
    database_url,
    migrate,
    telemetry,
)
from check_pipeline import ROOT, free_port, stop
from check_sustained_pipeline import percentiles, resources
from browser_bridge import BrowserServer, start_server, worker_command
from clock_qualification import HostClockLink, short_qualification

PROFILES = {
    "A": (1, 1, 600),
    "B": (1, 10, 1800),
    "C": (3, 5, 600),
    "smoke": (3, 5, 30),
    "qualification": (1, 10, 60),
}


def process_tree(root: int) -> list[int]:
    parents = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            parents[int(path.parent.name)] = int(
                path.read_text().rsplit(")", 1)[1].split()[1]
            )
        except (OSError, ValueError, IndexError):
            continue
    found = {root}
    while True:
        added = {pid for pid, parent in parents.items() if parent in found} - found
        if not added:
            return sorted(found)
        found.update(added)


async def docker_sample(executable: str) -> dict:
    process = await asyncio.create_subprocess_exec(
        executable,
        "stats",
        "--no-stream",
        "--format",
        "{{json .}}",
        "aegis-postgres-1",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        raw, _ = await asyncio.wait_for(process.communicate(), 6)
        if process.returncode != 0:
            raise RuntimeError("docker_resource_sample_failed")
        value = json.loads(raw.decode().strip())
        return {key: value[key] for key in ("MemUsage", "CPUPerc", "PIDs", "BlockIO")}
    finally:
        await stop(process)


def mib(value: str) -> float:
    units = {"B": 1 / 1048576, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024}
    for unit in ("GiB", "MiB", "KiB", "B"):
        if value.strip().endswith(unit):
            return float(value.strip()[: -len(unit)]) * units[unit]
    raise ValueError("unknown_docker_memory_unit")


def sampled_database(path: Path) -> dict:
    # Read only a bounded tail; tolerate a concurrent partial final append.
    with path.open("rb") as file:
        file.seek(0, 2)
        end = file.tell()
        if end > 3_000_000:
            raise RuntimeError("database_sampler_file_bound")
        file.seek(max(0, end - 8192))
        lines = file.read(8192).splitlines()
    for line in reversed(lines):
        try:
            value = json.loads(line)
            age = (
                time.time()
                - datetime.fromisoformat(
                    value["sampled_utc"].replace("Z", "+00:00")
                ).timestamp()
            )
            if not -5 <= age <= 20:
                raise RuntimeError("stale_database_resource_sample")
            mib(value["MemUsage"].split("/")[0])
            return value
        except (ValueError, KeyError):
            continue
    raise RuntimeError("database_resource_sample_unavailable")


def clock_offsets(
    monotonic_elapsed: float, wall_elapsed: float, boot_elapsed: float
) -> tuple[float, float]:
    """UTC corrections do not invalidate continuous monotonic elapsed timing."""
    return abs(wall_elapsed - monotonic_elapsed), abs(boot_elapsed - monotonic_elapsed)


def performance_targets(report: dict) -> dict[str, bool]:
    """Evaluate original limits; clock qualification is also required."""
    return {
        "frame_to_commit_p95_below_500ms": report["latency_seconds"]["frame_to_commit"][
            "p95"
        ]
        < 0.5,
        "submission_to_applied_p95_below_2s": report["browser"]["commands"][
            "durable_application_seconds"
        ]["p95"]
        < 2,
        "baseline_memory_below_3GB": report["profile"] != "A"
        or report["peak_combined_sampled_mib"] * 1048576 < 3_000_000_000,
    }


async def run(args) -> None:
    craft_count, hz, seconds = PROFILES[args.profile]
    qualification = (
        short_qualification(args.clock_qualification)
        if args.clock_qualification
        else None
    )
    if args.profile in {"A", "B", "C"} and (
        qualification is None or qualification["kernel_boot_id"] is None
    ):
        raise ValueError("short_clock_qualification_required_before_long_run")
    count = hz * seconds
    if args.output.exists():
        raise ValueError("output_already_exists")
    args.output.mkdir(parents=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    dirty = bool(
        subprocess.check_output(["git", "status", "--porcelain"], text=True).strip()
    )
    source = database_url(environment(args.env_file)["AEGIS_DATABASE_URL"])
    name = "aegis_test_" + uuid.uuid4().hex
    target = source.set(database=name)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    db = Database(target)
    identities = [f"AEGIS-SAT-{index + 1:03}" for index in range(craft_count)]
    tokens = {identity: secrets.token_urlsafe(32) for identity in identities}
    password, capability = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    port, api_port = free_port(), free_port()
    while port == api_port:
        api_port = free_port()
    origin = f"https://127.0.0.1:{api_port}"
    env = dict(
        os.environ,
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_SPACECRAFT_TOKEN=tokens[identities[0]],
        AEGIS_ENABLE_COMMANDS="1",
        AEGIS_COMMAND_TOKEN=capability,
        AEGIS_TELEMETRY_PORT=str(port),
        AEGIS_API_PORT=str(api_port),
    )
    children, drains, senders, summaries, wire = {}, [], {}, {}, []
    latency = {
        key: []
        for key in (
            "frame_to_commit",
            "envelope_to_commit",
            "transaction",
            "checkout",
            "https_latest",
        )
    }
    resource_rows, browser_samples, diagnostics = [], [], []
    ready = asyncio.Event()
    started_utc = datetime.now(UTC).isoformat()
    created = False
    report = {
        "accepted": False,
        "profile": args.profile,
        "revision": revision,
        "dirty_tree": dirty,
        "started_utc": started_utc,
    }
    sender_finished = {}
    browser_server: BrowserServer | None = None
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)
        store = SecurityStore(db)
        await store.create_account(
            "benchmark", password, "administrator", bootstrap=True
        )
        # The benchmark account's role is operator, assigned by a separate local admin.
        admin_cookie, _ = await store.login("benchmark", password, None)
        await store.create_account("operator", password, "operator", raw=admin_cookie)
        await store.logout(admin_cookie)
        async with db.engine.connect() as connection:
            initial_database_size = await connection.scalar(
                text("SELECT pg_database_size(current_database())")
            )
        with tempfile.TemporaryDirectory(prefix="aegis-benchmark-") as folder:
            local = Path(folder)
            credentials = local / "spacecraft.json"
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

            async def spawn(label, *argv, native=None, browser=False):
                child_env = env
                if native or browser:
                    child_env = {
                        k: v for k, v in env.items() if not k.startswith("AEGIS_")
                    }
                    if native:
                        child_env["AEGIS_SPACECRAFT_TOKEN"] = tokens[native]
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
                children[label] = child

                async def drain(stream, browser_output=False):
                    async for line in stream:
                        if len(line) > 16384:
                            raise RuntimeError("diagnostic_bound_exceeded")
                        try:
                            event = json.loads(line)
                        except ValueError:
                            if browser_output or len(diagnostics) < 12:
                                diagnostics.append(line.decode(errors="replace")[:1000])
                                diagnostics[:] = diagnostics[-40:]
                            continue
                        kind = event.get("event")
                        if kind == "collector_ready":
                            ready.set()
                        if kind == "telemetry_received":
                            if event.get("measurement_clock") != CLOCK_NAME:
                                raise RuntimeError(
                                    "collector_measurement_clock_mismatch"
                                )
                            if len(latency["frame_to_commit"]) >= count * craft_count:
                                raise RuntimeError("unbounded_telemetry_events")
                            latency["frame_to_commit"].append(
                                event["frame_to_commit_seconds"]
                            )
                            latency["envelope_to_commit"].append(
                                event["envelope_to_commit_seconds"]
                            )
                            timing = event.get("save_transaction")
                            if timing:
                                for name in ("transaction", "checkout"):
                                    latency[name].append(timing[name + "_seconds"])
                        elif kind in {"collector_stopped", "stream_complete"}:
                            summaries[label] = event
                            if kind == "stream_complete":
                                sender_finished[label] = elapsed_time()
                        elif kind in {"command_wire_written", "command_wire_ack"}:
                            if event.get("measurement_clock") != CLOCK_NAME:
                                raise RuntimeError("command_measurement_clock_mismatch")
                            if len(wire) >= 1000:
                                raise RuntimeError("command_measurement_bound")
                            wire.append(event)
                        elif kind == "browser_sample":
                            browser_samples.append(event)
                            if len(browser_samples) > 400:
                                raise RuntimeError("browser_sample_bound")

                drains.append(asyncio.create_task(drain(child.stderr, browser)))
                if browser:
                    drains.append(asyncio.create_task(drain(child.stdout, True)))
                return child

            await spawn(
                "collector",
                sys.executable,
                "-m",
                "aegis_ground",
                "--collect",
                "--spacecraft-credentials",
                str(credentials),
            )
            await asyncio.wait_for(ready.wait(), 20)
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
                base_url=origin,
                verify=False,
                trust_env=False,
                timeout=5,
                limits=httpx.Limits(
                    max_connections=8, max_keepalive_connections=4, keepalive_expiry=2
                ),
                headers={"Origin": origin},
            ) as http:
                async with asyncio.timeout(20):
                    while True:
                        try:
                            if (
                                await http.get("/api/v1/auth/session")
                            ).status_code == 401:
                                break
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.1)

                async def login():
                    response = await http.post(
                        "/api/v1/auth/login",
                        json={"username": "operator", "password": password},
                    )
                    response.raise_for_status()

                await login()

                async def get(path, allow_missing=False):
                    response = await http.get(path)
                    if response.status_code == 401:
                        await login()
                        response = await http.get(path)
                    if not (allow_missing and response.status_code == 404):
                        response.raise_for_status()
                    return response

                configs = {}
                for identity in identities:
                    config = local / (identity + ".conf")
                    config.write_text(
                        f"spacecraft_id={identity}\nstep_us=100000\ntelemetry_hz={hz}\nseed=42\n"
                    )
                    configs[identity] = config
                if args.host_node:
                    browser_server = await start_server(args.node, seconds + 60)
                t0, wall0, boot0, adjusted0 = (
                    elapsed_time(),
                    time.time(),
                    time.clock_gettime(time.CLOCK_BOOTTIME),
                    time.monotonic(),
                )
                for identity in identities:
                    senders[identity] = await spawn(
                        identity,
                        str(args.binary),
                        "--stream",
                        "--config",
                        str(configs[identity]),
                        "--port",
                        str(port),
                        "--samples",
                        str(count),
                        "--enable-commands",
                        native=identity,
                    )
                browser = await spawn(
                    "browser",
                    *worker_command(
                        args.node,
                        args.host_node,
                        ROOT / "dashboard/browser/benchmark.mjs",
                        origin,
                        args.output,
                    ),
                    browser=True,
                )
                browser.stdin.write(
                    json.dumps(
                        {
                            "username": "operator",
                            "password": password,
                            "seconds": seconds,
                            "commands": {"smoke": 3, "qualification": 10}.get(
                                args.profile, 100
                            ),
                            "identities": identities,
                            "browser_endpoint": browser_server.endpoint
                            if browser_server
                            else None,
                        }
                    ).encode()
                )
                await browser.stdin.drain()
                browser.stdin.close()
                next_docker, next_progress = t0, t0 + 30
                docker = None
                raw_link, adjusted_link = HostClockLink(), HostClockLink()
                native_elapsed_error = 0.0
                drift = 0.0
                raw_utc_drift = 0.0
                suspend_delta = 0.0
                async with asyncio.timeout(seconds + 45):
                    while (
                        any(child.returncode is None for child in senders.values())
                        or browser.returncode is None
                    ):
                        now = elapsed_time()
                        elapsed = now - t0
                        if elapsed > seconds + 45:
                            raise RuntimeError("raw_workload_deadline_exceeded")
                        wall_offset, suspended = clock_offsets(
                            time.monotonic() - adjusted0,
                            time.time() - wall0,
                            time.clock_gettime(time.CLOCK_BOOTTIME) - boot0,
                        )
                        drift = max(drift, wall_offset)
                        raw_utc_drift = max(
                            raw_utc_drift, abs(time.time() - wall0 - elapsed)
                        )
                        suspend_delta = max(suspend_delta, suspended)
                        if suspend_delta > 5:
                            report["clock_observation"] = {
                                "wall_offset_seconds": drift,
                                "suspend_delta_seconds": suspend_delta,
                            }
                            raise RuntimeError("guest_suspend_invalidates_profile")
                        if (
                            children["api"].returncode is not None
                            or children["collector"].returncode is not None
                        ):
                            raise RuntimeError("application_process_exited")
                        if (
                            browser_server is not None
                            and browser_server.process.returncode is not None
                        ):
                            raise RuntimeError("browser_server_exited")
                        if any(
                            child.returncode not in (None, 0)
                            for child in senders.values()
                        ) or browser.returncode not in (None, 0):
                            raise RuntimeError("workload_process_failed")
                        row = {"elapsed_seconds": elapsed, "processes": {}}
                        for label, child in children.items():
                            observations = [
                                resources(pid)
                                for pid in (
                                    process_tree(
                                        browser_server.process.pid
                                        if browser_server
                                        else child.pid
                                    )
                                    if label == "browser"
                                    else [child.pid]
                                )
                            ]
                            row["processes"][label] = {
                                key: sum(item.get(key, 0) for item in observations)
                                for key in ("rss_kib", "cpu_seconds")
                            }
                            if (
                                label == "browser"
                                and args.host_node
                                and browser_samples
                            ):
                                sample = browser_samples[-1]
                                row["processes"][label]["rss_kib"] += sample.get(
                                    "driver_rss_kib", 0
                                )
                                row["processes"][label]["cpu_seconds"] += sample.get(
                                    "driver_cpu_seconds", 0
                                )
                        if args.docker_samples:
                            poll_raw, poll_adjusted = elapsed_time(), time.monotonic()
                            docker = sampled_database(args.docker_samples)
                            if (
                                qualification
                                and docker.get("host_tick_seconds", -1)
                                < qualification["last_host_tick"]
                            ):
                                raise RuntimeError("host_reboot_since_qualification")
                            if "monotonic_seconds" in docker:
                                raw_link.observe(
                                    docker["monotonic_seconds"],
                                    poll_raw,
                                    elapsed_time(),
                                )
                                adjusted_link.observe(
                                    docker["monotonic_seconds"],
                                    poll_adjusted,
                                    time.monotonic(),
                                )
                                native_elapsed_error = raw_link.max_error_seconds
                        elif now >= next_docker:
                            docker = await docker_sample(args.docker)
                            next_docker = now + 10
                        row["database"] = docker
                        if "sampled_utc" in docker:
                            row["database_sample_age_seconds"] = (
                                time.time()
                                - datetime.fromisoformat(
                                    docker["sampled_utc"].replace("Z", "+00:00")
                                ).timestamp()
                            )
                        row["combined_sampled_mib"] = sum(
                            value["rss_kib"] for value in row["processes"].values()
                        ) / 1024 + mib(docker["MemUsage"].split("/")[0])
                        resource_rows.append(row)
                        if len(resource_rows) > seconds + 60:
                            raise RuntimeError("resource_sample_bound")
                        tick = elapsed_time()
                        latest = await get(
                            f"/api/v1/spacecraft/{identities[0]}/latest",
                            allow_missing=True,
                        )
                        if latest.status_code == 200:
                            latency["https_latest"].append(elapsed_time() - tick)
                        if now >= next_progress:
                            print(
                                json.dumps(
                                    {
                                        "event": "benchmark_progress",
                                        "profile": args.profile,
                                        "elapsed_seconds": elapsed,
                                        "saved_events": len(latency["frame_to_commit"]),
                                    }
                                ),
                                flush=True,
                            )
                            next_progress = now + 30
                        await asyncio.sleep(1)
                elapsed = elapsed_time() - t0
                if browser.returncode or any(
                    child.returncode for child in senders.values()
                ):
                    raise RuntimeError("workload_failed")
                async with asyncio.timeout(10):
                    while True:
                        async with db.engine.connect() as connection:
                            saved = await connection.scalar(
                                select(func.count()).select_from(telemetry)
                            )
                        if saved == count * craft_count:
                            break
                        await asyncio.sleep(0.05)
                ledgers = {}
                for identity in identities:
                    replay = await asyncio.create_subprocess_exec(
                        str(args.binary),
                        "--simulate",
                        "--config",
                        str(configs[identity]),
                        "--steps",
                        str(seconds * 10),
                        cwd=ROOT,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    children["replay"] = replay
                    matched, boots = 0, set()
                    async with db.engine.connect() as connection:
                        rows = await connection.stream(
                            select(telemetry)
                            .where(telemetry.c.spacecraft_id == identity)
                            .order_by(telemetry.c.telemetry_sequence)
                            .execution_options(yield_per=500)
                        )
                        async for row in rows.mappings():
                            reference = json.loads(
                                await asyncio.wait_for(replay.stdout.readline(), 5)
                            )
                            reference.pop("spacecraft_id")
                            matched += 1
                            boots.add(str(row["boot_id"]))
                            if (
                                row["telemetry_sequence"] != matched
                                or row["payload"] != reference
                            ):
                                raise RuntimeError("replay_or_sequence_mismatch")
                    if (
                        await replay.stdout.read(1)
                        or await replay.wait()
                        or matched != count
                        or len(boots) != 1
                    ):
                        raise RuntimeError("incomplete_ledger")
                    seen, cursor = set(), ""
                    while True:
                        page = (
                            await get(
                                f"/api/v1/spacecraft/{identity}/telemetry?limit=500"
                                + cursor
                            )
                        ).json()
                        for item in page["items"]:
                            if item["id"] in seen:
                                raise RuntimeError("duplicate_page_record")
                            seen.add(item["id"])
                        if page["next_before_id"] is None:
                            break
                        cursor = "&before_id=" + str(page["next_before_id"])
                    if len(seen) != count:
                        raise RuntimeError("incomplete_authenticated_history")
                    ledgers[identity] = {
                        "persisted": matched,
                        "boot": next(iter(boots)),
                        "http_paginated": len(seen),
                    }
                if len({value["boot"] for value in ledgers.values()}) != craft_count:
                    raise RuntimeError("boot_isolation_failed")
                async with db.engine.connect() as connection:
                    command_rows = [
                        dict(row)
                        for row in (
                            await connection.execute(select(commands))
                        ).mappings()
                    ]
                    attempts = [
                        dict(row)
                        for row in (
                            await connection.execute(select(command_attempts))
                        ).mappings()
                    ]
                    plans = {}
                    queries = {
                        "history": "SELECT * FROM telemetry WHERE spacecraft_id=:identity ORDER BY id DESC LIMIT 500",
                        "latest": "SELECT * FROM telemetry WHERE spacecraft_id=:identity AND boot_id=:boot ORDER BY telemetry_sequence DESC LIMIT 1",
                        "commands": "SELECT * FROM commands WHERE spacecraft_id=:identity ORDER BY id DESC LIMIT 20",
                        "alerts": "SELECT * FROM alerts WHERE spacecraft_id=:identity ORDER BY detected_at DESC LIMIT 100",
                    }
                    for label, query in queries.items():
                        plans[label] = await connection.scalar(
                            text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query),
                            {
                                "identity": identities[0],
                                "boot": uuid.UUID(ledgers[identities[0]]["boot"]),
                            },
                        )
                    database_size = await connection.scalar(
                        text("SELECT pg_database_size(current_database())")
                    )
                command_durations = {
                    key: []
                    for key in (
                        "queued",
                        "dispatch_recording",
                        "written_to_durable_application",
                        "database_total",
                    )
                }
                for row in command_rows:
                    first = min(
                        (
                            attempt
                            for attempt in attempts
                            if attempt["command_id"] == row["command_id"]
                        ),
                        key=lambda attempt: attempt["ordinal"],
                    )
                    for key, end, begin in (
                        ("queued", first["prepared_at"], row["created_at"]),
                        (
                            "dispatch_recording",
                            first["socket_written_at"],
                            first["prepared_at"],
                        ),
                        (
                            "written_to_durable_application",
                            row["status_at"],
                            first["socket_written_at"],
                        ),
                        ("database_total", row["status_at"], row["created_at"]),
                    ):
                        command_durations[key].append((end - begin).total_seconds())
                browser_report = json.loads(
                    (args.output / "browser-report.json").read_text()
                )
                if len(command_rows) != browser_report["commands"]["count"] or any(
                    row["status"] != "applied"
                    or row["target_boot_id"]
                    != uuid.UUID(ledgers[row["spacecraft_id"]]["boot"])
                    for row in command_rows
                ):
                    raise RuntimeError("command_isolation_or_outcome_failure")
                report.update(
                    ledgers=ledgers,
                    command_database_seconds={
                        key: percentiles(value)
                        for key, value in command_durations.items()
                    },
                    browser=browser_report,
                    query_plans=plans,
                    database_size_bytes=database_size,
                    database_growth_bytes=database_size - initial_database_size,
                    elapsed_seconds=elapsed,
                    sender_wall_seconds={
                        identity: sender_finished[identity] - t0
                        for identity in identities
                    },
                    max_clock_drift_seconds=drift,
                    max_guest_suspend_delta_seconds=suspend_delta,
                    max_host_guest_elapsed_error_seconds=native_elapsed_error,
                    utc_measurements_qualified=raw_utc_drift <= 0.01,
                    raw_utc_drift_seconds=raw_utc_drift,
                    measurement_clock=CLOCK_NAME,
                    short_clock_qualification=qualification,
                    host_clock_link=vars(raw_link),
                    adjusted_clock_host_link=vars(adjusted_link),
                )
            for child in reversed(list(children.values())):
                await stop(child)
            await asyncio.gather(*drains)
            metrics = summaries["collector"]["metrics"]
            if any(
                summaries[identity]["generated"] != count
                or summaries[identity]["frames_sent"] != count
                or summaries[identity]["dropped_telemetry"] != 0
                or summaries[identity].get("pacing_clock") != CLOCK_NAME
                or abs(
                    summaries[identity].get("generation_elapsed_us", 0) / 1_000_000
                    - seconds
                )
                > 0.25
                for identity in identities
            ):
                raise RuntimeError("sender_ledger_failure")
            if (
                metrics.get("samples_saved") != count * craft_count
                or len(latency["transaction"]) != count * craft_count
                or summaries["collector"]["diagnostic_drops"] != 0
            ):
                raise RuntimeError("collector_measurement_incomplete")
            if any(
                metrics.get(key, 0)
                for key in (
                    "protocol_rejections",
                    "telemetry_gaps",
                    "storage_duplicates",
                    "telemetry_duplicates",
                    "telemetry_storage_failures",
                )
            ):
                raise RuntimeError("healthy_integrity_failure")
            (args.output / "resources.json").write_text(json.dumps(resource_rows))
            (args.output / "wire-command-timing.json").write_text(json.dumps(wire))
            writes = {
                event["command_id"]: event["raw_monotonic_seconds"]
                for event in reversed(wire)
                if event["event"] == "command_wire_written"
            }
            applied_roundtrips = [
                event["raw_monotonic_seconds"] - writes[event["command_id"]]
                for event in wire
                if event["event"] == "command_wire_ack"
                and event["status"] == "applied"
                and event["command_id"] in writes
            ]
            if len(applied_roundtrips) != report["browser"]["commands"]["count"] or any(
                value < 0 for value in applied_roundtrips
            ):
                raise RuntimeError("command_wire_measurement_incomplete")
            report["command_wire_write_to_applied_ack_seconds"] = percentiles(
                applied_roundtrips
            )
            browser_timing = report["browser"].get("timing", {})
            browser_clock_qualified = (
                browser_timing.get("native_host", False)
                if args.host_node
                else adjusted_link.qualified
            )
            timing_qualified = raw_link.qualified and browser_clock_qualified
            report.update(
                accepted=timing_qualified or args.profile == "smoke",
                timing_qualified=timing_qualified,
                browser_clock_qualified=browser_clock_qualified,
                hz=hz,
                spacecraft_count=craft_count,
                requested_duration_seconds=seconds,
                expected_readings=count * craft_count,
                latency_seconds={
                    key: (
                        percentiles(value)
                        if key != "envelope_to_commit" or raw_utc_drift <= 0.01
                        else {
                            "count": len(value),
                            "qualified": False,
                            "reason": "UTC adjusted during workload; use frame-to-commit monotonic timing",
                        }
                    )
                    for key, value in latency.items()
                },
                sender_summaries={
                    identity: summaries[identity] for identity in identities
                },
                collector=summaries["collector"],
                peak_combined_sampled_mib=max(
                    row["combined_sampled_mib"] for row in resource_rows
                ),
                peak_process_resources={
                    label: {
                        key: max(
                            row["processes"].get(label, {}).get(key, 0)
                            for row in resource_rows
                        )
                        for key in ("rss_kib", "cpu_seconds")
                    }
                    for label in children
                    if label != "replay"
                },
                browser_samples=browser_samples,
                database_sampling_adapter="native_host_file"
                if args.docker_samples
                else "docker_subprocess",
                max_database_sample_age_seconds=max(
                    row.get("database_sample_age_seconds", 0) for row in resource_rows
                ),
                environment={
                    "kernel": platform.release(),
                    "python": sys.version.split()[0],
                    "cpus_visible": os.cpu_count(),
                    "cpu_model": next(
                        (
                            line.split(":", 1)[1].strip()
                            for line in Path("/proc/cpuinfo").read_text().splitlines()
                            if line.startswith("model name")
                        ),
                        "unknown",
                    ),
                    "meminfo": Path("/proc/meminfo").read_text().splitlines()[:3],
                },
                finished_utc=datetime.now(UTC).isoformat(),
            )
            report["performance_targets"] = performance_targets(report)
            report["accepted"] = report["accepted"] and all(
                report["performance_targets"].values()
            )
            (args.output / "latencies.json").write_text(json.dumps(latency))
    except BaseException as exc:
        report["error_type"] = type(exc).__name__
        report["accepted"] = False
        # Preserve bounded observations on failed runs without presenting them
        # as a completed profile or inventing final process counters.
        report["partial_observations"] = {
            "saved_event_count": len(latency["frame_to_commit"]),
            "resource_sample_count": len(resource_rows),
        }
        (args.output / "partial-latencies.json").write_text(json.dumps(latency))
        (args.output / "partial-resources.json").write_text(json.dumps(resource_rows))
        raise
    finally:
        if browser_server is not None:
            await browser_server.close()
        for child in reversed(list(children.values())):
            await stop(child)
        await asyncio.gather(*drains, return_exceptions=True)
        await db.close()
        redacted = json.dumps(diagnostics)
        for value in (
            password,
            capability,
            *tokens.values(),
            target.render_as_string(hide_password=False),
            browser_server.endpoint if browser_server else "unused-no-browser-server",
        ):
            redacted = redacted.replace(value, "[redacted]")
        (args.output / "diagnostics.json").write_text(redacted)
        try:
            if created:
                with admin.connect() as connection:
                    connection.connection.driver_connection.execute(
                        sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                    )
            report["cleanup_complete"] = all(
                child.returncode is not None for child in children.values()
            ) and (
                browser_server is None or browser_server.process.returncode is not None
            )
            if not report["cleanup_complete"]:
                raise RuntimeError("orphaned_benchmark_process")
        except BaseException as exc:
            report.update(
                accepted=False,
                cleanup_complete=False,
                teardown_error_type=type(exc).__name__,
            )
            raise
        finally:
            admin.dispose()
            (args.output / "report.json").write_text(json.dumps(report, indent=2))
    print(
        json.dumps(
            {
                "event": "benchmark_complete",
                "profile": args.profile,
                "readings": report["expected_readings"],
                "accepted": report["accepted"],
            }
        ),
        flush=True,
    )
    if not report["accepted"]:
        raise RuntimeError(
            "workload retained but acceptance targets or clock qualification failed"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--node", default="node")
    parser.add_argument(
        "--host-node",
        help="Native Windows Node executable exposed through WSL interoperability",
    )
    parser.add_argument("--clock-qualification", type=Path)
    parser.add_argument(
        "--docker", default=shutil.which("docker.exe") or shutil.which("docker")
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--docker-samples", type=Path)
    args = parser.parse_args()
    args.binary = args.binary.resolve(strict=True)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
