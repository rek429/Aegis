# Local test and benchmark results

These are observations from a local WSL2 laptop setup, not flight qualification
or guarantees for other machines. See [setup](../README.md#run-it-locally) for tool versions,
[testing](testing.md) for repeatable checks and the measurement notes below
for measurement boundaries.

## Tests

The November 30, 2026 suite passed 80 C++ tests in each of Debug, Release and
ASan/UBSan, 228 Python tests including PostgreSQL and C++ integration, and 15
frontend tests. Frontend lint, formatting, TypeScript and production builds passed
on Windows and in a fresh Linux installation. Ruff, mypy and C++ formatting passed.
That run emitted a Starlette TestClient compatibility warning. The developer lock
now includes the supported HTTPX2 test client; the existing HTTPX client used by
the other tests and integration scripts remains pinned separately.

A fresh installation exercised migrations, hidden-input administrator creation,
HTTPS login, the built dashboard and actual simulator telemetry. The HTTPS browser
check also covered role denial, commands, session recovery across API restart,
logout revocation and administrator audit access. This records local checks;
remote CI execution and native Linux host parity remain unverified.

The recorded [demo](demo.md) compared 612 stored readings with deterministic C++
replay, verified two resolved thermal alerts, and observed applied, rejected,
unknown and applied commands. Demo timing is not benchmark evidence.

## Qualified workloads

| Workload | One spacecraft, 10 Hz, 30 min | Three spacecraft, 5 Hz each, 10 min |
|---|---:|---:|
| Stored readings checked by replay and authenticated history | 18,000 | 9,000 |
| Browser commands with applied evidence | 100 | 100 |
| Frame-to-commit p95 | 20.855 ms | 35.690 ms |
| Browser-to-durable-application p95 | 377.269 ms | 385.908 ms |
| Combined sampled memory peak | 915.868 MiB | 966.838 MiB |
| Original tested revision | `452d195` | `69ae88b` |

These November 28 runs had no healthy telemetry gaps, duplicates or sender drops.
Every stored payload matched a separate deterministic replay. Command samples
occupied the initial active part of each workload; 100 observations do not imply
a statistical guarantee. The two-second dashboard cadence is separate from
command application latency. Coverage was 91.29% C++ lines, 92.53% Python statements
and 82.14% Python branches within the production-library scope: C++ library sources/instrumented headers
without CLI entrypoints, and Python package modules without empty initializers or
CLI entrypoints. Tests and third-party code were excluded.

WSL's adjusted clock failed independent host comparisons. The passing runs used
raw monotonic pacing and ingestion timing, plus native Windows browser timing.
A three-interval gate's worst raw-versus-host subsample error was 20.3 ms against
100 ms; long-run conservative elapsed-error bounds were 1.936 s and 2.052 s,
below the five-second limit. UTC-derived latency and earlier adjusted-clock runs
remain unqualified and are not included as passing results. Original tested revisions and earlier reports are retained in the local
history backup, outside the publication branch. Raw datasets remain local under
ignored `outputs/`. The table identifies the original measurements; rewriting
commit boundaries did not rerun or relabel them.

## Recovery and limits

Selected recovery boundaries met the ten-second target: TCP restoration to fresh
telemetry 1.039 s, collector crash to fresh telemetry 2.230 s, database restoration
1.321 s, API replacement with an existing session 2.925 s, simulator replacement
to a new boot 0.292 s, and WebSocket recovery 1.529 s. Physical cooling is not a
sub-ten-second claim. A lost acknowledgment became unknown after 3.324 s and was
not replayed into a new boot.

Fault injection deliberately lost data: of 1,169 generated readings, 60 were
suppressed, 488 dropped from bounded queues, 621 transmitted and 613 persisted.
The eight transmitted but unpersisted frames were part of the injected crash.
These runs are not described as loss-free.

API RSS grew during a 30-minute soak. A separate six-minute trace found bounded
caches, collectable objects and allocator retention, with no reported uncollectable
objects. That did not establish the complete cause of the RSS slope or prove
indefinite leak-free operation. No speculative production GC change was made.
Instrumented memory traces are diagnostic, not performance acceptance data.


## Repeating the measurements

Run benchmarks separately from instrumented tests. Build Release, install Linux
Playwright Chromium as described in [demo](demo.md), and keep PostgreSQL running.
Use a new output directory for each run:

```bash
python scripts/benchmark_system.py --profile B \
  --binary build/release/simulator/aegis-simulator --node /path/to/linux/node \
  --host-node '/mnt/c/Program Files/nodejs/node.exe' \
  --docker-samples outputs/database-samples.jsonl \
  --clock-qualification outputs/clock-samples.jsonl --output outputs/benchmark-B
```

Use C for three spacecraft, A for a ten-minute 1 Hz baseline, and `smoke` only to
check the harness. The 100 status commands do not mutate model state, preserving
independent deterministic payload replay. All stored rows are also checked through
authenticated cursor history. Raw output remains ignored and includes counters,
source revision, clock qualification, resource observations and cleanup status.

For WSL, first run `scripts/qualify_clocks.ps1 -OutputPath outputs/clock-samples.jsonl`
from PowerShell 7 with the correct `-Distribution` and Linux `-PythonPath`. Parse
that file with `python scripts/clock_qualification.py outputs/clock-samples.jsonl
--output outputs/clock-report.json`. Three 60–120-second intervals require raw/host
agreement within 100 ms and independent host counters within 50 ms. A gate must
come from the current kernel boot and be at most six hours old. Run the 60-second
`qualification` profile before long workloads. The native resource sampler,
`scripts/sample_database_resources.ps1`, must run concurrently for the experiment;
use `-OutputPath outputs/database-samples.jsonl -Seconds 2700` and select
`-DockerPath` explicitly if it is not on PATH. Pass its output file to
`--docker-samples`. An independent Windows Node driver times browser commands via
the bounded Linux browser bridge. Normal Linux-only timing is not a substitute for
this WSL qualification.

Frame-to-commit starts after a complete frame is read and ends after the durable
store returns. Browser-to-application includes the actual click, HTTPS and polling
for verified execution evidence; it is distinct from two-second DOM delivery.
Quantiles use the lower sorted order statistic at `floor((n-1)*q)`. Long runs reject
host/raw disagreement over five seconds or observation brackets over 2.5 seconds;
UTC-derived timing is excluded when its clock diverges. Run memory tracing and
failure injection separately, and report intentional loss rather than combining
failure runs with healthy completeness. Only owned test resources are removed.
