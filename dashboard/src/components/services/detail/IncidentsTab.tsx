/**
 * Incidents and alerts tab (board layout): the incidents of the selected
 * range with their causes, the alert coverage and history, and the selected
 * incident with its confirmation timeline. The full investigation panel
 * (probes around it, alerts, maintenance overlap, notes) opens below.
 */
import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { CheckCircle2, Info, SearchX } from 'lucide-react'
import { cn, relativeTime } from '@/lib/utils'
import { rangePhrase } from '@/components/TimeRangePicker'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { toast } from '@/components/ui/Toast'
import { failureHeadline, httpStatusOf, shortFailureCause } from '@/components/services/failureReason'
import { H2, LABEL, MONO, Pill, SUB, SvcButton, SvcCard, TABLE, TD, TH, btnClass, type Tone } from '@/components/services/design'
import { useWindowAlerts, type AlertStatusFilter } from './alerts'
import { IncidentPanel } from './IncidentPanel'
import { clockTime, shortDay } from './Board'
import { cleanAlertMessage, exactTime, formatDur, isRecoveryAlert } from './format'
import type { MaintenanceWindow, Outage, ServiceAlert, ServiceCheckExt, SlaStats } from './types'

export type IncidentEvidence = {
  coveragePct: number | null
  sampleCount: number | null
  coveredSec: number | null
}

const ALERT_PAGE = 50
const LONG_SEC = 10 * 60
const PAGE_ROWS = 10
const MORE_ROWS = 30

type Kind = 'all' | 'down' | 'warn' | 'long'
type SortKey = 'newest' | 'oldest' | 'longest'
const SORT_LABEL: Record<SortKey, string> = { newest: 'Newest', oldest: 'Oldest', longest: 'Longest' }
const NEXT_SORT: Record<SortKey, SortKey> = { newest: 'oldest', oldest: 'longest', longest: 'newest' }

function Empty({ icon: Icon, title, description, action }: { icon: typeof Info; title: string; description: string; action?: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center px-4 py-10 text-center">
      <span className="flex h-11 w-11 items-center justify-center rounded-2xl bg-primary/10 text-primary"><Icon className="h-5 w-5" /></span>
      <h4 className="mt-3 text-sm font-semibold text-text">{title}</h4>
      <p className="mt-1 max-w-md text-xs leading-relaxed text-muted">{description}</p>
      {action && <div className="mt-3">{action}</div>}
    </div>
  )
}

function durOf(o: Outage, nowMs: number): number {
  return o.durationSec ?? ((o.end ?? nowMs) - o.start) / 1000
}

function stateOf(o: Outage): { label: string; tone: Tone } {
  if (o.end == null) return { label: 'Ongoing', tone: 'r' }
  if (o.clippedEnd) return { label: 'Continues', tone: 'n' }
  if (o.endKind === 'gap') return { label: 'Evidence stopped', tone: 'w' }
  if (o.endKind === 'escalated') return { label: 'Escalated', tone: 'w' }
  return { label: 'Recovered', tone: 'g' }
}

