/** Collection coverage: for every agent server, is each part of its data arriving?
 *  One row per server, one column per module, one state per cell (GET /agent-fleet/coverage).
 *  The second tab (?tab=hosts) lists hosts other sources see that have no agent (HostsWithoutAgentPanel);
 *  the third (?tab=files, administrators) runs on-demand file checks (FileCheckPanel). */

import { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, CheckCircle2, FileDown, HelpCircle, Radar, RefreshCw, Search, Server } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Input } from '@/components/ui/Input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/Select'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { Skeleton } from '@/components/ui/Skeleton'
import { KpiTile } from '@/components/servers/shared'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/Tabs'
import { HostsWithoutAgentPanel } from './HostsWithoutAgentPanel'
import { FileCheckPanel } from './FileCheckPanel'
import {
  EMPTY_FILTER, STATE_SHORT, STATE_TONE, coverageCsv, filterRows,
  type CoverageCell, type CoverageFilter, type CoverageModule, type CoverageResponse,
} from './collectionCoverage'

const ANY = '__any__'

function CellBadge({ cell, label }: { cell: CoverageCell; label: string }) {
  const when = cell.at ? relativeTime(cell.at) : null
  const title = [label, STATE_SHORT[cell.state], cell.detail, when && `(${when})`].filter(Boolean).join(' · ')
  if (cell.state === 'na') return <span className="text-xs text-muted" title={title} aria-label={`${label}: not applicable`}>—</span>
  return (
    <div className="min-w-0" title={title}>
      <Badge variant={STATE_TONE[cell.state]} className="whitespace-nowrap">{STATE_SHORT[cell.state]}</Badge>
      {when && cell.state !== 'off' && <div className="mt-0.5 truncate text-2xs text-muted">{when}</div>}
    </div>
  )
}

