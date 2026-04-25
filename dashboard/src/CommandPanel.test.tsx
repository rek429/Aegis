import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import CommandPanel from './CommandPanel'
import { SessionContext } from './session'
import type { Operator } from './session'

const operator: Operator = {
  id: 'test',
  username: 'test',
  role: 'operator',
  csrf: 'test-csrf',
  expires_at: '',
}
afterEach(() => vi.unstubAllGlobals())
function panel(role: Operator['role'] = 'operator') {
  render(
    <SessionContext.Provider value={{ ...operator, role }}>
      <CommandPanel identity="SAT" boot="boot" operation="request_status" />
    </SessionContext.Provider>,
  )
}
it('gives observers history without usable command submission', () => {
  panel('observer')
  expect(
    screen.queryByRole('button', { name: /Submit/ }),
  ).not.toBeInTheDocument()
  expect(screen.getByText(/cannot submit/)).toBeInTheDocument()
})
it('suppresses rapid duplicate clicks while submission is in flight', async () => {
  let finish!: (value: Response) => void
  const fetcher = vi.fn(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve
      }),
  )
  vi.stubGlobal('fetch', fetcher)
  panel()
  const submit = screen.getByRole('button', { name: 'Submit command' })
  fireEvent.click(submit)
  fireEvent.click(submit)
  expect(fetcher).toHaveBeenCalledTimes(1)
  finish(new Response(JSON.stringify({ command_id: 'id', status: 'accepted' })))
  expect(await screen.findByRole('status')).toHaveTextContent('accepted')
  expect(screen.getByRole('status')).not.toHaveTextContent('applied')
})
it('retries a lost response using the same durable intent and original deadline', async () => {
  const fetcher = vi
    .fn()
    .mockRejectedValueOnce(new Error('Network interrupted'))
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ command_id: 'id', status: 'unknown' })),
    )
  vi.stubGlobal('fetch', fetcher)
  panel()
  fireEvent.click(screen.getByRole('button', { name: 'Submit command' }))
  fireEvent.click(
    await screen.findByRole('button', { name: 'Retry same command' }),
  )
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2))
  expect(fetcher.mock.calls[0][1].body).toBe(fetcher.mock.calls[1][1].body)
  expect(await screen.findByRole('status')).toHaveTextContent('unknown')
})
