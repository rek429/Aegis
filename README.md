# AEGIS

A personal C++ and Python project for simulating a spacecraft, collecting its
telemetry, and sending commands from a web dashboard. It runs locally and does
not connect directly to real satellites; external telemetry needs a ground-station adapter.

![AEGIS dashboard receiving model-generated telemetry](docs/images/overview.png)

I built AEGIS to work on C++, Python, networking, and the problems that show up
when separate processes have to agree on state. The simulator generates the
readings; the dashboard doesn't invent them. [More screenshots and the demo](docs/demo.md).

## What it does

- Models battery power, solar generation, temperature, circular orbit, and
  operating modes with repeatable fixed steps; reports a fixed attitude quaternion.
- Sends versioned JSON over length-prefixed TCP, with validation in both languages,
  spacecraft identities, boot tracking, reconnects, and bounded queues.
- Stores telemetry and command history in PostgreSQL, with duplicate detection
  and a separate sequence counter for telemetry completeness.
- Shows live charts, subsystem state, fault evidence, recovery, and command results.
- Adds simulated spacecraft from the dashboard, or registers telemetry-only
  connections for a user-provided ground-station adapter.
- Executes five simulated operations, with distinct applied, rejected, and unknown
  outcomes. A successful socket write is not treated as successful execution.
- Uses local HTTPS sessions, Argon2id passwords, CSRF protection, and three operator roles.

## How it fits together

C++20, Python/AsyncIO, PostgreSQL, FastAPI, React/TypeScript, Tailwind, and Recharts.
Docker Compose runs the database; the other components run as local processes.

```mermaid
flowchart LR
    Sim[C++ spacecraft models] -->|Framed TCP telemetry| Collector[Python collector]
    Collector --> DB[(PostgreSQL)]
    DB --> API[FastAPI]
    API -->|HTTPS and WebSocket| UI[React dashboard]
    UI -->|Authenticated command| API
    API -->|Durable intent| DB
    DB -->|Claim command| Collector
    Collector -->|Command / ACK| Sim
```

- `simulator/`: models, protocol, TCP client, command execution, and C++ tests.
- `ground_station/`: collector, API, storage, security, migrations, and Python tests.
- `dashboard/`: React interface and browser/component checks.
- `protocols/`: shared JSON schemas and examples.
- `scripts/`: setup helpers, demos, and integration checks.

[Architecture and sequence diagrams](docs/architecture.md) ·
[Protocol](docs/protocol.md) · [Simulation assumptions](docs/simulation.md)

## Run it locally

The complete system runs on Linux or Windows with WSL2. Local verification used
Ubuntu 26.04/WSL2, GCC 15.2, Python 3.14.4, Node 24.21.0, and PostgreSQL 17.11.
You need a C++20 compiler, CMake 3.25+, Python 3.12+, Node 24.15+ in the 24 series,
and Docker with Compose. Other Linux configurations need their own verification.

On Ubuntu, the build also needs Ninja, nlohmann/json, GoogleTest, Python venv
support and OpenSSL. Check installed versions first; the usual package names are
`g++ cmake ninja-build libgtest-dev nlohmann-json3-dev python3-venv openssl`.
Keep Linux and Windows virtual environments, node_modules and build outputs separate.
An external Linux build directory is faster for a Windows-mounted checkout;
use its path consistently with the later `--binary` argument.

From the repository root in Bash, install the locked dependencies and build:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r ground_station/requirements-dev.lock
python -m pip install --no-deps -e ground_station
cmake --preset release
cmake --build --preset release
cd dashboard
npm ci
npm run build
cd ..
```

For a new checkout, generate local credentials and initialize the database:

```bash
python scripts/init_local.py
docker compose --env-file .env -f infrastructure/compose.yaml up -d --wait postgres
python scripts/init_command_access.py
python -m aegis_ground --migrate --env-file .env.commands
python -m aegis_ground --init-admin --username my_admin --env-file .env.commands
```

Replace `my_admin` with your chosen username. The last command prompts privately
for its password; there is no default login.
Reuse existing environment files, accounts and volumes. The generators refuse
to overwrite files. If 55440 is unavailable, use `--postgres-port 56540` when
creating `.env`; keep both database port values and any command profile consistent.
Docker Compose can run from PowerShell if the WSL Docker shim is unavailable.
Create a [local HTTPS certificate](docs/security.md#local-https) before starting the API.

After setup, activate the Python environment in each terminal and run these from
the repository root:

```bash
# Terminal 1: spacecraft receiver
python -m aegis_ground --collect --env-file .env.commands

# Terminal 2: API and built dashboard
python -m aegis_ground --api --env-file .env.commands \
  --dashboard-dir dashboard/dist \
  --tls-cert .local/tls/cert.pem --tls-key .local/tls/key.pem

# Terminal 3: simulator with command execution enabled
python scripts/run_simulator.py --binary build/release/simulator/aegis-simulator \
  --env-file .env.commands -- --telemetry-hz 5 --enable-commands
