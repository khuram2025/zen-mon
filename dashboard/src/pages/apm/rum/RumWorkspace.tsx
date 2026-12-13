import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Link, useLocation } from 'react-router-dom'
import { api } from '@/lib/api'
import { toast } from '@/components/ui/Toast'
import { hasPermission, useAuth } from '@/stores/auth'
import { AlertRuleWizardDialog } from '@/components/forms/AlertRuleWizardDialog'
import type { RumFunnelResults } from '@/types/apm'
import type { useRumUrlState } from './useRumUrlState'
import { RUM_FILTER_KEYS } from './model'

type State = ReturnType<typeof useRumUrlState>
type Policy = { offices: Record<string, string>; error_free: number; responsive: number; conversion: number }
type Scope = { app: string; env: string; enabled?: boolean }
type Row = Scope & {
  segment: string; first?: string; last?: string; events: number; sessions: number; errors: number
  drops: number; linked: number; sdk?: string[]; version?: string
  lcp?: number; lcp_count?: number; inp?: number; cls?: number; inp_count?: number; responsive?: number
  api: number; api_failed: number; assets: number; asset_failed: number
}
type Data = { items: Row[]; keys: Scope[]; policy: Policy; raw_days: number }
const panel = 'rounded-xl border border-border bg-surface p-4 text-sm text-text'
const control = 'rounded-lg border border-border bg-surface px-3 py-2 text-xs text-text hover:border-primary'
const action = 'font-medium text-primary hover:underline'
const percent = (n: number, d: number) => d ? (100 * n / d).toFixed(1) + '%' : '—'
const ms = (n?: number) => n == null ? '—' : Math.round(n).toLocaleString() + ' ms'
const date = (v?: string) => v ? new Date(v).toLocaleString() : 'No events'
const scopeId = (s: Scope) => JSON.stringify([s.app, s.env])

export function useExperience(mode: string, query: string) {
  return useQuery<Data>({
    queryKey: ['apm', 'rum', 'experience', mode, query],
    queryFn: async () => (await api.get('/apm/rum/experience?mode=' + mode + '&' + query)).data,
    enabled: !!mode, staleTime: 30000, refetchInterval: mode === 'catalog' ? 120000 : 60000,
  })
}

export function catalogFacets(data?: Data) {
  if (!data) return {}
  const all = [...data.keys, ...data.items]
  const values = (k: keyof Scope) => [...new Set(all.map(s => String(s[k])))].sort().map(value => ({ value, count: 0 }))
  return { application_id: values('app'), env: values('env') }
}

function problems(r: Row) {
  const issues = []
  if (!r.events) return [r.enabled === false ? 'Key disabled' : 'No events']
  if (r.enabled === false) issues.push('Key disabled')
  if (r.drops) issues.push('SDK drops')
  if (r.errors / r.sessions >= .05) issues.push('JS errors')
  if (r.api_failed / r.api >= .05) issues.push('API failures')
  if (r.asset_failed / r.assets >= .05) issues.push('Asset failures')
  if ((r.lcp ?? 0) > 2500) issues.push('Slow LCP')
  if ((r.inp ?? 0) > 200) issues.push('Slow INP')
  if ((r.cls ?? 0) > .1) issues.push('Layout shifts')
  return issues
}

function regression(r: Row, prior?: Row) {
  if (!r.segment || !prior || Math.min(prior.sessions, r.sessions) < 20) return 'Insufficient baseline'
  const flags = []
  if (r.errors / r.sessions - prior.errors / prior.sessions >= .05) flags.push('Errors +5 pp or more')
  for (const key of ['inp', 'lcp'] as const) {
    const n = key === 'inp' ? 'inp_count' : 'lcp_count'
    if (Math.min(r[n] ?? 0, prior[n] ?? 0) >= 20 && prior[key] && (r[key] || 0) >= prior[key] * 1.25)
      flags.push(key.toUpperCase() + ' +25% or more')
  }
  return (flags.join(', ') || 'No flag') + ' vs ' + prior.segment
}

function Summary({ title, value, note }: { title: string; value: string | number; note: string }) {
  return <div className={panel}><p className="text-xs font-medium text-muted">{title}</p>
    <p className="my-1 text-2xl font-semibold tabular-nums">{value}</p><p className="text-xs text-text2">{note}</p></div>
}

