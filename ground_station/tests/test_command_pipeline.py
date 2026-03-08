import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_independent_api_collector_and_simulator_command_pipeline(tmp_path):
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
    output = tmp_path / "commands.json"
    result = subprocess.run(
        [
            sys.executable,
            "scripts/check_command_pipeline.py",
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
    assert result.returncode == 0, "Independent command workflow failed"
    report = json.loads(output.read_text())
    assert report["unique_commands"] == 7
    assert report["applied"] == 6 and report["rejected"] == 1
    assert report["physics_step_us"] == 100000
    assert report["verified_telemetry_rate_hz"] == 5
    assert report["verified_model_load_w"] == 8
    assert report["unauthorized_status"] == 401
    assert report["untrusted_origin_status"] == 403
