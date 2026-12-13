/**
 * Uptime and SLO tab (board): error budget for the selected range, the
 * fixed windows against the objective, three readings of the trend, and
 * notes that explain the 30-day calendar. Confirmed availability only.
 */
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { regionalDay } from '@/lib/regionalTime'
import { cn } from '@/lib/utils'
import { shortFailureCause } from '@/components/services/failureReason'
import { H2, LABEL, MONO, Pill, SUB, SvcCard, TABLE, TD, TH, type Tone } from '@/components/services/design'
import { withCapability } from './capabilities'
import { formatAvailability, formatDur, formatDurMeasured } from './format'
import { clockTime, shortDay } from './Board'
import type { ConfigHistoryEntry, Outage, SlaStats } from './types'

const pctText = (p: number) => `${Number(p.toFixed(3))}%`

/* ─── SLO and error budget ─────────────────────────────────────────────── */

export function SloBudgetCard({ sla, rangeLabel, fallbackTarget, loading, error, onRetry }: {
  sla?: SlaStats
  rangeLabel: string
  fallbackTarget: { pct: number; source: string }
  loading: boolean
  error: boolean
  onRetry: () => void
}) {
  const t = sla?.target_pct ?? fallbackTarget.pct
  const source = sla?.target_source === 'service' ? 'this check' : sla?.target_source === 'policy' ? 'availability policy' : sla?.target_source === 'default' ? 'appliance default' : fallbackTarget.source
  const u = sla?.uptime_pct ?? null
  const verdict: { label: string; tone: Tone } = u == null ? { label: 'Not judged', tone: 'n' }
    : (sla?.meets_target ?? u >= t) ? { label: 'Target met', tone: 'g' } : { label: 'Target missed', tone: 'r' }
  const lo = Math.max(0, Math.floor(100 - 3 * (100 - t)))
  const pos = (p: number) => Math.max(0, Math.min(100, ((p - lo) / Math.max(0.0001, 100 - lo)) * 100))
  const budget = sla?.error_budget_sec ?? null
  const usedSec = sla?.budget_used_sec ?? sla?.total_downtime_sec ?? null
  const usedPct = sla?.error_budget_used_pct ?? (budget && usedSec != null ? (usedSec / budget) * 100 : null)
  const over = budget != null && usedSec != null ? usedSec - budget : null

  return (
    <SvcCard className="flex min-w-0 flex-[1_1_26rem] flex-col gap-3.5 p-[18px]">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h2 className={H2}>SLO and error budget</h2>
          <div className={SUB}>{rangeLabel} · target {t}% ({source})</div>
        </div>
        <Pill tone={verdict.tone}>{verdict.label}</Pill>
      </div>
      {loading ? <div className={SUB}>Loading…</div>
        : error ? <div className="text-xs text-danger-fg">The availability report could not be loaded. <button type="button" className="underline" onClick={onRetry}>Retry</button></div>
          : (
            <>
              <div className="flex flex-col gap-1.5">
                <div className="flex justify-between"><span className={LABEL}>Achieved</span><span className={cn(MONO, 'font-semibold')}>{formatAvailability(u, sla?.total_downtime_sec, 2)}</span></div>
                <div className="relative h-3.5 overflow-hidden rounded bg-surface2" role="img" aria-label={u == null ? 'No monitoring evidence' : `Achieved ${formatAvailability(u, sla?.total_downtime_sec, 2)} against a ${t} percent target`}>
                  {u != null && <div className={cn('h-full', u >= t ? 'bg-success' : u >= 95 ? 'bg-warning' : 'bg-danger')} style={{ width: `${pos(u)}%` }} />}
                  <div className="absolute inset-y-0 w-0.5 bg-text" style={{ left: `${pos(t)}%` }} />
                </div>
                <div className={cn(MONO, 'flex justify-between text-2xs text-muted')}>
                  <span>{lo}%</span><span className="flex gap-3"><span>{t}% target</span><span>100%</span></span>
                </div>
              </div>
              <div className="flex flex-col gap-1.5">
                <div className="flex justify-between"><span className={LABEL}>Error budget used</span><span className={cn(MONO, 'font-semibold', usedPct != null && usedPct > 100 && 'text-danger-fg')}>{usedPct == null ? 'Not reported' : `${Math.round(usedPct)}%`}</span></div>
                <div className="flex h-3.5 overflow-hidden rounded bg-surface2" role="img" aria-label={budget == null ? 'No error budget' : `Budget of ${formatDur(budget)}, ${formatDurMeasured(usedSec)} used`}>
                  {usedPct != null && (usedPct <= 100
                    ? <div className="h-full bg-warning" style={{ width: `${usedPct}%` }} />
                    : (<><div className="h-full bg-warning" style={{ width: `${(100 / usedPct) * 100}%` }} /><div className="h-full flex-1 bg-danger" /></>))}
                </div>
                <div className={cn(MONO, 'flex justify-between text-2xs text-muted')}>
                  <span>Budget {budget == null ? '—' : formatDurMeasured(budget)}</span>
                  <span>{over == null ? '' : over > 0 ? `Over by ${formatDur(over)}` : `${formatDurMeasured(-over)} left`}</span>
                </div>
              </div>
              <div className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 border-t border-border/60 pt-3 text-xs">
                <span className="text-muted">Confirmed downtime</span><span className={cn(MONO, 'text-right')}>{formatDurMeasured(sla?.total_downtime_sec)}</span>
                <span className="text-muted">Burn rate</span><span className={cn(MONO, 'text-right')}>{sla?.burn_rate != null ? `${sla.burn_rate.toFixed(2)}×` : '—'}</span>
                <span className="text-muted">Time monitored</span>
                <span className={cn(MONO, 'text-right')}>{sla?.covered_sec != null ? `${formatDurMeasured(sla.covered_sec)}${sla.requested_sec ? ` of ${formatDur(sla.requested_sec)}` : ''}` : '—'}</span>
                <span className="text-muted">Maintenance excluded</span><span className={cn(MONO, 'text-right')}>{formatDurMeasured(sla?.maintenance_sec ?? 0)}</span>
              </div>
            </>
          )}
      <div className={SUB}>Budget is the downtime the target allows over the monitored time. Only confirmed incidents count.</div>
    </SvcCard>
  )
}

