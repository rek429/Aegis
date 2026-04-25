export type Reading = {
  id: number
  boot_id: string
  telemetry_sequence: number
  simulation_time_us: number
  received_at: string
  sent_at: string
  payload: Record<string, unknown>
  freshness?: { telemetry_age_seconds: number | null }
}
export type Craft = {
  id: string
  active_boot_id: string
  connected: boolean
  freshness: { connection_status: string; telemetry_age_seconds: number | null }
}
export type Alert = {
  id: string
  fault_type: string
  subsystem: string
  severity: string
  status: string
  detected_at: string
  evidence: unknown
  recovery: unknown
}
export type Command = {
  command_id: string
  target_boot_id: string
  name: string
  status: string
  arguments: unknown
  result: unknown
  reason_code: string | null
  created_at: string
}
export type Snapshot = {
  kind: 'snapshot'
  spacecraft: Craft | null
  latest: Reading | null
  alerts: Alert[]
  commands: Command[]
}
export const number = (r: Reading | null, key: string): number | null =>
  typeof r?.payload[key] === 'number' ? (r.payload[key] as number) : null
export const display = (value: unknown, digits = 1) =>
  typeof value === 'number' && Number.isFinite(value)
    ? value.toFixed(digits)
    : typeof value === 'string'
      ? value
      : 'Unknown'
export const utc = (value: string | number) =>
  Number.isFinite(new Date(value).getTime())
    ? new Date(value).toISOString().replace('T', ' ')
    : 'Unknown'
export function mergeReadings(
  rows: Reading[],
  extra: Reading[],
  cap = 500,
): Reading[] {
  return [...new Map([...rows, ...extra].map((r) => [r.id, r])).values()]
    .sort((a, b) => a.id - b.id)
    .slice(-cap)
}
export function chartRows(rows: Reading[], field: string) {
  return rows.flatMap((r, i) => {
    const previous = rows[i - 1]
    const gap =
      previous &&
      (previous.boot_id !== r.boot_id ||
        r.telemetry_sequence !== previous.telemetry_sequence + 1)
    const invalid =
      field === 'temperature_c' &&
      (r.payload.sensor_validity as Record<string, boolean> | undefined)
        ?.temperature === false
    const point = {
      time: new Date(r.received_at).getTime(),
      value: invalid ? null : number(r, field),
      simulation: r.simulation_time_us / 1e6,
    }
    return gap ? [{ ...point, value: null }, point] : [point]
  })
}
export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(5000)
  const response = await fetch(path, {
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    cache: 'no-store',
  })
  if (response.status === 401)
    window.dispatchEvent(new Event('aegis-session-expired'))
  if (!response.ok) throw new Error(`Request failed (${response.status})`)
  return response.json() as Promise<T>
}

export function commandState(command: Command): string {
  if (command.status !== 'applied') return command.status
  const result = command.result as Record<string, unknown> | null
  return result &&
    Number.isSafeInteger(result.simulation_time_us) &&
    result.simulation_time_us === result.applied_at_simulation_time_us &&
    typeof result.physics_step_us === 'number' &&
    result.physics_step_us > 0 &&
    typeof result.applied_commands === 'number' &&
    result.applied_commands > 0
    ? 'applied'
    : 'unknown (missing application evidence)'
}