function Inventory({ data, state }: { data: Data; state: State }) {
  const [filter, setFilter] = useState('')
  const [attention, setAttention] = useState(false)
  const [sort, setSort] = useState('health')
  const all = new Map<string, Row>()
  for (const key of data.keys) all.set(scopeId(key), { ...key, segment: '', sessions: 0, errors: 0, drops: 0, linked: 0,
    events: 0, api: 0, api_failed: 0, assets: 0, asset_failed: 0 })
  for (const row of data.items) all.set(scopeId(row), { ...all.get(scopeId(row)), ...row })
  const rows = [...all.values()].filter(r => !state.filters.env || r.env === state.filters.env)
  const visible = rows.filter(r => (!attention || problems(r).length) && (r.app + ' ' + r.env).toLowerCase().includes(filter.toLowerCase()))
  visible.sort((a,b) => (sort === 'sessions' ? b.sessions - a.sessions : sort === 'health' ? problems(b).length - problems(a).length : 0) || a.app.localeCompare(b.app))
  const href = (r: Scope, tab: string) => '/apm/rum?' + new URLSearchParams({ range: state.range, ...state.bounds, application_id: r.app, env: r.env, tab })
  return <>
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <Summary title="Applications" value={new Set(rows.map(r => r.app)).size} note={rows.length + ' application environments'} />
      <Summary title="Reporting" value={rows.filter(r => r.events).length} note="Environments sending events" />
      <Summary title="Needs attention" value={rows.filter(r => problems(r).length).length} note="Includes silent environments" />
      <Summary title="Sampled sessions" value={rows.reduce((n,r) => n + r.sessions, 0).toLocaleString()} note="Across selected environments" />
    </div>
    <section className={panel}>
      <div className="mb-4 flex flex-wrap items-center gap-2"><h2 className="mr-auto text-base font-semibold">Application health</h2>
        <input className={control} aria-label="Search applications" placeholder="Find application…" value={filter} onChange={e => setFilter(e.target.value)} />
        <select className={control} aria-label="Environment" value={state.filters.env} onChange={e => state.setFilter('env',e.target.value)}>
          <option value="">All environments</option>{catalogFacets(data).env?.map(x => <option key={x.value}>{x.value}</option>)}
        </select>
        <select className={control} value={sort} aria-label="Sort applications" onChange={e => setSort(e.target.value)}>
          <option value="health">Most issues</option><option value="sessions">Most sessions</option><option value="name">Name</option>
        </select>
        <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={attention} onChange={() => setAttention(!attention)} />Needs attention</label>
      </div>
      <div className="overflow-auto"><table className="w-full whitespace-nowrap text-left text-xs tabular-nums">
        <thead className="text-muted"><tr>{['Application','Signals','Sessions','JS error rate','LCP p75','INP p75','CLS p75','API failed','Assets failed','Last event'].map(x => <th className="p-2" key={x}>{x}</th>)}</tr></thead>
        <tbody>{visible.map(r => <tr key={scopeId(r)} className="border-t border-border hover:bg-primary/5">
          <td className="p-3"><Link className={action + ' text-sm'} to={href(r, 'overview')}>{r.app}</Link><p className="text-muted">{r.env} · {r.version || 'No release'}</p></td>
          <td className="px-2"><Link to={href(r, !r.events ? 'settings' : 'overview')} className={problems(r).length ? 'text-warning-fg' : 'text-success-fg'}>{problems(r).join(' · ') || 'Reporting'}</Link></td>
          {[r.sessions.toLocaleString(),percent(r.errors,r.sessions),ms(r.lcp),ms(r.inp),r.cls?.toFixed(3) ?? '—',percent(r.api_failed,r.api),percent(r.asset_failed,r.assets),date(r.last)].map((x,i) => <td className="p-2" key={i}>{x}</td>)}
        </tr>)}</tbody></table></div>
      {!visible.length && <p className="my-6 text-center">No matching applications. <Link className={action} to="/apm/settings?tab=keys&create=rum">Configure browser monitoring</Link></p>}
      <p className="mt-3 text-xs text-muted">Signals flag missing events, SDK drops, error or failure rates ≥5%, LCP over 2.5 s, INP over 200 ms or CLS over 0.1. Dashes indicate missing samples.</p>
    </section>
  </>
}

