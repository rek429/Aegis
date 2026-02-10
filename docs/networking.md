# Telemetry communication and local pipeline

The simulator streams model-derived telemetry to an independent Python collector.
The collector authenticates a provisioned local spacecraft, validates framed v1
messages, and either retains bounded recent memory samples or commits them to
PostgreSQL. A separate FastAPI process reads durable data. The dashboard remains
a starter; network command execution is not enabled.

## Build and install

Run from the checkout root in WSL. Networking targets Linux/POSIX sockets;
Windows is the editor/browser/Docker host.

```bash
sudo apt-get install --no-install-recommends g++ cmake ninja-build libgtest-dev clang-format nlohmann-json3-dev python3-venv
cmake --preset debug -B /tmp/aegis-build-debug
cmake --build /tmp/aegis-build-debug --parallel 2
python3 -m venv ~/.venvs/aegis
~/.venvs/aegis/bin/python -m pip install --require-hashes -r ground_station/requirements-dev.lock
~/.venvs/aegis/bin/python -m pip install -e ground_station
```

Use a separate Linux venv; do not reuse the Windows `.venv`. The inspected system
JSON library is nlohmann-json 3.11.3. The model library still has no JSON, TCP,
Python or database dependency; framing and transport are separate CMake libraries.
Python dependency hashes are locked. Upstream license notices remain in dependency
distributions; no dependency sources were vendored.

## Local configuration

Generate ignored configuration **only if `.env` does not already exist**:

```bash
~/.venvs/aegis/bin/python scripts/init_local.py
```

The initializer generates random credentials, prints no secret values and refuses
to overwrite existing files. Environment files are parsed as literal key/value
data, not executed as shell programs. Existing process environment variables take
precedence. `--show-config` still shows only safe host/ports.

For a memory-only collector, use a separate ignored `.env.memory` with spacecraft
ID/token and no `AEGIS_DATABASE_URL`. With no environment file, those settings can
instead come directly from process environment variables. Defaults bind to loopback.

## Minimum PostgreSQL and HTTP pipeline

Compose uses the inspected PostgreSQL 17.11 image pinned by digest, host port 55440,
a project-owned volume, 512 MiB and one CPU. From Windows PowerShell at the root:

```powershell
docker compose --env-file .env -f infrastructure/compose.yaml up -d --wait postgres
```

Migrate explicitly from WSL:

```bash
~/.venvs/aegis/bin/python -m aegis_ground --migrate --env-file .env
```

Run the collector and API in **separate** WSL terminals:

```bash
~/.venvs/aegis/bin/python -m aegis_ground --collect --env-file .env
```

```bash
~/.venvs/aegis/bin/python -m aegis_ground --api --env-file .env
```

Run the simulator in a third terminal:

```bash
~/.venvs/aegis/bin/python scripts/run_simulator.py --binary /tmp/aegis-build-debug/simulator/aegis-simulator --env-file .env -- --samples 20 --telemetry-hz 10
```

The helper passes credentials through the child environment, never command-line
arguments, and derives host/port from the file. The underlying command is
`aegis-simulator --stream`; `--stream --help` lists options. Samples 0 (the default)
streams until interrupted. Reporting rate must be compatible with the configured
physics step; use a simulation config file for rates incompatible with 0.1 s.

Read [latest telemetry](http://127.0.0.1:8100/api/v1/spacecraft/AEGIS-SAT-001/latest),
[history](http://127.0.0.1:8100/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=20),
or [API documentation](http://127.0.0.1:8100/docs) while the API is running.
Liveness and database/schema readiness are separate endpoints. Startup does not
automatically create or reset database tables/volumes.

For memory mode, run only collector and simulator with `.env.memory`; no database
or API is needed. Collector diagnostics identify memory/PostgreSQL storage and
include received sequence, battery and temperature. A memory-mode saved count
does not claim persistence; recent retained samples are capped at 128.

## Transport and failure boundaries

- Fixed-step physics owns its seeded state and is wall-paced independently of
  socket I/O. It never waits for queue space. A maximum 256-snapshot sender queue
  drops oldest unsent samples on overflow. Sequence still advances for every
  generated snapshot; wire sequence separately counts all attempted messages.
- Nonblocking socket operations handle partial writes, interrupted calls, partial
  reads and EOF under five-second deadlines. Both peers implement heartbeats and
  silent-peer detection. Reconnect uses jittered 0.25-second exponential backoff
  capped at two seconds, resetting after a stable connection.
- A finite sender drains for up to ten seconds after generation ends, then fails.
  `frames_sent` means complete local socket writes, **not** a database-commit ACK.
  There is no automatic telemetry replay or exactly-once delivery across outages.
- One connection per spacecraft, at most 16 connections/provisioned identities,
  four recent boots per identity and 256 wire/telemetry hashes per boot bound the
  collector's tracking. Older uncached replays are rejected as stale.
- The collector validates before storage, waits at most five seconds for a sink,
  and closes a failed stream. TCP applies bounded backpressure while physics keeps
  advancing. Storage failures are distinct from received telemetry gaps.
- Structured diagnostics use a separate bounded queue. Slow diagnostics may be
  dropped; the durable store is authoritative.

## Persistence and read API

`spacecraft` tracks the active boot. `stream_offsets` stores durable high-water
marks. `telemetry` stores validated payloads and content fingerprints, unique on
spacecraft, boot and generated telemetry sequence. Identical repeats add no row;
conflicting content is rejected. Inserts and stream/latest updates are transactional.
Retired known boots and older observations cannot regress current state.

Durable offsets are restored after collector restart. Recent raw control-frame
caches remain process-local, not a durable event log. `received_at` is the database
insertion timestamp, not a measured TCP-arrival/commit latency. History uses a
descending ID cursor capped at 500 rows; latest selects the highest telemetry
sequence for the active boot.

Only local `postgresql+psycopg` URLs scoped to `aegis` or guarded `aegis_test_…`
databases are accepted. The pool has two connections/no overflow with bounded
connect/acquisition/statement/lock waits. The read-only API binds to loopback,
bounds requests/concurrency, sanitizes database errors and has no wildcard CORS
or command endpoints. Operator sessions, roles, command CSRF, retention and the
integrated dashboard remain future work. This is a trusted local development
transport, not encrypted remote spacecraft communication.

## Repeatable verification

Independent sender and memory collector, comparing 20 readings to a model replay:

```bash
~/.venvs/aegis/bin/python scripts/check_telemetry_link.py --binary /tmp/aegis-build-debug/simulator/aegis-simulator
```

All five components using a random disposable database, checking 20 complete
payloads stored once and preserving state through an API restart:

```bash
~/.venvs/aegis/bin/python scripts/check_pipeline.py --binary /tmp/aegis-build-debug/simulator/aegis-simulator --env-file .env
```

The latter stops its child processes and drops only its new `aegis_test_…` database.
The local Compose role has the create/drop permission needed for testing; it is
not a production role design. Development data/volumes are not reset. This short
functional check does not establish the planned 600-sample real-time acceptance
run or performance/soak targets. See verification.
