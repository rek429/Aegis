"""Read-only samples for three independent 60–120 second host comparisons."""

import argparse
import json
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--interval-seconds", type=int, choices=range(60, 121), default=60
    )
    args = parser.parse_args()
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    start = time.monotonic()
    for index in range(19):
        deadline = start + index * args.interval_seconds / 6
        while time.monotonic() < deadline:
            time.sleep(max(0, min(0.05, deadline - time.monotonic())))
        print(
            json.dumps(
                {
                    "index": index,
                    "monotonic": time.monotonic(),
                    "raw": time.clock_gettime(time.CLOCK_MONOTONIC_RAW),
                    "boot": time.clock_gettime(time.CLOCK_BOOTTIME),
                    "utc": time.time(),
                    "kernel_boot_id": boot,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
