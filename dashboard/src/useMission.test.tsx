import { act, renderHook } from '@testing-library/react'
import { it, expect, vi } from 'vitest'
import { useMission } from './useMission'
it('reconnects without leaking timers after unmount', async () => {
  vi.useFakeTimers()
  const sockets: {
    onclose: (() => void) | null
    close: ReturnType<typeof vi.fn>
  }[] = []
  class Socket {
    onopen = null
    onmessage = null
    onerror = null
    onclose: (() => void) | null = null
    close = vi.fn()
    constructor() {
      sockets.push(this)
    }
  }
  vi.stubGlobal('WebSocket', Socket)
  vi.stubGlobal(
    'fetch',
    vi.fn(
      async () =>
        new Response(JSON.stringify({ items: [], next_before_id: null })),
    ),
  )
  const hook = renderHook(() => useMission('SAT', 'all'))
  await act(async () => {
    await Promise.resolve()
  })
  act(() => sockets[0].onclose?.())
  expect(hook.result.current.link).toBe('Interrupted')
  await act(async () => vi.advanceTimersByTimeAsync(1000))
  expect(sockets.length).toBe(2)
  hook.unmount()
  expect(sockets[1].close).toHaveBeenCalled()
  expect(vi.getTimerCount()).toBe(0)
  vi.useRealTimers()
  vi.unstubAllGlobals()
})
