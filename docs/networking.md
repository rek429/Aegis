# Telemetry communication and local pipeline

The simulator streams model-derived telemetry to an independent Python collector.
The collector authenticates a provisioned local spacecraft, validates framed v1
messages, and either retains bounded recent memory samples or commits them to
PostgreSQL. A separate FastAPI process reads durable data. The dashboard remains
a starter. Default operation remains telemetry-only; see
[opt-in local simulated commands](architecture.md) for the separate command profile.

## Build and install

Run from the checkout root in WSL. Networking targets Linux/POSIX sockets;
Windows is the editor/browser/Docker host.

```bash
sudo apt-get install --no-install-recommends g++ cmake ninja-build libgtest-dev clang-format nlohmann-json3-dev python3-venv
cmake --preset debug -B build/debug
cmake --build build/debug --parallel 2
python3 -m venv ~/.venvs/aegis
python -m pip install --require-hashes -r ground_station/requirements-dev.lock
python -m pip install -e ground_station
```

Use a separate Linux venv; do not reuse the Windows `.venv`. The inspected system
JSON library is nlohmann-json 3.11.3. The model library still has no JSON, TCP,
Python or database dependency; framing and transport are separate CMake libraries.
Python dependency hashes are locked. Upstream license notices remain in dependency
distributions; no dependency sources were vendored.

## Local configuration

Generate ignored configuration **only if `.env` does not already exist**:

```bash
python scripts/init_local.py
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
python -m aegis_ground --migrate --env-file .env
```

Run the collector and API in **separate** WSL terminals:

```bash
python -m aegis_ground --collect --env-file .env
```

```bash
python -m aegis_ground --api --env-file .env --tls-cert .local/tls/cert.pem --tls-key .local/tls/key.pem
```

Run the simulator in a third terminal:

