import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import SessionShell from './SessionShell'

vi.mock('./App', () => ({
  default: () => <div>Protected mission dashboard</div>,
}))
const operator = {
  id: 'id',
  username: 'test-operator',
  role: 'operator',
  csrf: 'test-csrf',
  expires_at: '2026-11-27T20:00:00Z',
}
afterEach(() => vi.unstubAllGlobals())
it('recovers the server session after refresh and clears protected content on expiry', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(new Response(JSON.stringify(operator))),
  )
  render(<SessionShell />)
  expect(
    await screen.findByText('Protected mission dashboard'),
  ).toBeInTheDocument()
  act(() => window.dispatchEvent(new Event('aegis-session-expired')))
  expect(
    await screen.findByRole('heading', { name: 'Operator sign in' }),
  ).toBeInTheDocument()
  expect(
    screen.queryByText('Protected mission dashboard'),
  ).not.toBeInTheDocument()
  expect(screen.getByRole('alert')).toHaveTextContent('expired or was revoked')
})
it('logs in with credentials and logs out with a memory-only CSRF token', async () => {
  const fetcher = vi.fn(
    async (path: string) =>
      new Response(
        JSON.stringify(path === '/api/v1/auth/session' ? {} : operator),
        { status: path === '/api/v1/auth/session' ? 401 : 200 },
      ),
  )
  vi.stubGlobal('fetch', fetcher)
  render(<SessionShell />)
  await screen.findByRole('heading', { name: 'Operator sign in' })
  fireEvent.change(screen.getByLabelText('Username'), {
    target: { value: 'test-operator' },
  })
  fireEvent.change(screen.getByLabelText('Password'), {
    target: { value: 'test-only-password' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
  await screen.findByText('Protected mission dashboard')
  fireEvent.click(screen.getByRole('button', { name: 'Sign out' }))
  await screen.findByRole('heading', { name: 'Operator sign in' })
  const call = fetcher.mock.calls.find(
    ([path]) => path === '/api/v1/auth/logout',
  ) as unknown as [string, RequestInit]
  expect(call[1].headers).toHaveProperty('X-AEGIS-CSRF', 'test-csrf')
  expect(localStorage.length).toBe(0)
  expect(sessionStorage.length).toBe(0)
})
it('fails closed when session recovery is unavailable', async () => {
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('Offline')))
  render(<SessionShell />)
  expect(await screen.findByRole('alert')).toHaveTextContent('Offline')
  expect(
    screen.queryByText('Protected mission dashboard'),
  ).not.toBeInTheDocument()
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled(),
  )
})
