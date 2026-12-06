import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, it, expect, vi } from 'vitest'
import App from './App'
vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  LineChart: () => <div>Chart observations</div>,
  CartesianGrid: () => null,
  Line: () => null,
  Tooltip: () => null,
  XAxis: () => null,
  YAxis: () => null,
}))
class Socket {
  static all: Socket[] = []
  onopen: (() => void) | null = null
  onmessage: ((e: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor() {
    Socket.all.push(this)
  }
  close() {}
}
afterEach(() => {
  vi.unstubAllGlobals()
  Socket.all = []
})
function setup(list: unknown[] = [{ id: 'SAT' }]) {
  vi.stubGlobal('WebSocket', Socket)
  vi.stubGlobal(
    'fetch',
    vi.fn(
      async (path: string) =>
        new Response(
          JSON.stringify(
            path === '/api/v1/spacecraft'
              ? list
              : path === '/api/v1/fleet'
                ? { controller_online: false, capacity: 8, profiles: [] }
                : { items: [], next_before_id: null },
          ),
          { status: 200 },
        ),
    ),
  )
}
it('shows an honest empty registration state', async () => {
  setup([])
  render(<App />)
  expect(
    await screen.findByText(/No spacecraft registered/),
  ).toBeInTheDocument()
})
it('keeps selected-spacecraft status off the management page', async () => {
  setup()
  const view = render(<App />)
  await waitFor(() => expect(Socket.all.length).toBe(1))
  expect(view.container.querySelector('.mission-strip')).not.toBeNull()
  fireEvent.click(screen.getByRole('button', { name: /Spacecraft$/ }))
  expect(
    await screen.findByRole('heading', { name: 'Your spacecraft' }),
  ).toBeInTheDocument()
  expect(view.container.querySelector('.mission-strip')).toBeNull()
  expect(
    screen.queryByText(/Live connection interrupted or connecting/),
  ).not.toBeInTheDocument()
})
it('shows backend errors rather than fake readings', async () => {
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('Offline')))
  render(<App />)
  expect(await screen.findByRole('alert')).toHaveTextContent('Offline')
  expect(screen.queryByText('80.0')).not.toBeInTheDocument()
})
it('keeps command uncertainty and sensor validity visible', async () => {
  setup()
  render(<App />)
  await waitFor(() => expect(Socket.all.length).toBe(1))
  act(() => {
    Socket.all[0].onopen?.()
    Socket.all[0].onmessage?.({
      data: JSON.stringify({
        kind: 'snapshot',
        spacecraft: {
          id: 'SAT',
          active_boot_id: 'boot',
          freshness: { connection_status: 'connected' },
        },
        latest: {
          id: 1,
          boot_id: 'boot',
          telemetry_sequence: 1,
          simulation_time_us: 1000000,
          received_at: '2026-11-22T00:00:00Z',
          payload: {
            battery_percent: 80,
            mode: 'nominal',
            sensor_validity: { temperature: false },
          },
          freshness: { telemetry_age_seconds: 0 },
        },
        alerts: [
          {
            id: 'alert',
            fault_type: 'sensor_invalid',
            subsystem: 'sensor',
            severity: 'warning',
            status: 'active',
            detected_at: '2026-11-22T00:00:00Z',
          },
        ],
        commands: [
          {
            command_id: 'command',
            name: 'set_mode',
            status: 'unknown',
            created_at: '2026-11-22T00:00:00Z',
          },
        ],
      }),
    })
  })
  expect(await screen.findByText('sensor invalid')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: /Commands/ }))
  expect(screen.getByText('unknown', { exact: true })).toBeInTheDocument()
  expect(screen.getByText(/deferred to Phase 8/)).toBeInTheDocument()
  expect(
    screen.queryByRole('button', { name: /submit/i }),
  ).not.toBeInTheDocument()
  act(() => Socket.all[0].onclose?.())
  expect(
    await screen.findByText(/Dashboard link · Interrupted/),
  ).toBeInTheDocument()
})