function csvCell(v: string): string {
  return /[",\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v
}

/** The confirmation sequence of one incident, from the check's retry policy. */
export function incidentTimeline(o: Outage, check: Pick<ServiceCheckExt, 'retry_count' | 'retry_delay_s' | 'down_check_interval' | 'check_interval'>, nowMs: number) {
  const attempts = Math.max(1, check.retry_count ?? 1)
  const gap = check.retry_delay_s ?? 10
  const steps: Array<{ t: string; tone: 'w' | 'r' | 'g' | 'n'; h: string; d: string }> = []
  const cause = shortFailureCause(o.reason)
  if (!o.clippedStart && attempts > 1) {
    for (let k = attempts - 1; k >= 1; k--) {
      const at = o.start - k * gap * 1000
      const n = attempts - k
      steps.push({
        t: `≈ ${clockTime(at).slice(0, 5)}`,
        tone: 'w',
        h: n === 1 ? 'First failed probe' : `Attempt ${n} failed`,
        d: n === 1 ? `${cause}. Retry scheduled in ${gap}s; not yet counted as down.` : `Still ${cause}.`,
      })
    }
  }
  steps.push({
    t: o.clippedStart ? `${shortDay(o.start)}` : clockTime(o.start),
    tone: o.kind === 'down' ? 'r' : 'w',
    h: o.kind === 'down' ? 'Down confirmed' : 'Warning confirmed',
    d: o.clippedStart ? 'Started before the selected window.' : attempts > 1 ? `Failed attempt ${attempts} of ${attempts}. Downtime clock starts and the incident opens.` : 'Confirmed on the first failure. Downtime clock starts and the incident opens.',
  })
  if (o.kind === 'down' && check.down_check_interval) {
    steps.push({ t: clockTime(Math.min(o.start + check.down_check_interval * 1000, o.end ?? nowMs)).slice(0, 5), tone: 'n', h: `Probing every ${check.down_check_interval}s`, d: 'Faster checks while down, to catch recovery early.' })
  }
  if (o.end != null && !o.clippedEnd) {
    steps.push(o.endKind === 'gap'
      ? { t: clockTime(o.end), tone: 'w', h: 'Evidence stopped', d: 'No results arrived after this point; recovery was not observed.' }
      : o.endKind === 'escalated'
        ? { t: clockTime(o.end), tone: 'r', h: 'Escalated to Down', d: 'The warning became a confirmed outage.' }
        : { t: clockTime(o.end), tone: 'g', h: 'Recovered', d: `First successful probe. Back to the ${check.check_interval}s interval.` })
  } else if (o.end == null) {
    steps.push({ t: 'now', tone: 'r', h: 'Still down', d: 'Waiting for a successful probe.' })
  }
  return steps
}

const DOT: Record<string, string> = { w: 'bg-warning', r: 'bg-danger', g: 'bg-success', n: 'bg-muted' }

export function IncidentsTab({
  check, checkId, intervalSec, timeoutSec, outages, total, source, loading, error, onRetry, canLoadMore, onLoadMore, historyTruncated,
  evidence, fromISO, toISO, rangeLabel, nowMs, maintenance, activeAlertCount, ruleCovered, onAckAll, ackPending, onWiden, onZoom,
  sla, sla7d, sla30d, onEdit,
}: {
  check: ServiceCheckExt
  checkId: string
  intervalSec: number
  timeoutSec: number
  outages: Outage[]
  total: number
  source: 'server' | 'client'
  loading: boolean
  error: boolean
  onRetry: () => void
  canLoadMore: boolean
  onLoadMore: () => void
  historyTruncated: boolean
  evidence: IncidentEvidence
  fromISO: string
  toISO: string
  rangeLabel: string
  nowMs: number
  maintenance: MaintenanceWindow[]
  activeAlertCount: number | undefined
  ruleCovered?: boolean
  onAckAll: () => void
  ackPending: boolean
  onWiden: () => void
  onZoom: (fromISO: string, toISO: string) => void
  sla?: SlaStats
  sla7d?: SlaStats
  sla30d?: SlaStats
  onEdit: () => void
}) {
  const [kind, setKind] = useState<Kind>('all')
  const [sort, setSort] = useState<SortKey>('newest')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detailOpen, setDetailOpen] = useState(false)
  const [showAlerts, setShowAlerts] = useState(false)
  const [shown, setShown] = useState(PAGE_ROWS)
  useEffect(() => { setShown(PAGE_ROWS) }, [fromISO, toISO, kind, sort])
  const [alertStatus, setAlertStatus] = useState<AlertStatusFilter>('all')
  const [alertPage, setAlertPage] = useState(0)
  useEffect(() => { setAlertPage(0) }, [fromISO, toISO, alertStatus])
  useEffect(() => { setSelectedId(null); setDetailOpen(false) }, [fromISO, toISO])

  const alertsQ = useWindowAlerts(checkId, fromISO, toISO, alertStatus, alertPage, ALERT_PAGE, showAlerts)
  const alerts = alertsQ.data?.data || []
  const alertTotal = alertsQ.data?.meta?.total ?? alerts.length
  const pages = Math.max(1, Math.ceil(alertTotal / ALERT_PAGE))

  const counts = {
    down: outages.filter((o) => o.kind === 'down').length,
    warn: outages.filter((o) => o.kind === 'warn').length,
    long: outages.filter((o) => durOf(o, nowMs) > LONG_SEC).length,
  }
  const filtered = useMemo(() => {
    const rows = kind === 'all' ? outages : kind === 'long' ? outages.filter((o) => durOf(o, nowMs) > LONG_SEC) : outages.filter((o) => o.kind === kind)
    const sorted = [...rows]
    if (sort === 'newest') sorted.sort((a, b) => b.start - a.start)
    else if (sort === 'oldest') sorted.sort((a, b) => a.start - b.start)
    else sorted.sort((a, b) => durOf(b, nowMs) - durOf(a, nowMs))
    return sorted
  }, [outages, kind, sort, nowMs])
  const newest = useMemo(() => outages.reduce<Outage | null>((n, o) => (!n || o.start > n.start ? o : n), null), [outages])
  const selected = outages.find((o) => o.id === selectedId) || newest
  const maxDur = Math.max(1, ...outages.map((o) => durOf(o, nowMs)))

  const winFrom = Date.parse(fromISO)
  const winTo = Math.min(Date.parse(toISO), nowMs)
  const totalDown = sla?.total_downtime_sec ?? outages.reduce((s, o) => {
    const a = Math.max(o.start, Number.isFinite(winFrom) ? winFrom : o.start)
    const b = Math.min(o.end ?? nowMs, Number.isFinite(winTo) ? winTo : nowMs)
    return s + Math.max(0, b - a)
  }, 0) / 1000
  const noEvidence = (evidence.coveragePct != null && evidence.coveragePct <= 0) || (evidence.sampleCount === 0 && (evidence.coveredSec ?? 0) <= 0)
  const partialEvidence = !noEvidence && evidence.coveragePct != null && evidence.coveragePct < 90
  const open = outages.filter((o) => o.end == null).length

  // When they happened: the most recent part of the range against the rest.
  const spanMs = Math.max(1, winTo - (Number.isFinite(winFrom) ? winFrom : winTo))
  const recentMs = spanMs > 8 * 86_400_000 ? 7 * 86_400_000 : spanMs / 2
  const recentLabel = recentMs === 7 * 86_400_000 ? 'Last 7 days' : `Last ${formatDur(recentMs / 1000)}`
  const observedMs = sla?.covered_sec != null && sla.covered_sec > 0 ? Math.min(spanMs, sla.covered_sec * 1000) : spanMs
  const earlierMs = Math.max(0, observedMs - recentMs)
  const recentCount = outages.filter((o) => o.start >= winTo - recentMs).length
  const earlierCount = outages.length - recentCount
  const earlierLabel = earlierMs >= 86_400_000 ? `Earlier ${Math.round(earlierMs / 86_400_000)} day${Math.round(earlierMs / 86_400_000) === 1 ? '' : 's'}` : `Earlier ${formatDur(earlierMs / 1000)}`
  const perDay = (n: number, ms: number) => (ms > 0 ? n / (ms / 86_400_000) : null)
  const rateRecent = perDay(recentCount, recentMs)
  const rateEarlier = perDay(earlierCount, earlierMs)
  const rateText = (r: number) => (r < 1 ? (r === 0 ? 'none' : 'under 1 a day') : `${r >= 10 ? Math.round(r) : r.toFixed(r < 3 ? 1 : 0).replace(/\.0$/, '')} a day`)
  const rateSentence = rateRecent == null || rateEarlier == null || outages.length === 0 || earlierMs < 86_400_000
    ? null
    : rateRecent > rateEarlier * 1.25 ? `The rate has risen from ${rateText(rateEarlier)} to ${rateRecent >= 1 ? 'more than ' : ''}${rateText(Math.floor(rateRecent) || rateRecent)}.`
      : rateRecent < rateEarlier * 0.8 ? `The rate has fallen from ${rateText(rateEarlier)} to ${rateText(rateRecent)}.`
        : `The rate is steady at about ${rateText(rateRecent)}.`

  const exportCsv = () => {
    const head = ['started', 'recovered', 'duration_sec', 'kind', 'cause', 'state']
    const lines = filtered.map((o) => [
      new Date(o.start).toISOString(), o.end == null ? '' : new Date(o.end).toISOString(), String(Math.round(durOf(o, nowMs))),
      o.kind === 'down' ? 'down' : 'warning', shortFailureCause(o.reason), stateOf(o).label,
    ].map(csvCell).join(','))
    const blob = new Blob([[head.join(','), ...lines].join('\n')], { type: 'text/csv' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `${check.name.replace(/\s+/g, '-').toLowerCase()}-incidents.csv`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
    toast.success('Incidents exported', `${filtered.length} row${filtered.length === 1 ? '' : 's'}`)
  }

  const emptyOutages = () => {
    if (outages.length > 0) return <Empty icon={Info} title="Nothing matches this filter" description="Switch the filter back to All." />
    if (noEvidence) {
      return (
        <Empty icon={SearchX} title="No monitoring evidence in this window"
          description={`No probe results were recorded for ${rangePhrase(rangeLabel)}, so it cannot be said whether the service was healthy. Check that the monitor is enabled and its sensor is reporting, or choose another range.`}
          action={<SvcButton onClick={onWiden}>Widen to 30 days</SvcButton>} />
      )
    }
    return (
      <Empty icon={CheckCircle2} title={`No incidents in ${rangePhrase(rangeLabel)}`}
        description={partialEvidence
          ? `No confirmed Down or Warning intervals in the observed time, but only ${evidence.coveragePct!.toFixed(1)}% of this window has monitoring evidence.`
          : 'No confirmed Down or Warning intervals in the observed time. Isolated failed probes that recovered before confirmation are shown on the Overview chart.'}
        action={<SvcButton onClick={onWiden}>Widen to 30 days</SvcButton>} />
    )
  }

  const shortAndMany = outages.length >= 3 && outages.slice(0, 5).every((o) => o.end != null && durOf(o, nowMs) < 30 * 60)
  const kpi = (label: string, value: React.ReactNode, sub: React.ReactNode, tone?: string) => (
    <SvcCard className="flex-[1_1_10rem] px-4 py-3.5">
      <span className={LABEL}>{label}</span>
      <div className={cn(MONO, 'text-3xl font-semibold', tone)}>{value}</div>
      <div className={SUB}>{sub}</div>
    </SvcCard>
  )

  return (
    <div className="flex flex-col gap-4">
      <section aria-label="Incident summary" className="flex flex-wrap gap-3">
        {kpi(`Incidents · ${rangeLabel}`, total, outages.length === 0 ? 'none confirmed' : `${counts.down === outages.length ? 'all Down' : `${counts.down} Down`}, ${counts.warn === 0 ? 'none Warning' : `${counts.warn} Warning`}`)}
        {kpi('Total downtime', formatDur(totalDown) === '—' ? '0s' : formatDur(totalDown), 'confirmed incidents only')}
        {kpi('Time to recover', sla?.mttr_sec != null ? formatDur(sla.mttr_sec) : 'none',
          sla7d?.mttr_sec != null ? `${formatDur(sla7d.mttr_sec)} over the last 7 days` : 'average over recovered incidents')}
        {kpi('Open now', open, `${activeAlertCount ?? 0} active alert${activeAlertCount === 1 ? '' : 's'}`, open > 0 ? 'text-danger-fg' : undefined)}
        <SvcCard className="flex flex-[2_1_20rem] flex-col gap-2 px-4 py-3.5">
          <div className="flex justify-between gap-2"><span className={LABEL}>When they happened</span><span className={SUB}>incidents per period</span></div>
          <div className="grid grid-cols-[auto_1fr_2rem] items-center gap-x-3 gap-y-1.5 text-xs">
            {[{ l: recentLabel, n: recentCount }, { l: earlierLabel, n: earlierCount }].map((r) => (
              <div key={r.l} className="contents">
                <span>{r.l}</span>
                <div className="h-2 overflow-hidden rounded bg-surface2"><div className="h-full bg-danger" style={{ width: `${(r.n / Math.max(1, recentCount, earlierCount)) * 100}%` }} /></div>
                <span className={cn(MONO, 'text-right')}>{r.n}</span>
              </div>
            ))}
          </div>
          {rateSentence && <span className={SUB}>{rateSentence}</span>}
        </SvcCard>
      </section>

      <section className="flex flex-wrap items-start gap-3">
        <div className="flex min-w-0 flex-[2_1_40rem] flex-col gap-3">
          <SvcCard className="overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
              <div role="group" aria-label="Incident type" className="flex flex-wrap gap-0.5">
                {([['all', `All ${outages.length}`], ['down', `Down ${counts.down}`], ['warn', `Warning ${counts.warn}`], ['long', 'Longer than 10 min']] as Array<[Kind, string]>).map(([k, label]) => (
                  <button key={k} type="button" aria-pressed={kind === k} onClick={() => setKind(k)} className={btnClass(kind === k)}>{label}</button>
                ))}
              </div>
              <div className="flex gap-2">
                <SvcButton onClick={() => setSort(NEXT_SORT[sort])} title="Change the order">Sort: {SORT_LABEL[sort]}</SvcButton>
                <SvcButton onClick={exportCsv} disabled={filtered.length === 0}>Export CSV</SvcButton>
              </div>
            </div>
            {loading ? (
              <div className="py-10 text-center text-xs text-muted">Loading incidents…</div>
            ) : error ? (
              <div className="py-8 text-center text-xs text-danger-fg">
                Could not load incidents for this window.
                <button type="button" onClick={onRetry} className="ml-1.5 font-medium underline">Retry</button>
              </div>
            ) : filtered.length === 0 ? emptyOutages() : (
              <div className="overflow-x-auto">
                <table className={TABLE}>
                  <thead>
                    <tr>
                      <th scope="col" className={TH}>Started</th>
                      <th scope="col" className={TH}>Recovered</th>
                      <th scope="col" className={TH}>Duration</th>
                      <th scope="col" className={TH}>Cause</th>
                      <th scope="col" className={TH}>State</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filtered.slice(0, shown).map((o) => {
                      const isSel = selected?.id === o.id
                      const d = durOf(o, nowMs)
                      const st = stateOf(o)
                      const cell = cn(TD, isSel && 'bg-primary/[0.06]')
                      return (
                        <tr key={o.id} className="cursor-pointer hover:bg-surface2/40" onClick={() => { setSelectedId(o.id); setDetailOpen(false) }}>
                          <th scope="row" className={cn(cell, 'whitespace-nowrap')}>
                            <button type="button" aria-pressed={isSel} onClick={(e) => { e.stopPropagation(); setSelectedId(o.id); setDetailOpen(false) }}
                              aria-label={`Select the incident starting ${exactTime(o.start)}`}
                              className="rounded text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/50">
                              <span className="text-text2">{shortDay(o.start)}</span> <span className={MONO}>{clockTime(o.start)}</span>
                              {o.clippedStart && <span className="block text-2xs text-muted">started before this window</span>}
                            </button>
                          </th>
                          <td className={cn(cell, MONO)}>{o.end == null ? <span className="font-sans font-semibold text-danger-fg">Ongoing</span> : clockTime(o.end)}</td>
                          <td className={cell}>
                            <div className="flex items-center gap-2">
                              <div className="h-1.5 w-16 overflow-hidden rounded bg-surface2"><div className={cn('h-full', o.kind === 'down' ? 'bg-danger' : 'bg-warning')} style={{ width: `${Math.max(4, (d / maxDur) * 100)}%` }} /></div>
                              <span className={MONO}>{o.clippedStart || o.clippedEnd ? '≥ ' : ''}{formatDur(d)}</span>
                            </div>
                          </td>
                          <td className={cell}><Pill tone={o.kind === 'down' ? 'r' : 'w'} title={o.reason || undefined}>{shortFailureCause(o.reason)}</Pill></td>
                          <td className={cell}><Pill tone={st.tone}>{st.label}</Pill></td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
            {!loading && !error && outages.length > 0 && (
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 px-4 py-2.5">
                <span className={SUB}>
                  Showing {Math.min(shown, filtered.length)} of {kind === 'all' ? Math.max(total, filtered.length) : filtered.length} incident{total === 1 ? '' : 's'}
                  {' · '}{source === 'server' ? 'built by the appliance from the full status log' : 'rebuilt in the browser from status history'}
                  {historyTruncated && '; status history exceeded the request limit, so older incidents may be missing'}
                  {evidence.coveragePct != null && ` · ${evidence.coveragePct.toFixed(1)}% of the window observed`}
                </span>
                {shown < filtered.length
                  ? <SvcButton onClick={() => setShown((n) => n + MORE_ROWS)}>Load {Math.min(MORE_ROWS, filtered.length - shown)} more</SvcButton>
                  : canLoadMore && kind === 'all' && <SvcButton onClick={() => { onLoadMore(); setShown((n) => n + MORE_ROWS) }}>Load {Math.min(MORE_ROWS, total - outages.length)} more</SvcButton>}
              </div>
            )}
          </SvcCard>

          <SvcCard className="flex flex-col gap-3 p-[18px]">
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className={H2}>Alerts</h2>
                <Pill tone={activeAlertCount ? 'r' : 'n'}>{activeAlertCount ?? 0} active for this monitor</Pill>
              </div>
              <div className={cn(SUB, 'mt-1 text-text2')}>
                {ruleCovered === false
                  ? 'No enabled alert rule targets this check, its group or the service status metric, so these incidents notify nobody.'
                  : shortAndMany
                    ? 'Each outage clears within minutes, so nothing stays open long enough to be noticed. Review the rule’s confirmation and repeat settings so the pattern is seen.'
                    : 'Alerts raised for this check in the selected window are listed in the alert history.'}
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Link to="/alert-rules" className={btnClass(ruleCovered === false)}>{ruleCovered === false ? 'Create an alert rule' : 'Alert rules'}</Link>
              <button type="button" aria-expanded={showAlerts} onClick={() => setShowAlerts((v) => !v)} className={btnClass(showAlerts)}>Alert history</button>
              {(activeAlertCount ?? 0) > 0 && (
                <SvcButton onClick={onAckAll} disabled={ackPending} title="Acknowledge every active alert for this monitor, including any outside the selected window">
                  Acknowledge all ({activeAlertCount})
                </SvcButton>
              )}
            </div>
            {showAlerts && (
              <div className="rounded-lg border border-border">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2">
                  <span className={SUB}>Triggered in {rangePhrase(rangeLabel)}{alertsQ.data ? ` · ${alertTotal}` : ''}</span>
                  <div role="group" aria-label="Alert status" className="flex flex-wrap gap-0.5">
                    {([['all', 'All'], ['active', 'Active'], ['acknowledged', 'Acknowledged'], ['resolved', 'Resolved']] as Array<[AlertStatusFilter, string]>).map(([k, label]) => (
                      <button key={k} type="button" aria-pressed={alertStatus === k} onClick={() => setAlertStatus(k)}
                        className={cn('rounded px-2 py-1 text-xs font-medium', alertStatus === k ? 'bg-primary text-on-primary' : 'text-text2 hover:bg-surface2')}>{label}</button>
                    ))}
                  </div>
                </div>
                {alertsQ.isLoading ? (
                  <div className="py-8 text-center text-xs text-muted">Loading alerts…</div>
                ) : alertsQ.isError ? (
                  <div className="py-6 text-center text-xs text-danger-fg">Could not load alerts. <button type="button" onClick={() => alertsQ.refetch()} className="ml-1 font-medium underline">Retry</button></div>
                ) : alerts.length === 0 ? (
                  <div className="py-6 text-center text-xs text-muted">{alertStatus === 'all' ? `No alerts triggered in ${rangePhrase(rangeLabel)}.` : 'Nothing matches this filter.'}</div>
                ) : (
                  <>
                    <Table>
                      <THead><Tr><Th>Severity</Th><Th>Message</Th><Th>Status</Th><Th>Triggered</Th><Th>Resolved</Th></Tr></THead>
                      <TBody>{alerts.map((a) => <AlertRow key={a.id} alert={a} />)}</TBody>
                    </Table>
                    {pages > 1 && (
                      <div className="flex items-center justify-between gap-2 border-t border-border px-3 py-2 text-xs text-muted">
                        <span>Page {alertPage + 1} of {pages} · {alertTotal} alerts</span>
                        <div className="flex gap-2">
                          <Button variant="outline" size="sm" className="h-7" disabled={alertPage === 0 || alertsQ.isFetching} onClick={() => setAlertPage((p) => p - 1)}>Newer</Button>
                          <Button variant="outline" size="sm" className="h-7" disabled={alertPage + 1 >= pages || alertsQ.isFetching} onClick={() => setAlertPage((p) => p + 1)}>Older</Button>
                        </div>
                      </div>
                    )}
                  </>
                )}
              </div>
            )}
          </SvcCard>
        </div>

        {selected && (
          <SelectedIncident
            outage={selected}
            check={check}
            nowMs={nowMs}
            budgetSec={sla30d?.error_budget_sec ?? null}
            onClose={() => { setSelectedId(null); setDetailOpen(false) }}
            onDetail={() => setDetailOpen(true)}
            onEdit={onEdit}
            closable={selectedId != null}
          />
        )}
      </section>

      {selected && detailOpen && (
        <IncidentPanel
          key={selected.id}
          checkId={checkId}
          outage={selected}
          intervalSec={intervalSec}
          timeoutSec={timeoutSec}
          nowMs={nowMs}
          maintenance={maintenance}
          onClose={() => setDetailOpen(false)}
          onZoom={onZoom}
        />
      )}
    </div>
  )
}

function SelectedIncident({ outage: o, check, nowMs, budgetSec, onClose, onDetail, onEdit, closable }: {
  outage: Outage
  check: ServiceCheckExt
  nowMs: number
  budgetSec: number | null
  onClose: () => void
  onDetail: () => void
  onEdit: () => void
  closable: boolean
}) {
  const d = durOf(o, nowMs)
  const head = failureHeadline(o.reason, { timeoutSeconds: check.timeout })
  const http = httpStatusOf(o.reason)
  let path = ''
  try { path = check.target_url ? new URL(check.target_url).pathname : '' } catch { path = '' }
  const steps = incidentTimeline(o, check, nowMs)
  return (
    <aside aria-label="Selected incident" className="flex min-w-0 flex-[1_1_22rem] flex-col gap-3.5 rounded-[10px] border border-border bg-surface p-[18px]">
      <div className="flex items-start justify-between gap-2">
        <div>
          <span className={LABEL}>Selected incident</span>
          <div className="text-lg font-semibold">{o.kind === 'down' ? 'Down' : 'Warning'} for {o.clippedStart || o.clippedEnd ? '≥ ' : ''}{formatDur(d)}</div>
          <div className={cn(SUB, MONO)}>{shortDay(o.start)}, {clockTime(o.start)} to {o.end == null ? 'now' : clockTime(o.end)}</div>
        </div>
        {closable && <SvcButton onClick={onClose} aria-label="Close detail">Close</SvcButton>}
      </div>
      <div className={cn('rounded-lg px-3.5 py-3', o.kind === 'down' ? 'bg-danger/[0.07]' : 'bg-warning/[0.08]')}>
        <div className="font-semibold">{head.title}</div>
        <div className={cn(SUB, 'text-text2')}>
          {http
            ? <>Received <span className={MONO}>{http.got}</span>, expected <span className={MONO}>{http.expected}</span>{path && path !== '/' ? <> from <span className={MONO}>{path}</span></> : ''}. The server answered, so the network path and TLS were fine.</>
            : head.detail || 'No error detail was recorded.'}
        </div>
      </div>
      <div className="flex flex-col gap-2">
        <span className={LABEL}>Timeline</span>
        {steps.map((s, i) => (
          <div key={i} className="grid grid-cols-[4.5rem_0.75rem_1fr] items-start gap-2">
            <span className={cn(MONO, 'text-xs text-text2')}>{s.t}</span>
            <span className={cn('mt-1 h-2.5 w-2.5 rounded-full', DOT[s.tone])} aria-hidden />
            <div><div className="font-semibold">{s.h}</div><div className={SUB}>{s.d}</div></div>
          </div>
        ))}
        <p className="text-2xs text-muted">Attempt times are estimated from the retry policy; the confirmed start and end are exact.</p>
      </div>
      <div className="grid grid-cols-2 gap-3 border-t border-border/60 pt-3">
        <div><div className={LABEL}>Counted as downtime</div><div className={cn(MONO, 'text-lg font-semibold')}>{o.kind === 'down' ? formatDur(d) : '0s'}</div></div>
        <div>
          <div className={LABEL}>Share of 30-day budget</div>
          <div className={cn(MONO, 'text-lg font-semibold')}>{o.kind === 'down' && budgetSec ? `${((d / budgetSec) * 100).toFixed(1)}%` : '—'}</div>
        </div>
      </div>
      <div className="flex flex-wrap gap-2">
        <SvcButton onClick={onDetail}>Add note</SvcButton>
        {check.runbook_url
          ? <a href={check.runbook_url} target="_blank" rel="noreferrer noopener" className={btnClass(false)}>Open runbook</a>
          : <SvcButton onClick={onEdit}>Attach runbook</SvcButton>}
        <SvcButton onClick={onDetail}>Failed probes</SvcButton>
      </div>
      <span className="text-2xs text-muted">Started {relativeTime(new Date(o.start).toISOString())}.</span>
    </aside>
  )
}

function AlertRow({ alert: a }: { alert: ServiceAlert }) {
  const recovery = isRecoveryAlert(a)
  const sev = (a.severity || 'info').toLowerCase()
  const open = a.status === 'active' || a.status === 'pending'
  return (
    <Tr>
      <Td>
        {recovery ? (
          <Badge variant="success"><CheckCircle2 className="h-3 w-3" />Recovered</Badge>
        ) : open || a.status === 'acknowledged' ? (
          <Badge variant={sev === 'critical' ? 'danger' : sev === 'warning' ? 'warning' : 'info'}>{sev}</Badge>
        ) : (
          <Badge variant="outline" title="Original severity; the alert is resolved">{sev} · resolved</Badge>
        )}
      </Td>
      <Td>
        <Link to={`/alerts/${a.id}`} className="block max-w-[420px] truncate text-xs hover:text-primary hover:underline" title={cleanAlertMessage(a.message)}>
          {recovery ? 'Recovery notification · ' : ''}{cleanAlertMessage(a.message)}
        </Link>
      </Td>
      <Td>
        <span className={cn('text-xs font-medium capitalize',
          recovery ? 'text-success' : a.status === 'active' ? 'text-danger' : a.status === 'acknowledged' || a.status === 'pending' ? 'text-warning' : 'text-success')}>
          {recovery ? 'recovered' : a.status === 'pending' ? 'held' : a.status}
        </span>
      </Td>
      <Td className="text-xs tabular-nums text-muted">
        <div className="font-mono text-text2">{exactTime(a.triggered_at)}</div>
        <div>{relativeTime(a.triggered_at)}</div>
      </Td>
      <Td className="text-xs tabular-nums text-muted">
        {a.resolved_at ? <><div className="font-mono text-text2">{exactTime(a.resolved_at)}</div><div>{relativeTime(a.resolved_at)}</div></> : open ? 'Open' : '—'}
      </Td>
    </Tr>
  )
}
