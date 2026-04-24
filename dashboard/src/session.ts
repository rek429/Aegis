import { createContext, useContext } from 'react'

export type Operator = {
  id: string
  username: string
  role: 'observer' | 'operator' | 'administrator'
  csrf: string
  expires_at: string
}
export const SessionContext = createContext<Operator | null>(null)
export const useOperator = () => useContext(SessionContext)
export function expired() {
  window.dispatchEvent(new Event('aegis-session-expired'))
}
export async function action<T>(
  path: string,
  method: string,
  value: unknown,
  csrf?: string,
): Promise<T> {
  const response = await fetch(path, {
    method,
    credentials: 'same-origin',
    signal: AbortSignal.timeout(5000),
    headers: {
      'Content-Type': 'application/json',
      ...(csrf ? { 'X-AEGIS-CSRF': csrf } : {}),
    },
    body: JSON.stringify(value),
  })
  const result = await response.json()
  if (response.status === 401) expired()
  if (!response.ok)
    throw new Error(
      String(result.detail || `Request failed (${response.status})`),
    )
  return result as T
}
