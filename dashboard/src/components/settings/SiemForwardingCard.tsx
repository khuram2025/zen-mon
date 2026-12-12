import { FormEvent, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Pencil, Plus, Radio, Send, Trash2 } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { useCan } from '@/stores/auth'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { Textarea } from '@/components/ui/Textarea'
import { FormField } from '@/components/ui/FormField'
import { Switch } from '@/components/ui/Switch'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/Select'
import { Table, TBody, Td, Th, THead, Tr } from '@/components/ui/Table'
import { QueryFailure } from '@/components/ui/QueryState'
import { toast } from '@/components/ui/Toast'
import {
  DEFAULT_PORTS, EMPTY_SIEM_FORM, FACILITIES, SIEM_STREAMS, formFromDestination, payloadFromDestinations, payloadFromForm,
  statusText, targetText, validateSiemForm,
  type SiemDestination, type SiemErrors, type SiemField, type SiemForm, type SiemForwardingDoc, type SiemTransport,
} from './siemForwarding'

export const SIEM_KEY = ['settings', 'siem-forwarding']
export const SIEM_BASE = '/system/siem-forwarding'

const TONE = { muted: 'outline', success: 'success', warning: 'warning', danger: 'danger' } as const

/**
 * Settings > Security & TLS: SIEM forwarding (docs/siem-forwarding.md). Outbound only: alerts and chosen event
 * streams go to syslog or a Splunk HTTP Event Collector. Administrator only, off by default; every change is
 * audit-logged by the API, which never returns the token.
 */
export function SiemForwardingCard() {
  const admin = useCan()('system.admin')
  if (!admin) return null
  return (
    <Card id="siem-forwarding" className="scroll-mt-16">
      <CardHeader>
        <CardTitle className="flex items-center gap-2"><Radio className="h-5 w-5" /> SIEM forwarding</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="max-w-3xl text-sm text-muted">
          Send alerts and chosen security events to your SIEM by syslog (RFC 5424 with a JSON body) or to a Splunk HTTP Event
          Collector. Outbound only: nothing is read back from the SIEM. Off until you add and turn on a destination.
        </p>
        <Destinations />
      </CardContent>
    </Card>
  )
}

