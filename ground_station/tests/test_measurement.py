"""Measurement correctness where unit mistakes would invalidate acceptance."""

import asyncio
import sys
import uuid
from pathlib import Path

import pytest
from test_storage import sample

from aegis_ground.storage import Database, save_timing

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from benchmark_system import (  # noqa: E402
    clock_offsets,
    mib,
    performance_targets,
    sampled_database,
)


@pytest.mark.parametrize(
    "value,expected", [("1GiB", 1024), ("512MiB", 512), ("1024KiB", 1), ("1048576B", 1)]
)
def test_container_memory_units_do_not_understate_the_total(value, expected):
    assert mib(value) == expected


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