/* ─── Availability by window ───────────────────────────────────────────── */

export type WindowRow = {
  key: string
  label: string
  sla?: SlaStats
  selected?: boolean
  /** Incidents from the paired incident list (the Incidents tab); the SLA count otherwise. */
  incidents?: number
}
export type Insight = { title: string; value?: string; text: string }

export function AvailabilityByWindow({ rows, target, insights }: { rows: WindowRow[]; target: number; insights: Insight[] }) {
  return (
    <SvcCard className="flex min-w-0 flex-[1.4_1_34rem] flex-col gap-3 p-[18px]">
      <div>
        <h2 className={H2}>Availability by window</h2>
        <div className={SUB}>Confirmed Down incidents only · MTTR is average time to recover</div>
      </div>
      <div className="overflow-x-auto">
        <table className={TABLE}>
          <thead>
            <tr>
              <th scope="col" className={TH}>Window</th>
              <th scope="col" className={TH}>Availability</th>
              <th scope="col" className={TH}>Against {target}%</th>
              <th scope="col" className={TH}>Downtime</th>
              <th scope="col" className={TH}>Incidents</th>
              <th scope="col" className={TH}>MTTR</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const s = r.sla
              const t = s?.target_pct ?? target
              const u = s?.uptime_pct
              const cell = cn(TD, 'whitespace-nowrap', r.selected && 'bg-primary/[0.05]')
              return (
                <tr key={r.key} aria-current={r.selected || undefined}>
                  <th scope="row" className={cn(cell, 'font-semibold')}>{r.label}{r.selected && <span className="ml-1.5 text-2xs font-normal text-primary">selected</span>}</th>
                  <td className={cn(cell, MONO)}>{s ? formatAvailability(u, s.total_downtime_sec, 2) : '…'}</td>
                  <td className={cell}>
                    {!s || u == null ? <Pill tone="n">No data</Pill>
                      : u >= t ? <Pill tone="g">Meets</Pill>
                        : <Pill tone="r">Misses by {Number((t - u).toFixed(2))}</Pill>}
                  </td>
                  <td className={cn(cell, MONO)}>{s ? formatDurMeasured(s.total_downtime_sec) : '…'}</td>
                  <td className={cn(cell, MONO)}>{s ? (r.incidents ?? s.incident_count) : '…'}</td>
                  <td className={cn(cell, MONO)}>{!s ? '…' : (() => {
                    const mttr = r.incidents == null ? s.mttr_sec : r.incidents > 0 ? s.total_downtime_sec / r.incidents : null
                    return mttr == null || mttr <= 0 ? 'none' : formatDur(mttr)
                  })()}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <div className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(12rem,1fr))]">
        {insights.map((i) => (
          <div key={i.title} className="rounded-lg bg-surface2/60 px-3.5 py-3">
            <div className="font-semibold">{i.title}</div>
            {i.value && <div className={cn(MONO, 'text-xl font-semibold')}>{i.value}</div>}
            <div className={SUB}>{i.text}</div>
          </div>
        ))}
      </div>
    </SvcCard>
  )
}

