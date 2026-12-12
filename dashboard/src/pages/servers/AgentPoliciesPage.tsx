/** Agent Policies — collection profiles (intervals, watchlists, ignore
 *  lists, update ring) distributed to enrolled agents. Policy edits bump
 *  the config version server-side; agents apply changes within a minute. */

import { FormEvent, useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Pencil, Plus, SlidersHorizontal, Trash2 } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, relativeTime } from '@/lib/utils'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card, CardContent } from '@/components/ui/Card'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/Dialog'
import { FormField } from '@/components/ui/FormField'
import { Input } from '@/components/ui/Input'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/Select'
import { Skeleton } from '@/components/ui/Skeleton'
import { Table, TBody, Td, Th, THead, Tr } from '@/components/ui/Table'
import { Switch } from '@/components/ui/Switch'
import { Textarea } from '@/components/ui/Textarea'
import { toast } from '@/components/ui/Toast'
import {
  DEFAULT_EVENT_LOG_TEXT, eventFilterMode, eventLogSummary, formatEventLogFilter, formatEventLogFilters, parseEventLogFilters,
  type EventFilterMode, type EventLogFilter,
} from '@/lib/eventLogFilters'
import type { AgentPolicy, UpdateRing } from '@/types/servers'
import { fileIntegrityFolderError } from './fileIntegrity'
import { applyIISPreset, IIS_RECOMMENDED_RULES } from './policyPresets'
import { useCan } from '@/stores/auth'

type Platform = AgentPolicy['platform']

const PLATFORM_OPTIONS: { value: Platform; label: string }[] = [
  { value: 'any', label: 'Any platform' },
  { value: 'windows', label: 'Windows' },
  { value: 'linux', label: 'Linux' },
]

const RING_OPTIONS: { value: UpdateRing; label: string }[] = [
  { value: 'canary', label: 'Canary' },
  { value: 'beta', label: 'Beta' },
  { value: 'stable', label: 'Stable' },
  { value: 'pinned', label: 'Pinned' },
]

const PLATFORM_VARIANT: Record<Platform, 'info' | 'success' | 'default'> = {
  windows: 'info',
  linux: 'success',
  any: 'default',
}

const RING_VARIANT: Record<UpdateRing, 'warning' | 'info' | 'success' | 'outline'> = {
  canary: 'warning',
  beta: 'info',
  stable: 'success',
  pinned: 'outline',
}

function watchlistSummary(p: AgentPolicy): string | null {
  const parts: string[] = []
  if (p.service_watchlist.length) {
    parts.push(`${p.service_watchlist.length} service${p.service_watchlist.length === 1 ? '' : 's'}`)
  }
  if (p.process_watchlist.length) {
    parts.push(`${p.process_watchlist.length} process${p.process_watchlist.length === 1 ? '' : 'es'}`)
  }
  return parts.length ? parts.join(' · ') : null
}