function Destinations() {
  const queryClient = useQueryClient()
  const doc = useQuery<SiemForwardingDoc>({
    queryKey: SIEM_KEY,
    queryFn: async () => (await api.get(SIEM_BASE)).data,
    refetchInterval: 30_000,
  })
  const [editing, setEditing] = useState<SiemDestination | 'new' | null>(null)
  const [removing, setRemoving] = useState<SiemDestination | null>(null)

  const save = useMutation({
    mutationFn: async (destinations: Record<string, unknown>[]) =>
      (await api.put(SIEM_BASE, { destinations })).data as SiemForwardingDoc,
    onSuccess: (data) => queryClient.setQueryData(SIEM_KEY, data),
  })
  const test = useMutation({
    mutationFn: async (id: string) => (await api.post(`${SIEM_BASE}/${id}/test`)).data as { ok: boolean; error: string | null },
    onSuccess: (r) => (r.ok
      ? toast.success('Test record sent', 'The receiver accepted it. Look for message ID "test" from zenplus.')
      : toast.error('The test record was not delivered', r.error ?? 'Unknown error')),
    onError: (e) => toast.error('Could not send the test record', apiErrorMessage(e)),
  })

  const list = doc.data?.destinations ?? []
  const full = !!doc.data && list.length >= doc.data.limits.max_destinations

  const putWith = (change: (rows: Record<string, unknown>[]) => Record<string, unknown>[], done: string) =>
    save.mutate(change(payloadFromDestinations(list)), {
      onSuccess: () => toast.success(done),
      onError: (e) => toast.error('The change was not saved', apiErrorMessage(e)),
    })

  return (
    <section aria-labelledby="siem-destinations-title" className="space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <h3 id="siem-destinations-title" className="text-sm font-semibold">Destinations</h3>
        <Button size="sm" onClick={() => setEditing('new')} disabled={!doc.data || full}
          title={full ? `The limit of ${doc.data?.limits.max_destinations} destinations is reached` : undefined}>
          <Plus className="h-4 w-4" /> Add destination
        </Button>
      </div>

      <div role="note" className="flex gap-2 rounded-lg border border-warning/30 bg-warning/5 p-3 text-xs text-text2">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" aria-hidden />
        <p>
          Forwarded records leave this appliance: they name servers, accounts, file paths and programs. Command lines and the text of
          process-creation, service-install, scheduled-task and PowerShell script events are never forwarded. TLS certificates are always verified. Every change is
          recorded in the audit log.
        </p>
      </div>

      {doc.isLoading && <p className="text-sm text-muted">Loading SIEM forwarding…</p>}
      {doc.isError && <QueryFailure what="SIEM forwarding" error={doc.error} onRetry={() => doc.refetch()} />}
      {doc.data && list.length === 0 && (
        <p className="rounded-lg border border-dashed border-border p-4 text-sm text-muted">
          No destinations. Nothing is forwarded.
        </p>
      )}
      {doc.data && list.length > 0 && (
        <Table>
          <caption className="sr-only">SIEM forwarding destinations</caption>
          <THead>
            <Tr><Th>On</Th><Th>Name</Th><Th>Sends to</Th><Th>Streams</Th><Th>Status</Th><Th className="text-right">Actions</Th></Tr>
          </THead>
          <TBody>
            {list.map((d) => {
              const st = statusText(d)
              return (
                <Tr key={d.id}>
                  <Td>
                    <Switch checked={d.enabled} disabled={save.isPending} aria-label={`Forward to ${d.name}`}
                      onCheckedChange={(on) => putWith((rows) => rows.map((r) => (r.id === d.id ? { ...r, enabled: on } : r)),
                        on ? `Forwarding to ${d.name} is on` : `Forwarding to ${d.name} is off`)} />
                  </Td>
                  <Td className="font-medium">{d.name}</Td>
                  <Td className="max-w-[18rem] font-mono text-xs [overflow-wrap:anywhere]">{targetText(d)}</Td>
                  <Td className="text-xs">
                    {d.streams.length
                      ? d.streams.map((s) => SIEM_STREAMS.find((x) => x.key === s)?.label ?? s).join(', ')
                      : <span className="text-muted">None</span>}
                  </Td>
                  <Td className="min-w-[12rem] text-xs">
                    <Badge variant={TONE[st.tone]} className="max-w-[20rem] whitespace-normal">{st.text}</Badge>
                    {d.status && (
                      <div className="mt-1 text-muted">
                        {d.status.last_success_at ? `Last sent ${relativeTime(d.status.last_success_at)}` : 'Never sent'}
                        {` · ${d.status.queued} queued`}
                        {d.status.dropped > 0 && <span className="text-warning">{` · ${d.status.dropped} dropped`}</span>}
                      </div>
                    )}
                  </Td>
                  <Td className="whitespace-nowrap text-right">
                    <Button variant="ghost" size="sm" aria-label={`Send a test record to ${d.name}`} disabled={test.isPending}
                      onClick={() => test.mutate(d.id)}><Send className="h-4 w-4" /></Button>
                    <Button variant="ghost" size="sm" aria-label={`Edit ${d.name}`} onClick={() => setEditing(d)}><Pencil className="h-4 w-4" /></Button>
                    <Button variant="ghost" size="sm" aria-label={`Remove ${d.name}`} onClick={() => setRemoving(d)}><Trash2 className="h-4 w-4" /></Button>
                  </Td>
                </Tr>
              )
            })}
          </TBody>
        </Table>
      )}
      {doc.data && (
        <p className="text-xs text-muted">
          {doc.data.queue.queued} records waiting{doc.data.queue.dropped > 0 ? `, ${doc.data.queue.dropped} dropped so far` : ''}.
          Records wait up to {doc.data.limits.max_age_hours} hours and {doc.data.limits.max_queue.toLocaleString()} per destination
          while a receiver is unreachable; beyond that the oldest are dropped and counted.
        </p>
      )}

      {editing && doc.data && (
        <DestinationDialog
          destination={editing === 'new' ? null : editing}
          all={list}
          onClose={() => setEditing(null)}
          onSaved={(data) => { queryClient.setQueryData(SIEM_KEY, data); setEditing(null) }}
        />
      )}
      <ConfirmDialog
        open={!!removing}
        onOpenChange={(open) => { if (!open) setRemoving(null) }}
        title="Remove this destination?"
        description={removing ? <>Nothing more is sent to {removing.name}, and the records waiting for it are deleted.</> : undefined}
        confirmText="Remove destination"
        destructive
        loading={save.isPending}
        onConfirm={() => {
          if (!removing) return
          putWith((rows) => rows.filter((r) => r.id !== removing.id), `${removing.name} removed`)
          setRemoving(null)
        }}
      />
    </section>
  )
}

