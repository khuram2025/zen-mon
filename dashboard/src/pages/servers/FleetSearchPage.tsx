/** Fleet search (Servers › Fleet Search; docs/fleet-search.md): look up indicators across the servers in the
 *  caller's scope. Each server, indicator and source answers found / not found / unavailable with its reason;
 *  nothing is inferred from a source that could not answer. Command-line text is never searched. A live check
 *  (administrators) asks the servers about file paths, registry keys and hashes through a file check. Each result
 *  links to the server's timeline over the search window (docs/server-timeline.md). */

import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { FileDown, History, Plus, RefreshCw, ScanSearch, Trash2 } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { useCan } from '@/stores/auth'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Input } from '@/components/ui/Input'
import { FormField } from '@/components/ui/FormField'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/Select'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { toast } from '@/components/ui/Toast'
import { Chips, type Named } from './FileCheckPanel'
import {
  PLACEHOLDER, STATES, STATE_LABEL, STATE_TONE, fleetSearchCsv, indicatorProblem,
  type FleetSearch, type FleetSearchList, type Indicator, type SourceState,
} from './fleetSearch'
import { searchTimelineHref } from './serverTimeline'

const LIST_KEY = ['agent-fleet', 'searches']
const WINDOWS = [24, 72, 168, 336, 720, 2160]

const toggler = (set: (f: (s: Set<string>) => Set<string>) => void) => (id: string) =>
  set((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })

export function FleetSearchPage() {
  const [openId, setOpenId] = useState<string | null>(null)
  const list = useQuery<FleetSearchList>({
    queryKey: LIST_KEY,
    queryFn: async () => (await api.get('/agent-fleet/searches')).data,
  })
  const shownId = openId || list.data?.items[0]?.id || null
  return (
    <div className="space-y-4">
      <div>
        <h1 className="flex items-center gap-2 text-xl font-semibold"><ScanSearch className="h-5 w-5" />Fleet Search</h1>
        <p className="max-w-3xl text-xs text-muted">
          Look up files, hashes, processes, accounts, services, software, updates, events, addresses and scheduled tasks
          across your servers in what the appliance already keeps. Each source answers for each server on its own:
          unavailable means it could not answer (off in the policy, an older agent, a list that is stale or was cut),
          never &quot;not found&quot;. Command-line text is never searched. Searches are recorded in the audit log and kept
          {' '}{list.data?.limits.retention_days ?? 14} days.
        </p>
      </div>
      {list.data && <NewSearch meta={list.data} onStarted={setOpenId} />}
      {list.isError && <Card><CardContent className="p-4 text-sm text-danger">{apiErrorMessage(list.error, 'Searches could not be loaded.')}</CardContent></Card>}
      {!!list.data?.items.length && (
        <div className="flex flex-wrap gap-2">
          {list.data.items.map((s) => (
            <Button key={s.id} size="sm" variant={s.id === shownId ? 'default' : 'outline'} onClick={() => setOpenId(s.id)}>
              {s.name || `${s.indicators.length} indicator${s.indicators.length === 1 ? '' : 's'}`} · {relativeTime(s.created_at)} · {s.server_count} servers{s.live ? ' · live' : ''}
            </Button>
          ))}
        </div>
      )}
      {shownId && <SearchResult id={shownId} />}
    </div>
  )
}

