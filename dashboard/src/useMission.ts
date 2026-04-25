import { useEffect, useMemo, useState } from 'react'
import { get, mergeReadings } from './data'
import type { Reading, Snapshot } from './data'
export function useMission(identity: string, range: string) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const [rows, setRows] = useState<Reading[]>([])
  const [liveRows, setLiveRows] = useState<Reading[]>([])
  const [cursor, setCursor] = useState<number | null>(null)
  const [link, setLink] = useState('Connecting')
  const [error, setError] = useState('')
  const [next, setNext] = useState<number | null>(null)
  const [loading, setLoading] = useState(false)
  const [clock, setClock] = useState(0)
  const [seen, setSeen] = useState(performance.now())
  const [refresh, setRefresh] = useState(0)
  useEffect(() => {
    const timer = setInterval(() => setClock(performance.now()), 1000)
    return () => clearInterval(timer)
  }, [])
  useEffect(() => {
    if (!identity) return
    let active = true
    let socket: WebSocket | null = null
    let retry: ReturnType<typeof setTimeout> | undefined
    let delay = 1000
    const connect = () => {
      setLink('Connecting')
      socket = new WebSocket(
        `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/v1/live/${encodeURIComponent(identity)}`,
      )
      socket.onopen = () => {
        if (active) {
          delay = 1000
          setLink('Live')
          setRefresh((v) => v + 1)
        }
      }
      socket.onmessage = (event) => {
        if (!active) return
        try {
          const data = JSON.parse(String(event.data)) as Snapshot
          if (
            data.kind !== 'snapshot' ||
            !Array.isArray(data.alerts) ||
            !Array.isArray(data.commands)
          )
            throw new Error('Invalid snapshot')
          setSnapshot(data)
          setSeen(performance.now())
          if (data.latest)
            setLiveRows((previous) => mergeReadings(previous, [data.latest!]))
        } catch {
          socket?.close()
        }
      }
      socket.onerror = () => socket?.close()
      socket.onclose = (event) => {
        if (active) {
          if (event?.reason === 'session_expired_or_revoked') {
            window.dispatchEvent(new Event('aegis-session-expired'))
            return
          }
          setLink('Interrupted')
          retry = setTimeout(connect, delay)
          delay = Math.min(8000, delay * 2)
        }
      }
    }
    setSnapshot(null)
    setLiveRows([])
    connect()
    return () => {
      active = false
      clearTimeout(retry)
      if (socket) {
        socket.onclose = null
        socket.close()
      }
    }
  }, [identity])
  useEffect(() => {
    if (!identity) return
    const controller = new AbortController()
    setRows([])
    let busy = false
    const load = async () => {
      if (busy) return
      busy = true
      setLoading(true)
      try {
        const start =
          range === 'all'
            ? ''
            : `&start=${encodeURIComponent(new Date(Date.now() - Number(range) * 60_000).toISOString())}`
        const data = await get<{
          items: Reading[]
          next_before_id: number | null
        }>(
          `/api/v1/spacecraft/${encodeURIComponent(identity)}/telemetry?limit=500${start}${cursor === null ? '' : `&before_id=${cursor}`}`,
          controller.signal,
        )
        if (!controller.signal.aborted) {
          setRows(data.items.reverse())
          setNext(data.next_before_id)
          setError('')
        }
      } catch (err) {
        if (!controller.signal.aborted) setError(String(err))
      } finally {
        busy = false
        if (!controller.signal.aborted) setLoading(false)
      }
    }
    void load()
    const timer = setInterval(() => {
      if (cursor === null) void load()
    }, 30_000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [identity, range, refresh, cursor])
  const age = snapshot?.latest?.freshness?.telemetry_age_seconds
  const visible = useMemo(() => {
    const cutoff = range === 'all' ? 0 : Date.now() - Number(range) * 60000
    return cursor === null
      ? mergeReadings(rows, liveRows).filter(
          (row) => new Date(row.received_at).getTime() >= cutoff,
        )
      : rows
  }, [rows, liveRows, range, cursor])
  return {
    snapshot,
    rows: visible,
    link,
    error,
    loading,
    older: () => setCursor(next),
    latest: () => setCursor(null),
    next,
    paused: cursor !== null,
    snapshotAge: Math.max(0, clock - seen) / 1000,
    age: age == null ? null : age + Math.max(0, clock - seen) / 1000,
  }
}
