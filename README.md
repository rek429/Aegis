# AEGIS

A local satellite simulation and ground-control project using C++20, Python,
PostgreSQL, and TypeScript. The goal is to explore deterministic simulation,
cross-language networking, command uncertainty, and failure recovery.

The current foundation provides a simulation clock executable, a Python
configuration package, and a dashboard starter. Networking, spacecraft physics,
database persistence, commands, and authentication are not implemented yet.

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
