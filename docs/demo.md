# Trying the demo

The walkthrough uses the real C++ simulator, TCP collector, PostgreSQL, HTTPS API,
and React dashboard. It creates a new random `aegis_test_` database and temporary
accounts/certificate, then removes those resources. It does not reset development
accounts, telemetry, or the normal database volume.

## Run it

Complete [setup](../README.md#run-it-locally), build the dashboard and simulator, and leave
PostgreSQL running. Use Python, Node, and Chromium in the same Linux/WSL environment.
Install the browser from `dashboard/` with `npx playwright install chromium --only-shell`.
Chromium also needs its Linux runtime libraries; see [testing](testing.md).
From the root with the project Python environment active:

```bash
python scripts/run_demo.py --binary build/release/simulator/aegis-simulator \
  --output outputs/demo --record
```

Choose a new output directory for every run. Add `--headed` to watch the browser;
omit it for headless capture. `--node /path/to/node` and a different `--binary`
allow external build/tool directories. `--env-file` selects the local database
configuration; credentials never belong in command arguments. The database role
needs permission to create/drop these disposable databases.

The browser signs in with a generated operator account before the simulator
starts. It then follows simulator time, so startup speed does not skip the first
fault. Passwords go through stdin, not command arguments or Vite variables.
The test certificate exception is scoped to that browser/client only.
Git is optional: a clone records its starting revision in `report.json`; a ZIP
download or unavailable Git records `source_revision: null` and still runs the
same checks. This field is provenance, not a substitute for replay validation.

## What happens

| Simulation time | What to look for |
|---|---|
| 0–20 s | Model-generated power, battery, thermal and orbital state; Overview and Subsystems |
| 20–30 s | Physical power/thermal faults and a brief invalid sensor sample; inspect stored alert evidence |
| About 30 s | Status request is applied; a protocol-valid 8 Hz request is rejected because it conflicts with the 100 ms physics step |
| About 55 s | Later temperature readings support thermal recovery; alerts become resolved |
| 60–68 s | ACK loss: a status request becomes unknown, without claiming it failed or succeeded |
| About 75 s | A new status request is applied; the earlier unknown ID remains unknown |
| 85–91 s | Communication interruption, followed by reconnect and fresh telemetry |
| 110–120 s | History charts and the recovered overview |

The scenario is [demo.faults](../simulator/scenarios/demo.faults), using the existing
[accelerated thermal bench configuration](../simulator/scenarios/recovery.conf).
Its thermal capacity and heating are chosen for a short software demonstration,
not calibrated satellite behavior. Faults change the models/transport; no values
or alerts are injected into the browser. The 8 Hz rejection leaves the model's
reporting rate unchanged, so every stored payload can be checked against replay.

The runner checks durable command states, actual recovery evidence, and all stored
payloads against an independent C++ replay. Counts can vary slightly with startup
and shutdown; the walkthrough is not a throughput or timing acceptance benchmark.
The separate [Measured results](results.md) provide those measurements.

## Screenshots

These are reviewed captures from the real walkthrough with generated local
accounts and simulator data. They contain no real account passwords, private
keys, cookies, or command capabilities. Boot and command UUIDs are identifiers,
not authentication tokens. The orbital drawing is a labeled schematic.

- [Overview](images/overview.png): current model state before the fault.
- [Subsystems](images/subsystems.png): power, attitude, position, and sensor validity.
- [Telemetry](images/telemetry.png): actual stored history, heating/cooling, and gaps.
- [Active faults](images/fault-active.png) and [recovery](images/fault-recovered.png).
- [Evidence](images/fault-evidence.png): the durable alert projection.
- [Commands](images/commands.png): applied, rejected, and unknown outcomes together.
- [Sign-in](images/login.png): captured before entering credentials.

Normal runs leave assets in ignored `outputs/`. To refresh documentation images,
inspect the new captures first, then copy only the selected PNGs to `docs/images/`.
Do not copy videos, session state, logs, or temporary credentials into tracked assets.

## Recording and narration

`--record` saves a **silent browser recording** as `demo.webm` in the output
folder. It records the actual walkthrough, not a mockup or an edited recreation.
The recording stays local and ignored. Narration has not been recorded; the
script below is for a roughly two-minute narrated edit. Add the README architecture
diagram as an optional closing still; it is not part of the raw browser capture.

> This is AEGIS, a local spacecraft simulation and ground-control project I built
> with C++ and Python. The readings come from C++ models, travel over TCP to a
> Python collector, and are stored in PostgreSQL. FastAPI serves that state to
> this React dashboard.
>
> I'm using an accelerated thermal model for this short demo. At twenty seconds,
> the schedule changes the actual heat and power inputs. The ground station
> records an alert with the readings that triggered it. It marks recovery only
> when later telemetry supports that change.
>
> Commands take the opposite route. This status request has an applied result
> tied to a physics step. The rate request is valid for the protocol but incompatible
> with this simulation step, so the executor rejects it.
>
> Here I suppress acknowledgments. The command may have run, but the ground
> station cannot confirm its outcome, so it shows unknown. A later successful
> request does not relabel the earlier command.
>
> Next, a communication fault interrupts the connection. The system distinguishes
> stale telemetry from fresh data after reconnect, and the charts retain gaps.
>
> The engineering work was in these boundaries: matching parsers, bounding queues,
> recording uncertainty, and checking results with deterministic replay. Those
> are the problems I wanted to explore with this project.

For manual recording, run the three normal services from the README, sign in
before starting the simulator, and pass `--config simulator/scenarios/recovery.conf
--faults simulator/scenarios/demo.faults` through `scripts/run_simulator.py`.
Refresh after the spacecraft connects. Use a local test account, hide terminals
containing configuration, keep browser developer tools closed, and review the
recording before sharing. The automated walkthrough avoids manual timing edits.
