"""Unslewed elapsed measurements; protocol UTC and asyncio deadlines stay separate."""

import sys
import time

CLOCK_NAME = (
    "QueryPerformanceCounter" if sys.platform == "win32" else "CLOCK_MONOTONIC_RAW"
)


def elapsed_time() -> float:
    if sys.platform == "win32":
        return time.perf_counter()
    # Fail explicitly if the deployed Linux kernel lacks this required clock.
    return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
