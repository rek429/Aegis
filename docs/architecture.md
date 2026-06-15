# How AEGIS works

AEGIS has three application processes: a C++ spacecraft simulator, a Python
telemetry collector, and a FastAPI server that also serves the React dashboard.
PostgreSQL holds the durable state. Keeping collection separate from the API means
opening the dashboard or restarting the API does not start another TCP listener.

```mermaid
flowchart TB
    subgraph Spacecraft[One simulated spacecraft per C++ process]
        Models[Fixed-step power / thermal / orbit models] --> Queue[Bounded telemetry queue]
        Queue --> Link[TCP client and command executor]
    end
    Link -->|Length-prefixed JSON + identity and boot| Collector[AsyncIO collector]
    Collector -->|Validate / order / commit| DB[(PostgreSQL)]
    DB --> API[FastAPI and operator security]
    API -->|HTTPS history and live WebSocket snapshots| Dashboard[React dashboard]
    Dashboard -->|Session + CSRF command request| API
    API -->|Intent and actor audit in one transaction| DB
    DB -->|Claim bounded pending commands| Collector
    Collector -->|Command frame| Link
    Link -->|Accepted / applied / rejected ACK| Collector
```

## Telemetry

The models advance by integer fixed steps with a repeatable seed. Live pacing uses
`CLOCK_MONOTONIC_RAW`; network delays do not change the physics step. A separate
network owner writes frames and handles reconnection. The sender's queue holds at
most 256 unsent snapshots by default; overflow drops the oldest unsent sample and
increments an explicit counter. Offline JSONL replay does not wait in real time.

Protocol v1 uses a four-byte big-endian length prefix and a 16 KiB payload limit.
Both languages validate the shared envelope/schema, identities, timestamps and
numeric bounds. The hello exchange verifies the configured spacecraft identity and token,
boot UUID, and negotiated capabilities. A new boot does not inherit the previous
boot's command execution state. [Protocol details](protocol.md).

The collector accepts at most 16 connections, bounds reads, and awaits each store
operation instead of adding an unbounded queue. Telemetry identity is
`(spacecraft_id, boot_id, telemetry_sequence)`; the general wire sequence also
counts heartbeats and acknowledgments. Insert, high-water checkpoint, latest
state, and health evaluation commit together. Duplicates cannot silently replace
conflicting content or regress the active boot. [Storage and recovery](networking.md).

## A command is more than a successful write

```mermaid
sequenceDiagram
    participant UI as React operator
    participant API as HTTPS API
    participant DB as PostgreSQL
    participant GS as Collector
    participant SC as C++ simulator
    UI->>API: Command ID, target boot, operation, deadline + CSRF
    API->>DB: Recheck session/role; store intent + actor audit
    API-->>UI: Queued intent
    GS->>DB: Claim intent and record attempt
    GS->>SC: Validated command frame
    SC-->>GS: Accepted ACK (receipt only)
    GS->>DB: Record accepted
    SC->>SC: Apply at a physics step or reject on execution
    alt Application ACK received
        SC-->>GS: Applied ACK with step/result evidence
        GS->>DB: Persist verified outcome
    else ACK lost after dispatch
        GS->>DB: Unknown after outcome deadline
    end
    UI->>API: Read durable lifecycle / receive next snapshot
    API-->>UI: Applied, rejected or unknown; never infer execution
```

`accepted` means the simulator received the request, not that it changed state.
`applied` needs an execution result tied to a physics step and the target boot.
`rejected` is an explicit refusal. `unknown` means dispatch may have executed but
there is no sufficient outcome evidence. It is not automatically replayed into a
new boot. A browser retry reuses the same intent ID and original deadline rather
than creating a second operation. In-boot execution deduplication and bounded
retries are not a promise of exactly-once behavior across arbitrary crashes.
[Command lifecycle](architecture.md).

## Faults and the dashboard

