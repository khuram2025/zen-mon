/** Timeline: one time-ordered view of the server (docs/server-timeline.md). Process executions, file changes, Windows
 *  events, service, software and update changes, restarts and alerts, newest first. Each row names its source and
 *  shows the original time, when the appliance received it and the agent's clock offset at the time. Opened from a
 *  fleet search with ?tab=timeline&since=&until=. Never command-line text. */

import { useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, History, X } from 'lucide-react'
import { api } from '@/lib/api'
import { regionalDate } from '@/lib/regionalTime'
import { cn, relativeTime } from '@/lib/utils'
import { Skeleton } from '@/components/ui/Skeleton'
import { QueryError } from '@/components/servers/tables'
import type { ServerItem } from '@/types/servers'
import { EmptyState, Panel, Pill, Segmented, type Tone } from '../ui'
import {
  STATE_LABEL, TIMELINE_SOURCES, clockText, detailText, offsetText,
  type SourceState, type TimelineResponse, type TimelineSource,
} from '../../serverTimeline'

const RANGES = [
  { key: '1', label: '1 h', hours: 1 },
  { key: '24', label: '24 h', hours: 24 },
  { key: '168', label: '7 days', hours: 168 },
  { key: '336', label: '14 days', hours: 336 },
] as const
type RangeKey = (typeof RANGES)[number]['key']

const STATE_TONE: Record<SourceState, Tone> = { available: 'success', off: 'muted', unsupported: 'muted', unavailable: 'danger' }
const SOURCE = Object.fromEntries(TIMELINE_SOURCES.map((s) => [s.key, s])) as Record<TimelineSource, (typeof TIMELINE_SOURCES)[number]>

function when(iso: string | null, basis: 'agent' | 'appliance' | 'date' = 'agent') {
  if (!iso) return '—'
  return regionalDate(new Date(iso), basis === 'date' ? 'date' : 'datetime')
}

