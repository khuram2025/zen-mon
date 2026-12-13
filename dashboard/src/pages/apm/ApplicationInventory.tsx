import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { hasPermission, useAuth } from '@/stores/auth'
import { api } from '@/lib/api'
import { apiErrorMessage, relativeTime } from '@/lib/utils'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { toast } from '@/components/ui/Toast'

type Target = { id: string; name: string; status?: string }
type App = Target & { env: string; supporting: boolean; last_seen_at?: string; registry_refreshed_at?: string; rum_app?: string; slos: number; tags: string[]; team?: string; owner?: string }
type Red = { label: string; requests: number; p95: number; error_pct: number }
type Detail = App & {
  traces: number; spans: number; incoming: number; last_span?: string
  versions: Red[]; transactions: Red[]; analysis: string
  rum?: { events: number; sessions: number; errors: number }
  jvm?: { heap_bytes?: number; threads?: number; gc_count?: number; gc_ms?: number; received: number }
  checks: Target[]; servers: Target[]
}
type Options = { servers: Target[]; checks: Target[]; browser: { name: string; env: string }[] }

function Relationships({ app }: { app: Detail }) {
  const qc = useQueryClient()
  const options = useQuery<Options>({ queryKey: ['apm','application-options'], queryFn: async () => (await api.get('/apm/application-options')).data })
  const [browser, setBrowser] = useState(app.rum_app || '')
  const [servers, setServers] = useState(app.servers.map(x => x.id))
  const [checks, setChecks] = useState(app.checks.map(x => x.id))
  const save = useMutation({
    mutationFn: () => api.put('/apm/applications/' + app.id + '/links', { rum_app: browser || null, servers, checks }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['apm','applications'] }); toast.success('Application links updated') },
    onError: e => toast.error('Update failed', apiErrorMessage(e)),
  })
  if (options.isError) return <p className="text-danger">{apiErrorMessage(options.error)}</p>
  if (!options.data) return <p>Loading relationship options…</p>
  function targets(label: string, items: Target[], ids: string[], change: (ids: string[]) => void) {
    return <fieldset><legend className="mb-1 font-medium">{label}</legend>
      <div className="max-h-40 overflow-auto rounded border border-border p-2">
        {items.length === 0 && 'None available'}
        {items.map(x => <label key={x.id} className="flex items-center gap-2 py-1">
          <input type="checkbox" checked={ids.includes(x.id)} onChange={e => change(e.target.checked ? [...ids,x.id] : ids.filter(id => id !== x.id))} />
          {x.name} · {x.id.slice(0,8)}
        </label>)}
      </div>
    </fieldset>
  }
  return <div className="space-y-3 border-t border-border pt-3 text-xs">
    <label className="block">RUM application in {app.env}
      <select className="ml-3 rounded border border-border bg-surface p-2" value={browser} onChange={e => setBrowser(e.target.value)}>
        <option value="">Unlinked</option>
        {options.data.browser.filter(x => x.env === app.env).map(x => <option key={x.name}>{x.name}</option>)}
      </select>
    </label>
    <p className="text-muted">Linking shares browser totals with viewers of this service in {app.env}. Server and URL visibility also requires matching asset tags.</p>
    <div className="grid gap-3 md:grid-cols-2">{targets('Servers',options.data.servers,servers,setServers)}{targets('HTTP checks',options.data.checks,checks,setChecks)}</div>
    <Button size="sm" disabled={save.isPending} onClick={() => save.mutate()}>Save relationships</Button>
  </div>
}

function Breakdown({ title, rows }: { title: string; rows: Red[] }) {
  return <div className="min-w-0 overflow-auto"><h4 className="mb-2 font-medium">{title} · 24h</h4>
    {!rows.length ? <p className="text-muted">No matching transactions</p> :
      <table className="w-full text-right text-xs tabular-nums"><thead><tr><th className="text-left">Name</th><th>Incoming</th><th>p95 ms</th><th>Errors</th></tr></thead>
        <tbody>{rows.map(r => <tr key={r.label} className="border-t border-border"><td className="max-w-52 truncate py-2 text-left" title={r.label}>{r.label}</td><td>{r.requests}</td><td>{r.p95}</td><td>{r.error_pct}%</td></tr>)}</tbody>
      </table>}
  </div>
}

