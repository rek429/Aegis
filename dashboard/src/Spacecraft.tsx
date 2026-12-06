import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { get } from './data'
import { action, useOperator } from './session'

export type Profile = {
  id: string
  name: string
  kind: 'simulated' | 'external'
  desired_running: boolean
  state: string
  error: string | null
}
export type Fleet = {
  controller_online: boolean
  capacity: number
  profiles: Profile[]
}

export default function Spacecraft({
  onSelect,
}: {
  onSelect: (identity: string) => void
}) {
  const operator = useOperator()
  const [fleet, setFleet] = useState<Fleet | null>(null)
  const [kind, setKind] = useState<'simulated' | 'external'>('simulated')
  const [message, setMessage] = useState('')
  const [credential, setCredential] = useState<{
    id: string
    token: string
  } | null>(null)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    const load = () => {
      void get<Fleet>('/api/v1/fleet', controller.signal)
        .then(setFleet)
        .catch((error) => {
          if (!controller.signal.aborted) setMessage(String(error))
        })
    }
    load()
    const timer = setInterval(load, 2000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [])

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || !operator) return
    const form = event.currentTarget
    const data = new FormData(form)
    const profile = {
      id: data.get('id'),
      name: data.get('name'),
      kind,
      ...(kind === 'simulated'
        ? {
            simulation: {
              battery_percent: Number(data.get('battery')),
              temperature_c: Number(data.get('temperature')),
              altitude_km: Number(data.get('altitude')),
              mode: data.get('mode'),
            },
          }
        : {}),
    }
    setBusy(true)
    setMessage('')
    setCredential(null)
    try {
      const created = await action<{ id: string; spacecraft_token?: string }>(
        '/api/v1/fleet',
        'POST',
        profile,
        operator.csrf,
      )
      if (created.spacecraft_token)
        setCredential({ id: created.id, token: created.spacecraft_token })
      setFleet(await get<Fleet>('/api/v1/fleet'))
      setMessage(
        kind === 'simulated'
          ? 'Spacecraft added. Press Start to run its C++ simulation.'
          : 'External spacecraft registered. Configure your local telemetry adapter below.',
      )
      form.reset()
    } catch (error) {
      setMessage(String(error))
    } finally {
      setBusy(false)
    }
  }

  async function control(identity: string, operation: 'start' | 'stop') {
    if (busy || !operator) return
    setBusy(true)
    setMessage('')
    try {
      await action(
        `/api/v1/fleet/${encodeURIComponent(identity)}/${operation}`,
        'POST',
        {},
        operator.csrf,
      )
      setFleet(await get<Fleet>('/api/v1/fleet'))
      setMessage(
        `${operation === 'start' ? 'Start' : 'Stop'} requested for ${identity}.`,
      )
    } catch (error) {
      setMessage(String(error))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="fleet-page">
      <section className="panel">
        <h2>Add spacecraft</h2>
        <p>
          Run a simulated satellite, or receive data from your own spacecraft
          through a local ground-station adapter.
        </p>
        {operator?.role === 'administrator' ? (
          <form className="fleet-form" onSubmit={(event) => void create(event)}>
            <label>
              Source
              <select
                value={kind}
                onChange={(event) => setKind(event.target.value as typeof kind)}
              >
                <option value="simulated">Simulated satellite</option>
                <option value="external">External telemetry</option>
              </select>
            </label>
            <label>
              Name
              <input
                name="name"
                required
                maxLength={64}
                placeholder="My CubeSat"
              />
            </label>
            <label>
              Spacecraft ID
              <input
                name="id"
                required
                pattern="[A-Za-z0-9_-]{1,32}"
                maxLength={32}
                placeholder="CUBESAT-01"
              />
            </label>
            {kind === 'simulated' ? (
              <>
                <label>
                  Starting battery (%)
                  <input
                    name="battery"
                    type="number"
                    min={0}
                    max={100}
                    step="any"
                    defaultValue={80}
                    required
                  />
                </label>
                <label>
                  Starting temperature (°C)
                  <input
                    name="temperature"
                    type="number"
                    min={-100}
                    max={150}
                    step="any"
                    defaultValue={20}
                    required
                  />
                </label>
                <label>
                  Orbit altitude (km)
                  <input
                    name="altitude"
                    type="number"
                    min={100}
                    max={2000}
                    step="any"
                    defaultValue={500}
                    required
                  />
                </label>
                <label>
                  Starting mode
                  <select name="mode" defaultValue="safe">
                    <option>safe</option>
                    <option>nominal</option>
                    <option>science</option>
                  </select>
                </label>
                <p className="notice">
                  Nominal starts need at least 20% battery and -10 to 60 °C.
                  Science starts need at least 30% battery and 0 to 50 °C. Safe
                  mode supports the full starting ranges.
                </p>
              </>
            ) : (
              <p className="notice">
                Telemetry only. Your adapter must translate ground-station
                readings into AEGIS Protocol v1. This does not connect directly
                to radio hardware or enable spacecraft commands. Do not invent
                missing measurements to satisfy the schema.
              </p>
            )}
            <button
              type="submit"
              disabled={
                busy || !fleet || fleet.profiles.length >= fleet.capacity
              }
            >
              Add spacecraft
            </button>
          </form>
        ) : (
          <p className="notice">
            An administrator can register spacecraft and start or stop
            simulations.
          </p>
        )}
        {message && <p role="status">{message}</p>}
        {credential && (
          <div className="notice">
            <h3>Save the adapter credential for {credential.id}</h3>
            <p>
              Shown once. Store it privately on your local adapter; it will not
              be available after leaving this page. The connection is
              trusted-local TCP, not an encrypted uplink.
            </p>
            <label>
              Spacecraft token
              <input
                className="mono"
                readOnly
                value={credential.token}
                onFocus={(event) => event.currentTarget.select()}
              />
            </label>
            <button onClick={() => setCredential(null)}>Hide credential</button>
          </div>
        )}
        <p>
          Connect your adapter to the collector address and port in your local
          configuration (default <code>127.0.0.1:9100</code>), using its
          registered ID and token. See{' '}
          <a
            href="https://github.com/rek429/Aegis/blob/main/docs/protocol.md"
            target="_blank"
            rel="noreferrer"
          >
            the protocol guide
          </a>{' '}
          for framing, handshakes, units and required fields. External data can
          come from a live ground station or a replay; AEGIS does not verify its
          physical origin.
        </p>
      </section>
      <section className="panel">
        <h2>Your spacecraft</h2>
        <p>
          {fleet?.controller_online
            ? 'Simulation controller online.'
            : 'Simulation controller offline. Open AEGIS with the Windows launcher to start simulations.'}{' '}
          Up to {fleet?.capacity ?? 8} additional spacecraft. The original
          demonstration spacecraft remains available in the selector.
        </p>
        {fleet?.profiles.map((profile) => (
          <article className="fleet-card" key={profile.id}>
            <div>
              <h3>{profile.name}</h3>
              <p>
                <code>{profile.id}</code> ·{' '}
                {profile.kind === 'simulated'
                  ? 'C++ simulation'
                  : 'External telemetry · read only'}
              </p>
              <p>
                {profile.kind === 'external'
                  ? 'Waiting for / receiving adapter telemetry; check Overview for connection freshness.'
                  : `Requested: ${profile.desired_running ? 'running' : 'stopped'} · Process: ${fleet.controller_online ? profile.state : 'unknown (controller offline)'}`}
              </p>
              {profile.error && (
                <p role="alert">
                  {profile.error}. Check local launcher logs; starting again
                  explicitly retries.
                </p>
              )}
            </div>
            <div className="fleet-actions">
              <button onClick={() => onSelect(profile.id)}>
                View telemetry
              </button>
              {profile.kind === 'simulated' &&
                operator?.role === 'administrator' && (
                  <>
                    <button
                      disabled={
                        busy ||
                        !fleet.controller_online ||
                        (profile.desired_running && profile.state !== 'error')
                      }
                      onClick={() => void control(profile.id, 'start')}
                    >
                      Start
                    </button>
                    <button
                      disabled={busy || !profile.desired_running}
                      onClick={() => void control(profile.id, 'stop')}
                    >
                      Stop
                    </button>
                  </>
                )}
            </div>
          </article>
        ))}
        {fleet && fleet.profiles.length === 0 && (
          <p>No additional spacecraft yet. Add one above.</p>
        )}
      </section>
    </section>
  )
}
