"""Repeat the real-process failure experiment when Linux binaries/DB are enabled."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_real_database_disconnects_process_restarts_and_replay(tmp_path):
    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    database = os.environ.get("AEGIS_TEST_DATABASE_URL")
    if not binary or not database:
        pytest.skip("Set Linux simulator binary and explicit test database URL")
    config = tmp_path / "local.env"
    config.write_text(
        f"AEGIS_DATABASE_URL={database}\n"
        "AEGIS_SPACECRAFT_TOKEN=synthetic-recovery-test-token-00000000000\n",
        encoding="utf-8",
    )
    config.chmod(0o600)
    output = tmp_path / "recovery.json"
    result = subprocess.run(
        [
            sys.executable,
            "scripts/check_recovery_pipeline.py",
            "--binary",
            binary,
            "--env-file",
            str(config),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=135,
    )
    # Diagnostics may reference connection settings; don't echo them on failure.
    assert result.returncode == 0, "Real-process recovery experiment failed"
    report = json.loads(output.read_text())
    assert report["generated"] == 330
    assert 0 < report["persisted"] < 330
    assert report["missing_generated_ids"] == 330 - report["persisted"]
    assert report["fresh_durable_recovery_seconds"] < 10
    metrics = report["collector_summaries"][-1]["metrics"]
    assert metrics["telemetry_duplicates"] >= 1
    assert metrics["out_of_order"] >= 1
    assert metrics["telemetry_storage_failures"] >= 1
    assert (
        report["sequence_observed_after_collector_restart"]
        > report["sequence_before_collector_crash"]
    )
    assert report["collector_summaries"][-1]["storage_metrics"]["retries"] >= 1
