"""Verify actual physics telemetry, deterministic replay, and CLI failure cases."""

import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def reject_constant(value: str) -> None:
    raise ValueError(f"Nonstandard JSON number: {value}")


def main() -> None:
    binary = Path(sys.argv[1]).resolve(strict=True)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(binary), "--simulate", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def readings(result: subprocess.CompletedProcess[str]) -> list[dict]:
        require(result.returncode == 0, f"Simulation failed: {result.stderr}")
        return [
            json.loads(line, parse_constant=reject_constant)
            for line in result.stdout.splitlines()
        ]

    args = ("--config", "simulator/config/default.conf", "--steps", "6000")
    baseline = run(*args)
    samples = readings(baseline)
    require(len(samples) == 600, "Expected exactly 600 samples after 6000 fixed steps")
    require(
        run(*args).stdout == baseline.stdout, "Same config/seed changed output bytes"
    )
    alternate = readings(run(*args, "--seed", "43"))
    require(
        alternate[0]["solar_power_w"] != samples[0]["solar_power_w"],
        "Seed did not affect the configured panel calibration",
    )
    for index, row in enumerate(samples, 1):
        require(row["telemetry_sequence"] == index, "Nonconsecutive telemetry sequence")
        require(row["simulation_time_us"] == index * 1_000_000, "Incorrect sample time")
        require(row["spacecraft_id"] == "AEGIS-SAT-001", "Wrong spacecraft identity")
        require(0 <= row["battery_percent"] <= 100, "Invalid battery fraction")
        require(math.isfinite(row["temperature_c"]), "Nonfinite temperature")
        require(-90 <= row["latitude_deg"] <= 90, "Invalid latitude")
        require(-180 <= row["longitude_deg"] < 180, "Invalid longitude")
        require(
            math.isclose(
                row["solar_power_w"] + row["battery_power_w"],
                row["supplied_power_w"] + row["curtailed_power_w"],
                abs_tol=1e-9,
            ),
            "Electrical bus balance failed",
        )
    require(
        samples[0]["battery_percent"] != samples[-1]["battery_percent"],
        "Static battery",
    )
    require(
        samples[0]["temperature_c"] != samples[-1]["temperature_c"],
        "Static temperature",
    )
    require(
        samples[0]["longitude_deg"] != samples[-1]["longitude_deg"], "Static position"
    )
    fast = readings(run("--steps", "6000", "--telemetry-hz", "10"))
    require(len(fast) == 6000, "Incorrect 10 Hz sample count")
    for field in ("battery_percent", "temperature_c", "latitude_deg", "longitude_deg"):
        require(fast[-1][field] == samples[-1][field], "Reporting rate changed physics")
    orbit = readings(run("--steps", "6000", "--step-us", "1000000"))
    require(any(row["eclipsed"] for row in orbit), "No eclipse over a complete orbit")
    require(
        any(not row["eclipsed"] for row in orbit), "No sunlight over a complete orbit"
    )
    require(
        all(row["solar_power_w"] == 0 for row in orbit if row["eclipsed"]),
        "Eclipsed spacecraft generated solar power",
    )
    eclipse = readings(
        run("--config", "simulator/config/eclipse.conf", "--steps", "100")
    )
    require(
        eclipse[-1]["battery_percent"] < eclipse[0]["battery_percent"],
        "No eclipse discharge",
    )
    help_result = run("--help")
    require(
        help_result.returncode == 0 and "Usage:" in help_result.stdout, "Help failed"
    )
    invalid = [
        ("--steps", "0"),
        ("--steps", "100001"),
        ("--steps", "1"),
        ("--steps", "-1"),
        ("--steps", "1x"),
        ("--seed", "4294967296"),
        ("--seed", "-1"),
        ("--step-us", "0"),
        ("--step-us", "3000"),
        ("--telemetry-hz", "3"),
        ("--mode", "warp"),
        ("--config", "does-not-exist.conf"),
        ("--seed", "1", "--seed", "2"),
        ("--steps",),
        ("--unknown", "1"),
    ]
    for arguments in invalid:
        failure = run(*arguments)
        require(
            failure.returncode == 2 and not failure.stdout and bool(failure.stderr),
            f"Unsafe handling of invalid options: {arguments}",
        )
    with tempfile.TemporaryDirectory(prefix="aegis-config-") as directory:
        config = Path(directory) / "scenario.conf"
        for text in (
            "seed=1\nseed=2",
            "battery.initial_percent=nan",
            "attitude.w=0",
            "mode=nominal\nbattery.initial_percent=0",
            'spacecraft_id=unescaped"quote',
            "x" * 16_385,
        ):
            config.write_text(text, encoding="utf-8")
            failure = run("--config", str(config))
            require(
                failure.returncode == 2 and not failure.stdout,
                "Invalid config accepted",
            )
    print(
        "Spacecraft CLI passed: 600-sample replay, seed control, 10 Hz independence, "
        f"full orbit/eclipse, {len(invalid)} invalid options, 6 invalid config files"
    )
    first, last = samples[0], samples[-1]
    print(
        f"Actual 600-second baseline: battery {first['battery_percent']:.6f}% -> "
        f"{last['battery_percent']:.6f}%, temperature {first['temperature_c']:.6f} C -> "
        f"{last['temperature_c']:.6f} C, solar {first['solar_power_w']:.6f} W"
    )


if __name__ == "__main__":
    main()