Fault schedules change real model inputs or transport behavior: solar supply,
bus voltage, heat/cooling, sensor validity, telemetry delivery and ACKs. Ground
rules persist detection evidence, acknowledgment and verified recovery. An alert
is not automatically a command; the system does not issue corrective commands on
its own. Physical cooling takes model time, independent of connection recovery.
[Models](simulation.md) · [Fault rules](simulation.md).

The API serves bounded history and coherent repeatable-read live snapshots.
Each selected spacecraft gets a replaceable snapshot every two seconds, not an
event log of every reading. The browser retains at most 500 live readings plus
one 500-row historical page. Gaps, boot changes and invalid sensor values break
chart lines. Connection freshness, telemetry freshness and dashboard link state
are distinct; a live heartbeat cannot turn an old reading into fresh telemetry.
Slow browsers cannot block collection. [Dashboard behavior](../dashboard/README.md).

## Trust and failure boundaries

- The spacecraft channel is local plaintext bearer-authenticated TCP. It is not
  an encrypted radio link or protection from a hostile host administrator.
- Operators use one configured local HTTPS origin, server-managed sessions,
  Argon2id passwords and session-bound CSRF. Observer/operator/administrator roles
  are enforced by the backend; private command capability never reaches React.
- A generated sample, a TCP write, a validated frame, a committed row and a
  displayed snapshot are different boundaries. Only a successful commit establishes
  persistence; only applied evidence establishes command execution.
- There is no disk spool, multi-collector leader election or lossless outage
  guarantee. Prolonged failures can lose samples. Drop counters and final ledgers
  describe their own boundaries rather than being added as independent losses.

[Security assumptions](security.md) · [Benchmarks and measurement clocks](results.md).

## Scope

This is a single-host personal project with simplified spacecraft physics and
local simulated commands. It has no real uplink, hardware integration, high-fidelity
orbit prediction, automatic storage retention, public hosting setup or flight
certification. The tested local performance and recovery results are in the
[Measured results](results.md).


## Supported commands

| Name | Arguments | Applied result/behavior |
|---|---|---|
| `request_status` | `{}` | Current model mode, reporting rate, battery and temperature, with simulation/step evidence |
| `set_telemetry_rate` | `{"hz": integer}` | Sets an allowed reporting rate compatible with the configured physics step; physics step/state integration are unchanged |
| `set_mode` | `{"mode": "safe"/"nominal"/"science"}` | Uses the existing battery, thermal and transition guards; later model telemetry reflects the actual operating load |
| `request_diagnostics` | `{}` | Queue depth, cumulative dropped telemetry, pending commands, execution count and supported diagnostic latch |
| `clear_fault` | `{"fault_id": "telemetry_overflow"}` | Clears only the transport-overflow latch at a physics boundary; cumulative drops remain unchanged |

The reporting-rate enum is the shared protocol enum. Not every rate fits every
physics step: e.g. 8 Hz is incompatible with the default 100 ms step and is
rejected at the simulator without changing settings. Safe-to-science mode changes
must still transition through nominal. A typed but unsupported fault ID returns
`rejected/unsupported`; physical low-battery/power/temperature conditions cannot
be erased. New drops re-latch the overflow diagnostic. The separate
[fault injection and alert lifecycle](simulation.md) cannot be cleared by this command.


The command profile and simulator must both opt in; both peers negotiate
`commands-v1`. The browser submits session/CSRF-protected JSON to
`/api/v1/operator/spacecraft/{identity}/commands`. Requests contain a UUIDv4 command
ID, current target boot, operation/arguments and a UTC deadline at most 60 seconds
ahead. Bodies are bounded to 4096 bytes. Repeating an identical intent ID returns
the stored intent; changing its payload returns 409. Another account cannot take
ownership. A 201 response means queued intent, not execution. The UI retries a lost
response with the same ID and original deadline; it never retargets a new boot.
See [Protocol v1](protocol.md) for message fields and [security](security.md) for roles.