export function CollectionCoveragePage() {
  const [params, setParams] = useSearchParams()
  const tabParam = params.get('tab')
  const tab = tabParam === 'hosts' || tabParam === 'files' ? tabParam : 'servers'
  const setTab = (v: string) => setParams((p) => {
    const next = new URLSearchParams(p)
    if (v === 'hosts' || v === 'files') next.set('tab', v)
    else next.delete('tab')
    return next
  }, { replace: true })
  const [filter, setFilter] = useState<CoverageFilter>(EMPTY_FILTER)
  const [expanded, setExpanded] = useState<string | null>(null)
  const query = useQuery<CoverageResponse>({
    queryKey: ['agent-fleet', 'coverage'],
    queryFn: async () => (await api.get('/agent-fleet/coverage')).data,
    refetchInterval: 60_000,
  })
  const data = query.data
  const rows = useMemo(() => (data ? filterRows(data.items, filter) : []), [data, filter])
  const platforms = useMemo(() => [...new Set((data?.items || []).map((r) => r.platform).filter(Boolean) as string[])].sort(), [data])
  const set = (patch: Partial<CoverageFilter>) => setFilter((f) => ({ ...f, ...patch }))

  const exportCsv = () => {
    if (!data) return
    const blob = new Blob([coverageCsv(rows, data.modules)], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `collection-coverage-${new Date().toISOString().slice(0, 10)}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold tracking-tight">
            <Radar className="h-5 w-5 text-primary" />
            Collection Coverage
          </h1>
          <p className="text-xs text-muted">
            Whether each part of every agent&apos;s data is arriving. A state that cannot be established is shown as
            Unknown, never as OK.
          </p>
        </div>
        {tab === 'servers' && <div className="flex items-center gap-2">
          <Button variant="outline" onClick={() => query.refetch()} disabled={query.isFetching}>
            <RefreshCw className={cn('h-4 w-4', query.isFetching && 'animate-spin')} />Refresh
          </Button>
          <Button variant="outline" onClick={exportCsv} disabled={!rows.length}>
            <FileDown className="h-4 w-4" />Export CSV
          </Button>
        </div>}
      </div>

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <TabsTrigger value="servers">Agent servers</TabsTrigger>
          <TabsTrigger value="hosts">Hosts without an agent</TabsTrigger>
          <TabsTrigger value="files">File check</TabsTrigger>
        </TabsList>
        <TabsContent value="hosts"><HostsWithoutAgentPanel /></TabsContent>
        <TabsContent value="files"><FileCheckPanel /></TabsContent>
        <TabsContent value="servers" className="space-y-4">
          {query.isError && (
            <Card><CardContent className="p-4 text-sm text-danger">{apiErrorMessage(query.error, 'Coverage could not be loaded.')}</CardContent></Card>
          )}

          {!data ? (
            <div className="grid grid-cols-2 gap-3 md:grid-cols-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-16" />)}</div>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                <button type="button" className="text-left" onClick={() => set({ module: '', state: '' })} aria-label="Show every server">
                  <KpiTile icon={Server} label="Agent servers" value={data.total} />
                </button>
                <button type="button" className="text-left" onClick={() => set({ module: '', state: 'problem' })} aria-label="Show servers with a problem">
                  <KpiTile icon={AlertTriangle} label="With a problem" value={data.overall.problem} sub="error or late" tone={data.overall.problem ? 'danger' : 'default'} />
                </button>
                <button type="button" className="text-left" onClick={() => set({ module: '', state: 'attention' })} aria-label="Show servers needing attention">
                  <KpiTile icon={HelpCircle} label="Need attention" value={data.overall.attention} sub="attention or unknown" tone={data.overall.attention ? 'warning' : 'default'} />
                </button>
                <KpiTile icon={CheckCircle2} label="Fully covered" value={data.overall.ok} tone="success" />
              </div>

              <Card>
                <CardContent className="space-y-3 p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="relative min-w-[200px] flex-1">
                      <Search className="pointer-events-none absolute left-2 top-2.5 h-4 w-4 text-muted" />
                      <Input className="pl-8" placeholder="Server, address, version or policy" value={filter.q}
                        onChange={(e) => set({ q: e.target.value })} aria-label="Search servers" />
                    </div>
                    <Select value={filter.module || ANY} onValueChange={(v) => set({ module: v === ANY ? '' : (v as CoverageModule) })}>
                      <SelectTrigger className="w-52" aria-label="Module"><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value={ANY}>Any module</SelectItem>
                        {data.modules.map((m) => <SelectItem key={m.key} value={m.key}>{m.label}</SelectItem>)}
                      </SelectContent>
                    </Select>
                    <Select value={filter.state || ANY} onValueChange={(v) => set({ state: v === ANY ? '' : (v as CoverageFilter['state']) })}>
                      <SelectTrigger className="w-52" aria-label="State"><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value={ANY}>Any state</SelectItem>
                        <SelectItem value="problem">Error or late</SelectItem>
                        <SelectItem value="attention">Attention or unknown</SelectItem>
                        {data.states.map((s) => <SelectItem key={s.key} value={s.key}>{s.label}</SelectItem>)}
                      </SelectContent>
                    </Select>
                    {platforms.length > 1 && (
                      <Select value={filter.platform || ANY} onValueChange={(v) => set({ platform: v === ANY ? '' : v })}>
                        <SelectTrigger className="w-36" aria-label="Platform"><SelectValue /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value={ANY}>Any platform</SelectItem>
                          {platforms.map((p) => <SelectItem key={p} value={p}>{p}</SelectItem>)}
                        </SelectContent>
                      </Select>
                    )}
                    {(filter.q || filter.module || filter.state || filter.platform) && (
                      <Button variant="ghost" size="sm" onClick={() => setFilter(EMPTY_FILTER)}>Clear</Button>
                    )}
                  </div>

                  {filter.module && (
                    <div className="flex flex-wrap gap-1.5 text-xs" aria-label="States in this module">
                      {data.states.filter((s) => data.counts[filter.module as CoverageModule][s.key]).map((s) => (
                        <button key={s.key} type="button" onClick={() => set({ state: s.key })}
                          className={cn('rounded-full border px-2 py-0.5', filter.state === s.key ? 'border-primary text-primary' : 'border-border text-muted hover:text-text')}>
                          {s.label}: {data.counts[filter.module as CoverageModule][s.key]}
                        </button>
                      ))}
                    </div>
                  )}

                  <p className="text-xs text-muted">
                    {rows.length === data.total ? `${data.total} server${data.total === 1 ? '' : 's'}` : `${rows.length} of ${data.total} servers`}
                    {' · '}updated {relativeTime(data.generated_at)}. Hover a cell for its detail; select a server for its prerequisites and time source.
                  </p>

                  <div className="overflow-x-auto">
                    <Table>
                      <THead>
                        <Tr>
                          <Th className="sticky left-0 z-10 min-w-[180px] bg-surface">Server</Th>
                          {data.modules.map((m) => <Th key={m.key} className="min-w-[96px] text-xs">{m.label}</Th>)}
                        </Tr>
                      </THead>
                      <TBody>
                        {rows.map((r) => (
                          <CoverageRowView key={r.server_id} row={r} modules={data.modules} labels={data.prerequisite_labels}
                            open={expanded === r.server_id} onToggle={() => setExpanded(expanded === r.server_id ? null : r.server_id)} />
                        ))}
                        {!rows.length && (
                          <Tr><Td colSpan={data.modules.length + 1} className="py-8 text-center text-sm text-muted">
                            {data.total ? 'No server matches these filters.' : 'No server has an agent yet.'}
                          </Td></Tr>
                        )}
                      </TBody>
                    </Table>
                  </div>
                </CardContent>
              </Card>
            </>
          )}
        </TabsContent>
      </Tabs>
    </div>
  )
}

function CoverageRowView({ row, modules, labels, open, onToggle }: {
  row: CoverageResponse['items'][number]
  modules: CoverageResponse['modules']
  labels: Record<string, string>
  open: boolean
  onToggle: () => void
}) {
  const ts = row.time_source
  return (
    <>
      <Tr className={cn(row.overall === 'problem' && 'bg-danger/5')}>
        <Td className="sticky left-0 z-10 bg-surface">
          <button type="button" onClick={onToggle} aria-expanded={open} className="text-left">
            <span className="block font-medium text-text hover:underline">{row.server_name}</span>
            <span className="block text-2xs text-muted">{[row.ip, row.platform, row.version && `v${row.version}`].filter(Boolean).join(' · ')}</span>
          </button>
        </Td>
        {modules.map((m) => <Td key={m.key}><CellBadge cell={row.cells[m.key]} label={m.label} /></Td>)}
      </Tr>
      {open && (
        <Tr>
          <Td colSpan={modules.length + 1} className="bg-surface2/40">
            <div className="grid gap-3 py-1 text-xs md:grid-cols-3">
              <div className="space-y-1">
                <div className="font-semibold text-text">Details</div>
                {modules.filter((m) => row.cells[m.key].detail).map((m) => (
                  <div key={m.key}><span className="text-muted">{m.label}:</span> {row.cells[m.key].detail}</div>
                ))}
                <Link to={`/servers/${row.server_id}`} className="inline-block font-medium text-primary hover:underline">Open server</Link>
              </div>
              <div className="space-y-1">
                <div className="font-semibold text-text">Windows event prerequisites</div>
                {row.prerequisites.length ? row.prerequisites.map((p) => (
                  <div key={p.key} className="flex gap-2">
                    <Badge variant={p.state === 'ok' ? 'success' : p.state === 'missing' ? 'warning' : 'info'}>
                      {p.state === 'ok' ? 'Present' : p.state === 'missing' ? 'Missing' : 'Unknown'}
                    </Badge>
                    <span>{labels[p.key] || p.key}{p.detail ? <span className="text-muted"> · {p.detail}</span> : null}</span>
                  </div>
                )) : <div className="text-muted">Not reported (Windows agents 1.15.0 and later check these; the agent never changes them).</div>}
              </div>
              <div className="space-y-1">
                <div className="font-semibold text-text">Time source</div>
                {ts ? (
                  <>
                    <div><span className="text-muted">Source:</span> {ts.source || 'not named'}{ts.type ? ` (${ts.type})` : ''}</div>
                    <div><span className="text-muted">Synchronized:</span> {ts.synchronized === null ? 'unknown' : ts.synchronized ? 'yes' : 'no'}</div>
                    <div><span className="text-muted">Last sync:</span> {ts.last_sync ? relativeTime(ts.last_sync) : 'unknown'}</div>
                    {ts.detail && <div className="text-muted">{ts.detail}</div>}
                  </>
                ) : <div className="text-muted">Not reported.</div>}
                {row.status_reported_at && <div className="text-muted">Agent status reported {relativeTime(row.status_reported_at)}.</div>}
              </div>
            </div>
          </Td>
        </Tr>
      )}
    </>
  )
}
