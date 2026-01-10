# AEGIS protocol v1 — design contract

This specifies planned networking behavior. The executable supports both local
clock diagnostics and model-derived simulation JSONL. Neither output is a framed
network message yet; [simulation](simulation.md) documents the current payload.

## Transport and parsing

The simulator connects to a loopback TCP listener. Each frame is four bytes of
unsigned big-endian payload length followed by 1–16,384 bytes of strict UTF-8 JSON.
Lengths exclude the header. Reject zero/oversized lengths before allocating the
payload. Close after invalid framing, invalid UTF-8/JSON, or schema violations;
send a fixed error code only if a valid envelope makes that safe. Never echo raw
input or secrets. One read may contain partial or multiple frames.

Reject duplicate JSON keys, NaN/infinity, unexpected fields, boolean-as-integer
values, excessive nesting (maximum 8 levels), and arrays beyond schema limits.
Version is exactly integer 1; unsupported versions close the session. All numbers
crossing the API/JavaScript boundary use the exact integer range 0..2^53-1;
rollover requires a new sender boot ID rather than wrapping. Timestamps are UTC
RFC 3339 strings. Simulation duration is a separate integer microsecond value.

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

## Telemetry

Payload fields in the fuller MVP: `telemetry_sequence`, `simulation_time_us`,
`battery_percent`, `solar_power_w`, `bus_voltage_v`, `temperature_c`, `altitude_km`,
`latitude_deg`, `longitude_deg`, `mode`, and `fault_flags`. Each has explicit units
in its name. Telemetry sequence increments for every generated snapshot, including
ones subsequently dropped. It does not increment for heartbeats/ACKs. Battery is
0..100, latitude -90..90, longitude -180..180. Model-specific bounds and maximum
fault-list size will be finalized with the models, before schema implementation.

The thin prototype uses its own smaller v1 telemetry schema finalized before the
first network implementation. Freeze the implemented v1 schema and fixtures at
that point; later incompatible changes require a version increment.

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

Read idle timeout: 5 seconds awaiting the first header byte; then 5 seconds to
finish the header and 5 seconds for its payload. A connected sender sends a
heartbeat every 1 second when no other messages are emitted. Five seconds without
a complete valid message makes a connection stale and closes it. A frame arriving
just before idle expiry still has its completion deadline; freshness may therefore
close the session first. Handshake deadline is 5 seconds.
Reconnect delay is exponential with jitter, 0.25 seconds initially, capped at
2 seconds. Reset backoff after a stable session. The 10-second recovery target is
measured from the end of an injected outage to first durable fresh telemetry,
with database available and rate >=1 Hz; it includes silent-failure detection.
This is a target to verify, not a guarantee derived from the timeout constants.

## Commands and uncertain outcomes

Command payload: UUID `command_id`, target simulator `boot_id`, UTC expiry,
allowlisted `name`, and typed `arguments`. Planned commands: request_status,
set_telemetry_rate, set_mode, clear_fault, request_diagnostics. Prefer absolute
set-state operations. The simulator checks expiry and target boot at the application
step; wall-clock skew is a documented same-host assumption for expiry checks.

Database lifecycle:

```mermaid
stateDiagram-v2
    queued --> sent
    queued --> timed_out: expiry before any possible send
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
