/** Inventory › Patches (docs/patch-inventory.md): installed Windows updates by KB from current lists (Windows agent
 *  1.18.0 with updates turned on in its policy), and which servers have, lack or cannot tell about a KB. A server
 *  without a current, complete list is "unknown", never "lacks". Titles are shown only when the server reported one;
 *  otherwise the update's description is shown and the title is marked as not reported. */

import { useState } from 'react'
import { Link } from 'react-router-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { CalendarX, Clock, RotateCcw, Search, Server, ShieldCheck } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card, CardContent } from '@/components/ui/Card'
import { Input } from '@/components/ui/Input'
import { Table, TBody, THead, Td, Th, Tr } from '@/components/ui/Table'
import { KpiTile } from '@/components/servers/shared'
import { patchName } from './patches'

interface PatchRow {
  kb: string
  title: string | null
  description: string | null
  servers: number
  first_installed: string | null
  last_installed: string | null
}

interface PatchCatalog {
  total: number
  page: number
  page_size: number
  items: PatchRow[]
  summary: { windows: number; reporting: number; stale: number; pending_restart: number; no_install_35d: number }
}

type KbState = 'has' | 'lacks' | 'unknown'

interface KbServers {
  kbs: string[]
  counts: Record<KbState, number>
  items: { server_id: string; server_name: string; state: KbState; reason: string | null; kb: string | null;
           installed_on: string | null; pending_restart: boolean | null; last_install_success: string | null; reported_at: string | null }[]
  truncated: boolean
}

const KB_LABEL: Record<KbState, string> = { has: 'Installed', lacks: 'Not installed', unknown: 'Unknown' }
const KB_TONE: Record<KbState, 'success' | 'danger' | 'default'> = { has: 'success', lacks: 'danger', unknown: 'default' }

