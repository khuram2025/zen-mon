import { useMemo, useState } from 'react'
import ReactECharts from 'echarts-for-react'
import { Loader2, Plus, Trash2 } from 'lucide-react'
import { cn } from '@/lib/utils'
import { fmtCount } from '@/components/apm/viz'
import { useTheme } from '@/stores/theme'
import { Button } from '@/components/ui/Button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { FormField } from '@/components/ui/FormField'
import { Input } from '@/components/ui/Input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/Select'
import type { RumFilters, RumFunnel, RumFunnelResults, RumFunnelStep, RumJourneys, RumOverview } from '@/types/apm'
import { QueryErrorPanel } from './RumUi'
import { BTN, BTN_ON, Col, EYEBROW, H2, MONO, PANEL, Pill, ROW_INTERACTIVE, SUB, StatTile, TABLE, TBODY, TD, onRowKey, pct, plural } from './RumKit'
import { chartFont, chartTheme } from '@/lib/chartTheme'

const EXIT = '__exit__'

/**
 * Journey map: a Sankey whose nodes are "route @ step" so a route revisited
 * later in the path is a new node (Sankey layouts cannot contain cycles).
 * "Left the site" collects sessions whose path ended at that step.
 */
function JourneySankey({ data }: { data: RumJourneys }) {
  const theme = useTheme((state) => state.theme)
  const option = useMemo(() => {
    const steps = data.journey.steps
    const nodes = new Map<string, { name: string; label: string; step: number; exit?: boolean }>()
    const links: Array<{ source: string; target: string; value: number }> = []
    const key = (route: string, step: number) => `${step}:${route}`
    for (const item of steps) {
      const source = key(item.from, item.step)
      if (!nodes.has(source)) nodes.set(source, { name: source, label: item.from, step: item.step })
      const targetRoute = item.to == null ? EXIT : item.to
      const target = key(targetRoute, item.step + 1)
      if (!nodes.has(target)) nodes.set(target, { name: target, label: targetRoute === EXIT ? 'Left the site' : targetRoute === '…' ? 'Other routes' : targetRoute, step: item.step + 1, exit: targetRoute === EXIT })
      links.push({ source, target, value: item.sessions })
    }
    const dark = theme === 'dark'
    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'item',
        formatter: (params: { dataType?: string; data?: { value?: number; source?: string; target?: string; label?: string } }) => {
          if (params.dataType === 'edge') {
            const src = nodes.get(params.data?.source ?? '')?.label
            const dst = nodes.get(params.data?.target ?? '')?.label
            return `${src} → ${dst}<br/><b>${fmtCount(params.data?.value)}</b> sessions`
          }
          return params.data?.label ?? ''
        },
      },
      series: [{
        type: 'sankey', left: 8, right: 130, top: 12, bottom: 12, nodeWidth: 14, nodeGap: 14, nodeAlign: 'left',
        draggable: false,
        emphasis: { focus: 'adjacency' },
        lineStyle: { color: 'gradient', curveness: 0.5, opacity: dark ? 0.35 : 0.3 },
        label: { color: dark ? '#e2e8f0' : '#1e293b', fontSize: chartFont(11), fontFamily: 'ui-monospace, monospace', formatter: (params: { data?: { label?: string } }) => params.data?.label ?? '' },
        data: [...nodes.values()].map((node) => ({ name: node.name, label: node.label, itemStyle: { color: node.exit ? '#64748b' : node.label === 'Other routes' ? '#94a3b8' : ['#6366f1', '#0ea5e9', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6', '#14b8a6', '#f97316'][node.step % 8] } })),
        links,
      }],
    }
  }, [data, theme])
  if (!data.journey.steps.length) return <div className="flex h-[300px] items-center justify-center text-xs text-muted">No sessions passed through {data.journey.start || 'this route'} in this window.</div>
  return <ReactECharts theme={chartTheme()} option={option} style={{ height: Math.max(300, Math.min(560, 90 + data.journey.steps.length * 22)) }} notMerge lazyUpdate />
}

function FunnelBars({ results }: { results: RumFunnelResults }) {
  const max = Math.max(1, results.entered)
  return (
    <ol className="space-y-2">
      {results.steps.map((step, index) => (
        <li key={step.index} className="grid grid-cols-[28px,minmax(0,1fr)] items-center gap-3">
          <span className="flex h-6 w-6 items-center justify-center rounded-full bg-surface2 text-2xs font-semibold text-text2">{step.index}</span>
          <div>
            <div className="flex items-baseline justify-between gap-2 text-xs">
              <span className="truncate"><span className="font-mono text-text">{step.label}</span><span className="ml-1.5 text-2xs uppercase tracking-wider text-muted">{step.type}</span></span>
              <span className="shrink-0 font-mono tabular-nums text-text2">{fmtCount(step.sessions)}{index > 0 && step.step_conversion_pct != null && <span className={cn('ml-1.5 text-2xs', step.step_conversion_pct < 50 ? 'text-danger' : step.step_conversion_pct < 80 ? 'text-warning' : 'text-success')}>{step.step_conversion_pct.toFixed(0)}% of previous</span>}{index > 0 && step.drop_off > 0 && <span className="ml-1.5 text-2xs text-muted">−{fmtCount(step.drop_off)}</span>}</span>
            </div>
            <div className="mt-1 h-3 overflow-hidden rounded bg-surface2"><div className={cn('h-full rounded', index === results.steps.length - 1 ? 'bg-success/80' : 'bg-primary/70')} style={{ width: `${Math.max(step.sessions / max * 100, step.sessions ? 1 : 0)}%` }} /></div>
          </div>
        </li>
      ))}
    </ol>
  )
}

function FunnelEditor({ open, onOpenChange, applications, onSave, saving, initialSteps, initialApplication }: {
  open: boolean
  onOpenChange: (open: boolean) => void
  applications: string[]
  onSave: (body: { application_id: string; name: string; description: string; steps: RumFunnelStep[]; window_seconds: number }) => void
  saving?: boolean
  /** Steps to start from (a suggestion); a blank two-step funnel otherwise. */
  initialSteps?: RumFunnelStep[]
  initialApplication?: string
}) {
  const [name, setName] = useState('')
  const [applicationId, setApplicationId] = useState(initialApplication || applications[0] || '')
  const [windowMinutes, setWindowMinutes] = useState('60')
  const [steps, setSteps] = useState<RumFunnelStep[]>(initialSteps?.length ? initialSteps : [{ type: 'view', match: '/' }, { type: 'view', match: '' }])
  const valid = name.trim() && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(applicationId.trim()) && steps.length >= 2 && steps.every((step) => step.match.trim()) && Number(windowMinutes) >= 1
  const update = (index: number, patch: Partial<RumFunnelStep>) => setSteps((current) => current.map((step, i) => (i === index ? { ...step, ...patch } : step)))
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>New funnel</DialogTitle>
          <DialogDescription>Ordered steps a session must reach, in order, within the window. Routes may use <code className="rounded bg-surface2 px-1">*</code> for one path segment; actions match the action name the SDK reports.</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FormField label="Name" required><Input value={name} onChange={(event) => setName(event.target.value)} placeholder="Checkout" /></FormField>
            <FormField label="Application" required>
              {applications.length ? (
                <Select value={applicationId} onValueChange={setApplicationId}><SelectTrigger><SelectValue placeholder="Application" /></SelectTrigger><SelectContent>{applications.map((app) => <SelectItem key={app} value={app}>{app}</SelectItem>)}</SelectContent></Select>
              ) : <Input value={applicationId} onChange={(event) => setApplicationId(event.target.value)} placeholder="customer-portal" />}
            </FormField>
          </div>
          <FormField label="Complete within" hint="Minutes from the first step; later steps outside the window do not count.">
            <Input type="number" min={1} max={10080} value={windowMinutes} onChange={(event) => setWindowMinutes(event.target.value)} className="w-32" />
          </FormField>
          <div>
            <div className="mb-1 text-xs font-semibold uppercase tracking-wider text-muted">Steps</div>
            <ol className="space-y-1.5">
              {steps.map((step, index) => (
                <li key={index} className="flex items-center gap-2">
                  <span className="w-5 text-right font-mono text-xs text-muted">{index + 1}</span>
                  <Select value={step.type} onValueChange={(value) => update(index, { type: value as 'view' | 'action' })}><SelectTrigger className="w-[110px]"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="view">Route</SelectItem><SelectItem value="action">Action</SelectItem></SelectContent></Select>
                  <Input value={step.match} onChange={(event) => update(index, { match: event.target.value })} placeholder={step.type === 'view' ? '/checkout' : 'Place order'} className="font-mono text-xs" />
                  <Input value={step.label ?? ''} onChange={(event) => update(index, { label: event.target.value })} placeholder="Label (optional)" className="w-36 text-xs" />
                  <Button variant="ghost" size="sm" className="h-8 w-8 p-0 text-muted" disabled={steps.length <= 2} aria-label="Remove step" onClick={() => setSteps((current) => current.filter((_, i) => i !== index))}><Trash2 className="h-3.5 w-3.5" /></Button>
                </li>
              ))}
            </ol>
            <Button variant="outline" size="sm" className="mt-2" disabled={steps.length >= 10} onClick={() => setSteps((current) => [...current, { type: 'view', match: '' }])}><Plus className="h-3.5 w-3.5" /> Add step</Button>
          </div>
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button disabled={!valid || saving} onClick={() => onSave({ application_id: applicationId.trim(), name: name.trim(), description: '', steps: steps.map((step) => ({ ...step, match: step.match.trim(), label: step.label?.trim() || undefined })), window_seconds: Math.round(Number(windowMinutes) * 60) })}>
            {saving && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}Create funnel
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

export function RumJourneysPanel({ data, loading, error, onRetry, start, onStart, onFilter, funnels, funnelResults, selectedFunnel, onSelectFunnel, onCreateFunnel, onDeleteFunnel, creatingFunnel, applications, overview, application }: {
  data?: RumJourneys
  loading?: boolean
  error?: unknown
  onRetry?: () => void
  start: string
  onStart: (route: string) => void
  onFilter: (key: keyof RumFilters, value: string) => void
  funnels?: RumFunnel[]
  funnelResults?: RumFunnelResults
  selectedFunnel: string
  onSelectFunnel: (id: string) => void
  onCreateFunnel: (body: { application_id: string; name: string; description: string; steps: RumFunnelStep[]; window_seconds: number }) => void
  onDeleteFunnel: (id: string) => void
  creatingFunnel?: boolean
  applications: string[]
  overview?: RumOverview
  /** Application filter in force (a suggested funnel belongs to it). */
  application: string
}) {
  const [editor, setEditor] = useState<{ open: boolean; steps?: RumFunnelStep[]; key: number }>({ open: false, key: 0 })
  const startRoute = start || data?.journey.start || ''
  const startOptions = useMemo(() => {
    const routes = new Set<string>()
    data?.entries.forEach((row) => routes.add(row.route))
    data?.transitions.forEach((row) => { routes.add(row.from); routes.add(row.to) })
    if (startRoute) routes.add(startRoute)
    return [...routes]
  }, [data, startRoute])
  const suggestion = useMemo(() => suggestFunnel(data), [data])
  if (error) return <QueryErrorPanel label="journeys" error={error} onRetry={onRetry} />
  const funnelOptions = funnels ?? []
  const totalSessions = overview?.totals.sessions
  const viewsPerSession = overview && overview.totals.sessions > 0 ? overview.totals.views / overview.totals.sessions : null
  const bounced = data && data.sessions > 0 ? data.bounced_sessions / data.sessions : null
  const crossed = (data?.transitions.length ?? 0) > 0
  const openEditor = (steps?: RumFunnelStep[]) => setEditor((current) => ({ open: true, steps, key: current.key + 1 }))
  const routes = mergeRoutes(data)
  return (
    <div className="flex flex-col gap-3">
      <section aria-label="Journey summary" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr))]">
        <StatTile label="Sessions traced" value={data ? fmtCount(data.sessions) : '—'} caption={totalSessions != null ? `of ${fmtCount(totalSessions)} in this window` : 'sampled sessions with a page view'} />
        <StatTile label="Routes per session" value={data ? data.avg_path_length.toFixed(1) : '—'} caption={viewsPerSession != null ? `${data && viewsPerSession > data.avg_path_length + 0.05 ? 'but ' : ''}${viewsPerSession.toFixed(1)} views per session` : 'distinct routes in a session'} />
        <StatTile label="Left after one route" value={bounced == null ? '—' : pct(bounced * 100, 0)} caption={data ? `${fmtCount(data.bounced_sessions)} of ${plural(data.sessions, 'session')}` : ''} />
        {data && data.sessions > 0 && !crossed && viewsPerSession != null && viewsPerSession > 1.05 ? (
          <div className="col-span-1 flex flex-col gap-1 rounded-[10px] border border-warning/35 bg-warning/5 px-4 py-3.5 sm:col-span-2">
            <span className={cn(EYEBROW, 'text-warning-fg')}>Check route tracking</span>
            <div className="font-semibold text-text">No session moved from one route to another</div>
            <div className="text-xs text-text2">Users view {viewsPerSession.toFixed(1)} pages per session on average yet never change route. In-app navigation is probably not being recorded as a new view: call <span className={MONO}>ZenPlusRUM.startView(name)</span> when the application changes screen.</div>
          </div>
        ) : data?.transitions[0] ? (
          <StatTile className="sm:col-span-2" label="Most travelled move" value={fmtCount(data.transitions[0].sessions)} caption={<><span className={MONO}>{data.transitions[0].from || '/'}</span> → <span className={MONO}>{data.transitions[0].to || '/'}</span></>} />
        ) : null}
      </section>

      <section className="flex flex-wrap items-start gap-3">
        <div className={cn(PANEL, 'flex min-w-0 flex-[3_1_38rem] flex-col gap-3 p-[18px]')}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className={H2}>Journey map</h2>
              <div className={SUB}>Where sessions start and where they go next. {crossed ? 'Band width is the number of sessions.' : 'Block height is the number of sessions.'}</div>
            </div>
            {crossed && (
              <Select value={startRoute} onValueChange={onStart}>
                <SelectTrigger className={cn(BTN, 'h-auto w-auto py-0')} aria-label="Start route"><span>Start at: <b className={cn(MONO, 'font-semibold text-text')}>{startRoute || 'top entry route'}</b></span></SelectTrigger>
                <SelectContent>{startOptions.map((route) => <SelectItem key={route} value={route}>{route || '/'}</SelectItem>)}</SelectContent>
              </Select>
            )}
          </div>
          {!data ? <div className="flex h-[200px] items-center justify-center text-xs text-muted">{loading ? 'Tracing journeys…' : 'No journey data'}</div>
            : !data.sessions ? <div className="py-10 text-center text-sm text-text2">No sampled session with a page view in this window.</div>
            : crossed ? <JourneySankey data={data} />
            : <EntryMap data={data} onFilter={(route) => onFilter('view_name', route)} />}
        </div>

        <div className={cn(PANEL, 'min-w-0 flex-[2_1_24rem] overflow-x-auto')}>
          <div className="px-4 py-3.5">
            <h2 className={H2}>Entry and exit routes</h2>
            <div className={SUB}>A bounce is a session that saw nothing else</div>
          </div>
          <table className={TABLE}>
            <thead><tr><Col>Route</Col><Col right>Entries</Col><Col right>Bounce</Col><Col right>Exits</Col></tr></thead>
            <tbody className={TBODY}>
              {!routes.length && <tr><td colSpan={4} className="px-4 py-8 text-center text-xs text-muted">{loading ? 'Loading…' : 'No routes in this window.'}</td></tr>}
              {routes.map((row) => {
                const rate = row.entries > 0 ? row.bounced / row.entries : null
                return (
                  <tr key={row.route} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Filter every RUM tab by route ${row.route || '/'}`} onClick={() => onFilter('view_name', row.route)} onKeyDown={(event) => onRowKey(event, () => onFilter('view_name', row.route))}>
                    <th scope="row" className={TD}><span className={cn(MONO, 'break-all')}>{row.route || '/'}</span></th>
                    <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.entries)}</td>
                    <td className={cn(TD, 'text-right')}>{rate == null ? <span className="text-muted">—</span> : <Pill mono tone={rate >= 0.7 ? 'warn' : 'neutral'}>{pct(rate * 100, 0)}</Pill>}</td>
                    <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.exits)}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className={cn(PANEL, 'flex flex-col gap-3 p-[18px]')} aria-labelledby="rum-funnels">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 id="rum-funnels" className={H2}>Funnels</h2>
            <div className={SUB}>Sessions that reach each step in order. Results follow the time range and filters above.</div>
          </div>
          <button type="button" className={cn(BTN, BTN_ON)} onClick={() => openEditor()}>New funnel</button>
        </div>
        {!funnelOptions.length ? (
          suggestion ? (
            <div className="flex flex-col gap-3 rounded-lg border border-primary/25 bg-primary/5 p-3.5">
              <div>
                <div className="font-semibold text-text">Suggested from your routes</div>
                <div className={SUB}>{suggestion.fromPath ? 'Built from the path sessions take most often.' : `Built from the ${suggestion.steps.length} routes sessions enter most often.`} Edit any step before saving.</div>
              </div>
              <ol className="flex flex-wrap items-center gap-2">
                {suggestion.steps.map((step, index) => (
                  <li key={index} className="flex items-center gap-2">
                    <div className="rounded-lg border border-border bg-surface px-3 py-2">
                      <div className={EYEBROW}>Step {index + 1}</div>
                      <div className={MONO}>{step.match}</div>
                    </div>
                    {index < suggestion.steps.length - 1 && <span aria-hidden className="text-muted">→</span>}
                  </li>
                ))}
              </ol>
              <div className="flex flex-wrap gap-2">
                <button type="button" className={BTN} onClick={() => openEditor(suggestion.steps)}>Create this funnel</button>
                <button type="button" className={BTN} onClick={() => openEditor()}>Start from scratch</button>
              </div>
            </div>
          ) : (
            <div className="text-sm text-text2">No funnels yet. Define the routes and actions a user must pass through, for example Home → Product → Cart → Checkout, and see where sessions drop off.</div>
          )
        ) : (
          <div className="grid gap-3 xl:grid-cols-[16rem,minmax(0,1fr)]">
            <div className="flex flex-col gap-1 self-start">
              {funnelOptions.map((funnel) => (
                <div key={funnel.id} className={cn('flex items-center justify-between gap-1 rounded-lg px-2 py-1.5', funnel.id === selectedFunnel ? 'bg-primary/10' : 'hover:bg-surface2')}>
                  <button type="button" className="min-h-[2.75rem] min-w-0 flex-1 text-left" aria-pressed={funnel.id === selectedFunnel} onClick={() => onSelectFunnel(funnel.id)}>
                    <div className={cn('truncate text-sm font-medium', funnel.id === selectedFunnel ? 'text-primary' : 'text-text')}>{funnel.name}</div>
                    <div className={cn(SUB, 'truncate')}>{funnel.application_id} · {funnel.steps.length} steps · {Math.round(funnel.window_seconds / 60)} min</div>
                  </button>
                  <Button variant="ghost" size="sm" className="h-9 w-9 shrink-0 p-0 text-muted hover:text-danger" aria-label={`Delete funnel ${funnel.name}`} onClick={() => onDeleteFunnel(funnel.id)}><Trash2 className="h-4 w-4" /></Button>
                </div>
              ))}
            </div>
            <div className="rounded-lg border border-border p-4">
              <div className="mb-3">
                <div className="font-semibold text-text">{funnelResults?.funnel.name ?? 'Funnel'}</div>
                <div className={SUB}>{funnelResults ? `${fmtCount(funnelResults.entered)} sessions entered · ${fmtCount(funnelResults.converted)} completed · ${funnelResults.conversion_pct == null ? '—' : `${funnelResults.conversion_pct.toFixed(1)}%`} conversion · within ${Math.round(funnelResults.funnel.window_seconds / 60)} min` : 'Loading results…'}</div>
              </div>
              {funnelResults ? <FunnelBars results={funnelResults} /> : <div className="py-8 text-center text-xs text-muted">Loading results…</div>}
            </div>
          </div>
        )}
      </section>
      <FunnelEditor key={editor.key} open={editor.open} initialSteps={editor.steps} initialApplication={application} onOpenChange={(open) => setEditor((current) => ({ ...current, open }))} applications={applications} saving={creatingFunnel} onSave={(body) => { onCreateFunnel(body); setEditor((current) => ({ ...current, open: false })) }} />
    </div>
  )
}

/** Entry routes and where those sessions went next, when no session crossed routes. */
function EntryMap({ data, onFilter }: { data: RumJourneys; onFilter: (route: string) => void }) {
  const entries = data.entries.slice(0, 8)
  const max = Math.max(1, ...entries.map((row) => row.sessions))
  const shades = ['bg-primary', 'bg-primary/85', 'bg-primary/70', 'bg-primary/60', 'bg-primary/50', 'bg-primary/40', 'bg-primary/35', 'bg-primary/30']
  const left = data.exits.reduce((sum, row) => sum + row.sessions, 0) || data.sessions
  return (
    <>
      <div className="grid items-stretch gap-3 [grid-template-columns:minmax(0,1.4fr)_3rem_minmax(0,1fr)]">
        <div className="flex flex-col gap-1.5">
          <span className={EYEBROW}>Entry route</span>
          {entries.map((row, index) => (
            <button key={row.route} type="button" onClick={() => onFilter(row.route)} className={cn('flex items-center justify-between gap-2 rounded-md px-3 text-left text-sm text-on-primary', shades[index])} style={{ minHeight: `${Math.max(1.75, (row.sessions / max) * 7)}rem` }} aria-label={`Filter by route ${row.route || '/'}, ${row.sessions} sessions`}>
              <span className={cn(MONO, 'truncate')}>{row.route || '/'}</span>
              <span className={MONO}>{plural(row.sessions, 'session')}</span>
            </button>
          ))}
        </div>
        <div aria-hidden className="mt-6 rounded-md bg-gradient-to-r from-primary/25 to-muted2/25" />
        <div className="flex flex-col gap-1.5">
          <span className={EYEBROW}>Next step</span>
          <div className="flex flex-1 items-center justify-between gap-2 rounded-md bg-muted2/30 px-3 py-2 text-sm text-text">
            <span>Left the site</span>
            <span className={MONO}>{plural(left, 'session')} · {data.sessions ? pct((left / data.sessions) * 100, 0) : '—'}</span>
          </div>
        </div>
      </div>
      <div className={SUB}>A second and third step appear here as soon as sessions cross routes.</div>
    </>
  )
}

function mergeRoutes(data?: RumJourneys) {
  const rows = new Map<string, { route: string; entries: number; bounced: number; exits: number }>()
  for (const row of data?.entries ?? []) rows.set(row.route, { route: row.route, entries: row.sessions, bounced: row.bounced, exits: 0 })
  for (const row of data?.exits ?? []) {
    const current = rows.get(row.route) ?? { route: row.route, entries: 0, bounced: 0, exits: 0 }
    current.exits = row.sessions
    rows.set(row.route, current)
  }
  return [...rows.values()].sort((a, b) => b.entries - a.entries || b.exits - a.exits).slice(0, 12)
}

/** A first funnel to offer: the most travelled path, else the top entry routes. */
function suggestFunnel(data?: RumJourneys): { steps: RumFunnelStep[]; fromPath: boolean } | null {
  if (!data) return null
  const path: string[] = []
  if (data.transitions.length) {
    let current = data.journey.start || data.entries[0]?.route
    while (current != null && path.length < 4 && !path.includes(current)) {
      path.push(current)
      const from: string = current
      const next = data.transitions.filter((row) => row.from === from && !path.includes(row.to)).sort((a, b) => b.sessions - a.sessions)[0]
      current = next?.to
    }
  }
  if (path.length >= 2) return { steps: path.map((route) => ({ type: 'view', match: route || '/' })), fromPath: true }
  const top = data.entries.map((row) => row.route).filter(Boolean).slice(0, 4)
  if (top.length < 2) return null
  return { steps: top.map((route) => ({ type: 'view', match: route })), fromPath: false }
}
