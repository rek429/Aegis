import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import Spacecraft from './Spacecraft'
import { SessionContext } from './session'
import type { Operator } from './session'

const operator: Operator = {
  id: 'test',
  username: 'admin',
  role: 'administrator',
  csrf: 'test-csrf',
  expires_at: '',
}
const empty = { controller_online: true, capacity: 8, profiles: [] }
afterEach(() => vi.unstubAllGlobals())
function panel(role: Operator['role'] = 'administrator') {
  return render(
    <SessionContext.Provider value={{ ...operator, role }}>
      <Spacecraft onSelect={vi.fn()} />
    </SessionContext.Provider>,
  )
}
it('keeps spacecraft registration unavailable to observers and operators', async () => {
  vi.stubGlobal(
    'fetch',
    vi
      .fn()
      .mockImplementation(() =>
        Promise.resolve(new Response(JSON.stringify(empty))),
      ),
  )
  panel('operator')
  expect(
    await screen.findByText(/An administrator can register/),
  ).toBeInTheDocument()
  expect(
    screen.queryByRole('button', { name: 'Add spacecraft' }),
  ).not.toBeInTheDocument()
})
it('registers real telemetry without simulation parameters and shows its credential once', async () => {
  const fetcher = vi
    .fn()
    .mockImplementation((_path: string, options?: RequestInit) =>
      Promise.resolve(
        new Response(
          JSON.stringify(
            options?.method === 'POST'
              ? {
                  id: 'OWN-SAT',
                  spacecraft_token: 'test-only-adapter-credential',
                }
              : empty,
          ),
        ),
      ),
    )
  vi.stubGlobal('fetch', fetcher)
  const view = panel()
  await waitFor(() =>
    expect(
      screen.getByRole('button', { name: 'Add spacecraft' }),
    ).toBeEnabled(),
  )
  fireEvent.change(screen.getByLabelText('Source'), {
    target: { value: 'external' },
  })
  fireEvent.change(screen.getByLabelText('Name'), {
    target: { value: 'My satellite' },
  })
  fireEvent.change(screen.getByLabelText('Spacecraft ID'), {
    target: { value: 'OWN-SAT' },
  })
  expect(
    screen.queryByLabelText('Starting battery (%)'),
  ).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Add spacecraft' }))
  expect(await screen.findByLabelText('Spacecraft token')).toHaveValue(
    'test-only-adapter-credential',
  )
  const mutation = fetcher.mock.calls.find((call) => call[1]?.method === 'POST')
  expect(JSON.parse(mutation![1].body as string)).toEqual({
    id: 'OWN-SAT',
    name: 'My satellite',
    kind: 'external',
  })
  expect(mutation![1].headers).toMatchObject({ 'X-AEGIS-CSRF': 'test-csrf' })
  fireEvent.click(screen.getByRole('button', { name: 'Hide credential' }))
  expect(screen.queryByLabelText('Spacecraft token')).not.toBeInTheDocument()
  view.unmount()
})
it('submits numeric model parameters and does not start a process implicitly', async () => {
  const fetcher = vi
    .fn()
    .mockImplementation((_path: string, options?: RequestInit) =>
      Promise.resolve(
        new Response(
          JSON.stringify(options?.method === 'POST' ? { id: 'SIM-1' } : empty),
        ),
      ),
    )
  vi.stubGlobal('fetch', fetcher)
  panel()
  await waitFor(() =>
    expect(
      screen.getByRole('button', { name: 'Add spacecraft' }),
    ).toBeEnabled(),
  )
  fireEvent.change(screen.getByLabelText('Name'), {
    target: { value: 'Virtual satellite' },
  })
  fireEvent.change(screen.getByLabelText('Spacecraft ID'), {
    target: { value: 'SIM-1' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Add spacecraft' }))
  expect(await screen.findByRole('status')).toHaveTextContent('Press Start')
  const mutations = fetcher.mock.calls.filter(
    (call) => call[1]?.method === 'POST',
  )
  expect(mutations).toHaveLength(1)
  expect(JSON.parse(mutations[0][1].body as string).simulation).toEqual({
    battery_percent: 80,
    temperature_c: 20,
    altitude_km: 500,
    mode: 'safe',
  })
})
it('never shows start and stop controls for external profiles', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            ...empty,
            profiles: [
              {
                id: 'OWN-SAT',
                name: 'External spacecraft',
                kind: 'external',
                state: 'external',
                desired_running: false,
                error: null,
              },
            ],
          }),
        ),
      ),
    ),
  )
  panel()
  expect(await screen.findByText('External spacecraft')).toBeInTheDocument()
  expect(
    screen.queryByRole('button', { name: 'Start' }),
  ).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
})