/** Trend, time between incidents and the current streak, from the fixed windows. */
export function windowInsights(
  sla7d: SlaStats | undefined,
  sla30d: SlaStats | undefined,
  streak: { sinceMs: number | null; down: boolean },
  nowMs: number,
  paired?: { d7: number; d30: number; mtbfSec: number | null } | null,
): Insight[] {
  const out: Insight[] = []
  if (sla7d && sla30d) {
    const inc7 = paired ? paired.d7 : sla7d.incident_count
    const inc30 = Math.max(inc7, paired ? paired.d30 : sla30d.incident_count)
    const earlier = inc30 - inc7
    const avg7 = inc7 ? sla7d.total_downtime_sec / inc7 : null
    const avgEarlier = earlier ? Math.max(0, sla30d.total_downtime_sec - sla7d.total_downtime_sec) / earlier : null
    if (inc30 === 0) out.push({ title: 'No confirmed outages in 30 days', text: 'Failed probes that recovered before confirmation are not counted.' })
    else if (inc7 === 0) out.push({ title: 'No outages in the last 7 days', text: `The ${inc30} incident${inc30 === 1 ? '' : 's'} this month all came earlier.` })
    else if (earlier === 0) out.push({ title: 'All outages fell in the last 7 days', text: `${inc7} incident${inc7 === 1 ? '' : 's'}, averaging ${formatDur(avg7)}.` })
    else {
      const earlierDays = Math.max(1, ((sla30d.covered_sec ?? 30 * 86_400) - (sla7d.covered_sec ?? 7 * 86_400)) / 86_400)
      const moreOften = inc7 / 7 > earlier / earlierDays
      const shorter = (avg7 ?? 0) < (avgEarlier ?? 0)
      out.push({
        title: `Outages are getting ${shorter ? 'shorter' : 'longer'} ${shorter === moreOften ? 'but' : 'and'} ${moreOften ? 'more' : 'less'} frequent`,
        text: `${inc7} of the ${inc30} incidents fell in the last 7 days and averaged ${formatDur(avg7)}. The ${earlier} before that averaged ${formatDur(avgEarlier)}.`,
      })
    }
  }
  const mtbf = paired ? paired.mtbfSec : sla30d?.mtbf_sec
  out.push(mtbf != null
    ? { title: 'Time between incidents', value: formatDur(mtbf), text: 'average up time between outages over 30 days' }
    : { title: 'Time between incidents', value: 'No data', text: 'needs two or more incidents in 30 days' })
  out.push(streak.down
    ? { title: 'Current up streak', value: 'Down now', text: streak.sinceMs != null ? `since ${shortDay(streak.sinceMs)}, ${clockTime(streak.sinceMs).slice(0, 5)}` : 'the check is failing' }
    : streak.sinceMs != null && nowMs >= streak.sinceMs
      ? { title: 'Current up streak', value: formatDur((nowMs - streak.sinceMs) / 1000), text: `since ${shortDay(streak.sinceMs)}, ${clockTime(streak.sinceMs).slice(0, 5)}` }
      : { title: 'Current up streak', value: 'No data', text: 'no confirmed recovery time reported' })
  return out
}

