"""Run installed checks; does not install tools or reset development data."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, help="Existing Linux CMake build")
    parser.add_argument("--dashboard", action="store_true")
    args = parser.parse_args()
    check_environment = os.environ.copy()
    commands = [
        [sys.executable, "-m", "ruff", "check", "ground_station", "scripts"],
        [
            sys.executable,
            "-m",
            "ruff",
            "format",
            "--check",
            "ground_station",
            "scripts",
        ],
        [sys.executable, "-m", "mypy", "ground_station/src"],
        [sys.executable, "-m", "pytest", "ground_station/tests"],
        [sys.executable, "scripts/check_repository.py"],
    ]
    if args.build_dir:
        build = args.build_dir.resolve(strict=True)
        check_environment.update(
            AEGIS_PROTOCOL_BINARY=str(build / "simulator" / "aegis-protocol"),
            AEGIS_SIMULATOR_BINARY=str(build / "simulator" / "aegis-simulator"),
        )
        commands = [
            ["cmake", "--build", str(build), "--parallel", "2"],
            ["ctest", "--test-dir", str(build), "--output-on-failure"],
            [
                sys.executable,
                "scripts/check_simulator_cli.py",
                str(build / "simulator" / "aegis-simulator"),
            ],
            [
                sys.executable,
                "scripts/check_spacecraft_cli.py",
                str(build / "simulator" / "aegis-simulator"),
            ],
            [
                sys.executable,
                "scripts/check_telemetry_link.py",
                "--binary",
                str(build / "simulator" / "aegis-simulator"),
            ],
        ] + commands
    for command in commands:
        subprocess.run(
            command, cwd=ROOT, env=check_environment, check=True, timeout=600
        )
    if args.dashboard:
        npm = "npm.cmd" if os.name == "nt" else "npm"
        for task in ("check", "test", "build"):
            subprocess.run(
                [npm, "run", task], cwd=ROOT / "dashboard", check=True, timeout=300
            )


if __name__ == "__main__":
    main()
