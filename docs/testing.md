# Testing strategy

For executed whole-system datasets, clock qualifications, fault recovery, resource
analysis and final test counts, see Phase 9 verification.
Measurement procedure and core coverage describe
repeatable commands. Timing acceptance remains explicitly conditional on a stable
WSL clock; passing unit tests do not override that qualification.

Test pure simulation separately from wall-clock scheduling and sockets. Clock tests
must run instantly without sleeping. Cross-language protocol tests use shared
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

For the complete networking suite, set `AEGIS_PROTOCOL_BINARY` to the built
`simulator/aegis-protocol` and `AEGIS_SIMULATOR_BINARY` to the built
`simulator/aegis-simulator` before pytest. Without them, executable integration
cases explicitly skip. Set `AEGIS_TEST_DATABASE_URL` to a local
`postgresql+psycopg` URL with an `aegis_test_…` database name and a role permitted
to create disposable databases. Tests create unique databases, migrate them and
drop only those databases; never point tests at the development database.
The source of truth for environment names is the integration workflow.

The suite tests shared schema/parser parity (including duplicate keys, strict
integer syntax, invalid Unicode/timestamps and unsupported versions), split and
combined frames, stalled/truncated/oversized messages, handshake authentication,
boot retirement and restart, independent wire/telemetry sequence counters,
reconnection, heartbeats and a silent peer. Actual C++ processes continuously
transmit model snapshots. A delayed listener with a two-sample queue verifies
bounded overflow and physics determinism against a standalone model replay.
PostgreSQL tests cover transactional rollback, duplicate/conflicting content,
durable offsets, boot changes, bounded API queries and migration round trips.

Run the independent-process demonstrations from [networking](networking.md):
`scripts/check_telemetry_link.py` verifies memory collection;
`scripts/check_pipeline.py` verifies PostgreSQL storage and HTTP/API restart.
Both require an existing C++ binary, and the latter requires running PostgreSQL.
These short tests do not replace the real-time acceptance and soak profiles below.

Phase 4 recovery coverage includes a real local PostgreSQL connection fault
injector, collector crash/restart, API restart, simulator/new-boot restart,
bounded sender overflow and duplicate/decreasing-wire-sequence rejection. It
closes only the experiment's own proxied connections; it never stops the shared
database container. The experiment compares generated IDs with durable rows and
asserts fresh durable recovery within ten seconds. Volatile counters from a
killed collector are explicitly marked unobservable.

Freshness tests independently exercise a live connection without telemetry,
expired collector evidence, heartbeat renewal without newer telemetry and a
graceful disconnect. HTTP checks cover registered spacecraft, health, 404/405/422
responses, signed-64-bit cursor bounds, timezone-aware inclusive-start/exclusive-end
history filters and invalid ranges. Retry tests distinguish transient storage
errors from semantic failures. A failed-handshake regression checks that durable
offsets are restored before gap counting on a subsequent reconnect.

The explicit long-run acceptance command is `scripts/check_sustained_pipeline.py`;
see [operation and sampling methodology](networking.md#repeatable-verification).
Use its `smoke` profile to verify the harness quickly, then `baseline`, `soak`, or
`both` for real wall-paced runs. Each report compares every complete payload to
an independent model replay and traverses the durable ledger through HTTP pages.
The two long profiles may run concurrently in isolated databases; record this
shared-host contention when interpreting timing/resource measurements.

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

## Command verification

Phase 5 adds 12 C++ command-engine cases, durable intent/attempt/lifecycle tests,
local API authorization/input limits, real C++ ACK-loss/late-ACK/reconnect/boot and
database-fault cases, plus a real collector-process SIGKILL and an independent
API/collector/simulator demonstration. At Phase 5 completion the enabled suite had
69 C++ and 156 Python cases per selected build; all earlier cases remain. Command failure
injection drops only scoped test frames/connections and uses disposable databases.
See command verification for results and clocks/limits.

`scripts/check_command_pipeline.py` is the repeatable command acceptance command;
local command setup describes operation. It is also exercised by
enabled pytest and the prepared integration workflow. The separate local operator
token never appears in command arguments or logs. The simulator launch helper
strips AEGIS database/operator variables from its child environment.

## Later measurements

Profiles: 1 craft at 1 Hz for 10 minutes; 1 at 10 Hz for 30 minutes; 3 at 5 Hz for
10 minutes; controlled fault/outage runs. Record revision, OS/CPU/memory, dependency
versions, seed, duration, configuration, raw results, p50/p95/p99, sample counts,
dropped/rejected counts, and recovery times. Store generated output outside Git;
publish a small reproducible methodology and selected measured results.
Do not mix wall-clock stamps from separate processes to compute latency without a
defined clock basis. Report failed/missed samples alongside latency percentiles.
The long soak test is manual, not a requirement on every push.


## Fault acceptance

Phase 6 adds nine C++ schedule/model/replay cases and Python threshold, durable
lifecycle, ordering, restart, real database-outage and independent-process cases.
All original 69 C++ and 156 Python cases remain. Use the existing binary/database
environment variables above to enable the full suite; a skipped integration test
is not acceptance evidence. The fault demonstration is also part of enabled pytest.
See fault operation and executed Phase 6 results.

```bash
python scripts/check_fault_pipeline.py --binary /tmp/aegis-build-debug/simulator/aegis-simulator --env-file .env --output outputs/phase6-fault-debug.json
```

## Dashboard verification

Run `npm test` and `npm run check` in `dashboard/` for the component/helper/hook
suite, lint, TypeScript and formatting. Build before the real-process browser
check. `ground_station/tests/test_dashboard.py` tests read-only projections,
WebSocket admission/recovery, coherent boot snapshots and shutdown quiescence.
Enable the existing PostgreSQL/binary test variables for the complete Python
suite; skipped integration tests do not count as acceptance.

Dashboard operation contains the Playwright pipeline command.
It uses real processes and a disposable database, not mocked browser responses.
See Phase 7 verification for the executed checks.

## Operator security verification

`ground_station/tests/test_security.py` uses disposable PostgreSQL databases to
check passwords, secure cookies, rotation/logout, the role matrix with actual
command admission, CSRF/Origin/Host/body validation, revocation across application
instances, WebSocket expiry/revocation, expiry at command admission, duplicate
ownership/atomic audit, persisted throttles and safe database failures. The Phase 7
shutdown regression remains unchanged. Historical unauthenticated fixtures explicitly
select the legacy test factory; normal deployment is secured by default.

Frontend tests add session recovery/expiry, unavailable recovery, login/logout,
observer controls, duplicate-click suppression and replay of the same intent after
a lost response. `scripts/check_security_pipeline.py` is the actual HTTPS browser/C++
acceptance command; operator setup documents it. It uses random
test accounts, an owned certificate/database and all five real operations, including
an incompatible-rate rejection. It restarts the API with a live session and checks
ingestion after logout. API responses are not mocked.

Dependency checks use `npm audit` and the locked Python inventory with
`pip-audit --require-hashes --disable-pip -r ground_station/requirements-dev.lock`.
Keep audit tools in a separate tooling venv. Reports/screenshots stay ignored.
A clean advisory scan is not proof that the application has no vulnerabilities.
