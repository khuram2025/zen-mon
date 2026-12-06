import { FormEvent, useEffect, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertCircle, AlertTriangle, CheckCircle2, Copy, Loader2, Play, X } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn } from '@/lib/utils'
import type { ServiceCheckGroup, ServiceCredential, ServiceWorkflowStep } from '@/types'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/Dialog'
import { Button } from '@/components/ui/Button'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Input } from '@/components/ui/Input'
import { Label } from '@/components/ui/Label'
import { Switch } from '@/components/ui/Switch'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/Select'
import { toast } from '@/components/ui/Toast'
import { ExpectedStatusInput } from '@/components/forms/ExpectedStatusInput'
import { ServiceWorkflowFields } from '@/components/forms/ServiceWorkflowFields'
import { ConnectionHints } from '@/components/services/ConnectionHints'

type State = {
  name: string
  check_type: 'http' | 'tcp' | 'tls' | 'icmp' | 'dns'
  enabled: boolean
  group_id: string
  parent_check_id: string
  retry_count: number
  retry_delay_s: number
  down_check_interval: number
  tags: string[]
  target_host: string
  target_port: number | ''
  target_url: string
  ip_version: "auto" | "ipv4" | "ipv6"
  http_method: string
  http_expected_statuses: string
  http_content_match: string
  http_follow_redirects: boolean
  http_ignore_tls_errors: boolean
  http_allow_insecure_auth: boolean
  credential_id: string
  credential_auth_type: ServiceCredential['auth_type'] | ''
  workflow_enabled: boolean
  workflow_operator: 'all' | 'any'
  workflow_steps: ServiceWorkflowStep[]
  tls_warn_days: number
  tls_critical_days: number
  // icmp
  icmp_count: number
  // dns
  dns_record_type: 'A' | 'AAAA' | 'CNAME' | 'MX' | 'TXT' | 'NS'
  dns_expected: string
  check_interval: number
  timeout: number
  description: string
  // Availability objective (blank target = appliance default policy)
  sla_target_pct: string
  criticality: '' | ServiceCriticality
  business_owner: string
  // Ownership
  owner_team: string
  runbook_url: string
}

type ServiceCriticality = 'critical' | 'high' | 'medium' | 'low'

const CRITICALITY_OPTIONS: Array<{ value: ServiceCriticality; label: string }> = [
  { value: 'critical', label: 'Critical' },
  { value: 'high', label: 'High' },
  { value: 'medium', label: 'Medium' },
  { value: 'low', label: 'Low' },
]

/** Returns an error message, or null when the target is blank or valid. */
function slaTargetError(raw: string): string | null {
  const text = raw.trim()
  if (!text) return null
  const value = Number(text)
  if (!Number.isFinite(value) || value <= 0 || value > 100) {
    return 'Enter a percentage greater than 0 and at most 100, or leave blank to use the default.'
  }
  return null
}

/** Runbook links must be absolute http(s) URLs; blank is allowed. */
function runbookError(raw: string): string | null {
  const text = raw.trim()
  if (!text) return null
  try {
    const u = new URL(text)
    if (u.protocol === 'http:' || u.protocol === 'https:') return null
  } catch { /* fall through */ }
  return 'Enter a full http:// or https:// link, or leave blank.'
}

/**
 * Form field with a real <label for> association and described-by wiring.
 * Pass `group` for composite controls (no single focusable input).
 */
function Field({ id, label, required, hint, error, className, group, children }: {
  id: string
  label: string
  required?: boolean
  hint?: ReactNode
  error?: string | null
  className?: string
  group?: boolean
  children: ReactNode
}) {
  const labelNode = (
    <>
      {label}
      {required && <span aria-hidden className="ml-0.5 text-danger">*</span>}
      {required && <span className="sr-only"> (required)</span>}
    </>
  )
  return (
    <div className={cn('space-y-1.5', className)}>
      {group
        ? <span id={`${id}-label`} className="block text-xs font-medium uppercase leading-none tracking-wider text-muted">{labelNode}</span>
        : <Label htmlFor={id}>{labelNode}</Label>}
      {group ? <div role="group" aria-labelledby={`${id}-label`} aria-describedby={error ? `${id}-err` : hint ? `${id}-hint` : undefined}>{children}</div> : children}
      {hint && !error && <p id={`${id}-hint`} className="text-xs text-muted">{hint}</p>}
      {error && <p id={`${id}-err`} role="alert" className="text-xs text-danger">{error}</p>}
    </div>
  )
}

/** aria props for an input inside <Field id=…>. */
function described(id: string, opts: { hint?: boolean; error?: string | null }) {
  return {
    id,
    'aria-invalid': opts.error ? true : undefined,
    'aria-describedby': opts.error ? `${id}-err` : opts.hint ? `${id}-hint` : undefined,
  } as const
}

type ServiceTestStep = {
  index: number
  name: string
  status: 'up' | 'down'
  status_code: number | null
  response_time_ms: number
  content_matched: boolean | null
  error: string
  diagnosis: string | null
  response_url: string | null
  content_type: string | null
  response_size_bytes: number | null
  redirect_count: number
}

type ServiceTestResult = {
  status: 'up' | 'down'
  response_time_ms: number
  error: string
  diagnosis: string | null
  details: {
    steps_total?: number
    steps_passed?: number
    steps?: ServiceTestStep[]
    tls_verification_disabled?: boolean
    /** Manual host addresses the test connected to instead of using DNS. */
    manual_addresses?: { host: string; address: string }[]
  }
}

const DIAGNOSIS_LABELS: Record<string, string> = {
  authentication: 'Credentials rejected',
  dns: 'DNS resolution failed',
  timeout: 'Connection timed out',
  connection_refused: 'Connection refused',
  unreachable: 'Service unreachable',
  connectivity: 'Connection failed',
  tls: 'TLS / certificate problem',
  tls_trust: 'Certificate not trusted',
  tls_name: 'Certificate issued for a different name',
  redirect: 'Redirect problem',
  http_status: 'Unexpected HTTP response',
  content: 'Required content missing',
  request: 'Request failed',
  workflow: 'Navigation failed',
}

