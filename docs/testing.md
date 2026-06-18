# Tests

Build the [local setup](../README.md#run-it-locally) first. The simulator and Python
services run in Linux/WSL; keep their environment separate from Windows tooling.
The full local suite has 80 C++ tests, 234 Python tests and 15 frontend tests.
[Results](results.md) records the measured scope and limitations.

## C++

Keep Debug, Release and sanitizer builds separate:

```bash
cmake --preset debug
cmake --build --preset debug
ctest --preset debug
cmake --preset release
cmake --build --preset release
ctest --preset release
cmake --preset sanitized
cmake --build --preset sanitized
ctest --preset sanitized
python scripts/check_simulator_cli.py build/debug/simulator/aegis-simulator
python scripts/check_spacecraft_cli.py build/debug/simulator/aegis-simulator
```

Tests cover fixed-step time, conservation, model bounds, mode transitions,
protocol parsing, sender queues, commands and deterministic fault replay. The
sanitizer configuration enables AddressSanitizer and UndefinedBehaviorSanitizer.

## Python and PostgreSQL

Activate the project Python environment, then run:

```bash
python -m ruff check ground_station scripts
python -m ruff format --check ground_station scripts
python -m mypy ground_station/src
export AEGIS_PROTOCOL_BINARY="$PWD/build/debug/simulator/aegis-protocol"
export AEGIS_SIMULATOR_BINARY="$PWD/build/debug/simulator/aegis-simulator"
# Set AEGIS_TEST_DATABASE_URL privately to a local PostgreSQL test control database.
python -m pytest ground_station/tests
python scripts/check_repository.py
```

The test URL must use the `postgresql+psycopg` scheme, a database named
`aegis_test_...`, and a role allowed to create/drop disposable databases. Use a
private environment or local launcher, not a committed URL or a shell command
containing the real password. Tests create unique databases, migrate them, and
remove only those fixtures. Never point the suite at development data. The
integration workflow shows the variable names with synthetic CI credentials.
Without the binary/database variables, integration cases explicitly skip; skipped
cases are not evidence that the pipeline passed.

The suite checks schema parity, split/coalesced frames, malformed input, identities,
boots, sequence gaps, duplicate conflicts, reconnects, bounded recovery and durable
storage. Command tests include lost/late ACKs, process crashes, expiry and unknown
outcomes. Security tests exercise roles, session rotation/revocation, CSRF, exact
origins, throttles, audit ownership and failure handling.

## Frontend and real-process checks

```bash
cd dashboard
npm run check
npm test
npm run build
npx playwright install chromium --only-shell
cd ..
python scripts/check_security_pipeline.py \
  --binary build/release/simulator/aegis-simulator --env-file .env \
  --output outputs/security-check
```

Use Linux Node and Chromium for WSL browser checks (`--node /path/to/node` can
select an external installation). Chromium also needs its system runtime libraries;
Playwright's `npx playwright install-deps chromium` installs them on a fresh machine
if you choose to do so. The HTTPS check uses real API/collector/C++ processes and
random test accounts, exercises all five operations, verifies an incompatible
rate rejection, restarts the API with a live session, and checks audit/logout.
It does not mock API responses or reset development data.

The [demo](demo.md) additionally checks physical recovery, unknown commands and
payload replay. Smaller scripts cover each pipeline boundary:
`check_telemetry_link.py`, `check_pipeline.py`, `check_command_pipeline.py`,
`check_fault_pipeline.py`, and `check_failure_matrix.py`. Use their `--help` for
binary, environment and output options. Long [benchmarks](results.md) are separate
from regression checks and are not needed for each documentation change.

## Before sharing

`check_repository.py` checks tracked-file boundaries and local Markdown links.
It does not scan secret contents; review the entire Git history and built browser
assets too. Run `npm audit` in `dashboard/` and audit the locked Python inventory
with `pip-audit --require-hashes --disable-pip -r ground_station/requirements-dev.lock`
from a separate tooling environment. Clean advisory reports do not prove security.
Generated reports, videos, credentials and build/dependency directories stay ignored.
CI is configured, but remote execution remains unverified until actually run.


## Common setup problems

| What you see | What to check |
|---|---|
| `No module named aegis_ground` | Activate the project Python environment in that terminal and install the package from the root. |
| Database connection refused | Start the existing Compose PostgreSQL service and check the port in your local environment files; keep its volume. |
| Certificate or origin error | Use the exact configured HTTPS hostname and matching certificate. Do not disable verification globally. |
| No spacecraft listed | Start the collector, then simulator; refresh the dashboard after the first connection. |
| Command controls unavailable | Sign in as operator/admin and opt in with both `.env.commands` and simulator `--enable-commands`. |
| Demo output already exists | Choose a new `--output` directory; previous evidence is never overwritten. |
