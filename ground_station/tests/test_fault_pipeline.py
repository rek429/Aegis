import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_independent_fault_detection_and_recovery(tmp_path):
    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    database = os.environ.get("AEGIS_TEST_DATABASE_URL")
    if not binary or not database:
        pytest.skip("Set Linux simulator and explicit test database URL")
    config = tmp_path / "local.env"
    config.write_text(
        f"AEGIS_DATABASE_URL={database}\n"
        "AEGIS_SPACECRAFT_TOKEN=synthetic-command-pipeline-token-000000000\n",
        encoding="utf-8",
    )
    config.chmod(0o600)
    output = tmp_path / "faults.json"
    result = subprocess.run(
        [
            sys.executable,
            "scripts/check_fault_pipeline.py",
            "--binary",
            binary,
            "--env-file",
            str(config),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=110,
    )
    assert result.returncode == 0, "Independent fault workflow failed"
    report = json.loads(output.read_text())
    assert report["accepted"]
    assert report["generation_loss_alert_verified"]
    assert report["false_positive_types"] == []
    assert report["missed_detection_types"] == []
    assert all(item["final"]["status"] == "resolved" for item in report["alerts"])
    assert report["commands"]["uncertain"]["final"]["status"] == "unknown"
