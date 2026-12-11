/** Hosts without an agent: what virtualisation, discovery, Device Tracker and the inventory see that matches
 *  no server with an agent (GET /agent-fleet/hosts-without-agent). A review list: nothing is created here. */

import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, CheckCircle2, FileDown, HelpCircle, RefreshCw, Search, ServerOff, Undo2 } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { useAuth, useCan } from '@/stores/auth'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Input } from '@/components/ui/Input'
import { Switch } from '@/components/ui/Switch'
import { Textarea } from '@/components/ui/Textarea'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/Select'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { Skeleton } from '@/components/ui/Skeleton'
import { FormField } from '@/components/ui/FormField'
import { toast } from '@/components/ui/Toast'
import { KpiTile } from '@/components/servers/shared'
import {
  EMPTY_GAP_FILTER, SOURCE_SHORT, SOURCE_STATE, VERDICT_SHORT, VERDICT_TONE, filterGaps, gapsCsv, refLink, reviewKeys,
  type GapFilter, type GapItem, type GapSource, type GapsResponse, type GapVerdict,
} from './hostsWithoutAgent'

const ANY = '__any__'
const QUERY_KEY = ['agent-fleet', 'hosts-without-agent']

export function HostsWithoutAgentPanel() {
  const scoped = useAuth((s) => Boolean(s.user?.scope_tags?.length || s.user?.role_scope_tags?.length))
  const canReview = useCan()('servers.manage')
  const [filter, setFilter] = useState<GapFilter>(EMPTY_GAP_FILTER)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [reviewing, setReviewing] = useState<GapItem | null>(null)
  const qc = useQueryClient()
  const query = useQuery<GapsResponse>({
    queryKey: QUERY_KEY,
    queryFn: async () => (await api.get('/agent-fleet/hosts-without-agent')).data,
    enabled: !scoped,
    refetchInterval: 300_000,
  })
  const unreview = useMutation({
    mutationFn: async (key: string) => api.delete('/agent-fleet/hosts-without-agent/reviews', { params: { key } }),
    onSuccess: () => { toast.success('Back on the list'); qc.invalidateQueries({ queryKey: QUERY_KEY }) },
    onError: (e) => toast.error('Could not remove the review', apiErrorMessage(e)),
  })
  const data = query.data
  const rows = useMemo(() => (data ? filterGaps(data.items, filter) : []), [data, filter])
  const set = (patch: Partial<GapFilter>) => setFilter((f) => ({ ...f, ...patch }))

  if (scoped) {
    return (
      <Card><CardContent className="p-4 text-sm text-muted">
        This list compares every virtualisation, discovery and Device Tracker source, so it is shown only to
        users whose view is not limited to some servers.
      </CardContent></Card>
    )
  }

  const exportCsv = () => {
    const blob = new Blob([gapsCsv(rows)], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `hosts-without-agent-${new Date().toISOString().slice(0, 10)}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <p className="max-w-3xl text-xs text-muted">
          Hosts that virtual machine inventories, discovery scans, Device Tracker or the server inventory see, and
          that match no server with an agent. Names are compared approximately (first part of the name, ignoring
          case), so this is a list to review: nothing is created from it and it uses no licence.
        </p>
        <div className="flex items-center gap-2">
          <Button variant="outline" onClick={() => query.refetch()} disabled={query.isFetching}>
            <RefreshCw className={cn('h-4 w-4', query.isFetching && 'animate-spin')} />Refresh
          </Button>
          <Button variant="outline" onClick={exportCsv} disabled={!rows.length}>
            <FileDown className="h-4 w-4" />Export CSV
          </Button>
        </div>
      </div>

      {query.isError && (
        <Card><CardContent className="p-4 text-sm text-danger">{apiErrorMessage(query.error, 'The list could not be loaded.')}</CardContent></Card>
      )}

      {!data ? (
        !query.isError && <div className="grid grid-cols-2 gap-3 md:grid-cols-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-16" />)}</div>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <button type="button" className="text-left" onClick={() => set({ verdict: 'not_in_inventory', reviewed: false })} aria-label="Show hosts not in ZenPlus">
              <KpiTile icon={ServerOff} label="Not in ZenPlus" value={data.counts.not_in_inventory} sub="seen only by other sources"
                tone={data.counts.not_in_inventory ? 'warning' : 'default'} />
            </button>
            <button type="button" className="text-left" onClick={() => set({ verdict: 'no_agent', reviewed: false })} aria-label="Show inventory hosts without an agent">
              <KpiTile icon={HelpCircle} label="In ZenPlus, no agent" value={data.counts.no_agent} sub="server or server device"
                tone={data.counts.no_agent ? 'info' : 'default'} />
            </button>
            <button type="button" className="text-left" onClick={() => set({ verdict: 'conflict', reviewed: false })} aria-label="Show address conflicts">
              <KpiTile icon={AlertTriangle} label="Address conflicts" value={data.counts.conflict} sub="agent server's address, other name"
                tone={data.counts.conflict ? 'danger' : 'default'} />
            </button>
            <button type="button" className="text-left" onClick={() => set({ verdict: '', reviewed: true })} aria-label="Show reviewed hosts">
              <KpiTile icon={CheckCircle2} label="Reviewed" value={data.counts.reviewed} sub={`${data.counts.covered} matched an agent server`} tone="success" />
            </button>
          </div>

          <div className="grid gap-2 md:grid-cols-4" aria-label="Sources compared">
            {data.sources.map((s) => (
              <div key={s.key} className="rounded-md border border-border p-2 text-xs">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-text">{s.label}</span>
                  <Badge variant={SOURCE_STATE[s.state].tone}>{SOURCE_STATE[s.state].label}</Badge>
                </div>
                <div className="mt-1 text-muted">{s.detail}</div>
                {s.seen_at && <div className="text-2xs text-muted">Last read {relativeTime(s.seen_at)}</div>}
                {s.truncated && <div className="text-2xs text-warning">Only the first rows were compared</div>}
              </div>
            ))}
          </div>

          <Card>
            <CardContent className="space-y-3 p-3">
              <div className="flex flex-wrap items-center gap-2">
                <div className="relative min-w-[200px] flex-1">
                  <Search className="pointer-events-none absolute left-2 top-2.5 h-4 w-4 text-muted" />
                  <Input className="pl-8" placeholder="Name, address, system or source" value={filter.q}
                    onChange={(e) => set({ q: e.target.value })} aria-label="Search hosts" />
                </div>
                <Select value={filter.verdict || ANY} onValueChange={(v) => set({ verdict: v === ANY ? '' : (v as GapVerdict) })}>
                  <SelectTrigger className="w-56" aria-label="Verdict"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value={ANY}>Any finding</SelectItem>
                    {data.verdicts.map((v) => <SelectItem key={v.key} value={v.key}>{VERDICT_SHORT[v.key]}</SelectItem>)}
                  </SelectContent>
                </Select>
                <Select value={filter.source || ANY} onValueChange={(v) => set({ source: v === ANY ? '' : (v as GapSource) })}>
                  <SelectTrigger className="w-44" aria-label="Seen by"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value={ANY}>Any source</SelectItem>
                    {data.sources.map((s) => <SelectItem key={s.key} value={s.key}>{SOURCE_SHORT[s.key]}</SelectItem>)}
                  </SelectContent>
                </Select>
                <label className="flex items-center gap-2 text-xs text-muted">
                  <Switch checked={filter.reviewed} onCheckedChange={(v) => set({ reviewed: v })} aria-label="Include reviewed hosts" />
                  Include reviewed
                </label>
                {(filter.q || filter.verdict || filter.source || filter.reviewed) && (
                  <Button variant="ghost" size="sm" onClick={() => setFilter(EMPTY_GAP_FILTER)}>Clear</Button>
                )}
              </div>

              <p className="text-xs text-muted">
                {rows.length} of {data.total} host{data.total === 1 ? '' : 's'} · updated {relativeTime(data.generated_at)}.
                {data.truncated && ' The list is cut at the first 5,000 hosts.'}
              </p>

              <div className="overflow-x-auto">
                <Table>
                  <THead>
                    <Tr>
                      <Th className="min-w-[200px]">Host</Th>
                      <Th>Finding</Th>
                      <Th>Seen by</Th>
                      <Th>System</Th>
                      <Th>Last seen</Th>
                      <Th className="text-right">Review</Th>
                    </Tr>
                  </THead>
                  <TBody>
                    {rows.map((i) => (
                      <GapRow key={i.key} item={i} open={expanded === i.key}
                        onToggle={() => setExpanded(expanded === i.key ? null : i.key)}
                        canReview={canReview} onReview={() => setReviewing(i)}
                        onUnreview={() => i.review && unreview.mutate(i.review.key)} />
                    ))}
                    {!rows.length && (
                      <Tr><Td colSpan={6} className="py-8 text-center text-sm text-muted">
                        {data.total ? 'No host matches these filters.' : 'Every host the sources see matches a server with an agent.'}
                      </Td></Tr>
                    )}
                  </TBody>
                </Table>
              </div>
            </CardContent>
          </Card>
        </>
      )}

      {reviewing && data && (
        <ReviewDialog item={reviewing} reasons={data.reasons} onClose={() => setReviewing(null)}
          onSaved={() => { setReviewing(null); qc.invalidateQueries({ queryKey: QUERY_KEY }) }} />
      )}
    </div>
  )
}

function GapRow({ item, open, onToggle, canReview, onReview, onUnreview }: {
  item: GapItem
  open: boolean
  onToggle: () => void
  canReview: boolean
  onReview: () => void
  onUnreview: () => void
}) {
  const kinds = [...new Set(item.sightings.map((s) => s.label))]
  return (
    <>
      <Tr className={cn(item.review && 'opacity-70')}>
        <Td>
          <button type="button" onClick={onToggle} aria-expanded={open} className="text-left">
            <span className="block font-medium text-text hover:underline">{item.name}</span>
            <span className="block text-2xs text-muted">{item.ips.join(', ') || 'no address'}</span>
          </button>
        </Td>
        <Td>
          <Badge variant={VERDICT_TONE[item.verdict]} className="whitespace-nowrap">{VERDICT_SHORT[item.verdict]}</Badge>
          {item.agent_server && (
            <div className="mt-0.5 text-2xs text-muted">
              address of <Link to={`/servers/${item.agent_server.id}`} className="text-primary hover:underline">{item.agent_server.name}</Link>
            </div>
          )}
        </Td>
        <Td className="text-xs">{kinds.join(', ')}</Td>
        <Td className="max-w-[220px] truncate text-xs" title={item.os || undefined}>{item.os || '—'}</Td>
        <Td className="whitespace-nowrap text-xs">{item.last_seen ? relativeTime(item.last_seen) : '—'}</Td>
        <Td className="text-right">
          {item.review ? (
            <div className="flex items-center justify-end gap-2 text-xs">
              <span className="text-muted" title={item.review.note || undefined}>{item.review.reason_label}</span>
              {canReview && (
                <Button variant="ghost" size="sm" onClick={onUnreview} aria-label={`Put ${item.name} back on the list`}>
                  <Undo2 className="h-4 w-4" />
                </Button>
              )}
            </div>
          ) : canReview ? (
            <Button variant="outline" size="sm" onClick={onReview}>Needs no agent</Button>
          ) : null}
        </Td>
      </Tr>
      {open && (
        <Tr>
          <Td colSpan={6} className="bg-surface2/40">
            <div className="space-y-1 py-1 text-xs">
              <div className="font-semibold text-text">Where it was seen</div>
              {item.sightings.map((s, n) => {
                const to = refLink(s.ref)
                return (
                  <div key={n} className="flex flex-wrap gap-x-2">
                    <span className="font-medium">{s.label}</span>
                    {s.origin && <span className="text-muted">{s.origin}</span>}
                    {s.name && <span>{s.name}</span>}
                    {s.ips.length > 0 && <span className="text-muted">{s.ips.join(', ')}</span>}
                    {s.detail && <span className="text-muted">· {s.detail}</span>}
                    {s.seen_at && <span className="text-muted">· {relativeTime(s.seen_at)}</span>}
                    {to && <Link to={to} className="font-medium text-primary hover:underline">Open</Link>}
                  </div>
                )
              })}
              {item.names.length > 0 && <div className="text-muted">Compared as: {item.names.join(', ')}</div>}
              {item.review?.note && <div className="text-muted">Review note: {item.review.note}</div>}
              {item.review?.reviewed_by && (
                <div className="text-muted">Reviewed by {item.review.reviewed_by}
                  {item.review.reviewed_at ? ` ${relativeTime(item.review.reviewed_at)}` : ''}</div>
              )}
            </div>
          </Td>
        </Tr>
      )}
    </>
  )
}

function ReviewDialog({ item, reasons, onClose, onSaved }: {
  item: GapItem
  reasons: { key: string; label: string }[]
  onClose: () => void
  onSaved: () => void
}) {
  const keys = reviewKeys(item)
  const [key, setKey] = useState(keys[0]?.key || item.key)
  const [reason, setReason] = useState(reasons[0]?.key || 'not_a_server')
  const [note, setNote] = useState('')
  const save = useMutation({
    mutationFn: async () => api.put('/agent-fleet/hosts-without-agent/reviews', { key, reason, note: note.trim() || null }),
    onSuccess: () => { toast.success('Review saved'); onSaved() },
    onError: (e) => toast.error('Review not saved', apiErrorMessage(e)),
  })
  const noteMissing = reason === 'other' && !note.trim()
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{item.name} needs no agent</DialogTitle>
          <DialogDescription>
            The host leaves the list. Any host with the same name or address stays off it until the review is removed.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          {keys.length > 1 && (
            <FormField label="Match by">
              <Select value={key} onValueChange={setKey}>
                <SelectTrigger aria-label="Match by"><SelectValue /></SelectTrigger>
                <SelectContent>{keys.map((k) => <SelectItem key={k.key} value={k.key}>{k.label}</SelectItem>)}</SelectContent>
              </Select>
            </FormField>
          )}
          <FormField label="Reason" required>
            <Select value={reason} onValueChange={setReason}>
              <SelectTrigger aria-label="Reason"><SelectValue /></SelectTrigger>
              <SelectContent>{reasons.map((r) => <SelectItem key={r.key} value={r.key}>{r.label}</SelectItem>)}</SelectContent>
            </Select>
          </FormField>
          <FormField label="Note" required={reason === 'other'}>
            <Textarea value={note} maxLength={500} rows={3} onChange={(e) => setNote(e.target.value)} aria-label="Note" />
          </FormField>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>Cancel</Button>
          <Button onClick={() => save.mutate()} disabled={save.isPending || noteMissing}>Save review</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