/* ─── Reading the month ────────────────────────────────────────────────── */

export type MonthDay = { key: string; start: number; end: number; uptimePct: number | null; downtimeSec: number }
export type MonthNote = { at: number; d: string; h: string; t: string }

const TRACKED_FIELDS: Record<string, string> = {
  target_url: 'Target URL', target_host: 'Target host', target_port: 'Port', http_expected_statuses: 'Expected status',
  http_method: 'Method', check_interval: 'Interval', timeout: 'Timeout', retry_count: 'Confirmation attempts',
  http_content_match: 'Content match', enabled: 'Monitoring state',
}

function span(a: MonthDay, b: MonthDay): string {
  const sa = shortDay(a.start)
  if (a.key === b.key) return sa
  const sb = shortDay(b.start)
  const month = (x: string) => x.replace(/[\d\s.,]/g, '')
  // "Dec 1–3" within a month, "Nov 30–Dec 2" across months.
  return month(sa) && month(sa) === month(sb) ? `${sa}–${sb.replace(/[^\d]/g, '')}` : `${sa}–${sb}`
}

export function useMonthHistory(checkId: string) {
  return useQuery<{ data: ConfigHistoryEntry[] } | null>({
    queryKey: ['service-check-history', checkId, 20],
    queryFn: () => withCapability('history', async () => (await api.get(`/service-checks/${checkId}/history`, { params: { skip: 0, limit: 20 } })).data),
    retry: false,
    staleTime: 60_000,
  })
}