export function InventoryPatchesPage() {
  const [q, setQ] = useState('')
  const [page, setPage] = useState(1)
  const [kbText, setKbText] = useState('')
  const [kb, setKb] = useState('')
  const [state, setState] = useState<KbState | null>(null)
  const catalog = useQuery<PatchCatalog>({
    queryKey: ['inventory', 'patches', q, page],
    queryFn: async () => (await api.get('/inventory/patches', { params: { q: q || undefined, page } })).data,
    placeholderData: keepPreviousData,
  })
  const servers = useQuery<KbServers>({
    queryKey: ['inventory', 'patches', 'servers', kb],
    queryFn: async () => (await api.get('/inventory/patches/servers', { params: { kb } })).data,
    enabled: !!kb,
  })
  const s = catalog.data?.summary
  const pages = catalog.data ? Math.max(1, Math.ceil(catalog.data.total / catalog.data.page_size)) : 1
  const shown = (servers.data?.items || []).filter((r) => !state || r.state === state)
  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Patches</h1>
        <p className="max-w-3xl text-xs text-muted">
          Installed Windows updates reported by Windows agents 1.18.0 or later whose policy turns updates on. A list older
          than 24 hours, or one that was cut at 2,000 entries, cannot prove an update is missing: such servers are unknown.
        </p>
      </div>
      {s && (
        <div className="grid gap-3 sm:grid-cols-5">
          <KpiTile icon={Server} label="Windows servers" value={s.windows} />
          <KpiTile icon={ShieldCheck} label="Reporting updates" value={s.reporting} />
          <KpiTile icon={Clock} label="List older than 24 h" value={s.stale} tone={s.stale ? 'warning' : 'default'} />
          <KpiTile icon={RotateCcw} label="Restart pending" value={s.pending_restart} tone={s.pending_restart ? 'warning' : 'default'} />
          <KpiTile icon={CalendarX} label="No install in 35 days" value={s.no_install_35d} tone={s.no_install_35d ? 'warning' : 'default'} />
        </div>
      )}
      <Card>
        <CardContent className="space-y-3 p-4">
          <div className="text-sm font-medium">Which servers have an update?</div>
          <form className="flex flex-wrap gap-2" onSubmit={(e) => { e.preventDefault(); setKb(kbText.trim()); setState(null) }}>
            <Input className="max-w-md font-mono text-xs" value={kbText} onChange={(e) => setKbText(e.target.value)}
              placeholder="KB5034441 (several, any of them counts: KB5034441, KB5035845)" aria-label="KB numbers" />
            <Button type="submit" disabled={!kbText.trim()}><Search className="h-4 w-4" />Check</Button>
          </form>
          {servers.isError && <p className="text-xs text-danger">{apiErrorMessage(servers.error)}</p>}
          {servers.data && (
            <>
              <div className="flex flex-wrap gap-2">
                {(['has', 'lacks', 'unknown'] as KbState[]).map((k) => (
                  <Button key={k} size="sm" variant={state === k ? 'default' : 'outline'} onClick={() => setState(state === k ? null : k)}>
                    {KB_LABEL[k]} · {servers.data.counts[k]}
                  </Button>
                ))}
              </div>
              <Table>
                <THead><Tr><Th>Server</Th><Th>{servers.data.kbs.join(' or ')}</Th><Th>Installed on</Th><Th>Restart pending</Th><Th>Last install</Th><Th>List reported</Th></Tr></THead>
                <TBody>
                  {shown.map((r) => (
                    <Tr key={r.server_id}>
                      <Td><Link to={`/servers/${r.server_id}`} className="hover:underline">{r.server_name}</Link></Td>
                      <Td><Badge variant={KB_TONE[r.state]}>{KB_LABEL[r.state]}</Badge>{r.reason && <div className="text-2xs text-muted">{r.reason}</div>}</Td>
                      <Td className="text-xs">{r.kb ? `${r.kb}${r.installed_on ? ` · ${r.installed_on}` : ''}` : ''}</Td>
                      <Td className="text-xs">{r.pending_restart == null ? <span className="text-muted">Unknown</span> : r.pending_restart ? 'Yes' : 'No'}</Td>
                      <Td className="text-xs text-muted">{r.last_install_success ? relativeTime(r.last_install_success) : ''}</Td>
                      <Td className="text-xs text-muted">{r.reported_at ? relativeTime(r.reported_at) : 'Never'}</Td>
                    </Tr>
                  ))}
                </TBody>
              </Table>
              {servers.data.truncated && <p className="text-2xs text-muted">The first 5,000 servers are listed.</p>}
            </>
          )}
        </CardContent>
      </Card>
      <Card>
        <CardContent className="space-y-3 p-4">
          <div className="flex items-center gap-2">
            <div className="relative max-w-sm flex-1">
              <Search className="absolute left-2 top-2.5 h-4 w-4 text-muted" />
              <Input className="pl-8" value={q} onChange={(e) => { setQ(e.target.value); setPage(1) }} placeholder="KB, title or description" />
            </div>
            <span className="text-xs text-muted">{catalog.data?.total ?? 0} updates</span>
          </div>
          {catalog.isError && <p className="text-xs text-danger">{apiErrorMessage(catalog.error)}</p>}
          <Table>
            <THead><Tr><Th>Update</Th><Th>Name</Th><Th>Servers</Th><Th>Installed</Th></Tr></THead>
            <TBody>
              {(catalog.data?.items || []).map((r) => {
                const n = patchName(r)
                return (
                  <Tr key={r.kb}>
                    <Td><button type="button" className="font-mono text-xs underline" onClick={() => { setKbText(r.kb); setKb(r.kb); setState(null) }}>{r.kb}</button></Td>
                    <Td className="text-xs">{n.text}{n.note && <div className="text-2xs text-muted">{n.note}</div>}</Td>
                    <Td className="tabular-nums">{r.servers}</Td>
                    <Td className="text-xs text-muted">{r.first_installed && r.last_installed && r.first_installed !== r.last_installed
                      ? `${r.first_installed} – ${r.last_installed}` : r.last_installed || 'Date not reported'}</Td>
                  </Tr>
                )
              })}
              {catalog.data && !catalog.data.items.length && <Tr><Td colSpan={4} className="text-sm text-muted">No update lists reported yet. Turn on “Installed updates” in a Windows agent policy.</Td></Tr>}
            </TBody>
          </Table>
          {pages > 1 && (
            <div className={cn('flex items-center gap-2 text-xs')}>
              <Button size="sm" variant="outline" disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous</Button>
              <span>Page {page} of {pages}</span>
              <Button size="sm" variant="outline" disabled={page >= pages} onClick={() => setPage(page + 1)}>Next</Button>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
