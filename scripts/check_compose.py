"""Check Compose expansion without starting Docker or exposing a real secret."""

import json
import os
import subprocess
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    command = [
        "docker",
        "compose",
        "--env-file",
        str(root / ".env.example"),
        "-f",
        str(root / "infrastructure" / "compose.yaml"),
        "config",
        "--format",
        "json",
    ]
    environment = dict(os.environ, AEGIS_POSTGRES_PASSWORD="synthetic-validation-only")
    result = subprocess.run(
        command, env=environment, check=True, capture_output=True, text=True, timeout=30
    )
    service = json.loads(result.stdout)["services"]["postgres"]
    ports = service["ports"]
    if len(ports) != 1 or ports[0]["host_ip"] != "127.0.0.1":
        raise RuntimeError("Database port is not loopback-only")
    environment["AEGIS_POSTGRES_PASSWORD"] = ""
    failure = subprocess.run(
        command, env=environment, capture_output=True, text=True, timeout=30
    )
    if failure.returncode == 0:
        raise RuntimeError("Missing database password was not rejected")
    print("Compose passed: loopback-only database and mandatory password")


if __name__ == "__main__":
    main()