function DestinationDialog({ destination, all, onClose, onSaved }: {
  destination: SiemDestination | null
  all: SiemDestination[]
  onClose: () => void
  onSaved: (doc: SiemForwardingDoc) => void
}) {
  const [form, setForm] = useState<SiemForm>(() => (destination ? formFromDestination(destination) : EMPTY_SIEM_FORM))
  const [submitted, setSubmitted] = useState(false)
  const [serverErrors, setServerErrors] = useState<SiemErrors>({})
  const [failure, setFailure] = useState('')
  const set = (patch: Partial<SiemForm>) => {
    setForm((current) => ({ ...current, ...patch }))
    setServerErrors({})
    setFailure('')
  }
  const errors = validateSiemForm(form, all.map(formFromDestination))
  const shown = (field: SiemField) => serverErrors[field] || (submitted ? errors[field] : undefined)

  const save = useMutation({
    mutationFn: async () => {
      const rows = all.map((d) => (d.id === destination?.id ? payloadFromForm(form) : payloadFromForm(formFromDestination(d))))
      if (!destination) rows.push(payloadFromForm(form))
      return (await api.put(SIEM_BASE, { destinations: rows })).data as SiemForwardingDoc
    },
    onSuccess: (data) => {
      toast.success(destination ? 'Destination saved' : 'Destination added',
        form.enabled ? 'Records are sent within a few seconds.' : 'It is off: turn it on to start forwarding.')
      onSaved(data)
    },
    onError: (error: any) => {
      const detail = error?.response?.data?.detail
      if (detail && typeof detail === 'object' && typeof detail.field === 'string' && detail.field in EMPTY_SIEM_FORM) {
        setServerErrors({ [detail.field]: String(detail.message || 'Not accepted') } as SiemErrors)
      } else {
        setFailure(apiErrorMessage(error))
      }
    },
  })

  const submit = (event: FormEvent) => {
    event.preventDefault()
    setSubmitted(true)
    if (Object.keys(errors).length === 0) save.mutate()
  }

  const toggleStream = (key: SiemForm['streams'][number], on: boolean) =>
    set({ streams: on ? [...form.streams.filter((s) => s !== key), key] : form.streams.filter((s) => s !== key) })

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>{destination ? `Edit ${destination.name}` : 'Add a SIEM destination'}</DialogTitle>
        </DialogHeader>
        <DialogDescription>
          Where records are sent and which ones. The receiver's certificate is always verified; add your own CA certificate if the
          receiver uses one.
        </DialogDescription>
        <form onSubmit={submit} className="space-y-4" noValidate>
          <div className="grid gap-4 sm:grid-cols-2">
            <FormField label="Name" required error={shown('name')}>
              <Input value={form.name} maxLength={64} autoFocus={!destination} onChange={(e) => set({ name: e.target.value })} placeholder="SOC syslog" />
            </FormField>
            <FormField label="Type">
              <Select value={form.type} onValueChange={(v) => set({ type: v as SiemForm['type'] })}>
                <SelectTrigger aria-label="Destination type"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="syslog">Syslog (RFC 5424, JSON body)</SelectItem>
                  <SelectItem value="splunk_hec">Splunk HTTP Event Collector</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          {form.type === 'syslog' ? (
            <div className="grid gap-4 sm:grid-cols-3">
              <FormField label="Host" required error={shown('host')} className="sm:col-span-3" hint="A host name or address, without a port.">
                <Input value={form.host} maxLength={253} spellCheck={false} autoCapitalize="none" autoComplete="off"
                  onChange={(e) => set({ host: e.target.value })} placeholder="siem.example.local" />
              </FormField>
              <FormField label="Transport">
                <Select value={form.transport} onValueChange={(v) => set({ transport: v as SiemTransport })}>
                  <SelectTrigger aria-label="Transport"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="tls">TLS (recommended)</SelectItem>
                    <SelectItem value="tcp">TCP</SelectItem>
                    <SelectItem value="udp">UDP</SelectItem>
                  </SelectContent>
                </Select>
              </FormField>
              <FormField label="Port" error={shown('port')} hint={`Default ${DEFAULT_PORTS[form.transport]}`}>
                <Input value={form.port} inputMode="numeric" maxLength={5} onChange={(e) => set({ port: e.target.value })}
                  placeholder={String(DEFAULT_PORTS[form.transport])} />
              </FormField>
              <FormField label="Facility">
                <Select value={String(form.facility)} onValueChange={(v) => set({ facility: Number(v) })}>
                  <SelectTrigger aria-label="Syslog facility"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {FACILITIES.map((f) => <SelectItem key={f.value} value={String(f.value)}>{f.label}</SelectItem>)}
                  </SelectContent>
                </Select>
              </FormField>
              {form.transport !== 'tls' && (
                <p role="note" className="flex gap-2 text-xs text-warning sm:col-span-3">
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
                  {form.transport.toUpperCase()} sends records unencrypted across the network. Use TLS where the receiver supports it.
                </p>
              )}
            </div>
          ) : (
            <div className="grid gap-4 sm:grid-cols-2">
              <FormField label="Collector URL" required error={shown('url')} className="sm:col-span-2"
                hint="https only. Without a path, /services/collector/event is used.">
                <Input value={form.url} maxLength={512} spellCheck={false} autoCapitalize="none" autoComplete="off"
                  onChange={(e) => set({ url: e.target.value })} placeholder="https://splunk.example.local:8088" />
              </FormField>
              <FormField label="Token" required={!form.token_set} error={shown('token')}
                hint={form.token_set ? 'A token is stored. Leave empty to keep it.' : 'Stored encrypted and never shown again.'}>
                <Input type="password" value={form.token} maxLength={256} autoComplete="new-password" spellCheck={false}
                  onChange={(e) => set({ token: e.target.value })} placeholder={form.token_set ? '••••••••' : ''} />
              </FormField>
              <FormField label="Index" error={shown('index')} hint="Optional; the token's default index otherwise.">
                <Input value={form.index} maxLength={80} spellCheck={false} onChange={(e) => set({ index: e.target.value })} placeholder="zenplus" />
              </FormField>
            </div>
          )}

          <FormField label="CA certificate" error={shown('ca_pem')}
            hint={form.type === 'syslog' && form.transport !== 'tls' ? 'Used only with TLS.' : 'Optional PEM certificate of the CA that signed the receiver\'s certificate, added to the system roots.'}>
            <Textarea value={form.ca_pem} rows={3} spellCheck={false} className="font-mono text-xs"
              onChange={(e) => set({ ca_pem: e.target.value })} placeholder="-----BEGIN CERTIFICATE-----" />
          </FormField>

          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">Streams</legend>
            {SIEM_STREAMS.map((s) => (
              <label key={s.key} className="flex items-start gap-2 text-sm">
                <input type="checkbox" className="mt-1" checked={form.streams.includes(s.key)}
                  onChange={(e) => toggleStream(s.key, e.target.checked)} />
                <span><span className="font-medium">{s.label}</span><span className="block text-xs text-muted">{s.hint}</span></span>
              </label>
            ))}
            {shown('streams') && <p role="alert" className="text-xs text-danger">{shown('streams')}</p>}
          </fieldset>

          <label className={cn('flex items-center gap-2 text-sm')}>
            <Switch checked={form.enabled} onCheckedChange={(on) => set({ enabled: on })} aria-label="Forwarding on" />
            Forwarding on
          </label>

          {failure && <p role="alert" className="text-sm text-danger">{failure}</p>}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose} disabled={save.isPending}>Cancel</Button>
            <Button type="submit" disabled={save.isPending}>{save.isPending ? 'Saving…' : destination ? 'Save destination' : 'Add destination'}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
