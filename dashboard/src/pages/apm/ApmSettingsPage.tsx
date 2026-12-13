import { ApplicationInventory } from './ApplicationInventory'
import { regionalDate } from '@/lib/regionalTime'
import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Plus, Trash2, Copy, Check, KeyRound, Loader2, ShieldCheck, Ticket, Terminal, Eye, Pencil,
} from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, copyText, relativeTime } from '@/lib/utils'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { Switch } from '@/components/ui/Switch'
import { FormField } from '@/components/ui/FormField'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/Select'
import { Badge } from '@/components/ui/Badge'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { toast } from '@/components/ui/Toast'
import { ApmPageHeader } from '@/components/apm/ApmPageHeader'
import { KbLink } from '@/components/apm/KbLink'
import { ApmAgentsTab } from './ApmAgentsTab'

interface RumSdkOptions {
  service_name: string
  version: string
  sample_rate_percent: number
  replay_sample_rate_percent: number
  track_actions: boolean
  track_long_tasks: boolean
  consent: 'granted' | 'pending'
  privacy: 'mask-user-input' | 'strict'
  /** Route grouping applied at intake: `match` glob → `name`. */
  route_rules?: Array<{ match: string; name: string }>
}

interface IngestKey {
  id: string
  name: string
  kind: 'sdk' | 'rum'
  key_prefix: string
  env: string | null
  origin_allowlist: string[]
  application_id: string | null
  enabled: boolean
  last_used_at: string | null
  collection?: { stored_at?: string; accepted_at?: string; rejected_at?: string; reason?: string; sdk_version?: string } | null
  revoked_at: string | null
  created_at: string
  rum_options: RumSdkOptions | null
  /** Public browser keys can be shown again; secret collector keys never can. */
  key_recoverable: boolean
}

interface CreatedKeyConfig extends IngestKey {
  key: string
}

interface EnrollmentToken {
  id: string
  token_prefix: string
  kind: 'sdk' | 'rum'
  env: string | null
  max_uses: number
  uses: number
  expires_at: string | null
  revoked_at: string | null
  created_at: string
}

interface Environment {
  id: string
  name: string
}

const SETTINGS_TABS = [
  { key: 'applications', label: 'Applications' },
  { key: 'history', label: 'Change history' },
  { key: 'agents', label: 'APM agents' },
  { key: 'start', label: 'Getting started' },
  { key: 'keys', label: 'Ingest keys' },
  { key: 'maps', label: 'Source maps' },
  { key: 'quality', label: 'Data quality' },
] as const
type SettingsTab = typeof SETTINGS_TABS[number]['key']

