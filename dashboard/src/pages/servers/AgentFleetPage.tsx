/** Agent Fleet: fleet-wide agent health, filtering and bulk operations
 *  (policy / update ring changes, diagnostics, certificate rotation). */

import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle, Ban, Bot, CheckCircle2, ChevronLeft, ChevronRight, Clock, CloudOff, CopyPlus,
  FileDown, HardDrive, Inbox, KeyRound, Plus, RefreshCw, Search, ShieldAlert, ShieldOff, Trash2,
  ArrowUpCircle, Hourglass, Radar, UserCheck, Wifi, WifiOff, X,
} from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, formatBytes, relativeTime } from '@/lib/utils'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Input } from '@/components/ui/Input'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/Select'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { SortableTh } from '@/components/ui/SortableTh'
import { useStableListRows } from '@/hooks/useStableListRows'
import { nextListSort } from '@/lib/listOrdering'
import { Skeleton } from '@/components/ui/Skeleton'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { Switch } from '@/components/ui/Switch'
import { toast } from '@/components/ui/Toast'
import { AgentStatusBadge, AuthorizationBadge, KpiTile, TagList } from '@/components/servers/shared'
import { DownloadAgentDialog } from '@/components/servers/DownloadAgentDialog'
import { LicenseCapacityNotice } from '@/components/license/LicenseCapacityNotice'
import type { AgentCollector, AgentItem, AgentPolicy, MonitoringProfile, UpdateRing } from '@/types/servers'

interface AgentFleetSummary {
  online: number
  stale: number
  offline: number
  disabled: number
  pending_authorization: number
  registration_conflicts: number
  /** Authorized agents still Enrolling past the limit (app.services.agent_collection). */
  enrolment_stalled?: number
  /** Agents older than the newest stable package of their platform. */
  outdated?: number
  /** Agents whose server has a collector reporting an error or delivering nothing. */
  collection_problems?: number
  latest_versions?: Record<string, string>
  total: number
  queue_depth: number
  spool_bytes: number
}

interface AgentFleetResponse {
  items: AgentItem[]
  total: number
  page: number
  page_size: number
  summary?: AgentFleetSummary
}

type BulkAction =
  | 'authorize'
  | 'revoke'
  | 'change_policy'
  | 'change_update_ring'
  | 'request_diagnostics'
  | 'rotate_certificate'
  | 'trigger_upgrade'
  | 'disable'
  | 'enable'
  | 'change_monitoring_profile'

type ConflictResolutionAction = 'replace' | 'register_clone' | 'block'

const BULK_ACTIONS: { value: BulkAction; label: string }[] = [
  { value: 'authorize', label: 'Authorize' },
  { value: 'revoke', label: 'Revoke authorization' },
  { value: 'change_policy', label: 'Change policy' },
  { value: 'change_update_ring', label: 'Change update ring' },
  { value: 'request_diagnostics', label: 'Request diagnostics' },
  { value: 'rotate_certificate', label: 'Rotate certificate' },
  { value: 'trigger_upgrade', label: 'Trigger upgrade' },
  { value: 'change_monitoring_profile', label: 'Change monitoring profile' },
  { value: 'disable', label: 'Disable' },
  { value: 'enable', label: 'Enable' },
]

interface BulkResult {
  ok: boolean
  affected: number
  // Agents the action could not be applied to, with the reason.
  skipped?: { agent_id: string; hostname: string | null; reason: string }[]
}

const MONITORING_PROFILES: { value: MonitoringProfile; label: string; short: string }[] = [
  { value: 'infrastructure', label: 'Server monitoring only', short: 'Server monitoring' },
  { value: 'combined', label: 'Server monitoring + APM', short: 'Server + APM' },
  { value: 'apm', label: 'APM only', short: 'APM only' },
]

/** Clocks off by more than this get a visible warning in the fleet table. */
const CLOCK_SKEW_WARN_S = 120

const STATUS_FILTERS = [
  { value: 'all', label: 'All statuses' },
  { value: 'online', label: 'Online' },
  { value: 'stale', label: 'Stale' },
  { value: 'offline', label: 'Offline' },
  { value: 'disabled', label: 'Disabled' },
  { value: 'error', label: 'Error' },
  { value: 'enrolling', label: 'Enrolling' },
  { value: 'stalled', label: 'Enrolment stalled' },
]

const COVERAGE_FILTERS = [
  { value: 'all', label: 'All coverage' },
  { value: 'collection', label: 'Collection problems' },
  { value: 'outdated', label: 'Outdated agents' },
]

/** Collectors that need attention, one line each, for a tooltip. */
function collectorProblems(collectors?: AgentCollector[]): string[] {
  return (collectors || [])
    .filter((c) => c.state === 'error' || c.state === 'late')
    .map((c) => c.state === 'error'
      ? `${c.label}: ${c.error || 'collection error'}`
      : `${c.label}: no data since ${c.last_received_at ? relativeTime(c.last_received_at) : 'a while'}`)
}

/** A clickable count tile (warning tone when above zero). */
function CoverageTile({ icon: Icon, label, value, sub, active, onClick }: {
  icon: React.ComponentType<{ className?: string }>
  label: string
  value: number
  sub: string
  active: boolean
  onClick: () => void
}) {
  if (value <= 0) return <KpiTile icon={Icon} label={label} value={0} sub={sub} />
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={`rounded-lg border p-3 text-left transition-colors ${active ? 'border-warning bg-warning/15' : 'border-warning/40 bg-warning/10 hover:bg-warning/15'}`}
    >
      <div className="flex items-center gap-2 text-xs font-medium text-warning">
        <Icon className="h-3.5 w-3.5" /> {label}
      </div>
      <div className="mt-1 text-xl font-semibold text-warning">{value}</div>
      <div className="text-xs text-warning/80">{sub}</div>
    </button>
  )
}

const AUTHORIZATION_FILTERS = [
  { value: 'all', label: 'All authorization' },
  { value: 'pending', label: 'Awaiting authorization' },
  { value: 'authorized', label: 'Authorized' },
  { value: 'revoked', label: 'Revoked' },
  { value: 'conflict', label: 'Registration conflicts' },
]

const PLATFORM_FILTERS = [
  { value: 'all', label: 'All platforms' },
  { value: 'windows', label: 'Windows' },
  { value: 'linux', label: 'Linux' },
  { value: 'macos', label: 'macOS' },
]

const RING_FILTERS = [
  { value: 'all', label: 'All rings' },
  { value: 'canary', label: 'Canary' },
  { value: 'beta', label: 'Beta' },
  { value: 'stable', label: 'Stable' },
  { value: 'pinned', label: 'Pinned' },
]

const UPDATE_RINGS: UpdateRing[] = ['canary', 'beta', 'stable', 'pinned']

const COLS = 13

const PAGE_SIZE = 50