export function ApplicationInventory() {
  const [params,setParams] = useSearchParams()
  const manage = hasPermission(useAuth(s => s.user),'apm.manage')
  const [includeSupporting, setIncludeSupporting] = useState(false)
  const list = useQuery<{ applications: App[]; restricted: boolean }>({ queryKey: ['apm','applications',includeSupporting], queryFn: async () => (await api.get('/apm/applications', { params: { include_supporting: includeSupporting } })).data })
  const apps = list.data?.applications ?? []
  const id = apps.find(x => x.id === params.get('application'))?.id || apps[0]?.id
  const detail = useQuery<Detail>({ queryKey: ['apm','applications',id], enabled: !!id,
    queryFn: async () => (await api.get('/apm/applications/' + id)).data, refetchInterval: 60_000 })
  const a = detail.data
  return <Card><CardHeader><CardTitle>Applications</CardTitle>
    <p className="text-xs text-muted">Each service and environment has its own ownership, monitoring evidence and relationships.</p>
    <label className="flex items-center gap-2 text-xs text-muted"><input type="checkbox" checked={includeSupporting} onChange={event => setIncludeSupporting(event.target.checked)} />Include supporting processes</label>
  </CardHeader><CardContent className="grid gap-5 text-sm lg:grid-cols-[16rem_minmax(0,1fr)]">
    <div className="max-h-[65vh] space-y-1 overflow-auto">
      {list.isLoading ? 'Loading applications…' : !apps.length && !list.error ? 'No registered applications' : null}
      {apps.map(x => <button key={x.id} type="button" aria-pressed={id === x.id}
        className={'block w-full rounded p-2 text-left hover:bg-surface2 ' + (id === x.id ? 'bg-primary/10 text-primary' : '')}
        onClick={() => setParams({ tab: 'applications', application: x.id })}>
        <span className="block truncate font-medium">{x.name}</span><span className="text-xs text-muted">{x.env}{x.supporting && ' · Supporting process'} · {x.tags.join(', ') || 'untagged'}</span>
      </button>)}
    </div>
    <div className="min-w-0 space-y-4">
      {(list.isError || detail.isError) && <p role="alert" className="text-danger">{apiErrorMessage(list.error || detail.error)}</p>}
      {detail.isLoading && 'Checking storage…'}
      {a && !detail.isError && <>
        <div><Link className="font-semibold text-primary" to={'/apm/services/' + encodeURIComponent(a.name) + '?env=' + encodeURIComponent(a.env)}>{a.name} · {a.env} ↗</Link>
          <p className="text-xs text-muted">{a.team || 'No team'} · {a.owner || 'No owner'} · {a.slos} SLOs · {a.last_span ? 'Last span ' + relativeTime(a.last_span) : 'No spans in 24h'}</p>
          <p className="text-xs text-muted">Last incoming transaction {a.last_seen_at ? relativeTime(a.last_seen_at) : 'unverified'} · Registry refresh {a.registry_refreshed_at ? relativeTime(a.registry_refreshed_at) : 'pending'}</p>
        </div>
        <div className="grid gap-3 md:grid-cols-2">
          <div className="rounded border border-border p-3"><h4 className="text-xs text-muted">APM · 15m</h4>
            <p className={a.incoming ? 'text-success' : 'text-warning'}>{a.incoming} incoming transactions</p><p>{a.traces} unique traces · {a.spans} spans</p></div>
          <div className="rounded border border-border p-3"><h4 className="text-xs text-muted">RUM · 24h</h4>
            {a.rum ? <><p>{a.rum_app} · {a.rum.sessions} sessions</p><p>{a.rum.events} events · {a.rum.errors} errors</p></> : 'No browser application linked'}</div>
        </div>
        <div className="grid gap-4 md:grid-cols-2"><Breakdown title="Business transactions" rows={a.transactions} /><Breakdown title="Versions by first observation" rows={a.versions} /></div>
        <p className="rounded bg-surface2 p-3 text-xs">Latest two observed versions · {a.analysis}</p>
        <div><h4 className="font-medium">JVM diagnostics</h4>
          {a.jvm ? <p>Latest JVM report · {relativeTime(new Date(a.jvm.received * 1000).toISOString())} · Heap {a.jvm.heap_bytes == null ? '—' : (a.jvm.heap_bytes/1048576).toFixed(1) + ' MiB'} · Threads {a.jvm.threads ?? '—'} · GC {a.jvm.gc_count ?? '—'} collections / {a.jvm.gc_ms ?? '—'} ms</p>
            : <p className="text-xs text-muted">No JVM snapshot in 15m. Use the Java setup guide in APM agents.</p>}
        </div>
        {(['servers','checks'] as const).map(key => <div key={key}><h4 className="font-medium">{key === 'servers' ? 'Linked servers' : 'URL checks'}</h4>
          <p className="text-xs text-muted">{a[key].map(t => (t.name || t.id.slice(0,8)) + ' · ' + t.status).join(' / ') || 'No visible links'}</p></div>)}
        {manage && !list.data?.restricted && <Relationships key={a.id} app={a} />}
      </>}
    </div>
  </CardContent></Card>
}
