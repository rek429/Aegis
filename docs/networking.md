# Telemetry from simulator to dashboard

The C++ simulator generates spacecraft readings, sends framed Protocol v1 messages
over TCP, and reconnects after interruptions. The Python collector validates the
stream and commits observations to PostgreSQL. FastAPI serves the stored data to
the React dashboard over authenticated HTTPS. Commands travel back through the
collector and the same spacecraft connection.

Start with the [README setup](../README.md#run-it-locally). It builds both services,
creates ignored configuration, migrates the database, and initializes an account.
Run one collector, one API/dashboard process and one simulator in separate
terminals. The telemetry-only `.env` profile leaves commands disabled; the manual
launch in the README uses the separate opt-in `.env.commands` profile.

## Configuration and observing the stream

Environment files contain literal key/value data; they are never executed as shell
programs. Existing process environment variables take precedence. The generators
refuse to overwrite files and print no secret values. API, telemetry and PostgreSQL
ports are configurable. Credentials belong in ignored local files, not arguments.
The simulator launcher passes only its spacecraft token to the child process.

Open the built dashboard at `https://127.0.0.1:8100` and sign in with the account
you created. Start the simulator before expecting a spacecraft in the selector;
refresh if you opened the page before its first handshake. The dashboard shows
latest readings, history, faults and command activity. Its two-second snapshots
are separate from the simulator's telemetry rate; history provides stored samples
between snapshots.

Authenticated read routes include:

- `/api/v1/spacecraft/AEGIS-SAT-001/latest`
- `/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=20`

Normal use requires HTTPS and an active session. The private command capability
stays on the server; browser commands use role and CSRF checks. See
[security](security.md) and the [command lifecycle](architecture.md).

An optional memory-only collector retains at most 128 recent samples without
claiming persistence. Use a separate ignored `.env.memory` with identity/token
and no database URL, then run only collector and simulator. The dashboard/API
requires PostgreSQL. Database startup never automatically migrates or resets data.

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
empty page. These are read routes; command submission and alert acknowledgment
use separate guarded endpoints.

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

## Spacecraft authentication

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
authentication. Operator sessions protect the HTTPS API separately; this TCP
transport is not designed for untrusted remote networks.

Only local `postgresql+psycopg` URLs scoped to `aegis` or guarded `aegis_test_…`
databases are accepted. The pool has two connections/no overflow with bounded
connect/acquisition/statement/lock waits. The API binds to loopback, bounds requests
and concurrency, sanitizes database errors and has no wildcard CORS. HTTPS
sessions, roles and CSRF checks protect application
access. Explicit opt-in adds [command execution](architecture.md); automatic
storage retention is not implemented. The separate spacecraft TCP connection
remains trusted-local transport, not encrypted remote communication.

## Check the pipeline

For the normal authenticated application, install the browser as described in
[testing](testing.md), keep PostgreSQL running, and use a new output directory:

```bash
python scripts/check_security_pipeline.py \
  --binary build/release/simulator/aegis-simulator --env-file .env \
  --output outputs/security-check
```

This uses independent API, collector, simulator and browser processes with generated
accounts in an owned disposable database. It verifies real commands, roles,
session recovery across API restart, audit access and logout. The
[demo](demo.md) also exercises physical fault/recovery and unknown commands.

Smaller checks isolate individual boundaries:

```bash
python scripts/check_telemetry_link.py --binary build/debug/simulator/aegis-simulator
python scripts/check_pipeline.py --binary build/debug/simulator/aegis-simulator --env-file .env
```

The first compares memory-collected readings with model replay. The second checks
PostgreSQL persistence and HTTP recovery using an explicit legacy test API in its
own `aegis_test_` database. That compatibility mode is not normal operator access.
Both scripts clean up only their own resources; development data is preserved.
Short functional checks do not replace [qualified benchmarks](results.md).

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