function hostFromUrl(value: string): string {
  try {
    return new URL(value).hostname
  } catch {
    return ''
  }
}

// Map check_type -> monitoring level (display only; backend also stores this).
const LEVEL_BY_TYPE: Record<State['check_type'], 1 | 2 | 3> = {
  icmp: 1,
  tcp: 1,
  http: 2,
  tls: 2,
  dns: 2,
}

const empty: State = {
  name: '',
  check_type: 'http',
  enabled: true,
  group_id: '',
  parent_check_id: '',
  retry_count: 3,
  retry_delay_s: 10,
  down_check_interval: 30,
  tags: [],
  target_host: '',
  target_port: '',
  target_url: '',
  ip_version: 'auto',
  http_method: 'GET',
  http_expected_statuses: '200',
  http_content_match: '',
  http_follow_redirects: true,
  http_ignore_tls_errors: false,
  http_allow_insecure_auth: false,
  credential_id: '',
  credential_auth_type: '',
  workflow_enabled: false,
  workflow_operator: 'all',
  workflow_steps: [],
  tls_warn_days: 30,
  tls_critical_days: 7,
  icmp_count: 3,
  dns_record_type: 'A',
  dns_expected: '',
  check_interval: 60,
  timeout: 10,
  description: '',
  sla_target_pct: '',
  criticality: '',
  business_owner: '',
  owner_team: '',
  runbook_url: '',
}

const TYPE_NAMES: Record<State['check_type'], string> = {
  icmp: 'ICMP ping', tcp: 'TCP port', http: 'HTTP(S)', tls: 'TLS certificate', dns: 'DNS',
}