export function AgentPoliciesPage() {
  const qc = useQueryClient()
  const [formOpen, setFormOpen] = useState(false)
  const [editing, setEditing] = useState<AgentPolicy | null>(null)
  const [deleting, setDeleting] = useState<AgentPolicy | null>(null)

  const { data, isLoading, isError, error } = useQuery<{ items: AgentPolicy[] }>({
    queryKey: ['agent-policies'],
    queryFn: async () => (await api.get('/agent-policies')).data,
  })
  const policies = data?.items || []

  const del = useMutation({
    mutationFn: async (id: string) => api.delete(`/agent-policies/${id}`),
    onSuccess: () => {
      toast.success('Policy deleted')
      qc.invalidateQueries({ queryKey: ['agent-policies'] })
      setDeleting(null)
    },
    onError: (e) => toast.error('Delete failed', apiErrorMessage(e)),
  })

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold">
            <SlidersHorizontal className="h-5 w-5 text-primary" />
            Agent Policies
          </h1>
          <p className="text-xs text-muted">
            Collection profiles distributed to enrolled agents — agents refresh config within a minute
          </p>
        </div>
        <Button onClick={() => { setEditing(null); setFormOpen(true) }}>
          <Plus className="h-4 w-4" /> New policy
        </Button>
      </div>

      {/* Table */}
      <Card>
        <CardContent className="pt-4">
          <div className="overflow-hidden rounded-md border border-border">
            <Table>
              <THead className="bg-surface2/50">
                <Tr>
                  <Th>Name</Th>
                  <Th>Platform</Th>
                  <Th>Collection</Th>
                  <Th>Top processes</Th>
                  <Th>Watchlists</Th>
                  <Th>Event log</Th>
                  <Th>Ring</Th>
                  <Th>Agents</Th>
                  <Th>Updated</Th>
                  <Th className="w-20 text-right">Actions</Th>
                </Tr>
              </THead>
              <TBody>
                {isLoading &&
                  [...Array(3)].map((_, i) => (
                    <Tr key={i}>
                      <Td colSpan={10}><Skeleton className="h-8 w-full" /></Td>
                    </Tr>
                  ))}
                {isError && (
                  <Tr>
                    <Td colSpan={10} className="py-8 text-center text-sm text-danger">
                      {apiErrorMessage(error)}
                    </Td>
                  </Tr>
                )}
                {!isLoading && !isError && policies.length === 0 && (
                  <Tr>
                    <Td colSpan={10}>
                      <div className="flex flex-col items-center gap-2 py-10 text-center">
                        <SlidersHorizontal className="h-8 w-8 text-muted/50" />
                        <div className="text-sm font-medium">No policies yet</div>
                        <div className="max-w-sm text-xs text-muted">
                          Create a policy to control collection intervals, watchlists, and update
                          rings for your agents.
                        </div>
                      </div>
                    </Td>
                  </Tr>
                )}
                {policies.map((p) => (
                  <Tr key={p.id}>
                    <Td>
                      <div className="flex items-center gap-2">
                        <span className="font-medium">{p.name}</span>
                        {p.is_builtin && <Badge variant="outline">Built-in</Badge>}
                      </div>
                      {p.description && <div className="text-xs text-muted">{p.description}</div>}
                    </Td>
                    <Td>
                      <Badge variant={PLATFORM_VARIANT[p.platform]}>{p.platform}</Badge>
                    </Td>
                    <Td className="whitespace-nowrap font-mono text-xs tabular-nums">
                      {p.metric_interval_s}s / upload {p.upload_interval_s}s
                    </Td>
                    <Td className="tabular-nums">{p.process_top_n}</Td>
                    <Td className="text-xs">
                      {watchlistSummary(p) || <span className="text-muted">—</span>}
                    </Td>
                    <Td className="text-xs">
                      {p.platform === 'linux' ? <span className="text-muted">n/a</span> : eventLogSummary(p)}
                    </Td>
                    <Td>
                      <Badge variant={RING_VARIANT[p.update_ring]}>{p.update_ring}</Badge>
                    </Td>
                    <Td className="tabular-nums">{p.agent_count}</Td>
                    <Td className="whitespace-nowrap text-xs text-muted">{relativeTime(p.updated_at)}</Td>
                    <Td>
                      <div className="flex justify-end gap-0.5">
                        <Button
                          variant="ghost" size="icon" className="h-7 w-7"
                          onClick={() => { setEditing(p); setFormOpen(true) }}
                          title="Edit"
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </Button>
                        {/* Disabled buttons swallow pointer events, so the
                            "why" tooltip lives on a wrapping span. */}
                        <span title={p.is_builtin ? 'Built-in policies cannot be deleted' : undefined}>
                          <Button
                            variant="ghost" size="icon" className="h-7 w-7 text-muted hover:text-danger"
                            onClick={() => setDeleting(p)}
                            disabled={p.is_builtin}
                            title="Delete"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        </span>
                      </div>
                    </Td>
                  </Tr>
                ))}
              </TBody>
            </Table>
          </div>
        </CardContent>
      </Card>

      <PolicyFormDialog open={formOpen} onOpenChange={setFormOpen} policy={editing} />
      <ConfirmDialog
        open={!!deleting}
        onOpenChange={(o) => !o && setDeleting(null)}
        title="Delete policy"
        description={
          <>
            Delete <span className="font-semibold text-text">{deleting?.name}</span>? Agents
            assigned to this policy fall back to the default policy for their platform.
          </>
        }
        confirmText="Delete"
        destructive
        loading={del.isPending}
        onConfirm={() => { if (deleting) del.mutate(deleting.id) }}
      />
    </div>
  )
}

// ── Create / edit dialog ─────────────────────────────────────────────

type PolicyFormState = {
  name: string
  description: string
  platform: Platform
  metric_interval_s: number
  upload_interval_s: number
  process_top_n: number
  service_watchlist: string
  process_watchlist: string
  disk_ignore: string
  network_ignore: string
  update_ring: UpdateRing
  /** The policy's `event_log` feature flag: the agent's on/off switch for the collector. */
  event_log_enabled: boolean
  /** One channel per line; blank = the default channels. */
  event_log_text: string
  /** Flags the form does not edit, kept as they are. */
  other_flags: Record<string, unknown>
  event_profile: number
  /** add = the lines add to the role preset; replace = they are the whole list (legacy policies). */
  event_filter_mode: EventFilterMode
  event_max_events: number
  event_max_bytes: number
  event_message_bytes: number
  event_interval_s: number
  /** The process execution record (Windows agent 1.17.0+): off by default. */
  process_execution: ProcessExecutionPolicy
  /** Installed updates and scheduled tasks (Windows agent 1.18.0+): off by default. */
  patch_inventory: PatchInventoryPolicy
  /** File integrity monitoring (Windows agent 1.19.0+): off by default. */
  file_integrity: FileIntegrityPolicy
}

/** cardinality_limits.file_integrity (docs/file-integrity.md). Folders are exact local drive-letter folders;
 *  the agent also keeps them inside its own file check allow list. */
type FileIntegrityPolicy = {
  enabled: boolean
  paths: { path: string; recursive: boolean }[]
  exclude: string[]
  max_files: number
  hash_bytes_per_minute: number
  max_file_bytes: number
  /** Also watch the IIS sites' folders and the IIS configuration folder (read by the agent). */
  iis_sites: boolean
}