function PolicyForm({ app, policy }: { app: string; policy: Policy }) {
  const client = useQueryClient()
  const [draft,set] = useState(policy)
  const [offices, edit] = useState(Object.entries(policy.offices).map(([cidr,name]) => cidr + ' ' + name).join('\n'))
  const save = useMutation({
    mutationFn: async () => {
      const lines = offices.split('\n').map(x => x.trim()).filter(Boolean)
      const pairs = lines.map(line => { const [cidr, ...name] = line.split(/\s+/); return [cidr,name.join(' ')] })
      if (new Set(pairs.map(x => x[0])).size !== pairs.length) throw new Error()
      await api.put('/apm/rum/experience?application_id=' + encodeURIComponent(app), { ...draft, offices: Object.fromEntries(pairs) })
    },
    onSuccess: () => { client.invalidateQueries({queryKey:['apm','rum','experience']}); toast.success('Application settings saved') },
    onError: () => toast.error('Save failed. Check unique CIDRs, office names and targets.'),
  })
  return <form className={panel + ' space-y-3'} onSubmit={e => { e.preventDefault(); save.mutate() }}>
    <h2 className="font-semibold">Experience targets and offices · all environments</h2>
    <div className="flex flex-wrap gap-4">{(['error_free','responsive','conversion'] as const).map(k =>
      <label className="grid gap-1" key={k}>{{error_free:'Error-free sessions',responsive:'Views with INP ≤200 ms',conversion:'Journey completion'}[k]} (%)
        <input className={control} type="number" min={0} max={100} step=".1" required value={draft[k]} onChange={e => set({...draft,[k]: Number(e.target.value)})} />
      </label>)}</div>
    <label className="block">Office networks · one CIDR and name per line. The most specific network wins.
      <textarea className={control + ' mt-2 block w-full font-mono'} rows={4} placeholder="10.20.0.0/16 Riyadh" value={offices} onChange={e => edit(e.target.value)} />
    </label><button className={control} disabled={save.isPending}>Save application settings</button>
  </form>
}
function AppAlerts({ state }: { state: State }) {
  const { application_id: app, env } = state.filters
  const user = useAuth(s => s.user)
  const manage = hasPermission(user,'alerts.manage')
  const [editing,setEditing] = useState<any>(null)
  const target = app + (env ? ' @ ' + env : '')
  const rules = useQuery<any[]>({queryKey:['alert-rules'], enabled:manage && !!app, queryFn:async () => {
    const r = (await api.get('/alert-rules')).data
    return Array.isArray(r) ? r : r.data || []
  }})
  const visible = rules.data?.filter(r => r.metric?.startsWith('apm_rum_') && (!r.target || r.target === app || r.target === target || (!env && r.target.startsWith(app + ' @ '))))
  const incidents = useQuery<any[]>({ queryKey:['rum-incidents',app,env,state.range,state.bounds], enabled:!!app && hasPermission(user,'alerts.view'),
    queryFn:async () => {
      const hours = {'15m':.25,'1h':1,'6h':6,'24h':24,'7d':168,'30d':720,'90d':2160,custom:24}[state.range]
      const window = state.bounds && state.range === 'custom' ? state.bounds : {from: new Date(Date.now()-hours*3600000).toISOString()}
      const res = await api.get('/alerts',{ params:{search:app,limit:200,...window} })
      return res.data.data.filter((a:any) => a.metadata?.application_id === app && (!env || a.metadata.environment === env))
    },
  })
  if (!app) return <p className={panel}>Select an application to manage its alerts.</p>
  return <section className={panel + ' space-y-3'}>
    <h2 className="font-semibold">Browser alerts · {target}</h2>
    {manage && <><button className={control} onClick={() => setEditing({name:app+' · slow interactions',target,metric:'apm_rum_inp_p75',operator:'>',threshold:200})}>Create application rule</button>
      {visible?.map(r => <p key={r.id}><button className={action} onClick={() => setEditing(r)}>{r.name}</button> · {r.target || 'All applications'} · {r.enabled ? 'Enabled' : 'Disabled'}</p>)}
      {visible?.length === 0 && <p>No matching rules.</p>}
      {editing && <AlertRuleWizardDialog open rule={editing} onOpenChange={open => { if (!open) setEditing(null) }} />}</>}
    <h3 className="font-medium">Incidents from the latest 200 search matches</h3>
    {!hasPermission(user,'alerts.view') && <p>Alert viewing permission required.</p>}
    {incidents.data?.map(a => <p key={a.id}><Link className={action} to={'/alerts?search='+encodeURIComponent(app)}>{a.status} · {a.message}</Link></p>)}
    {incidents.data?.length === 0 && <p>No matching incidents in this window.</p>}
    {(rules.isError || incidents.isError) && <p>Alert data could not be loaded.</p>}
  </section>
}

