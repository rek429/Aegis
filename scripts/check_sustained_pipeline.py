"""Wall-paced model-to-HTTP integrity profiles in isolated disposable databases."""

import argparse
import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime
from collections import Counter, deque
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine, select

from aegis_ground.runtime import environment
from aegis_ground.storage import Database, database_url, migrate, telemetry
from check_pipeline import ROOT, free_port, stop


def resources(pid: int) -> dict:
    """Linux process RSS and cumulative user+system CPU, not host/container totals."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        rss = next(
            int(line.split()[1])
            for line in status.splitlines()
            if line.startswith("VmRSS:")
        )
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return {
            "rss_kib": rss,
            "cpu_seconds": (int(fields[11]) + int(fields[12]))
            / os.sysconf("SC_CLK_TCK"),
        }
    except (OSError, StopIteration, ValueError):
        return {}


async def profile(binary: Path, values: dict[str, str], hz: int, count: int) -> dict:
    source = database_url(values["AEGIS_DATABASE_URL"])
    name = "aegis_test_" + uuid.uuid4().hex
    target = source.set(database=name)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    children: dict[str, asyncio.subprocess.Process] = {}
    readers: list[asyncio.Task] = []
    samples: list[float] = []
    api_times: list[float] = []
    summaries: dict[str, dict] = {}
    counters: Counter[str] = Counter()
    peaks: dict[str, dict] = {}
    ready = asyncio.Event()
    diagnostics: deque[str] = deque(maxlen=8)
    port, api_port = free_port(), free_port()
    while port == api_port:
        api_port = free_port()
    env = dict(os.environ, **values)
    env.update(
        AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
        AEGIS_TELEMETRY_PORT=str(port),
        AEGIS_API_PORT=str(api_port),
    )
    created = False
    db = Database(target)
    started = time.monotonic()
    started_wall = time.time()
    start_utc = datetime.now(UTC).isoformat()
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)

        async def spawn(label: str, *args: str) -> asyncio.subprocess.Process:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=ROOT,
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            children[label] = process

            async def drain() -> None:
                assert process.stderr is not None
                async for line in process.stderr:
                    if len(line) > 4096:
                        raise RuntimeError("diagnostic_exceeds_bound")
                    try:
                        event = json.loads(line)
                    except ValueError:
                        safe = line.decode(errors="replace")
                        for key in (
                            "AEGIS_DATABASE_URL",
                            "AEGIS_SPACECRAFT_TOKEN",
                            "AEGIS_POSTGRES_PASSWORD",
                        ):
                            if values.get(key):
                                safe = safe.replace(values[key], "[redacted]")
                        diagnostics.append(safe.strip())
                        continue  # Uvicorn's fixed startup/shutdown diagnostics.
                    if event.get("event") == "collector_ready":
                        ready.set()
                    if event.get("event") == "telemetry_received":
                        if len(samples) >= count:
                            raise RuntimeError("excess_telemetry_events")
                        samples.append(event["receipt_to_sink_seconds"])
                    if event.get("event") in {"collector_stopped", "stream_complete"}:
                        summaries[label] = event

            readers.append(asyncio.create_task(drain()))
            return process

        await spawn("collector", sys_executable(), "-m", "aegis_ground", "--collect")
        try:
            await asyncio.wait_for(ready.wait(), 30)
        except TimeoutError as exc:
            raise RuntimeError(
                "collector_startup_failed: " + "; ".join(diagnostics)
            ) from exc
        await spawn(
            "api", sys_executable(), "-m", "aegis_ground", "--api", "--test-read-api"
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{api_port}",
            timeout=5,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=2, max_keepalive_connections=2, keepalive_expiry=2
            ),
        ) as http:

            async def get(path: str) -> httpx.Response:
                for attempt in range(2):
                    try:
                        return await http.get(path)
                    except httpx.TransportError:
                        counters["http_transport_failures"] += 1
                        if attempt:
                            raise
                        counters["http_request_retries"] += 1
                        await asyncio.sleep(0.1)
                raise AssertionError("unreachable")

            async with asyncio.timeout(10):
                while True:
                    try:
                        if (await get("/api/v1/health/ready")).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.1)
            send_start = time.monotonic()
            send_start_wall = time.time()
            send_start_boot = time.clock_gettime(time.CLOCK_BOOTTIME)
            max_wall_clock_offset = 0.0
            max_guest_suspend_delta = 0.0
            progress_at = send_start
            sender = await spawn(
                "simulator",
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--samples",
                str(count),
                "--telemetry-hz",
                str(hz),
            )
            async with asyncio.timeout(count / hz + 30):
                while sender.returncode is None:
                    elapsed = time.monotonic() - send_start
                    max_wall_clock_offset = max(
                        max_wall_clock_offset,
                        abs((time.time() - send_start_wall) - elapsed),
                    )
                    max_guest_suspend_delta = max(
                        max_guest_suspend_delta,
                        time.clock_gettime(time.CLOCK_BOOTTIME)
                        - send_start_boot
                        - elapsed,
                    )
                    if max_guest_suspend_delta > 5:
                        raise RuntimeError(
                            "guest_suspend_invalidates_sustained_profile"
                        )
                    for label, child in children.items():
                        observation = resources(child.pid)
                        previous = peaks.setdefault(label, {})
                        for key, value in observation.items():
                            previous[key] = max(previous.get(key, 0), value)
                        if label != "simulator" and child.returncode is not None:
                            raise RuntimeError("pipeline_process_exited")
                    tick = time.monotonic()
                    response = await get("/api/v1/spacecraft/AEGIS-SAT-001/latest")
                    api_times.append(time.monotonic() - tick)
                    if response.status_code not in (200, 404):
                        raise RuntimeError("unexpected_api_failure")
                    if time.monotonic() - progress_at >= 60:
                        print(
                            json.dumps(
                                {
                                    "event": "sustained_progress",
                                    "rate_hz": hz,
                                    "validated_saved_events": len(samples),
                                }
                            ),
                            flush=True,
                        )
                        progress_at = time.monotonic()
                    await asyncio.sleep(min(1.0, count / hz))
            generation_and_drain_seconds = time.monotonic() - send_start
            if sender.returncode != 0:
                raise RuntimeError("sender_failed")
            async with asyncio.timeout(10):
                while (
                    len(await db.history("AEGIS-SAT-001", 1)) != 1
                    or (await db.latest("AEGIS-SAT-001"))["telemetry_sequence"] != count
                ):
                    await asyncio.sleep(0.05)
            # Verify every stored payload against an independent, unpaced replay.
            baseline = await asyncio.create_subprocess_exec(
                str(binary),
                "--simulate",
                "--steps",
                str(count * 10 // hz),
                "--telemetry-hz",
                str(hz),
                cwd=ROOT,
                stdout=asyncio.subprocess.PIPE,
            )
            children["replay"] = baseline
            assert baseline.stdout is not None
            matched = 0
            boots: set[str] = set()
            async with db.engine.connect() as connection:
                result = await connection.stream(
                    select(telemetry)
                    .order_by(telemetry.c.telemetry_sequence)
                    .execution_options(yield_per=500)
                )
                async for row in result.mappings():
                    line = await asyncio.wait_for(baseline.stdout.readline(), 5)
                    reference = json.loads(line)
                    del reference["spacecraft_id"]
                    matched += 1
                    if (
                        row["telemetry_sequence"] != matched
                        or row["payload"] != reference
                    ):
                        raise RuntimeError("stored_model_or_sequence_mismatch")
                    boots.add(str(row["boot_id"]))
            if (
                await baseline.stdout.read(1)
                or await baseline.wait()
                or matched != count
                or len(boots) != 1
            ):
                raise RuntimeError("incomplete_or_duplicate_ledger")
            # Walk every row through the real HTTP pagination contract too.
            cursor = ""
            ids: set[int] = set()
            while True:
                response = await get(
                    "/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=500" + cursor
                )
                response.raise_for_status()
                page = response.json()
                for item in page["items"]:
                    if item["id"] in ids:
                        raise RuntimeError("duplicate_http_page_row")
                    ids.add(item["id"])
                if page["next_before_id"] is None:
                    break
                cursor = f"&before_id={page['next_before_id']}"
            if len(ids) != count:
                raise RuntimeError("http_ledger_incomplete")
        for child in reversed(list(children.values())):
            await stop(child)
        await asyncio.gather(*readers)
        sender_result = summaries.get("simulator", {})
        collector_result = summaries.get("collector", {})
        metrics = collector_result.get("metrics", {})
        if (
            sender_result.get("generated") != count
            or metrics.get("samples_saved") != count
            or len(samples) != count
        ):
            raise RuntimeError("diagnostic_ledger_incomplete")
        with admin.connect() as connection:
            size = connection.exec_driver_sql(
                "SELECT pg_database_size(%s)", (name,)
            ).scalar_one()
        return {
            "started_utc": start_utc,
            "finished_utc": datetime.now(UTC).isoformat(),
            "rate_hz": hz,
            "expected": count,
            "sampling": "k=1..N; t=k/rate; no t=0 sample",
            "generation_and_drain_seconds": generation_and_drain_seconds,
            "elapsed_seconds": time.monotonic() - started,
            "wall_elapsed_seconds": time.time() - started_wall,
            "max_wall_vs_monotonic_offset_seconds": max_wall_clock_offset,
            "max_guest_suspend_delta_seconds": max_guest_suspend_delta,
            "harness_counters": dict(counters),
            "generated": sender_result["generated"],
            "transmitted_local_socket": sender_result["frames_sent"],
            "received_valid_telemetry_frames": metrics.get(
                "telemetry_frames_received", 0
            ),
            "accepted": metrics.get("telemetry_received", 0),
            "persisted": matched,
            "duplicates": metrics.get("telemetry_duplicates", 0)
            + metrics.get("wire_duplicates", 0)
            + metrics.get("storage_duplicates", 0),
            "rejected_connections": metrics.get("protocol_rejections", 0),
            "missing_generated_ids": count - matched,
            "sender": sender_result,
            "collector": collector_result,
            "sink_latency_seconds": percentiles(samples),
            "http_latest_latency_seconds": percentiles(api_times),
            "process_peak_sampled_resources": peaks,
            "resource_sampling_seconds": 1,
            "database_size_bytes": size,
            "verification": "all durable payloads matched independent model replay; all rows paginated through HTTP",
        }
    finally:
        for child in reversed(list(children.values())):
            await stop(child)
        await asyncio.gather(*readers, return_exceptions=True)
        await db.close()
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()


def percentiles(values: list[float]) -> dict:
    ordered = sorted(values)
    return (
        {
            "count": len(values),
            **{
                key: ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))]
                for key, fraction in (
                    ("p50", 0.5),
                    ("p95", 0.95),
                    ("p99", 0.99),
                    ("max", 1.0),
                )
            },
        }
        if ordered
        else {"count": 0}
    )


def sys_executable() -> str:
    import sys

    return sys.executable


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument(
        "--profile", choices=("smoke", "baseline", "soak", "both"), default="both"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output_already_exists")
    values = environment(args.env_file)
    profiles = {
        "smoke": [(10, 20)],
        "baseline": [(1, 600)],
        "soak": [(10, 18000)],
        "both": [(1, 600), (10, 18000)],
    }[args.profile]
    revision = await asyncio.create_subprocess_exec(
        "git", "rev-parse", "HEAD", stdout=asyncio.subprocess.PIPE
    )
    commit, _ = await revision.communicate()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for hz, _ in profiles:
        if args.output.with_name(
            args.output.stem + f"-{hz}hz" + args.output.suffix
        ).exists():
            parser.error("profile_output_already_exists")

    async def checked_profile(hz: int, count: int) -> dict:
        try:
            result = await asyncio.wait_for(
                profile(args.binary.resolve(strict=True), values, hz, count),
                timeout=count / hz + 90,
            )
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "event": "sustained_failed",
                        "rate_hz": hz,
                        "error_type": type(exc).__name__,
                    }
                ),
                flush=True,
            )
            raise
        destination = args.output.with_name(
            args.output.stem + f"-{hz}hz" + args.output.suffix
        )
        with destination.open("x", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2)
        print(
            json.dumps(
                {
                    "event": "sustained_completed",
                    "rate_hz": hz,
                    "persisted": result["persisted"],
                }
            ),
            flush=True,
        )
        return result

    results = await asyncio.gather(
        *(checked_profile(hz, count) for hz, count in profiles)
    )
    report = {
        "revision": commit.decode().strip(),
        "profiles_run_concurrently": len(profiles) > 1,
        "results": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    for result in results:
        print(
            json.dumps(
                {
                    key: result[key]
                    for key in (
                        "rate_hz",
                        "expected",
                        "persisted",
                        "missing_generated_ids",
                        "generation_and_drain_seconds",
                    )
                }
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
