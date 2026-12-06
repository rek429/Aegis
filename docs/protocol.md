# AEGIS protocol v1 — design contract

Protocol v1 telemetry transport is implemented. The executable preserves local
clock/JSONL modes and adds a separate wall-paced TCP streaming mode. Nine shared
JSON schemas under [protocols/schemas](../protocols/schemas) are consumed by C++ and
Python; [networking](networking.md) documents operation. Command schemas are defined
and validated; negotiated `commands-v1` now enables the bounded command lifecycle
below. See [local command operation](architecture.md). Default runs remain telemetry-only.

## External telemetry adapters

An administrator can register an **External telemetry** profile on the dashboard's
Spacecraft page. The generated token is shown once; only its SHA-256 digest is
stored. Keep the original credential privately in the adapter's local configuration,
outside Git and browser storage. The profile ID and source type are immutable.

The adapter connects to the existing loopback collector address/port from the
local environment file (default `127.0.0.1:9100`). It sends a normal v1 `hello`
using that profile's ID, its token, a fresh sender boot UUID, and `telemetry-v1` /
`heartbeat-v1` capabilities. Wait for `hello_ack`, then send validated telemetry
and heartbeat frames and read the collector's responses. Use the four-byte
big-endian framing and 16 KiB limit described below. Reconnects retain the boot
identity and sequence evidence; a new sender process gets a new boot identity.

Translate the ground station's units and field names to the existing
[telemetry schema](../protocols/schemas/telemetry-payload.v1.json), including validity
flags and UTC timestamps. All required measurements must be available; do not
invent missing sensor values. The existing wire name `simulation_time_us` is
used as monotonically increasing mission-elapsed microseconds for an external
adapter. Keep the telemetry-only sequence separate from the general wire sequence.
Unsupported measurement sets need a future schema/adapter extension, not silent
schema relaxation. Current health thresholds were developed for the simulated
spacecraft and need independent validation for a real vehicle.

This connection may carry live ground-station readings or recorded data. AEGIS
labels it external telemetry; it cannot establish that a physical satellite
produced it. No radio driver, remote listener or hardware uplink is installed.
The local TCP token is not encrypted in transit; use only the trusted local link.
External profiles never negotiate `commands-v1`, and both command submission and
collector command claims reject them. Registering a spacecraft does not authorize
real spacecraft control.

## Transport and parsing

The simulator connects to a loopback TCP listener. Each frame is four bytes of
unsigned big-endian payload length followed by 1–16,384 bytes of strict UTF-8 JSON.
Lengths exclude the header. Reject zero/oversized lengths before allocating the
payload. Close after invalid framing, invalid UTF-8/JSON, or schema violations;
send a fixed error code only if a valid envelope makes that safe. Never echo raw
input or secrets. One read may contain partial or multiple frames.

Reject duplicate JSON keys, NaN/infinity, unexpected fields, boolean-as-integer
values, excessive nesting (maximum 8 levels), and arrays beyond schema limits.
Version is exactly integer 1; integer wire fields reject floating spellings such
as `1.0` and booleans. UTF-8 BOMs, unpaired surrogates and invalid calendar dates
are rejected consistently. Identity/token patterns match the entire string,
including rejecting an escaped final newline. All numbers
crossing the API/JavaScript boundary use the exact integer range 0..2^53-1;
rollover requires a new sender boot ID rather than wrapping. Timestamps are UTC
RFC 3339 strings in the UTC `Z` profile, with at most six fractional digits and no
leap seconds or numeric offsets. Simulation duration is a separate integer
microsecond value. C++ uses nlohmann-json and an audited validator for the schema
keyword subset used in these files; unsupported keywords fail startup instead of
silently weakening validation. Python uses jsonschema with the same strict
application integer profile. Neither implementation fetches remote schemas.

## Envelope and handshake

All messages have `protocol_version`, `message_type`, `spacecraft_id`, `source`,
`boot_id`, `sequence`, `sent_at`, and `payload`. Sender UUID `boot_id` is regenerated
on process restart and preserved over reconnects. Sequence starts at 1 and
increases for every message, scoped to spacecraft, source, and sender boot.
Retransmission of a command uses a new wire sequence but the same command ID.

Message types: `hello`, `hello_ack`, `telemetry`, `heartbeat`, `command`,
`command_ack`, `error`. The simulator sends hello first with its provisioned
identity, configured capability token, and supported capabilities. The collector
validates identity/token before accepting telemetry; hello_ack identifies the
ground process boot. No command is accepted before handshake completion. One
active connection per spacecraft; a second is rejected until the first closes.
Boot IDs label sessions and are not authentication credentials.

