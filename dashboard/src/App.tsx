import { lazy, Suspense, useEffect, useState } from 'react'
import { commandState, display, get, number, utc } from './data'
import type { Craft } from './data'
import { useMission } from './useMission'
import './App.css'
import CommandPanel from './CommandPanel'
import Administration from './Administration'
import Spacecraft from './Spacecraft'
import type { Fleet, Profile } from './Spacecraft'
import { useOperator } from './session'
const Chart = lazy(() => import('./Chart'))
function Badge({
  children,
  tone = '',
}: {
  children: React.ReactNode
  tone?: string
}) {
  return <span className={`badge ${tone}`}>{children}</span>
}
function Metric({
  title,
  value,
  unit,
}: {
  title: string
  value: unknown
  unit: string
}) {
  return (
    <article className="metric" data-metric={title}>
      <p className="label">{title}</p>
      <p className="reading">
        {display(value)} <small>{unit}</small>
      </p>
      <p className="muted">Last reported measurement</p>
    </article>
  )
}

const operations = {
  request_status: 'No parameters. Reads current model status.',
  set_telemetry_rate: 'Integer Hz compatible with the physics step.',
  set_mode: 'safe, nominal or science; simulator entry guards apply.',
  request_diagnostics: 'No parameters. Reads bounded diagnostic state.',
  clear_fault: 'Only telemetry_overflow. Does not clear physical alerts.',
}
export default function App() {
  const operator = useOperator()
  const [craft, setCraft] = useState<Craft[]>([]),
    [identity, setIdentity] = useState(''),
    [range, setRange] = useState('5'),
    [page, setPage] = useState('Overview'),
    [initialError, setInitialError] = useState(''),
    [detail, setDetail] = useState<unknown>(null),
    [operation, setOperation] =
      useState<keyof typeof operations>('request_status')
  const mission = useMission(identity, range)
  const [profiles, setProfiles] = useState<Profile[]>([])
  useEffect(() => {
    const controller = new AbortController()
    const load = () => {
      void get<Fleet>('/api/v1/fleet', controller.signal)
        .then((fleet) => setProfiles(fleet.profiles || []))
        .catch(() => {})
    }
    load()
    const timer = setInterval(load, 2000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [])
  const external = profiles.some(
    (profile) => profile.id === identity && profile.kind === 'external',
  )
  useEffect(() => {
    const controller = new AbortController()
    const load = () => {
      void get<Craft[]>('/api/v1/spacecraft', controller.signal)
        .then((list) => {
          setCraft(list)
          setIdentity((previous) => previous || list[0]?.id || '')
          setInitialError('')
        })
        .catch((err) => {
          if (!controller.signal.aborted) setInitialError(String(err))
        })
    }
    load()
    const timer = setInterval(load, 15000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [])
  const snapshot = mission.snapshot,
    reading =
      snapshot?.latest?.boot_id === snapshot?.spacecraft?.active_boot_id
        ? snapshot?.latest || null
        : null,
    active = snapshot?.alerts.filter((a) => a.status !== 'resolved') || []
  const current =
    mission.link === 'Live' &&
    mission.snapshotAge < 6 &&
    mission.age !== null &&
    mission.age < 5 &&
    snapshot?.spacecraft?.freshness.connection_status === 'connected'
  const severity = !reading
    ? 'Unknown'
    : snapshot?.spacecraft?.freshness.connection_status === 'disconnected'
      ? 'Disconnected'
      : !current
        ? 'Stale'
        : active.some((a) => a.severity === 'critical')
          ? 'Critical'
          : active.length
            ? 'Warning'
            : 'Nominal'
  async function inspect(kind: string, id: string) {
    try {
      setDetail(await get(`/api/v1/${kind}/${encodeURIComponent(id)}`))
    } catch (err) {
      setDetail({ error: String(err) })
    }
  }
  const invalid =
    (reading?.payload.sensor_validity as Record<string, boolean> | undefined)
      ?.temperature === false
  return (
    <div className="shell">
      <aside className="sidebar">
        <a className="brand" href="#main">
          <span className="brand-icon">A</span>
          <span>
            AEGIS<small>MISSION OPERATIONS</small>
          </span>
        </a>
        <p className="nav-label">GROUND SEGMENT / LOCAL</p>
        <nav aria-label="Mission navigation">
          {[
            'Overview',
            'Subsystems',
            'Telemetry',
            'Faults',
            'Commands',
            'Spacecraft',
            ...(operator?.role === 'administrator' ? ['Administration'] : []),
          ].map((name, i) => (
            <button
              key={name}
              aria-current={page === name ? 'page' : undefined}
              onClick={() => setPage(name)}
            >
              <span className="nav-number">0{i + 1}</span>
              {name}
            </button>
          ))}
        </nav>
        <div className="side-footer">
          <span className="status-dot" /> LOCAL GROUND STATION
          <p>
            Simulation / adapter telemetry
            <br />
            No hardware uplink
          </p>
        </div>
      </aside>
      <main id="main" className="workspace">
        <header className="topbar">
          <div className="breadcrumb">
            MISSION CONTROL <span>/</span> {page.toUpperCase()}
          </div>
          <Badge tone={mission.link === 'Live' ? 'nominal' : 'warning'}>
            Dashboard link · {mission.link}
          </Badge>
        </header>
        <section className="title-row">
          <div>
            <p className="eyebrow">AEGIS GROUND STATION</p>
            <h1>{page === 'Overview' ? 'Mission overview' : page}</h1>
            <p className="muted">
              Observed spacecraft state. Durable evidence. Explicit uncertainty.
            </p>
          </div>
          <label>
            Spacecraft
            <select
              value={identity}
              onChange={(e) => {
                setIdentity(e.target.value)
                setDetail(null)
              }}
            >
              <option value="">Select spacecraft</option>
              {[
                ...new Set([
                  ...craft.map((c) => c.id),
                  ...profiles.map((p) => p.id),
                ]),
              ].map((id) => (
                <option key={id} value={id}>
                  {profiles.find((p) => p.id === id)?.name || id} · {id}
                </option>
              ))}
            </select>
          </label>
        </section>
        {operator?.role === 'administrator' && page !== 'Spacecraft' && (
          <button
            className="add-spacecraft"
            onClick={() => setPage('Spacecraft')}
          >
            Add spacecraft
          </button>
        )}
        {page === 'Spacecraft' && (
          <Spacecraft
            onSelect={(id) => {
              setIdentity(id)
              setPage('Overview')
            }}
          />
        )}
        {(initialError || mission.error) && (
          <div role="alert" className="notice critical">
            Data request unavailable: {initialError || mission.error}. Retained
            values are not current.
          </div>
        )}
        {!identity && page !== 'Spacecraft' && (
          <div className="panel empty">
            {initialError
              ? 'Ground station unavailable.'
              : 'No spacecraft registered. Start the collector and simulator.'}
          </div>
        )}
        {identity && page !== 'Spacecraft' && (
          <>
            <section
              className="mission-strip"
              data-spacecraft={snapshot?.spacecraft?.id || ''}
              data-reading-id={reading?.id ?? ''}
              data-boot={reading?.boot_id ?? ''}
            >
              <div>
                <span className="label">SPACECRAFT CONDITION</span>
                <Badge tone={severity.toLowerCase()}>{severity}</Badge>
              </div>
              <div>
                <span className="label">COMMUNICATION</span>
                <strong>
                  {mission.link === 'Live' && mission.snapshotAge < 6
                    ? snapshot?.spacecraft?.freshness.connection_status ||
                      'Unknown'
                    : 'Unknown'}
                </strong>
              </div>
              <div>
                <span className="label">TELEMETRY AGE</span>
                <strong>
                  {mission.age === null
                    ? 'Unknown'
                    : `${mission.age.toFixed(1)} s`}
                </strong>
              </div>
              <div>
                <span className="label">OPERATING MODE</span>
                <strong>{display(reading?.payload.mode)}</strong>
              </div>
              <div>
                <span className="label">OPEN ALERTS</span>
                <strong>{snapshot ? active.length : 'Unknown'}</strong>
              </div>
            </section>
            {!current && (
              <p role="status" className="notice warning">
                {mission.link !== 'Live'
                  ? 'Live connection interrupted or connecting.'
                  : 'Telemetry is stale or unavailable.'}{' '}
                Last reported values are retained for inspection.
              </p>
            )}
            {(page === 'Overview' || page === 'Subsystems') && (
              <>
                <section className="metrics grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4">
                  <Metric
                    title="Battery charge"
                    value={number(reading, 'battery_percent')}
                    unit="%"
                  />
                  <Metric
                    title="Solar generation"
                    value={number(reading, 'solar_power_w')}
                    unit="W"
                  />
                  <Metric
                    title="Electrical load"
                    value={number(reading, 'load_power_w')}
                    unit="W"
                  />
                  <Metric
                    title="Temperature"
                    value={invalid ? null : number(reading, 'temperature_c')}
                    unit={invalid ? 'sensor invalid' : '°C'}
                  />
                </section>
                <section className="two-col">
                  <article className="panel orbit-panel">
                    <div className="panel-head">
                      <h2>Orbital state</h2>
                      <Badge>
                        {external ? 'EXTERNAL TELEMETRY' : 'MODEL TELEMETRY'}
                      </Badge>
                    </div>
                    <div className="orbit-visual" aria-hidden="true">
                      <div className="orbit-ring" />
                      <div className="planet" />
                      <span className="orbit-label">
                        {external ? 'ORBIT REFERENCE' : 'CIRCULAR ORBIT MODEL'}
                      </span>
                    </div>
                    <div className="orbit-values">
                      <Metric
                        title="Altitude"
                        value={number(reading, 'altitude_km')}
                        unit="km"
                      />
                      <Metric
                        title="Latitude"
                        value={number(reading, 'latitude_deg')}
                        unit="°"
                      />
                      <Metric
                        title="Longitude"
                        value={number(reading, 'longitude_deg')}
                        unit="°"
                      />
                    </div>
                    <p className="muted">
                      Schematic only; illustration does not plot spacecraft
                      position.
                    </p>
                  </article>
                  <article className="panel">
                    <div className="panel-head">
                      <h2>Spacecraft record</h2>
                      <Badge tone={current ? 'nominal' : 'warning'}>
                        {current ? 'Received' : 'Retained'}
                      </Badge>
                    </div>
                    <dl className="record">
                      <dt>Active boot</dt>
                      <dd className="mono">
                        {snapshot?.spacecraft?.active_boot_id || 'Unknown'}
                      </dd>
                      <dt>Reporting rate</dt>
                      <dd>
                        {display(number(reading, 'telemetry_rate_hz'), 0)} Hz
                      </dd>
                      <dt>Simulation clock</dt>
                      <dd>
                        {reading
                          ? `${(reading.simulation_time_us / 1e6).toFixed(3)} s`
                          : 'Unknown'}
                      </dd>
                      <dt>Receipt UTC</dt>
                      <dd>{reading ? utc(reading.received_at) : 'Unknown'}</dd>
                      <dt>Telemetry sequence</dt>
                      <dd>{reading?.telemetry_sequence ?? 'Unknown'}</dd>
                      <dt>Eclipse</dt>
                      <dd>
                        {reading ? String(reading.payload.eclipsed) : 'Unknown'}
                      </dd>
                    </dl>
                    <p className="muted">
                      Simulation time is boot-relative. Receipt time is ground
                      UTC.
                    </p>
                  </article>
                </section>
              </>
            )}
            {page === 'Subsystems' && (
              <section className="two-col">
                {[
                  {
                    title: 'Power & battery · Wh, V, W',
                    keys: [
                      'battery_energy_wh',
                      'bus_voltage_v',
                      'supplied_power_w',
                      'unserved_power_w',
                      'battery_power_w',
                    ],
                  },
                  {
                    title: 'Attitude · quaternion w,x,y,z',
                    keys: ['attitude'],
                  },
                  {
                    title: 'Orbit position · ECI km',
                    keys: ['position_eci_km'],
                  },
                  {
                    title: 'Subsystem validity',
                    keys: ['sensor_validity', 'subsystem_status'],
                  },
                ].map(({ title, keys }) => (
                  <article className="panel" key={title}>
                    <h2>{title}</h2>
                    <pre>
                      {JSON.stringify(
                        Object.fromEntries(
                          keys.map((key) => [
                            key,
                            reading?.payload[key] ?? 'Not reported',
                          ]),
                        ),
                        null,
                        2,
                      )}
                    </pre>
                  </article>
                ))}
              </section>
            )}
            {(page === 'Overview' ||
              page === 'Telemetry' ||
              page === 'Subsystems') && (
              <section>
                <div className="section-heading">
                  <div>
                    <p className="eyebrow">OBSERVATION HISTORY</p>
                    <h2>Telemetry trends</h2>
                  </div>
                  <div className="history-controls">
                    <label>
                      Receipt window
                      <select
                        value={range}
                        onChange={(e) => {
                          setRange(e.target.value)
                          mission.latest()
                        }}
                      >
                        <option value="5">Last 5 minutes</option>
                        <option value="30">Last 30 minutes</option>
                        <option value="all">All available</option>
                      </select>
                    </label>
                    <button onClick={mission.latest}>Latest page</button>
                    <button
                      disabled={mission.next === null || mission.loading}
                      onClick={() => {
                        void mission.older()
                      }}
                    >
                      Older page
                    </button>
                  </div>
                </div>
                <p className="muted">
                  {mission.loading
                    ? 'Loading history…'
                    : `${mission.rows.length} actual readings · maximum 500 per page`}
                  . Gaps break lines; no interpolated samples.
                </p>
                <div className="two-col">
                  {[
                    ['battery_percent', 'Battery charge', '%'],
                    ['solar_power_w', 'Solar generation', 'W'],
                    ['load_power_w', 'Electrical load', 'W'],
                    ['temperature_c', 'Temperature', '°C'],
                    ['altitude_km', 'Altitude', 'km'],
                  ]
                    .filter((_, i) => page !== 'Overview' || i < 4)
                    .map(([field, title, unit]) => (
                      <Suspense
                        key={field}
                        fallback={<p className="panel">Loading chart…</p>}
                      >
                        <Chart
                          rows={mission.rows}
                          field={field}
                          title={title}
                          unit={unit}
                        />
                      </Suspense>
                    ))}
                </div>
              </section>
            )}
            {(page === 'Overview' || page === 'Faults') && (
              <section className="panel">
                <div className="panel-head">
                  <h2>Fault timeline</h2>
                  <Badge>{active.length} OPEN</Badge>
                </div>
                <p className="muted">
                  Communication loss is separate from physical failure.
                  Acknowledged does not mean recovered.
                </p>
                {snapshot?.alerts.length ? (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Detected UTC</th>
                          <th>Fault / subsystem</th>
                          <th>Severity</th>
                          <th>Lifecycle</th>
                          <th>Evidence</th>
                        </tr>
                      </thead>
                      <tbody>
                        {snapshot.alerts.map((a) => (
                          <tr key={a.id}>
                            <td className="mono">{utc(a.detected_at)}</td>
                            <td>
                              {a.fault_type}
                              <small>{a.subsystem}</small>
                            </td>
                            <td>
                              <Badge
                                tone={a.status === 'resolved' ? '' : a.severity}
                              >
                                {a.severity}
                              </Badge>
                            </td>
                            <td>{a.status}</td>
                            <td>
                              <button
                                onClick={() => {
                                  void inspect('alerts', a.id)
                                }}
                              >
                                Inspect evidence
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="empty">
                    {snapshot
                      ? 'No durable alerts recorded.'
                      : 'Waiting for alert records…'}
                  </p>
                )}
              </section>
            )}
            {(page === 'Overview' || page === 'Commands') && (
              <section className="panel">
                <div className="panel-head">
                  <h2>Command activity</h2>
                  <Badge>
                    {operator && operator.role !== 'observer'
                      ? 'AUTHORIZED COMMANDS'
                      : 'READ ONLY'}
                  </Badge>
                </div>
                {external && (
                  <p className="notice">
                    External spacecraft are telemetry-only. Command execution is
                    disabled.
                  </p>
                )}
                {page === 'Commands' && !external && (
                  <div className="command-design">
                    <label>
                      Supported operation
                      <select
                        value={operation}
                        onChange={(e) =>
                          setOperation(
                            e.target.value as keyof typeof operations,
                          )
                        }
                      >
                        {Object.keys(operations).map((key) => (
                          <option key={key}>{key}</option>
                        ))}
                      </select>
                    </label>
                    <p>{operations[operation]}</p>
                    {!operator && (
                      <p className="notice">
                        Browser submission is deferred to Phase 8
                        authentication. No command capability is sent to this
                        browser. Use the guarded local API workflow.
                      </p>
                    )}
                    <CommandPanel
                      key={`${identity}:${snapshot?.spacecraft?.active_boot_id}:${operation}`}
                      identity={identity}
                      boot={snapshot?.spacecraft?.active_boot_id}
                      operation={operation}
                    />
                  </div>
                )}
                {snapshot?.commands.length ? (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Created UTC</th>
                          <th>Operation</th>
                          <th>Execution state</th>
                          <th>Result</th>
                        </tr>
                      </thead>
                      <tbody>
                        {snapshot.commands.map((c) => (
                          <tr key={c.command_id} data-command-id={c.command_id}>
                            <td className="mono">{utc(c.created_at)}</td>
                            <td>
                              {c.name}
                              {c.target_boot_id !==
                                snapshot.spacecraft?.active_boot_id && (
                                <small>Prior boot · historical result</small>
                              )}
                            </td>
                            <td>
                              <Badge
                                tone={
                                  commandState(c) === 'applied'
                                    ? 'nominal'
                                    : [
                                          'rejected',
                                          'unknown',
                                          'timed_out',
                                        ].includes(commandState(c))
                                      ? 'warning'
                                      : ''
                                }
                              >
                                {commandState(c)}
                              </Badge>
                            </td>
                            <td>
                              <button
                                onClick={() => {
                                  void inspect('command-activity', c.command_id)
                                }}
                              >
                                Inspect lifecycle
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="empty">
                    {snapshot
                      ? 'No commands recorded.'
                      : 'Waiting for command records…'}
                  </p>
                )}
                <p className="muted">
                  Accepted is receipt, not execution. Unknown remains unknown.
                  Applied results describe a specific boot and boundary.
                </p>
              </section>
            )}
          </>
        )}
        {page === 'Administration' && <Administration />}
        {detail !== null && (
          <section className="panel evidence" aria-label="Selected evidence">
            <div className="panel-head">
              <h2>Durable evidence</h2>
              <button onClick={() => setDetail(null)}>Close evidence</button>
            </div>
            <pre>{JSON.stringify(detail, null, 2)}</pre>
          </section>
        )}
        <footer>
          AEGIS / LOCAL OPERATIONS{' '}
          <span>
            C++ models → PostgreSQL ·{' '}
            {operator ? `${operator.role} session` : 'read-only browser'}
          </span>
        </footer>
      </main>
    </div>
  )
}