function NewSearch({ meta, onStarted }: { meta: FleetSearchList; onStarted: (id: string) => void }) {
  const qc = useQueryClient()
  const admin = useCan()('system.admin')
  const [rows, setRows] = useState<Indicator[]>([{ type: 'file', value: '' }])
  const [hours, setHours] = useState(Math.min(168, meta.limits.max_hours))
  const [name, setName] = useState('')
  const [reason, setReason] = useState('')
  const [live, setLive] = useState(false)
  const [tags, setTags] = useState<Set<string>>(new Set())
  const [groups, setGroups] = useState<Set<string>>(new Set())
  const tagCatalog = useQuery<Named[]>({
    queryKey: ['tags', 'catalog', 'servers'],
    queryFn: async () => (await api.get('/tags/catalog/servers')).data,
  })
  const groupList = useQuery<(Named & { asset_kinds: string[] })[]>({
    queryKey: ['device-groups', 'list'],
    queryFn: async () => (await api.get('/device-groups')).data.data,
  })
  const serverGroups = useMemo(() => (groupList.data || []).filter((g) => g.asset_kinds?.includes('server')), [groupList.data])
  const indicators = rows.filter((r) => r.value.trim()).map((r) => ({ type: r.type, value: r.value.trim() }))
  const problem = rows.map(indicatorProblem).find(Boolean) || null
  const canLive = indicators.some((i) => i.type === 'registry' || (i.type === 'file' && /^[A-Za-z]:\\/.test(i.value)))
  const set = (i: number, patch: Partial<Indicator>) => setRows(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)))
  const start = useMutation({
    mutationFn: async () => (await api.post('/agent-fleet/searches', {
      indicators, hours, name: name || null, reason: reason || null, live: admin && live && canLive,
      tags: (tagCatalog.data || []).filter((t) => tags.has(t.id)).map((t) => t.name), group_ids: [...groups],
    })).data as { id: string; servers: number },
    onSuccess: (r) => { toast.success(`Searched ${r.servers} server${r.servers === 1 ? '' : 's'}`); onStarted(r.id); qc.invalidateQueries({ queryKey: LIST_KEY }) },
    onError: (e) => toast.error('The search did not run', apiErrorMessage(e)),
  })
  return (
    <Card>
      <CardContent className="grid gap-4 p-4 lg:grid-cols-2">
        <div className="space-y-2">
          <div className="text-sm font-medium">Indicators (up to {meta.limits.indicators})</div>
          {rows.map((r, i) => (
            <div key={i} className="flex items-center gap-2">
              <Select value={r.type} onValueChange={(type) => set(i, { type })}>
                <SelectTrigger className="w-48" aria-label="Indicator type"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {Object.entries(meta.types).map(([k, label]) => <SelectItem key={k} value={k}>{label}</SelectItem>)}
                </SelectContent>
              </Select>
              <Input className="font-mono text-xs" aria-label="Indicator value" value={r.value} maxLength={512}
                placeholder={PLACEHOLDER[r.type]} onChange={(e) => set(i, { value: e.target.value })} />
              <Button size="sm" variant="ghost" aria-label="Remove indicator" disabled={rows.length === 1}
                onClick={() => setRows(rows.filter((_, j) => j !== i))}><Trash2 className="h-4 w-4" /></Button>
            </div>
          ))}
          <Button size="sm" variant="outline" disabled={rows.length >= meta.limits.indicators}
            onClick={() => setRows([...rows, { type: 'file', value: '' }])}><Plus className="h-4 w-4" />Add indicator</Button>
          <p className="text-2xs text-muted">
            Searched in: {[...new Set(rows.flatMap((r) => meta.type_sources[r.type] || []))].map((s) => meta.sources[s]).join(', ')}.
            Event text skips process creation and PowerShell script events, which carry command lines.
          </p>
          {problem && <p className="text-xs text-danger">{problem}</p>}
        </div>
        <div className="space-y-3">
          <FormField label="Servers with these tags (none chosen: every server you can see)">
            <Chips items={tagCatalog.data || []} picked={tags} toggle={toggler(setTags)} empty="No server tags." />
          </FormField>
          <FormField label="Servers in these groups (subgroups included)">
            <Chips items={serverGroups} picked={groups} toggle={toggler(setGroups)} empty="No groups that hold servers." />
          </FormField>
          <div className="grid gap-3 sm:grid-cols-2">
            <FormField label="Look back">
              <Select value={String(hours)} onValueChange={(v) => setHours(Number(v))}>
                <SelectTrigger aria-label="Look back"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {WINDOWS.filter((h) => h <= meta.limits.max_hours).map((h) => (
                    <SelectItem key={h} value={String(h)}>{h < 72 ? `${h} hours` : `${h / 24} days`}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField label="Name (optional)">
              <Input value={name} maxLength={120} onChange={(e) => setName(e.target.value)} placeholder="Incident 2026-12 IOCs" />
            </FormField>
          </div>
          <FormField label="Reason (kept with the search and in the audit log)">
            <Input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
          </FormField>
          {admin && (
            <label className={cn('flex items-start gap-2 text-xs', !canLive && 'text-muted')}>
              <input type="checkbox" className="mt-0.5" checked={live && canLive} disabled={!canLive} onChange={(e) => setLive(e.target.checked)} />
              <span>Also check file paths, registry keys and hashes on the servers now (an administrator&apos;s file check, up to
                {' '}{meta.limits.live_servers} servers; needs a full path or a registry key).</span>
            </label>
          )}
          <Button disabled={!indicators.length || !!problem || start.isPending} onClick={() => start.mutate()}>
            {start.isPending ? <RefreshCw className="h-4 w-4 animate-spin" /> : <ScanSearch className="h-4 w-4" />}Search
          </Button>
        </div>
      </CardContent>
    </Card>
  )
}

function SearchResult({ id }: { id: string }) {
  const [only, setOnly] = useState<{ i: number; state: SourceState } | null>(null)
  const query = useQuery<FleetSearch>({
    queryKey: ['agent-fleet', 'search', id],
    queryFn: async () => (await api.get(`/agent-fleet/searches/${id}`)).data,
    refetchInterval: (q) => (q.state.data?.summary.some((s) => s.pending) ? 5_000 : false),
  })
  const search = query.data
  if (query.isError) return <Card><CardContent className="p-4 text-sm text-danger">{apiErrorMessage(query.error, 'The search could not be loaded.')}</CardContent></Card>
  if (!search) return null
  const exportCsv = () => {
    const blob = new Blob([fleetSearchCsv(search)], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `fleet-search-${search.created_at.slice(0, 10)}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }
  const rows = search.servers.flatMap((s) => s.indicators.map((x, i) => ({ s, i, x })))
    .filter((r) => !only || (r.i === only.i && r.x.state === only.state))
  return (
    <Card>
      <CardContent className="space-y-3 p-4">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="text-xs text-muted">
            {search.name && <span className="font-medium text-text">{search.name} · </span>}
            {relativeTime(search.created_at)}{search.requested_by && ` by ${search.requested_by}`} · {search.server_count} servers ·
            {' '}last {search.hours < 72 ? `${search.hours} hours` : `${search.hours / 24} days`}{search.reason && ` · ${search.reason}`}
            {search.file_check_id && ' · with a live check'}
          </div>
          <Button size="sm" variant="outline" onClick={exportCsv}><FileDown className="h-4 w-4" />Export CSV</Button>
        </div>
        <Table>
          <THead><Tr><Th>Indicator</Th>{STATES.map((k) => <Th key={k}>{STATE_LABEL[k]}</Th>)}</Tr></THead>
          <TBody>
            {search.indicators.map((ind, i) => (
              <Tr key={i}>
                <Td><div className="text-2xs text-muted">{ind.type}</div><div className="break-all font-mono text-xs">{ind.value}</div></Td>
                {STATES.map((k) => (
                  <Td key={k}>
                    <button type="button" className={cn('text-sm', search.summary[i][k] ? 'underline' : 'text-muted')}
                      onClick={() => setOnly(only?.i === i && only.state === k ? null : { i, state: k })}>{search.summary[i][k]}</button>
                  </Td>
                ))}
              </Tr>
            ))}
          </TBody>
        </Table>
        <Table>
          <THead><Tr><Th>Server</Th><Th>Indicator</Th><Th>Result</Th><Th>Sources</Th></Tr></THead>
          <TBody>
            {rows.slice(0, 2000).map(({ s, i, x }) => (
              <Tr key={`${s.server_id}|${i}`}>
                <Td>
                  <Link to={`/servers/${s.server_id}`} className="hover:underline">{s.server_name}</Link>
                  <Link to={searchTimelineHref(s.server_id, search, Object.values(x.sources).filter((a) => a.state === 'found'))}
                    className="mt-0.5 flex items-center gap-1 text-2xs text-muted hover:text-text hover:underline"
                    title="This server's timeline over the search window (around what was found)">
                    <History className="h-3 w-3" />Timeline
                  </Link>
                </Td>
                <Td className="break-all font-mono text-xs">{search.indicators[i].value}</Td>
                <Td><Badge variant={STATE_TONE[x.state]}>{STATE_LABEL[x.state]}</Badge></Td>
                <Td className="space-y-0.5 text-xs">
                  {Object.entries(x.sources).map(([src, a]) => (
                    <div key={src}>
                      <span className="text-muted">{search.sources[src] || src}:</span>{' '}
                      <span className={cn(a.state === 'found' && 'text-danger', a.state === 'not_found' && 'text-success')}>{STATE_LABEL[a.state]}</span>
                      {a.hits != null && a.state === 'found' && ` · ${a.hits} hit${a.hits === 1 ? '' : 's'}`}
                      {a.last_seen && ` · last ${relativeTime(a.last_seen)}`}
                      {a.sample && <span className="break-all font-mono"> · {a.sample}</span>}
                      {a.reason && <span className="text-muted"> · {a.reason}</span>}
                    </div>
                  ))}
                </Td>
              </Tr>
            ))}
          </TBody>
        </Table>
        {rows.length > 2000 && <p className="text-2xs text-muted">Showing 2,000 of {rows.length} rows; the CSV has them all.</p>}
      </CardContent>
    </Card>
  )
}
