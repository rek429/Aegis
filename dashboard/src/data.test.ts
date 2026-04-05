import { describe, it, expect } from 'vitest'
import { chartRows, commandState, mergeReadings } from './data'
import type { Command, Reading } from './data'
const r = (id: number, seq = id, boot = 'boot'): Reading => ({
  id,
  boot_id: boot,
  telemetry_sequence: seq,
  simulation_time_us: id * 1000000,
  received_at: new Date(1700000000000 + id * 1000).toISOString(),
  sent_at: '2026-01-01T00:00:00Z',
  payload: { battery_percent: 80, temperature_c: 20 },
})
describe('received observation handling', () => {
  it('deduplicates durable IDs and bounds chart memory', () => {
    expect(
      mergeReadings([r(1), r(2)], [r(2), r(3)], 2).map((x) => x.id),
    ).toEqual([2, 3])
  })
  it('breaks lines across missing samples', () => {
    expect(
      chartRows([r(1), r(3)], 'battery_percent').map((x) => x.value),
    ).toEqual([80, null, 80])
  })
  it('breaks lines across simulator boots', () => {
    expect(
      chartRows([r(1), r(2, 1, 'new')], 'battery_percent').map((x) => x.value),
    ).toEqual([80, null, 80])
  })
  it('hides invalid temperature placeholders', () => {
    const value = r(1)
    value.payload.sensor_validity = { temperature: false }
    expect(chartRows([value], 'temperature_c')[0].value).toBeNull()
  })
})

it('requires recorded application evidence before showing applied', () => {
  const command = { status: 'applied', result: null } as unknown as Command
  expect(commandState(command)).toContain('unknown')
  command.status = 'accepted'
  command.result = {
    simulation_time_us: 0,
    applied_at_simulation_time_us: 0,
    physics_step_us: 100000,
    applied_commands: 1,
  }
  expect(commandState(command)).toBe('accepted')
  command.status = 'applied'
  expect(commandState(command)).toBe('applied')
})