export function ApmSettingsPage() {
  const qc = useQueryClient()
  const [params, setParams] = useSearchParams()
  const requestedTab = params.get('tab')
  const tab: SettingsTab = SETTINGS_TABS.some((item) => item.key === requestedTab)
    ? requestedTab as SettingsTab
    : 'agents'
  const setTab = (t: SettingsTab) => {
    const n = new URLSearchParams(params); n.set('tab', t); setParams(n, { replace: true })
  }
  const [formOpen, setFormOpen] = useState(false)
  const [formKind, setFormKind] = useState<'sdk' | 'rum'>('sdk')
  const [formOrigin, setFormOrigin] = useState('')
  const [revoking, setRevoking] = useState<IngestKey | null>(null)
  const [createdKey, setCreatedKey] = useState<CreatedKeyConfig | null>(null)
  const [viewing, setViewing] = useState<IngestKey | null>(null)
  const [editing, setEditing] = useState<IngestKey | null>(null)

  const openCreateKey = (kind: 'sdk' | 'rum' = 'sdk', origin = '') => {
    setFormKind(kind)
    setFormOrigin(origin)
    setFormOpen(true)
  }

  useEffect(() => {
    if (params.get('create') !== 'rum') return
    openCreateKey('rum', params.get('origin') ?? '')
    const next = new URLSearchParams(params)
    next.set('tab', 'keys')
    next.delete('create')
    next.delete('origin')
    setParams(next, { replace: true })
  // Consume this navigation command once; reacting to every params identity change would reopen the dialog.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params.get('create')])

  const keysQuery = useQuery<IngestKey[]>({
    queryKey: ['apm', 'ingest-keys'],
    enabled: tab === 'keys' || tab === 'start' || !!createdKey,
    queryFn: async () => (await api.get('/apm/ingest-keys')).data,
    refetchInterval: (query) => {
      const rows = query.state.data as IngestKey[] | undefined
      return createdKey?.kind === 'rum' && !rows?.find((key) => key.id === createdKey.id)?.collection?.stored_at ? 5_000 : false
    },
  })

  const revoke = useMutation({
    mutationFn: async (id: string) => api.delete(`/apm/ingest-keys/${id}`),
    onSuccess: () => {
      toast.success('Ingest key revoked')
      qc.invalidateQueries({ queryKey: ['apm', 'ingest-keys'] })
      setRevoking(null)
    },
    onError: (e: any) => toast.error('Revoke failed', apiErrorMessage(e)),
  })

  const keys = keysQuery.data ?? []

  return (
    <div className="space-y-4">
      <ApmPageHeader
        title="APM Settings"
        description="Agent deployment, ingest keys, and the health of the telemetry pipeline itself."
        article="settings"
      />

      <div className="flex items-center gap-1 overflow-x-auto border-b border-border">
        {SETTINGS_TABS.map((t) => (
          <button
            key={t.key}
            type="button"
            aria-current={tab === t.key ? 'page' : undefined}
            onClick={() => setTab(t.key)}
            className={`-mb-px whitespace-nowrap border-b-2 px-3 py-2 text-sm font-medium transition-colors ${
              tab === t.key ? 'border-primary text-text' : 'border-transparent text-muted hover:text-text'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === 'applications' && <ApplicationInventory />}
      {tab === 'history' && <ApmHistory />}
      {tab === 'agents' && <ApmAgentsTab />}
      {tab === 'start' && <GettingStartedTab keys={keys} onCreateKey={() => openCreateKey('sdk')} />}
      {tab === 'quality' && <><RumRetentionCard /><DataQualityCard /></>}
      {tab === 'maps' && <SourceMapsTab />}

      {tab === 'keys' && (
        <>
      {keysQuery.isError && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-sm text-danger">
          Failed to load ingest keys — {apiErrorMessage(keysQuery.error)}
        </div>
      )}

      <Card>
        <CardHeader className="flex flex-row items-center justify-between">
          <CardTitle className="flex items-center gap-2">
            <KeyRound className="w-4 h-4 text-primary" /> Ingest Keys
          </CardTitle>
          <Button onClick={() => openCreateKey('sdk')}>
            <Plus className="w-4 h-4 mr-1" /> Create ingest key
          </Button>
        </CardHeader>
        <CardContent>
          {keysQuery.isLoading ? (
            <div className="flex items-center gap-2 text-muted py-8 justify-center">
              <Loader2 className="w-4 h-4 animate-spin" /> Loading…
            </div>
          ) : keys.length === 0 ? (
            <div className="text-center text-muted py-10">
              No ingest keys yet. Create one to send server traces or browser telemetry.
            </div>
          ) : (
            <Table>
              <THead>
                <Tr>
                  <Th>Name</Th>
                  <Th>Type</Th>
                  <Th>Key prefix</Th>
                  <Th>Scope</Th>
                  <Th>Status</Th>
                  <Th>Last used</Th>
                  <Th>Created</Th>
                  <Th className="text-right">Actions</Th>
                </Tr>
              </THead>
              <TBody>
                {keys.map((k) => (
                  <Tr key={k.id}>
                    <Td className="font-medium text-text">{k.name}</Td>
                    <Td><Badge variant="outline">{k.kind.toUpperCase()}</Badge></Td>
                    <Td className="font-mono text-xs">{k.key_prefix}…</Td>
                    <Td className="max-w-[20rem]">
                      <div>{k.env ?? <span className="text-muted">all environments</span>}</div>
                      {k.kind === 'rum' && (
                        <>
                          <div className="mt-0.5 text-xs text-muted">
                            App: <span className="font-mono text-text2">{k.application_id || 'legacy / unbound'}</span>
                          </div>
                          <div className="truncate text-xs text-muted" title={(k.origin_allowlist ?? []).join(', ')}>
                            {(k.origin_allowlist ?? []).join(', ') || 'No browser origins'}
                          </div>
                        </>
                      )}
                    </Td>
                    <Td>
                      {k.revoked_at || !k.enabled ? (
                        <Badge variant="danger">Revoked</Badge>
                      ) : (
                        <Badge variant="success">Active</Badge>
                      )}
                    </Td>
                    <Td className="text-xs text-muted">
                      Authenticated {k.last_used_at
                        ? relativeTime(k.last_used_at)
                        : <span title="No telemetry has ever authenticated with this key">never used</span>}
                      {k.kind === 'rum' && k.enabled && !k.revoked_at && <>
                        <div>Accepted {k.collection?.accepted_at ? relativeTime(k.collection.accepted_at) : '—'}</div>
                        <div>Stored {k.collection?.stored_at ? relativeTime(k.collection.stored_at) : 'unverified'} · SDK {k.collection?.sdk_version || '—'}</div>
                        {k.collection?.rejected_at && <div className="text-warning">{k.collection.reason} · {relativeTime(k.collection.rejected_at)}</div>}
                      </>}
                    </Td>
                    <Td className="text-muted text-xs">
                      {regionalDate(new Date(k.created_at), 'date')}
                    </Td>
                    <Td className="text-right">
                      <div className="flex justify-end gap-0.5">
                        <Button variant="ghost" size="icon" className="h-7 w-7" title="View details and install snippet"
                          onClick={() => setViewing(k)}>
                          <Eye className="h-4 w-4" />
                        </Button>
                        {!k.revoked_at && k.enabled && (
                          <>
                            <Button variant="ghost" size="icon" className="h-7 w-7" title="Edit scope and settings"
                              onClick={() => setEditing(k)}>
                              <Pencil className="h-4 w-4" />
                            </Button>
                            <Button variant="ghost" size="icon" className="h-7 w-7" title="Revoke key"
                              onClick={() => setRevoking(k)}>
                              <Trash2 className="h-4 w-4 text-danger" />
                            </Button>
                          </>
                        )}
                      </div>
                    </Td>
                  </Tr>
                ))}
              </TBody>
            </Table>
          )}
        </CardContent>
      </Card>
        </>
      )}

      <IngestKeyFormDialog
        open={formOpen}
        onOpenChange={setFormOpen}
        defaultKind={formKind}
        defaultOrigin={formOrigin}
        onCreated={(created) => { setFormOpen(false); setCreatedKey(created) }}
      />

      <CopyOnceDialog
        value={createdKey}
        evidence={keys.find((key) => key.id === createdKey?.id)}
        onClose={() => setCreatedKey(null)}
      />

      <KeyDetailsDialog
        keyRow={viewing ? keys.find((k) => k.id === viewing.id) ?? viewing : null}
        onClose={() => setViewing(null)}
        onEdit={(k) => setEditing(k)}
      />

      <EditKeyDialog
        keyRow={editing ? keys.find((k) => k.id === editing.id) ?? editing : null}
        onClose={() => setEditing(null)}
      />

      <ConfirmDialog
        open={!!revoking}
        onOpenChange={(o) => !o && setRevoking(null)}
        title="Revoke ingest key"
        description={revoking ? `Revoke "${revoking.name}"? Agents using it will be rejected within 30s and the key cannot be restored.` : ''}
        confirmText="Revoke"
        destructive
        loading={revoke.isPending}
        onConfirm={() => { if (revoking) revoke.mutate(revoking.id) }}
      />
    </div>
  )
}

// ─── Getting started ────────────────────────────────────────────────────────

function CodeBlock({ code }: { code: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <div className="relative">
      <pre className="overflow-x-auto rounded-md border border-border bg-surface2/50 p-3 text-xs leading-relaxed text-text">
        <code>{code}</code>
      </pre>
      <button
        onClick={async () => {
          if (!(await copyText(code))) {
            toast.error('Could not copy', 'The browser blocked clipboard access — select the text and copy manually.')
            return
          }
          setCopied(true)
          window.setTimeout(() => setCopied(false), 1500)
        }}
        className="absolute right-2 top-2 rounded border border-border bg-surface px-1.5 py-1 text-muted hover:text-text"
        title="Copy"
      >
        {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
      </button>
    </div>
  )
}

/**
 * The onboarding path that did not exist: this screen used to show a key table
 * and nothing else, so a new operator had a key and no idea what to do with it.
 * Endpoint URLs are derived from the browser's origin, which is by definition
 * an address that reaches this appliance.
 */
function GettingStartedTab({ keys, onCreateKey }: { keys: IngestKey[]; onCreateKey: () => void }) {
  const origin = window.location.origin
  const sdkKeys = keys.filter((k) => k.kind === 'sdk' && k.enabled && !k.revoked_at)
  const [selectedKey, setSelectedKey] = useState('')
  const activeKey = sdkKeys.find(k => k.id === selectedKey) ?? sdkKeys[0]
  const keyPlaceholder = activeKey ? `${activeKey.key_prefix}…` : 'zpi_your_key_here'
  const [service, setService] = useState('hello-service')
  const [environment, setEnvironment] = useState('')
  const env = activeKey?.env || environment
  const quality = useQuery<DataQuality>({
    queryKey: ['apm', 'data-quality', false],
    queryFn: async () => (await api.get('/apm/data-quality?hours=24')).data,
    refetchInterval: 30_000,
  })
  const storage = quality.data?.stored.find(row => row.service === service.trim() && row.env === env.trim())

  const steps: { title: string; body: React.ReactNode }[] = [
    {
      title: 'Create an ingest key',
      body: (
        <>
          <p className="text-sm text-muted">
            Every producer authenticates with a <code className="rounded bg-surface2 px-1">zpi_</code> key scoped to an
            environment. Create one per environment (or per service, if you want to revoke them independently).
          </p>
          {sdkKeys.length === 0 ? (
            <Button size="sm" className="mt-2" onClick={onCreateKey}>
              <Plus className="h-4 w-4" /> Create ingest key
            </Button>
          ) : (
            <p className="mt-2 flex items-center gap-1.5 text-xs text-success">
              <Check className="h-3.5 w-3.5" /> {sdkKeys.length} SDK key{sdkKeys.length === 1 ? '' : 's'} configured
            </p>
          )}
        </>
      ),
    },
    {
      title: 'Point an OpenTelemetry SDK at the appliance',
      body: (
        <>
          <p className="mb-2 text-sm text-muted">
            The receiver accepts <strong>OTLP/HTTP protobuf (recommended) and JSON</strong>. Use the local managed
            gateway when the ZenPlus APM agent is installed; direct SDK export is available for advanced deployments.
          </p>
          <CodeBlock code={`export OTEL_EXPORTER_OTLP_ENDPOINT="${origin}"
export OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer ${keyPlaceholder}"
export OTEL_SERVICE_NAME="checkout-service"
export OTEL_RESOURCE_ATTRIBUTES="deployment.environment=${env || "<environment>"},service.version=1.4.2"`} />
        </>
      ),
    },
    {
      title: 'Verify spans are arriving',
      body: (
        <>
          <p className="mb-2 text-sm text-muted">
            Send one span by hand. A <code className="rounded bg-surface2 px-1">{'{"partialSuccess":{}}'}</code> response
            means it was accepted.
          </p>
          <CodeBlock code={`curl -sS -X POST ${origin}/v1/traces \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keyPlaceholder}" \\
  -d '{"resourceSpans":[{"resource":{"attributes":[
        {"key":"service.name","value":{"stringValue":"hello-service"}}]},
      "scopeSpans":[{"spans":[{
        "traceId":"5b8efff798038103d269b633813fc60c",
        "spanId":"eee19b7ec3c1b174","name":"GET /health","kind":2,
        "startTimeUnixNano":"'$(date +%s)'000000000",
        "endTimeUnixNano":"'$(date +%s)'100000000",
        "status":{"code":1}}]}]}]}'`} />
          <div className="mt-3 grid gap-2 sm:grid-cols-3">
            <FormField label="Active SDK key"><select className="w-full rounded border border-border bg-surface p-2 text-sm" value={activeKey?.id || ''} onChange={event => setSelectedKey(event.target.value)}>
              {sdkKeys.map(k => <option key={k.id} value={k.id}>{k.name}</option>)}
            </select></FormField>
            <FormField label="Service"><Input value={service} onChange={event => setService(event.target.value)} /></FormField>
            <FormField label="Environment"><Input disabled={!!activeKey?.env} value={env} onChange={event => setEnvironment(event.target.value)} /></FormField>
          </div>
          <p role="status" className="mt-2 text-xs text-muted">
            {quality.isError ? 'Storage check unavailable' : !activeKey ? 'No active SDK key' : !env.trim() || !service.trim() ? 'Select a service and environment'
              : storage ? `${storage.spans} stored spans · ${storage.transactions} incoming transactions in 15m across all producers for this service and environment`
                : 'No stored spans verified for this service and environment in 15m'}
          </p>
        </>
      ),
    },
    {
      title: 'Set a reliability target',
      body: (
        <p className="text-sm text-muted">
          Services and traces populate on their own. What does <em>not</em> happen automatically is paging: define an SLO
          so error-budget burn raises an alert, and add a synthetic scenario for the journeys that matter most.
        </p>
      ),
    },
  ]

  return (
    <div className="space-y-3">
      <Card>
        <CardHeader className="flex flex-row items-start justify-between">
          <div>
            <CardTitle className="flex items-center gap-2">
              <Terminal className="h-4 w-4 text-primary" /> Instrument your first service
            </CardTitle>
            <p className="mt-1 text-xs text-muted">
              Four steps from an empty APM module to a service reporting golden signals.
            </p>
          </div>
          <KbLink article="getting-started" label="Full setup guide" />
        </CardHeader>
        <CardContent className="space-y-5">
          {steps.map((s, i) => (
            <div key={s.title} className="flex gap-3">
              <span className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full border border-border bg-surface2 text-xs font-semibold text-text">
                {i + 1}
              </span>
              <div className="min-w-0 flex-1">
                <div className="mb-1 text-sm font-medium text-text">{s.title}</div>
                {s.body}
              </div>
            </div>
          ))}
        </CardContent>
      </Card>
    </div>
  )
}

// ─── Enrollment tokens ──────────────────────────────────────────────────────

/**
 * Short-lived, use-capped tokens a host redeems for its own ingest key, so a
 * provisioning script never has to carry a long-lived credential. The API has
 * shipped these since the module launched; this is the first UI for them.
 */