function ServiceTestResultPanel({ result }: { result: ServiceTestResult }) {
  const passed = result.status === 'up'
  const diagnosis = result.diagnosis ? DIAGNOSIS_LABELS[result.diagnosis] || result.diagnosis : null
  const steps = result.details.steps || []

  return (
    <div className={`space-y-3 rounded-md border p-3 ${passed ? 'border-success/30 bg-success/5' : 'border-danger/30 bg-danger/5'}`}>
      <div className="flex items-start gap-2">
        {passed ? (
          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-success" />
        ) : (
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-danger" />
        )}
        <div className="min-w-0 flex-1">
          <div className={`text-sm font-semibold ${passed ? 'text-success' : 'text-danger'}`}>
            {passed ? 'URL and authentication test passed' : diagnosis || 'Test failed'}
          </div>
          <div className="mt-0.5 text-xs text-muted">
            {passed
              ? `The service responded successfully in ${Math.round(result.response_time_ms)} ms.`
              : result.error || 'The service did not return an acceptable response.'}
          </div>
        </div>
        {result.details.steps_total != null && (
          <span className="shrink-0 rounded-full border border-border px-2 py-0.5 text-2xs text-muted">
            {result.details.steps_passed}/{result.details.steps_total} steps
          </span>
        )}
      </div>

      {/* Certificate trust and name resolution are fixed in Settings, not in this form: say so and link there. */}
      <ConnectionHints failed={!passed} diagnosis={result.diagnosis} error={result.error} manualAddresses={result.details.manual_addresses} newTab />

      {result.details.tls_verification_disabled && (
        <div className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-xs text-warning">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>TLS certificate verification was bypassed for this test. Connectivity was tested, but certificate identity and trust were not validated.</span>
        </div>
      )}

      {steps.length > 0 && (
        <div className="space-y-2">
          {steps.map((step) => (
            <div key={step.index} className="rounded-md border border-border bg-surface px-3 py-2">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                <span className={step.status === 'up' ? 'font-semibold text-success' : 'font-semibold text-danger'}>
                  Step {step.index}: {step.name}
                </span>
                {step.status_code != null && <span className="font-mono text-text">HTTP {step.status_code}</span>}
                <span className="text-muted">{Math.round(step.response_time_ms)} ms</span>
                {step.redirect_count > 0 && <span className="text-muted">{step.redirect_count} redirect{step.redirect_count === 1 ? '' : 's'}</span>}
              </div>
              {step.response_url && <div className="mt-1 truncate font-mono text-2xs text-muted">Response: {step.response_url}</div>}
              <div className="mt-1 flex flex-wrap gap-x-3 text-2xs text-muted">
                {step.content_type && <span>{step.content_type}</span>}
                {step.response_size_bytes != null && <span>{step.response_size_bytes.toLocaleString()} bytes</span>}
                {step.content_matched != null && <span>Content match: {step.content_matched ? 'yes' : 'no'}</span>}
              </div>
              {step.error && <div className="mt-1 text-xs text-danger">{step.error}</div>}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}


import { useTags } from '@/hooks/useTags'

export function ServiceCheckFormDialog({
  open,
  onOpenChange,
  check,
  mode = 'edit',
}: {
  open: boolean
  onOpenChange: (o: boolean) => void
  check?: any
  /** 'duplicate' opens a create form prefilled from `check` (type may be changed). */
  mode?: 'edit' | 'duplicate'
}) {
  const hasSource = !!check?.id
  const [duplicating, setDuplicating] = useState(false)
  const isDuplicate = hasSource && (mode === 'duplicate' || duplicating)
  const isEdit = hasSource && !isDuplicate
  const qc = useQueryClient()
  const [s, setS] = useState<State>(empty)
  const baseline = useRef<State | null>(null)
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [parentError, setParentError] = useState<string | null>(null)
  const normalizedTargetUrl = s.target_url.trim().toLowerCase()
  const isHttpTarget = normalizedTargetUrl.startsWith('http://')
  const isHttpsTarget = normalizedTargetUrl.startsWith('https://')
  const [testResult, setTestResult] = useState<ServiceTestResult | null>(null)
  const credentialSelectionTouched = useRef(false)

  // Always hydrate from the detail endpoint. List rows and long-lived
  // query cache entries can omit newly-linked credential metadata.
  const { data: freshCheck } = useQuery<any>({
    queryKey: ['service-check-edit-source', check?.id, open],
    queryFn: async () => (await api.get(`/service-checks/${check.id}`)).data,
    enabled: open && hasSource,
    initialData: open && hasSource ? check : undefined,
    staleTime: 0,
    refetchOnMount: 'always',
  })
  const sourceCheck = freshCheck || check

  // Default objective shown as the placeholder for a blank per-service target.
  // Older appliances have no policy endpoint; the hint then omits the value.
  const { data: availabilityPolicy } = useQuery<{ default_target_pct?: number | null }>({
    queryKey: ['availability-policy'],
    queryFn: async () => (await api.get('/reports/availability-policy')).data,
    enabled: open,
    retry: false,
    staleTime: 5 * 60_000,
  })
  const defaultTargetPct = typeof availabilityPolicy?.default_target_pct === 'number'
    ? availabilityPolicy.default_target_pct
    : null
  const targetError = slaTargetError(s.sla_target_pct)
  const runbookErr = runbookError(s.runbook_url)

  const { data: groups = [] } = useQuery<ServiceCheckGroup[]>({
    queryKey: ['service-check-groups'],
    queryFn: async () => (await api.get('/service-check-groups')).data,
    enabled: open,
  })

  const { data: allChecksResp } = useQuery<{ data: { id: string; name: string }[] }>({
    queryKey: ['service-checks', 'all-for-parent-picker'],
    queryFn: async () => (await api.get('/service-checks?limit=200')).data,
    enabled: open,
  })
  const parentOptions = (allChecksResp?.data || []).filter((c) => !isEdit || c.id !== check?.id)

  const { data: credentials = [] } = useQuery<ServiceCredential[]>({
    queryKey: ['service-credentials'],
    queryFn: async () => (await api.get('/service-credentials')).data,
    enabled: open && s.check_type === 'http',
  })
  const selectedCredential = credentials.find((credential) => credential.id === s.credential_id)
  const effectiveCredentialAuthType = selectedCredential?.auth_type || s.credential_auth_type
  const persistedCredential = credentials.find((credential) =>
    credential.id === sourceCheck?.credential_id ||
    (!!sourceCheck?.credential_name && credential.name === sourceCheck.credential_name),
  )
  const credentialHydrating = Boolean(
    open &&
    hasSource &&
    sourceCheck?.credential_id &&
    !s.credential_id &&
    !credentialSelectionTouched.current,
  )

  useEffect(() => {
    if (open) {
      credentialSelectionTouched.current = false
      setSaveError(null)
      setParentError(null)
      setConfirmDiscard(false)
    } else {
      setDuplicating(false)
    }
  }, [open])

  // Credential metadata can arrive after the editable service object. Rejoin
  // by ID (or safe metadata name fallback) without overriding a user's choice.
  // The rejoin is part of hydration, so it also moves the unsaved-changes baseline.
  useEffect(() => {
    if (!open || !hasSource || credentialSelectionTouched.current || !persistedCredential) return
    const patch = { credential_id: persistedCredential.id, credential_auth_type: persistedCredential.auth_type }
    if (baseline.current) baseline.current = { ...baseline.current, ...patch }
    setS((current) => current.credential_id === persistedCredential.id ? current : { ...current, ...patch })
  }, [open, hasSource, persistedCredential?.id, persistedCredential?.auth_type, s.credential_id])

  useEffect(() => {
    if (!open) return
    setTestResult(null)
    let next: State
    if (sourceCheck) {
      const cfg = (sourceCheck.config as Record<string, any>) || {}
      next = {
        ...empty,
        name: mode === 'duplicate' ? `${sourceCheck.name || ''} (copy)` : sourceCheck.name || '',
        check_type: sourceCheck.check_type || 'http',
        enabled: sourceCheck.enabled ?? true,
        group_id: sourceCheck.group_id || '',
        parent_check_id: sourceCheck.parent_check_id || '',
        retry_count: sourceCheck.retry_count ?? 1,
        retry_delay_s: sourceCheck.retry_delay_s ?? 10,
        down_check_interval: sourceCheck.down_check_interval ?? 30,
        tags: Array.isArray(sourceCheck.tags) ? sourceCheck.tags : [],
        target_host: sourceCheck.target_host || '',
        target_port: sourceCheck.target_port ?? '',
        target_url: sourceCheck.target_url || '',
        ip_version: cfg.ip_version === 'ipv4' || cfg.ip_version === 'ipv6' ? cfg.ip_version : 'auto',
        http_method: sourceCheck.http_method || 'GET',
        http_expected_statuses:
          sourceCheck.http_expected_statuses || String(sourceCheck.http_expected_status || 200),
        http_content_match: sourceCheck.http_content_match || '',
        http_follow_redirects: sourceCheck.http_follow_redirects ?? true,
        http_ignore_tls_errors: sourceCheck.http_ignore_tls_errors ?? false,
        http_allow_insecure_auth: sourceCheck.http_allow_insecure_auth ?? false,
        credential_id: sourceCheck.credential_id || '',
        credential_auth_type: sourceCheck.credential_auth_type || '',
        workflow_enabled: Array.isArray(sourceCheck.workflow_steps) && sourceCheck.workflow_steps.length > 0,
        workflow_operator: sourceCheck.workflow_operator === 'any' ? 'any' : 'all',
        workflow_steps: Array.isArray(sourceCheck.workflow_steps) ? sourceCheck.workflow_steps : [],
        tls_warn_days: sourceCheck.tls_warn_days ?? 30,
        tls_critical_days: sourceCheck.tls_critical_days ?? 7,
        icmp_count: Number(cfg.count) || 3,
        dns_record_type: (cfg.record_type || 'A') as State['dns_record_type'],
        dns_expected: cfg.expected || '',
        check_interval: sourceCheck.check_interval || 60,
        timeout: sourceCheck.timeout || 10,
        description: sourceCheck.description || '',
        sla_target_pct: sourceCheck.sla_target_pct != null && sourceCheck.sla_target_pct !== ''
          ? String(Number(sourceCheck.sla_target_pct))
          : '',
        criticality: CRITICALITY_OPTIONS.some((option) => option.value === sourceCheck.criticality)
          ? sourceCheck.criticality
          : '',
        business_owner: sourceCheck.business_owner || '',
        owner_team: sourceCheck.owner_team || '',
        runbook_url: sourceCheck.runbook_url || '',
      }
    } else {
      next = empty
    }
    baseline.current = next
    setS(next)
  }, [
    open,
    sourceCheck?.id,
    sourceCheck?.updated_at,
    sourceCheck?.credential_id,
    mode,
  ])

  useEffect(() => {
    setTestResult(null)
    setSaveError(null)
  }, [s])

  const { data: serviceTags = [] } = useTags(open, 'services')
  const [tagDraft, setTagDraft] = useState('')
  useEffect(() => { if (open) setTagDraft('') }, [open])
  function addTag(raw: string) {
    const t = raw.trim().toLowerCase()
    if (!t) return
    if (s.tags.includes(t)) {
      setTagDraft('')
      return
    }
    setS({ ...s, tags: [...s.tags, t] })
    setTagDraft('')
  }
  function removeTag(t: string) {
    setS({ ...s, tags: s.tags.filter((x) => x !== t) })
  }

  const dirty = (!!baseline.current && JSON.stringify(s) !== JSON.stringify(baseline.current)) || tagDraft.trim() !== '' || (isDuplicate && mode !== 'duplicate')

  const save = useMutation({
    mutationFn: async (payload: any) => {
      if (isEdit) return (await api.put(`/service-checks/${check.id}`, payload)).data
      return (await api.post('/service-checks', payload)).data
    },
    onSuccess: () => {
      toast.success(isEdit ? 'Service check updated' : isDuplicate ? 'Duplicate monitor created' : 'Service check created')
      qc.invalidateQueries({ queryKey: ['service-checks'] })
      qc.invalidateQueries({ queryKey: ['service-check-groups'] })
      if (isEdit) {
        qc.invalidateQueries({ queryKey: ['service-check', check.id] })
        qc.invalidateQueries({ queryKey: ['service-check-history', check.id] })
      }
      baseline.current = s
      onOpenChange(false)
    },
    onError: (e: any) => {
      const message = apiErrorMessage(e)
      // Validation failures are shown next to the form, where they can be fixed.
      if (/cycle|depend|parent/i.test(message)) setParentError(message)
      setSaveError(message)
      toast.error('Save failed', message)
    },
  })

  function buildPayload() {
    const httpHost = hostFromUrl(s.target_url)
    const journey = s.check_type === 'http' && s.workflow_enabled && s.workflow_steps.length > 0
    const base: any = {
      name: s.name.trim(),
      check_type: s.check_type,
      // Informational: the appliance derives the level on save.
      level: journey ? 3 : LEVEL_BY_TYPE[s.check_type],
      enabled: s.enabled,
      group_id: s.group_id || null,
      parent_check_id: s.parent_check_id || null,
      retry_count: s.retry_count,
      retry_delay_s: s.retry_delay_s,
      down_check_interval: s.down_check_interval,
      tags: s.tags,
      target_host: s.check_type === 'http' ? httpHost : s.target_host.trim(),
      check_interval: s.check_interval,
      timeout: s.timeout,
      description: s.description || null,
      config: { ...(sourceCheck?.config || {}) },
      sla_target_pct: s.sla_target_pct.trim() && !slaTargetError(s.sla_target_pct)
        ? Number(s.sla_target_pct.trim())
        : null,
      criticality: s.criticality || null,
      business_owner: s.business_owner.trim() || null,
      owner_team: s.owner_team.trim() || null,
      runbook_url: s.runbook_url.trim() || null,
    }
    if (s.check_type === 'http') {
      base.config.ip_version = s.ip_version
      base.target_url = s.target_url
      base.http_method = s.http_method
      base.http_expected_statuses = s.http_expected_statuses.trim() || null
      base.http_content_match = s.http_content_match || null
      base.http_follow_redirects = s.http_follow_redirects
      base.http_ignore_tls_errors = s.http_ignore_tls_errors
      base.http_allow_insecure_auth = s.http_allow_insecure_auth
      base.credential_id = s.credential_id || null
      base.workflow_operator = s.workflow_operator
      base.workflow_steps = s.workflow_enabled ? s.workflow_steps : []
    } else if (s.check_type === 'tcp' || s.check_type === 'tls') {
      base.target_port = s.target_port || null
    }
    if (s.check_type === 'tls') {
      base.tls_warn_days = s.tls_warn_days
      base.tls_critical_days = s.tls_critical_days
    }
    if (s.check_type === 'icmp') {
      base.config = { count: s.icmp_count }
    }
    if (s.check_type === 'dns') {
      base.config = {
        record_type: s.dns_record_type,
        ...(s.dns_expected ? { expected: s.dns_expected } : {}),
      }
    }
    return base
  }

  const testConfig = useMutation({
    mutationFn: async () =>
      (await api.post('/service-checks/test-config', buildPayload())).data as ServiceTestResult,
    onSuccess: (result) => setTestResult(result),
    onError: (e: any) => {
      setTestResult(null)
      toast.error('Configuration test could not run', apiErrorMessage(e))
    },
  })

  function submit(e: FormEvent) {
    e.preventDefault()
    setSaveError(null)
    setParentError(null)
    const targetError = slaTargetError(s.sla_target_pct)
    if (targetError) {
      setSaveError(`Availability target: ${targetError}`)
      return
    }
    if (runbookError(s.runbook_url)) {
      setSaveError(`Runbook link: ${runbookError(s.runbook_url)}`)
      return
    }
    if (s.check_type === 'http' && !hostFromUrl(s.target_url)) {
      setSaveError('Enter a complete URL beginning with http:// or https://')
      return
    }
    if (
      s.check_type === 'http' &&
      s.credential_id &&
      s.target_url.toLowerCase().startsWith('http://') &&
      effectiveCredentialAuthType !== 'ntlm' &&
      !s.http_allow_insecure_auth
    ) {
      setSaveError('Trusted HTTP confirmation required: enable trusted HTTP credential transmission below, or use HTTPS.')
      return
    }
    const payload = buildPayload()
    if (isEdit) {
      // The type is immutable and the level is derived by the appliance.
      delete payload.check_type
      delete payload.level
    }
    save.mutate(payload)
  }

  /** Close, asking first when there are unsaved edits. */
  const requestClose = () => {
    if (dirty && !save.isPending) setConfirmDiscard(true)
    else onOpenChange(false)
  }

  const startDuplicate = () => {
    setDuplicating(true)
    setS((cur) => ({ ...cur, name: cur.name.endsWith(' (copy)') ? cur.name : `${cur.name} (copy)` }))
  }

  const level = s.check_type === 'http' && s.workflow_enabled && s.workflow_steps.length > 0 ? 3 : LEVEL_BY_TYPE[s.check_type]

  return (
    <Dialog open={open} onOpenChange={(o) => (o ? onOpenChange(true) : requestClose())}>
      <DialogContent className="max-h-[92vh] max-w-3xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{isEdit ? 'Edit service check' : isDuplicate ? 'Duplicate as new monitor' : 'New service check'}</DialogTitle>
          <DialogDescription className="text-xs">
            {isEdit
              ? 'Changes apply from the next scheduled probe. Results already recorded, incidents and SLA history are not changed.'
              : isDuplicate
                ? 'Creates a separate monitor from these settings. The original monitor and its history are unchanged.'
                : 'Creates a monitor that is probed on the next scheduling cycle.'}
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="space-y-4" noValidate>
          <div className="grid grid-cols-2 gap-3">
            <Field id="svc-name" label="Name" required className="col-span-2">
              <Input
                {...described('svc-name', {})}
                required
                value={s.name}
                onChange={(e) => setS({ ...s, name: e.target.value })}
                placeholder="Production API health"
              />
            </Field>
            <Field
              id="svc-type"
              label="Type"
              required
              hint={isEdit
                ? 'The type of an existing monitor cannot be changed. Duplicate it to create a monitor of another type.'
                : `Level L${level}: ${level === 1 ? 'reachability' : level === 2 ? 'single request / protocol check' : 'multi-step journey'}`}
            >
              <Select value={s.check_type} onValueChange={(v: any) => setS({ ...s, check_type: v })} disabled={isEdit}>
                <SelectTrigger {...described('svc-type', { hint: true })}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="icmp">ICMP ping · L1</SelectItem>
                  <SelectItem value="tcp">TCP port · L1</SelectItem>
                  <SelectItem value="http">HTTP(S) · L2 (L3 with a journey)</SelectItem>
                  <SelectItem value="tls">TLS certificate · L2</SelectItem>
                  <SelectItem value="dns">DNS · L2</SelectItem>
                </SelectContent>
              </Select>
              {isEdit && (
                <Button type="button" variant="outline" size="sm" className="mt-1.5 h-7" onClick={startDuplicate}>
                  <Copy className="h-3 w-3" /> Duplicate as new monitor
                </Button>
              )}
            </Field>
            <div className="flex items-center justify-between self-start rounded-md border border-border px-3 py-2">
              <Label htmlFor="svc-enabled">Enabled</Label>
              <Switch id="svc-enabled" checked={s.enabled} onCheckedChange={(v) => setS({ ...s, enabled: v })} />
            </div>
          </div>
          {isDuplicate && (
            <p className="rounded-md border border-primary/25 bg-primary/5 px-3 py-2 text-xs text-muted">
              Duplicating {sourceCheck?.name ? `“${sourceCheck.name}”` : 'this monitor'} as a new {TYPE_NAMES[s.check_type]} monitor. Fields that do not apply to the chosen type are not saved.
            </p>
          )}

          {s.check_type !== 'http' && (
            <Field id="svc-host" label={s.check_type === 'dns' ? 'Name to resolve' : 'Target host'} required>
              <Input
                {...described('svc-host', {})}
                required
                value={s.target_host}
                onChange={(e) => setS({ ...s, target_host: e.target.value })}
                placeholder="api.example.com"
              />
            </Field>
          )}

          {s.check_type === 'http' && (
          <div className="space-y-3 rounded-md border border-border p-3">
              <div className="text-xs font-semibold uppercase tracking-wider text-muted">HTTP options</div>
            <Field id="svc-ipver" label="IP version" hint="Use IPv4 only when the monitoring network has no IPv6 route. DNS resolution and certificate verification still apply.">
              <Select value={s.ip_version} onValueChange={(value) => setS({ ...s, ip_version: value as State['ip_version'] })}>
                <SelectTrigger {...described('svc-ipver', { hint: true })}><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="auto">Auto (IPv4 / IPv6)</SelectItem>
                  <SelectItem value="ipv4">IPv4 only</SelectItem>
                  <SelectItem value="ipv6">IPv6 only</SelectItem>
                </SelectContent>
              </Select>
            </Field>
              <Field id="svc-url" label="URL" required hint={hostFromUrl(s.target_url) ? `Host detected automatically: ${hostFromUrl(s.target_url)}` : undefined}>
                <Input
                  {...described('svc-url', { hint: !!hostFromUrl(s.target_url) })}
                  required
                  type="url"
                  value={s.target_url}
                  onChange={(e) => {
                    const target_url = e.target.value
                    setTestResult(null)
                    setS((current) => ({
                      ...current,
                      target_url,
                      target_host: hostFromUrl(target_url),
                      http_ignore_tls_errors: target_url.trim().toLowerCase().startsWith('https://')
                        ? current.http_ignore_tls_errors
                        : false,
                      http_allow_insecure_auth: target_url.trim().toLowerCase().startsWith('http://')
                        ? current.http_allow_insecure_auth
                        : false,
                      workflow_steps: current.workflow_steps.map((step, index) =>
                        index === 0 && (!step.url || step.url === current.target_url)
                          ? { ...step, url: target_url }
                          : step,
                      ),
                    }))
                  }}
                  placeholder="https://api.example.com/health"
                />
              </Field>
              <div className="grid grid-cols-2 gap-3">
                <Field id="svc-method" label="Method">
                  <Select
                    value={s.http_method}
                    onValueChange={(v) => setS({ ...s, http_method: v })}
                  >
                    <SelectTrigger id="svc-method">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="GET">GET</SelectItem>
                      <SelectItem value="POST">POST</SelectItem>
                      <SelectItem value="HEAD">HEAD</SelectItem>
                      <SelectItem value="PUT">PUT</SelectItem>
                    </SelectContent>
                  </Select>
                </Field>
                <Field id="svc-expected" label="Expected status" group>
                  <ExpectedStatusInput
                    compact
                    value={s.http_expected_statuses}
                    onChange={(v) => setS({ ...s, http_expected_statuses: v })}
                  />
                </Field>
              </div>
              <Field id="svc-content" label="Response must contain">
                <Input
                  id="svc-content"
                  value={s.http_content_match}
                  onChange={(e) => setS({ ...s, http_content_match: e.target.value })}
                  placeholder='"status": "ok"'
                />
              </Field>
              <div className="flex items-center justify-between rounded-md border border-border px-3 py-2">
                <Label htmlFor="svc-redirects">Follow redirects</Label>
                <Switch
                  id="svc-redirects"
                  checked={s.http_follow_redirects}
                  onCheckedChange={(v) => setS({ ...s, http_follow_redirects: v })}
                />
              </div>
              {isHttpsTarget && (
                <>
                  <div className="flex items-center justify-between rounded-md border border-border px-3 py-2">
                    <div>
                      <Label htmlFor="svc-ignore-tls">Ignore TLS/certificate errors</Label>
                      <div id="svc-ignore-tls-hint" className="mt-0.5 text-xs text-muted">Allow self-signed, expired, or hostname-mismatched certificates.</div>
                    </div>
                    <Switch
                      id="svc-ignore-tls"
                      aria-describedby="svc-ignore-tls-hint"
                      checked={s.http_ignore_tls_errors}
                      onCheckedChange={(v) => setS({ ...s, http_ignore_tls_errors: v })}
                    />
                  </div>
                  {s.http_ignore_tls_errors && (
                    <div className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-xs text-warning">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <span>TLS verification is disabled. Use this only for trusted internal services; the certificate identity and chain will not be checked.</span>
                    </div>
                  )}
                </>
              )}
              {isHttpTarget && (
                <div className="flex items-start gap-2 rounded-md border border-primary/25 bg-primary/5 px-3 py-2 text-xs text-muted">
                  <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
                  <span>
                    Plain HTTP monitoring is supported and does not use a certificate. Traffic is unencrypted;
                    monitor an authentication boundary by accepting its expected 401 response. To monitor after IIS
                    sign-in, attach a Windows Integrated (NTLM) credential. Basic, bearer, and form credentials require
                    an explicit trusted-HTTP confirmation because their secrets can be intercepted.
                  </span>
                </div>
              )}
              {credentialHydrating ? (
                <div className="flex items-center gap-2 rounded-lg border border-border px-3 py-4 text-xs text-muted">
                  <Loader2 className="h-4 w-4 animate-spin" /> Loading saved credential…
                </div>
              ) : (
                <ServiceWorkflowFields
                  targetUrl={s.target_url}
                  credentialId={s.credential_id}
                  credentialAuthType={s.credential_auth_type}
                  onCredentialChange={(credential_id, credential_auth_type) => {
                    credentialSelectionTouched.current = true
                    setS((current) => ({
                      ...current,
                      credential_id,
                      credential_auth_type,
                      http_allow_insecure_auth: credential_auth_type === 'ntlm' || !credential_id
                        ? false
                        : current.http_allow_insecure_auth,
                    }))
                  }}
                  enabled={s.workflow_enabled}
                  onEnabledChange={(workflow_enabled) => setS((current) => ({ ...current, workflow_enabled }))}
                  operator={s.workflow_operator}
                  onOperatorChange={(workflow_operator) => setS((current) => ({ ...current, workflow_operator }))}
                  steps={s.workflow_steps}
                  onStepsChange={(workflow_steps) => setS((current) => ({ ...current, workflow_steps }))}
                />
              )}
              {s.credential_id && s.target_url.toLowerCase().startsWith('http://') && effectiveCredentialAuthType !== 'ntlm' && (
                <div className="space-y-2 rounded-md border border-danger/30 bg-danger/5 px-3 py-2">
                  <div className="flex items-center justify-between gap-3">
                    <div>
                      <Label htmlFor="svc-insecure-auth" className="normal-case text-danger">Allow credentials over trusted HTTP</Label>
                      <div className="mt-0.5 text-xs text-muted">Required only for this clear-text HTTP target.</div>
                    </div>
                    <Switch
                      id="svc-insecure-auth"
                      checked={s.http_allow_insecure_auth}
                      onCheckedChange={(http_allow_insecure_auth) => setS((current) => ({ ...current, http_allow_insecure_auth }))}
                    />
                  </div>
                  <div className="text-xs text-danger">
                    Basic/form passwords and bearer tokens may be intercepted or modified on the network. Enable only on a trusted isolated network; HTTPS is strongly recommended.
                  </div>
                </div>
              )}
            </div>
          )}

          {s.check_type === 'tcp' && (
            <Field id="svc-port" label="TCP port" required>
              <Input
                id="svc-port"
                type="number"
                min={1}
                max={65535}
                value={s.target_port}
                onChange={(e) => setS({ ...s, target_port: Number(e.target.value) || '' })}
                placeholder="443"
              />
            </Field>
          )}

          {s.check_type === 'tls' && (
            <div className="grid grid-cols-3 gap-3">
              <Field id="svc-tls-port" label="Port">
                <Input
                  id="svc-tls-port"
                  type="number"
                  min={1}
                  max={65535}
                  value={s.target_port}
                  onChange={(e) => setS({ ...s, target_port: Number(e.target.value) || '' })}
                  placeholder="443"
                />
              </Field>
              <Field id="svc-tls-warn" label="Warn (days)">
                <Input
                  id="svc-tls-warn"
                  type="number"
                  min={1}
                  max={365}
                  value={s.tls_warn_days}
                  onChange={(e) => setS({ ...s, tls_warn_days: Number(e.target.value) })}
                />
              </Field>
              <Field id="svc-tls-crit" label="Critical (days)">
                <Input
                  id="svc-tls-crit"
                  type="number"
                  min={1}
                  max={365}
                  value={s.tls_critical_days}
                  onChange={(e) => setS({ ...s, tls_critical_days: Number(e.target.value) })}
                />
              </Field>
            </div>
          )}

          {s.check_type === 'icmp' && (
            <div className="space-y-3 rounded-md border border-border p-3">
              <div className="text-xs font-semibold uppercase tracking-wider text-muted">ICMP options</div>
              <Field id="svc-icmp-count" label="Packets per probe">
                <Input
                  id="svc-icmp-count"
                  type="number"
                  min={1}
                  max={10}
                  value={s.icmp_count}
                  onChange={(e) => setS({ ...s, icmp_count: Math.max(1, Math.min(10, Number(e.target.value) || 1)) })}
                />
              </Field>
            </div>
          )}

          {s.check_type === 'dns' && (
            <div className="space-y-3 rounded-md border border-border p-3">
              <div className="text-xs font-semibold uppercase tracking-wider text-muted">DNS options</div>
              <div className="grid grid-cols-2 gap-3">
                <Field id="svc-dns-type" label="Record type">
                  <Select
                    value={s.dns_record_type}
                    onValueChange={(v: any) => setS({ ...s, dns_record_type: v })}
                  >
                    <SelectTrigger id="svc-dns-type">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="A">A</SelectItem>
                      <SelectItem value="AAAA">AAAA</SelectItem>
                      <SelectItem value="CNAME">CNAME</SelectItem>
                      <SelectItem value="MX">MX</SelectItem>
                      <SelectItem value="TXT">TXT</SelectItem>
                      <SelectItem value="NS">NS</SelectItem>
                    </SelectContent>
                  </Select>
                </Field>
                <Field id="svc-dns-expected" label="Expected (optional)" hint="Substring the answer must contain.">
                  <Input
                    {...described('svc-dns-expected', { hint: true })}
                    value={s.dns_expected}
                    onChange={(e) => setS({ ...s, dns_expected: e.target.value })}
                    placeholder="substring match"
                  />
                </Field>
              </div>
            </div>
          )}

          <div className="grid grid-cols-2 gap-3">
            <Field id="svc-group" label="Group">
              <Select
                value={s.group_id || 'none'}
                onValueChange={(v) => setS({ ...s, group_id: v === 'none' ? '' : v })}
              >
                <SelectTrigger id="svc-group">
                  <SelectValue placeholder="No group" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">No group</SelectItem>
                  {groups.map((g) => (
                    <SelectItem key={g.id} value={g.id}>
                      {g.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
            <Field id="svc-tags" label="Tags" hint="Press Enter or comma to add a tag.">
              <div className="flex min-h-[40px] flex-wrap items-center gap-1 rounded-md border border-border bg-surface2/40 px-2 py-1.5">
                <datalist id="service-module-tags">{serviceTags.map(t => <option key={t.id} value={t.name} />)}</datalist>
                {s.tags.map((t) => (
                  <span
                    key={t}
                    className="inline-flex items-center gap-1 rounded-full bg-primary/10 px-2 py-0.5 text-xs text-primary"
                  >
                    {t}
                    <button
                      type="button"
                      className="hover:text-danger"
                      aria-label={`Remove tag ${t}`}
                      onClick={() => removeTag(t)}
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </span>
                ))}
                <input
                  {...described('svc-tags', { hint: true })}
                  list="service-module-tags"
                  value={tagDraft}
                  onChange={(e) => setTagDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ',') {
                      e.preventDefault()
                      addTag(tagDraft)
                    } else if (e.key === 'Backspace' && !tagDraft && s.tags.length > 0) {
                      e.preventDefault()
                      setS({ ...s, tags: s.tags.slice(0, -1) })
                    }
                  }}
                  onBlur={() => tagDraft && addTag(tagDraft)}
                  placeholder={s.tags.length === 0 ? 'prod, edge…' : ''}
                  className="flex-1 min-w-[60px] bg-transparent text-xs outline-none"
                />
              </div>
            </Field>
          </div>

          <div className="space-y-3 rounded-md border border-border p-3">
            <div className="text-xs font-semibold uppercase tracking-wider text-muted">
              Ownership & availability objective
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Field id="svc-owner-team" label="Owner / team" hint="Who responds when this monitor fails.">
                <Input
                  {...described('svc-owner-team', { hint: true })}
                  maxLength={255}
                  placeholder="e.g. Payments on-call"
                  value={s.owner_team}
                  onChange={(e) => setS({ ...s, owner_team: e.target.value })}
                />
              </Field>
              <Field id="svc-runbook" label="Runbook link" error={runbookErr} hint="Shown on the monitor so responders can follow the procedure.">
                <Input
                  {...described('svc-runbook', { hint: true, error: runbookErr })}
                  type="url"
                  inputMode="url"
                  placeholder="https://wiki.example.com/runbooks/api"
                  value={s.runbook_url}
                  onChange={(e) => setS({ ...s, runbook_url: e.target.value })}
                />
              </Field>
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <Field
                id="svc-target"
                label="Target availability (%)"
                error={targetError}
                hint={defaultTargetPct != null
                  ? `Blank uses the default target (${defaultTargetPct}%).`
                  : 'Blank uses the appliance default target.'}
              >
                <Input
                  {...described('svc-target', { hint: true, error: targetError })}
                  type="number"
                  inputMode="decimal"
                  min={0.001}
                  max={100}
                  step="any"
                  placeholder={defaultTargetPct != null ? String(defaultTargetPct) : 'Default'}
                  value={s.sla_target_pct}
                  onChange={(e) => setS({ ...s, sla_target_pct: e.target.value })}
                />
              </Field>
              <Field id="svc-criticality" label="Business criticality" hint="Used to rank exposure on the Availability page.">
                <Select
                  value={s.criticality || 'none'}
                  onValueChange={(v) => setS({ ...s, criticality: v === 'none' ? '' : v as ServiceCriticality })}
                >
                  <SelectTrigger {...described('svc-criticality', { hint: true })}>
                    <SelectValue placeholder="Not classified" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="none">Not classified</SelectItem>
                    {CRITICALITY_OPTIONS.map((option) => (
                      <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field id="svc-business-owner" label="Business owner">
                <Input
                  id="svc-business-owner"
                  maxLength={255}
                  placeholder="Team or person accountable"
                  value={s.business_owner}
                  onChange={(e) => setS({ ...s, business_owner: e.target.value })}
                />
              </Field>
            </div>
            <p className="text-xs text-muted">
              Target compliance is judged on confirmed incidents. Customer impact is assessed only for services with a
              business group and criticality.
            </p>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <Field id="svc-interval" label="Normal check interval (seconds)">
              <Input
                id="svc-interval"
                type="number"
                min={10}
                max={3600}
                value={s.check_interval}
                onChange={(e) => setS({ ...s, check_interval: Number(e.target.value) })}
              />
            </Field>
            <Field id="svc-timeout" label="Timeout (seconds)">
              <Input
                id="svc-timeout"
                type="number"
                min={1}
                max={60}
                value={s.timeout}
                onChange={(e) => setS({ ...s, timeout: Number(e.target.value) })}
              />
            </Field>
          </div>

          <div className="space-y-3 rounded-md border border-border p-3">
            <div className="text-xs font-semibold uppercase tracking-wider text-muted">
              Failure confirmation
            </div>
            <div className="grid grid-cols-2 gap-3">
              <Field id="svc-retry-count" label="Consecutive failures to confirm Down">
                <Input
                  id="svc-retry-count"
                  type="number"
                  min={1}
                  max={10}
                  value={s.retry_count}
                  onChange={(e) =>
                    setS({ ...s, retry_count: Math.max(1, Math.min(10, Number(e.target.value) || 1)) })
                  }
                />
              </Field>
              <Field id="svc-retry-delay" label="Delay between confirmation attempts (seconds)">
                <Input
                  id="svc-retry-delay"
                  type="number"
                  min={1}
                  max={600}
                  value={s.retry_delay_s}
                  onChange={(e) =>
                    setS({ ...s, retry_delay_s: Math.max(1, Math.min(600, Number(e.target.value) || 10)) })
                  }
                />
              </Field>
            </div>
            <p className="text-xs text-muted">
              {s.retry_count === 1 ? 'Down is confirmed on the first failed check.' : `The initial failed check plus ${s.retry_count - 1} ${s.retry_count === 2 ? 'retry' : 'retries'}, waiting ${s.retry_delay_s}s after each failed attempt. Any success resets confirmation.`}
              {' '}Applies to controller and sensor checks. Each attempt is retained in diagnostics; SLA downtime begins when Down is confirmed.
            </p>
            <div className="border-t border-border pt-3">
              <div className="mb-3 text-xs font-semibold uppercase tracking-wider text-muted">Recovery</div>
              <Field id="svc-down-interval" label="Check interval while Down (seconds)" hint="The first successful check closes the incident and restores the normal schedule. Checks never overlap.">
                <Input {...described('svc-down-interval', { hint: true })} type="number" min={10} max={3600} value={s.down_check_interval}
                  onChange={(e) => setS({ ...s, down_check_interval: Math.max(10, Math.min(3600, Number(e.target.value) || 30)) })} />
              </Field>
            </div>
            <Field id="svc-parent" label="Depends on (parent)" error={parentError} hint="Child is skipped while its parent is Down — prevents duplicate alerts. A monitor cannot depend on itself or on one of its dependents.">
              <Select
                value={s.parent_check_id || 'none'}
                onValueChange={(v) => { setParentError(null); setS({ ...s, parent_check_id: v === 'none' ? '' : v }) }}
              >
                <SelectTrigger {...described('svc-parent', { hint: true, error: parentError })}>
                  <SelectValue placeholder="No dependency" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">No dependency</SelectItem>
                  {parentOptions.map((p) => (
                    <SelectItem key={p.id} value={p.id}>
                      {p.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
          </div>

          {testResult && <ServiceTestResultPanel result={testResult} />}

          {saveError && (
            <div role="alert" className="flex items-start gap-2 rounded-md border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{saveError}</span>
            </div>
          )}

          <DialogFooter className="justify-between">
            <div>
              {s.check_type === 'http' && (
                <Button
                  type="button"
                  variant="outline"
                  disabled={
                    testConfig.isPending ||
                    !s.name.trim() ||
                    !hostFromUrl(s.target_url) ||
                    (
                      s.credential_id !== '' &&
                      s.target_url.toLowerCase().startsWith('http://') &&
                      effectiveCredentialAuthType !== 'ntlm' &&
                      !s.http_allow_insecure_auth
                    )
                  }
                  onClick={() => {
                    setTestResult(null)
                    testConfig.mutate()
                  }}
                >
                  {testConfig.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
                  {testConfig.isPending ? 'Testing…' : 'Test URL & authentication'}
                </Button>
              )}
            </div>
            <div className="flex gap-2">
            <Button type="button" variant="outline" onClick={requestClose}>
              Cancel
            </Button>
            <Button type="submit" disabled={save.isPending}>
              {save.isPending && <Loader2 className="h-4 w-4 animate-spin" />}
              {isEdit ? 'Save changes' : isDuplicate ? 'Create duplicate' : 'Create check'}
            </Button>
            </div>
          </DialogFooter>
        </form>
      </DialogContent>
      <ConfirmDialog
        open={confirmDiscard}
        onOpenChange={setConfirmDiscard}
        title="Discard unsaved changes?"
        description="Your edits to this monitor have not been saved. Closing now discards them."
        confirmText="Discard changes"
        cancelText="Keep editing"
        destructive
        onConfirm={() => { setConfirmDiscard(false); onOpenChange(false) }}
      />
    </Dialog>
  )
}
