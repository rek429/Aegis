import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import App from './App'
import { action, SessionContext } from './session'
import type { Operator } from './session'

export default function SessionShell() {
  const [operator, setOperator] = useState<Operator | null>(null)
  const [loading, setLoading] = useState(true)
  const [legacy, setLegacy] = useState(false)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const mounted = useRef(true)
  const epoch = useRef(0)
  useEffect(() => {
    mounted.current = true
    const controller = new AbortController()
    let pending = false
    const recover = async () => {
      if (pending) return
      pending = true
      const generation = epoch.current
      try {
        const response = await fetch('/api/v1/auth/session', {
          cache: 'no-store',
          signal: AbortSignal.any([
            controller.signal,
            AbortSignal.timeout(5000),
          ]),
        })
        if (controller.signal.aborted || generation !== epoch.current) return
        if (response.status === 404) setLegacy(true)
        else if (response.status === 401) setOperator(null)
        else if (response.ok) setOperator((await response.json()) as Operator)
        else throw new Error('Session service unavailable. Access is paused.')
      } catch (error) {
        if (!controller.signal.aborted && generation === epoch.current) {
          setOperator(null)
          setMessage(String(error))
        }
      } finally {
        pending = false
        if (!controller.signal.aborted) setLoading(false)
      }
    }
    const expire = () => {
      epoch.current += 1
      setOperator(null)
      setMessage('Your session expired or was revoked. Sign in again.')
    }
    window.addEventListener('aegis-session-expired', expire)
    void recover()
    const timer = setInterval(() => void recover(), 15000)
    return () => {
      mounted.current = false
      controller.abort()
      clearInterval(timer)
      window.removeEventListener('aegis-session-expired', expire)
    }
  }, [])
  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = event.currentTarget,
      values = new FormData(form)
    setBusy(true)
    epoch.current += 1
    setMessage('')
    try {
      const result = await action<Operator>('/api/v1/auth/login', 'POST', {
        username: values.get('username'),
        password: values.get('password'),
      })
      form.reset()
      if (mounted.current) setOperator(result)
    } catch (error) {
      if (mounted.current) setMessage(String(error))
    } finally {
      if (mounted.current) setBusy(false)
    }
  }
  async function logout() {
    if (!operator || busy) return
    setBusy(true)
    epoch.current += 1
    try {
      await action('/api/v1/auth/logout', 'POST', {}, operator.csrf)
      setOperator(null)
      setMessage('Signed out. Your server session was revoked.')
    } catch (error) {
      setMessage(`Logout was not confirmed: ${String(error)}`)
    } finally {
      setBusy(false)
    }
  }
  if (loading)
    return (
      <main className="login">
        <p role="status">Checking operator session…</p>
      </main>
    )
  if (legacy) return <App />
  if (!operator)
    return (
      <main className="login">
        <section className="panel">
          <p className="eyebrow">AEGIS / LOCAL MISSION CONTROL</p>
          <h1>Operator sign in</h1>
          <p>Use your locally provisioned account. No public registration.</p>
          {message && (
            <p role="alert" className="notice">
              {message}
            </p>
          )}
          <form onSubmit={(e) => void login(e)}>
            <label>
              Username
              <input
                name="username"
                autoComplete="username"
                minLength={3}
                maxLength={32}
                required
              />
            </label>
            <label>
              Password
              <input
                name="password"
                type="password"
                autoComplete="current-password"
                maxLength={128}
                required
              />
            </label>
            <button disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button>
          </form>
        </section>
      </main>
    )
  return (
    <SessionContext.Provider value={operator}>
      <div className="operator-bar">
        <span>
          {operator.username} · {operator.role}
        </span>
        <button onClick={() => void logout()} disabled={busy}>
          Sign out
        </button>
        {message && <span role="alert">{message}</span>}
      </div>
      <App />
    </SessionContext.Provider>
  )
}
