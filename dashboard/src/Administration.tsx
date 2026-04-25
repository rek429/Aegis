import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { get } from './data'
import { action, useOperator } from './session'

type Account = { id: string; username: string; role: string; enabled: boolean }
type Audit = {
  id: number
  actor_id: string | null
  event: string
  target: string
  outcome: string
  recorded_at: string
}
export default function Administration() {
  const operator = useOperator()
  const [accounts, setAccounts] = useState<Account[]>([])
  const [audit, setAudit] = useState<Audit[]>([])
  const [next, setNext] = useState<number | null>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    void get<Account[]>('/api/v1/admin/accounts', controller.signal)
      .then(setAccounts)
      .catch((error) => {
        if (!controller.signal.aborted) setMessage(String(error))
      })
    return () => controller.abort()
  }, [])
  if (operator?.role !== 'administrator')
    return <p role="alert">Administrator permission required.</p>
  async function mutate(event: FormEvent<HTMLFormElement>, id?: string) {
    event.preventDefault()
    if (busy || !operator) return
    const form = event.currentTarget,
      values = new FormData(form)
    const data: Record<string, unknown> = { role: values.get('role') }
    if (id) {
      data.enabled = values.get('enabled') === 'on'
      if (values.get('password')) data.password = values.get('password')
    } else {
      data.username = values.get('username')
      data.password = values.get('password')
    }
    setBusy(true)
    setMessage('')
    try {
      await action(
        id ? `/api/v1/admin/accounts/${id}` : '/api/v1/admin/accounts',
        id ? 'PATCH' : 'POST',
        data,
        operator.csrf,
      )
      setAccounts(await get<Account[]>('/api/v1/admin/accounts'))
      form.reset()
      setMessage(
        id ? 'Account updated; its sessions were revoked.' : 'Account created.',
      )
    } catch (error) {
      setMessage(String(error))
    } finally {
      setBusy(false)
    }
  }
  async function loadAudit(before?: number) {
    if (busy) return
    setBusy(true)
    try {
      const result = await get<{
        items: Audit[]
        next_before_id: number | null
      }>(`/api/v1/admin/audit${before ? `?before_id=${before}` : ''}`)
      setAudit(result.items)
      setNext(result.next_before_id)
    } catch (error) {
      setMessage(String(error))
    } finally {
      setBusy(false)
    }
  }
  return (
    <section className="panel">
      <h2>Operator administration</h2>
      <p>
        Account changes revoke existing sessions. You cannot modify your own
        account.
      </p>
      {message && (
        <p role="status" className="notice">
          {message}
        </p>
      )}
      <h3>Create account</h3>
      <form className="account-form" onSubmit={(event) => void mutate(event)}>
        <label>
          Username
          <input
            name="username"
            pattern="[a-z][a-z0-9_-]{2,31}"
            minLength={3}
            maxLength={32}
            required
          />
        </label>
        <label>
          Initial password
          <input
            type="password"
            name="password"
            autoComplete="new-password"
            minLength={12}
            maxLength={128}
            required
          />
        </label>
        <label>
          Role
          <select name="role">
            {['observer', 'operator', 'administrator'].map((role) => (
              <option key={role}>{role}</option>
            ))}
          </select>
        </label>
        <button disabled={busy}>Create account</button>
      </form>
      <h3>Accounts</h3>
      {accounts.map((account) => (
        <form
          className="account-form"
          key={`${account.id}:${account.role}:${account.enabled}`}
          onSubmit={(event) => void mutate(event, account.id)}
        >
          <strong>{account.username}</strong>
          <label>
            Role for {account.username}
            <select
              name="role"
              defaultValue={account.role}
              disabled={account.id === operator.id}
            >
              {['observer', 'operator', 'administrator'].map((role) => (
                <option key={role}>{role}</option>
              ))}
            </select>
          </label>
          <label>
            <input
              type="checkbox"
              name="enabled"
              defaultChecked={account.enabled}
              disabled={account.id === operator.id}
            />
            Enabled
          </label>
          <label>
            New password for {account.username}
            <input
              type="password"
              name="password"
              autoComplete="new-password"
              minLength={12}
              maxLength={128}
              disabled={account.id === operator.id}
            />
          </label>
          <button disabled={busy || account.id === operator.id}>
            Save {account.username}
          </button>
        </form>
      ))}
      <h3>Security audit</h3>
      <button disabled={busy} onClick={() => void loadAudit()}>
        Latest audit records
      </button>
      <button
        disabled={busy || next === null}
        onClick={() => void loadAudit(next!)}
      >
        Older audit records
      </button>
      <p>At most 100 immutable application audit records per page.</p>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>UTC</th>
              <th>Actor</th>
              <th>Event</th>
              <th>Target</th>
              <th>Outcome</th>
            </tr>
          </thead>
          <tbody>
            {audit.map((row) => (
              <tr key={row.id}>
                <td>{row.recorded_at}</td>
                <td>{row.actor_id || 'Unauthenticated'}</td>
                <td>{row.event}</td>
                <td>{row.target}</td>
                <td>{row.outcome}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}
