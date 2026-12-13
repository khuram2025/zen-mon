/**
 * Fleet summary (list board, first row): monitors up with the state filters,
 * confirmed 24 h fleet uptime and what causes its gap, and the median
 * response with the slowest monitors. Every figure comes from the API.
 */
import { Link } from 'react-router-dom'
import { cn } from '@/lib/utils'
import { formatAvailability } from '@/components/services/detail/format'
import { LABEL, MONO, SUB, SvcCard, btnClass } from '@/components/services/design'
import { uptimeTone, type LoadState } from './MonitorRow'
import type { StatusSetKey, SummaryExt } from './model'

export type KpiKey = 'all' | StatusSetKey | 'paused' | 'stale' | 'maint'

const avg = (xs: number[]) => xs.reduce((s, v) => s + v, 0) / xs.length

/** Fleet 24 h uptime and the share of its gap that the currently Down monitors explain. */
export function fleetUptimeStory(uptimeMap: Record<string, number | null>, downIds: string[] | null) {
  const entries = Object.entries(uptimeMap).filter((e): e is [string, number] => e[1] != null && Number.isFinite(e[1]))
  if (entries.length === 0) return { fleet: null as number | null, sentence: 'No confirmed evidence in the last 24 hours.' }
  const fleet = avg(entries.map(([, v]) => v))
  if (downIds == null) return { fleet, sentence: `Average of ${entries.length} monitor${entries.length === 1 ? '' : 's'} with confirmed data.` }
  const down = new Set(downIds)
  const downRows = entries.filter(([id]) => down.has(id))
  const others = entries.filter(([id]) => !down.has(id))
  const gap = entries.reduce((s, [, v]) => s + (100 - v), 0)
  if (downRows.length === 0 || gap <= 0) {
    const below = entries.filter(([, v]) => v < 99.95).length
    const n = entries.length
    // A monitor that is Down now but has no confirmed 24 h figure is not in the
    // average: say so rather than claiming nothing is down.
    const unmeasuredDown = down.size - downRows.length
    const tail = down.size === 0
      ? ' None is down now.'
      : unmeasuredDown > 0
        ? ` ${unmeasuredDown} down monitor${unmeasuredDown === 1 ? ' has' : 's have'} no confirmed 24 h data yet.`
        : ` ${down.size} ${down.size === 1 ? 'is' : 'are'} down now.`
    const head = below === 0
      ? `All ${n} monitor${n === 1 ? '' : 's'} with data ${n === 1 ? 'is' : 'are'} at 99.95% or better.`
      : `${below} of ${n} monitor${n === 1 ? '' : 's'} with data ${below === 1 ? 'is' : 'are'} below 99.95%.`
    return { fleet, sentence: head + tail }
  }
  const share = downRows.reduce((s, [, v]) => s + (100 - v), 0) / gap
  const who = downRows.length === 1 ? 'The down monitor causes' : `The ${downRows.length} down monitors cause`
  const part = share >= 0.99 ? 'all' : share >= 0.5 ? 'most' : `${Math.round(share * 100)}%`
  return {
    fleet,
    sentence: others.length
      ? `${who} ${part} of the gap. The other ${others.length} average`
      : `${who} ${part} of the gap.`,
    othersAvg: others.length ? avg(others.map(([, v]) => v)) : null,
  }
}

