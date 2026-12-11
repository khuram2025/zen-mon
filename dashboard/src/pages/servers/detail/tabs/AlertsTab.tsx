import { regionalDate } from '@/lib/regionalTime'
/** Alerts tab — this server's alerts, silences and host alert rules.
 *
 *  Alerts can be acknowledged, snoozed/muted and resolved; silences can be
 *  lifted; rules (global and server-specific) can be toggled, and
 *  server-specific ones created and deleted. */

import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle, BellOff, BellRing, Check, CheckCheck, Plus, Search, Settings2, ShieldAlert, Trash2,
} from 'lucide-react'
import { api } from '@/lib/api'
import { usePolicies } from '@/features/escalation/api'
import { PRIORITIES, PRIORITY_META, derivePriority, effectivePriority, policyForPriority } from '@/features/escalation/model'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import { Label } from '@/components/ui/Label'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/Select'
import { Skeleton } from '@/components/ui/Skeleton'
import { Switch } from '@/components/ui/Switch'
import { Table, TBody, Td, Th, THead, Tr } from '@/components/ui/Table'
import { toast } from '@/components/ui/Toast'
import { QueryError, TableStateRow } from '@/components/servers/tables'
import { ExcludeRuleDialog, useRuleExclusion } from '@/components/alerts/RuleExclusions'
import { ruleSwitch, type RuleExclusion } from '@/components/alerts/exclusionModel'
import { useCan } from '@/stores/auth'
import type { ServerItem } from '@/types/servers'
import { serverMetricLabel, serverRuleCondition, serverScopeLabel } from '@/components/forms/serverAlertRule'
import { groupsApi } from '@/pages/groups/api'
import { EmptyState, Panel, Pill, Segmented, StatTile, type Tone } from '../ui'
import { ServicePicker } from '@/components/forms/ServicePicker'
import { joinServiceTargets, serviceRuleLabel, splitServiceTargets } from '@/components/forms/servicePickerModel'

/* ── Types and labels ────────────────────────────────────────────── */

interface ServerAlert {
  id: string
  server_id: string | null
  severity: string
  status: string
  message: string
  triggered_at: string
  acknowledged_at: string | null
  resolved_at: string | null
}

export interface HostRule {
  id: string
  name: string
  enabled: boolean
  metric: string
  operator: string
  threshold: number | null
  severity: string
  min_duration: number
  /** Seconds the cleared condition must hold before the alert resolves; null = default (300 s). */
  clear_duration?: number | null
  /** Explicit clear level; null = automatic (see auto_reset_threshold). */
  reset_threshold?: number | null
  /** The automatic clear level the evaluator uses when reset_threshold is null. */
  auto_reset_threshold?: number | null
  recovery_alert?: boolean
  server_id: string | null
  /** Shared rules: only servers carrying this tag (null = any). */
  scope_tag?: string | null
  /** Shared rules: only members of this device group, subgroups and dynamic membership included (null = any). */
  group_id?: string | null
  target: string | null
  /** Global rules only: who disabled it for this server and when (null = runs here). */
  excluded?: RuleExclusion | null
  /** The rule's effect on this server: enabled and not excluded here. */
  active?: boolean
}

/** Default clear hold the evaluator applies when a rule leaves clear_duration empty. */
const DEFAULT_CLEAR_SECONDS = 300

/** Pre-fills the new-rule dialog, e.g. from a service or process row. */
export type HostRulePrefill = {
  metric?: string
  target?: string
  name?: string
  severity?: string
}

interface Silence { id: string; dedupe: string; until: string | null; forever: boolean }

export const HOST_METRICS = [
  { value: 'host_cpu_pct', label: 'CPU usage', kind: 'pct' },
  { value: 'host_memory_pct', label: 'Memory usage', kind: 'pct' },
  { value: 'host_filesystem_pct', label: 'Filesystem usage', kind: 'pct' },
  { value: 'host_disk_util_pct', label: 'Disk I/O utilization', kind: 'pct' },
  { value: 'host_service_down', label: 'Service stopped', kind: 'svc' },
  { value: 'host_process_down', label: 'Process not running', kind: 'proc' },
  { value: 'host_agent_offline', label: 'Agent offline', kind: 'flag' },
  { value: 'host_restart', label: 'Server restart / unexpected shutdown', kind: 'event' },
  { value: 'host_shutdown', label: 'Server shutdown requested / reported', kind: 'event' },
] as const

/** Heartbeat silence before an availability rule counts a server as gone (server_availability.DOWN_AFTER_S). */
const DEFAULT_SILENCE_MINUTES = 3

const OP_SYMBOL: Record<string, string> = {
  gt: '>', gte: '≥', lt: '<', lte: '≤', eq: '=', neq: '≠',
  '>': '>', '>=': '≥', '<': '<', '<=': '≤', '==': '=', '!=': '≠',
}

export function metricLabel(metric: string): string {
  return HOST_METRICS.find((m) => m.value === metric)?.label || serverMetricLabel(metric)
}

