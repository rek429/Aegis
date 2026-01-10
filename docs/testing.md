# Testing strategy

Test pure simulation separately from wall-clock scheduling and sockets. Clock tests
must run instantly without sleeping. Later cross-language protocol tests use shared
valid/invalid fixtures and actual loopback sockets. PostgreSQL tests must run against
a disposable database with an explicit test marker; never reset development data.

Commands require failure tests for lost accepted/applied ACKs, duplicate IDs with
conflicting payloads, expiry while queued, collector crash during send, and new
simulator boot. Network tests cover split/coalesced frames, invalid UTF-8, huge
lengths, stalled header/body, silent loss, queue pressure, and reconnects. Phase 8
adds role/session/CSRF tests; local capability restrictions are tested before P5.

The prototype's acceptance test is a real C++ -> TCP -> collector -> PostgreSQL ->
HTTP path. A mock-only UI test cannot establish this. Final browser tests operate
the actual simulator; synthetic fixtures remain useful for targeted UI cases.

## Current checks

See development setup for installation. From the repository root:

```bash
cmake --preset debug -B /tmp/aegis-build-debug
cmake --build /tmp/aegis-build-debug --parallel 2
ctest --test-dir /tmp/aegis-build-debug --output-on-failure
python scripts/check_simulator_cli.py /tmp/aegis-build-debug/simulator/aegis-simulator
python scripts/check_spacecraft_cli.py /tmp/aegis-build-debug/simulator/aegis-simulator
python -m ruff check ground_station scripts
python -m ruff format --check ground_station scripts
python -m mypy ground_station/src
python -m pytest ground_station/tests
python scripts/check_repository.py
```

The CLI test checks exact diagnostic output and rejection of malformed, zero,
negative, excessive and overflowing inputs. Unit tests cover clock invariants,
accumulation, reset, and overflow without relying on release-disabled assertions.
The spacecraft CLI check parses strict JSON, verifies 600 generated samples,
replays identical seeds, changes the panel calibration seed, compares 1/10 Hz
physics endpoints, and exercises a complete orbit and eclipse scenario. C++ tests
cover model equations, energy conservation, bounds, thermal step refinement,
attitude, mode guards, and rollback on failed model advancement.
The repository check prevents tracked environments, planning, secrets by filename,
and build outputs, and validates local Markdown links. It is not a secret-content
scanner; a content/history scan is also required before publication.

Run `npm ci`, `npm run check`, and `npm run build` in `dashboard/`. The starter has
no operator behavior yet, so no placeholder component tests claim such coverage.
CI repeats C++/Python/dashboard checks. Remote CI is unverified until actually run.

For the installed Python checks together, run
`ground_station/.venv/Scripts/python.exe scripts/run_checks.py` on Windows.
Add `--dashboard` to include its checks; from a Linux Python environment with the
tools installed, `--build-dir /tmp/aegis-build-debug` also verifies C++.

## Later measurements

Profiles: 1 craft at 1 Hz for 10 minutes; 1 at 10 Hz for 30 minutes; 3 at 5 Hz for
10 minutes; controlled fault/outage runs. Record revision, OS/CPU/memory, dependency
versions, seed, duration, configuration, raw results, p50/p95/p99, sample counts,
dropped/rejected counts, and recovery times. Store generated output outside Git;
publish a small reproducible methodology and selected measured results.
Do not mix wall-clock stamps from separate processes to compute latency without a
defined clock basis. Report failed/missed samples alongside latency percentiles.
The long soak test is manual, not a requirement on every push.
