# Satellite simulation

The C++ library owns all simulated state. It has no ground-station, database,
dashboard, network, wall-clock, or operating-system service dependency. The CLI
can advance the models faster than real time and emit actual state as JSONL.
The original diagnostic-clock command remains available unchanged.

```bash
/tmp/aegis-build-debug/simulator/aegis-simulator --simulate --config simulator/config/default.conf --steps 6000
/tmp/aegis-build-debug/simulator/aegis-simulator --simulate --config simulator/config/eclipse.conf --steps 100
```

The first command advances 600 seconds using 6,000 steps of 0.1 s and emits 600
snapshots at 1 Hz simulation time. It does **not** wait ten wall-clock minutes or
send TCP frames. A later transport/scheduler will pace and envelope these payloads.
There is no t=0 sample. CLI options override the file after it has been validated.
`--simulate --help` lists the supported switches. The maximum CLI run is 100,000
physics steps; a shorter-than-one-report run is rejected rather than silently
emitting nothing. A valid run can end between report boundaries: only due samples
are emitted and the final unreported physics step is not an extra sample.

## Deterministic state and ownership

`simulation/config.hpp` contains validated parameter structs; `state.hpp` contains
state values and units; `subsystems/models.hpp` exposes pure functions for each
model. `Spacecraft` coordinates them and owns the clock, current state, calibrated
panel factor, and generated telemetry sequence.

At each fixed step: evaluate orbit/eclipse at the new simulation time; calculate
solar generation and mode load; integrate battery energy; integrate temperature;
then publish the candidate state. If a model fails, the prior state, time and
telemetry sequence remain unchanged. Power inputs are held at the right endpoint
for the integration interval; eclipse boundaries are resolved to the selected
step, not a substep event solver. Electrical power fields describe that interval;
stored energy, voltage proxy, temperature and position describe its endpoint.

A seeded `std::mt19937` draws one panel calibration factor per spacecraft:
`1 + (2u - 1) * power.calibration_variation`, where `u` is the first engine integer
divided by its maximum. This models fixed panel conversion variation, not sensor
noise or a changing Sun. No platform-specific random distribution, wall-clock
seed, or random draw per telemetry sample is used. Setting variation to zero
disables the effect. Identical config, seed, steps and binary produce identical
JSONL bytes. Different compilers/libm implementations may differ in final floating
bits; the tests use numerical tolerances for analytic/reference comparisons.

Reporting rate only selects steps to snapshot. It cannot alter the physics loop
or random state. Integer microseconds prevent accumulated floating clock drift.
The configured reporting period must be integral and a multiple of the step.

## Orbit and eclipse