const DEFAULT_FILE_INTEGRITY: FileIntegrityPolicy = {
  enabled: false, paths: [], exclude: [], max_files: 20000, hash_bytes_per_minute: 256 * 1024 * 1024,
  max_file_bytes: 64 * 1024 * 1024, iis_sites: false,
}

function fileIntegrityOf(limits: Record<string, unknown> | null | undefined): FileIntegrityPolicy {
  const raw = limits?.file_integrity
  if (!raw || typeof raw !== 'object') return { ...DEFAULT_FILE_INTEGRITY, paths: [], exclude: [] }
  const r = raw as Partial<FileIntegrityPolicy>
  return { ...DEFAULT_FILE_INTEGRITY, ...r, paths: Array.isArray(r.paths) ? r.paths.map((x) => ({ ...x })) : [],
    exclude: Array.isArray(r.exclude) ? [...r.exclude] : [] }
}


/** cardinality_limits.patch_inventory (docs/patch-inventory.md). A policy
 *  without it (every policy saved before 1.25.56) collects neither list. */
type PatchInventoryPolicy = { updates: boolean; scheduled_tasks: boolean }

function patchInventoryOf(limits: Record<string, unknown> | null | undefined): PatchInventoryPolicy {
  const raw = limits?.patch_inventory as Partial<PatchInventoryPolicy> | undefined
  return { updates: raw?.updates === true, scheduled_tasks: raw?.scheduled_tasks === true }
}

/** cardinality_limits.process_execution (docs/process-execution-record.md). */
type ProcessExecutionPolicy = {
  enabled: boolean
  sources: ('security_4688' | 'sysmon_1')[]
  exits: boolean
  /** shape = executable and known option names; masked = administrators only. */
  command_line: 'shape' | 'masked'
  hash: boolean
  max_events: number
  max_bytes: number
}

const DEFAULT_PROCESS_EXECUTION: ProcessExecutionPolicy = {
  enabled: false, sources: ['security_4688', 'sysmon_1'], exits: false, command_line: 'shape', hash: true,
  max_events: 500, max_bytes: 524288,
}

function processExecutionOf(limits: Record<string, unknown> | null | undefined): ProcessExecutionPolicy {
  const raw = limits?.process_execution
  return raw && typeof raw === 'object' ? { ...DEFAULT_PROCESS_EXECUTION, ...(raw as Partial<ProcessExecutionPolicy>) }
    : { ...DEFAULT_PROCESS_EXECUTION }
}

const EMPTY_FORM: PolicyFormState = {
  name: '',
  description: '',
  platform: 'any',
  metric_interval_s: 30,
  upload_interval_s: 60,
  process_top_n: 20,
  service_watchlist: '',
  process_watchlist: '',
  disk_ignore: '',
  network_ignore: '',
  update_ring: 'stable',
  event_log_enabled: true,
  event_log_text: '',
  other_flags: {},
  event_profile: 0, event_filter_mode: 'add', event_max_events: 200, event_max_bytes: 262144,
  event_message_bytes: 2048, event_interval_s: 60, process_execution: { ...DEFAULT_PROCESS_EXECUTION },
  patch_inventory: { updates: false, scheduled_tasks: false },
  file_integrity: { ...DEFAULT_FILE_INTEGRITY, paths: [], exclude: [] },
}

const splitLines = (v: string) => v.split('\n').map((x) => x.trim()).filter(Boolean)
const splitCommas = (v: string) => v.split(',').map((x) => x.trim()).filter(Boolean)

type EventLogPreviewResult = {
  mode: EventFilterMode; conditions: EventLogFilter[]; detailed: EventLogFilter[]; summary: EventLogFilter[]
}

type EventTemplate = {
  key: string; label: string; filter: EventLogFilter; volume: 'low' | 'moderate' | 'high'
  requires: string[]; offered: boolean; note?: string | null
}