export function Investigations() {
  const { search } = useLocation()
  const user = useAuth(s => s.user)
  const key = 'rum.views.v1.' + user?.id
  const [saved,set] = useState<Record<string,string>>(() => {
    try {return JSON.parse(localStorage.getItem(key) || '{}')} catch {return {}}
  })
  const [selected,select] = useState('')
  const next = new URLSearchParams(search)
  for (const k of [...next.keys()]) if (![...RUM_FILTER_KEYS,'range','from','to','tab','detail','detail_kind','sort','order','issue','quick','kind','failed','compare','page'].includes(k)) next.delete(k)
  const url = '/apm/rum?' + next
  function update(remove: boolean) {
    const views = {...saved}
    if (remove) delete views[selected]
    else {
      const name = window.prompt('Name this view on this browser')?.trim().slice(0,80)
      if (!name || (Object.hasOwn(views,name) && !window.confirm('Replace this saved view?'))) return
      views[name] = url
    }
    try {localStorage.setItem(key, JSON.stringify(views)); set(views); select('')} catch {toast.error('Browser storage unavailable')}
  }
  return <div className="flex flex-wrap items-center gap-2">
    <button className={control} onClick={() => update(false)}>Save view</button>
    <button className={control} onClick={() => (navigator.clipboard?.writeText(location.origin + url) ?? Promise.reject()).then(() => toast.success('Investigation link copied')).catch(() => toast.error('Clipboard unavailable'))}>Copy link</button>
    {Object.keys(saved).length > 0 && <select className={control} aria-label="Saved views" value={selected} onChange={e => select(e.target.value)}>
      <option value="">Saved views</option>{Object.keys(saved).map(k => <option key={k}>{k}</option>)}
    </select>}
    {selected && saved[selected]?.startsWith('/apm/rum?') && <><Link className={action} to={saved[selected]}>Open</Link><button className={control} onClick={() => update(true)}>Remove</button></>}
  </div>
}

function Segments({state,data}: {state:State; data:Data}) {
  const releases = state.tab === 'releases'
  const users = state.tab === 'users'
  const rows = [...data.items].sort((a,b) => (b.first || '').localeCompare(a.first || ''))
  return <section className={panel}>
    <h2 className="mb-2 font-semibold">{releases ? 'Deployment comparison' : users ? 'User Explorer' : 'Office experience'}</h2>
    {users && <p>Top 200 pseudonymous users by events. Use the User filter to find an exact ID. Select a user for their sessions and errors.</p>}
    {releases && <p>Compares releases by first observation in this window for the same application and environment. Requires 20 sessions per release and 20 samples per vital. Clear the release filter to compare versions.</p>}
    {!users && !releases && <button className={action} onClick={() => state.setTab('settings')}>Map networks to offices</button>}
    <div className="overflow-auto"><table className="mt-3 w-full whitespace-nowrap text-left text-xs tabular-nums">
      <thead><tr>{['Application',users?'User':releases?'Release':'Office','Sessions','JS errors by session','LCP p75','INP p75','Last seen',releases?'Regression signals':'Signals'].map(k => <th key={k} className="p-2 text-muted">{k}</th>)}</tr></thead>
      <tbody>{rows.map((r,i) => <tr className="border-t border-border" key={i}>
        <td className="p-2">{r.app} · {r.env}</td>
        <td className="p-2">{(users || releases) && r.segment ? <button className={action} onClick={() => state.drillTo('sessions',{application_id:r.app,env:r.env,[users?'user_id':'service_version']:r.segment})}>{r.segment}</button> : r.segment || (releases?'Missing version':'Unmapped')}</td>
        <td className="p-2">{r.sessions}</td><td>{r.errors} · {percent(r.errors,r.sessions)}</td><td>{ms(r.lcp)}</td><td>{ms(r.inp)}</td><td>{date(r.last)}</td>
        <td>{releases ? regression(r,rows.slice(i+1).find(x => x.app===r.app && x.env===r.env && x.segment && x.first! < r.first!)) : problems(r).join(' · ') || '—'}</td>
      </tr>)}</tbody></table></div>
    {!rows.length && <p className="mt-3 text-muted">No matching samples.</p>}
  </section>
}

