import { useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { action, useOperator } from './session'
import { commandState } from './data'
import type { Command } from './data'

export default function CommandPanel({
  identity,
  boot,
  operation,
}: {
  identity: string
  boot?: string
  operation: string
}) {
  const operator = useOperator()
  const busy = useRef(false)
  const intent = useRef<Record<string, unknown> | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const [retry, setRetry] = useState(false)
  const [hz, setHz] = useState(5)
  const [mode, setMode] = useState('nominal')
  if (!operator || operator.role === 'observer')
    return (
      <p className="notice">
        Read-only command history. Your account cannot submit commands.
      </p>
    )
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy.current || !boot || !operator) return
    if (
      operation === 'set_telemetry_rate' &&
      ![1, 2, 4, 5, 8, 10, 16, 20, 25, 32, 40, 50, 64, 80, 100].includes(hz)
    ) {
      setMessage(
        'Choose a protocol-supported rate: 1, 2, 4, 5, 8, 10, 16, 20, 25, 32, 40, 50, 64, 80 or 100 Hz. Simulator step compatibility is checked on execution.',
      )
      return
    }
    busy.current = true
    setPending(true)
    setMessage('')
    if (!intent.current)
      intent.current = {
        command_id: crypto.randomUUID(),
        target_boot_id: boot,
        expires_at: new Date(Date.now() + 30000).toISOString(),
        name: operation,
        arguments:
          operation === 'set_mode'
            ? { mode }
            : operation === 'set_telemetry_rate'
              ? { hz }
              : operation === 'clear_fault'
                ? { fault_id: 'telemetry_overflow' }
                : {},
      }
    try {
      const result = await action<Command>(
        `/api/v1/operator/spacecraft/${encodeURIComponent(identity)}/commands`,
        'POST',
        intent.current,
        operator.csrf,
      )
      setMessage(
        `Command ${result.command_id}: ${commandState(result)}. Follow its durable lifecycle below.`,
      )
      intent.current = null
      setRetry(false)
    } catch (error) {
      setMessage(
        `${String(error)}. No execution is inferred. Retry uses the same command ID and original deadline.`,
      )
      setRetry(true)
    } finally {
      busy.current = false
      setPending(false)
    }
  }
  return (
    <form
      onSubmit={(e) => void submit(e)}
      aria-label="Submit spacecraft command"
    >
      <p>
        Target boot: <span className="mono">{boot || 'Unknown'}</span>. The
        server revalidates your session and every command.
      </p>
      {operation === 'set_telemetry_rate' && (
        <label>
          Telemetry rate (Hz)
          <input
            type="number"
            min={1}
            max={100}
            step={1}
            value={hz}
            onChange={(e) => setHz(Number(e.target.value))}
            disabled={pending || retry}
          />
        </label>
      )}
      {operation === 'set_mode' && (
        <label>
          Operating mode
          <select
            value={mode}
            onChange={(e) => setMode(e.target.value)}
            disabled={pending || retry}
          >
            {['safe', 'nominal', 'science'].map((value) => (
              <option key={value}>{value}</option>
            ))}
          </select>
        </label>
      )}
      {operation === 'clear_fault' && (
        <p>
          Clears only the telemetry_overflow latch, subject to simulator guards.
          Physical alerts are not cleared.
        </p>
      )}
      <button disabled={pending || !boot}>
        {pending
          ? 'Submitting…'
          : retry
            ? 'Retry same command'
            : 'Submit command'}
      </button>
      {retry && (
        <button
          type="button"
          disabled={pending}
          onClick={() => {
            intent.current = null
            setRetry(false)
            setMessage(
              'Previous request may have been accepted. Inspect history before creating another intent.',
            )
          }}
        >
          Discard retry
        </button>
      )}
      {message && (
        <p role="status" className="notice">
          {message}
        </p>
      )}
    </form>
  )
}