export function ruleCondition(r: HostRule): string {
  // A combined rule (several conditions): its conditions in words.
  if ((r as any).condition_tree) return serverRuleCondition(r as any)
  const m = HOST_METRICS.find((x) => x.value === r.metric)
  if (m?.kind === 'svc') return serviceRuleLabel(r.target)
  if (m?.kind === 'proc') return `Process ${r.target || '?'} not running`
  if (m?.kind === 'event') return metricLabel(r.metric)
  if (m?.kind === 'flag') return 'Agent silent (heartbeat late)'
  // Depth metrics (swap, disk latency, NIC errors, clock offset, days until full, automatic services) and any
  // metric this editor does not list: the shared words, with the metric's own unit (never a stray "%").
  if (!m || r.metric !== 'host_cpu_pct' && r.metric !== 'host_memory_pct' && r.metric !== 'host_filesystem_pct' && r.metric !== 'host_disk_util_pct') {
    return serverRuleCondition(r as any)
  }
  return `${metricLabel(r.metric)} ${OP_SYMBOL[r.operator] || r.operator} ${r.threshold}%`
}

function sevTone(sev: string): Tone {
  return sev === 'critical' ? 'danger' : sev === 'warning' ? 'warning' : 'info'
}

function SevPill({ sev }: { sev: string }) {
  const label = sev ? sev.charAt(0).toUpperCase() + sev.slice(1) : 'Info'
  return <Pill tone={sevTone(sev)}>{label}</Pill>
}

function StatePill({ status }: { status: string }) {
  if (status === 'active') return <Pill tone="danger" pulse>Active</Pill>
  if (status === 'acknowledged') return <Pill tone="muted">Acknowledged</Pill>
  return <Pill tone="success">Resolved</Pill>
}

function fmtDuration(seconds: number): string {
  if (!seconds) return 'immediately'
  if (seconds < 60) return `for ${seconds}s`
  const m = Math.round(seconds / 60)
  return m >= 60 && m % 60 === 0 ? `for ${m / 60}h` : `for ${m} min`
}

/** The automatic clear level: 2 points on the healthy side of the trigger. */
function autoReset(operator: string, threshold: number): number | null {
  if (!Number.isFinite(threshold)) return null
  if ((operator === 'gt' || operator === 'gte') && threshold - 2 >= 0) return threshold - 2
  if ((operator === 'lt' || operator === 'lte') && threshold + 2 <= 100) return threshold + 2
  return null
}

/** "clears below 88% for 5 min" — when an open alert resolves. */
export function ruleClearing(
  r: Pick<HostRule, 'operator' | 'threshold' | 'reset_threshold' | 'auto_reset_threshold' | 'clear_duration'>,
): string {
  const level = r.reset_threshold ?? r.auto_reset_threshold ?? autoReset(r.operator, Number(r.threshold))
  const below = r.operator === 'gt' || r.operator === 'gte' || r.operator === '>' || r.operator === '>='
  const hold = r.clear_duration ?? DEFAULT_CLEAR_SECONDS
  const where = level != null ? `clears ${below ? 'below' : 'above'} ${level}%` : 'clears'
  return hold ? `${where} ${fmtDuration(hold)}` : `${where} at once`
}

type StatusFilter = 'active' | 'acknowledged' | 'resolved' | 'all'

const SNOOZE_OPTIONS = [
  { value: '60', label: '1 hour' },
  { value: '240', label: '4 hours' },
  { value: '1440', label: '24 hours' },
  { value: 'forever', label: 'Mute forever' },
] as const

/* ── Tab ─────────────────────────────────────────────────────────── */

