/**
 * Type-specific configuration (UI 10), ownership (feature) and
 * configuration history (audit feature).
 *
 * Only fields that mean something for the monitor type are shown. "Not
 * applicable" and "Not collected" are distinguished: e.g. certificate
 * details are not applicable to plain HTTP, and are "not reported yet" for
 * an HTTPS monitor whose probes have not returned certificate data.
 */
import { useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { BookOpen, History, LockKeyhole, Pencil } from 'lucide-react'
import { api } from '@/lib/api'
import { cn, relativeTime } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import { H2, MONO, Pill, SUB, SvcButton, SvcCard, TABLE, TD } from '@/components/services/design'
import { withCapability } from './capabilities'
import { NOT_APPLICABLE, NOT_SET, exactTime } from './format'
import type { ConfigHistoryEntry, ServiceCheckExt } from './types'

type InfoRow = { label: string; value: ReactNode; mono?: boolean; title?: string; muted?: boolean }

function Card({ title, subtitle, actions, children }: { title: string; subtitle?: ReactNode; actions?: ReactNode; children: ReactNode }) {
  return (
    <div className="flex flex-col overflow-hidden rounded-[10px] border border-border bg-surface">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-[18px] py-3">
        <div className="min-w-0">
          <h3 className="text-base font-semibold text-text">{title}</h3>
          {subtitle && <div className="mt-0.5 text-xs text-muted">{subtitle}</div>}
        </div>
        {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
      </div>
      <div className="flex-1 p-4">{children}</div>
    </div>
  )
}

export function InfoGrid({ rows, labelWidth = 112 }: { rows: InfoRow[]; labelWidth?: number }) {
  return (
    <dl className="space-y-1.5">
      {rows.map((r) => (
        <div key={r.label} className="grid items-start gap-2 text-xs" style={{ gridTemplateColumns: `${labelWidth}px 1fr` }}>
          <dt className="text-muted">{r.label}</dt>
          <dd
            className={cn('min-w-0 truncate font-medium', r.mono && 'font-mono', r.muted && 'font-normal text-muted')}
            title={r.title ?? (typeof r.value === 'string' ? r.value : undefined)}
          >
            {r.value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

const TYPE_LABEL: Record<string, string> = { http: 'HTTP(S)', tcp: 'TCP port', tls: 'TLS certificate', icmp: 'ICMP ping', dns: 'DNS' }

const LEVEL_TEXT: Record<number, string> = {
  1: 'L1 · reachability',
  2: 'L2 · single request / protocol check',
  3: 'L3 · multi-step journey',
}

function cfg(check: ServiceCheckExt): Record<string, any> {
  return (check.config as Record<string, any>) || {}
}

function ipVersionText(v: unknown): string {
  return v === 'ipv4' ? 'IPv4 only' : v === 'ipv6' ? 'IPv6 only' : 'Auto'
}

function isHttps(check: ServiceCheckExt) {
  return (check.target_url || '').trim().toLowerCase().startsWith('https://')
}

/** Rows describing what this monitor probes, by type. */
export function endpointRows(check: ServiceCheckExt, compact = false): InfoRow[] {
  const c = cfg(check)
  const host = check.target_host || NOT_SET
  switch (check.check_type) {
    case 'http': {
      const steps = check.workflow_steps || []
      const rows: InfoRow[] = [
        { label: 'URL', value: check.target_url || NOT_SET, mono: true },
        { label: 'Method', value: check.http_method || 'GET' },
        { label: 'Expected status', value: check.http_expected_statuses || String(check.http_expected_status || 200) },
        { label: 'Content match', value: check.http_content_match || 'None required', mono: !!check.http_content_match, muted: !check.http_content_match },
      ]
      if (!compact) {
        rows.push(
          { label: 'Follow redirects', value: check.http_follow_redirects ? 'Yes' : 'No' },
          { label: 'IP version', value: ipVersionText(c.ip_version) },
        )
      }
      rows.push({ label: 'Journey', value: steps.length > 0 ? `${steps.length} steps · ${(check.workflow_operator || 'all').toUpperCase()} must pass` : 'Single request' })
      return rows
    }
    case 'tcp':
      return [
        { label: 'Host', value: host, mono: true },
        { label: 'Port', value: check.target_port != null ? String(check.target_port) : NOT_SET },
        { label: 'Success means', value: 'TCP connection accepted' },
      ]
    case 'tls':
      return [
        { label: 'Host', value: host, mono: true },
        { label: 'Port', value: check.target_port != null ? String(check.target_port) : '443 (default)' },
        { label: 'Warn / critical', value: `${check.tls_warn_days}d / ${check.tls_critical_days}d before expiry` },
      ]
    case 'icmp':
      return [
        { label: 'Host', value: host, mono: true },
        { label: 'Packets per probe', value: String(Number(c.count) || 3) },
        { label: 'IP version', value: ipVersionText(c.ip_version) },
      ]
    case 'dns':
      return [
        { label: 'Query name', value: host, mono: true },
        { label: 'Record type', value: String(c.record_type || 'A') },
        { label: 'Expected answer', value: c.expected ? String(c.expected) : 'Any answer', mono: !!c.expected, muted: !c.expected },
      ]
    default:
      return [{ label: 'Target', value: check.target_url || host, mono: true }]
  }
}

/** Certificate rows only where a certificate exists to report. */
function certificateSection(check: ServiceCheckExt): { rows: InfoRow[]; note?: string } | null {
  if (check.check_type === 'tls' || (check.check_type === 'http' && isHttps(check))) {
    const collected = !!check.tls_expiry_date || check.tls_days_remaining != null || !!check.tls_issuer
    if (!collected) {
      return {
        rows: [],
        note: check.check_type === 'tls'
          ? 'No certificate has been reported yet. Details appear after a successful TLS probe.'
          : 'This HTTPS monitor has not reported certificate details. Expiry tracking is guaranteed only for TLS certificate monitors; add one to alert on expiry.',
      }
    }
    return {
      rows: [
        { label: 'Expires', value: check.tls_expiry_date ? exactTime(check.tls_expiry_date, false) : 'Not reported' },
        { label: 'Days remaining', value: check.tls_days_remaining != null ? String(check.tls_days_remaining) : 'Not reported' },
        { label: 'Issuer', value: check.tls_issuer || 'Not reported' },
        { label: 'Subject', value: check.tls_subject || 'Not reported' },
      ],
    }
  }
  return null
}

export function ConfigSummaryCard({ check, onEdit, onOpenConfig }: { check: ServiceCheckExt; onEdit: () => void; onOpenConfig: () => void }) {
  const rows: InfoRow[] = [
    { label: 'Type', value: TYPE_LABEL[check.check_type] || check.check_type },
    ...endpointRows(check, true),
    ...(check.check_type === 'http' ? [{ label: 'Auth', value: check.credential_name ? `${check.credential_name} (${check.credential_auth_type})` : 'None' }] : []),
    { label: 'Interval', value: `${check.check_interval}s · timeout ${check.timeout}s` },
    { label: 'Owner', value: check.owner_team || NOT_SET, muted: !check.owner_team },
    { label: 'Group', value: check.group_name || 'Unassigned', muted: !check.group_name },
  ]
  return (
    <Card
      title="Configuration"
      actions={
        <>
          <button type="button" onClick={onOpenConfig} className="text-xs text-primary hover:underline">Full</button>
          <button type="button" onClick={onEdit} className="inline-flex items-center gap-1 text-xs text-primary hover:underline">
            <Pencil className="h-3 w-3" /> Edit
          </button>
        </>
      }
    >
      <InfoGrid rows={rows} labelWidth={80} />
      {check.tags.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-1 border-t border-border/60 pt-2.5">
          {check.tags.map((t) => (
            <span key={t} className="rounded-full border border-border bg-surface2/50 px-2 py-0.5 text-2xs text-muted">{t}</span>
          ))}
        </div>
      )}
    </Card>
  )
}

export function RunbookLink({ url, className }: { url: string; className?: string }) {
  let safe: string | null = null
  try {
    const u = new URL(url)
    if (u.protocol === 'http:' || u.protocol === 'https:') safe = u.toString()
  } catch { /* not a URL */ }
  if (!safe) return <span className={className}>{url}</span>
  return (
    <a href={safe} target="_blank" rel="noopener noreferrer" className={cn('inline-flex items-center gap-1 text-primary hover:underline', className)}>
      <BookOpen className="h-3 w-3" /> Runbook
    </a>
  )
}

type Todo = { key: string; label: string; done: boolean; advice: string }

/** Recommended settings for this check type; only the ones that apply. */
export function setupChecklist(check: ServiceCheckExt): Todo[] {
  const http = check.check_type === 'http'
  const https = http && isHttps(check)
  const attempts = check.retry_count ?? 1
  const expected = check.http_expected_statuses || String(check.http_expected_status || 200)
  const certTracked = check.check_type === 'tls' || (https && (check.tls_days_remaining != null || !!check.tls_expiry_date))
  const items: Array<Todo | null> = [
    { key: 'endpoint', label: 'Endpoint and status', done: !!(check.target_url || check.target_host), advice: 'Set the address this check probes.' },
    http ? { key: 'content', label: 'Content match', done: !!check.http_content_match, advice: `Start with the content match. The check passes on any ${expected}. A login page that loads with an error message would still count as up.` } : null,
    { key: 'schedule', label: 'Schedule and timeout', done: check.timeout < check.check_interval, advice: 'Make the timeout shorter than the interval so one slow probe cannot run into the next.' },
    { key: 'owner', label: 'Owner or team', done: !!(check.owner_team || check.business_owner), advice: 'Name an owner or team, so someone is responsible when this check fails.' },
    { key: 'confirm', label: 'Failure confirmation', done: attempts > 1, advice: 'Confirm failures with a retry. One failed probe marks the check down, so a single network blip becomes an incident.' },
    { key: 'runbook', label: 'Runbook link', done: !!check.runbook_url, advice: 'Add a runbook link, so whoever is paged knows the first steps.' },
    { key: 'recovery', label: 'Recovery rule', done: (check.down_check_interval ?? 30) <= check.check_interval, advice: 'Probe at least as often while down as while healthy, so recovery is seen quickly.' },
    { key: 'criticality', label: 'Criticality', done: !!check.criticality, advice: 'Classify criticality, so alerts and reports can rank this check.' },
    { key: 'tag', label: 'Tag', done: (check.tags || []).length > 0, advice: 'Add a tag, so the check can be found, grouped and scoped.' },
    https || check.check_type === 'tls' ? { key: 'cert', label: 'Certificate expiry', done: certTracked, advice: 'Track certificate expiry with a TLS certificate monitor.' } : null,
  ]
  return items.filter((x): x is Todo => !!x)
}

function ordinal(n: number): string {
  const s = ['th', 'st', 'nd', 'rd'], v = n % 100
  return `${n}${s[(v - 20) % 10] || s[v] || s[0]}`
}

const FLOW_TONE: Record<string, string> = {
  n: 'border-border bg-surface2/50 text-text2',
  w: 'border-warning/40 bg-warning/[0.08] text-warning-fg',
  r: 'border-danger/30 bg-danger/[0.06] text-danger-fg',
  g: 'border-success/40 bg-success/[0.08] text-success-fg',
}

function RowsTable({ rows }: { rows: Array<{ label: string; value: ReactNode; mono?: boolean }> }) {
  return (
    <table className={cn(TABLE, 'table-fixed')}>
      <tbody>
        {rows.map((r) => (
          <tr key={r.label}>
            <th scope="row" className={cn(TD, 'w-[42%] pl-0 font-normal text-muted')}>{r.label}</th>
            <td className={cn(TD, 'pr-0', r.mono ? cn(MONO, 'break-all') : 'break-words')}>{r.value}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function BoardCard({ title, actions, children, className }: { title: string; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <SvcCard className={cn('flex min-w-0 flex-col gap-3 p-[18px]', className)}>
      <div className="flex items-center justify-between gap-2">
        <h2 className={H2}>{title}</h2>
        {actions}
      </div>
      {children}
    </SvcCard>
  )
}

const notSet = (tone: 'w' | 'n', text = 'Not set') => <Pill tone={tone}>{text}</Pill>

export function ConfigTab({ check, onEdit, onExport, onAddCertMonitor, onOpenCalendar }: {
  check: ServiceCheckExt
  onEdit: () => void
  onExport: () => void
  onAddCertMonitor?: () => void
  onOpenCalendar?: () => void
}) {
  const steps = check.workflow_steps || []
  const cert = certificateSection(check)
  const todos = setupChecklist(check)
  const done = todos.filter((t) => t.done).length
  const firstTodo = todos.find((t) => !t.done)
  const attempts = check.retry_count ?? 1
  const gap = check.retry_delay_s ?? 10
  const down = check.down_check_interval ?? 30
  const flow: Array<[string, string, string, keyof typeof FLOW_TONE]> = [
    ['Healthy', `Probe every ${check.check_interval}s`, `Timeout after ${check.timeout}s`, 'n'],
    ...(attempts > 1 ? [['Failure seen', `Retry every ${gap}s`, `Up to ${attempts} attempts in total`, 'w'] as [string, string, string, 'w']] : []),
    ['Down confirmed', attempts > 1 ? `After ${ordinal(attempts)} failure` : 'On the first failure', 'Downtime clock starts', 'r'],
    ['While down', `Probe every ${down}s`, 'To catch recovery early', 'r'],
    ['Recovered', 'First good probe', `Back to every ${check.check_interval}s`, 'g'],
  ]
  const target = check.sla_target_pct != null && check.sla_target_pct !== '' ? `${Number(check.sla_target_pct)}%` : 'Appliance default'
  const editBtn = <SvcButton onClick={onEdit}>Edit</SvcButton>
  const history = useQuery<{ data: ConfigHistoryEntry[] } | null>({
    queryKey: ['service-check-history', check.id, 20],
    queryFn: () => withCapability('history', async () => (await api.get(`/service-checks/${check.id}/history`, { params: { skip: 0, limit: 20 } })).data),
    retry: false,
    staleTime: 60_000,
  })
  const changes = (history.data?.data || []).filter((h) => h.changes && Object.keys(h.changes).length > 0)
  const monthAgo = Date.now() - 30 * 86_400_000
  const recent = changes.filter((h) => Date.parse(h.at) >= monthAgo)
  const latest = changes[0]
  const latestField = latest?.changes ? Object.keys(latest.changes)[0] : null

  return (
    <div className="flex flex-col gap-4">
      <section className="flex flex-wrap gap-3">
        <BoardCard title="Setup completeness" actions={<span className={cn(MONO, 'font-semibold')}>{done} of {todos.length}</span>} className="flex-[1_1_24rem]">
          <div className="h-2 overflow-hidden rounded bg-surface2" role="img" aria-label={`${done} of ${todos.length} recommended settings are complete`}>
            <div className="h-full bg-success" style={{ width: `${(done / Math.max(1, todos.length)) * 100}%` }} />
          </div>
          <div className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs">
            {todos.map((t) => (
              <div key={t.key} className="flex items-center gap-2">
                <span aria-hidden className={cn('h-2.5 w-2.5 shrink-0 rounded-full', t.done ? 'bg-success' : 'bg-warning')} />
                <span className={t.done ? 'text-text2' : 'font-semibold text-text'}>{t.label}<span className="sr-only">{t.done ? ' (done)' : ' (to do)'}</span></span>
              </div>
            ))}
          </div>
          {firstTodo
            ? <div className="rounded-lg bg-warning/[0.08] px-3 py-2.5 text-xs text-text2"><span className="font-semibold text-text">{firstTodo.advice.split('. ')[0]}.</span> {firstTodo.advice.split('. ').slice(1).join('. ')}</div>
            : <div className="rounded-lg bg-success/[0.08] px-3 py-2.5 text-xs text-text2">Every recommended setting is in place.</div>}
        </BoardCard>
        <BoardCard title="How this check decides up and down" className="flex-[2_1_36rem]">
          <div className="-mt-2 text-xs text-muted">The schedule, confirmation and recovery rules as one sequence</div>
          <div className="flex flex-wrap items-stretch gap-1.5">
            {flow.map(([k, h, d, tone], i) => (
              <div key={k} className="flex flex-[1_1_8rem] items-center gap-1.5">
                <div className={cn('flex min-h-[5.5rem] flex-1 flex-col gap-0.5 rounded-lg border px-3 py-2.5', FLOW_TONE[tone])}>
                  <span className="text-2xs font-semibold uppercase tracking-wider">{k}</span>
                  <span className="font-semibold text-text">{h}</span>
                  <span className="text-xs text-muted">{d}</span>
                </div>
                {i < flow.length - 1 && <span aria-hidden className="text-muted">→</span>}
              </div>
            ))}
          </div>
          <div className="text-xs text-muted">
            {attempts > 1
              ? `${attempts - 1 === 1 ? 'A failed attempt' : `Up to ${attempts - 1} failed attempts`} that recover${attempts - 1 === 1 ? 's' : ''} never count${attempts - 1 === 1 ? 's' : ''} as downtime. They stay visible as failed probes on the Overview chart.`
              : 'Every failed probe is confirmed at once and counts as downtime until a probe succeeds.'}
          </div>
        </BoardCard>
      </section>

      <section className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr))]">
        <BoardCard title="Endpoint" actions={editBtn}>
          <RowsTable rows={endpointRows(check).map((r) => ({
            label: r.label,
            mono: r.mono,
            value: r.label === 'Content match' && !check.http_content_match ? <Pill tone="w">None required</Pill> : r.value,
          }))} />
        </BoardCard>
        <BoardCard title="Schedule and confirmation" actions={editBtn}>
          <RowsTable rows={[
            { label: 'Normal interval', value: `${check.check_interval}s`, mono: true },
            { label: 'Request timeout', value: `${check.timeout}s`, mono: true },
            { label: 'Attempts to confirm down', value: attempts > 1 ? `${attempts}, ${gap}s apart` : '1 (no retry)', mono: true },
            { label: 'Interval while down', value: `${down}s`, mono: true },
            { label: 'Mark recovered', value: 'First successful check' },
            { label: 'Overlapping checks', value: 'Prevented' },
            { label: 'Level', value: LEVEL_TEXT[check.level ?? 1] || `L${check.level}` },
            ...(!check.enabled ? [{ label: 'State', value: <Pill tone="n">Paused</Pill> }] : []),
          ]} />
        </BoardCard>
        <BoardCard title="Ownership and objective" actions={<SvcButton on onClick={onEdit}>Complete</SvcButton>}>
          <RowsTable rows={[
            { label: 'Owner or team', value: check.owner_team || notSet('w') },
            { label: 'Runbook', value: check.runbook_url ? <RunbookLink url={check.runbook_url} /> : notSet('w') },
            { label: 'Business owner', value: check.business_owner || notSet('n') },
            { label: 'Criticality', value: check.criticality ? check.criticality[0].toUpperCase() + check.criticality.slice(1) : notSet('w', 'Not classified') },
            { label: 'SLA target', value: target },
            { label: 'Group', value: check.group_name || notSet('n', 'Unassigned') },
            { label: 'Depends on', value: check.parent_check_name || notSet('n', 'No dependency') },
          ]} />
        </BoardCard>
      </section>

      <section className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr))]">
        {check.check_type === 'http' && (
          <BoardCard title="Authentication and transport">
            <div className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-xs">
              <span className="text-muted">Credential</span><span>{check.credential_name || 'None'}</span>
              <span className="text-muted">Auth type</span><span>{check.credential_auth_type || NOT_APPLICABLE}</span>
              {isHttps(check)
                ? <><span className="text-muted">Ignore TLS errors</span><span>{check.http_ignore_tls_errors ? 'Yes, certificate not verified' : 'No'}</span></>
                : <><span className="text-muted">Transport</span><span>Plain HTTP (no certificate)</span><span className="text-muted">Allow insecure auth</span><span>{check.http_allow_insecure_auth ? 'Yes' : 'No'}</span></>}
            </div>
          </BoardCard>
        )}
        {cert && (
          <BoardCard title="Certificate" actions={<Pill tone={cert.rows.length > 0 ? 'g' : 'w'}>{cert.rows.length > 0 ? 'Tracked' : 'Not tracked'}</Pill>}>
            {cert.rows.length > 0 && <RowsTable rows={cert.rows.map((r) => ({ label: r.label, value: r.value }))} />}
            {cert.note && <div className="text-xs text-muted">{cert.note}</div>}
            {check.check_type === 'http' && onAddCertMonitor && <div><SvcButton onClick={onAddCertMonitor}>Add certificate monitor</SvcButton></div>}
          </BoardCard>
        )}
        <BoardCard title="Change history" actions={<span className={SUB}>{history.data === null ? 'Not available' : `${recent.length} change${recent.length === 1 ? '' : 's'} in 30 days`}</span>}>
          {history.isLoading ? <div className={SUB}>Loading…</div>
            : !latest || !latestField ? <div className={SUB}>No recorded changes.</div>
              : (
                <>
                  <div className="text-xs">
                    <span className={MONO}>{exactTime(latest.at)}</span>{' '}
                    <span><span className="font-semibold">{latest.actor || 'Someone'}</span> changed <span className={MONO}>{latestField}</span> · {relativeTime(latest.at)}</span>
                  </div>
                  <div className={cn(MONO, 'rounded-lg bg-surface2/60 px-3 py-2 text-xs')}>
                    <div className="break-all text-danger-fg">− {renderValue(latest.changes![latestField]?.old)}</div>
                    <div className="break-all text-success-fg">+ {renderValue(latest.changes![latestField]?.new)}</div>
                  </div>
                  {onOpenCalendar && (
                    <div className={SUB}>
                      Changes to the target and schedule are noted beside the uptime calendar, so availability before and after can be compared.{' '}
                      <button type="button" onClick={onOpenCalendar} className="font-semibold text-primary hover:underline">Open calendar</button>
                    </div>
                  )}
                </>
              )}
        </BoardCard>
      </section>

      {check.check_type === 'http' && steps.length > 0 && (
        <Card
          title="Authenticated journey"
          subtitle={`Cookie-preserving · ${(check.workflow_operator || 'all').toUpperCase()} rule · ${steps.length} step${steps.length === 1 ? '' : 's'}`}
          actions={check.credential_name ? (
            <span className="inline-flex items-center gap-1.5 rounded-full bg-success/10 px-2.5 py-1 text-2xs font-semibold text-success-fg">
              <LockKeyhole className="h-3 w-3" /> {check.credential_name} · {check.credential_auth_type}
            </span>
          ) : undefined}
        >
          <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
            {steps.map((step, index) => (
              <div key={`${step.name}-${index}`} className="rounded-lg border border-border bg-surface2/30 p-3">
                <div className="flex items-center gap-2">
                  <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-primary/15 text-2xs font-bold text-primary">{index + 1}</span>
                  <span className="truncate text-xs font-semibold">{step.name}</span>
                </div>
                <div className="mt-2 truncate font-mono text-2xs text-muted" title={step.url}>{step.method} {step.url}</div>
                <div className="mt-1 text-2xs text-muted">
                  Expect {step.expected_statuses || '200'}{step.content_match ? ' + content validation' : ''}
                </div>
              </div>
            ))}
          </div>
        </Card>
      )}

      <ConfigHistory checkId={check.id} />

      <Card
        title="Metadata"
        actions={<SvcButton onClick={onExport}>Export JSON</SvcButton>}
      >
        <InfoGrid rows={[
          { label: 'Description', value: check.description || NOT_SET, muted: !check.description },
          { label: 'Tags', value: check.tags.length ? check.tags.join(', ') : 'None', muted: !check.tags.length },
          { label: 'Check id', value: check.id, mono: true },
          { label: 'Created', value: exactTime(check.created_at) },
          { label: 'Updated', value: check.updated_at ? exactTime(check.updated_at) : 'Never', muted: !check.updated_at },
        ]} />
      </Card>
    </div>
  )
}

function renderValue(v: unknown): string {
  if (v == null || v === '') return '∅'
  if (typeof v === 'string') return v
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  try {
    return JSON.stringify(v)
  } catch {
    return String(v)
  }
}

const ACTION_TEXT: Record<string, string> = {
  create: 'Created', update: 'Changed', delete: 'Deleted', test: 'Manual test', pause: 'Paused', resume: 'Resumed',
  import: 'Imported', bulk: 'Bulk action', note: 'Incident note added',
  'service_check.create': 'Created', 'service_check.update': 'Changed', 'service_check.delete': 'Deleted',
  'service_check.test': 'Manual test', 'service_check.note': 'Incident note added', 'service_check.import': 'Imported',
  'service_check_maintenance.create': 'Maintenance scheduled', 'service_check_maintenance.end': 'Maintenance ended early',
  'service_check_maintenance.update': 'Maintenance window changed', 'service_check_maintenance.cancel': 'Maintenance cancelled',
  'monitoring.sites.update': 'Monitoring sites changed',
}

/** Audit action code → readable label ("service_check.bulk.pause" → "Bulk: pause"). */
function actionText(action: string): string {
  if (ACTION_TEXT[action]) return ACTION_TEXT[action]
  const bulk = action.match(/^service_check\.bulk\.(\w+)$/)
  if (bulk) return `Bulk action: ${bulk[1].replace(/_/g, ' ')}`
  const tail = action.split('.').pop() || action
  return ACTION_TEXT[tail] || action.replace(/[._]/g, ' ')
}

export function ConfigHistory({ checkId }: { checkId: string }) {
  const [limit, setLimit] = useState(10)
  const q = useQuery<{ data: ConfigHistoryEntry[]; meta?: { total?: number } } | null>({
    queryKey: ['service-check-history', checkId, limit],
    queryFn: () => withCapability('history', async () => (await api.get(`/service-checks/${checkId}/history`, { params: { skip: 0, limit } })).data),
    retry: false,
    staleTime: 30_000,
    placeholderData: (prev) => prev,
  })
  const rows = q.data?.data || []
  const total = q.data?.meta?.total ?? rows.length
  return (
    <Card title="Configuration history" subtitle="Who changed this monitor, and what changed" actions={<History className="h-4 w-4 text-muted" aria-hidden />}>
      {q.isLoading ? (
        <p className="text-xs text-muted">Loading history…</p>
      ) : q.isError ? (
        <p className="text-xs text-danger">Could not load configuration history. <button type="button" className="underline" onClick={() => q.refetch()}>Retry</button></p>
      ) : q.data === null ? (
        <p className="text-xs text-muted">Configuration history is not available on this appliance version.</p>
      ) : rows.length === 0 ? (
        <p className="text-xs text-muted">No recorded changes. Changes made after audit history was enabled appear here.</p>
      ) : (
        <ol className="space-y-3">
          {rows.map((h) => {
            const changes = h.changes ? Object.entries(h.changes) : []
            return (
              <li key={h.id} className="rounded-md border border-border bg-surface2/30 px-3 py-2">
                <div className="flex flex-wrap items-baseline justify-between gap-2 text-xs">
                  <span className="font-semibold">{actionText(h.action)}{h.actor ? ` by ${h.actor}` : ''}</span>
                  <span className="font-mono tabular-nums text-muted">{exactTime(h.at)} <span className="font-sans">({relativeTime(h.at)})</span></span>
                </div>
                {changes.length > 0 && (
                  <dl className="mt-1.5 space-y-1">
                    {changes.map(([field, diff]) => (
                      <div key={field} className="grid grid-cols-[140px_1fr] gap-2 text-xs">
                        <dt className="truncate font-mono text-muted" title={field}>{field}</dt>
                        <dd className="min-w-0 break-words">
                          <span className="font-mono text-danger line-through decoration-danger/50">{renderValue(diff?.old)}</span>
                          <span className="mx-1 text-muted">→</span>
                          <span className="font-mono text-success">{renderValue(diff?.new)}</span>
                        </dd>
                      </div>
                    ))}
                  </dl>
                )}
              </li>
            )
          })}
        </ol>
      )}
      {rows.length > 0 && total > rows.length && (
        <Button variant="outline" size="sm" className="mt-3 h-7" disabled={q.isFetching} onClick={() => setLimit((n) => n + 20)}>
          {q.isFetching ? 'Loading…' : `Show more (${total - rows.length} older)`}
        </Button>
      )}
    </Card>
  )
}
