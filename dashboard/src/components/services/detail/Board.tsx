/**
 * Service check page, board layout: header, availability summary strip,
 * flapping banner, recent incidents and the probe definition card. Figures
 * are confirmed availability (basis=confirmed) from the appliance.
 */
import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Loader2 } from 'lucide-react'
import { regionalDate, regionalDay } from '@/lib/regionalTime'
import { cn, relativeTime } from '@/lib/utils'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from '@/components/ui/DropdownMenu'
import { UptimeBars } from '@/components/services/uptime'
import { httpStatusOf, shortFailureCause } from '@/components/services/failureReason'
import { DayLegend, FIG_TONE, H2, LABEL, MONO, Pill, SUB, SvcButton, SvcCard, btnClass, type Tone } from '@/components/services/design'
import { exactTime, formatAvailability, formatDur } from './format'
import type { Outage, ServiceCheckExt, SlaStats } from './types'
import type { ServiceCheck } from '@/types'

/* ─── Small helpers ────────────────────────────────────────────────────── */

export function clockTime(ms: number | string): string {
  const d = new Date(typeof ms === 'string' ? Date.parse(ms) : ms)
  return regionalDate(d, 'time', [], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

/** "Today, 20:51", "Yesterday, 08:10" or "Dec 11, 22:10" in the configured zone. */
export function dayAndTime(ms: number, nowMs: number): string {
  const today = +regionalDay(nowMs)
  const hm = regionalDate(new Date(ms), 'time', [], { hour: '2-digit', minute: '2-digit' })
  if (ms >= today) return `Today, ${hm}`
  if (ms >= +regionalDay(nowMs, -1)) return `Yesterday, ${hm}`
  return `${regionalDate(new Date(ms), 'date', undefined, { month: 'short', day: 'numeric' })}, ${hm}`
}

export function shortDay(ms: number): string {
  return regionalDate(new Date(ms), 'date', undefined, { month: 'short', day: 'numeric' })
}

/** Availability tone against the objective: meets → success, under → warning, under 95% → danger. */
export function targetTone(p: number | null | undefined, target: number): Tone {
  if (p == null || !Number.isFinite(p)) return 'n'
  if (p >= target) return 'g'
  return p >= 95 ? 'w' : 'r'
}

export function journeyText(check: ServiceCheckExt): string {
  const cfg = (check.config as Record<string, any>) || {}
  switch (check.check_type) {
    case 'http': {
      const steps = check.workflow_steps?.length || 0
      return steps > 0 ? `HTTP · ${steps}-step journey` : 'HTTP · single request'
    }
    case 'tcp': return `TCP · port ${check.target_port ?? '—'}`
    case 'tls': return 'TLS · certificate'
    case 'icmp': return 'ICMP · ping'
    case 'dns': return `DNS · ${cfg.record_type || 'A'} record`
    default: return String(check.check_type || '').toUpperCase()
  }
}

export function targetOf(check: Pick<ServiceCheck, 'target_url' | 'target_host' | 'target_port'>): string {
  return check.target_url || `${check.target_host || ''}${check.target_port ? `:${check.target_port}` : ''}`
}

/* ─── Header ───────────────────────────────────────────────────────────── */

export type StatusPillInfo = { label: string; tone: Tone; title?: string }

export function statusPillFor(check: ServiceCheckExt, opts: { probeStale: boolean; upSince: number | null; downSince: number | null; nowMs: number; clipped?: boolean }): StatusPillInfo {
  if (!check.enabled) return { label: 'Paused', tone: 'n', title: 'Probes are not scheduled' }
  if (opts.probeStale) return { label: 'Results overdue', tone: 'w', title: 'The newest result is older than the check interval allows' }
  if (check.status === 'up') {
    return opts.upSince != null && opts.nowMs >= opts.upSince
      ? { label: `Up for ${formatDur((opts.nowMs - opts.upSince) / 1000)}`, tone: 'g', title: `Since ${exactTime(opts.upSince)}` }
      : { label: 'Up', tone: 'g' }
  }
  if (check.status === 'down' || check.status === 'warning' || check.status === 'degraded') {
    const word = check.status === 'down' ? 'Down' : 'Degraded'
    return opts.downSince != null && opts.nowMs >= opts.downSince
      ? { label: `${word} for ${opts.clipped ? '≥ ' : ''}${formatDur((opts.nowMs - opts.downSince) / 1000)}`, tone: check.status === 'down' ? 'r' : 'w', title: `Since ${exactTime(opts.downSince)}` }
      : { label: word, tone: check.status === 'down' ? 'r' : 'w' }
  }
  return { label: check.last_check_at ? 'No recent data' : 'Pending', tone: 'n' }
}

export function BoardHeader({
  check, pill, secsToNext, rangePicker, extraPills, onRunProbe, runPending, onPause, pausePending, onEdit,
  inMaintenance, onMaintenance, onAck, activeAlertCount, onDuplicate, onReport, onLogs, onExport, onDelete,
}: {
  check: ServiceCheckExt
  pill: StatusPillInfo
  secsToNext: number | null
  rangePicker: ReactNode
  extraPills?: ReactNode
  onRunProbe: () => void
  runPending: boolean
  onPause: () => void
  pausePending: boolean
  onEdit: () => void
  inMaintenance: boolean
  onMaintenance: () => void
  onAck: () => void
  activeAlertCount: number
  onDuplicate: () => void
  onReport: (format: 'csv' | 'json') => void
  onLogs: () => void
  onExport: () => void
  onDelete: () => void
}) {
  const next = !check.enabled || secsToNext == null
    ? null
    : `${String(Math.floor(secsToNext / 60)).padStart(2, '0')}:${String(secsToNext % 60).padStart(2, '0')}`
  const line = [
    targetOf(check),
    `every ${check.check_interval}s`,
    check.last_check_at ? `checked ${relativeTime(check.last_check_at)}` : 'never checked',
    next ? `next in ${next}` : null,
  ].filter(Boolean).join(' · ')

  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="min-w-0 flex-[1_1_24rem]">
        <nav aria-label="Breadcrumb" className="text-xs">
          <Link to="/services" className="text-primary hover:underline">Service checks</Link>{' '}
          <span className="text-muted">/ {check.name}</span>
        </nav>
        <div className="flex flex-wrap items-center gap-2.5">
          <h1 className="m-0 text-2xl font-bold tracking-tight">{check.name}</h1>
          <Pill tone={pill.tone} title={pill.title}>{pill.label}</Pill>
          <Pill tone="n">{journeyText(check)}</Pill>
          {extraPills}
        </div>
        <div className={cn(MONO, 'mt-0.5 break-all text-xs text-text2')} title={check.last_check_at ? `Last result ${exactTime(check.last_check_at)}` : undefined}>{line}</div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {rangePicker}
        <SvcButton on onClick={onRunProbe} disabled={runPending} title="Runs one probe now. A manual probe is diagnostic only and does not change status or SLA.">
          {runPending && <Loader2 className="h-4 w-4 animate-spin" aria-hidden />}Run probe
        </SvcButton>
        <SvcButton onClick={onPause} disabled={pausePending}>{check.enabled ? 'Pause' : 'Resume'}</SvcButton>
        <SvcButton onClick={onEdit}>Edit</SvcButton>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button type="button" className={btnClass(false, 'px-3')} aria-label="More actions"><span aria-hidden>···</span></button>
          </DropdownMenuTrigger>
          <DropdownMenuContent className="w-64">
            <DropdownMenuItem onSelect={onMaintenance}>{inMaintenance ? 'Manage maintenance' : 'Schedule maintenance'}</DropdownMenuItem>
            <DropdownMenuItem onSelect={onAck} disabled={activeAlertCount === 0}>
              Acknowledge all active{activeAlertCount > 0 ? ` (${activeAlertCount})` : ''}
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={onDuplicate}>Duplicate monitor</DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={() => onReport('csv')}>Download window report (CSV)</DropdownMenuItem>
            <DropdownMenuItem onSelect={() => onReport('json')}>Download window report (JSON)</DropdownMenuItem>
            <DropdownMenuItem onSelect={onLogs}>Status event log</DropdownMenuItem>
            <DropdownMenuItem onSelect={onExport}>Export configuration</DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={onDelete} destructive>Delete check</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </div>
  )
}

/* ─── Availability summary strip ───────────────────────────────────────── */

export type StripDay = { key: string; pct: number | null; title: string; dim?: boolean }

export function SummaryStrip({ sla24, sla7d, sla30d, incidentCounts, loading, target, days, spanLabel, onSelectDay, ariaLabel }: {
  sla24?: SlaStats
  /** Paired incident counts per window; when absent the SLA count is shown. */
  incidentCounts?: { d1: number; d7: number; d30: number } | null
  sla7d?: SlaStats
  sla30d?: SlaStats
  loading: boolean
  target: { pct: number; source: string }
  days: StripDay[]
  spanLabel: string
  onSelectDay: (key: string) => void
  ariaLabel: string
}) {
  const win = (label: string, s?: SlaStats, paired?: number) => {
    const tone = targetTone(s?.uptime_pct, s?.target_pct ?? target.pct)
    const down = s?.total_downtime_sec || 0
    const inc = paired ?? (s?.incident_count || 0)
    const sub = !s ? (loading ? 'Loading…' : 'Unavailable')
      : s.uptime_pct == null ? 'no monitoring evidence'
        : down > 0 ? `${formatDur(down)} down · ${inc} incident${inc === 1 ? '' : 's'}`
          : 'no confirmed downtime'
    return (
      <SvcCard key={label} className="flex-[1_1_11rem] px-4 py-3.5" title={s?.coverage_pct != null ? `${s.coverage_pct.toFixed(1)}% of the window observed` : undefined}>
        <span className={LABEL}>{label}</span>
        <div className={cn(MONO, 'whitespace-nowrap text-2xl font-semibold', s ? FIG_TONE[tone] : 'text-muted')}>
          {s ? formatAvailability(s.uptime_pct, s.total_downtime_sec, 2) : '…'}
        </div>
        <div className={SUB}>{sub}</div>
      </SvcCard>
    )
  }

  const t30 = sla30d?.target_pct ?? target.pct
  const used = sla30d?.error_budget_used_pct
  const budget = sla30d?.error_budget_sec
  const usedSec = sla30d?.budget_used_sec ?? sla30d?.total_downtime_sec
  const over = budget != null && usedSec != null ? usedSec - budget : null
  const sloTone: Tone = used == null ? 'n' : used > 100 ? 'r' : used >= 75 ? 'w' : 'g'
  const sloCard = (
    <SvcCard
      key="slo"
      className={cn('flex-[1_1_11rem] px-4 py-3.5', sloTone === 'r' && 'border-danger/30 bg-danger/[0.06]', sloTone === 'w' && 'border-warning/30 bg-warning/[0.06]')}
      title={`Objective: ${t30}% (${sla30d?.target_source === 'service' ? 'this check' : sla30d?.target_source === 'policy' ? 'availability policy' : target.source})`}
    >
      <span className={cn(LABEL, sloTone === 'r' && 'text-danger-fg')}>SLO {t30}% · 30 days</span>
      <div className={cn(MONO, 'whitespace-nowrap text-2xl font-semibold', used == null ? 'text-muted' : FIG_TONE[sloTone === 'g' ? 'n' : sloTone])}>
        {used == null ? (sla30d ? 'Not reported' : '…') : `${Math.round(used)}% used`}
      </div>
      <div className={cn(SUB, 'text-text2')}>
        {budget == null ? (sla30d?.uptime_pct == null && sla30d ? 'No monitoring evidence' : '—')
          : over != null && over > 0 ? `Budget ${formatDur(budget)} · over by ${formatDur(over)}`
            : `Budget ${formatDur(budget)} · ${formatDur(Math.max(0, budget - (usedSec || 0))) === '—' ? 'none' : formatDur(Math.max(0, budget - (usedSec || 0)))} left`}
      </div>
    </SvcCard>
  )

  return (
    <section aria-label="Availability summary" className="flex flex-wrap gap-3">
      {win('Last 24 hours', sla24, incidentCounts?.d1)}
      {win('Last 7 days', sla7d, incidentCounts?.d7)}
      {win('Last 30 days', sla30d, incidentCounts?.d30)}
      {sloCard}
      <SvcCard className="flex min-w-0 flex-[2.2_1_22rem] flex-col gap-2 px-4 py-3.5">
        <div className="flex justify-between gap-2">
          <span className={LABEL}>Daily availability · {spanLabel}</span>
          <span className={SUB}>Select a day to zoom</span>
        </div>
        <div aria-label={ariaLabel} role="group">
          <UptimeBars cells={days} className="h-[26px] gap-[2px]" barClassName="rounded-[2px]" onSelect={onSelectDay} />
        </div>
        <DayLegend />
      </SvcCard>
    </section>
  )
}

/* ─── Flapping ─────────────────────────────────────────────────────────── */

export const FLAP_MIN_INCIDENTS = 3

function causeOf(o: Outage): string {
  return shortFailureCause(o.reason)
}

/** The flapping banner text, from the newest incidents (newest first). */
export function flappingStory(incidents7d: number, latest: Outage[], nowMs: number, status: string, budgetUsedPct: number | null | undefined) {
  const three = latest.slice(0, 3)
  const causes = new Set(three.map(causeOf))
  const http = three.map((o) => httpStatusOf(o.reason))
  const allSameHttp = three.length > 0 && http.every((h) => h && h.got === http[0]!.got)
  const durs = three.map((o) => ((o.end ?? nowMs) - o.start) / 1000)
  const shortOnes = durs.length > 0 && durs.every((d) => d < 30 * 60)
  const title = allSameHttp
    ? `${shortOnes ? 'Short ' : ''}HTTP ${http[0]!.got} outages keep coming back`
    : causes.size === 1 && three.length > 0
      ? `${shortOnes ? 'Short ' : ''}${[...causes][0].toLowerCase()} outages keep coming back`.replace(/^./, (c) => c.toUpperCase())
      : `${shortOnes ? 'Short outages' : 'Outages'} keep coming back`
  const parts: string[] = [`${incidents7d} incidents in the last 7 days.`]
  if (three.length >= 2) {
    const what = allSameHttp
      ? `all returned ${http[0]!.got} instead of ${http[0]!.expected}`
      : causes.size === 1 ? `all failed with ${[...causes][0].toLowerCase()}` : 'had different causes'
    const recovered = three.filter((o) => o.end != null && o.endKind !== 'gap')
    const secs = recovered.map((o) => Math.max(1, ((o.end as number) - o.start) / 1000))
    const lo = formatDur(Math.min(...secs))
    const hi = formatDur(Math.max(...secs))
    const span = secs.length === 0 ? ''
      : lo === hi ? ` and cleared on their own within ${lo}`
        : ` and cleared on their own within ${lo} to ${hi}`
    parts.push(`The latest ${three.length === 3 ? 'three' : 'two'} ${what}${recovered.length === three.length ? span : ''}.`)
  }
  const now = status === 'up' ? 'The check is up now' : status === 'down' ? 'The check is down now' : 'The check has no current result'
  const budget = budgetUsedPct == null ? '.'
    : budgetUsedPct >= 100 ? ', but the pattern has used the whole error budget.'
      : `, and the pattern has used ${Math.round(budgetUsedPct)}% of the error budget.`
  parts.push(`${now}${budget}`)
  return { title, body: parts.join(' ') }
}

export function FlappingBanner({ title, body, incidents30d, onView, alertRulesHref }: {
  title: string
  body: string
  incidents30d: number
  onView: () => void
  alertRulesHref: string
}) {
  return (
    <section aria-label="Pattern detected" className="flex flex-wrap items-center justify-between gap-3 rounded-[10px] border border-warning/40 bg-warning/[0.07] px-[18px] py-3.5">
      <div className="flex-[1_1_32rem]">
        <div className="flex flex-wrap items-center gap-2">
          <Pill tone="w">Flapping</Pill>
          <span className="text-base font-semibold">{title}</span>
        </div>
        <div className="mt-1 text-text2">{body}</div>
      </div>
      <div className="flex flex-wrap gap-2">
        <SvcButton on onClick={onView}>View {incidents30d} incidents</SvcButton>
        <Link to={alertRulesHref} className={btnClass(false)}>Alert rules</Link>
      </div>
    </section>
  )
}

/* ─── Recent incidents ─────────────────────────────────────────────────── */

const END_SHORT: Record<string, string> = {
  recovered: 'recovered on first good probe',
  gap: 'evidence stopped, recovery not observed',
  escalated: 'escalated to Down',
  window: 'continues',
  ongoing: 'ongoing',
}

export function incidentCause(o: Outage): string {
  const h = httpStatusOf(o.reason)
  return h ? `HTTP ${h.got}, expected ${h.expected}` : shortFailureCause(o.reason)
}

export function RecentIncidentsCard({ incidents, total, nowMs, loading, error, onAll }: {
  incidents: Outage[]
  total: number
  nowMs: number
  loading: boolean
  error: boolean
  onAll: () => void
}) {
  return (
    <SvcCard className="flex flex-col gap-3 p-[18px]">
      <div className="flex items-baseline justify-between gap-2">
        <h2 className={H2}>Recent incidents</h2>
        {total > 0 && <button type="button" onClick={onAll} className="font-semibold text-primary hover:underline">All {total}</button>}
      </div>
      {loading ? <div className={SUB}>Loading incidents…</div>
        : error ? <div className="text-xs text-danger-fg">Incidents could not be loaded.</div>
          : incidents.length === 0 ? <div className={SUB}>No confirmed incidents in the last 30 days.</div>
            : incidents.slice(0, 3).map((o) => {
              const end = o.end ?? nowMs
              return (
                <div key={o.id} className="flex items-start gap-3 border-b border-border/60 pb-3">
                  <div className={cn(MONO, 'min-w-[4rem] whitespace-nowrap rounded-lg px-2.5 py-2 text-center font-semibold', o.kind === 'down' ? 'bg-danger/15 text-danger-fg' : 'bg-warning/15 text-warning-fg')}>
                    {formatDur((end - o.start) / 1000)}
                  </div>
                  <div className="min-w-0">
                    <div className="font-semibold">{dayAndTime(o.start, nowMs)}</div>
                    <div className={cn(SUB, MONO)}>{clockTime(o.start)} to {o.end == null ? 'now' : clockTime(o.end)}</div>
                    <div className={cn(SUB, 'text-text2')} title={o.reason || undefined}>
                      {incidentCause(o)} · {END_SHORT[o.end == null ? 'ongoing' : o.endKind || 'recovered']}
                    </div>
                  </div>
                </div>
              )
            })}
      <span className={SUB}>Down and recovery events are paired into one incident each.</span>
    </SvcCard>
  )
}

/* ─── Probe sites and definition ───────────────────────────────────────── */

export function DefinitionRows({ check, relatedText }: { check: ServiceCheckExt; relatedText: string }) {
  const expected = check.http_expected_statuses || String(check.http_expected_status || 200)
  const cfg = (check.config as Record<string, any>) || {}
  const request = check.check_type === 'http'
    ? `${check.http_method || 'GET'} · expects ${expected}`
    : check.check_type === 'dns' ? `${cfg.record_type || 'A'} lookup${cfg.expected ? ` · expects ${cfg.expected}` : ''}`
      : check.check_type === 'icmp' ? `${Number(cfg.count) || 3} pings`
        : check.check_type === 'tls' ? `certificate · warn ${check.tls_warn_days ?? 30}d`
          : `connect to port ${check.target_port ?? '—'}`
  const attempts = check.retry_count ?? 1
  const owner = check.owner_team || check.business_owner
  const tags = check.tags || []
  return (
    <div className="grid grid-cols-[auto_1fr] gap-x-3.5 gap-y-1.5 border-t border-border/60 pt-3 text-xs">
      <span className="text-muted">Request</span><span className={MONO}>{request}</span>
      <span className="text-muted">Schedule</span><span className={MONO}>every {check.check_interval}s · timeout {check.timeout}s</span>
      <span className="text-muted">Confirm down</span><span className={MONO}>{attempts <= 1 ? 'on the first failure' : `after ${attempts} attempts`}</span>
      <span className="text-muted">Owner</span>
      {owner
        ? <span>{owner}{check.runbook_url ? '' : <span className="font-semibold text-warning-fg"> · no runbook</span>}</span>
        : <span className="font-semibold text-warning-fg">Not set{check.runbook_url ? '' : ' · no runbook'}</span>}
      <span className="text-muted">{tags.length === 1 ? 'Tag' : 'Tags'}</span>
      <span className="flex flex-wrap gap-1">{tags.length ? tags.map((t) => <Pill key={t} tone="n" mono>{t}</Pill>) : <span className="text-muted">None</span>}</span>
      <span className="text-muted">Related</span><span>{relatedText}</span>
    </div>
  )
}
