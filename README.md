# AEGIS

A local satellite simulation and ground-control project using C++20, Python,
PostgreSQL, and TypeScript. The goal is to explore deterministic simulation,
cross-language networking, command uncertainty, and failure recovery.

The C++ simulator models a battery and electrical bus, solar generation and
eclipse, thermal state, circular orbit, held quaternion attitude, and operating
modes. Fixed-step runs produce repeatable JSONL telemetry from those models.
A Python configuration package and a dashboard starter are also present.
Networking, database persistence, remote commands, and authentication are not
implemented yet.

This is a software simulation with simplified models, not flight software or a
connection to real spacecraft. No paid services or satellite hardware are needed.

## Structure

- `simulator/`: C++ library, diagnostic executable, and GoogleTest tests.
- `ground_station/`: Python package and configuration tests.
- `dashboard/`: React and TypeScript starter; no mission data yet.
- `infrastructure/`: loopback-only PostgreSQL development service.
- `docs/`: architecture, requirements, protocol, setup, and verification.
- `scripts/`: reproducible local checks.

See setup, [architecture](docs/architecture.md),
requirements, [protocol](docs/protocol.md), and
[testing](docs/testing.md). Development planning is kept separately from the
application documentation.

See [simulation models and assumptions](docs/simulation.md) for equations, units,
configuration options, mode guards and limitations. After building, try:

```bash
/tmp/aegis-build-debug/simulator/aegis-simulator --simulate --config simulator/config/default.conf --steps 6000
```

This generates 600 model-derived snapshots over 600 seconds of simulation time,
without waiting ten minutes in real time or starting external services.