```

Open **https://127.0.0.1:8100** and sign in with the account you created. If you
opened the page before the simulator connected, refresh to load the spacecraft.
Verify your local certificate first;
use the exact configured hostname. Database, API, and telemetry ports are
configurable. The default database port is 55440, not a required personal-machine
setting. Stop the three processes with Ctrl+C. Stop PostgreSQL with
`docker compose --env-file .env -f infrastructure/compose.yaml stop postgres`;
keep its volume. API and telemetry ports come from the local environment files.

### Open it from Windows

After the one-time setup above, double-click **[AEGIS.cmd](AEGIS.cmd)** in File
Explorer. You can also right-click it and create a desktop shortcut. Keep Docker
Desktop running. The launcher starts PostgreSQL, the WSL collector, HTTPS API and
simulator, then opens your default browser after new telemetry reaches the database.
Sign in with your existing account. If no account exists, the first
interactive launch asks for a username and a password through the existing
administrator setup command; it never creates a default password.
This is a launcher for the WSL application,
not a standalone Windows installation; WSL2 and Docker are still required.

Keep the launcher window open and press **Q** there to stop the collector, API
and simulator. PostgreSQL stays running and its data is kept. Closing the window
also triggers cleanup through a watchdog (allow about 25 seconds). A second
launch refuses to start duplicate services. If you started services manually,
stop them first. Logs are under the ignored `.local/launcher/` directory; each
service log is capped at roughly 5 MiB per session. Old session folders can be
deleted when AEGIS is stopped.

The defaults are the `Ubuntu` WSL distribution, `.venv/bin/python` and
`build/release/simulator/aegis-simulator`. If your Linux environment or build lives
elsewhere, create `.local/windows-launcher.json` with your own **Linux** paths:

```json
{
  "distro": "Ubuntu",
  "python": "/home/your-user/aegis-venv/bin/python",
  "binary": "/home/your-user/aegis-build/simulator/aegis-simulator"
}
```

The launcher reuses `.env`, `.env.commands`, your administrator account and the
certificate/key at `.local/tls/cert.pem` and `.local/tls/key.pem`. It does not
install dependencies, migrate the database, renew certificates,
or change Windows certificate trust. Finish those setup steps first. Check the
certificate fingerprint before accepting a browser exception. Startup failures
appear in the launcher window; check the session logs for service errors.

## Try the walkthrough

With PostgreSQL running, a built simulator/dashboard, and Playwright Chromium installed:

```bash
python scripts/run_demo.py --binary build/release/simulator/aegis-simulator \
  --output outputs/demo --record
```

This runs a roughly two-minute browser walkthrough against a disposable database:
live model data, a physical fault and recovery, an applied command, a rejection,
a lost acknowledgment shown as unknown, and a communication interruption. It saves
screenshots and a silent browser recording under the ignored output directory.
Use `--headed` to watch it locally. It does not reset your development database.
[Demo steps, screenshots, and narration](docs/demo.md).

## Add your own spacecraft

Sign in as an administrator and choose **Add spacecraft**. For a simulated
satellite, enter its name, unique ID, starting battery, temperature, altitude and
mode, then press **Start**. It runs the existing C++ models through the same TCP,
database and dashboard pipeline. **Stop** ends that process without deleting its
telemetry. The original demonstration satellite remains available.

Choose **External telemetry** to register your own spacecraft's data source.
Save the one-time adapter credential privately. Your local ground-station adapter
must translate actual readings to [AEGIS Protocol v1](docs/protocol.md#external-telemetry-adapters);
AEGIS does not connect directly to radio hardware or verify the physical source.
External spacecraft cannot receive commands from AEGIS.

The Windows launcher starts the simulation controller automatically. For a manual
Linux session, run this in another terminal from the repository root:

```bash
python -m aegis_ground.fleet_worker --env-file .env.commands \
  --binary build/release/simulator/aegis-simulator --output .local/fleet
```

There are up to eight additional profiles. Names and starting parameters are
fixed after creation in this first version; profile removal and credential
rotation are not implemented. Requested simulations resume when the launcher is
reopened. Process status and telemetry freshness are shown separately; a running
process alone does not prove that data is arriving. A crashed simulation needs
an explicit **Start** to retry.

## Tests and measured results

Local checks passed 80 C++ tests, 268 ground-station tests, 12 launcher checks,
and 20 frontend tests.
Debug, Release, ASan/UBSan, database, cross-language, and real-browser checks are
covered separately. [Running the checks](docs/testing.md).

| Qualified local workload | Readings verified | Ingestion p95 | Command application p95 |
|---|---:|---:|---:|
| One spacecraft, 10 Hz, 30 minutes | 18,000 | 20.9 ms | 377 ms |
| Three spacecraft, 5 Hz each, 10 minutes | 9,000 | 35.7 ms | 386 ms |

Every stored payload matched a deterministic C++ replay. Recovery checks met the
ten-second target at their documented restore/restart boundaries. Core coverage
was 91.29% C++ lines and 92.53% Python statements. These are laptop measurements,
not flight qualification or a guarantee for other hardware.
[Benchmarks, method and limits](docs/results.md).

The most useful lessons were about boundaries: accepted isn't applied, missing an
ACK isn't proof of failure, live snapshots aren't complete history, and elapsed
time measurements need a checked clock source. Those choices matter more here
than adding another service or framework.

## Security and limits

Spacecraft TCP uses a plaintext bearer handshake on trusted local access; it is
not an encrypted satellite uplink. The API requires local HTTPS and server-managed
sessions. Commands are opt-in, validated, boot-bound, and checked against roles.
Keep credentials and private keys out of Git and browser configuration.

Models are simplified, outages can lose telemetry, and storage has no disk spool
or automatic retention policy. Short local soaks do not prove indefinite
leak-free operation. This is a learning project, not flight software or a system
for public internet deployment. [Threat model](docs/security.md) ·
[Architecture](docs/architecture.md).

## License

No license has been assigned to AEGIS's original code yet. Existing third-party
notices are preserved in [the dashboard notices](dashboard/THIRD_PARTY_NOTICES.md)
and [C++ package notices](docs/third-party/nlohmann-json.txt) /
[GoogleTest notice](docs/third-party/googletest.txt); they do not license the whole project.