export function monthNotes(days: MonthDay[], outages: Outage[], history: ConfigHistoryEntry[], nowMs: number): MonthNote[] {
  const notes: MonthNote[] = []
  if (days.length === 0) return notes
  const firstIdx = days.findIndex((d) => d.uptimePct != null)
  if (firstIdx > 0) {
    notes.push({ at: days[firstIdx].start, d: shortDay(days[firstIdx].start), h: 'Monitoring began', t: `The ${firstIdx} day${firstIdx === 1 ? '' : 's'} before have no data and are left out of the budget.` })
  } else if (firstIdx < 0) {
    return [{ at: days[0].start, d: shortDay(days[0].start), h: 'No monitoring evidence', t: 'No day in the last 30 has probe results yet.' }]
  }
  // Runs of degraded (under 99%) and of no-data days after monitoring began.
  const runs: Array<{ kind: 'bad' | 'gap'; from: number; to: number }> = []
  for (let i = Math.max(0, firstIdx); i < days.length; i++) {
    const d = days[i]
    const kind = d.uptimePct == null ? (d.start > nowMs ? null : 'gap') : d.uptimePct < 99 ? 'bad' : null
    const last = runs[runs.length - 1]
    if (kind && last && last.kind === kind && last.to === i - 1) last.to = i
    else if (kind) runs.push({ kind, from: i, to: i })
  }
  let badSeen = 0
  for (const r of runs) {
    const a = days[r.from]
    const b = days[r.to]
    const n = r.to - r.from + 1
    if (r.kind === 'gap') {
      if (r.to === days.length - 1) continue // today without data yet
      notes.push({ at: a.start, d: span(a, b), h: n === 1 ? 'A day without data' : `${n} days without data`, t: 'No monitoring evidence; left out of availability, not counted as up.' })
      continue
    }
    const run = days.slice(r.from, r.to + 1)
    const worst = run.reduce((w, d) => ((d.uptimePct as number) < (w.uptimePct as number) ? d : w))
    const down = run.reduce((s, d) => s + d.downtimeSec, 0)
    badSeen++
    notes.push({
      at: a.start,
      d: span(a, b),
      h: n === 1
        ? ((worst.uptimePct as number) < 95 ? 'A bad day' : 'A degraded day')
        : `${badSeen === 1 ? 'First bad stretch' : `${n} degraded days`}`,
      t: n === 1
        ? `${formatAvailability(worst.uptimePct, worst.downtimeSec, 2)} available, ${formatDur(worst.downtimeSec)} confirmed down.`
        : `${formatDur(down)} confirmed down; the worst day was ${shortDay(worst.start)} at ${formatAvailability(worst.uptimePct, worst.downtimeSec, 2)}.`,
    })
  }
  const monthStart = days[0].start
  for (const h of history) {
    const at = Date.parse(h.at)
    if (!Number.isFinite(at) || at < monthStart || !h.changes) continue
    const fields = Object.keys(h.changes).filter((f) => TRACKED_FIELDS[f])
    if (fields.length === 0) continue
    const f = fields[0]
    const diff = h.changes[f] as { old?: unknown; new?: unknown }
    const text = fields.length === 1 && diff && typeof diff.new !== 'object'
      ? `${h.actor || 'Someone'} changed it from ${String(diff.old ?? '∅')} to ${String(diff.new ?? '∅')} at ${clockTime(at).slice(0, 5)}.`
      : `${h.actor || 'Someone'} changed ${fields.map((x) => TRACKED_FIELDS[x].toLowerCase()).join(', ')} at ${clockTime(at).slice(0, 5)}.`
    notes.push({ at, d: shortDay(at), h: `${TRACKED_FIELDS[f]}${fields.length > 1 ? ' and more' : ''} changed`, t: text })
  }
  const today = +regionalDay(nowMs)
  const todays = outages.filter((o) => o.start >= today).sort((x, y) => x.start - y.start)
  if (todays.length > 0) {
    const causes = [...new Set(todays.map((o) => shortFailureCause(o.reason)))]
    const total = todays.reduce((s, o) => s + ((o.end ?? nowMs) - o.start) / 1000, 0)
    const times = todays.slice(0, 4).map((o) => clockTime(o.start).slice(0, 5))
    notes.push({
      at: today,
      d: shortDay(today),
      h: todays.length === 1 ? 'One incident today' : `${todays.length} incidents today`,
      t: `At ${times.length > 1 ? `${times.slice(0, -1).join(', ')} and ${times[times.length - 1]}` : times[0]}${todays.length > 4 ? ' and later' : ''}, ${causes.length === 1 ? (todays.length > 1 ? `all ${causes[0]}` : causes[0]) : 'mixed causes'}, ${formatDur(total)} in total.`,
    })
  }
  return notes.sort((x, y) => x.at - y.at)
}

export function ReadingTheMonth({ notes, total, onOpenIncidents, loading }: { notes: MonthNote[]; total: number; onOpenIncidents: () => void; loading: boolean }) {
  return (
    <SvcCard className="flex min-w-0 flex-[1_1_20rem] flex-col gap-3 p-[18px]">
      <div>
        <h2 className={H2}>Reading the month</h2>
        <div className={SUB}>Events that explain the calendar</div>
      </div>
      {loading ? <div className={SUB}>Loading…</div>
        : notes.length === 0 ? <div className={SUB}>Nothing stands out: no degraded days, gaps or configuration changes in the last 30 days.</div>
          : notes.map((n, i) => (
            <div key={`${n.at}-${i}`} className="grid grid-cols-[4.5rem_1fr] gap-3 border-b border-border/60 pb-2.5">
              <span className={cn(MONO, 'text-xs font-semibold text-text2')}>{n.d}</span>
              <div><div className="font-semibold">{n.h}</div><div className={SUB}>{n.t}</div></div>
            </div>
          ))}
      {total > 0 && <button type="button" onClick={onOpenIncidents} className="self-start font-semibold text-primary hover:underline">Open all {total} incidents</button>}
    </SvcCard>
  )
}