The checked token is a local bearer credential, not a cryptographic signature or
encrypted/mutually authenticated transport. It is compared in constant time but
sent in plaintext; anyone obtaining it can replay it. See the
[actual security properties](networking.md#actual-handshake-security) and retain
the trusted loopback deployment boundary.

Both peers advertise `telemetry-v1` and `heartbeat-v1` by default. Explicit command
opt-in on both peers adds `commands-v1`; commands are dispatched only after that
capability is negotiated. See [command operation](architecture.md).

## Telemetry

Telemetry sequence increments for every generated snapshot, including ones
subsequently dropped. It does not increment for heartbeats/ACKs. The payload
includes electrical energy/power accounting, battery percent, temperature,
circular-orbit position, quaternion attitude, operating mode and status flags.
Names encode units where applicable; every field has schema bounds. Battery is
0..100, latitude -90..90 and longitude -180..180. These educational status flags
are not a persisted fault lifecycle. There is no modeled bus-voltage measurement.

The implemented payload is frozen in `telemetry-payload.v1.json`. It contains
actual simulation fields (including electrical accounting, attitude and ECI
position), excluding the redundant inner spacecraft ID. Later incompatible changes
require a version increment. Synthetic schema examples are fixtures, never the
source of the live simulator's readings. Version-specific loaders ignore files
for other protocol versions.

Count telemetry loss using telemetry sequence and a generated-snapshot ledger;
wire-sequence gaps alone do not establish missing telemetry. Duplicate sample
identities never insert duplicate rows. Identical duplicates increment a counter;
the same identity with different content is a protocol violation. Fresh connection
ordering rejects decreasing wire sequences within that connection. Reconnects may
have gaps, but must not regress durable state. No claim of replay protection across
unauthenticated sources is made. A new boot creates a separate stream.

## Deadlines and clocks

Use monotonic wall time for I/O deadlines and duration measurements. Use integer
simulation time for physics and deterministic replay. Simulation speed and
telemetry wall-clock rate are separate controls; changing reporting rate does not
change the physics step.

The implementation uses a stricter overall read deadline: five seconds from the
last valid message to complete the next frame, including its header and payload.
Partial bytes do not reset freshness. A connected spacecraft sends a
heartbeat every 1 second when no other messages are emitted. The ground also sends
heartbeats so the spacecraft can detect a silent collector. Five seconds without
a complete valid message makes a connection stale and closes it. Handshake
deadline is 5 seconds.
Reconnect delay is exponential with jitter, 0.25 seconds initially, capped at
2 seconds. Reset backoff after a stable session. The 10-second recovery target is
measured from the end of an injected outage to first durable fresh telemetry,
with database available and rate >=1 Hz; it includes silent-failure detection.
This is a target to verify, not a guarantee derived from the timeout constants.

## Commands and uncertain outcomes

Command payload: UUID `command_id`, target simulator `boot_id`, UTC expiry,
allowlisted `name`, and typed `arguments`. Implemented commands: request_status,
set_telemetry_rate, set_mode, clear_fault, request_diagnostics. Prefer absolute
set-state operations. The simulator checks expiry and target boot at the application
step; wall-clock skew is a documented same-host assumption for expiry checks.

Database lifecycle:

```mermaid
stateDiagram-v2
    queued --> sent
    queued --> timed_out: expiry before any possible send
    queued --> rejected: target boot changed before any possible send
    sent --> accepted
    sent --> applied
    sent --> rejected
    accepted --> applied
    accepted --> rejected
    sent --> unknown: deadline or lost execution evidence
    accepted --> unknown: restart or deadline
    unknown --> applied: valid late evidence for original boot
    unknown --> rejected: valid late evidence for original boot
```

`accepted` means validated/queued by simulator; only `applied` confirms application.
Before socket I/O, persist an attempt as potentially sent. A collector crash in
the write/commit window must leave uncertainty, never a false not-sent claim.
ACKs carry command ID, simulator boot, status, fixed reason code, and bounded
result. Permit sent->applied because an accepted ACK can be lost. Keep an append-only
transition/attempt record; late ACKs reconcile unknown results and are marked late.

Within one boot, remember up to 4,096 command IDs and canonical payload digests.
Same ID/same payload returns current known result; same ID/different payload is
rejected. Do not evict live deduplication records silently: reject new commands
when full until expired entries pass their retention window (10 minutes beyond
expiry). Maximum command lifetime is 60 seconds. Attempts are bounded to 3, only
for explicitly retry-safe commands, original boot, and before expiry. Recheck boot
and deadline immediately before sending. After a simulator reboot, potentially
sent commands become unknown and are never automatically reissued. A fresh operator
request creates a new command ID. No exactly-once guarantee across crashes.

The reserved v1 command schema now admits optional `created_at`; the current ground
station always supplies its immutable database creation timestamp. Applied results
have typed simulation-boundary/step/execution-count and operation-specific diagnostic
fields. Accepted results must be null with a null reason, applied results objects
with a null reason, and rejected results null with a fixed reason. The ground
station additionally checks application evidence against the stored intent. These
command extensions are emitted only after opt-in/capability negotiation; existing
telemetry-only peers do not receive command traffic. The telemetry payload and TCP
framing contract are unchanged. Future incompatible changes need a version bump.

`queued -> rejected` is also valid when an unsent intent's target boot changes.
The ground outcome budget is at most eight seconds from first potential send and
never extends past expiry. The dispatcher tries at most three times at roughly
one-second intervals within that budget. Maintenance is bounded to 16 due records
per transaction. Unknown results are reconciled only by valid original-boot terminal
evidence, not telemetry inference or a late receipt ACK.


## Fault-profile telemetry extensions

Telemetry optionally includes typed `sensor_validity.temperature` and
`subsystem_status.solar/thermal` booleans to the telemetry payload schema.
Default snapshots/fixtures are unchanged. Fault-profile consumers must use the
updated schema. Invalid sensor placeholders are finite and explicitly marked;
NaN/out-of-range packets remain invalid. See [fault telemetry rules](simulation.md).
