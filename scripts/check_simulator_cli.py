"""Exercise the built diagnostic executable, including failure paths."""

import json
import subprocess
import sys
from pathlib import Path


def main() -> None:
    binary = Path(sys.argv[1]).resolve(strict=True)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(binary), *args], capture_output=True, text=True, timeout=10
        )

    result = run("--steps", "3", "--step-us", "7")
    expected = [{"tick": tick, "simulation_time_us": tick * 7} for tick in range(1, 4)]
    if (
        result.returncode
        or [json.loads(x) for x in result.stdout.splitlines()] != expected
    ):
        raise RuntimeError(f"Unexpected diagnostics: {result}")
    if run("--steps", "3", "--step-us", "7").stdout != result.stdout:
        raise RuntimeError("Diagnostics were not deterministic")
    help_result = run("--help")
    if help_result.returncode or "Usage:" not in help_result.stdout:
        raise RuntimeError("Help failed")
    invalid = [
        ("--steps", "0"),
        ("--steps", "-1"),
        ("--steps", "10001"),
        ("--step-us", "0"),
        ("--steps", "3x"),
        ("--steps", "1.5"),
        ("--steps", "+1"),
        ("--steps", ""),
        ("--steps", "99999999999999999999999"),
        ("--steps",),
        ("--unknown", "1"),
        ("--steps", "1", "--steps", "2"),
        ("--steps", "2", "--step-us", "9223372036854775807"),
    ]
    for arguments in invalid:
        failure = run(*arguments)
        if failure.returncode != 2 or failure.stdout or not failure.stderr:
            raise RuntimeError(f"Invalid arguments not rejected safely: {arguments}")
    print(
        f"Simulator CLI passed: diagnostics, determinism, help, {len(invalid)} failures"
    )


if __name__ == "__main__":
    main()
