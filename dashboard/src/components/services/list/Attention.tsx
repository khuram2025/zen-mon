/**
 * "Needs attention now" (list board): one card per confirmed outage, and a
 * dependency hint when several monitors failed on exactly the same days.
 */
import { useQueries } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { regionalDate } from '@/lib/regionalTime'
import { cn, formatDuration, relativeTime } from '@/lib/utils'
import { buildDaySeries, type DayCell } from '@/components/services/uptime'
import { failureHeadline } from '@/components/services/failureReason'
import { useAckAll } from '@/components/services/detail/alerts'
import { H2, MONO, Pill, SUB, SvcButton, SvcCard } from '@/components/services/design'
import { BAR_DAYS } from './MonitorRow'
import { fullTarget, parseUtc, type DailyRow, type ListRow } from './model'
import type { ServiceCheck } from '@/types'

/** Down longer than this reads as "Long running": pause or maintenance is suggested instead of a probe. */
export const LONG_RUNNING_SEC = 7 * 86_400
const FAILED_DAY_PCT = 95
const MIN_SHARED_DAYS = 3
const MAX_CARDS = 6

/** Monitors whose failed days (under 95%) are exactly the same set of at least three days. */
export function sharedFailureDays(daily: Record<string, DailyRow[]> | undefined, nowMs: number): { ids: string[]; days: DayCell[] } | null {
  if (!daily) return null
  const groups = new Map<string, { ids: string[]; days: DayCell[] }>()
  for (const [id, rows] of Object.entries(daily)) {
    const bad = buildDaySeries(rows || [], BAR_DAYS, nowMs).filter((d) => d.pct != null && d.pct < FAILED_DAY_PCT)
    if (bad.length < MIN_SHARED_DAYS) continue
    const sig = bad.map((d) => d.key).join(',')
    const g = groups.get(sig) || { ids: [], days: bad }
    g.ids.push(id)
    groups.set(sig, g)
  }
  let best: { ids: string[]; days: DayCell[] } | null = null
  for (const g of groups.values()) {
    if (g.ids.length < 2) continue
    if (!best || g.ids.length > best.ids.length || (g.ids.length === best.ids.length && g.days.length > best.days.length)) best = g
  }
  return best ? { ids: best.ids.slice(0, 6), days: best.days } : null
}

function joinNames(names: string[]): string {
  if (names.length <= 1) return names.join('')
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

function dayLabel(d: Date, withMonth = true): string {
  return regionalDate(d, 'date', undefined, withMonth ? { month: 'short', day: 'numeric' } : { day: 'numeric' })
}

export function daySpanText(days: DayCell[]): string {
  const first = days[0]
  const last = days[days.length - 1]
  const contiguous = days.every((d, i) => i === 0 || Math.round((d.date.getTime() - days[i - 1].date.getTime()) / 86_400_000) === 1)
  const sameMonth = first.date.getMonth() === last.date.getMonth()
  const range = `${dayLabel(first.date)} to ${dayLabel(last.date, !sameMonth)}`
  return contiguous
    ? `on the same ${days.length} days, ${range}`
    : `on the same ${days.length} days between ${dayLabel(first.date)} and ${dayLabel(last.date)}`
}

export function AttentionSection({
  downChecks, total, loading, error, nowMs, operator, testing,
  onOpen, onRunProbe, onPause, onMaintenance, onShowAll, daily, onSetDependency,
}: {
  downChecks: ListRow[]
  total: number
  loading: boolean
  error: boolean
  nowMs: number
  operator: boolean
  testing: Set<string>
  onOpen: (id: string) => void
  onRunProbe: (c: ListRow) => void
  onPause: (c: ListRow) => void
  onMaintenance: (c: ListRow) => void
  onShowAll: () => void
  daily?: Record<string, DailyRow[]>
  onSetDependency: (ids: string[]) => void
}) {
  const shared = sharedFailureDays(daily, nowMs)
  const members = useQueries({
    queries: (shared?.ids || []).map((id) => ({
      queryKey: ['service-check', id],
      queryFn: async () => (await api.get<ServiceCheck>(`/service-checks/${id}`)).data,
      staleTime: 60_000,
    })),
  })
  const loaded = members.map((m) => m.data).filter((m): m is ServiceCheck => !!m)
  const linked = loaded.length > 0 && (
    (loaded.every((m) => m.parent_check_id && m.parent_check_id === loaded[0].parent_check_id))
    || loaded.some((p) => loaded.filter((m) => m.id !== p.id).every((m) => m.parent_check_id === p.id))
  )
  const hint = shared && loaded.length === shared.ids.length && !linked ? shared : null

  if (!loading && !error && downChecks.length === 0 && !hint) return null
  const shown = downChecks.slice(0, MAX_CARDS)

  return (
    <section aria-label="Active incidents" className="flex flex-col gap-2">
      <div className="flex items-baseline justify-between gap-2">
        <h2 className={H2}>Needs attention now</h2>
        <span className={SUB}>
          {loading ? 'Loading…' : error ? 'Outages could not be loaded' : total === 0 ? 'No confirmed outages' : `${total} confirmed outage${total === 1 ? '' : 's'}`}
        </span>
      </div>
      {shown.length > 0 && (
        <div className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,25rem),1fr))]">
          {shown.map((c) => (
            <OutageCard
              key={c.id}
              check={c}
              nowMs={nowMs}
              operator={operator}
              testing={testing.has(c.id)}
              onOpen={() => onOpen(c.id)}
              onRunProbe={() => onRunProbe(c)}
              onPause={() => onPause(c)}
              onMaintenance={() => onMaintenance(c)}
            />
          ))}
        </div>
      )}
      {total > shown.length && (
        <button type="button" onClick={onShowAll} className="self-start text-sm font-semibold text-primary hover:underline">
          Show all {total} down monitors in the list
        </button>
      )}
      {hint && (
        <SvcCard className="flex flex-wrap items-center justify-between gap-3 border-info/30 bg-info/[0.06] px-4 py-3">
          <div>
            <span className="font-semibold">{joinNames(loaded.map((m) => m.name))} failed {daySpanText(hint.days)}.</span>{' '}
            <span className="text-text2">One shared cause is likely. Link them to a parent so one outage raises one alert.</span>
          </div>
          {operator && <SvcButton onClick={() => onSetDependency(hint.ids)}>Set dependency</SvcButton>}
        </SvcCard>
      )}
    </section>
  )
}