export function AgentFleetPage() {
  const qc = useQueryClient()
  const [params, setParams] = useSearchParams()
  const [qDraft, setQDraft] = useState(params.get('q') || '')
  const q = params.get('q') || ''
  const sortColumns = ['hostname', 'platform', 'version', 'status', 'authorization', 'policy', 'update_ring', 'last_heartbeat_at', 'monitoring', 'queue_depth', 'spool_bytes', 'last_ip']
  const sort = sortColumns.includes(params.get('sort') || '') ? params.get('sort')! : 'match'
  const order = params.get('order') === 'desc' ? 'desc' : 'asc'
  const changeSort = (column: string) => {
    const chosen = nextListSort(sort === 'match' && !q ? 'hostname' : sort, order, column)
    setParams(prev => {
      const next = new URLSearchParams(prev)
      next.set('sort', chosen.sort)
      next.set('order', chosen.order)
      return next
    }, { replace: true })
  }
  useEffect(() => { setQDraft(q) }, [q])
  const [status, setStatus] = useState('all')
  const [platform, setPlatform] = useState('all')
  const [ring, setRing] = useState('all')
  const [authFilter, setAuthFilter] = useState('all')
  const [coverage, setCoverage] = useState('all')
  const [page, setPage] = useState(1)
  const [deployOpen, setDeployOpen] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [bulkAction, setBulkAction] = useState<BulkAction>('request_diagnostics')
  const [bulkPolicy, setBulkPolicy] = useState('')
  const [bulkRing, setBulkRing] = useState<UpdateRing>('stable')
  const [bulkVersion, setBulkVersion] = useState('')
  const [bulkProfile, setBulkProfile] = useState<MonitoringProfile>('infrastructure')
  const [bulkRemoveInstrumentation, setBulkRemoveInstrumentation] = useState(false)
  const [confirmProfile, setConfirmProfile] = useState(false)
  const [confirmDisable, setConfirmDisable] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<AgentItem | null>(null)
  const [cloneDecision, setCloneDecision] = useState<{ agent: AgentItem; action: 'replace_original' | 'block' } | null>(null)
  const [revokeTarget, setRevokeTarget] = useState<AgentItem | null>(null)
  const [conflictTarget, setConflictTarget] = useState<AgentItem | null>(null)
  const [conflictAction, setConflictAction] = useState<ConflictResolutionAction>('register_clone')
  const [cloneDisplayName, setCloneDisplayName] = useState('')
  const [authorizeClone, setAuthorizeClone] = useState(false)
  const [confirmBulkRevoke, setConfirmBulkRevoke] = useState(false)
  const [pendingRow, setPendingRow] = useState<string | null>(null)

  // Debounce the search box so we don't fire a request per keystroke.
  useEffect(() => {
    if (qDraft.trim() === q) return
    const t = setTimeout(() => {
      setParams(prev => {
        const next = new URLSearchParams(prev)
        if (qDraft.trim()) next.set('q', qDraft.trim()); else next.delete('q')
        return next
      }, { replace: true })
    }, 300)
    return () => clearTimeout(t)
  }, [qDraft, q, setParams])
  // Filters change the result set — page and selection no longer apply.
  useEffect(() => {
    setPage(1)
    setSelected(new Set())
  }, [q, status, platform, ring, authFilter])
  useEffect(() => {
    if (!conflictTarget) return
    const hostname = conflictTarget.registration_conflict_hostname || conflictTarget.hostname || 'Cloned server'
    const ip = conflictTarget.registration_conflict_ip
    setConflictAction('register_clone')
    setCloneDisplayName(`${hostname} (clone${ip ? ` ${ip}` : ''})`)
    setAuthorizeClone(false)
  }, [conflictTarget])

  const { data, isLoading, isError, error } = useQuery<AgentFleetResponse>({
    queryKey: ['agent-fleet', q, status, platform, ring, authFilter, coverage, page, sort, order],
    queryFn: async () =>
      (await api.get('/agent-fleet', {
        params: {
          status: status === 'all' ? '' : status,
          platform: platform === 'all' ? '' : platform,
          update_ring: ring === 'all' ? '' : ring,
          authorization: authFilter === 'all' ? '' : authFilter,
          version: coverage === 'outdated' ? 'outdated' : '',
          collection: coverage === 'collection' ? 'problem' : '',
          q,
          sort,
          order,
          page,
          page_size: PAGE_SIZE,
        },
      })).data,
    refetchInterval: selected.size ? false : 15_000,
    refetchOnWindowFocus: selected.size === 0,
    refetchOnReconnect: selected.size === 0,
  })

  const { data: policies } = useQuery<AgentPolicy[]>({
    queryKey: ['agent-policies'],
    queryFn: async () => (await api.get('/agent-policies')).data.items,
  })

  const items = useStableListRows(data?.items || [], row => row.id, selected.size > 0, JSON.stringify([q, status, platform, ring, authFilter, coverage, page, sort, order]))
  // Upgrades install a package this appliance serves, so offer exactly the
  // published versions for the selection, newest first.
  const { data: packageList } = useQuery<{ items: { platform: string; version: string; signed?: boolean; channel: string; arch: string; flavor: string }[] }>({
    queryKey: ['agent-packages'],
    queryFn: async () => (await api.get('/agent-fleet/packages')).data,
    enabled: bulkAction === 'trigger_upgrade',
  })
  const targets = items.filter(agent => selected.has(agent.id))
  const linuxTargets = targets.filter(agent => agent.platform === 'linux')
  const needsBootstrap = linuxTargets.filter(agent => !agent.capabilities?.includes('linux_self_update_v1'))
  const publishedVersions = Array.from(new Set(
    (packageList?.items ?? []).filter(p =>
      p.channel === 'stable' && p.arch === 'amd64' && targets.some(agent =>
        agent.platform === p.platform && (p.platform === 'linux'
          ? p.signed && p.flavor === 'full'
          : p.platform === 'windows' && (agent.package_flavor || 'full') === p.flavor)
      )).map((p) => p.version),
  )).sort(compareVersionsDesc)
  useEffect(() => {
    if (bulkAction === 'trigger_upgrade' && publishedVersions.length > 0 && !publishedVersions.includes(bulkVersion)) {
      setBulkVersion(publishedVersions[0])
    }
  }, [bulkAction, publishedVersions.join(','), bulkVersion])

  const total = data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const hasFilters = q !== '' || status !== 'all' || platform !== 'all'
    || ring !== 'all' || authFilter !== 'all' || coverage !== 'all'

  // Fleet-wide KPIs from the backend summary — never from the visible page,
  // which is filtered and capped at PAGE_SIZE.
  const summary = data?.summary
  const online = summary?.online ?? 0
  const down = (summary?.offline ?? 0) + (summary?.stale ?? 0)
  const pendingAuth = summary?.pending_authorization ?? 0
  const registrationConflicts = summary?.registration_conflicts ?? 0
  const queueBacklog = summary?.queue_depth ?? 0
  const spoolTotal = summary?.spool_bytes ?? 0
  const fleetTotal = summary?.total ?? total
  const stalled = summary?.enrolment_stalled ?? 0
  const outdated = summary?.outdated ?? 0
  const collectionProblems = summary?.collection_problems ?? 0

  // ---- selection ----
  const toggleOne = (id: string) => setSelected((s) => {
    const n = new Set(s)
    if (n.has(id)) n.delete(id); else n.add(id)
    return n
  })
  const pageIds = items.map((a) => a.id)
  const allSelected = pageIds.length > 0 && pageIds.every((id) => selected.has(id))
  const toggleAll = () => setSelected((s) => {
    const n = new Set(s)
    if (allSelected) pageIds.forEach((id) => n.delete(id)); else pageIds.forEach((id) => n.add(id))
    return n
  })
  const clearSelection = () => setSelected(new Set())

  // ---- mutations ----
  const invalidate = () => qc.invalidateQueries({ queryKey: ['agent-fleet'] })

  const authorize = useMutation({
    mutationFn: async (id: string) => { setPendingRow(id); return api.post(`/agent-fleet/${id}/authorize`) },
    onSuccess: () => {
      toast.success('Agent authorized', 'It will receive its API key on the next check-in')
      invalidate()
    },
    onError: (e) => toast.error('Authorization failed', apiErrorMessage(e)),
    onSettled: () => setPendingRow(null),
  })

  const revoke = useMutation({
    mutationFn: async (id: string) => api.post(`/agent-fleet/${id}/revoke`),
    onSuccess: () => {
      toast.success('Authorization revoked', "The agent's API key no longer authenticates")
      invalidate()
    },
    onError: (e) => toast.error('Revoke failed', apiErrorMessage(e)),
  })

  const requestDiagnostics = useMutation({
    mutationFn: async (id: string) => { setPendingRow(id); return api.post(`/agent-fleet/${id}/request-diagnostics`) },
    onSuccess: () => {
      toast.success('Diagnostics requested', 'The agent will upload a support bundle on its next check-in')
      invalidate()
    },
    onError: (e) => toast.error('Diagnostics request failed', apiErrorMessage(e)),
    onSettled: () => setPendingRow(null),
  })

  const rotateCertificate = useMutation({
    mutationFn: async (id: string) => { setPendingRow(id); return api.post(`/agent-fleet/${id}/rotate-certificate`) },
    onSuccess: () => {
      toast.success('Certificate rotation requested')
      invalidate()
    },
    onError: (e) => toast.error('Certificate rotation failed', apiErrorMessage(e)),
    onSettled: () => setPendingRow(null),
  })

  const deleteAgent = useMutation({
    mutationFn: async (id: string) => api.delete(`/agent-fleet/${id}`),
    onSuccess: () => {
      toast.success('Agent removed', 'Its host and APM credentials were revoked; the host can re-enroll with a new token')
      invalidate()
    },
    onError: (e) => toast.error('Agent removal failed', apiErrorMessage(e)),
  })

  const decideClone = useMutation({
    mutationFn: async ({ agent, action }: { agent: AgentItem; action: 'replace_original' | 'block' }) => {
      setPendingRow(agent.id)
      return api.post(`/agent-fleet/${agent.id}/clone-decision`, { action })
    },
    onSuccess: (_response, variables) => {
      if (variables.action === 'replace_original') {
        toast.success('Accepted as a reinstall', 'The installation takes over the original agent on its next check-in')
      } else {
        toast.success('Installation blocked', 'The original agent is unchanged; this installation cannot register')
      }
      invalidate()
    },
    onError: (e) => toast.error('Could not apply the decision', apiErrorMessage(e)),
    onSettled: () => setPendingRow(null),
  })

  const resolveConflict = useMutation({
    mutationFn: async ({
      agent, action, displayName, authorizeImmediately,
    }: {
      agent: AgentItem
      action: ConflictResolutionAction
      displayName?: string
      authorizeImmediately?: boolean
    }) => {
      if (!agent.registration_conflict_revision) {
        throw new Error('Registration candidate is missing its review revision; refresh and try again')
      }
      setPendingRow(agent.id)
      return api.post(`/agent-fleet/${agent.id}/resolve-registration-conflict`, {
        conflict_revision: agent.registration_conflict_revision,
        action,
        display_name: action === 'register_clone' ? displayName?.trim() || undefined : undefined,
        authorize: action === 'register_clone' && Boolean(authorizeImmediately),
      })
    },
    onSuccess: (_response, variables) => {
      if (variables.action === 'register_clone') {
        toast.success(
          'Clone registered separately',
          variables.authorizeImmediately
            ? 'A new server identity was created and authorized; the clone will adopt it on retry'
            : 'A new server identity was created and is awaiting authorization',
        )
      } else if (variables.action === 'block') {
        toast.success('Candidate blocked', 'The current agent remains active and this installation cannot claim it')
      } else {
        toast.success('Replacement accepted', 'The waiting agent will receive a fresh key on its next retry')
      }
      setConflictTarget(null)
      invalidate()
    },
    onError: (e) => {
      toast.error('Could not resolve registration conflict', apiErrorMessage(e))
      invalidate()
    },
    onSettled: () => setPendingRow(null),
  })

  const bulk = useMutation({
    mutationFn: async () => {
      const body: {
        agent_ids: string[]
        action: BulkAction
        policy_id?: string
        update_ring?: UpdateRing
        target_version?: string
        monitoring_profile?: MonitoringProfile
        remove_instrumentation?: boolean
      } = { agent_ids: Array.from(selected), action: bulkAction }
      if (bulkAction === 'change_policy') body.policy_id = bulkPolicy
      if (bulkAction === 'change_update_ring') body.update_ring = bulkRing
      if (bulkAction === 'trigger_upgrade' && bulkVersion.trim()) body.target_version = bulkVersion.trim()
      if (bulkAction === 'change_monitoring_profile') {
        body.monitoring_profile = bulkProfile
        body.remove_instrumentation = bulkProfile === 'infrastructure' && bulkRemoveInstrumentation
      }
      return (await api.post<BulkResult>('/agent-fleet/bulk', body)).data
    },
    onSuccess: (result) => {
      const label = BULK_ACTIONS.find((a) => a.value === bulkAction)?.label || 'Action'
      const affected = result?.affected ?? selected.size
      const skipped = result?.skipped ?? []
      if (affected > 0) toast.success(`${label} applied to ${affected} agent${affected === 1 ? '' : 's'}`)
      if (skipped.length > 0) {
        // Agents that cannot take the action are named with the reason, so
        // the operator knows what to fix (usually: upgrade the agent first).
        toast.error(
          `${skipped.length} agent${skipped.length === 1 ? ' was' : 's were'} skipped`,
          skipped.slice(0, 3).map((s) => `${s.hostname || 'Agent'}: ${s.reason}`).join(' · ')
            + (skipped.length > 3 ? ` (+${skipped.length - 3} more)` : ''),
        )
      }
      setConfirmProfile(false)
      invalidate()
      clearSelection()
      setConfirmDisable(false)
      setConfirmBulkRevoke(false)
    },
    onError: (e) => toast.error('Bulk action failed', apiErrorMessage(e)),
  })

  const applyBulk = () => {
    if (bulkAction === 'change_monitoring_profile') {
      setConfirmProfile(true)
      return
    }
    if (bulkAction === 'disable') {
      setConfirmDisable(true)
      return
    }
    if (bulkAction === 'revoke') {
      setConfirmBulkRevoke(true)
      return
    }
    bulk.mutate()
  }
  const applyDisabled =
    bulk.isPending || selected.size === 0
    || (bulkAction === 'change_policy' && !bulkPolicy)
    || (bulkAction === 'trigger_upgrade' && !publishedVersions.includes(bulkVersion))

  return (
    <div className="space-y-4">
      {/* header */}
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold tracking-tight">
            <Bot className="h-5 w-5 text-primary" />
            Agent Fleet
          </h1>
          <p className="text-xs text-muted">
            {fleetTotal} agent{fleetTotal === 1 ? '' : 's'} enrolled
            {hasFilters && total !== fleetTotal ? ` · ${total} matching filters` : ''}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button onClick={() => setDeployOpen(true)}>
            <Plus className="h-4 w-4" />
            Download agent
          </Button>
        </div>
      </div>

      {/* New machines enrolling or being authorized each need a license node. */}
      <LicenseCapacityNotice />

      {/* KPIs */}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
        <KpiTile icon={Wifi} label="Online" value={online} tone="success" />
        <KpiTile icon={WifiOff} label="Offline / Stale" value={down} tone="danger" />
        {pendingAuth > 0 ? (
          <button
            type="button"
            onClick={() => setAuthFilter('pending')}
            className="rounded-lg border border-warning/40 bg-warning/10 p-3 text-left transition-colors hover:bg-warning/15"
          >
            <div className="flex items-center gap-2 text-xs font-medium text-warning">
              <ShieldAlert className="h-3.5 w-3.5" /> Awaiting authorization
            </div>
            <div className="mt-1 text-xl font-semibold text-warning">{pendingAuth}</div>
            <div className="text-xs text-warning/80">click to review</div>
          </button>
        ) : (
          <KpiTile icon={UserCheck} label="Awaiting authorization" value={0} />
        )}
        {registrationConflicts > 0 ? (
          <button
            type="button"
            onClick={() => setAuthFilter('conflict')}
            className="rounded-lg border border-danger/40 bg-danger/10 p-3 text-left transition-colors hover:bg-danger/15"
          >
            <div className="flex items-center gap-2 text-xs font-medium text-danger">
              <AlertTriangle className="h-3.5 w-3.5" /> Registration conflicts
            </div>
            <div className="mt-1 text-xl font-semibold text-danger">{registrationConflicts}</div>
            <div className="text-xs text-danger/80">click to review</div>
          </button>
        ) : (
          <KpiTile icon={RefreshCw} label="Registration conflicts" value={0} />
        )}
        <KpiTile icon={Inbox} label="Queue backlog" value={queueBacklog.toLocaleString()} sub="pending batches" tone="info" />
        <KpiTile icon={HardDrive} label="Spool size" value={formatBytes(spoolTotal)} sub="buffered on disk" />
      </div>

      {/* Coverage: what the fleet is not collecting (NemesIIS plan, Phase 0). */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <CoverageTile icon={Hourglass} label="Enrolment stalled" value={stalled}
          sub="authorized, still enrolling" active={status === 'stalled'}
          onClick={() => { setStatus(status === 'stalled' ? 'all' : 'stalled'); setPage(1) }} />
        <CoverageTile icon={Radar} label="Collection problems" value={collectionProblems}
          sub="a collector failing or silent" active={coverage === 'collection'}
          onClick={() => { setCoverage(coverage === 'collection' ? 'all' : 'collection'); setPage(1) }} />
        <CoverageTile icon={ArrowUpCircle} label="Outdated agents" value={outdated}
          sub={summary?.latest_versions && Object.keys(summary.latest_versions).length
            ? `newest ${Object.entries(summary.latest_versions).map(([pl, v]) => `${pl} ${v}`).join(', ')}`
            : 'older than the newest package'}
          active={coverage === 'outdated'}
          onClick={() => { setCoverage(coverage === 'outdated' ? 'all' : 'outdated'); setPage(1) }} />
      </div>

      <Card>
        <CardContent className="space-y-3 pt-4">
          {/* filter bar */}
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative min-w-[220px] flex-1">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted" />
              <Input
                className="pl-8"
                placeholder="Search hostname, server, IP…"
                aria-label="Search agents"
                value={qDraft}
                onChange={(e) => setQDraft(e.target.value)}
              />
            </div>
            <Select value={status} onValueChange={setStatus}>
              <SelectTrigger className="w-[150px]"><SelectValue /></SelectTrigger>
              <SelectContent>
                {STATUS_FILTERS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
              </SelectContent>
            </Select>
            <Select value={platform} onValueChange={setPlatform}>
              <SelectTrigger className="w-[150px]"><SelectValue /></SelectTrigger>
              <SelectContent>
                {PLATFORM_FILTERS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
              </SelectContent>
            </Select>
            <Select value={ring} onValueChange={setRing}>
              <SelectTrigger className="w-[130px]"><SelectValue /></SelectTrigger>
              <SelectContent>
                {RING_FILTERS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
              </SelectContent>
            </Select>
            <Select value={authFilter} onValueChange={setAuthFilter}>
              <SelectTrigger className="w-[190px]"><SelectValue /></SelectTrigger>
              <SelectContent>
                {AUTHORIZATION_FILTERS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
              </SelectContent>
            </Select>
            <Select value={coverage} onValueChange={(v) => { setCoverage(v); setPage(1) }}>
              <SelectTrigger className="w-[180px]" aria-label="Coverage"><SelectValue /></SelectTrigger>
              <SelectContent>
                {COVERAGE_FILTERS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>

          {/* bulk action bar */}
          <div className="flex items-center gap-3 text-xs text-muted" role="status">
            {selected.size > 0 && <span>Live refresh paused while agents are selected.</span>}
            {sort !== 'match' && <button type="button" className="text-primary hover:underline" onClick={() => setParams(prev => { const next = new URLSearchParams(prev); next.delete('sort'); next.delete('order'); return next }, { replace: true })}>Reset sort</button>}
          </div>
          {selected.size > 0 && (
            <div className="sticky top-2 z-10 flex flex-wrap items-center gap-2 rounded-md border border-primary/30 bg-surface px-3 py-2 text-xs shadow-sm">
              <span className="font-medium text-primary">{selected.size} selected</span>
              <Select value={bulkAction} onValueChange={(v) => { setBulkAction(v as BulkAction); setBulkPolicy(''); setBulkVersion('') }}>
                <SelectTrigger className="h-8 w-[180px]"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {BULK_ACTIONS.map((a) => <SelectItem key={a.value} value={a.value}>{a.label}</SelectItem>)}
                </SelectContent>
              </Select>
              {bulkAction === 'change_policy' && (
                <Select value={bulkPolicy} onValueChange={setBulkPolicy}>
                  <SelectTrigger className="h-8 w-[180px]"><SelectValue placeholder="Select policy…" /></SelectTrigger>
                  <SelectContent>
                    {(policies || []).map((p) => <SelectItem key={p.id} value={p.id}>{p.name}</SelectItem>)}
                  </SelectContent>
                </Select>
              )}
              {bulkAction === 'change_update_ring' && (
                <Select value={bulkRing} onValueChange={(v) => setBulkRing(v as UpdateRing)}>
                  <SelectTrigger className="h-8 w-[130px]"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {UPDATE_RINGS.map((r) => <SelectItem key={r} value={r} className="capitalize">{r}</SelectItem>)}
                  </SelectContent>
                </Select>
              )}
              {linuxTargets.length > 0 && (bulkAction === 'trigger_upgrade' || bulkAction === 'change_update_ring') && (
                <span className="text-xs text-muted">
                  Linux stable updates automatically. Pinned requires a manual upgrade.
                  {needsBootstrap.length > 0 && ' Rerun the Linux installer once on older agents.'}
                </span>
              )}
              {bulkAction === 'trigger_upgrade' && (
                publishedVersions.length > 0 ? (
                  <Select value={bulkVersion} onValueChange={setBulkVersion}>
                    <SelectTrigger className="h-8 w-[150px]" title="Versions published on this appliance">
                      <SelectValue placeholder="Version" />
                    </SelectTrigger>
                    <SelectContent>
                      {publishedVersions.map((v, i) => (
                        <SelectItem key={v} value={v}>{v}{i === 0 ? ' (latest)' : ''}</SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : (
                  <span className="text-xs text-muted">
                    No matching package is published on this appliance.
                  </span>
                )
              )}
              {bulkAction === 'change_monitoring_profile' && (
                <>
                  <Select value={bulkProfile} onValueChange={(v) => setBulkProfile(v as MonitoringProfile)}>
                    <SelectTrigger className="h-8 w-[200px]"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      {MONITORING_PROFILES.map((p) => <SelectItem key={p.value} value={p.value}>{p.label}</SelectItem>)}
                    </SelectContent>
                  </Select>
                  {bulkProfile === 'infrastructure' && (
                    <label className="flex cursor-pointer items-center gap-1.5 text-xs text-muted" title="Applications ZenPlus instrumented are restored to their original settings, which restarts them">
                      <input
                        type="checkbox"
                        className="h-3.5 w-3.5 cursor-pointer accent-primary"
                        checked={bulkRemoveInstrumentation}
                        onChange={(e) => setBulkRemoveInstrumentation(e.target.checked)}
                      />
                      Also remove APM instrumentation (restarts those apps)
                    </label>
                  )}
                </>
              )}
              <Button size="sm" onClick={applyBulk} disabled={applyDisabled}>
                {bulk.isPending ? 'Applying…' : 'Apply'}
              </Button>
              <button onClick={clearSelection} className="ml-auto flex items-center gap-1 text-muted hover:text-text">
                Clear <X className="h-3 w-3" />
              </button>
            </div>
          )}

          {/* table / empty state */}
          {!isLoading && items.length === 0 && !hasFilters ? (
            <div className="flex flex-col items-center justify-center gap-3 py-16 text-center">
              <Bot className="h-10 w-10 text-muted" />
              <div>
                <div className="text-sm font-medium">No agents enrolled yet</div>
                <p className="text-xs text-muted">Deploy the monitoring agent to a server to see it here.</p>
              </div>
              <Button onClick={() => setDeployOpen(true)}>
                <Plus className="h-4 w-4" />
                Download agent
              </Button>
            </div>
          ) : (
            <div className="overflow-hidden rounded-md border border-border">
              <Table>
                <THead className="bg-surface2/50">
                  <Tr>
                    <Th className="w-8">
                      <input
                        type="checkbox"
                        className="h-3.5 w-3.5 cursor-pointer accent-primary"
                        checked={allSelected}
                        onChange={toggleAll}
                        title="Select all"
                      />
                    </Th>
                    <SortableTh column="hostname" label="Hostname" sort={sort === 'match' && !q ? 'hostname' : sort} order={order} onSort={changeSort} />
                    <SortableTh column="platform" label="Platform" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="version" label="Version" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="status" label="Status" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="authorization" label="Authorization" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="policy" label="Policy" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="update_ring" label="Ring" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="last_heartbeat_at" label="Heartbeat" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="monitoring" label="Monitoring" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="queue_depth" label="Queue" sort={sort} order={order} onSort={changeSort} />
                    <SortableTh column="last_ip" label="Last IP" sort={sort} order={order} onSort={changeSort} />
                    <Th className="w-28 text-right">Actions</Th>
                  </Tr>
                </THead>
                <TBody>
                  {isLoading &&
                    Array.from({ length: 3 }).map((_, i) => (
                      <Tr key={i}>
                        <Td colSpan={COLS}><Skeleton className="h-5 w-full" /></Td>
                      </Tr>
                    ))}
                  {!isLoading && isError && (
                    <Tr>
                      <Td colSpan={COLS}>
                        <div className="flex flex-col items-center gap-2 py-10 text-center">
                          <CloudOff className="h-8 w-8 text-danger/60" />
                          <div className="text-sm font-medium">Could not load the agent fleet</div>
                          <div className="text-xs text-muted">{apiErrorMessage(error)}</div>
                        </div>
                      </Td>
                    </Tr>
                  )}
                  {!isLoading && items.map((agent) => (
                    <Tr
                      key={agent.id}
                      className={selected.has(agent.id) ? 'bg-primary/5' : agent.registration_conflict ? 'bg-danger/5' : undefined}
                    >
                      <Td>
                        <input
                          type="checkbox"
                          className="h-3.5 w-3.5 cursor-pointer accent-primary"
                          checked={selected.has(agent.id)}
                          aria-label={`Select ${agent.hostname || agent.id}`}
                          onChange={() => toggleOne(agent.id)}
                        />
                      </Td>
                      <Td>
                        <div className="font-medium">{agent.hostname || agent.agent_uid}</div>
                        {agent.server_id && agent.server_name && (
                          <Link to={`/servers/${agent.server_id}`} className="text-xs text-primary hover:underline">
                            {agent.server_name}
                          </Link>
                        )}
                        {agent.tags.length > 0 && <TagList tags={agent.tags} max={2} />}
                      </Td>
                      <Td className="text-xs capitalize text-muted">{agent.platform}</Td>
                      <Td className="font-mono text-xs">
                        {agent.version || '—'}
                        {agent.desired_version && agent.desired_version !== agent.version && (
                          <span className="ml-1 text-muted" title={`Update pending to ${agent.desired_version}`}>
                            → {agent.desired_version}
                          </span>
                        )}
                        <AgentUpdateBadge agent={agent} />
                        {agent.version_state === 'outdated' && (
                          <Badge variant="warning" className="ml-1" title={`The newest ${agent.platform} agent is ${agent.latest_version}. Older agents lack newer collection features.`}>
                            Outdated
                          </Badge>
                        )}
                      </Td>
                      <Td>
                        <div className="flex items-center gap-1.5">
                          <AgentStatusBadge status={agent.status} />
                          {agent.config_apply_error && (
                            <span title={agent.config_apply_error}>
                              <AlertTriangle className="h-3.5 w-3.5 text-warning" />
                            </span>
                          )}
                          {agent.enrolment_stalled && (
                            <Badge variant="warning" title={`Authorized but still enrolling${agent.enrolling_since ? ` since ${relativeTime(agent.enrolling_since)}` : ''}. Check that the agent can reach the appliance, and its log.`}>
                              <Hourglass className="h-3 w-3" /> Stalled
                            </Badge>
                          )}
                          {collectorProblems(agent.collectors).length > 0 && (
                            <span title={`Collection problems:\n${collectorProblems(agent.collectors).join('\n')}`} aria-label="Collection problems">
                              <Radar className="h-3.5 w-3.5 text-warning" />
                            </span>
                          )}
                          {agent.clock_skew_at !== null && Math.abs(agent.clock_skew_s || 0) > CLOCK_SKEW_WARN_S && (
                            <span title={`Host clock is off by ${Math.round(Math.abs(agent.clock_skew_s) / 60)} min — metric timestamps are being corrected at ingest. Fix the host's clock/NTP.`}>
                              <Clock className="h-3.5 w-3.5 text-warning" />
                            </span>
                          )}
                        </div>
                      </Td>
                      <Td>
                        <div className="flex flex-col items-start gap-1">
                          <AuthorizationBadge state={agent.authorization_state} source={agent.authorization_source} />
                          {agent.clone_of_hostname && (
                            <Badge
                              variant={agent.authorization_state === 'pending' ? 'info' : 'outline'}
                              title={`This installation reported the agent identity of ${agent.clone_of_hostname} (typically a VM cloned from a template). Approving it registers it as a separate machine.`}
                            >
                              <CopyPlus className="h-3 w-3" /> Clone of {agent.clone_of_hostname}
                            </Badge>
                          )}
                          {agent.registration_conflict && (
                            <Badge
                              variant="danger"
                              title={`A different installation retried ${agent.registration_conflict_attempts} time(s)${agent.registration_conflict_ip ? ` from ${agent.registration_conflict_ip}` : ''}`}
                            >
                              <AlertTriangle className="h-3 w-3" /> Registration conflict
                            </Badge>
                          )}
                        </div>
                      </Td>
                      <Td className="text-xs">{agent.policy_name || '—'}</Td>
                      <Td>
                        <Badge variant="outline" className="capitalize">{agent.update_ring}</Badge>
                        {agent.platform === 'linux' && (
                          <div className="mt-1 text-xs text-muted">
                            {!agent.capabilities?.includes('linux_self_update_v1')
                              ? 'Installer required'
                              : agent.update_ring === 'stable' ? 'Automatic' : 'Manual'}
                          </div>
                        )}
                      </Td>
                      <Td className="text-xs text-muted">{relativeTime(agent.last_heartbeat_at)}</Td>
                      <Td>
                        <MonitoringProfileLine agent={agent} />
                        {agent.monitoring_profile !== 'infrastructure' && <AgentApmStatusBadge status={agent.apm_status} />}
                      </Td>
                      <Td>
                        <div className="text-xs tabular-nums">{agent.queue_depth.toLocaleString()}</div>
                        <div className="text-xs tabular-nums text-muted">{formatBytes(agent.spool_bytes)}</div>
                      </Td>
                      <Td className="font-mono text-xs text-muted">{agent.last_ip || '—'}</Td>
                      <Td>
                        <div className="flex justify-end gap-0.5">
                          {agent.registration_conflict ? (
                            <Button
                              variant="ghost" size="icon" className="h-7 w-7 text-danger hover:text-danger"
                              onClick={() => setConflictTarget(agent)}
                              disabled={pendingRow === agent.id}
                              title="Review and accept the replacement installation"
                            >
                              <RefreshCw className="h-3.5 w-3.5" />
                            </Button>
                          ) : agent.authorization_state === 'authorized' ? (
                            <>
                              <Button
                                variant="ghost" size="icon" className="h-7 w-7"
                                onClick={() => requestDiagnostics.mutate(agent.id)}
                                disabled={pendingRow === agent.id}
                                title="Request diagnostics"
                              >
                                <FileDown className="h-3.5 w-3.5" />
                              </Button>
                              <Button
                                variant="ghost" size="icon" className="h-7 w-7"
                                onClick={() => rotateCertificate.mutate(agent.id)}
                                disabled={pendingRow === agent.id}
                                title="Rotate certificate"
                              >
                                <KeyRound className="h-3.5 w-3.5" />
                              </Button>
                              <Button
                                variant="ghost" size="icon" className="h-7 w-7 text-muted hover:text-danger"
                                onClick={() => setRevokeTarget(agent)}
                                title="Revoke authorization"
                              >
                                <ShieldOff className="h-3.5 w-3.5" />
                              </Button>
                            </>
                          ) : (
                            <>
                              <Button
                                variant="ghost" size="icon" className="h-7 w-7 text-warning hover:text-warning"
                                onClick={() => authorize.mutate(agent.id)}
                                disabled={pendingRow === agent.id}
                                title={agent.authorization_state === 'revoked'
                                  ? 'Re-authorize agent'
                                  : agent.clone_of_hostname ? 'Approve as a separate machine' : 'Authorize agent'}
                              >
                                <CheckCircle2 className="h-3.5 w-3.5" />
                              </Button>
                              {agent.clone_of_hostname && agent.authorization_state === 'pending' && (
                                <>
                                  <Button
                                    variant="ghost" size="icon" className="h-7 w-7"
                                    onClick={() => setCloneDecision({ agent, action: 'replace_original' })}
                                    disabled={pendingRow === agent.id}
                                    title={`Not a clone — this is a reinstall of ${agent.clone_of_hostname}`}
                                  >
                                    <RefreshCw className="h-3.5 w-3.5" />
                                  </Button>
                                  <Button
                                    variant="ghost" size="icon" className="h-7 w-7 text-muted hover:text-danger"
                                    onClick={() => setCloneDecision({ agent, action: 'block' })}
                                    disabled={pendingRow === agent.id}
                                    title="Block this installation"
                                  >
                                    <Ban className="h-3.5 w-3.5" />
                                  </Button>
                                </>
                              )}
                            </>
                          )}
                          <Button
                            variant="ghost" size="icon" className="h-7 w-7 text-muted hover:text-danger"
                            onClick={() => setDeleteTarget(agent)}
                            title="Remove agent"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        </div>
                      </Td>
                    </Tr>
                  ))}
                  {!isLoading && items.length === 0 && hasFilters && (
                    <Tr>
                      <Td colSpan={COLS} className="py-12 text-center text-muted">
                        No agents match the current filters.
                      </Td>
                    </Tr>
                  )}
                </TBody>
              </Table>
              {pages > 1 && (
                <div className="flex items-center justify-between border-t border-border px-4 py-2 text-xs text-muted">
                  <span>Page {page} of {pages} · {total} agents</span>
                  <div className="flex items-center gap-1">
                    <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>
                      <ChevronLeft className="h-3.5 w-3.5" />
                    </Button>
                    <Button variant="outline" size="sm" disabled={page >= pages} onClick={() => setPage(page + 1)}>
                      <ChevronRight className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </div>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      <DownloadAgentDialog open={deployOpen} onOpenChange={setDeployOpen} />
      <Dialog open={Boolean(conflictTarget)} onOpenChange={(o) => { if (!o && !resolveConflict.isPending) setConflictTarget(null) }}>
        <DialogContent className="max-h-[90vh] max-w-2xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-danger" /> Resolve registration conflict
            </DialogTitle>
            <DialogDescription>
              Two installations reported the same stable agent identity. Review both endpoints and choose the intended outcome.
            </DialogDescription>
          </DialogHeader>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="rounded-lg border border-border bg-surface2 p-3">
              <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">Current installation</div>
              <div className="font-medium text-text">{conflictTarget?.hostname || conflictTarget?.agent_uid}</div>
              <div className="mt-1 space-y-1 text-xs text-muted">
                <div>IP <span className="font-mono text-text">{conflictTarget?.last_ip || 'Unknown'}</span></div>
                <div>Version <span className="font-mono text-text">{conflictTarget?.version || 'Unknown'}</span></div>
                <div>Status <span className="text-text">{conflictTarget?.status || 'Unknown'}</span></div>
              </div>
            </div>
            <div className="rounded-lg border border-danger/35 bg-danger/5 p-3">
              <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-danger">Conflicting installation</div>
              <div className="font-medium text-text">{conflictTarget?.registration_conflict_hostname || 'Unknown host'}</div>
              <div className="mt-1 space-y-1 text-xs text-muted">
                <div>IP <span className="font-mono text-text">{conflictTarget?.registration_conflict_ip || 'Unknown'}</span></div>
                <div>Version <span className="font-mono text-text">{conflictTarget?.registration_conflict_version || 'Unknown'}</span></div>
                <div>Attempts <span className="text-text">{conflictTarget?.registration_conflict_attempts || 0}</span></div>
                {conflictTarget?.registration_conflict_at && <div>Latest retry <span className="text-text">{relativeTime(conflictTarget.registration_conflict_at)}</span></div>}
              </div>
            </div>
          </div>

          <div className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-xs text-muted">
            IP addresses are informational. The conflict is based on a duplicated agent identity with a different protected installation secret, which commonly happens after cloning a VM.
          </div>

          <div className="space-y-2">
            <div className="text-sm font-medium text-text">Choose an outcome</div>
            <button
              type="button"
              onClick={() => setConflictAction('register_clone')}
              className={`w-full rounded-lg border p-3 text-left transition-colors ${conflictAction === 'register_clone' ? 'border-primary bg-primary/10' : 'border-border hover:bg-surface2'}`}
            >
              <div className="flex items-start gap-3">
                <CopyPlus className="mt-0.5 h-4 w-4 text-primary" />
                <div><div className="text-sm font-medium text-text">Register as a new cloned machine</div><div className="mt-0.5 text-xs text-muted">Keep the current agent and create separate agent and server identities for the waiting clone.</div></div>
              </div>
            </button>
            <button
              type="button"
              onClick={() => setConflictAction('replace')}
              className={`w-full rounded-lg border p-3 text-left transition-colors ${conflictAction === 'replace' ? 'border-warning bg-warning/10' : 'border-border hover:bg-surface2'}`}
            >
              <div className="flex items-start gap-3">
                <RefreshCw className="mt-0.5 h-4 w-4 text-warning" />
                <div><div className="text-sm font-medium text-text">Replace the current installation</div><div className="mt-0.5 text-xs text-muted">Move this identity to the waiting installation and revoke the current host and APM credentials.</div></div>
              </div>
            </button>
            <button
              type="button"
              onClick={() => setConflictAction('block')}
              className={`w-full rounded-lg border p-3 text-left transition-colors ${conflictAction === 'block' ? 'border-danger bg-danger/10' : 'border-border hover:bg-surface2'}`}
            >
              <div className="flex items-start gap-3">
                <Ban className="mt-0.5 h-4 w-4 text-danger" />
                <div><div className="text-sm font-medium text-text">Block this candidate</div><div className="mt-0.5 text-xs text-muted">Keep the current agent and reject only this reviewed installation secret on future retries.</div></div>
              </div>
            </button>
          </div>

          {conflictAction === 'register_clone' && (
            <div className="space-y-3 rounded-lg border border-primary/25 bg-primary/5 p-3">
              <div>
                <label htmlFor="clone-display-name" className="mb-1 block text-xs font-medium text-text">Server display name</label>
                <Input id="clone-display-name" value={cloneDisplayName} maxLength={255} onChange={(e) => setCloneDisplayName(e.target.value)} />
                <p className="mt-1 text-xs text-muted">The appliance assigns the technical identity automatically. Rename the Windows clone separately when practical.</p>
              </div>
              <div className="flex items-center justify-between gap-4">
                <div><div className="text-xs font-medium text-text">Authorize immediately</div><div className="text-xs text-muted">Otherwise the new clone appears in Awaiting authorization.</div></div>
                <Switch checked={authorizeClone} onCheckedChange={setAuthorizeClone} aria-label="Authorize cloned machine immediately" />
              </div>
            </div>
          )}

          <DialogFooter>
            <Button variant="outline" disabled={resolveConflict.isPending} onClick={() => setConflictTarget(null)}>Cancel</Button>
            <Button
              variant={conflictAction === 'register_clone' ? 'default' : 'destructive'}
              disabled={resolveConflict.isPending || (conflictAction === 'register_clone' && !cloneDisplayName.trim())}
              onClick={() => {
                if (!conflictTarget) return
                resolveConflict.mutate({
                  agent: conflictTarget,
                  action: conflictAction,
                  displayName: cloneDisplayName,
                  authorizeImmediately: authorizeClone,
                })
              }}
            >
              {resolveConflict.isPending ? 'Applying…' : conflictAction === 'register_clone' ? 'Register new clone' : conflictAction === 'replace' ? 'Accept replacement' : 'Block candidate'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <ConfirmDialog
        open={Boolean(cloneDecision)}
        onOpenChange={(o) => { if (!o) setCloneDecision(null) }}
        title={cloneDecision?.action === 'block' ? 'Block this installation' : 'Accept as a reinstall'}
        description={cloneDecision?.action === 'block' ? (
          <>
            Block the installation on <span className="font-semibold text-text">{cloneDecision?.agent.hostname}</span>
            {cloneDecision?.agent.last_ip ? <> ({cloneDecision.agent.last_ip})</> : null}? It will be refused from now on.
            The original agent on <span className="font-semibold text-text">{cloneDecision?.agent.clone_of_hostname}</span> is not affected.
          </>
        ) : (
          <>
            Treat <span className="font-semibold text-text">{cloneDecision?.agent.hostname}</span> as a reinstall of
            {' '}<span className="font-semibold text-text">{cloneDecision?.agent.clone_of_hostname}</span>? It takes over that
            agent and its history; the previous installation's key stops working. Use Approve instead if these are two machines.
          </>
        )}
        confirmText={cloneDecision?.action === 'block' ? 'Block' : 'Replace original'}
        destructive
        loading={decideClone.isPending}
        onConfirm={() => {
          if (cloneDecision) decideClone.mutate(cloneDecision)
          setCloneDecision(null)
        }}
      />
      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(o) => { if (!o) setDeleteTarget(null) }}
        title="Remove agent"
        description={
          <>
            Remove the agent on <span className="font-semibold text-text">{deleteTarget?.hostname || deleteTarget?.agent_uid}</span>?
            Its API key stops authenticating immediately. The server record and its
            history are kept; a live host can re-enroll with a fresh token.
          </>
        }
        confirmText="Remove"
        destructive
        loading={deleteAgent.isPending}
        onConfirm={() => {
          if (deleteTarget) deleteAgent.mutate(deleteTarget.id)
          setDeleteTarget(null)
        }}
      />
      <ConfirmDialog
        open={confirmProfile}
        onOpenChange={setConfirmProfile}
        title="Change monitoring profile"
        description={
          <div className="space-y-2">
            <p>
              Switch <span className="font-semibold text-text">{selected.size}</span> selected
              agent{selected.size === 1 ? '' : 's'} to{' '}
              <span className="font-semibold text-text">
                {MONITORING_PROFILES.find((p) => p.value === bulkProfile)?.label}
              </span>?
            </p>
            {bulkProfile === 'infrastructure' ? (
              <p>
                Agents with APM installed replace it with the server-monitoring package, which removes the APM
                components. Monitoring continues throughout; each agent restarts once.{' '}
                {bulkRemoveInstrumentation
                  ? 'Applications instrumented by ZenPlus APM are restored to their original settings and restarted.'
                  : 'Agents with applications instrumented by ZenPlus APM are left unchanged and report why.'}
              </p>
            ) : (
              <p>
                Agents without APM download the APM package (about 90 MB) from this appliance and install it.
                Monitoring continues throughout; each agent restarts once. Instrument applications afterwards
                from APM.
              </p>
            )}
            <p className="text-xs">Progress appears next to each agent&apos;s version.</p>
          </div>
        }
        confirmText="Change profile"
        loading={bulk.isPending}
        onConfirm={() => bulk.mutate()}
      />
      <ConfirmDialog
        open={confirmDisable}
        onOpenChange={setConfirmDisable}
        title="Disable agents"
        description={
          <>
            Disable <span className="font-semibold text-text">{selected.size}</span> selected
            agent{selected.size === 1 ? '' : 's'}? Disabled agents stop collecting and reporting metrics.
          </>
        }
        confirmText="Disable"
        destructive
        loading={bulk.isPending}
        onConfirm={() => bulk.mutate()}
      />
      <ConfirmDialog
        open={confirmBulkRevoke}
        onOpenChange={setConfirmBulkRevoke}
        title="Revoke authorization"
        description={
          <>
            Revoke authorization for <span className="font-semibold text-text">{selected.size}</span> selected
            agent{selected.size === 1 ? '' : 's'}? Each agent's API key stops authenticating immediately;
            it can be re-authorized later without re-enrolling.
          </>
        }
        confirmText="Revoke"
        destructive
        loading={bulk.isPending}
        onConfirm={() => bulk.mutate()}
      />
      <ConfirmDialog
        open={Boolean(revokeTarget)}
        onOpenChange={(o) => { if (!o) setRevokeTarget(null) }}
        title="Revoke authorization"
        description={
          <>
            Revoke authorization for <span className="font-semibold text-text">{revokeTarget?.hostname || revokeTarget?.agent_uid}</span>?
            Its API key stops authenticating immediately; it can be re-authorized later
            without re-enrolling.
          </>
        }
        confirmText="Revoke"
        destructive
        loading={revoke.isPending}
        onConfirm={() => {
          if (revokeTarget) revoke.mutate(revokeTarget.id)
          setRevokeTarget(null)
        }}
      />
    </div>
  )
}

function compareVersionsDesc(a: string, b: string): number {
  const parts = (v: string) => v.split('-')[0].split('.').map((n) => Number.parseInt(n, 10) || 0)
  const pa = parts(a)
  const pb = parts(b)
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const d = (pb[i] ?? 0) - (pa[i] ?? 0)
    if (d !== 0) return d
  }
  return 0
}

// A successful upgrade stays visible for a day, then the version speaks for itself.
const UPDATE_SUCCESS_VISIBLE_MS = 24 * 60 * 60 * 1000

function profileChangeLabel(status: NonNullable<AgentItem['update_status']>) {
  if (status.target_flavor === 'full' && status.target_profile !== 'infrastructure') return 'APM'
  const profile = MONITORING_PROFILES.find((p) => p.value === status.target_profile)
  return profile?.short ?? 'profile'
}

function AgentUpdateBadge({ agent }: { agent: AgentItem }) {
  const { update_status: status, version } = agent
  if (!status?.state || !status.target_version) return null
  const when = status.updated_at ? ` · ${relativeTime(status.updated_at)}` : ''
  const profileChange = status.kind === 'profile'
  const target = profileChangeLabel(status)
  const adding = profileChange && target === 'APM'
  const removing = profileChange && status.target_profile === 'infrastructure'
  switch (status.state) {
    case 'requested':
    case 'downloading':
    case 'installing': {
      const text = !profileChange
        ? `${status.state === 'installing' ? 'Installing' : 'Downloading'} ${status.target_version}`
        : adding ? 'Adding APM' : removing ? 'Removing APM' : `Switching to ${target}`
      return (
        <div className="mt-1">
          <Badge variant="warning" title={`${profileChange ? 'Monitoring-profile change' : `Upgrade from ${status.from_version || version || 'current'}`} requested by this appliance${when}`}>
            <RefreshCw className="h-3 w-3 animate-spin" /> {text}
          </Badge>
        </div>
      )
    }
    case 'failed': {
      const text = !profileChange
        ? `Update to ${status.target_version} failed`
        : adding ? 'Adding APM failed' : removing ? 'Removing APM failed' : 'Profile change failed'
      return (
        <div className="mt-1">
          <Badge variant="danger" title={`${status.error || 'The change failed'}${when}`}>
            <AlertTriangle className="h-3 w-3" /> {text}
          </Badge>
        </div>
      )
    }
    case 'succeeded': {
      // A previous successful upgrade can outlive the release it installed.
      if (!profileChange && (agent.version_state === 'outdated' ||
          (agent.desired_version && agent.desired_version !== version))) return null
      const at = status.updated_at ? Date.parse(status.updated_at) : NaN
      if (version !== status.target_version || !(Date.now() - at < UPDATE_SUCCESS_VISIBLE_MS)) return null
      const text = !profileChange ? 'Updated' : adding ? 'APM added' : removing ? 'APM removed' : `Now ${target}`
      return (
        <div className="mt-1">
          <Badge variant="success" title={`${profileChange ? 'Monitoring profile changed' : `Upgraded from ${status.from_version || 'the previous version'}`}${when}`}>
            <CheckCircle2 className="h-3 w-3" /> {text}
          </Badge>
        </div>
      )
    }
    default:
      return null
  }
}

/** The agent's monitoring profile, and a hint when its package does not match. */
function MonitoringProfileLine({ agent }: { agent: AgentItem }) {
  if (!agent.monitoring_profile) return null
  const profile = MONITORING_PROFILES.find((p) => p.value === agent.monitoring_profile)
  const unusedAPM = agent.monitoring_profile === 'infrastructure' && agent.package_flavor === 'full'
  return (
    <div className="mb-1 text-xs">
      {profile?.short ?? agent.monitoring_profile}
      {unusedAPM && (
        <span className="ml-1 text-muted" title="The APM components are installed but not used. Change the monitoring profile to Server monitoring only to remove them.">
          · APM installed, unused
        </span>
      )}
    </div>
  )
}

function AgentApmStatusBadge({ status }: { status: AgentItem['apm_status'] }) {
  const failed = status?.failed ?? 0
  const state = (status?.state || '').toLowerCase()
  const hasProblem = Boolean(status?.last_error)
    || failed > 0
    || state === 'error'
    || state === 'failed'
    || (status?.enabled === true && status.gateway?.managed === true && status.gateway.healthy === false)
  const variant = status?.enabled === false
    ? 'outline'
    : hasProblem
      ? 'danger'
      : status?.gateway?.healthy
        ? 'success'
        : 'warning'
  const label = status?.enabled === false
    ? 'Disabled'
    : hasProblem
      ? 'Needs attention'
      : status?.gateway?.healthy
        ? 'Ready'
        : status?.gateway?.listening
          ? 'OTLP listening'
          : status?.enabled
            ? 'Starting'
            : 'No status'
  const detail = [
    status?.last_error,
    status?.gateway?.version ? `Gateway ${status.gateway.version}` : null,
    status?.discovered != null || status?.instrumented != null
      ? `${status?.instrumented ?? 0}/${status?.discovered ?? 0} processes instrumented`
      : null,
    failed > 0 ? `${failed} instrumentation failures` : null,
  ].filter(Boolean).join(' · ') || 'Reported by the endpoint agent'

  return <Badge variant={variant} title={detail}>{label}</Badge>
}