```bash
python scripts/run_simulator.py --binary build/debug/simulator/aegis-simulator --env-file .env -- --samples 20 --telemetry-hz 10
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

The read API now includes independent telemetry and connection freshness evidence.
Its registered-spacecraft list contains identities durably registered by an
accepted handshake; it is not a directory of provisioned-but-never-seen tokens.
`freshness.telemetry_age_seconds` measures age of the last durable observation;
`connection_age_seconds` measures age of database-recorded evidence of a validated
frame/handshake (recorded during storage, not exact socket-arrival time). Each is
classified using a five-second threshold. A heartbeat refreshes connection
evidence without making old telemetry fresh. Graceful disconnect marks the
connection disconnected; a crashed collector's evidence expires as stale.
These persisted ages use the database UTC clock, unlike monotonic socket
deadlines, and assume a reasonably stable local clock. They are observations,
not proof that a peer remains connected at the instant of an HTTP response.

Historical queries accept timezone-aware `start` (inclusive) and `end`
(exclusive), applied to database insertion time. Cursor and time filters can be
combined. Limits are 1..500; cursors are positive signed 64-bit IDs. Invalid
identities, bounds, naive timestamps and reversed/empty time ranges return 422;
unknown spacecraft/detail/latest returns 404. Empty history returns a bounded
empty page. Unsupported writes are rejected; no write routes were added.

Apply the additive `0002_freshness` migration explicitly when upgrading from the
initial pipeline. It preserves existing telemetry. Connection-state writes are
scoped to the active spacecraft boot; an old collector cannot disconnect a newer
collector owner. This remains a single-collector architecture, not a multi-writer
leader-election design.

## Database outage policy

Each transactional, idempotent storage operation gets at most three attempts,
each bounded to 1.25 seconds, separated by 0.1 and 0.2 seconds. The outer collector
sink deadline remains five seconds. Transient connection errors/timeouts retry;
semantic conflicts do not. Unique sample identity/content checks make retrying an
uncertain commit safe. A retry may discover an already committed row, so diagnostic
insert/duplicate counts alone are not an authoritative generated-to-durable ledger.

Exhaustion closes the spacecraft stream; the simulator reconnects with its existing
bounded exponential backoff. The collector awaits storage rather than creating an
unbounded ingestion queue. Socket buffers apply backpressure; independently paced
physics continues and the bounded sender queue drops oldest unsent snapshots.
An in-flight sample can be lost even after a complete local socket write. Sender
drop counters, collector rejections, observed sequence gaps and final durable ID
comparison measure different boundaries and must not be added as independent loss
counts. The definitive missing count is generated IDs absent from the database
after drain. No sender spool or message broker was added.

Collector diagnostic counters are process-local. A killed process has no reliable
final counter summary; durable records/high-water marks survive, but volatile
control-frame history and counters do not. Failed database handshakes do not
create cached streams or evict valid history; successful reconnects merge durable
offsets before accepting fresh sequence numbers.

## Actual handshake security

The collector compares a provisioned per-spacecraft random bearer token using
constant-time comparison, and validates the declared identity against its
allowlist. This verifies possession of a local shared secret, rather than merely
trusting a spacecraft name. It is **not** a signed challenge/response protocol or
mutually authenticated encrypted channel. The token is sent as plaintext inside
the loopback hello frame; there is no TLS, server authentication, nonce or replay
resistance against a party that obtains it. Boot UUIDs and sequence numbers are
ordering/session labels, not credentials. A captured token permits impersonation.

Both interfaces remain restricted to trusted loopback access. Local hostile
processes/privileged users are outside this development trust boundary. Existing
16 KiB frame, 16-connection, cache, socket, queue and deadline limits remain in
place. Do not expose this transport remotely as if it provided cryptographic peer
authentication. Operator sessions protect the HTTPS API separately; this TCP transport is
not designed for untrusted remote networks.

Only local `postgresql+psycopg` URLs scoped to `aegis` or guarded `aegis_test_…`
databases are accepted. The pool has two connections/no overflow with bounded
connect/acquisition/statement/lock waits. The default read-only API binds to loopback,
bounds requests/concurrency, sanitizes database errors and has no wildcard CORS.
Explicit opt-in adds [guarded command endpoints](architecture.md) with a separate
operator token and Origin checks. Operator sessions, roles, session CSRF controls,
retention and the integrated dashboard remain future work. This is a trusted local development
transport, not encrypted remote spacecraft communication.

## Repeatable verification

Independent sender and memory collector, comparing 20 readings to a model replay:

```bash
python scripts/check_telemetry_link.py --binary build/debug/simulator/aegis-simulator
```

All five components using a random disposable database, checking 20 complete
payloads stored once and preserving state through an API restart:

```bash
python scripts/check_pipeline.py --binary build/debug/simulator/aegis-simulator --env-file .env
```

The latter stops its child processes and drops only its new `aegis_test_…` database.
The local Compose role has the create/drop permission needed for testing; it is
not a production role design. Development data/volumes are not reset. This short
functional check does not establish the separate 600-sample real-time acceptance
run or performance/soak targets. See [Measured results](results.md).

The sustained harness runs the actual wall-paced 600-sample/1 Hz and
18,000-sample/10 Hz profiles concurrently in **separate** disposable databases,
with independent collector/API/simulator processes for each. Use `--profile
baseline` or `--profile soak` for isolated runs instead of `both`:

```bash
python scripts/check_sustained_pipeline.py --binary build/release/simulator/aegis-simulator --env-file .env --profile both --output outputs/sustained.json
```

It generates exactly k=1..N at simulation times k/rate, with no t=0 sample.
Every durable payload is compared with an independent unpaced model replay, and
every row is also retrieved through paginated HTTP. Reports distinguish sender
generation/local writes/drops, collector validation/saves/duplicates/rejections,
durable IDs and missing IDs. Timings include sampled sink operation latency
(after validation, not full receipt-to-commit latency), HTTP latest-query latency,
nominal one-second sampled per-process RSS/CPU, and database size. Sender output
records queue high-water, sample deadline lateness above 10 ms, and maximum
observed sample lateness. Late deadlines never change the expected sample count.
Overall elapsed generation/drain observation includes polling overhead up to one
poll interval and HTTP time; it is not exact final-sample scheduling latency.

Repeat failure/restart behavior separately:

```bash
python scripts/check_recovery_pipeline.py --binary build/release/simulator/aegis-simulator --env-file .env --output outputs/recovery.json
```

This creates a bounded local PostgreSQL proxy for only the disposable experiment.
It closes those connections and rejects them for 18 seconds; it never stops the
database container or interrupts development/other test databases. It also
restarts the API, kills/restarts the collector, starts a new simulator boot and
injects a repeated actual model payload followed by a decreasing wire sequence.
It verifies bounded overflow, consistent durable history, no latest-state
regression, sanitized readiness failure and database-independent liveness.
The full enabled pytest suite repeats this real-process experiment. The sustained
profiles remain explicit long-running acceptance commands rather than every-push
CI jobs. Reports are ignored generated output; existing report files are never
overwritten.

Completed long profiles are saved independently as `<output-stem>-1hz.json` and
`<output-stem>-10hz.json` before the combined report is written. Read-only HTTP
probes retry transport errors at most once and report both failures and retries;
HTTP error responses are not silently retried. Client keep-alive expiry is shorter
than the API expiry. A boot-clock versus monotonic discontinuity greater than five
seconds invalidates a sustained run as guest suspend. UTC versus monotonic
divergence is recorded rather than treated as suspend, because UTC corrections
can occur in WSL. Independently sample host uptime/availability when verifying
continuous host operation across VM pauses. Keep the host available for the full run; aborted runs
must remain recorded as incomplete rather than counted as passing evidence.
HTTP transport counters include expected connection refusals during initial API
readiness polling as well as later transport failures. They do not by themselves
establish how many failures occurred after readiness; latency samples cover
post-readiness latest queries. Interpret those counters alongside the durable
telemetry ledger and report this measurement boundary.

Normal API reads now require local HTTPS operator sessions. Follow [operator setup](security.md) before launching the API; the simulator/collector remain independent of browser login.

## Independently provisioned spacecraft

The collector's optional `--spacecraft-credentials /private/path/credentials.json`
accepts a JSON object mapping each permitted spacecraft ID to its own provisioned
bearer token. It replaces the default single-identity mapping. The input is limited
to 16 KiB and 16 identities; duplicate keys, invalid identities and invalid tokens
are rejected by the shared parser and collector configuration checks. Keep this
file outside Git and restrict its permissions to the collector's user (for example,
mode `0600` inside WSL). Provision each simulator with its matching existing
`AEGIS_SPACECRAFT_TOKEN` environment variable, not a command-line secret.

This provides independent identity admission, not encryption of the spacecraft TCP
channel. The existing local bearer-authentication limits still apply. The measured
three-spacecraft workload and secured failure matrix are documented in
[whole-system testing](results.md).


## Telemetry and health rules

Fault-enabled snapshots add optional `sensor_validity.temperature` and
`subsystem_status.{solar,thermal}` booleans to Protocol v1. Default snapshots and
all existing fixtures are unchanged. Both current codecs validate these typed
extensions. Older strict-schema readers need the updated schema before receiving
fault-profile snapshots. NaN, infinity and out-of-schema numeric packets are still
rejected; they are not converted into valid physical fault evidence.

Ground rules use actual validated model measurements and explicitly reported
subsystem status, not the launch schedule. The collector does not load the fault
plan. Zero solar power alone does not imply failed panels: eclipse/orientation can
legitimately suppress generation. Missing subsystem status makes no health or
recovery assertion about that subsystem.

| Rule | Warning | Critical | Evidence required to resolve |
|---|---|---|---|
| Low battery | <=20% | <=10% | >=25% |
| Low bus voltage | <=10.5 V | <=9.5 V | >=11 V |
| Hot temperature | >=55 C | >=70 C | Valid temperature <=50 C |
| Cold temperature | <=-10 C | <=-20 C | Valid temperature >=-5 C |
| Power deficit | Unserved power >1e-9 W | >1 W | <=1e-9 W |
| Sensor invalid | Invalid temperature sensor | — | Explicitly valid temperature sample (legacy v1 implies valid) |
| Solar/thermal malfunction | — | Explicit status false | Explicit status true |
| Communication stale | No validated traffic >=3 s | >=5 s | Validated traffic returns |
| Telemetry stale | No durable telemetry >=3 s | >=5 s | A newer validated telemetry reading commits |
| Telemetry gap | Confirmed missing per-boot telemetry sequence numbers | — | A newer contiguous reading proves current flow resumed; missing historical data remains missing |

Threshold equality is intentional. Battery/voltage/thermal hysteresis holds the
existing alert inside the warning-to-recovery band. Invalid temperature cannot
raise or resolve a thermal measurement alert. Sensor, electrical and subsystem
status alerts can coexist; correlation is shared spacecraft, boot and telemetry
sequence/simulation time. This is evidence correlation, not causal diagnosis.

Use `--collect --health-config path.json` to override numeric `HealthConfig` fields,
for example `{"hot_warning":60,"hot_critical":75,"hot_recovery":55}`. Files are
strict JSON objects, at most 4096 bytes; unknown/duplicate keys, boolean/nonfinite
thresholds or inconsistent ordering fail startup. Freshness thresholds are ground
UTC database-age checks evaluated every 0.5 seconds for at most 16 provisioned
identities. Default telemetry rates are >=1 Hz; adapt thresholds to an intentional
longer reporting period. Buffered old readings can keep receipt freshness healthy
during a generation outage.
A separate `telemetry_gap` rule records missing sequence ranges even in that case.
It uses the telemetry counter, never heartbeat/ACK wire-counter gaps. Its recovery
means contiguous current flow, not restoration of lost history. Initial partial
boot observation alone is not treated as a known gap.
Missing data alone cannot establish a physical subsystem failure. Maintenance runs only while
the collector is running; a stopped ground station cannot provide continuous
alert detection or reconstruct every unobserved fault after restart.


## Alert lifecycle

Detection, updates and recovery are stored with the readings that establish them.
Acknowledgment records awareness; it is not repair and does not resolve a fault.
Only later valid evidence crossing the recovery threshold resolves the episode.
Restarted collectors reload durable state. Missing or invalid sensor evidence
cannot establish physical recovery; traffic freshness and telemetry freshness are
separate. An ended fault schedule does not prove that thermal or battery state has
recovered. The collector does not read the simulator's schedule.