export function AlertsTab({ server }: { server: ServerItem }) {
  const serverId = server.id
  const serverStatus = server.status
  const statusReasons = server.status_reasons ?? []
  const qc = useQueryClient()
  const [status, setStatus] = useState<StatusFilter>('active')
  const [search, setSearch] = useState('')
  const [createOpen, setCreateOpen] = useState(false)
  const [deleting, setDeleting] = useState<HostRule | null>(null)
  // A global rule being turned off for this server only (never for every server).
  const [excluding, setExcluding] = useState<HostRule | null>(null)
  const can = useCan()
  const canManage = can('alerts.manage')

  const alertsQ = useQuery<{ data: ServerAlert[]; meta: { total: number } }>({
    queryKey: ['servers', serverId, 'alerts', status],
    queryFn: async () => (await api.get('/alerts', {
      params: { server_id: serverId, limit: 100, ...(status !== 'all' ? { status } : {}) },
    })).data,
    refetchInterval: 15_000,
    placeholderData: (prev) => prev,
  })
  const alerts = alertsQ.data?.data || []

  // Open = active + acknowledged, for the tiles and counts whatever the filter.
  const { data: openAlertsResp } = useQuery<{ data: ServerAlert[]; meta: { total: number } }>({
    queryKey: ['servers', serverId, 'alerts', 'open'],
    queryFn: async () => {
      const [active, acknowledged] = await Promise.all([
        api.get('/alerts', { params: { server_id: serverId, status: 'active', limit: 100 } }),
        api.get('/alerts', { params: { server_id: serverId, status: 'acknowledged', limit: 100 } }),
      ])
      const data = [...active.data.data, ...acknowledged.data.data]
      return { data, meta: { total: active.data.meta.total + acknowledged.data.meta.total } }
    },
    refetchInterval: 15_000,
  })
  const openAlerts = openAlertsResp?.data || []

  const rulesQ = useQuery<{ items: HostRule[] }>({
    queryKey: ['servers', serverId, 'host-rules'],
    queryFn: async () => (await api.get('/host-alert-rules', { params: { server_id: serverId } })).data,
  })
  const rules = rulesQ.data?.items || []
  // Names for shared rules scoped to a device group (the API lists only the ones that cover this server).
  const hasGroupScoped = rules.some((r) => !r.server_id && r.group_id)
  const { data: groupList } = useQuery({ queryKey: ['groups-tree'], queryFn: groupsApi.list, enabled: hasGroupScoped, retry: false, staleTime: 60_000 })
  const sharedScope = (r: HostRule) =>
    serverScopeLabel({ scope_tag: r.scope_tag, group_id: r.group_id }, { group: (groupList || []).find((g) => g.id === r.group_id)?.name })

  const { data: silencesResp } = useQuery<{ items: Silence[] }>({
    queryKey: ['servers', serverId, 'silences'],
    queryFn: async () => (await api.get('/alerts/silences', { params: { server_id: serverId } })).data,
    refetchInterval: 30_000,
  })
  const silences = silencesResp?.items || []

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['servers', serverId, 'alerts'] })
    qc.invalidateQueries({ queryKey: ['servers', serverId, 'host-rules'] })
    qc.invalidateQueries({ queryKey: ['servers', serverId, 'silences'] })
  }

  const ack = useMutation({
    mutationFn: async (id: string) => (await api.post(`/alerts/${id}/acknowledge`)).data,
    onSuccess: () => { invalidate(); toast.success('Alert acknowledged') },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })
  const resolve = useMutation({
    mutationFn: async (id: string) => (await api.post(`/alerts/${id}/resolve`)).data,
    onSuccess: () => { invalidate(); toast.success('Alert resolved') },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })
  const { exclude, include } = useRuleExclusion('server', serverId, invalidate)
  const toggleRule = useMutation({
    mutationFn: async (id: string) => (await api.post(`/host-alert-rules/${id}/toggle`)).data,
    onSuccess: () => { invalidate(); toast.success('Rule updated') },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })
  const delRule = useMutation({
    mutationFn: async (id: string) => (await api.delete(`/host-alert-rules/${id}`)).data,
    onSuccess: () => { invalidate(); setDeleting(null); toast.success('Rule deleted') },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })
  const snooze = useMutation({
    mutationFn: async ({ id, minutes }: { id: string; minutes: number | null }) =>
      (await api.post(`/alerts/${id}/snooze`, { minutes })).data,
    onSuccess: (_d, v) => { invalidate(); toast.success(v.minutes ? 'Alert snoozed' : 'Alert muted') },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })
  const removeSilence = useMutation({
    mutationFn: async (id: string) => (await api.delete(`/alerts/silences/${id}`)).data,
    onSuccess: () => { invalidate(); toast.success('Silence removed') },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })

  const counts = {
    open: openAlerts.length,
    active: openAlerts.filter((a) => a.status === 'active').length,
    acknowledged: openAlerts.filter((a) => a.status === 'acknowledged').length,
    critical: openAlerts.filter((a) => a.severity === 'critical').length,
    warning: openAlerts.filter((a) => a.severity === 'warning').length,
  }
  // Active here: enabled, and (for a global rule) not disabled for this server.
  const isActive = (r: HostRule) => r.active ?? (r.enabled && !r.excluded)
  const rulesEnabled = rules.filter(isActive).length
  const serverRules = rules.filter((r) => r.server_id).length

  const unhealthy = serverStatus === 'warning' || serverStatus === 'critical'
  const healthOnlyReasons = statusReasons.length > 0 && unhealthy && openAlerts.length === 0

  const shown = useMemo(() => {
    const q = search.trim().toLowerCase()
    const rows = q ? alerts.filter((a) => a.message.toLowerCase().includes(q) || a.severity.includes(q)) : alerts
    // Critical first within the open states; otherwise newest first.
    const rank = (s: string) => (s === 'critical' ? 0 : s === 'warning' ? 1 : 2)
    return [...rows].sort((a, b) =>
      (a.status === 'resolved' || b.status === 'resolved' ? 0 : rank(a.severity) - rank(b.severity))
      || Date.parse(b.triggered_at) - Date.parse(a.triggered_at))
  }, [alerts, search])

  const silenceLabel = (s: Silence) => {
    const rid = s.dedupe.startsWith('rule:') ? s.dedupe.slice(5) : null
    if (rid) return rules.find((r) => r.id === rid)?.name || 'Alert rule'
    if (s.dedupe === 'agent_offline') return 'Agent offline'
    if (s.dedupe.startsWith('health:')) return 'Health threshold'
    return s.dedupe
  }

  const statusItems = [
    { key: 'active' as const, label: 'Active', count: counts.active, tone: 'danger' as const },
    { key: 'acknowledged' as const, label: 'Acknowledged', count: counts.acknowledged, tone: 'muted' as const },
    { key: 'resolved' as const, label: 'Resolved' },
    { key: 'all' as const, label: 'All' },
  ]

  return (
    <div className="space-y-4">
      {/* Summary */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile
          icon={BellRing}
          label="Active"
          value={counts.active}
          tone={counts.active > 0 ? 'danger' : 'default'}
          sub={counts.open ? `${counts.open} open · ${counts.warning} warning` : 'nothing firing'}
          onClick={() => setStatus('active')}
          active={status === 'active'}
        />
        <StatTile
          icon={ShieldAlert}
          label="Critical"
          value={counts.critical}
          tone={counts.critical > 0 ? 'danger' : 'default'}
          sub="open, active or acknowledged"
        />
        <StatTile
          icon={CheckCheck}
          label="Acknowledged"
          value={counts.acknowledged}
          tone={counts.acknowledged > 0 ? 'warning' : 'default'}
          sub={silences.length ? `${silences.length} snoozed or muted` : 'still open until resolved'}
          onClick={() => setStatus('acknowledged')}
          active={status === 'acknowledged'}
        />
        <StatTile
          icon={Settings2}
          label="Rules enabled"
          value={rulesQ.isLoading ? '—' : <>{rulesEnabled}<span className="text-sm font-medium text-muted">/{rules.length}</span></>}
          sub={`${serverRules} server-specific · ${rules.length - serverRules} global`}
          onClick={() => document.getElementById('alert-rules')?.scrollIntoView({ behavior: 'smooth' })}
        />
      </div>

      {/* Health context */}
      {unhealthy && statusReasons.length > 0 && (
        <div
          className={cn(
            'rounded-xl border p-4',
            serverStatus === 'critical' ? 'border-danger/30 bg-danger/5' : 'border-warning/30 bg-warning/5',
          )}
        >
          <div className="mb-1 flex items-center gap-2 text-sm font-semibold text-text">
            <AlertTriangle className={cn('h-4 w-4', serverStatus === 'critical' ? 'text-danger' : 'text-warning')} />
            Server health: {serverStatus}
          </div>
          <p className="mb-2 text-xs text-muted">
            Health status comes from live telemetry (CPU, memory, disk, services). It stays {serverStatus} until
            the underlying issue is fixed — acknowledging alerts does not clear health status.
            {healthOnlyReasons && ' No alert rows exist yet for these conditions — they will appear after the next health evaluation.'}
          </p>
          <div className="flex flex-wrap gap-1.5">
            {statusReasons.map((r) => (
              <Pill key={r} tone={serverStatus === 'critical' ? 'danger' : 'warning'}>{r}</Pill>
            ))}
          </div>
        </div>
      )}

      {/* Alerts */}
      <Panel
        icon={BellRing}
        title="Alerts"
        subtitle={`${counts.active} active · ${counts.acknowledged} acknowledged · ${counts.critical} critical · ${counts.warning} warning`}
        flush
        actions={<Segmented size="sm" items={statusItems} value={status} onChange={setStatus} />}
      >
        {alerts.length > 5 && (
          <div className="border-b border-border/60 px-4 py-2.5">
            <div className="relative w-full sm:w-64">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
              <Input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter alerts…"
                className="h-8 pl-8 text-sm"
              />
            </div>
          </div>
        )}
        <Table className="text-sm">
          <THead className="bg-surface2/40">
            <Tr className="hover:bg-transparent">
              <Th className="h-9 w-[110px] pl-4">Severity</Th>
              <Th className="h-9">Alert</Th>
              <Th className="h-9 w-[130px]">State</Th>
              <Th className="h-9 w-[120px]">Triggered</Th>
              <Th className="h-9 w-[250px] pr-4 text-right">Actions</Th>
            </Tr>
          </THead>
          <TBody>
            {alertsQ.isError ? (
              <TableStateRow colSpan={5}><QueryError error={alertsQ.error} onRetry={() => alertsQ.refetch()} /></TableStateRow>
            ) : alertsQ.isLoading ? (
              <TableStateRow colSpan={5}><div className="py-6"><Skeleton className="h-16 w-full" /></div></TableStateRow>
            ) : shown.length === 0 ? (
              <TableStateRow colSpan={5}>
                <EmptyState
                  compact
                  icon={Check}
                  title={search ? 'No alerts match the filter' : `No ${status === 'all' ? '' : `${status} `}alerts`}
                  hint={
                    search ? undefined
                      : status === 'active' && counts.acknowledged > 0 ? (
                        <>
                          {counts.acknowledged} acknowledged alert{counts.acknowledged === 1 ? '' : 's'} still open —{' '}
                          <button type="button" className="font-medium text-primary hover:underline" onClick={() => setStatus('acknowledged')}>
                            show acknowledged
                          </button>
                        </>
                      ) : status === 'active' ? (
                        <>
                          This server is quiet.{' '}
                          <button type="button" className="font-medium text-primary hover:underline" onClick={() => setStatus('all')}>
                            Show resolved history
                          </button>
                        </>
                      ) : undefined
                  }
                />
              </TableStateRow>
            ) : shown.map((a) => (
              <Tr key={a.id} className="border-border/60 hover:bg-surface2/40">
                <Td className="py-2 pl-4"><SevPill sev={a.severity} /></Td>
                <Td className="max-w-0 py-2">
                  <div className="truncate font-medium text-text" title={a.message}>{a.message}</div>
                  {(a.acknowledged_at || a.resolved_at) && (
                    <div className="truncate text-xs text-muted">
                      {a.resolved_at
                        ? `Resolved ${relativeTime(a.resolved_at)}`
                        : `Acknowledged ${relativeTime(a.acknowledged_at)}`}
                    </div>
                  )}
                </Td>
                <Td className="py-2"><StatePill status={a.status} /></Td>
                <Td className="whitespace-nowrap py-2 text-xs tabular-nums text-muted" title={regionalDate(new Date(a.triggered_at), 'datetime')}>
                  {relativeTime(a.triggered_at)}
                </Td>
                <Td className="py-2 pr-4">
                  <div className="flex items-center justify-end gap-1.5">
                    {a.status === 'active' && (
                      <Button
                        size="sm" variant="outline" className="h-7 px-2.5"
                        disabled={ack.isPending && ack.variables === a.id}
                        onClick={() => ack.mutate(a.id)}
                      >
                        Ack
                      </Button>
                    )}
                    {a.status !== 'resolved' && a.server_id && (
                      <Select value="" onValueChange={(v) => snooze.mutate({ id: a.id, minutes: v === 'forever' ? null : Number(v) })}>
                        <SelectTrigger className="h-7 w-[96px] px-2.5 text-xs" aria-label="Snooze or mute">
                          <SelectValue placeholder={<span className="inline-flex items-center gap-1"><BellOff className="h-3 w-3" /> Snooze</span>} />
                        </SelectTrigger>
                        <SelectContent align="end">
                          {SNOOZE_OPTIONS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
                        </SelectContent>
                      </Select>
                    )}
                    {a.status !== 'resolved' && (
                      <Button
                        size="sm" variant="outline" className="h-7 px-2.5"
                        disabled={resolve.isPending && resolve.variables === a.id}
                        onClick={() => resolve.mutate(a.id)}
                      >
                        Resolve
                      </Button>
                    )}
                    {a.status === 'resolved' && <span className="text-xs text-muted">—</span>}
                  </div>
                </Td>
              </Tr>
            ))}
          </TBody>
        </Table>
        {(alertsQ.data?.meta?.total ?? 0) > alerts.length && (
          <div className="border-t border-border/60 px-4 py-2 text-xs text-muted">
            Showing the latest {alerts.length} of {alertsQ.data?.meta.total.toLocaleString()} alerts.
          </div>
        )}
      </Panel>

      {/* Snoozed / muted conditions */}
      {silences.length > 0 && (
        <Panel icon={BellOff} title="Snoozed & muted" subtitle={`${silences.length} condition${silences.length === 1 ? '' : 's'}`} flush>
          <ul className="divide-y divide-border/60">
            {silences.map((s) => (
              <li key={s.id} className="flex items-center gap-3 px-4 py-2 text-sm hover:bg-surface2/40">
                <Pill tone="muted">{s.forever ? 'Muted' : 'Snoozed'}</Pill>
                <span className="min-w-0 truncate font-medium" title={s.dedupe}>{silenceLabel(s)}</span>
                <span className="shrink-0 text-xs text-muted" title={s.until ? regionalDate(new Date(s.until), 'datetime') : undefined}>
                  {s.forever ? 'until removed' : `until ${s.until ? regionalDate(new Date(s.until), 'datetime') : ''}`}
                </span>
                <Button
                  size="sm" variant="ghost" className="ml-auto h-7 px-2.5 text-xs"
                  disabled={removeSilence.isPending && removeSilence.variables === s.id}
                  onClick={() => removeSilence.mutate(s.id)}
                >
                  Remove
                </Button>
              </li>
            ))}
          </ul>
        </Panel>
      )}

      {/* Alert rules */}
      <Panel
        id="alert-rules"
        icon={Settings2}
        title="Alert rules"
        subtitle={`Global and server-specific · ${rulesEnabled} of ${rules.length} active on this server`}
        flush
        actions={(
          <Button size="sm" onClick={() => setCreateOpen(true)}>
            <Plus className="h-3.5 w-3.5" /> New rule
          </Button>
        )}
      >
        <Table className="text-sm">
          <THead className="bg-surface2/40">
            <Tr className="hover:bg-transparent">
              <Th className="h-9 w-16 pl-4">On</Th>
              <Th className="h-9">Name</Th>
              <Th className="h-9">Condition</Th>
              <Th className="h-9 w-[110px]">Severity</Th>
              <Th className="h-9 w-[120px]">Scope</Th>
              <Th className="h-9 w-[90px] pr-4 text-right">Actions</Th>
            </Tr>
          </THead>
          <TBody>
            {rulesQ.isError ? (
              <TableStateRow colSpan={6}><QueryError error={rulesQ.error} onRetry={() => rulesQ.refetch()} /></TableStateRow>
            ) : rulesQ.isLoading ? (
              <TableStateRow colSpan={6}><div className="py-6"><Skeleton className="h-16 w-full" /></div></TableStateRow>
            ) : rules.length === 0 ? (
              <TableStateRow colSpan={6}>
                <EmptyState
                  compact
                  icon={Settings2}
                  title="No host alert rules"
                  hint="Rules alert on CPU, memory, filesystem or disk thresholds, or on a stopped service or process."
                  action={(
                    <Button size="sm" variant="outline" onClick={() => setCreateOpen(true)}>
                      <Plus className="h-3.5 w-3.5" /> New rule
                    </Button>
                  )}
                />
              </TableStateRow>
            ) : rules.map((r) => {
              // A global rule switches on/off for this server only; a server-specific rule toggles itself.
              const sw = ruleSwitch({ name: r.name, enabled: r.enabled, shared: !r.server_id, excluded: r.excluded ?? null },
                'server', canManage)
              const busy = (toggleRule.isPending && toggleRule.variables === r.id)
                || (exclude.isPending && exclude.variables?.ruleId === r.id)
                || (include.isPending && include.variables === r.id)
              return (
              <Tr key={r.id} className={cn('border-border/60 hover:bg-surface2/40', !isActive(r) && 'opacity-60')}>
                <Td className="py-2 pl-4">
                  <Switch
                    checked={sw.checked}
                    disabled={sw.disabled || busy}
                    onCheckedChange={() => {
                      if (sw.action === 'exclude') setExcluding(r)
                      else if (sw.action === 'include') include.mutate(r.id)
                      else if (sw.action === 'toggle') toggleRule.mutate(r.id)
                    }}
                    aria-label={sw.label}
                    title={sw.label}
                  />
                </Td>
                <Td className="max-w-[240px] truncate py-2 font-medium" title={r.name}>{r.name}</Td>
                <Td className="py-2">
                  <div className="truncate text-text2" title={ruleCondition(r)}>{ruleCondition(r)}</div>
                  {HOST_METRICS.find((m) => m.value === r.metric)?.kind === 'pct' && !(r as any).condition_tree && (
                    <div className="text-xs text-muted">
                      {fmtDuration(r.min_duration)} · {ruleClearing(r)}{r.recovery_alert ? ' · recovery notice' : ''}
                    </div>
                  )}
                </Td>
                <Td className="py-2"><SevPill sev={r.severity} /></Td>
                <Td className="py-2 text-xs text-muted">
                  {r.server_id ? 'This server' : sharedScope(r)}
                  {sw.note && <div className={cn('mt-0.5 max-w-[16rem] text-2xs', r.excluded ? 'text-warning' : 'text-muted')}>{sw.note}</div>}
                </Td>
                <Td className="py-2 pr-4 text-right">
                  {r.server_id ? (
                    <Button
                      size="sm" variant="ghost" className="h-7 w-7 p-0 text-muted hover:text-danger"
                      aria-label={`Delete ${r.name}`} title="Delete rule"
                      onClick={() => setDeleting(r)}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  ) : (
                    <span className="text-xs text-muted" title="Global rules are edited in Alert Rules; the switch turns one off for this server only">global</span>
                  )}
                </Td>
              </Tr>
              )
            })}
          </TBody>
        </Table>
      </Panel>

      <CreateHostRuleDialog
        serverId={serverId}
        open={createOpen}
        onOpenChange={setCreateOpen}
        onCreated={invalidate}
      />

      <ExcludeRuleDialog
        open={!!excluding}
        onOpenChange={(o) => { if (!o) setExcluding(null) }}
        rule={excluding ? { name: excluding.name, scope: { label: sharedScope(excluding) } } : null}
        kind="server"
        assetName={server.display_name || server.hostname}
        loading={exclude.isPending}
        onConfirm={(reason) => {
          if (excluding) exclude.mutate({ ruleId: excluding.id, reason }, { onSuccess: () => setExcluding(null) })
        }}
      />

      <ConfirmDialog
        open={!!deleting}
        onOpenChange={(o) => { if (!o) setDeleting(null) }}
        title="Delete alert rule?"
        description={deleting ? <>“{deleting.name}” ({ruleCondition(deleting)}) will stop alerting on this server.</> : undefined}
        confirmText="Delete rule"
        destructive
        loading={delRule.isPending}
        onConfirm={() => { if (deleting) delRule.mutate(deleting.id) }}
      />
    </div>
  )
}

/* ── New rule dialog ─────────────────────────────────────────────── */

/** Exported so other tabs (services, processes) can open it pre-filled. */
export function CreateHostRuleDialog({
  serverId, open, onOpenChange, onCreated, initial,
}: {
  serverId: string
  open: boolean
  onOpenChange: (v: boolean) => void
  onCreated: () => void
  initial?: HostRulePrefill
}) {
  const [name, setName] = useState('')
  const [metric, setMetric] = useState<string>('host_cpu_pct')
  const [operator, setOperator] = useState('gt')
  const [threshold, setThreshold] = useState('90')
  const [severity, setSeverity] = useState('warning')
  const [minutes, setMinutes] = useState('5')
  const [clearMinutes, setClearMinutes] = useState('')
  const [resetLevel, setResetLevel] = useState('')
  const [recovery, setRecovery] = useState(true)
  const [target, setTarget] = useState('')
  const [allServers, setAllServers] = useState(false)
  const [channels, setChannels] = useState<string[]>([])
  // 'auto' = derived from severity; 'default' = the priority's default escalation policy.
  const [priority, setPriority] = useState('auto')
  const [policyId, setPolicyId] = useState('default')
  const policies = usePolicies(open)

  const kind = HOST_METRICS.find((m) => m.value === metric)?.kind || 'pct'

  const reset = () => {
    setName(''); setMetric('host_cpu_pct'); setOperator('gt'); setThreshold('90')
    setSeverity('warning'); setMinutes('5'); setTarget(''); setAllServers(false); setChannels([])
    setClearMinutes(''); setResetLevel(''); setRecovery(true); setPriority('auto'); setPolicyId('default')
  }

  // Apply the prefill (e.g. from a service row) each time the dialog opens.
  useEffect(() => {
    if (!open) return
    reset()
    if (initial) {
      setName(initial.name || '')
      setMetric(initial.metric || 'host_cpu_pct')
      setTarget(initial.target || '')
      setSeverity(initial.severity || 'warning')
    }
  }, [open, initial])

  const { data: chResp } = useQuery<{ data: { id: string; name: string; type: string }[] }>({
    queryKey: ['notification-channels'],
    queryFn: async () => (await api.get('/settings/channels')).data,
    enabled: open,
  })
  const allChannels = chResp?.data || []

  const create = useMutation({
    mutationFn: async () => {
      if (kind === 'svc' && !splitServiceTargets(target).length) throw new Error('Choose at least one service')
      if (kind === 'proc' && !target.trim()) throw new Error('Process name is required')
      return (await api.post('/host-alert-rules', {
        name: name || `${metricLabel(metric)} alert`,
        metric, operator,
        threshold: kind === 'pct' ? Number(threshold) : 0,
        severity,
        // flag: heartbeat silence before it fires; 0 = the 3-minute default.
        min_duration: kind === 'pct' || kind === 'flag' ? Math.round(Number(minutes || 0) * 60) : 0,
        // Empty = the evaluator defaults: clear after 5 minutes, 2 points on the healthy side.
        // event: how long the restart/shutdown alert stays open after the last event (empty = 15 min).
        clear_duration: (kind === 'pct' || kind === 'event') && clearMinutes.trim() !== '' ? Math.round(Number(clearMinutes) * 60) : null,
        reset_threshold: kind === 'pct' && resetLevel.trim() !== '' ? Number(resetLevel) : null,
        recovery_alert: kind === 'event' ? false : recovery,
        target: kind === 'svc' ? joinServiceTargets(splitServiceTargets(target)) : kind === 'proc' ? target.trim() : null,
        server_id: allServers ? null : serverId,
        notify_channels: channels,
        priority: priority === 'auto' ? null : priority,
        escalation_policy_id: policyId === 'default' ? null : policyId,
      })).data
    },
    onSuccess: () => { toast.success('Alert rule created'); onCreated(); onOpenChange(false); reset() },
    onError: (e) => toast.error(apiErrorMessage(e)),
  })

  const toggleChannel = (id: string) =>
    setChannels((c) => (c.includes(id) ? c.filter((x) => x !== id) : [...c, id]))

  const autoLevel = autoReset(operator, Number(threshold))
  const preview = kind === 'svc'
    ? (splitServiceTargets(target).length ? serviceRuleLabel(target) : 'Service … stopped')
    : kind === 'proc'
      ? `Process ${target.trim() || '…'} not running`
      : kind === 'event' ? metricLabel(metric) : kind === 'flag'
        ? `the agent is silent for ${fmtDuration(Math.round(Number(minutes || DEFAULT_SILENCE_MINUTES) * 60))}`
        : `${metricLabel(metric)} ${OP_SYMBOL[operator]} ${threshold || '…'}% ${fmtDuration(Math.round(Number(minutes || 0) * 60))}`
  const clearPreview = kind === 'pct'
    ? ruleClearing({
        operator, threshold: Number(threshold),
        reset_threshold: resetLevel.trim() !== '' ? Number(resetLevel) : null,
        auto_reset_threshold: autoLevel,
        clear_duration: clearMinutes.trim() !== '' ? Math.round(Number(clearMinutes) * 60) : null,
      })
    : ''

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader><DialogTitle>New alert rule</DialogTitle></DialogHeader>
        <form
          className="space-y-3"
          onSubmit={(e) => { e.preventDefault(); create.mutate() }}
        >
          <div className="space-y-1.5">
            <Label>Name</Label>
            <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={`e.g. ${metricLabel(metric)} alert`} />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label>Metric</Label>
              <Select value={metric} onValueChange={(v) => {
                setMetric(v)
                if (v === 'host_filesystem_pct') setThreshold('85')
                if (v === 'host_agent_offline') setMinutes('')
              }}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  {HOST_METRICS.map((m) => <SelectItem key={m.value} value={m.value}>{m.label}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label>Severity</Label>
              <Select value={severity} onValueChange={setSeverity}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="info">Info</SelectItem>
                  <SelectItem value="warning">Warning</SelectItem>
                  <SelectItem value="critical">Critical</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label>Priority</Label>
              <Select value={priority} onValueChange={setPriority}>
                <SelectTrigger aria-label="Incident priority"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="auto">Auto from severity ({derivePriority(severity)})</SelectItem>
                  {PRIORITIES.map((p) => <SelectItem key={p} value={p}>{PRIORITY_META[p].label}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label>Escalation</Label>
              <Select value={policyId} onValueChange={setPolicyId}>
                <SelectTrigger aria-label="Escalation policy"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="default">
                    {(() => {
                      const eff = effectivePriority(priority === 'auto' ? null : priority, severity)
                      const d = policyForPriority(policies.data ?? [], eff)
                      return d ? `${eff} default (${d.name})` : `${eff} default (none set)`
                    })()}
                  </SelectItem>
                  {(policies.data ?? []).map((p) => <SelectItem key={p.id} value={p.id}>{p.name}{p.enabled ? '' : ' (disabled)'}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
          </div>

          {kind === 'pct' ? (
            <div className="grid grid-cols-3 gap-3">
              <div className="space-y-1.5">
                <Label>Condition</Label>
                <Select value={operator} onValueChange={setOperator}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="gt">Above (&gt;)</SelectItem>
                    <SelectItem value="gte">At least (≥)</SelectItem>
                    <SelectItem value="lt">Below (&lt;)</SelectItem>
                    <SelectItem value="lte">At most (≤)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label>Threshold %</Label>
                <Input type="number" min={0} max={100} value={threshold} onChange={(e) => setThreshold(e.target.value)} />
              </div>
              <div className="space-y-1.5">
                <Label>For (min)</Label>
                <Input type="number" min={0} value={minutes} onChange={(e) => setMinutes(e.target.value)} />
              </div>
              <div className="space-y-1.5">
                <Label>Clear level %</Label>
                <Input
                  type="number" min={0} max={100} step="any" value={resetLevel}
                  onChange={(e) => setResetLevel(e.target.value)}
                  placeholder={autoLevel != null ? `auto (${autoLevel}%)` : 'same as threshold'}
                />
              </div>
              <div className="space-y-1.5">
                <Label>Clear after (min)</Label>
                <Input
                  type="number" min={0} value={clearMinutes}
                  onChange={(e) => setClearMinutes(e.target.value)}
                  placeholder={String(DEFAULT_CLEAR_SECONDS / 60)}
                />
              </div>
              <label className="flex cursor-pointer items-end gap-2 pb-2">
                <Switch checked={recovery} onCheckedChange={setRecovery} />
                <span className="text-sm">Recovery notice</span>
              </label>
            </div>
          ) : kind === 'event' ? (
            <div className="space-y-1.5">
              <Label>Auto-clear after (min)</Label>
              <Input
                type="number" min={0} className="w-32" value={clearMinutes}
                onChange={(e) => setClearMinutes(e.target.value)}
                placeholder="15 (default)"
              />
              <p className="text-xs text-muted">
                Notifies when the agent reports a new OS boot, restart request or shutdown, with the time it happened.
                The alert closes on its own once this long passes without another one; a further restart in the
                meantime updates the same alert. You can also resolve it by hand. Historical backfill does not page.
                A shutdown notification may arrive after the next boot.
              </p>
            </div>
          ) : kind === 'flag' ? (
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label>Agent silent for (min)</Label>
                <Input
                  type="number" min={2} value={minutes}
                  onChange={(e) => setMinutes(e.target.value)}
                  placeholder={`${DEFAULT_SILENCE_MINUTES} (default)`}
                />
              </div>
              <label className="flex cursor-pointer items-end gap-2 pb-2">
                <Switch checked={recovery} onCheckedChange={setRecovery} />
                <span className="text-sm">Recovery notice</span>
              </label>
              <p className="col-span-2 text-xs text-muted">
                Fires when the agent stops sending heartbeats, whether the server still answers ping or its reachability is unknown. Device Down pages only when the server&apos;s ping-monitored device is confirmed down.
              </p>
            </div>
          ) : (
            <div className="space-y-1.5">
              <Label>{kind === 'svc' ? 'Services' : 'Process name'}</Label>
              {kind === 'svc' ? (
                <>
                  {/* This server's services, unless the rule is for every server. */}
                  <ServicePicker value={target} onChange={setTarget} serverId={allServers ? null : serverId} />
                  <p className="text-xs text-muted">Several services give one alert per server and service.</p>
                </>
              ) : (
                <Input
                  value={target}
                  onChange={(e) => setTarget(e.target.value)}
                  placeholder="e.g. nginx.exe"
                  required
                />
              )}
            </div>
          )}

          <div className="rounded-md border border-border bg-surface2/40 px-3 py-2 text-xs text-muted">
            Alerts when <span className="font-medium text-text">{preview}</span> on{' '}
            <span className="font-medium text-text">{allServers ? 'any server' : 'this server'}</span>.
            {clearPreview && (
              <> One alert per {metric === 'host_filesystem_pct' ? 'filesystem' : 'server'} until it{' '}
                <span className="font-medium text-text">{clearPreview}</span>; missing data never clears it.</>
            )}
          </div>

          <label className="flex cursor-pointer items-center gap-2">
            <Switch checked={allServers} onCheckedChange={setAllServers} />
            <span className="text-sm">Apply to all servers (not just this one)</span>
          </label>

          {allChannels.length > 0 && (
            <div className="space-y-1.5">
              <Label>Notify channels</Label>
              <div className="flex flex-wrap gap-1.5">
                {allChannels.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => toggleChannel(c.id)}
                    aria-pressed={channels.includes(c.id)}
                    className={cn(
                      'rounded-md border px-2 py-1 text-xs transition-colors',
                      channels.includes(c.id)
                        ? 'border-primary bg-primary/10 text-primary'
                        : 'border-border text-muted hover:text-text',
                    )}
                  >
                    {c.name} <span className="opacity-60">({c.type})</span>
                  </button>
                ))}
              </div>
            </div>
          )}

          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" disabled={create.isPending}>
              {create.isPending ? 'Creating…' : 'Create rule'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
