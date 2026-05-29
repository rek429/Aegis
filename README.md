# AEGIS

A local satellite simulation and ground-control project using C++20, Python,
PostgreSQL, and TypeScript. The goal is to explore deterministic simulation,
cross-language networking, command uncertainty, and failure recovery.

The C++ simulator models a battery and electrical bus, solar generation and
eclipse, thermal state, circular orbit, held quaternion attitude, and operating
modes. Fixed-step runs produce repeatable JSONL telemetry from those models.
The Python collector authenticates local spacecraft, validates framed TCP streams,
and can store telemetry in PostgreSQL. A separate FastAPI process exposes stored
telemetry and explicitly enabled local simulated command controls. Commands have
durable intent/attempt/outcome records, bounded retries and in-boot deduplication.
Replayable fault schedules affect the actual power, thermal, sensor and transport
models. Ground health rules persist evidence-based alerts and verified recovery.
The React mission-control dashboard shows live telemetry, bounded history, fault
evidence and command activity. Local HTTPS operator sessions, three roles, durable security audit and authorized
browser command submission are implemented. See dashboard operation and operator setup.

The read API includes connection/telemetry freshness, bounded cursor pagination
and timezone-aware history filters. Storage operations retry transient failures
within a fixed budget; prolonged outages can lose samples and report explicit
drop/rejection counters. [Networking](docs/networking.md) describes the actual
local bearer-token security boundary and repeatable reliability experiments.
See local command control for opt-in security, five supported
operations, uncertainty semantics and an independent-process API-to-C++ demonstration.
Fault detection and recovery adds reproducible scenarios and durable
alert lifecycles without automatic command issuance.

This is a software simulation with simplified models, not flight software or a
connection to real spacecraft. No paid services or satellite hardware are needed.

## Structure

- `simulator/`: C++ library, diagnostic executable, and GoogleTest tests.
- `ground_station/`: AsyncIO collector, PostgreSQL storage, read API and tests.
- `protocols/`: shared versioned JSON schemas and conformance examples.
- `dashboard/`: React/TypeScript mission control with Tailwind and Recharts.
- `infrastructure/`: loopback-only PostgreSQL development service.
- `docs/`: architecture, requirements, protocol, setup, and verification.
- `scripts/`: reproducible local checks.

See setup, [architecture](docs/architecture.md),
requirements, [protocol](docs/protocol.md), and
[testing](docs/testing.md). Development planning is kept separately from the
application documentation.

Whole-system verification records complete telemetry
datasets, actual command/failure tests and resource measurements. Independent
real-time B/C and recovery qualification subsequently passed using isolated clocks.
The follow-up report records the passed local acceptance
checks, completed API memory investigation and limitations.

See [simulation models and assumptions](docs/simulation.md) for equations, units,
configuration options, mode guards and limitations. After building, try:

```bash
/tmp/aegis-build-debug/simulator/aegis-simulator --simulate --config simulator/config/default.conf --steps 6000
```

This generates 600 model-derived snapshots over 600 seconds of simulation time,
without waiting ten minutes in real time or starting external services.

For independent simulator/collector processes and the minimum PostgreSQL/HTTP
pipeline, follow [networking and local operation](docs/networking.md). A repeatable
integration command verifies actual model payloads through all five components.