function EnrollmentTokensTab() {
  const qc = useQueryClient()
  const [created, setCreated] = useState<string | null>(null)
  const [revoking, setRevoking] = useState<EnrollmentToken | null>(null)
  const [env, setEnv] = useState('prod')
  const [maxUses, setMaxUses] = useState('1')
  const [hours, setHours] = useState('720')

  const q = useQuery<EnrollmentToken[]>({
    queryKey: ['apm', 'enrollment-tokens'],
    queryFn: async () => (await api.get('/apm/enrollment-tokens')).data,
  })
  const envs = useQuery<Environment[]>({
    queryKey: ['apm', 'environments'],
    queryFn: async () => (await api.get('/apm/environments')).data,
  })
  const create = useMutation({
    mutationFn: async () => (await api.post('/apm/enrollment-tokens', {
      kind: 'sdk', env, max_uses: Number(maxUses) || 1, expires_in_hours: Number(hours) || 720,
    })).data,
    onSuccess: (d: { token: string }) => {
      qc.invalidateQueries({ queryKey: ['apm', 'enrollment-tokens'] })
      setCreated(d.token)
    },
    onError: (e: any) => toast.error('Could not create token', apiErrorMessage(e)),
  })
  const revoke = useMutation({
    mutationFn: async (id: string) => api.delete(`/apm/enrollment-tokens/${id}`),
    onSuccess: () => {
      toast.success('Enrollment token revoked')
      qc.invalidateQueries({ queryKey: ['apm', 'enrollment-tokens'] })
      setRevoking(null)
    },
    onError: (e: any) => toast.error('Revoke failed', apiErrorMessage(e)),
  })

  const tokens = q.data ?? []
  const state = (t: EnrollmentToken) => {
    if (t.revoked_at) return <Badge variant="danger">Revoked</Badge>
    if (t.expires_at && new Date(t.expires_at) < new Date()) return <Badge variant="outline">Expired</Badge>
    if (t.uses >= t.max_uses) return <Badge variant="outline">Used up</Badge>
    return <Badge variant="success">Available</Badge>
  }

  return (
    <>
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Ticket className="h-4 w-4 text-primary" /> Enrollment tokens
          </CardTitle>
          <p className="text-xs text-muted">
            A one-shot token a host redeems for its own ingest key at provisioning time. Prefer these over baking a
            long-lived <code className="rounded bg-surface2 px-1">zpi_</code> key into an image — a token expires, is
            use-capped, and can be revoked before it is ever redeemed.
          </p>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-end gap-2">
            <FormField label="Environment">
              <Select value={env} onValueChange={setEnv}>
                <SelectTrigger className="w-40"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {(envs.data ?? []).map((e) => <SelectItem key={e.id} value={e.name}>{e.name}</SelectItem>)}
                </SelectContent>
              </Select>
            </FormField>
            <FormField label="Max uses">
              <Input className="w-24" type="number" min={1} max={100} value={maxUses}
                onChange={(e) => setMaxUses(e.target.value)} />
            </FormField>
            <FormField label="Expires in (hours)">
              <Input className="w-32" type="number" min={1} max={8760} value={hours}
                onChange={(e) => setHours(e.target.value)} />
            </FormField>
            <Button size="sm" disabled={create.isPending} onClick={() => create.mutate()}>
              {create.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Plus className="h-4 w-4" />}
              Generate token
            </Button>
          </div>

          {q.isLoading ? (
            <div className="flex items-center justify-center gap-2 py-8 text-muted">
              <Loader2 className="h-4 w-4 animate-spin" /> Loading…
            </div>
          ) : tokens.length === 0 ? (
            <div className="py-8 text-center text-sm text-muted">
              No enrollment tokens. Generate one when provisioning a host that should self-register.
            </div>
          ) : (
            <Table>
              <THead>
                <Tr>
                  <Th>Token</Th><Th>Environment</Th><Th className="text-right">Uses</Th>
                  <Th>Expires</Th><Th>State</Th><Th className="text-right">Actions</Th>
                </Tr>
              </THead>
              <TBody>
                {tokens.map((t) => (
                  <Tr key={t.id}>
                    <Td className="font-mono text-xs">{t.token_prefix}…</Td>
                    <Td>{t.env ?? <span className="text-muted">all</span>}</Td>
                    <Td className="text-right tabular-nums">{t.uses} / {t.max_uses}</Td>
                    <Td className="text-xs text-muted">
                      {t.expires_at ? regionalDate(new Date(t.expires_at), 'datetime') : 'never'}
                    </Td>
                    <Td>{state(t)}</Td>
                    <Td className="text-right">
                      {!t.revoked_at && (
                        <Button variant="ghost" size="sm" onClick={() => setRevoking(t)}>
                          <Trash2 className="h-4 w-4 text-danger" />
                        </Button>
                      )}
                    </Td>
                  </Tr>
                ))}
              </TBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <CopyOnceDialog value={created} onClose={() => setCreated(null)} />
      <ConfirmDialog
        open={!!revoking}
        onOpenChange={(o) => !o && setRevoking(null)}
        title="Revoke enrollment token"
        description="Revoke this token? Hosts that have not redeemed it yet will fail to enrol."
        confirmText="Revoke"
        destructive
        loading={revoke.isPending}
        onConfirm={() => { if (revoking) revoke.mutate(revoking.id) }}
      />
    </>
  )
}

// ─── Data quality ───────────────────────────────────────────────────────────

interface DataQuality {
  ingest: {
    accepted: number; rejected: number; dropped: number; skewed: number
    flushes: number; reject_rate: number; queue_depth: number | null
    series: { t: string; accepted: number; rejected: number; dropped: number }[]
  }
  stored: { service: string; env: string; spans: number; transactions: number }[]
  services: { name: string; env: string; transactions_15m: number; spans_15m: number; health: string; last_seen_at: string | null; silent_for_s: number | null; reporting: boolean }[]
  agent_forwarders: {
    agent_id: string; hostname: string; agent_status: string
    fresh: boolean; gateway_healthy: boolean | null; discovered?: number; instrumented?: number; receiving_apps: number
    enabled?: boolean; failed?: number; spans_forwarded_1m?: number
    export_errors_1m?: number; spool_depth_spans?: number; last_error?: string
  }[]
  health: 'ok' | 'issues'
  issues: string[]
}

function DqStat({ label, value, tone }: { label: string; value: React.ReactNode; tone?: 'danger' | 'warning' }) {
  return (
    <div className="rounded-lg border border-border bg-surface2/30 px-3 py-2">
      <div className="text-xs text-muted">{label}</div>
      <div className={`mt-0.5 text-lg font-semibold tabular-nums ${
        tone === 'danger' ? 'text-danger' : tone === 'warning' ? 'text-warning' : 'text-text'}`}>
        {value}
      </div>
    </div>
  )
}

function ApmHistory() {
  const query = useQuery<{ changes: { id: string; hostname: string; service: string; env: string; command: string; status: string; created_at: string }[]
    review: { id: string; service: string; env: string; requested: string; requested_env: string; deployed_at: string }[] }>({
    queryKey: ['apm','history'], queryFn: async () => (await api.get('/apm/instrumentation-history')).data,
  })
  if (query.isError) return <p className="text-danger">{apiErrorMessage(query.error)}</p>
  if (!query.data) return <p>Loading changes…</p>
  return <Card><CardHeader><CardTitle>Deployment review</CardTitle></CardHeader>
    <CardContent className="space-y-3 text-sm">
      <p className="text-muted">Potential mismatches among the latest 500 agent deployments. Confirm the mapping at deployment time before correcting history.</p>
      {!query.data.review.length && <p>No mismatches found with a prior successful command.</p>}
      {query.data.review.map(x => <p className="text-warning" key={x.id}>{relativeTime(x.deployed_at)} · {x.service} / {x.env} · requested {x.requested} / {x.requested_env}</p>)}
      <h4 className="font-medium">Latest instrumentation commands</h4>
      <Table><THead><Tr><Th>Host</Th><Th>Service</Th><Th>Environment</Th><Th>Command</Th><Th>Result</Th><Th>Submitted</Th></Tr></THead>
        <TBody>{query.data.changes.map(c => <Tr key={c.id}><Td>{c.hostname}</Td><Td>{c.service || '—'}</Td><Td>{c.env || '—'}</Td><Td>{c.command}</Td><Td>{c.status}</Td><Td>{relativeTime(c.created_at)}</Td></Tr>)}</TBody>
      </Table>
    </CardContent>
  </Card>
}

function DataQualityCard() {
  const [all, setAll] = useState(false)
  const q = useQuery<DataQuality>({
    queryKey: ['apm', 'data-quality', all],
    queryFn: async () => (await api.get(`/apm/data-quality?hours=24&include_disabled=${all}`)).data,
    refetchInterval: 30000,
  })
  const d = q.data

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <ShieldCheck className="w-4 h-4 text-primary" /> Data Quality
        </CardTitle>
        <p className="text-xs text-muted">
          Monitors the telemetry pipeline itself — rejected or clock-skewed spans, flush
          failures, silent services and agent forwarder health — so bad data is caught
          before it corrupts dashboards. Counters cover the last 24 hours.
        </p>
      </CardHeader>
      <CardContent className="space-y-4">
        {q.isError && (
          <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-sm text-danger">
            Failed to load — {apiErrorMessage(q.error)}
          </div>
        )}
        {d && (
          <>
            <div className={`flex items-center gap-2 rounded-lg border px-3 py-2 text-sm ${
              d.health === 'ok'
                ? 'border-success/30 bg-success/10 text-success'
                : 'border-warning/40 bg-warning/10 text-warning'}`}>
              {d.health === 'ok'
                ? <><Check className="h-4 w-4 shrink-0" /> No current pipeline warnings. Check each application below.</>
                : <div>{d.issues.map((i, n) => <div key={n}>• {i}</div>)}</div>}
            </div>

            <div className="grid gap-2 sm:grid-cols-5">
              <DqStat label="Spans accepted" value={d.ingest.accepted.toLocaleString()} />
              <DqStat label="Rejected" value={d.ingest.rejected.toLocaleString()}
                tone={d.ingest.rejected ? 'warning' : undefined} />
              <DqStat label="Clock-skewed" value={d.ingest.skewed.toLocaleString()}
                tone={d.ingest.skewed ? 'warning' : undefined} />
              <DqStat label="Dropped (flush)" value={d.ingest.dropped.toLocaleString()}
                tone={d.ingest.dropped ? 'danger' : undefined} />
              <DqStat label="Queue depth" value={d.ingest.queue_depth ?? '—'} />
            </div>

            {d.services.length > 0 && (
              <div>
                <div className="mb-1.5 text-xs font-medium uppercase tracking-wide text-muted">
                  Service reporting freshness
                </div>
                <div className="flex flex-wrap gap-2">
                  {d.services.map((s) => (
                    <span key={JSON.stringify([s.name, s.env])} className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs ${
                      s.reporting
                        ? 'border-border bg-surface2 text-text2'
                        : 'border-danger/40 bg-danger/10 text-danger'}`}>
                      <span className={`h-1.5 w-1.5 rounded-full ${s.reporting ? 'bg-success' : 'bg-danger'}`} />
                      {s.name} · {s.env || 'unassigned'}
                      <span className="text-muted">{s.transactions_15m} incoming · {s.spans_15m} spans in 15m · Last incoming {s.last_seen_at ? relativeTime(s.last_seen_at) : 'unverified'}</span>
                    </span>
                  ))}
                </div>
              </div>
            )}

            <label className="flex items-center gap-2 text-xs text-muted"><input type="checkbox" checked={all} onChange={event => setAll(event.target.checked)} />Include disabled agents</label>
            {d.agent_forwarders.length > 0 && (
              <div>
                <div className="mb-1.5 text-xs font-medium uppercase tracking-wide text-muted">
                  Agent APM forwarders
                </div>
                <Table>
                  <THead>
                    <Tr>
                      <Th>Host</Th><Th>Agent</Th><Th>Gateway</Th><Th>Runtimes</Th><Th>Instrumented</Th><Th>Apps with incoming requests · 15m</Th><Th>Delivery</Th>
                      <Th className="text-right">Spans/min</Th>
                      <Th className="text-right">Export errors</Th>
                      <Th className="text-right">Spool</Th>
                      <Th>Last error</Th>
                    </Tr>
                  </THead>
                  <TBody>
                    {d.agent_forwarders.map((f) => (
                      <Tr key={f.agent_id}>
                        <Td className="font-medium text-text">{f.hostname}</Td>
                        <Td>{f.agent_status}</Td>
                        <Td>{!f.enabled ? 'Off' : f.gateway_healthy == null ? 'Unknown' : f.gateway_healthy ? 'Healthy' : 'Unhealthy'}</Td>
                        <Td>{f.discovered ?? '—'}</Td>
                        <Td>{f.instrumented ?? '—'}{f.failed ? <span className="text-danger"> · {f.failed} failed</span> : null}</Td>
                        <Td>{f.receiving_apps || 'None verified'}</Td>
                        <Td>{!f.enabled ? 'Off' : !f.fresh ? 'Unknown' : f.export_errors_1m ? 'Export errors' : f.spans_forwarded_1m ? 'Forwarding' : 'Idle'}</Td>
                        <Td className="text-right tabular-nums">{f.spans_forwarded_1m ?? '—'}</Td>
                        <Td className={`text-right tabular-nums ${f.export_errors_1m ? 'text-danger' : ''}`}>
                          {f.export_errors_1m ?? '—'}
                        </Td>
                        <Td className="text-right tabular-nums">{f.spool_depth_spans ?? '—'}</Td>
                        <Td className="max-w-[16rem] truncate text-xs text-muted" title={f.last_error || ''}>
                          {f.last_error || '—'}
                        </Td>
                      </Tr>
                    ))}
                  </TBody>
                </Table>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  )
}

function parseRumOrigins(raw: string): { origins: string[]; error: string | null } {
  const values = raw.split(/[\n,]/).map((value) => value.trim()).filter(Boolean)
  if (!values.length) return { origins: [], error: 'Add at least one browser origin.' }
  const origins: string[] = []
  for (const value of values) {
    try {
      if (value.includes('*')) throw new Error('wildcard')
      const url = new URL(value)
      if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password
        || (url.pathname && url.pathname !== '/') || url.search || url.hash) {
        throw new Error('invalid')
      }
      origins.push(url.origin)
    } catch {
      return {
        origins: [],
        error: `“${value}” is not an exact HTTP(S) origin. Remove paths, credentials, queries, fragments, and wildcards.`,
      }
    }
  }
  return { origins: Array.from(new Set(origins)), error: null }
}

function IngestKeyFormDialog({ open, onOpenChange, onCreated, defaultKind, defaultOrigin }: {
  open: boolean
  onOpenChange: (o: boolean) => void
  onCreated: (created: CreatedKeyConfig) => void
  defaultKind: 'sdk' | 'rum'
  defaultOrigin: string
}) {
  const qc = useQueryClient()
  const [name, setName] = useState('')
  const [env, setEnv] = useState<string>('prod')
  const [kind, setKind] = useState<'sdk' | 'rum'>('sdk')
  const [rumForm, setRumForm] = useState<RumFormState>(emptyRumForm)
  const setRum = (patch: Partial<RumFormState>) => setRumForm((s) => ({ ...s, ...patch }))

  useEffect(() => {
    if (!open) return
    setKind(defaultKind)
    setName(defaultKind === 'rum' ? 'browser-rum-prod' : '')
    setRumForm({ ...emptyRumForm(), origins: defaultOrigin })
  }, [open, defaultKind, defaultOrigin])

  const errors = useMemo(() => rumFormErrors(rumForm), [rumForm])
  const originError = kind === 'rum' ? errors.origin : null
  const applicationError = kind === 'rum' ? errors.application : null

  const envs = useQuery<Environment[]>({
    queryKey: ['apm', 'environments'],
    queryFn: async () => (await api.get('/apm/environments')).data,
    enabled: open,
  })

  const create = useMutation({
    mutationFn: async () =>
      (await api.post('/apm/ingest-keys', {
        name: name.trim(), kind, env,
        origin_allowlist: kind === 'rum' ? errors.parsedOrigins.origins : [],
        application_id: kind === 'rum' ? rumForm.applicationId.trim() : null,
        rum_options: kind === 'rum' ? rumOptionsPayload(rumForm, errors) : null,
      })).data,
    onSuccess: (data: CreatedKeyConfig) => {
      qc.invalidateQueries({ queryKey: ['apm', 'ingest-keys'] })
      onCreated(data)
    },
    onError: (e: any) => toast.error('Could not create key', apiErrorMessage(e)),
  })

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] max-w-2xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Create ingest key</DialogTitle>
          <DialogDescription>
            Create a secret collector key or a public Browser RUM key restricted to one application and an exact origin allowlist.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <FormField label="Name" required>
            <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="prod-checkout-service" />
          </FormField>
          <FormField label="Type">
            <Select value={kind} onValueChange={(value) => setKind(value as 'sdk' | 'rum')}>
              <SelectTrigger><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="sdk">SDK / Collector (secret zpi_)</SelectItem>
                <SelectItem value="rum">Browser RUM (public origin-scoped zpr_)</SelectItem>
              </SelectContent>
            </Select>
          </FormField>
          <FormField label="Environment">
            <Select value={env} onValueChange={setEnv}>
              <SelectTrigger><SelectValue /></SelectTrigger>
              <SelectContent>
                {(envs.data ?? []).map((e) => (
                  <SelectItem key={e.id} value={e.name}>{e.name}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>
          {kind === 'rum' && (
            <RumConfigFields state={rumForm} set={setRum} errors={errors} />
          )}
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button disabled={!name.trim() || create.isPending || (kind === 'rum' && (
            !!originError || !!applicationError || !rumForm.serviceName.trim() || !!errors.sampling || !!errors.replaySampling || !!errors.routeRules
          ))} onClick={() => create.mutate()}>
            {create.isPending && <Loader2 className="w-4 h-4 mr-1 animate-spin" />}
            Create {kind === 'rum' ? 'RUM key' : 'SDK key'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function htmlAttribute(value: string): string {
  return value.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
}

function buildRumSnippet(key: string, applicationId: string | null, options: RumSdkOptions | null): string {
  if (!options || !key) return ''
  const attributes = [
    ['src', `${window.location.origin}/api/v1/apm/rum/sdk.js`],
    ['data-key', key],
    ['data-app', applicationId ?? ''],
    ['data-service', options.service_name],
    ...(options.version ? [['data-version', options.version]] : []),
    ['data-sample-rate', String(options.sample_rate_percent / 100)],
    ['data-track-actions', String(options.track_actions)],
    ['data-track-long-tasks', String(options.track_long_tasks)],
    ['data-consent', options.consent],
    ['data-privacy', options.privacy],
    ['data-replay-sample-rate', String(options.replay_sample_rate_percent / 100)],
    ['crossorigin', 'anonymous'],
  ]
  return `<script\n${attributes.map(([name, attributeValue]) => `  ${name}="${htmlAttribute(attributeValue)}"`).join('\n')}\n  defer><\/script>`
}

/* ─── Shared RUM configuration form ─────────────────────────────────────── */

interface RumFormState {
  applicationId: string
  origins: string
  serviceName: string
  version: string
  sampleRate: string
  replaySampleRate: string
  trackActions: boolean
  trackLongTasks: boolean
  consent: 'granted' | 'pending'
  privacy: 'mask-user-input' | 'strict'
  /** One rule per line: `/products/* => /products/:slug`. */
  routeRules: string
}

/** Parse the textarea form of route rules; returns the rules and the first bad line. */
function parseRouteRules(text: string): { rules: Array<{ match: string; name: string }>; error: string | null } {
  const rules: Array<{ match: string; name: string }> = []
  for (const raw of text.split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const parts = line.split(/\s*(?:=>|->)\s*/)
    if (parts.length !== 2 || !parts[0].startsWith('/') || !parts[1].startsWith('/')) {
      return { rules, error: `"${line}" — write each rule as /path/pattern => /route/name (both sides start with "/").` }
    }
    rules.push({ match: parts[0], name: parts[1] })
  }
  if (rules.length > 50) return { rules, error: 'At most 50 rules per application.' }
  return { rules, error: null }
}

function routeRulesToText(rules: Array<{ match: string; name: string }> | undefined): string {
  return (rules ?? []).map((rule) => `${rule.match} => ${rule.name}`).join('\n')
}

function emptyRumForm(): RumFormState {
  return {
    applicationId: 'web-app',
    origins: '',
    serviceName: 'web-frontend',
    version: '',
    sampleRate: '100',
    replaySampleRate: '0',
    trackActions: true,
    trackLongTasks: true,
    consent: 'granted',
    privacy: 'mask-user-input',
    routeRules: '',
  }
}

function rumFormFromKey(k: IngestKey): RumFormState {
  const o = k.rum_options
  return {
    applicationId: k.application_id ?? '',
    origins: (k.origin_allowlist ?? []).join('\n'),
    serviceName: o?.service_name ?? k.application_id ?? '',
    version: o?.version ?? '',
    sampleRate: String(o?.sample_rate_percent ?? 100),
    replaySampleRate: String(o?.replay_sample_rate_percent ?? 0),
    trackActions: o?.track_actions ?? true,
    trackLongTasks: o?.track_long_tasks ?? true,
    consent: o?.consent ?? 'granted',
    privacy: o?.privacy ?? 'mask-user-input',
    routeRules: routeRulesToText(o?.route_rules),
  }
}

function rumFormErrors(s: RumFormState) {
  const parsed = parseRumOrigins(s.origins)
  const sampleRateNumber = Number(s.sampleRate)
  const replayRateNumber = Number(s.replaySampleRate)
  return {
    parsedOrigins: parsed,
    origin: !s.origins.trim() ? 'Add at least one exact HTTP(S) browser origin.' : parsed.error,
    application: !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(s.applicationId.trim())
      ? 'Use 1–128 letters, numbers, dots, underscores, or hyphens.'
      : null,
    sampling: !Number.isFinite(sampleRateNumber) || sampleRateNumber < 1 || sampleRateNumber > 100
      ? 'Session sampling must be between 1% and 100%.'
      : null,
    replaySampling: !Number.isFinite(replayRateNumber) || !Number.isInteger(replayRateNumber) || replayRateNumber < 0 || replayRateNumber > 100 || (replayRateNumber > 0 && (s.privacy === 'strict' || !s.trackActions))
      ? 'Choose 0–100%. Replay requires action tracking and masked privacy.'
      : null,
    routeRules: parseRouteRules(s.routeRules).error,
    sampleRateNumber,
    replayRateNumber,
  }
}

function rumOptionsPayload(s: RumFormState, e: ReturnType<typeof rumFormErrors>): RumSdkOptions {
  return {
    service_name: s.serviceName.trim() || s.applicationId.trim(),
    version: s.version.trim(),
    sample_rate_percent: e.sampleRateNumber,
    replay_sample_rate_percent: e.replayRateNumber,
    track_actions: s.trackActions,
    track_long_tasks: s.trackLongTasks,
    consent: s.consent,
    privacy: s.privacy,
    route_rules: parseRouteRules(s.routeRules).rules,
  }
}

function RumConfigFields({ state, set, errors }: {
  state: RumFormState
  set: (patch: Partial<RumFormState>) => void
  errors: ReturnType<typeof rumFormErrors>
}) {
  return (
    <div className="space-y-4 rounded-lg border border-border bg-surface2/30 p-4">
      <div>
        <div className="text-sm font-medium text-text">Browser application scope</div>
        <p className="mt-0.5 text-xs text-muted">
          A public browser key is accepted only for this application and these exact origins.
        </p>
      </div>
      <FormField label="Application ID" required error={errors.application}
        hint="A stable identifier used by filters and application-level key enforcement.">
        <Input value={state.applicationId} onChange={(e) => set({ applicationId: e.target.value })}
          placeholder="customer-portal" autoComplete="off" />
      </FormField>
      <FormField label="Allowed browser origins" required error={errors.origin}
        hint="One per line or comma-separated. A trailing slash is normalized; paths and wildcards are rejected.">
        <textarea
          className="min-h-20 w-full rounded-md border border-border bg-surface px-3 py-2 text-sm text-text outline-none placeholder:text-muted focus:border-primary focus:ring-2 focus:ring-primary/20"
          value={state.origins}
          onChange={(e) => set({ origins: e.target.value })}
          placeholder={'https://portal.example.com\nhttp://192.168.8.19:8080'}
        />
      </FormField>

      <div className="grid gap-4 sm:grid-cols-2">
        <FormField label="Frontend service name" required hint="Used for frontend-to-backend trace pivots.">
          <Input value={state.serviceName} onChange={(e) => set({ serviceName: e.target.value })} placeholder="customer-portal-web" />
        </FormField>
        <FormField label="Release version" hint="Optional; enables release comparison and error context.">
          <Input value={state.version} onChange={(e) => set({ version: e.target.value })} placeholder="2026.08.27" />
        </FormField>
        <FormField label="Session sample rate" error={errors.sampling} hint="Deterministic per-session sampling; errors are retained.">
          <div className="relative">
            <Input type="number" min={1} max={100} step={1} value={state.sampleRate}
              onChange={(e) => set({ sampleRate: e.target.value })} className="pr-8" />
            <span className="pointer-events-none absolute right-3 top-2 text-sm text-muted">%</span>
          </div>
        </FormField>
        <FormField label="Masked click replay" error={errors.replaySampling}
          hint="Off by default. Only coarse geometry after ZenPlusRUM.setReplayConsent(true). Mark private regions data-zp-block.">
          <div className="relative">
            <Input type="number" min={0} max={100} step={1} value={state.replaySampleRate}
              onChange={(e) => set({ replaySampleRate: e.target.value })} className="pr-8" />
            <span className="pointer-events-none absolute right-3 top-2 text-sm text-muted">%</span>
          </div>
        </FormField>
        <FormField label="Consent at startup" hint="Pending sends nothing until ZenPlusRUM.grantConsent() is called.">
          <Select value={state.consent} onValueChange={(value) => set({ consent: value as 'granted' | 'pending' })}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="granted">Granted</SelectItem>
              <SelectItem value="pending">Pending consent</SelectItem>
            </SelectContent>
          </Select>
        </FormField>
        <FormField label="Privacy mode" hint="Input values are never collected; strict mode minimizes user context.">
          <Select value={state.privacy} onValueChange={(value) => set({ privacy: value as 'mask-user-input' | 'strict' })}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="mask-user-input">Mask user input</SelectItem>
              <SelectItem value="strict">Strict minimization</SelectItem>
            </SelectContent>
          </Select>
        </FormField>
      </div>

      <div className="grid gap-2 sm:grid-cols-2">
        <label className="flex items-center justify-between gap-3 rounded-md border border-border bg-surface px-3 py-2">
          <span><span className="block text-sm text-text">User actions</span><span className="block text-xs text-muted">Clicks and interaction timing</span></span>
          <Switch checked={state.trackActions} onCheckedChange={(v) => set({ trackActions: v })} aria-label="Track user actions" />
        </label>
        <label className="flex items-center justify-between gap-3 rounded-md border border-border bg-surface px-3 py-2">
          <span><span className="block text-sm text-text">Long tasks</span><span className="block text-xs text-muted">Main-thread blocking over 50 ms</span></span>
          <Switch checked={state.trackLongTasks} onCheckedChange={(v) => set({ trackLongTasks: v })} aria-label="Track long tasks" />
        </label>
      </div>

      <FormField label="Route grouping" error={errors.routeRules}
        hint={<>Numeric, UUID and e-mail path segments already become <code className="rounded bg-surface2 px-1">:id</code>. Add one rule per line for slugs and sections: <code className="rounded bg-surface2 px-1">*</code> matches one segment, <code className="rounded bg-surface2 px-1">**</code> the rest of the path. First match wins.</>}>
        <textarea
          className="min-h-20 w-full rounded-md border border-border bg-surface px-3 py-2 font-mono text-xs text-text outline-none placeholder:text-muted focus:border-primary focus:ring-2 focus:ring-primary/20"
          value={state.routeRules}
          onChange={(e) => set({ routeRules: e.target.value })}
          spellCheck={false}
          placeholder={'/products/* => /products/:slug\n/docs/** => /docs\n/users/*/orders/* => /users/:user/orders/:order'}
        />
      </FormField>
    </div>
  )
}

function CopyOnceDialog({ value, evidence, onClose }: {
  value: CreatedKeyConfig | string | null
  evidence?: IngestKey
  onClose: () => void
}) {
  const [copied, setCopied] = useState<'key' | 'snippet' | null>(null)
  const created = typeof value === 'string' ? null : value
  const plaintext = typeof value === 'string' ? value : value?.key ?? ''
  const storedAt = evidence?.collection?.stored_at
  const isRum = created?.kind === 'rum' && !!created.rum_options
  const snippet = created && isRum ? buildRumSnippet(plaintext, created.application_id, created.rum_options) : ''
  const copy = async (text: string, target: 'key' | 'snippet') => {
    if (!text) return
    if (!(await copyText(text))) {
      toast.error('Could not copy', 'The browser blocked clipboard access — select the text and copy manually.')
      return
    }
    setCopied(target)
    window.setTimeout(() => setCopied(null), 1500)
    toast.success(target === 'snippet' ? 'Installation snippet copied' : 'Key copied to clipboard')
  }
  return (
    <Dialog open={!!value} onOpenChange={(o) => { if (!o) { setCopied(null); onClose() } }}>
      <DialogContent className={isRum ? 'max-h-[90vh] max-w-2xl overflow-y-auto' : 'max-w-lg'}>
        <DialogHeader>
          <DialogTitle>{isRum ? 'Install Browser RUM' : 'Your new ingest key'}</DialogTitle>
          <DialogDescription>
            {isRum
              ? <>Add this tag before <code className="rounded bg-surface2 px-1">&lt;/head&gt;</code> on every page. The public key is protected by its exact origin allowlist and application binding.</>
              : <>Copy this key now — a secret collector key is stored hashed and <strong>cannot be retrieved again</strong>.</>}
          </DialogDescription>
        </DialogHeader>
        {isRum && (
          <>
            <div className="mt-3">
              <div className="mb-1.5 flex items-center justify-between gap-2">
                <span className="text-xs font-semibold uppercase tracking-wider text-muted">
                  Install snippet — paste before &lt;/head&gt;
                </span>
                <Button variant="outline" size="sm" className="h-7 shrink-0"
                  onClick={() => copy(snippet, 'snippet')} aria-label="Copy installation snippet">
                  {copied === 'snippet'
                    ? <><Check className="h-3.5 w-3.5" /> Copied</>
                    : <><Copy className="h-3.5 w-3.5" /> Copy snippet</>}
                </Button>
              </div>
              <pre className="max-h-72 overflow-auto rounded-md border border-border bg-surface2/60 p-3 text-xs leading-relaxed text-text"><code>{snippet}</code></pre>
            </div>
            <div className={`mt-3 rounded-md border px-3 py-2 text-sm ${storedAt
              ? 'border-success/30 bg-success/10 text-success'
              : 'border-warning/30 bg-warning/10 text-warning'}`} role="status" aria-live="polite">
              {storedAt
                ? <span className="flex items-center gap-2"><Check className="h-4 w-4" /> Stored browser event · {relativeTime(storedAt)}</span>
                : <span className="flex items-center gap-2"><Loader2 className="h-4 w-4 animate-spin" /> {evidence?.collection?.reason || (evidence?.last_used_at ? 'Authenticated · waiting for stored events' : 'Waiting for the first stored browser event…')}</span>}
            </div>
            <p className="mt-2 text-xs text-muted">
              ZenPlus automatically batches events, retries transient failures, respects consent, strips URL queries and fragments, and never captures input values. Revoke and replace this key if its permitted origin or application changes.
            </p>
            <p className="mt-1 text-xs text-muted">
              If your site uses Content Security Policy, allow <code className="rounded bg-surface2 px-1">{window.location.origin}</code> in both <code className="rounded bg-surface2 px-1">script-src</code> and <code className="rounded bg-surface2 px-1">connect-src</code>.
            </p>
            <details className="mt-3 rounded-md border border-border px-3 py-2">
              <summary className="cursor-pointer text-xs font-medium text-text">Get the full request timeline (network → app → database)</summary>
              <ul className="mt-2 space-y-1.5 text-xs text-muted">
                <li><strong className="text-text2">Same-origin requests</strong> report DNS, connect, TLS, wait and download phases automatically.</li>
                <li><strong className="text-text2">Cross-origin APIs and CDNs</strong> must respond with <code className="rounded bg-surface2 px-1">Timing-Allow-Origin: https://your-site.example</code> (or <code className="rounded bg-surface2 px-1">*</code>), otherwise the browser exposes only the total duration.</li>
                <li><strong className="text-text2">Application vs. database time</strong> comes from a <code className="rounded bg-surface2 px-1">Server-Timing: app;dur=12, db;dur=4</code> response header, or automatically from ZenPlus APM traces when the backend is instrumented (the SDK sends <code className="rounded bg-surface2 px-1">traceparent</code> on fetch/XHR).</li>
                <li>Server-Timing on cross-origin responses also needs the <code className="rounded bg-surface2 px-1">Timing-Allow-Origin</code> header above.</li>
              </ul>
            </details>
          </>
        )}
        <details className="mt-3 rounded-md border border-border px-3 py-2">
          <summary className="cursor-pointer text-xs font-medium text-text">{isRum ? 'Show public key' : 'Show key'}</summary>
          <div className="mt-2 flex items-center gap-2">
            <code className="flex-1 break-all rounded-md bg-surface2 px-3 py-2 font-mono text-sm text-text">
              {plaintext}
            </code>
            <Button variant="outline" size="sm" onClick={() => copy(plaintext, 'key')} aria-label="Copy key">
              {copied === 'key' ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
            </Button>
          </div>
        </details>
        <DialogFooter>
          <Button onClick={() => { setCopied(null); onClose() }}>{storedAt ? 'Done' : isRum ? 'I’ll verify later' : 'Done'}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/* ─── View key details ──────────────────────────────────────────────────── */

/**
 * Re-opens everything an operator saw at creation time. A browser RUM key is public
 * by construction — it ships inside every page's HTML — so it is stored recoverably
 * and shown again here with its install snippet. A secret collector key is stored as
 * a hash alone and genuinely cannot be reproduced; this dialog says so instead of
 * pretending otherwise.
 */
function KeyDetailsDialog({ keyRow, onClose, onEdit }: {
  keyRow: IngestKey | null
  onClose: () => void
  onEdit: (k: IngestKey) => void
}) {
  const [copied, setCopied] = useState<'key' | 'snippet' | null>(null)
  const isRum = keyRow?.kind === 'rum'
  const canReveal = !!keyRow && isRum && keyRow.key_recoverable

  const reveal = useQuery<{ id: string; key: string }>({
    queryKey: ['apm', 'ingest-key-reveal', keyRow?.id],
    queryFn: async () => (await api.get(`/apm/ingest-keys/${keyRow!.id}/reveal`)).data,
    enabled: !!keyRow && canReveal,
    staleTime: 5 * 60_000,
    retry: false,
  })

  const plaintext = reveal.data?.key ?? ''
  const snippet = keyRow && plaintext ? buildRumSnippet(plaintext, keyRow.application_id, keyRow.rum_options) : ''
  const copy = async (text: string, target: 'key' | 'snippet') => {
    if (!text) return
    if (!(await copyText(text))) {
      toast.error('Could not copy', 'The browser blocked clipboard access — select the text and copy manually.')
      return
    }
    setCopied(target)
    window.setTimeout(() => setCopied(null), 1500)
    toast.success(target === 'snippet' ? 'Installation snippet copied' : 'Key copied to clipboard')
  }

  const o = keyRow?.rum_options
  const rows: Array<{ label: string; value: React.ReactNode }> = keyRow ? [
    { label: 'Name', value: keyRow.name },
    { label: 'Type', value: keyRow.kind === 'rum' ? 'Browser RUM (public)' : 'SDK / Collector (secret)' },
    { label: 'Environment', value: keyRow.env ?? 'all environments' },
    { label: 'Key prefix', value: <code className="font-mono text-xs">{keyRow.key_prefix}…</code> },
    { label: 'Status', value: keyRow.revoked_at || !keyRow.enabled ? 'Revoked' : 'Active' },
    { label: 'Created', value: regionalDate(new Date(keyRow.created_at), 'datetime') },
    { label: 'Last used', value: keyRow.last_used_at ? relativeTime(keyRow.last_used_at) : 'never used' },
    ...(isRum ? [
      { label: 'Application ID', value: <code className="font-mono text-xs">{keyRow.application_id || 'legacy / unbound'}</code> },
      {
        label: 'Allowed origins',
        value: (keyRow.origin_allowlist ?? []).length
          ? <div className="space-y-0.5">{keyRow.origin_allowlist.map((x) => <div key={x} className="font-mono text-xs">{x}</div>)}</div>
          : 'none',
      },
    ] : []),
    ...(o ? [
      { label: 'Service name', value: <code className="font-mono text-xs">{o.service_name}</code> },
      { label: 'Release version', value: o.version || '—' },
      { label: 'Session sampling', value: `${o.sample_rate_percent}%` },
      { label: 'Session replay', value: `${o.replay_sample_rate_percent}% (separate consent)` },
      { label: 'User actions', value: o.track_actions ? 'Tracked' : 'Off' },
      { label: 'Long tasks', value: o.track_long_tasks ? 'Tracked' : 'Off' },
      {
        label: 'Route grouping',
        value: o.route_rules?.length
          ? <div className="space-y-0.5">{o.route_rules.map((rule) => <div key={`${rule.match}>${rule.name}`} className="font-mono text-xs">{rule.match} <span className="text-muted">→</span> {rule.name}</div>)}</div>
          : <span className="text-muted">Identifier scrubbing only (numeric, UUID, e-mail segments → :id)</span>,
      },
      { label: 'Consent at startup', value: o.consent === 'granted' ? 'Granted' : 'Pending consent' },
      { label: 'Privacy mode', value: o.privacy === 'strict' ? 'Strict minimization' : 'Mask user input' },
    ] : []),
  ] : []

  return (
    <Dialog open={!!keyRow} onOpenChange={(open) => { if (!open) { setCopied(null); onClose() } }}>
      <DialogContent className="max-h-[90vh] max-w-2xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{keyRow?.name}</DialogTitle>
          <DialogDescription>
            {isRum
              ? 'Full configuration and the install snippet for this browser RUM key.'
              : 'Full configuration for this collector key.'}
          </DialogDescription>
        </DialogHeader>

        {isRum && (
          <div className="mt-1">
            {reveal.isLoading ? (
              <div className="flex items-center gap-2 rounded-md border border-border bg-surface2/40 px-3 py-4 text-sm text-muted">
                <Loader2 className="h-4 w-4 animate-spin" /> Loading install snippet…
              </div>
            ) : !canReveal || reveal.isError ? (
              <div className="rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
                {reveal.isError
                  ? apiErrorMessage(reveal.error)
                  : 'This key was issued before keys were stored recoverably, so its snippet cannot be rebuilt. Create a replacement key and revoke this one.'}
              </div>
            ) : !keyRow?.rum_options ? (
              <div className="rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
                This key predates stored SDK settings, so only the key itself can be shown — the sampling and privacy
                options it was installed with are unknown. Use Edit to record them.
              </div>
            ) : (
              <>
                <div className="mb-1.5 flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold uppercase tracking-wider text-muted">
                    Install snippet — paste before &lt;/head&gt;
                  </span>
                  <Button variant="outline" size="sm" className="h-7 shrink-0"
                    onClick={() => copy(snippet, 'snippet')} aria-label="Copy installation snippet">
                    {copied === 'snippet'
                      ? <><Check className="h-3.5 w-3.5" /> Copied</>
                      : <><Copy className="h-3.5 w-3.5" /> Copy snippet</>}
                  </Button>
                </div>
                <pre className="max-h-72 overflow-auto rounded-md border border-border bg-surface2/60 p-3 text-xs leading-relaxed text-text"><code>{snippet}</code></pre>
                <p className="mt-2 text-xs text-muted">
                  Add this tag before <code className="rounded bg-surface2 px-1">&lt;/head&gt;</code> on every page. If your site
                  uses Content Security Policy, allow <code className="rounded bg-surface2 px-1">{window.location.origin}</code> in
                  both <code className="rounded bg-surface2 px-1">script-src</code> and <code className="rounded bg-surface2 px-1">connect-src</code>.
                </p>
              </>
            )}
          </div>
        )}

        <dl className="mt-3 divide-y divide-border/60 rounded-md border border-border">
          {rows.map((r) => (
            <div key={r.label} className="grid grid-cols-[150px_1fr] gap-3 px-3 py-2">
              <dt className="text-xs text-muted">{r.label}</dt>
              <dd className="min-w-0 break-words text-xs text-text">{r.value}</dd>
            </div>
          ))}
        </dl>

        {canReveal && plaintext && (
          <div className="mt-3 rounded-md border border-border px-3 py-2.5">
            <div className="mb-1.5 flex items-center justify-between gap-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-muted">
                Public key — for a config file or env var
              </span>
              <Button variant="outline" size="sm" className="h-7 shrink-0"
                onClick={() => copy(plaintext, 'key')} aria-label="Copy key">
                {copied === 'key'
                  ? <><Check className="h-3.5 w-3.5" /> Copied</>
                  : <><Copy className="h-3.5 w-3.5" /> Copy key</>}
              </Button>
            </div>
            <code className="block break-all rounded-md bg-surface2 px-3 py-2 font-mono text-sm text-text">{plaintext}</code>
          </div>
        )}

        {!isRum && (
          <p className="mt-3 rounded-md border border-border bg-surface2/40 px-3 py-2 text-xs text-muted">
            A collector key is secret and is stored only as a hash, so its value cannot be shown again. If it was lost,
            create a replacement key and revoke this one.
          </p>
        )}

        <DialogFooter>
          {keyRow && !keyRow.revoked_at && keyRow.enabled && (
            <Button variant="outline" onClick={() => { onClose(); onEdit(keyRow) }}>
              <Pencil className="h-4 w-4 mr-1" /> Edit
            </Button>
          )}
          {snippet && (
            <Button onClick={() => copy(snippet, 'snippet')}>
              {copied === 'snippet'
                ? <><Check className="h-4 w-4 mr-1" /> Copied</>
                : <><Copy className="h-4 w-4 mr-1" /> Copy snippet</>}
            </Button>
          )}
          <Button variant={snippet ? 'outline' : 'default'} onClick={() => { setCopied(null); onClose() }}>Close</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/* ─── Edit key ──────────────────────────────────────────────────────────── */

function EditKeyDialog({ keyRow, onClose }: { keyRow: IngestKey | null; onClose: () => void }) {
  const qc = useQueryClient()
  const [name, setName] = useState('')
  const [env, setEnv] = useState<string>('')
  const [rumForm, setRumForm] = useState<RumFormState>(emptyRumForm)
  const setRum = (patch: Partial<RumFormState>) => setRumForm((s) => ({ ...s, ...patch }))
  const isRum = keyRow?.kind === 'rum'

  useEffect(() => {
    if (!keyRow) return
    setName(keyRow.name)
    setEnv(keyRow.env ?? '')
    setRumForm(rumFormFromKey(keyRow))
  }, [keyRow])

  const envs = useQuery<Environment[]>({
    queryKey: ['apm', 'environments'],
    queryFn: async () => (await api.get('/apm/environments')).data,
    enabled: !!keyRow,
  })

  const errors = useMemo(() => rumFormErrors(rumForm), [rumForm])

  const save = useMutation({
    mutationFn: async () => {
      const body: Record<string, unknown> = { name: name.trim() }
      if (env) body.env = env
      if (isRum) {
        body.origin_allowlist = errors.parsedOrigins.origins
        body.application_id = rumForm.applicationId.trim()
        body.rum_options = rumOptionsPayload(rumForm, errors)
      }
      return (await api.patch(`/apm/ingest-keys/${keyRow!.id}`, body)).data
    },
    onSuccess: () => {
      toast.success('Ingest key updated', isRum ? 'Re-copy the snippet if sampling or privacy changed.' : undefined)
      qc.invalidateQueries({ queryKey: ['apm', 'ingest-keys'] })
      qc.invalidateQueries({ queryKey: ['apm', 'ingest-key-reveal'] })
      onClose()
    },
    onError: (e: any) => toast.error('Could not update key', apiErrorMessage(e)),
  })

  const blocked = !name.trim() || save.isPending || (isRum && (
    !!errors.origin || !!errors.application || !rumForm.serviceName.trim() || !!errors.sampling || !!errors.replaySampling || !!errors.routeRules
  ))

  return (
    <Dialog open={!!keyRow} onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-h-[90vh] max-w-2xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Edit ingest key</DialogTitle>
          <DialogDescription>
            The key value itself never changes — only its scope and settings. Editing origins or the application
            binding takes effect within seconds; changing SDK settings requires re-copying the snippet.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <FormField label="Name" required>
            <Input value={name} onChange={(e) => setName(e.target.value)} />
          </FormField>
          <FormField label="Environment">
            <Select value={env} onValueChange={setEnv}>
              <SelectTrigger><SelectValue placeholder="all environments" /></SelectTrigger>
              <SelectContent>
                {(envs.data ?? []).map((e) => (
                  <SelectItem key={e.id} value={e.name}>{e.name}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>
          {isRum && <RumConfigFields state={rumForm} set={setRum} errors={errors} />}
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>Cancel</Button>
          <Button disabled={blocked} onClick={() => save.mutate()}>
            {save.isPending && <Loader2 className="w-4 h-4 mr-1 animate-spin" />}
            Save changes
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}


/* ─── Source maps ────────────────────────────────────────────────────────── */

interface SourceMapRow {
  id: string
  application_id: string
  release: string
  file_name: string
  size_bytes: number
  sources_count: number
  uploaded_by: string
  created_at: string
}

function formatSize(bytes: number): string {
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(1)} MB`
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${bytes} B`
}

/**
 * Upload and manage JavaScript source maps. A map is matched to an error by
 * application, release and the minified file name the browser loaded, so the
 * error dialog can show original file, line and function names.
 */
function SourceMapsTab() {
  const qc = useQueryClient()
  const [applicationId, setApplicationId] = useState('')
  const [release, setRelease] = useState('')
  const [fileName, setFileName] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [pendingDelete, setPendingDelete] = useState<SourceMapRow | null>(null)
  const maps = useQuery<{ items: SourceMapRow[] }>({
    queryKey: ['apm', 'rum', 'source-maps'],
    queryFn: async () => (await api.get('/apm/rum/source-maps')).data,
  })
  const upload = useMutation({
    mutationFn: async () => {
      if (!file) throw new Error('Choose a .map file')
      const body = await file.text()
      const params = new URLSearchParams({ application_id: applicationId.trim(), release: release.trim(), file_name: (fileName.trim() || file.name) })
      return (await api.post(`/apm/rum/source-maps?${params}`, body, { headers: { 'Content-Type': 'application/json' } })).data as SourceMapRow
    },
    onSuccess: (row) => {
      toast.success('Source map uploaded', `${row.file_name} for ${row.application_id}${row.release ? ` · ${row.release}` : ' · any release'}`)
      setFile(null)
      qc.invalidateQueries({ queryKey: ['apm', 'rum', 'source-maps'] })
    },
    onError: (error) => toast.error('Upload failed', apiErrorMessage(error)),
  })
  const remove = useMutation({
    mutationFn: async (id: string) => { await api.delete(`/apm/rum/source-maps/${id}`) },
    onSuccess: () => { toast.success('Source map deleted'); qc.invalidateQueries({ queryKey: ['apm', 'rum', 'source-maps'] }) },
    onError: (error) => toast.error('Could not delete', apiErrorMessage(error)),
  })
  const canUpload = !!file && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(applicationId.trim()) && !upload.isPending
  const inferredName = (fileName.trim() || file?.name || '').replace(/\.map$/, '')
  const uploadUrl = `${window.location.origin}/api/v1/apm/rum/source-maps?application_id=<app>&release=<version>&file_name=app.3f2a1c.js`
  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Upload a source map</CardTitle>
          <p className="text-xs text-muted">Errors reported for the same application and release whose stack frames reference this minified file are shown with original file names, line numbers and functions. Maps stay on this controller and are never sent to browsers.</p>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-4 sm:grid-cols-3">
            <FormField label="Application ID" required hint="Matches the RUM key's application binding.">
              <Input value={applicationId} onChange={(e) => setApplicationId(e.target.value)} placeholder="customer-portal" autoComplete="off" />
            </FormField>
            <FormField label="Release" hint="The data-version the snippet reports. Leave empty to apply to every release.">
              <Input value={release} onChange={(e) => setRelease(e.target.value)} placeholder="2026.09.02" autoComplete="off" />
            </FormField>
            <FormField label="Minified file name" hint={`Defaults to the map's name without .map${inferredName ? ` → ${inferredName}` : ''}.`}>
              <Input value={fileName} onChange={(e) => setFileName(e.target.value)} placeholder="app.3f2a1c.js" autoComplete="off" />
            </FormField>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <input type="file" accept=".map,application/json" onChange={(e) => setFile(e.target.files?.[0] ?? null)} className="text-xs text-text2 file:mr-3 file:rounded-md file:border file:border-border file:bg-surface file:px-3 file:py-1.5 file:text-xs file:text-text" aria-label="Source map file" />
            <Button disabled={!canUpload} onClick={() => upload.mutate()}>
              {upload.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}Upload{file ? ` (${formatSize(file.size)})` : ''}
            </Button>
          </div>
          <details className="rounded-md border border-border px-3 py-2">
            <summary className="cursor-pointer text-xs font-medium text-text">Upload from a build pipeline</summary>
            <pre className="mt-2 overflow-x-auto rounded-md bg-surface2/60 p-3 text-xs leading-relaxed text-text"><code>{`curl -X POST "${uploadUrl}" \\
  -H "Authorization: Bearer $ZENPLUS_TOKEN" -H "Content-Type: application/json" \\
  --data-binary @dist/app.3f2a1c.js.map`}</code></pre>
            <p className="mt-2 text-xs text-muted">Re-uploading the same application, release and file replaces the earlier map. Maps up to 25 MB are accepted.</p>
          </details>
        </CardContent>
      </Card>

      <Card>
        <CardHeader><CardTitle>Uploaded maps</CardTitle></CardHeader>
        <CardContent className="p-0">
          {maps.isError ? (
            <div className="px-4 py-6 text-sm text-danger">Failed to load source maps — {apiErrorMessage(maps.error)}</div>
          ) : !maps.data?.items.length ? (
            <div className="px-4 py-8 text-center text-sm text-muted">No source maps uploaded yet. Stack traces show minified positions until a map for the release is added.</div>
          ) : (
            <Table>
              <THead><Tr><Th>Application</Th><Th>Release</Th><Th>Minified file</Th><Th className="text-right">Size</Th><Th className="text-right">Sources</Th><Th>Uploaded</Th><Th /></Tr></THead>
              <TBody>
                {maps.data.items.map((row) => (
                  <Tr key={row.id}>
                    <Td className="font-mono text-xs">{row.application_id}</Td>
                    <Td className="font-mono text-xs">{row.release || <span className="text-muted">any release</span>}</Td>
                    <Td className="font-mono text-xs">{row.file_name}</Td>
                    <Td className="text-right text-xs tabular-nums">{formatSize(row.size_bytes)}</Td>
                    <Td className="text-right text-xs tabular-nums">{row.sources_count}</Td>
                    <Td className="text-xs text-muted">{relativeTime(row.created_at)}{row.uploaded_by ? ` by ${row.uploaded_by}` : ''}</Td>
                    <Td className="text-right"><Button variant="ghost" size="sm" className="h-7 px-2 text-xs text-danger" onClick={() => setPendingDelete(row)}>Delete</Button></Td>
                  </Tr>
                ))}
              </TBody>
            </Table>
          )}
        </CardContent>
      </Card>
      <ConfirmDialog
        open={!!pendingDelete}
        title="Delete source map?"
        description={pendingDelete ? `Errors for ${pendingDelete.application_id}${pendingDelete.release ? ` · ${pendingDelete.release}` : ''} will show minified positions for ${pendingDelete.file_name} again.` : ''}
        confirmText="Delete"
        onConfirm={() => { if (pendingDelete) remove.mutate(pendingDelete.id); setPendingDelete(null) }}
        onOpenChange={(open) => { if (!open) setPendingDelete(null) }}
      />
    </div>
  )
}


/* ─── Browser RUM retention ──────────────────────────────────────────────── */

function RumRetentionCard() {
  const qc = useQueryClient()
  const retention = useQuery<{ raw_days: number; rollup_days: number }>({
    queryKey: ['apm', 'rum', 'retention'],
    queryFn: async () => (await api.get('/apm/rum/retention')).data,
  })
  const [raw, setRaw] = useState('')
  const [rollup, setRollup] = useState('')
  useEffect(() => {
    if (retention.data) { setRaw(String(retention.data.raw_days)); setRollup(String(retention.data.rollup_days)) }
  }, [retention.data])
  const save = useMutation({
    mutationFn: async () => (await api.patch('/apm/rum/retention', { raw_days: Number(raw), rollup_days: Number(rollup) })).data,
    onSuccess: () => { toast.success('RUM retention updated'); qc.invalidateQueries({ queryKey: ['apm', 'rum', 'retention'] }) },
    onError: (error) => toast.error('Could not change retention', apiErrorMessage(error)),
  })
  const rawN = Number(raw), rollupN = Number(rollup)
  const valid = Number.isInteger(rawN) && rawN >= 3 && rawN <= 60 && Number.isInteger(rollupN) && rollupN >= 30 && rollupN <= 730 && rollupN >= rawN
  const dirty = retention.data && (rawN !== retention.data.raw_days || rollupN !== retention.data.rollup_days)
  return (
    <Card className="mb-4">
      <CardHeader>
        <CardTitle>Browser RUM retention</CardTitle>
        <p className="text-xs text-muted">Raw events power sessions, errors, resources, journeys and everything under 14 days; the 5-minute rollup powers long-range overviews and trends. Shortening a window drops the excess at the next ClickHouse merge; lengthening applies to data written from now on.</p>
      </CardHeader>
      <CardContent className="flex flex-wrap items-end gap-4">
        <FormField label="Raw events (days)" hint="3–60. Sessions, errors, resources, journeys.">
          <Input type="number" min={3} max={60} value={raw} onChange={(e) => setRaw(e.target.value)} className="w-32" />
        </FormField>
        <FormField label="5-minute rollup (days)" hint="30–730, at least the raw window.">
          <Input type="number" min={30} max={730} value={rollup} onChange={(e) => setRollup(e.target.value)} className="w-32" />
        </FormField>
        <Button disabled={!valid || !dirty || save.isPending} onClick={() => save.mutate()}>{save.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}Apply retention</Button>
        {retention.isError && <span className="text-xs text-danger">Could not read the current retention.</span>}
      </CardContent>
    </Card>
  )
}