The model uses a spherical Earth of radius 6,378 km, a circular orbit radius
`r = R + altitude`, and mean motion `n = sqrt(mu / r^3)`. The chosen gravitational
parameter is `mu = 398600.435507 km^3/s^2`, from
[NASA/JPL astrodynamic parameters](https://ssd.jpl.nasa.gov/astro_par.html).
The approximate radius agrees with the sphere convention described in
[NASA's Earth fact sheet](https://nssdc.gsfc.nasa.gov/planetary/factsheet/earthfact.html).

Rotate `[r cos(theta), r sin(theta), 0]` by inclination and ascending node to get
Earth-centered inertial (ECI) position. `theta = initial_anomaly + n*t` is reduced
modulo a turn. Earth-fixed longitude subtracts rotation at one sidereal day per
86,164.09054 seconds (also tabulated by JPL). ECI and Earth-fixed axes are aligned
at simulation t=0; there is no real ephemeris epoch. Latitude is **geocentric**;
longitude is wrapped to [-180,180). This is not WGS84 geodetic positioning.

The Sun is a fixed unit vector along ECI +X. An external point is eclipsed when
`x < 0` and `hypot(y,z) < R`; exact tangency is sunlit. This cylindrical shadow
omits penumbra, Sun motion and finite angular size. The circular model omits drag,
oblateness, perturbations, eccentricity, Earth seasons and orbit determination.
Altitude is constant by definition; latitude/longitude evolve from orbital motion.
The model supports 100–2,000 km altitude and at most one simulated year.

## Attitude, sunlight and loads

Attitude is a scalar-first quaternion `[w,x,y,z]` mapping body axes to inertial
axes. Inputs are normalized, rejecting nonfinite or near-zero norm. The panel
normal is body +X rotated into ECI. The illuminated fraction is
`max(0, dot(panel_normal, sun_direction))`; it is zero in eclipse. Generation is
`irradiance * panel_area * efficiency * calibration_factor * illuminated_fraction`.
The default 1,361 W/m² irradiance is a chosen constant solar input, not a measured
reading. Attitude is a held orientation with a validated C++ setter; rotational
dynamics, actuators and automatic Sun tracking are not implemented.

Modes change electrical demand: safe (8 W), nominal (20 W), science (35 W) by
default. All modes may enter safe; science may return to nominal. Safe must pass
through nominal to reach science. Nominal entry from safe requires battery >=20%
and temperature -10..60 °C; science entry requires >=30% and 0..50 °C, inclusive.
Same-mode requests are no-ops; invalid enums or unsafe entry preserve the old mode.
Initial modes use the same entry guards. These are demonstration policy choices,
not spacecraft-qualified safety limits. There is no autonomous mode switching yet;
mode/attitude setters take effect on inputs for the next physics step.

## Battery and bus

Energy is stored in Wh, powers are W, and `dt` is seconds. Solar power supplies
the load first. A surplus charges the battery up to charge-power and capacity
limits, with `delta_E = P_charge * eta_charge * dt / 3600`. A deficit draws battery
power up to discharge-power and remaining-energy limits, with
`delta_E = -P_discharge * dt / (3600 * eta_discharge)`. Unused surplus is recorded
as curtailed power; unmet demand is recorded as unserved power. Charge/discharge
losses belong to the storage balance, not fictitious delivered load.

The bus invariant is `solar + battery_power = supplied_load + curtailed`, with
battery power positive on discharge and negative on charge. Stored energy remains
within [0,capacity] and battery percentage within [0,100]; only floating roundoff
is clamped after computing physical saturation. The bus-voltage proxy is
`10.8 + 1.8 * state_of_charge` when a source is available, otherwise 0 V. This is a
simple source/charge indicator, not a regulator, current, resistance, degradation,
or electrochemical model. Independent electrical sampling at dt=0 observes current
power limits without changing energy; spacecraft advancement always uses dt>0.

## Thermal model

A single isothermal body stores heat with capacity `C` in J/K:

`C * dT/dt = Q_solar + Q_background + f_internal * P_supplied - epsilon*sigma*A*(T^4 - T_sink^4)`.

All temperatures in the model are Kelvin; output converts to Celsius.
`Q_solar = irradiance * body_sun_area * absorptivity * illuminated_fraction`, with
zero solar heat in eclipse. Panel electrical area and exposed body heating area
are separate effective areas. Background heat is a configurable constant proxy;
Earth IR, albedo, conduction, gradients, detailed panel heat and battery losses
are not explicitly modeled. The coefficient is `sigma = 5.670374419e-8 W/(m² K⁴)`.
The role of absorption, emissivity and radiative energy balance is described in
[NASA's small-spacecraft thermal-control reference](https://www.nasa.gov/smallsat-institute/sst-soa/thermal-control/).

Backward Euler evaluates radiation at the new temperature. Its residual is
strictly increasing, allowing a fixed 80-iteration bisection on [3,1000] K.
An out-of-envelope solution raises an error instead of clipping temperature or
emitting NaN/inf. This stable method is first-order accurate, not exact physics.
Tests compare it to zero-radiation analytical heating, equilibrium and cooling,
and verify <0.001 K change when refining default 1 s steps to 0.1 s over 600 s.

## Configuration

Files are plain `key=value` lines, with `#` comments and optional whitespace.
Missing keys retain defaults. Unknown/duplicate keys, malformed numbers, unsafe
identities, nonfinite values and files over 16 KiB are rejected before execution.
No environment variables, shell interpolation, includes, or expressions are read.

| Key | Default | Accepted range / unit |
|---|---|---|
| spacecraft_id | AEGIS-SAT-001 | 1–32 ASCII letters, digits, `_`, `-` |
| step_us | 100000 | 1000..1000000 µs, divides reporting period |
| telemetry_hz | 1 | 1..100 Hz, divides 1000000 into an integer period |
| seed | 42 | unsigned 32-bit integer, including zero |
| mode | nominal | safe / nominal / science, entry guards apply |
| attitude.w / .x / .y / .z | 1 / 0 / 0 / 0 | finite, nonzero total norm; normalized on use |
| battery.capacity_wh | 100 | 0.1..10000 Wh |
| battery.initial_percent | 80 | 0..100% |
| battery.charge_efficiency / .discharge_efficiency | 0.95 | 0.01..1 |
| battery.max_charge_w / .max_discharge_w | 60 / 80 | 0..10000 W |
| power.irradiance_w_m2 | 1361 | 0..2000 W/m² |
| power.panel_area_m2 | 0.12 | 0..10 m² |
| power.panel_efficiency | 0.28 | 0..1 |
| power.calibration_variation | 0.01 | 0..0.1, fractional half-width |
| power.safe_load_w / .nominal_load_w / .science_load_w | 8 / 20 / 35 | 0..10000 W, ordered by mode |
| thermal.initial_k / .sink_k | 293.15 / 3 | 3..1000 K |
| thermal.capacity_j_k | 2000 | 1..10000000 J/K |
| thermal.absorptivity / .emissivity / .internal_heat_fraction | 0.6 / 0.8 / 0.8 | 0..1 |
| thermal.sun_area_m2 / .radiator_area_m2 | 0.05 / 0.2 | 0..10 m² |
| thermal.background_w | 10 | 0..10000 W |
| orbit.altitude_km | 410 | 100..2000 km |
| orbit.inclination_deg | 51.6 | 0..180 degrees |
| orbit.ascending_node_deg / .initial_anomaly_deg | 0 / 0 | 0..360 degrees |

## Telemetry boundary

Each generated sample copies committed model state. JSON uses the classic numeric
locale, finite numbers, round-trip precision and deterministic field order. It
includes identity, generated sample sequence, simulation time, reporting rate,
electrical fields, temperature, orbit, attitude, mode and derived status flags.
Flags identify battery <10%, unmet power, or temperature outside -20..70 °C;
they are not a persisted fault detector or an implemented recovery policy.

The standalone JSONL format is an **internal payload**. The separate networking
layer wraps model snapshots in the v1 envelope with boot IDs, wire sequence,
UTC timestamps, handshake and framing; see [networking](networking.md).
Runtime numerical/model failures stop the CLI with exit code 2 and an error on
stderr; already emitted valid samples remain valid. Invalid startup configuration
produces no telemetry. stdout contains only complete JSONL samples during success.


## Deterministic fault schedules

Both model-only and TCP modes accept `--faults FILE`. The default has no injection.
Fault operation specifies bounded half-open simulation-time windows,
physical effects, validity metadata, recovery and accelerated bench assumptions.
Schedules alter existing power/thermal models; they do not introduce database or
UI dependencies, automatic command issuance, or hardcoded demonstration snapshots.