/** Event filter templates (GET /agent-policies/event-templates): one click adds the template's line. */
function EventTemplatePicker({ text, onAdd }: { text: string; onAdd: (line: string) => void }) {
  const [last, setLast] = useState<EventTemplate | null>(null)
  const q = useQuery<{ templates: EventTemplate[] }>({
    queryKey: ['agent-policies', 'event-templates'],
    queryFn: async () => (await api.get('/agent-policies/event-templates')).data,
    staleTime: 300_000,
  })
  const templates = q.data?.templates || []
  if (!templates.length) return null
  const present = new Set(text.split('\n').map((l) => l.trim().toLowerCase()))
  return (
    <div className="space-y-1">
      <Select value="" onValueChange={(key) => {
        const t = templates.find((x) => x.key === key)
        if (!t) return
        setLast(t)
        const line = formatEventLogFilter(t.filter)
        if (!present.has(line.toLowerCase())) onAdd(line)
      }}>
        <SelectTrigger aria-label="Add a security event template" className="sm:w-96">
          <SelectValue placeholder="Add a security event template…" />
        </SelectTrigger>
        <SelectContent>
          {templates.map((t) => (
            <SelectItem key={t.key} value={t.key} disabled={!t.offered}>
              {t.label}{t.offered ? (t.volume === 'moderate' ? ' · can be busy' : '') : ' · not offered here'}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {last && (
        <p className="text-2xs text-muted">
          Added {last.label}. {last.note}
          {last.requires.length > 0 && ' Collection Coverage shows servers where the prerequisite is missing.'}
        </p>
      )}
      <p className="text-2xs text-muted">
        Not offered: {templates.filter((t) => !t.offered).map((t) => t.label).join(', ')}. They would use up the event
        budget; they are planned for the execution record stream.
      </p>
    </div>
  )
}

/** What /agents/config will send for the form as it stands (POST /agent-policies/event-log-preview), a moment
 *  after the last keystroke. */
function useEventLogPreview(enabled: boolean, filters: EventLogFilter[], profile: number, mode: EventFilterMode) {
  const key = JSON.stringify([filters, profile, mode])
  const [settled, setSettled] = useState(key)
  useEffect(() => {
    const t = window.setTimeout(() => setSettled(key), 400)
    return () => window.clearTimeout(t)
  }, [key])
  return useQuery<EventLogPreviewResult>({
    queryKey: ['agent-policies', 'event-log-preview', settled],
    enabled,
    staleTime: 60_000,
    queryFn: async () => {
      const [f, p, m] = JSON.parse(settled) as [EventLogFilter[], number, EventFilterMode]
      return (await api.post('/agent-policies/event-log-preview', {
        event_log_filters: f, cardinality_limits: { event_profile: p, event_filter_mode: m },
      })).data
    },
  })
}

function EventLogPreview({ preview }: { preview: ReturnType<typeof useEventLogPreview> }) {
  if (preview.isError) {
    return <p role="alert" className="text-xs text-danger">{apiErrorMessage(preview.error)}</p>
  }
  if (!preview.data) return null
  return (
    <div className="space-y-2 rounded-md bg-surface2/50 p-2">
      <div className="text-xs font-medium text-text">Agents will collect</div>
      <div>
        <div className="text-2xs text-muted">Windows agent 1.16.0 or later (detailed events and conditions)</div>
        <pre className="whitespace-pre-wrap font-mono text-2xs text-text">{formatEventLogFilters(preview.data.conditions)}</pre>
      </div>
      {formatEventLogFilters(preview.data.detailed) !== formatEventLogFilters(preview.data.conditions) && (
        <div>
          <div className="text-2xs text-muted">Windows agent 1.14.4 to 1.15 (lines with conditions are left out: these agents would collect more than asked)</div>
          <pre className="whitespace-pre-wrap font-mono text-2xs text-text">{formatEventLogFilters(preview.data.detailed)}</pre>
        </div>
      )}
      <div>
        <div className="text-2xs text-muted">Older agents (event counts only, no audit level)</div>
        <pre className="whitespace-pre-wrap font-mono text-2xs text-text">{formatEventLogFilters(preview.data.summary)}</pre>
      </div>
    </div>
  )
}

function PolicyFormDialog({
  open,
  onOpenChange,
  policy,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** When provided, edits in place; otherwise creates. */
  policy?: AgentPolicy | null
}) {
  const qc = useQueryClient()
  const editing = Boolean(policy)
  const [s, setS] = useState<PolicyFormState>(EMPTY_FORM)
  const isAdmin = useCan()('system.admin')

  useEffect(() => {
    if (!open) return
    if (policy) {
      // The form writes `event_log`; the alias the agent also reads is folded into it.
      const other_flags = { ...(policy.feature_flags || {}) }
      delete other_flags.event_log
      delete other_flags.collect_event_log
      setS({
        name: policy.name,
        description: policy.description || '',
        platform: policy.platform,
        metric_interval_s: policy.metric_interval_s,
        upload_interval_s: policy.upload_interval_s,
        process_top_n: policy.process_top_n,
        service_watchlist: policy.service_watchlist.join('\n'),
        process_watchlist: policy.process_watchlist.join('\n'),
        disk_ignore: policy.disk_ignore.join(', '),
        network_ignore: policy.network_ignore.join(', '),
        update_ring: policy.update_ring,
        event_log_enabled: eventLogSummary(policy) !== 'Off',
        event_log_text: formatEventLogFilters(policy.event_log_filters),
        other_flags,
        event_profile: Number(policy.cardinality_limits?.event_profile ?? 0),
        event_filter_mode: eventFilterMode(policy.cardinality_limits),
        event_max_events: Number(policy.cardinality_limits?.event_max_events ?? 200),
        event_max_bytes: Number(policy.cardinality_limits?.event_max_bytes ?? 262144),
        event_message_bytes: Number(policy.cardinality_limits?.event_message_bytes ?? 2048),
        event_interval_s: Number(policy.cardinality_limits?.event_interval_s ?? 60),
        process_execution: processExecutionOf(policy.cardinality_limits),
        patch_inventory: patchInventoryOf(policy.cardinality_limits),
        file_integrity: fileIntegrityOf(policy.cardinality_limits),
      })
    } else {
      setS(EMPTY_FORM)
    }
  }, [open, policy])

  const parsedEventLog = parseEventLogFilters(s.event_log_text)
  const eventLogError = s.event_log_enabled && 'error' in parsedEventLog ? parsedEventLog.error : null
  const ownFilters: EventLogFilter[] = 'filters' in parsedEventLog ? parsedEventLog.filters : []
  const preview = useEventLogPreview(open && s.event_log_enabled && !eventLogError && s.platform !== 'linux', ownFilters,
    s.event_profile, s.event_filter_mode)

  const save = useMutation({
    mutationFn: async () => {
      const body = {
        // [] = the default channels; turning collection off is the flag, never an empty list.
        event_log_filters: 'filters' in parsedEventLog ? parsedEventLog.filters : [],
        feature_flags: { ...s.other_flags, event_log: s.event_log_enabled },
        cardinality_limits: { ...(policy?.cardinality_limits || {}), event_profile: s.event_profile,
          event_filter_mode: s.event_filter_mode, event_max_events: s.event_max_events, event_max_bytes: s.event_max_bytes,
          event_message_bytes: s.event_message_bytes, event_interval_s: s.event_interval_s,
          process_execution: s.process_execution, patch_inventory: s.patch_inventory,
          file_integrity: { ...s.file_integrity, paths: s.file_integrity.paths
            .map((p) => ({ ...p, path: p.path.trim() })).filter((p) => p.path) } },
        name: s.name.trim(),
        description: s.description.trim() || null,
        platform: s.platform,
        metric_interval_s: s.metric_interval_s,
        upload_interval_s: s.upload_interval_s,
        process_top_n: s.process_top_n,
        service_watchlist: splitLines(s.service_watchlist),
        process_watchlist: splitLines(s.process_watchlist),
        disk_ignore: splitCommas(s.disk_ignore),
        network_ignore: splitCommas(s.network_ignore),
        update_ring: s.update_ring,
      }
      if (editing && policy) {
        return (await api.patch(`/agent-policies/${policy.id}`, body)).data
      }
      return (await api.post('/agent-policies', body)).data
    },
    onSuccess: () => {
      toast.success(editing ? 'Policy updated' : 'Policy created')
      qc.invalidateQueries({ queryKey: ['agent-policies'] })
      onOpenChange(false)
    },
    onError: (e) => toast.error('Save failed', apiErrorMessage(e)),
  })

  function submit(e: FormEvent) {
    e.preventDefault()
    if (eventLogError) return
    save.mutate()
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] max-w-xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <SlidersHorizontal className="h-4 w-4 text-primary" />
            {editing ? 'Edit policy' : 'New policy'}
          </DialogTitle>
          <DialogDescription>
            Collection settings for agents assigned to this policy — saved changes are picked up
            by agents within a minute.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="space-y-4">
          {s.platform !== 'linux' && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-surface2/40 p-2">
              <p className="text-xs text-muted">
                IIS web server preset: IIS event role and security events, W3SVC/WAS watch, execution record (command
                line shape only), file integrity on the IIS sites and configuration. It fills the form; review and save.
              </p>
              <Button type="button" variant="outline" size="sm" onClick={() => {
                setS(applyIISPreset(s))
                toast.success(`IIS preset applied to the form. Then accept on Alert rules › Recommended: ${IIS_RECOMMENDED_RULES.join('; ')}.`)
              }}>Apply IIS preset</Button>
            </div>
          )}
          <div className="grid grid-cols-2 gap-3">
            <FormField label="Name" required>
              <Input
                required
                value={s.name}
                onChange={(e) => setS({ ...s, name: e.target.value })}
                placeholder="Windows production"
              />
            </FormField>
            <FormField label="Platform">
              <Select value={s.platform} onValueChange={(v) => setS({ ...s, platform: v as Platform })}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  {PLATFORM_OPTIONS.map((o) => (
                    <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField label="Metric interval (s)">
              <Input
                type="number" required min={5} max={3600}
                value={s.metric_interval_s}
                onChange={(e) => setS({ ...s, metric_interval_s: Number(e.target.value) })}
              />
            </FormField>
            <FormField label="Upload interval (s)">
              <Input
                type="number" required min={5} max={3600}
                value={s.upload_interval_s}
                onChange={(e) => setS({ ...s, upload_interval_s: Number(e.target.value) })}
              />
            </FormField>
            <FormField label="Top N processes">
              <Input
                type="number" required min={0} max={500}
                value={s.process_top_n}
                onChange={(e) => setS({ ...s, process_top_n: Number(e.target.value) })}
              />
            </FormField>
            <FormField label="Update ring">
              <Select value={s.update_ring} onValueChange={(v) => setS({ ...s, update_ring: v as UpdateRing })}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  {RING_OPTIONS.map((o) => (
                    <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <FormField
            label="Service watchlist"
            hint="Service names to watch, e.g. W3SVC, MSSQLSERVER — agents report state and alerting can trigger on stops"
          >
            <Textarea
              rows={3}
              value={s.service_watchlist}
              onChange={(e) => setS({ ...s, service_watchlist: e.target.value })}
              placeholder="One service name per line"
            />
          </FormField>
          <FormField label="Process watchlist" hint="Process names to watch — one per line">
            <Textarea
              rows={3}
              value={s.process_watchlist}
              onChange={(e) => setS({ ...s, process_watchlist: e.target.value })}
              placeholder="One process name per line"
            />
          </FormField>
          {s.platform !== 'linux' && (
            <div className="space-y-2 rounded-md border border-border p-3">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div id="policy-event-log" className="text-sm font-medium">Windows Event Log</div>
                  <p className="text-xs text-muted">Collects selected event details in bounded batches; repeats are grouped on the server&apos;s Events tab.</p>
                </div>
                <Switch checked={s.event_log_enabled} onCheckedChange={(v) => setS({ ...s, event_log_enabled: v })}
                  aria-labelledby="policy-event-log" />
              </div>
              {s.event_log_enabled && <div className="space-y-3">
                <FormField label="Server role">
                  <Select value={String(s.event_profile)} onValueChange={v => setS({ ...s, event_profile: Number(v) })}>
                    <SelectTrigger><SelectValue /></SelectTrigger><SelectContent>
                      <SelectItem value="0">General server</SelectItem><SelectItem value="1">Domain controller / DNS</SelectItem>
                      <SelectItem value="2">IIS web server</SelectItem><SelectItem value="3">SQL Server</SelectItem>
                    </SelectContent>
                  </Select>
                </FormField>
                <p className="text-xs text-muted">Leave Channels empty to use the role preset. OS restart/shutdown evidence has a separate collection allowance. Requires agent 1.14.4 or later.</p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <FormField label="Event interval (seconds)"><Input type="number" required min={60} max={3600} value={s.event_interval_s} onChange={e => setS({ ...s, event_interval_s: Number(e.target.value) })} /></FormField>
                  <FormField label="Events per collection"><Input type="number" required min={50} max={1000} value={s.event_max_events} onChange={e => setS({ ...s, event_max_events: Number(e.target.value) })} /></FormField>
                  <FormField label="Event payload limit (KB)"><Input type="number" required min={16} max={1024} value={s.event_max_bytes / 1024} onChange={e => setS({ ...s, event_max_bytes: Number(e.target.value) * 1024 })} /></FormField>
                  <FormField label="Message limit (bytes)"><Input type="number" required min={256} max={8192} value={s.event_message_bytes} onChange={e => setS({ ...s, event_message_bytes: Number(e.target.value) })} /></FormField>
                </div>
                <p className="text-xs text-muted">Uploads are compressed. Batch limits defer remaining events; backlog, stale collection and log coverage gaps stay visible. Detailed history is kept for 14 days.</p>
              </div>}
              {s.event_log_enabled && (
                <FormField
                  label="Channels"
                  hint={'One condition per line: "Channel: levels", optionally "| event IDs" (or "| not IDs" to leave some out) and, for Windows agent 1.16.0 or later, "| provider: …; field: Name = value; message: text". A channel may have several lines. Security audit events use the audit level (for example Security: audit | 4625, 4740).'}
                >
                  <Textarea
                    rows={3}
                    className="font-mono text-xs"
                    value={s.event_log_text}
                    onChange={(e) => setS({ ...s, event_log_text: e.target.value })}
                    placeholder={`${DEFAULT_EVENT_LOG_TEXT}\nSecurity: audit | 4625, 4740`}
                    aria-invalid={!!eventLogError}
                  />
                  <EventTemplatePicker text={s.event_log_text}
                    onAdd={(line) => setS((cur) => ({ ...cur, event_log_text: cur.event_log_text.trim() ? `${cur.event_log_text.trimEnd()}\n${line}` : line }))} />
                </FormField>
              )}
              {s.event_log_enabled && ownFilters.length > 0 && (
                <FormField label="These lines and the role preset">
                  <Select value={s.event_filter_mode} onValueChange={(v) => setS({ ...s, event_filter_mode: v as EventFilterMode })}>
                    <SelectTrigger aria-label="These lines and the role preset"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="add">Add to the role preset</SelectItem>
                      <SelectItem value="replace">Replace the role preset</SelectItem>
                    </SelectContent>
                  </Select>
                </FormField>
              )}
              {eventLogError && <p role="alert" className="text-xs text-danger">{eventLogError}</p>}
              {s.event_log_enabled && !eventLogError && <EventLogPreview preview={preview} />}
            </div>
          )}
          {s.platform !== 'linux' && (
            <ProcessExecutionFields value={s.process_execution} admin={isAdmin}
              onChange={(process_execution) => setS({ ...s, process_execution })} />
          )}
          {s.platform !== 'linux' && (
            <div className="space-y-2 rounded-lg border border-border p-3">
              <div className="text-sm font-medium">Updates and scheduled tasks</div>
              <p className="text-xs text-muted">Off by default. Windows agent 1.18.0 or later adds them to its inventory; nothing is collected until a list is turned on here.</p>
              <label className="flex items-center gap-2 text-sm"><Switch checked={s.patch_inventory.updates}
                onCheckedChange={(updates) => setS({ ...s, patch_inventory: { ...s.patch_inventory, updates } })}
                aria-label="Installed updates" /> Installed updates and restart state (checked for new updates once a minute)</label>
              <label className="flex items-center gap-2 text-sm"><Switch checked={s.patch_inventory.scheduled_tasks}
                onCheckedChange={(scheduled_tasks) => setS({ ...s, patch_inventory: { ...s.patch_inventory, scheduled_tasks } })}
                aria-label="Scheduled tasks" /> Scheduled tasks (programs only, never arguments)</label>
            </div>
          )}
          {s.platform !== 'linux' && (
            <FileIntegrityFields value={s.file_integrity} onChange={(file_integrity) => setS({ ...s, file_integrity })} />
          )}
          <FormField label="Disk ignore" hint="Comma-separated mount points to skip">
            <Input
              value={s.disk_ignore}
              onChange={(e) => setS({ ...s, disk_ignore: e.target.value })}
              placeholder="/snap, /boot/efi"
            />
          </FormField>
          <FormField label="Network ignore" hint="Comma-separated interface patterns to skip">
            <Input
              value={s.network_ignore}
              onChange={(e) => setS({ ...s, network_ignore: e.target.value })}
              placeholder="lo, veth*, docker*"
            />
          </FormField>
          <FormField label="Description">
            <Textarea
              rows={2}
              value={s.description}
              onChange={(e) => setS({ ...s, description: e.target.value })}
              placeholder="Optional description"
            />
          </FormField>

          <DialogFooter>
            {editing && policy && (
              <span
                className="mr-auto self-center text-xs text-muted"
                title="Config version — bumps automatically when the policy changes"
              >
                v{policy.config_version}
              </span>
            )}
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={save.isPending || !!eventLogError}>
              {save.isPending && <Loader2 className="h-4 w-4 animate-spin" />}
              {editing ? 'Save changes' : 'Create policy'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

/** The execution record's settings. Masked command lines (more detail,
 *  secrets and values still removed on the agent) are an administrator's
 *  opt-in; the appliance refuses the change from anyone else. */
function ProcessExecutionFields({ value: v, admin, onChange }: {
  value: ProcessExecutionPolicy
  admin: boolean
  onChange: (v: ProcessExecutionPolicy) => void
}) {
  // A masked record is an administrator's setting: others see it read-only
  // (the appliance refuses their change while it stays masked).
  const locked = !admin && v.command_line === 'masked'
  const toggleSource = (src: 'security_4688' | 'sysmon_1', on: boolean) => {
    const next = on ? [...new Set([...v.sources, src])] : v.sources.filter((x) => x !== src)
    if (next.length) onChange({ ...v, sources: next })
  }
  return (
    <div className="space-y-3 rounded-lg border border-border p-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-sm font-medium">Process execution record</div>
          {locked && <p className="text-xs text-warning">Detailed command lines are on: only an administrator can change these settings.</p>}
          <p className="text-xs text-muted">Every process start from Security 4688 or Sysmon 1, kept 14 days by default (System status › retention). Windows agent 1.17.0 or later.</p>
        </div>
        <Switch disabled={locked} checked={v.enabled} onCheckedChange={(enabled) => onChange({ ...v, enabled })} aria-label="Process execution record" />
      </div>
      {v.enabled && (
        <div className="grid gap-3 sm:grid-cols-2">
          <FormField label="Sources">
            <div className="space-y-1 text-sm">
              <label className="flex items-center gap-2"><Switch disabled={locked} checked={v.sources.includes('security_4688')} onCheckedChange={(on) => toggleSource('security_4688', on)} aria-label="Security 4688" /> Security 4688</label>
              <label className="flex items-center gap-2"><Switch disabled={locked} checked={v.sources.includes('sysmon_1')} onCheckedChange={(on) => toggleSource('sysmon_1', on)} aria-label="Sysmon 1" /> Sysmon 1 (when installed)</label>
            </div>
          </FormField>
          <FormField label="Also record">
            <div className="space-y-1 text-sm">
              <label className="flex items-center gap-2"><Switch disabled={locked} checked={v.exits} onCheckedChange={(exits) => onChange({ ...v, exits })} aria-label="Process exits" /> Process exits</label>
              <label className="flex items-center gap-2"><Switch disabled={locked} checked={v.hash} onCheckedChange={(hash) => onChange({ ...v, hash })} aria-label="File hash and signature" /> File hash and signature (local files only)</label>
            </div>
          </FormField>
          <FormField label="Command line" hint={admin ? 'Detailed keeps known switches and keywords; every path, URL, value and secret is still removed on the agent.' : 'Only administrators can choose the detailed (masked) command line.'}>
            <Select disabled={locked} value={v.command_line} onValueChange={(command_line) => onChange({ ...v, command_line: command_line as 'shape' | 'masked' })}>
              <SelectTrigger aria-label="Command line"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="shape">Shape only (executable and option names)</SelectItem>
                <SelectItem value="masked" disabled={!admin && v.command_line !== 'masked'}>Detailed, masked (administrators)</SelectItem>
              </SelectContent>
            </Select>
          </FormField>
          <FormField label="Starts per collection">
            <Input disabled={locked} type="number" required min={50} max={2000} value={v.max_events}
              onChange={(e) => onChange({ ...v, max_events: Number(e.target.value) })} />
          </FormField>
        </div>
      )}
    </div>
  )
}

const MIB = 1024 * 1024

function FileIntegrityFields({ value: v, onChange }: {
  value: FileIntegrityPolicy
  onChange: (v: FileIntegrityPolicy) => void
}) {
  const setPath = (i: number, patch: Partial<{ path: string; recursive: boolean }>) =>
    onChange({ ...v, paths: v.paths.map((p, j) => (j === i ? { ...p, ...patch } : p)) })
  return (
    <div className="space-y-3 rounded-lg border border-border p-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-sm font-medium">File integrity</div>
          <p className="text-xs text-muted">Reports files created, modified, renamed, deleted or given new permissions in the folders named here, with SHA-256 and program signatures; never file content. The first scan of a folder records its baseline silently. Kept 14 days by default (System status › retention). Windows agent 1.19.0 or later; each folder must also be inside the server's local file check allow list.</p>
        </div>
        <Switch checked={v.enabled} onCheckedChange={(enabled) => onChange({ ...v, enabled })} aria-label="File integrity" />
      </div>
      {v.enabled && (
        <div className="space-y-3">
          <label className="flex items-start gap-2 text-xs">
            <Switch checked={!!v.iis_sites} onCheckedChange={(iis_sites) => onChange({ ...v, iis_sites })} aria-label="IIS sites" />
            <span><span className="font-medium text-text">IIS sites</span> — also watch the folder of every site in IIS&apos;s
              configuration, and the configuration folder itself (application pools, authentication, handlers). Sites added
              later are picked up within 5 minutes. Counts towards the 20 folders; the configuration folder comes first.</span>
          </label>
          <FormField label="Folders" hint="Up to 20 exact local folders, such as C:\inetpub\wwwroot">
            <div className="space-y-2">
              {v.paths.map((p, i) => {
                const err = fileIntegrityFolderError(p.path)
                return (
                  <div key={i} className="space-y-1">
                    <div className="flex items-center gap-2">
                      <Input className="h-8 font-mono" value={p.path} placeholder="C:\inetpub\wwwroot" aria-label={`Folder ${i + 1}`}
                        onChange={(e) => setPath(i, { path: e.target.value })} />
                      <label className="flex shrink-0 items-center gap-1 text-xs"><Switch checked={p.recursive}
                        onCheckedChange={(recursive) => setPath(i, { recursive })} aria-label={`Subfolders of folder ${i + 1}`} /> Subfolders</label>
                      <Button type="button" variant="ghost" size="sm" aria-label={`Remove folder ${i + 1}`}
                        onClick={() => onChange({ ...v, paths: v.paths.filter((_, j) => j !== i) })}><Trash2 className="h-4 w-4" /></Button>
                    </div>
                    {p.path.trim() && err && <p role="alert" className="text-xs text-danger">{err}</p>}
                  </div>
                )
              })}
              {v.paths.length < 20 && (
                <Button type="button" variant="outline" size="sm"
                  onClick={() => onChange({ ...v, paths: [...v.paths, { path: '', recursive: true }] })}><Plus className="mr-1 h-4 w-4" /> Add folder</Button>
              )}
              {!v.iis_sites && v.paths.every((p) => !p.path.trim()) && <p className="text-xs text-warning">Name at least one folder, or watch the IIS sites.</p>}
            </div>
          </FormField>
          <FormField label="Leave out" hint="Comma-separated names or relative paths, * and ? allowed (for example *.log, App_Data\cache)">
            <Input value={v.exclude.join(', ')} aria-label="Leave out"
              onChange={(e) => onChange({ ...v, exclude: e.target.value.split(',').map((x) => x.trim()).filter(Boolean) })} />
          </FormField>
          <div className="grid gap-3 sm:grid-cols-3">
            <FormField label="Files per folder" hint="100–100,000">
              <Input type="number" min={100} max={100000} value={v.max_files}
                onChange={(e) => onChange({ ...v, max_files: Number(e.target.value) })} />
            </FormField>
            <FormField label="Hashing per minute (MiB)" hint="1–2,048">
              <Input type="number" min={1} max={2048} value={Math.round(v.hash_bytes_per_minute / MIB)}
                onChange={(e) => onChange({ ...v, hash_bytes_per_minute: Number(e.target.value) * MIB })} />
            </FormField>
            <FormField label="Largest file hashed (MiB)" hint="Larger files are compared by size and time">
              <Input type="number" min={1} max={1024} value={Math.max(1, Math.round(v.max_file_bytes / MIB))}
                onChange={(e) => onChange({ ...v, max_file_bytes: Number(e.target.value) * MIB })} />
            </FormField>
          </div>
        </div>
      )}
    </div>
  )
}
