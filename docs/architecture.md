# Architecture

The target system separates simulation, telemetry collection, and operator access.
Standalone simulation, framed TCP communication, the collector, minimum telemetry
persistence, read APIs and explicitly enabled local simulated commands are
implemented, along with fault injection and durable health alerts.
Full operator authentication and the integrated React interface
remain future work. See [networking](networking.md) and commands.

```mermaid
flowchart LR
    SIM[C++ simulator] <-->|Framed JSON over TCP| COL[Python collector]
    COL <-->|Transactions, commands and alerts| DB[(PostgreSQL)]
    API[FastAPI process] <-->|Queries and command submission| DB
    UI[React dashboard] <-->|HTTP and WebSocket| API
```

## Ownership

The simulator owns spacecraft state and advances it on a fixed simulation step.
Networking must not block the physics loop or introduce nondeterminism into model
updates. A bounded outbound queue transfers snapshots to a network owner; one
writer serializes each socket's messages. No database or HTTP dependencies enter
the simulation library. Physics, transport, and rendering are independently testable.

The collector owns TCP connections, protocol validation, ingestion and durable
command dispatch. Health rules evaluate newer validated telemetry in the same
transaction as storage; a bounded maintenance task checks communication freshness.
Durable alerts retain identity, telemetry evidence and recovery across boots. The
API is a separate process so reloads and worker counts cannot duplicate listeners. Start with one collector and one API
process. PostgreSQL stores authoritative command state and validated observations.
API and collector configuration share one Python package; neither imports the UI.

The API reads durable state for both HTTP and later WebSocket snapshots. Streaming
updates are notifications, not a durable event log. A reconnect reloads the latest
state; it must not imply that all intermediate telemetry was displayed. Slow
dashboard clients get bounded queues and disconnect/resnapshot behavior.

## Persistence and failures

Telemetry is unique on `(spacecraft_id, boot_id, telemetry_sequence)`. Store the
wire sequence too. Telemetry insertion, stream high-water marks, and latest-state
changes commit together. Older observations never regress latest state. Connection
freshness and last durable telemetry are distinct fields.

The prototype has no disk spool and does not promise lossless outage recovery.
The simulator caps its unsent queue at 256 snapshots, dropping oldest unsent
samples with an explicit counter and telemetry-sequence gap. Control traffic is
written by the network owner under deadlines. The collector caps connections at
16, bounds socket/read buffers, and awaits each storage operation before reading
another frame. A five-second ingestion deadline closes a blocked stream. There
is no additional 256-sample collector queue. No database commit means no claim of
persistence. Do not replay uncommitted telemetry automatically in v1. A healthy-run
integrity requirement is separate from explicitly lossy outage behavior.

The database schema grows with implemented features: spacecraft, telemetry,
stream offsets, commands, command attempts, fault events, users, and audit events.
Indexes support bounded spacecraft/time queries. Commands and ownership updates
use transactions; no Redis or broker is required initially.

## Command trust boundary

Before any command execution endpoint exists, both API and collector bind to
loopback by default. Early development commands require an explicit opt-in,
a random local capability token in a header (never a URL), a provisioned spacecraft
identity/token at the TCP handshake, strict allowlisted command arguments,
request limits, and rejection of browser Origins outside the configured same
origin. Loopback alone does not prevent browser-originated local requests.
No wildcard CORS, shell execution, default passwords, or public bind override in
this early mode. Secrets remain in ignored environment files and are redacted.
Remote clients, local malware, and hostile privileged host users are outside this
development trust model. Operator HTTPS sessions, CSRF protection, roles, auditing
and per-snapshot WebSocket authority checks are implemented. See the
[threat model](security.md) and operator operation.

## Scope boundaries

The implemented prototype sends snapshots from deterministic battery, thermal and
circular-orbit models through TCP, Python, PostgreSQL and HTTP. It includes
validated telemetry, reconnection, deduplication and bounded historical queries.
Longer integrity runs, measured performance and storage lifecycle remain to verify.
Acknowledged commands now use durable intent and bounded in-boot deduplication.
Deterministic physical/sensor/transport fault schedules and evidence-based recovery
are implemented. The dashboard includes authenticated role-aware command controls.
Broader performance qualification remains later work. See fault operation. UDP, flight qualification, real uplinks,
ML detection, cloud hosting, and high-fidelity orbital prediction are outside the required scope.

## Dashboard read boundary

The API optionally serves the built React UI. Independent read snapshots use
repeatable-read PostgreSQL transactions and a bounded local WebSocket; browser
backpressure cannot block the collector. Private command capability remains
outside the browser. See dashboard operation for endpoints,
resource limits, clocks and gap handling. Session checks precede every live
snapshot, while ingestion remains independent. Operator command admission rechecks
session/role and atomically records actor attribution and audit with the existing
command intent. No broker or additional service was introduced.

Phase 9 observes complete-frame, durable-transaction and command acknowledgment
boundaries through bounded diagnostics and task-local timing, without a schema or
simulation-model change. External harnesses own their test databases and process
lifetimes. Measured results separate data integrity,
local latency observations and independent clock qualification; generated traces
and private provisioning material remain outside the tracked application.
