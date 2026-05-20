"""Compare sampled host elapsed time with bracketed guest observations, never UTC."""

import math
import argparse
import json
import time
from dataclasses import dataclass
from pathlib import Path


def short_qualification(path: Path) -> dict:
    if path.stat().st_size > 100_000:
        raise ValueError("clock_qualification_file_bound")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if len(rows) != 19:
        raise ValueError("three_clock_intervals_required")
    if [row["guest"]["index"] for row in rows] != list(range(19)):
        raise ValueError("clock_sample_order_invalid")
    boots = {row["guest"].get("kernel_boot_id") for row in rows}
    if len(boots) != 1:
        raise ValueError("clock_qualification_mixed_boots")
    for row in rows:
        if not all(
            math.isfinite(row[key])
            for key in ("host_stopwatch", "host_interrupt", "host_tick", "host_utc")
        ) or not all(
            math.isfinite(row["guest"][key]) for key in ("raw", "monotonic", "boot")
        ):
            raise ValueError("invalid_qualification_clock")
    for before, after in zip(rows[:-1], rows[1:], strict=True):
        if any(
            after[key] <= before[key]
            for key in ("host_stopwatch", "host_interrupt", "host_tick")
        ) or any(
            after["guest"][key] <= before["guest"][key]
            for key in ("raw", "monotonic", "boot")
        ):
            raise ValueError("clock_sample_went_backwards")
    intervals = []
    for start in (0, 6, 12):
        before, after = rows[start], rows[start + 6]
        host = after["host_stopwatch"] - before["host_stopwatch"]
        raw = after["guest"]["raw"] - before["guest"]["raw"]
        adjusted = after["guest"]["monotonic"] - before["guest"]["monotonic"]
        interrupt = after["host_interrupt"] - before["host_interrupt"]
        tick = after["host_tick"] - before["host_tick"]
        if not all(
            math.isfinite(value) for value in (host, raw, adjusted, interrupt, tick)
        ):
            raise ValueError("invalid_qualification_clock")
        sample_errors = [
            (row["guest"]["raw"] - before["guest"]["raw"])
            - (row["host_stopwatch"] - before["host_stopwatch"])
            for row in rows[start : start + 7]
        ]
        passed = (
            60 <= host <= 120
            and max(map(abs, sample_errors)) <= 0.1
            and max(abs(interrupt - host), abs(tick - host), abs(tick - interrupt))
            <= 0.05
        )
        intervals.append(
            {
                "host_seconds": host,
                "raw_error_seconds": raw - host,
                "maximum_sample_error_seconds": max(map(abs, sample_errors)),
                "adjusted_error_seconds": adjusted - host,
                "adjusted_passed": abs(adjusted - host) <= 0.1,
                "passed": passed,
            }
        )
    if not all(value["passed"] for value in intervals):
        raise RuntimeError("short_raw_clock_qualification_failed")
    age = time.time() - rows[-1]["host_utc"]
    if not -5 <= age <= 21600:
        raise RuntimeError("clock_qualification_stale")
    boot = rows[0]["guest"].get("kernel_boot_id")
    if (
        boot is not None
        and boot != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    ):
        raise RuntimeError("clock_qualification_different_boot")
    return {
        "accepted": True,
        "source": "CLOCK_MONOTONIC_RAW",
        "kernel_boot_id": boot,
        "maximum_error_seconds": 0.1,
        "host_clock_agreement_seconds": 0.05,
        "intervals": intervals,
        "last_host_tick": rows[-1]["host_tick"],
    }


@dataclass
class HostClockLink:
    last_native: float | None = None
    last_poll: float | None = None
    last_change: float | None = None
    anchor_native: float | None = None
    anchor_lower: float = 0
    anchor_upper: float = 0
    max_error_seconds: float = 0
    max_bracket_seconds: float = 0
    comparisons: int = 0

    def observe(self, native: float, before: float, after: float) -> None:
        if (
            not all(math.isfinite(value) for value in (native, before, after))
            or after < before
        ):
            raise ValueError("invalid_clock_observation")
        if self.last_native is not None and native < self.last_native:
            raise RuntimeError("native_clock_restarted")
        if self.last_poll is not None and before < self.last_poll:
            raise RuntimeError("guest_clock_went_backwards")
        if (
            native == self.last_native
            and self.last_change is not None
            and after - self.last_change > 20
        ):
            raise RuntimeError("native_clock_stalled")
        if self.last_native is not None and native != self.last_native:
            assert self.last_poll is not None
            lower, upper = self.last_poll, after
            self.max_bracket_seconds = max(self.max_bracket_seconds, upper - lower)
            if self.anchor_native is None:
                self.anchor_native = native
                self.anchor_lower, self.anchor_upper = lower, upper
            else:
                host_elapsed = native - self.anchor_native
                minimum = lower - self.anchor_upper
                maximum = upper - self.anchor_lower
                # Both endpoints must meet the bound: uncertainty cannot hide drift.
                self.max_error_seconds = max(
                    self.max_error_seconds,
                    abs(host_elapsed - minimum),
                    abs(host_elapsed - maximum),
                )
                self.comparisons += 1
        if native != self.last_native:
            self.last_change = after
        self.last_native, self.last_poll = native, after

    @property
    def qualified(self) -> bool:
        return (
            self.comparisons > 0
            and self.max_error_seconds <= 5
            and self.max_bracket_seconds <= 2.5
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("samples", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError("qualification_report_already_exists")
    try:
        report = short_qualification(args.samples)
    except (ValueError, RuntimeError) as error:
        args.output.write_text(
            json.dumps({"accepted": False, "error": str(error)}, indent=2)
        )
        raise
    args.output.write_text(json.dumps(report, indent=2))
    print(
        "Three raw-clock intervals passed; adjusted-clock observations are retained separately"
    )


if __name__ == "__main__":
    main()
