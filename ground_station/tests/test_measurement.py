"""Measurement correctness where unit mistakes would invalidate acceptance."""

import asyncio
import sys
import time
import uuid
from pathlib import Path

import pytest
from test_storage import sample

from aegis_ground.storage import Database, save_timing
from aegis_ground.timing import elapsed_time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from benchmark_system import (  # noqa: E402
    clock_offsets,
    mib,
    performance_targets,
    sampled_database,
)
from clock_qualification import HostClockLink, short_qualification  # noqa: E402


@pytest.mark.parametrize(
    "value,expected", [("1GiB", 1024), ("512MiB", 512), ("1024KiB", 1), ("1048576B", 1)]
)
def test_container_memory_units_do_not_understate_the_total(value, expected):
    assert mib(value) == expected


def test_elapsed_measurement_uses_unslewed_kernel_time():
    clock = (
        time.perf_counter
        if sys.platform == "win32"
        else lambda: time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
    )
    before = clock()
    observed = elapsed_time()
    after = clock()
    assert before <= observed <= after


def test_missing_raw_clock_is_not_silently_replaced(monkeypatch):
    def unavailable(*_):
        raise OSError("clock unavailable")

    monkeypatch.setattr(
        time,
        "perf_counter" if sys.platform == "win32" else "clock_gettime",
        unavailable,
    )
    with pytest.raises(OSError, match="clock unavailable"):
        elapsed_time()


def test_host_link_uses_observation_bounds_without_utc_extrapolation():
    link = HostClockLink()
    for host, before, after in (
        (100, 0, 0.01),
        (100, 0.98, 0.99),
        (101, 1, 1.01),
        (101, 1.98, 1.99),
        (102, 2, 2.01),
    ):
        link.observe(host, before, after)
    assert link.qualified
    assert link.max_error_seconds < 0.04


def test_host_counter_restart_cannot_reset_a_failed_measurement():
    link = HostClockLink()
    link.observe(100, 0, 0.01)
    with pytest.raises(RuntimeError, match="restarted"):
        link.observe(0, 1, 1.01)


def test_host_clock_requires_more_than_an_anchor():
    link = HostClockLink()
    link.observe(0, 0, 0.01)
    link.observe(1, 1, 1.01)
    assert not link.qualified


def test_ambiguous_sampling_gap_cannot_hide_clock_drift():
    link = HostClockLink()
    for observation in ((0, 0, 0.01), (1, 1, 1.01), (11, 11, 11.01)):
        link.observe(*observation)
    assert not link.qualified


def test_fresh_resource_rows_cannot_hide_a_stalled_host_counter():
    link = HostClockLink()
    link.observe(10, 0, 0.01)
    with pytest.raises(RuntimeError, match="stalled"):
        link.observe(10, 21, 21.01)


@pytest.mark.parametrize("fault", ["raw_drift", "mixed_boot", "nonfinite"])
def test_short_qualification_rejects_invalid_sample_inside_an_interval(tmp_path, fault):
    import json

    rows = [
        {
            "host_stopwatch": index * 10,
            "host_interrupt": index * 10,
            "host_tick": index * 10,
            "host_utc": time.time() - 180 + index * 10,
            "guest": {
                "index": index,
                "raw": index * 10,
                "monotonic": index * 10,
                "boot": index * 10,
                "kernel_boot_id": None,
            },
        }
        for index in range(19)
    ]
    if fault == "raw_drift":
        rows[3]["guest"]["raw"] += 0.101
    elif fault == "mixed_boot":
        rows[3]["guest"]["kernel_boot_id"] = "different"
    else:
        rows[3]["guest"]["raw"] = float("nan")
    path = tmp_path / "samples.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows))
    with pytest.raises((RuntimeError, ValueError)):
        short_qualification(path)


def test_native_database_sample_tolerates_partial_append(tmp_path):
    import json
    from datetime import UTC, datetime

    path = tmp_path / "samples.jsonl"
    value = {
        "sampled_utc": datetime.now(UTC).isoformat(),
        "MemUsage": "64MiB / 512MiB",
        "CPUPerc": "1.0%",
    }
    path.write_text(json.dumps(value) + '\n{"partial')
    assert sampled_database(path)["MemUsage"] == "64MiB / 512MiB"


def test_stale_database_sample_cannot_satisfy_memory_acceptance(tmp_path):
    path = tmp_path / "samples.jsonl"
    path.write_text(
        '{"sampled_utc":"2000-01-01T00:00:00Z","MemUsage":"1MiB / 512MiB"}\n'
    )
    with pytest.raises(RuntimeError, match="stale_database"):
        sampled_database(path)


def test_utc_adjustment_is_distinct_from_suspended_execution():
    assert clock_offsets(200, 208, 200) == (8, 0)
    assert clock_offsets(200, 230, 230) == (30, 30)


@pytest.mark.parametrize("limit", ["ingestion", "command", "memory"])
def test_acceptance_does_not_relax_original_strict_limits(limit):
    report = {
        "profile": "A",
        "latency_seconds": {"frame_to_commit": {"p95": 0.01}},
        "browser": {"commands": {"durable_application_seconds": {"p95": 0.2}}},
        "peak_combined_sampled_mib": 700,
    }
    assert all(performance_targets(report).values())
    if limit == "ingestion":
        report["latency_seconds"]["frame_to_commit"]["p95"] = 0.5
    elif limit == "command":
        report["browser"]["commands"]["durable_application_seconds"]["p95"] = 2
    else:
        report["peak_combined_sampled_mib"] = 3_000_000_000 / 1048576
    assert not all(performance_targets(report).values())


def test_save_commit_timings_are_task_local_across_three_spacecraft(isolated_database):
    async def scenario():
        database = Database(isolated_database)
        try:

            async def save(index):
                identity, boot = f"AEGIS-SAT-{index:03}", str(uuid.uuid4())
                await database.begin_stream(identity, boot)
                message = sample(boot, 1)
                message["spacecraft_id"] = identity
                assert await database.save(message)
                observation = save_timing.get()
                await asyncio.sleep(0)
                assert observation is save_timing.get()
                assert observation["transaction_seconds"] > 0
                assert observation["checkout_seconds"] >= 0
                assert str((await database.latest(identity))["boot_id"]) == boot
                return observation

            rows = await asyncio.gather(*(save(index) for index in range(1, 4)))
            assert len({id(row) for row in rows}) == 3
            assert save_timing.get() is None
        finally:
            await database.close()

    asyncio.run(scenario())
