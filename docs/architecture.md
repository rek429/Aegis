# Architecture

The target system separates simulation, telemetry collection, and operator access.
The standalone simulation and build foundations described in the README are
implemented. The network, collector, database integration and operator workflows
in this target diagram remain future work.

```mermaid
flowchart LR
    SIM[C++ simulator] <-->|Framed JSON over TCP| COL[Python collector]
    COL <-->|Transactions and durable commands| DB[(PostgreSQL)]
    API[FastAPI process] <-->|Queries and command submission| DB
    UI[React dashboard] <-->|HTTP and WebSocket| API
```

## Ownership

The simulator owns spacecraft state and advances it on a fixed simulation step.
Networking must not block the physics loop or introduce nondeterminism into model
updates. A bounded outbound queue transfers snapshots to a network owner; one
writer serializes each socket's messages. No database or HTTP dependencies enter
the simulation library. Physics, transport, and rendering are independently testable.

The collector owns TCP connections, protocol validation, ingestion, health-rule
evaluation, and command dispatch. The API is a separate process so reloads and API
worker counts cannot duplicate listeners. Start with one collector and one API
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
Planned simulator capacity: 256 unsent telemetry samples, dropping oldest unsent
samples on overflow with an explicit counter and telemetry-sequence gap. Preserve
control traffic in a separate bounded queue; if it cannot progress, disconnect.
Planned collector capacity: 256 pending samples per spacecraft, 16 connections
maximum. Stop reading when a collector queue is full, with a 5-second bound on
blocked ingestion before closing the connection. Discarded pending samples are
counted; no database commit means no claim of persistence. These are design limits,
to be tested before the ingestion feature is accepted. Do not replay uncommitted
telemetry automatically in v1. A healthy-run integrity requirement is separate
from explicitly lossy outage behavior.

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
development trust model. Full operator sessions, CSRF protection, roles, auditing,
and WebSocket session checks are required before the final operator workflow.

## Scope boundaries

The early prototype proves synthetic C++ snapshots through TCP, Python, PostgreSQL,
and HTTP. It intentionally uses simple diagnostic values before detailed physics.
The fuller MVP adds deterministic battery, thermal, and circular-orbit models,
validated telemetry, reconnection, deduplication, and bounded historical queries.
The final target adds acknowledged commands, faults, secured UI, and measured
reliability. UDP, flight qualification, real uplinks, ML detection, cloud hosting,
and high-fidelity orbital prediction are outside the required scope.