export function Workspace({ state, data, funnel }: { state:State; data?:Data; funnel?:RumFunnelResults }) {
  const { tab, filters:{application_id:app,env} } = state
  const manage = hasPermission(useAuth(s => s.user),'apm.manage')
  if (tab === 'alerts') return <AppAlerts state={state} key={JSON.stringify([app,env])} />
  if (tab === 'geo' && !app) return <p className={panel}>Choose an application to see named offices.</p>
  if (!data) return null
  const rows = data.items
  const policy = data.policy
  const total = (k:keyof Row) => rows.reduce((n,r) => n + (Number(r[k]) || 0),0)
  const samples = total('sessions')
  const target = (n:number, d:number, goal:number) => (d ? 100*n/d >= goal ? 'Meeting' : 'Below' : 'No samples for') + ' target of ' + goal + '%'
  const notice = <p className="text-xs text-muted">Event-level data covers up to {data.raw_days} days. Comparisons use available samples only.</p>
  if (tab === 'applications') return <><Inventory state={state} data={data}/>{notice}</>
  if (['geo','users','releases'].includes(tab)) return <><Segments state={state} data={data}/>{notice}</>
  if (tab === 'resources') return <div className="grid gap-3 sm:grid-cols-2">
    <Summary title="Failed API requests · fetch and XHR" value={percent(total('api_failed'),total('api'))} note={total('api_failed')+' of '+total('api')+' records across all kinds'} />
    <Summary title="Failed static and other resources" value={percent(total('asset_failed'),total('assets'))} note={total('asset_failed')+' of '+total('assets')+' records · older SDKs may duplicate failures'} />
  </div>
  if (!app) return tab === 'settings' ? <p className={panel}>Choose an application to see its settings and offices.</p> : null
  if (tab === 'journeys' && funnel) return <Summary title={'Journey completion · '+funnel.funnel.name} value={percent(funnel.converted,funnel.entered)} note={target(funnel.converted,funnel.entered,policy.conversion)} />
  if (tab === 'settings' || tab === 'overview') return <>
    <div className="grid gap-3 sm:grid-cols-2">
      <Summary title="Error-free sessions" value={percent(samples-total('errors'),samples)} note={target(samples-total('errors'),samples,policy.error_free)} />
      <Summary title="Responsive views · INP ≤200 ms" value={percent(total('responsive'),total('inp_count'))} note={target(total('responsive'),total('inp_count'),policy.responsive)} />
    </div>
    {tab === 'settings' && <>
      <section className={panel}><h2 className="font-semibold">Installation check · {app} · {env || 'all environments'}</h2>
        <ol className="my-3 space-y-2">{[
          [data.keys.some(k => k.app===app && (!env || env===k.env) && k.enabled),'Create an enabled origin-bound browser key'],
          [rows.some(r => r.sdk?.length),'Install the SDK and send an event'],
          [rows.length,'Verify reporting environments · ' + rows.map(r => r.env).join(', ')],
          [rows.some(r => r.version),'Set data-version for deployment comparisons'],
          [total('linked'),'Correlate a backend trace · ' + total('linked')+' linked sessions'],
        ].map(([ok,label],i) => <li key={i}><span className={ok?'text-success-fg':'text-warning-fg'}>{i+1}. {ok?'Verified':'Pending'}</span> · {label}</li>)}</ol>
        {manage && <Link className={action} to="/apm/settings?tab=keys">Manage SDK installation, privacy and sampling</Link>}
        <p className="mt-2 text-xs text-muted">Checks reflect selected filters. For masked playback, configure replay sampling, install the updated snippet and call ZenPlusRUM.setReplayConsent(true) only after separate consent.</p>
      </section>
      {manage && <PolicyForm key={app} app={app} policy={policy}/>}
    </>}
    {notice}
  </>
  return null
}