export function TimelineTab({ server }: { server: ServerItem }) {
  const [params, setParams] = useSearchParams()
  const since = params.get('since')
  const until = params.get('until')
  const custom = Boolean(since && until)
  const [range, setRange] = useState<RangeKey>('24')
  const [off, setOff] = useState<Set<TimelineSource>>(() => {
    const only = (params.get('sources') || '').split(',').filter(Boolean)
    return new Set(only.length ? TIMELINE_SOURCES.map((s) => s.key).filter((k) => !only.includes(k)) : [])
  })
  const hours = RANGES.find((r) => r.key === range)?.hours ?? 24
  const wanted = TIMELINE_SOURCES.map((s) => s.key).filter((k) => !off.has(k))

  const q = useQuery({
    queryKey: ['server-timeline', server.id, custom ? `${since}|${until}` : hours, wanted.join(',')],
    queryFn: async () => (await api.get<TimelineResponse>(`/servers/${server.id}/timeline`, {
      params: { limit: 1000, ...(custom ? { since, until } : { hours }),
        ...(wanted.length < TIMELINE_SOURCES.length ? { sources: wanted.join(',') } : {}) },
    })).data,
    enabled: wanted.length > 0,
    staleTime: 30_000,
  })

  const toggle = (k: TimelineSource) => setOff((prev) => {
    const next = new Set(prev)
    if (next.has(k)) next.delete(k)
    else next.add(k)
    return next
  })
  const clearCustom = () => {
    const next = new URLSearchParams(params)
    next.delete('since'); next.delete('until'); next.delete('sources')
    setParams(next, { replace: true })
  }
  const data = q.data
  const items = data?.items ?? []
  const clock = data?.server_clock

  return (
    <Panel title="Timeline" icon={History}
      subtitle="What happened on this server, newest first. Original times are the server's own clock; never command-line text."
      actions={custom ? (
        <span className="inline-flex items-center gap-1.5 rounded-lg border border-border px-2 py-1 text-xs">
          {when(since)} – {when(until)}
          <button type="button" onClick={clearCustom} className="text-muted hover:text-text" aria-label="Clear the time range"
            title="Back to the last 24 hours"><X className="h-3.5 w-3.5" /></button>
        </span>
      ) : <Segmented size="sm" value={range} onChange={setRange} items={RANGES.map(({ key, label }) => ({ key, label }))} />}>
      <div className="mb-3 flex flex-wrap items-center gap-1.5" role="group" aria-label="Sources">
        {TIMELINE_SOURCES.map((s) => {
          const on = !off.has(s.key)
          const st = data?.sources[s.key]
          return (
            <button key={s.key} type="button" aria-pressed={on} onClick={() => toggle(s.key)}
              title={st ? `${STATE_LABEL[st.state]}${st.reason ? `: ${st.reason}` : ''}` : undefined}
              className={cn('inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium transition-colors',
                on ? 'border-primary/40 bg-primary/10 text-text' : 'border-border text-muted hover:text-text')}>
              {s.label}
              {on && st?.shown ? <span className="tabular-nums text-muted">{st.shown}{st.more ? '+' : ''}</span> : null}
            </button>
          )
        })}
      </div>

      {data && (
        <div className="mb-3 space-y-1 text-xs" aria-label="Source availability">
          {TIMELINE_SOURCES.filter((s) => !off.has(s.key)).map((s) => {
            const st = data.sources[s.key]
            if (!st || (st.state === 'available' && !st.note)) return null
            return (
              <div key={s.key} className="flex flex-wrap items-center gap-2">
                <Pill tone={STATE_TONE[st.state]}>{s.label}: {STATE_LABEL[st.state]}</Pill>
                <span className="text-muted">{[st.reason, st.note].filter(Boolean).join('; ')}</span>
              </div>
            )
          })}
          <div className="text-muted">
            {TIMELINE_SOURCES.every((s) => off.has(s.key) || (data.sources[s.key]?.state === 'available' && !data.sources[s.key]?.note))
              && 'Every selected source is available.'}
            {clock && (clock.clock_offset_s === null
              ? ' Agent clock offset not measured yet.'
              : <span className={cn(clock.clock_flag && 'text-warning')}> Agent clock {offsetText(clock.clock_offset_s)}
                {clock.measured_at ? ` (measured ${relativeTime(clock.measured_at)})` : ''}.</span>)}
          </div>
        </div>
      )}

      {wanted.length === 0 && <EmptyState icon={History} title="No source selected" hint="Choose at least one source above." compact />}
      {wanted.length > 0 && q.isLoading && <Skeleton className="h-[240px] rounded-xl" />}
      {q.isError && <QueryError error={q.error} onRetry={() => q.refetch()} />}
      {data && wanted.length > 0 && (items.length === 0 ? (
        <EmptyState icon={History} title="Nothing recorded in this range" compact
          hint="Sources that are off, not supported or unavailable are listed above; they cannot show what happened." />
      ) : (
        <>
          {data.truncated && (
            <p className="mb-2 text-xs text-warning">Showing the newest {items.length.toLocaleString()}: narrow the sources or the time range to see older rows.</p>
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead className="text-left text-muted">
                <tr>
                  <th className="px-2 py-1.5 font-medium">Time</th>
                  <th className="px-2 py-1.5 font-medium">Source</th>
                  <th className="px-2 py-1.5 font-medium">What</th>
                  <th className="px-2 py-1.5 font-medium">Received</th>
                  <th className="px-2 py-1.5 font-medium">Clock</th>
                </tr>
              </thead>
              <tbody>
                {items.map((r) => {
                  const c = clockText(r)
                  const alertId = r.source === 'alerts' ? String(r.detail.alert_id ?? '') : ''
                  return (
                    <tr key={`${r.source}|${r.ref}`} className="border-t border-border align-top">
                      <td className="whitespace-nowrap px-2 py-1.5 tabular-nums">{when(r.time, r.time_basis)}</td>
                      <td className="px-2 py-1.5"><Pill tone={SOURCE[r.source]?.tone ?? 'muted'}>{SOURCE[r.source]?.label ?? r.source}</Pill></td>
                      <td className="max-w-[40rem] px-2 py-1.5">
                        <div className="font-medium text-text">
                          {alertId ? <Link to={`/alerts/${alertId}`} className="hover:underline">{r.title}</Link> : r.title}
                        </div>
                        {detailText(r) && <div className="break-all text-muted">{detailText(r)}</div>}
                      </td>
                      <td className="whitespace-nowrap px-2 py-1.5 tabular-nums text-muted">{r.received_at ? when(r.received_at) : 'not kept'}</td>
                      <td className={cn('whitespace-nowrap px-2 py-1.5', c.warn ? 'text-warning' : 'text-muted')}
                        title={c.warn ? `The server's clock was off by more than ${data.clock_flag_s} s when this arrived: the time is as the server recorded it.` : undefined}>
                        {c.warn && <AlertTriangle className="mr-1 inline h-3 w-3" />}{c.text}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </>
      ))}
    </Panel>
  )
}