export function FleetSummary({
  summary, state, activeKpi, onKpi, uptimeMap, uptimeState, downIds,
}: {
  summary?: SummaryExt
  state: LoadState
  activeKpi: KpiKey | null
  onKpi: (k: KpiKey) => void
  uptimeMap: Record<string, number | null>
  uptimeState: LoadState
  downIds: string[] | null
}) {
  const n = (v: number | undefined | null) => (typeof v === 'number' ? v : null)
  const active = summary ? (summary.active ?? summary.total) : null
  const up = n(summary?.up)
  const down = n(summary?.down)
  const warn = summary ? (summary.warning || 0) + (summary.degraded || 0) : null
  const unknown = n(summary?.unknown)
  const segs = [
    { k: 'up', v: up ?? 0, c: 'bg-success' },
    { k: 'warning', v: warn ?? 0, c: 'bg-warning' },
    { k: 'down', v: down ?? 0, c: 'bg-danger' },
    { k: 'unknown', v: unknown ?? 0, c: 'bg-surface3' },
  ].filter((s) => s.v > 0)
  const segTotal = segs.reduce((s, x) => s + x.v, 0)
  const story = fleetUptimeStory(uptimeMap, downIds)

  const chips: Array<{ k: KpiKey; label: string; v: number | null; tone: string; strong?: boolean }> = [
    { k: 'down', label: 'Down', v: down, tone: 'text-danger-fg', strong: true },
    { k: 'up', label: 'Up', v: up, tone: 'text-success-fg' },
    { k: 'warning', label: 'Warning', v: warn, tone: 'text-warning-fg' },
    { k: 'unknown', label: 'Unknown', v: unknown, tone: 'text-text2' },
    { k: 'stale', label: 'Stale', v: n(summary?.stale), tone: 'text-warning-fg' },
    { k: 'paused', label: 'Paused', v: n(summary?.paused), tone: 'text-text2' },
    { k: 'maint', label: 'Maintenance', v: n(summary?.in_maintenance), tone: 'text-info-fg' },
  ]

  const medianMissing = summary && summary.response_median_ms === undefined
  const slowest = summary?.response_slowest || []

  return (
    <section aria-label="Fleet summary" className="flex flex-wrap gap-3">
      <SvcCard className="flex min-w-0 flex-[2_1_28rem] flex-col gap-2.5 px-[18px] py-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div>
            {state === 'loading'
              ? <span className="inline-block h-7 w-40 animate-pulse rounded bg-surface3/60 align-middle" aria-label="Loading" />
              : state === 'error'
                ? <span className="text-base font-semibold text-danger-fg">Status counts unavailable</span>
                : (
                  <>
                    <span className={cn(MONO, 'text-3xl font-semibold')}>{up ?? '—'}</span>{' '}
                    <span className="text-base font-semibold">of {active ?? '—'} monitors up</span>
                  </>
                )}
          </div>
          <span className={SUB}>Select a state to filter the list</span>
        </div>
        <div
          className="flex h-3 gap-[2px] overflow-hidden rounded-md bg-surface2"
          role="img"
          aria-label={segs.length ? segs.map((s) => `${s.v} ${s.k}`).join(', ') : 'No monitors probing'}
        >
          {segs.map((s) => <div key={s.k} className={s.c} style={{ width: `${(s.v / segTotal) * 100}%` }} />)}
        </div>
        <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter by state">
          {chips.map((c) => {
            const zero = !c.v
            const pressed = activeKpi === c.k
            return (
              <button
                key={c.k}
                type="button"
                aria-pressed={pressed}
                onClick={() => onKpi(c.k)}
                className={btnClass(false, cn(
                  'font-semibold',
                  zero ? 'font-medium text-muted' : c.tone,
                  c.strong && !zero && 'border-danger',
                  pressed && 'border-primary bg-primary/10 ring-1 ring-primary/40',
                ))}
              >
                {c.label} <span className={MONO}>{c.v ?? '—'}</span>
              </button>
            )
          })}
        </div>
      </SvcCard>

      <SvcCard className="flex-[1_1_14rem] px-[18px] py-4">
        <span className={LABEL}>Fleet uptime · 24h</span>
        <div className={cn(MONO, 'text-3xl font-semibold', story.fleet != null ? uptimeTone(story.fleet) : 'text-muted')}>
          {uptimeState === 'loading' ? '…' : uptimeState === 'error' ? 'Unavailable' : formatAvailability(story.fleet, undefined, 2, 'No data')}
        </div>
        {uptimeState === 'ready' && (
          <div className={cn(SUB, 'text-text2')}>
            {story.sentence}
            {story.othersAvg != null && <> <b className={MONO}>{formatAvailability(story.othersAvg, undefined, 2)}</b>.</>}
          </div>
        )}
        {uptimeState === 'error' && <div className={SUB}>The 24 h availability request failed.</div>}
      </SvcCard>

      <SvcCard className="flex-[1_1_14rem] px-[18px] py-4">
        <span className={LABEL}>Median response</span>
        <div className={cn(MONO, 'text-3xl font-semibold', summary?.response_median_ms == null && 'text-muted')}>
          {state === 'loading' ? '…' : summary?.response_median_ms != null ? `${Math.round(summary.response_median_ms)} ms` : 'No data'}
        </div>
        <div className={cn(SUB, 'text-text2')}>
          {medianMissing
            ? 'Not reported by this appliance version.'
            : summary?.response_median_ms == null
              ? 'No monitor has a current successful response.'
              : slowest.length === 0
                ? `Across ${summary.response_sample_count ?? 0} monitors.`
                : (
                  <>
                    Slowest:{' '}
                    {slowest.map((s, i) => (
                      <span key={s.id}>
                        {i > 0 && ', '}
                        <Link to={`/services/${s.id}`} className="hover:text-primary hover:underline">{s.name}</Link> at <b className={MONO}>{Math.round(s.response_ms)} ms</b>
                      </span>
                    ))}.
                  </>
                )}
        </div>
      </SvcCard>
    </section>
  )
}