function OutageCard({ check: c, nowMs, operator, testing, onOpen, onRunProbe, onPause, onMaintenance }: {
  check: ListRow
  nowMs: number
  operator: boolean
  testing: boolean
  onOpen: () => void
  onRunProbe: () => void
  onPause: () => void
  onMaintenance: () => void
}) {
  const ack = useAckAll(c.id)
  const since = parseUtc(c.status_since)
  const downSec = since != null && nowMs >= since ? (nowMs - since) / 1000 : null
  const long = downSec != null && downSec >= LONG_RUNNING_SEC
  const head = failureHeadline(c.last_error, { timeoutSeconds: c.timeout })
  const checked = c.last_check_at ? `Checked ${relativeTime(c.last_check_at)}.` : ''
  return (
    <div className="flex flex-col gap-2 rounded-[10px] border border-danger/30 bg-danger/[0.07] p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Pill tone="r">Down</Pill>
          <span className="text-base font-semibold">{c.name}</span>
          {long && <Pill tone="w">Long running</Pill>}
        </div>
        {downSec != null && <span className={cn(MONO, 'font-semibold text-danger-fg')}>for {formatDuration(downSec)}</span>}
      </div>
      <div className="font-semibold">{head.title}</div>
      <div className={cn(SUB, 'text-text2')}>
        {long
          ? `Down for ${formatDuration(downSec!)}: if this is expected, pause it or schedule maintenance so it stops counting against fleet uptime.`
          : [head.detail, checked].filter(Boolean).join(' ')}
      </div>
      <div className={cn(SUB, MONO, 'break-all text-text2')}>{fullTarget(c)}</div>
      <div className="mt-1 flex flex-wrap gap-2">
        <SvcButton on onClick={onOpen}>Open check</SvcButton>
        {operator && (long ? (
          <>
            <SvcButton onClick={onPause}>Pause</SvcButton>
            <SvcButton onClick={onMaintenance}>Schedule maintenance</SvcButton>
          </>
        ) : (
          <>
            <SvcButton onClick={() => ack.mutate()} disabled={ack.isPending} title="Acknowledge every active alert for this monitor">
              {ack.isPending ? 'Acknowledging…' : 'Acknowledge'}
            </SvcButton>
            <SvcButton onClick={onRunProbe} disabled={testing}>{testing ? 'Probing…' : 'Run probe'}</SvcButton>
          </>
        ))}
      </div>
    </div>
  )
}
