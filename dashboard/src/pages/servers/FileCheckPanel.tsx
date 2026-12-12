/** On-demand file check (docs/file-check.md): ask Windows agent servers whether exact local paths exist.
 *  Administrators only (POST/GET /agent-fleet/file-checks, audit-logged). Per server and path: found / not found /
 *  could not check (access, a limit, a read failure) / unavailable (no answer: older, offline or expired agent),
 *  with kind, size, times, owner, SHA-256, signature and, only when asked, SHA-1/MD5 to match indicators.
 *  Never content. */

import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { FileDown, FileSearch, RefreshCw, Search } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage, cn, relativeTime } from '@/lib/utils'
import { useCan } from '@/stores/auth'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Input } from '@/components/ui/Input'
import { Textarea } from '@/components/ui/Textarea'
import { Table, THead, TBody, Tr, Th, Td } from '@/components/ui/Table'
import { FormField } from '@/components/ui/FormField'
import { toast } from '@/components/ui/Toast'
import type { CoverageResponse } from './collectionCoverage'
import {
  PATH_STATES, PATH_STATE_LABEL, PATH_STATE_TONE, answerFor, fileCheckCsv, parseHashes, parsePaths, parseRegistry,
  registryAnswerFor, registryLabel,
  type FileAnswer, type FileCheck, type FileCheckList, type PathState, type RegistryAnswer,
} from './fileCheck'

const LIST_KEY = ['agent-fleet', 'file-checks']

export type Named = { id: string; name: string }

export function FileCheckPanel() {
  const admin = useCan()('system.admin')
  const [openId, setOpenId] = useState<string | null>(null)
  const list = useQuery<FileCheckList>({
    queryKey: LIST_KEY,
    queryFn: async () => (await api.get('/agent-fleet/file-checks')).data,
    enabled: admin,
    refetchInterval: 30_000,
  })
  if (!admin) {
    return (
      <Card><CardContent className="p-4 text-sm text-muted">
        File checks ask servers about files directly, so only administrators can run or see them.
      </CardContent></Card>
    )
  }
  const shownId = openId || list.data?.items[0]?.id || null
  return (
    <div className="space-y-4">
      <p className="max-w-3xl text-xs text-muted">
        Ask Windows servers (agent 1.17.0 or newer) whether exact local files or folders exist. Each answer gives the
        kind, size, created and modified times, owner and, for a file, SHA-256 and signature; never the content.
        Could not check means the server answered but access, a limit or a read failure stopped it; unavailable
        means the server did not answer (older, offline or expired agent), never &quot;not found&quot;. Every check
        is recorded in the audit log and kept {list.data?.limits.retention_days ?? 14} days.
      </p>
      <NewCheck limits={list.data?.limits} onStarted={setOpenId} />
      {list.isError && <Card><CardContent className="p-4 text-sm text-danger">{apiErrorMessage(list.error, 'File checks could not be loaded.')}</CardContent></Card>}
      {!!list.data?.items.length && (
        <div className="flex flex-wrap gap-2">
          {list.data.items.map((c) => (
            <Button key={c.id} size="sm" variant={c.id === shownId ? 'default' : 'outline'} onClick={() => setOpenId(c.id)}>
              {relativeTime(c.created_at)} · {c.paths.length} path{c.paths.length === 1 ? '' : 's'} · {c.server_count} server{c.server_count === 1 ? '' : 's'}
              {c.running && <RefreshCw className="h-3 w-3 animate-spin" />}
            </Button>
          ))}
        </div>
      )}
      {shownId && <CheckResult id={shownId} />}
    </div>
  )
}

export function Chips({ items, picked, toggle, empty }: { items: Named[]; picked: Set<string>; toggle: (id: string) => void; empty: string }) {
  if (!items.length) return <p className="text-2xs text-muted">{empty}</p>
  return (
    <div className="flex max-h-24 flex-wrap gap-1 overflow-auto">
      {items.map((i) => (
        <button key={i.id} type="button" onClick={() => toggle(i.id)}
          className={cn('rounded border px-2 py-0.5 text-xs', picked.has(i.id) ? 'border-primary bg-primary/10 text-primary' : 'border-border text-muted')}>
          {i.name}
        </button>
      ))}
    </div>
  )
}

const toggler = (set: (f: (s: Set<string>) => Set<string>) => void) => (id: string) =>
  set((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })

function NewCheck({ limits, onStarted }: { limits?: FileCheckList['limits']; onStarted: (id: string) => void }) {
  const qc = useQueryClient()
  const [text, setText] = useState('')
  const [hashText, setHashText] = useState('')
  const [regText, setRegText] = useState('')
  const [extra, setExtra] = useState<Set<string>>(new Set())
  const [reason, setReason] = useState('')
  const [q, setQ] = useState('')
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [tags, setTags] = useState<Set<string>>(new Set())
  const [groups, setGroups] = useState<Set<string>>(new Set())
  const coverage = useQuery<CoverageResponse>({
    queryKey: ['agent-fleet', 'coverage'],
    queryFn: async () => (await api.get('/agent-fleet/coverage')).data,
  })
  const tagCatalog = useQuery<Named[]>({
    queryKey: ['tags', 'catalog', 'servers'],
    queryFn: async () => (await api.get('/tags/catalog/servers')).data,
  })
  const groupList = useQuery<(Named & { asset_kinds: string[] })[]>({
    queryKey: ['device-groups', 'list'],
    queryFn: async () => (await api.get('/device-groups')).data.data,
  })
  const serverGroups = useMemo(() => (groupList.data || []).filter((g) => g.asset_kinds?.includes('server')), [groupList.data])
  const windows = useMemo(() => (coverage.data?.items || []).filter((r) => r.platform === 'windows'), [coverage.data])
  const shown = useMemo(() => windows.filter((r) => !q || `${r.server_name} ${r.ip}`.toLowerCase().includes(q.toLowerCase())), [windows, q])
  const { paths, invalid } = parsePaths(text)
  const { hashes, invalid: badHashes } = parseHashes(hashText)
  const { items: registry, invalid: badKeys } = parseRegistry(regText)
  const maxPaths = limits?.paths ?? 10
  const maxServers = limits?.servers ?? 500
  const problem = invalid.length ? `Not a local path (* and ? only in the last part): ${invalid[0]}`
    : badKeys.length ? `Not an exact HKLM or HKU key: ${badKeys[0]}`
    : registry.length > (limits?.registry ?? 10) ? `At most ${limits?.registry ?? 10} registry keys per check`
    : badHashes.length ? `Not a SHA-256, SHA-1 or MD5 hash: ${badHashes[0]}`
      : paths.length > maxPaths ? `At most ${maxPaths} paths per check`
        : picked.size > maxServers ? `At most ${maxServers} servers per check` : null
  const chosen = picked.size + tags.size + groups.size
  const tagNames = (tagCatalog.data || []).filter((t) => tags.has(t.id)).map((t) => t.name)
  const start = useMutation({
    mutationFn: async () => (await api.post('/agent-fleet/file-checks', {
      server_ids: [...picked], tags: tagNames, group_ids: [...groups], paths, registry,
      extra_hashes: [...extra], match_hashes: hashes, reason: reason || null,
    })).data as { id: string; servers: number },
    onSuccess: (r) => { toast.success(`File check sent to ${r.servers} server${r.servers === 1 ? '' : 's'}`); onStarted(r.id); qc.invalidateQueries({ queryKey: LIST_KEY }) },
    onError: (e) => toast.error('The file check was not started', apiErrorMessage(e)),
  })
  return (
    <Card>
      <CardContent className="grid gap-4 p-4 lg:grid-cols-2">
        <div className="space-y-3">
          <FormField label={`Paths (one per line, up to ${maxPaths}; * and ? in the file name need agent 1.18.0)`}>
            <Textarea rows={5} value={text} onChange={(e) => setText(e.target.value)} placeholder={'C:\\inetpub\\wwwroot\\shell.aspx\nC:\\inetpub\\wwwroot\\*.aspx'} className="font-mono text-xs" />
          </FormField>
          <FormField label="Registry keys (optional, one per line, agent 1.18.0; add | name to check one value; never value data)">
            <Textarea rows={2} value={regText} onChange={(e) => setRegText(e.target.value)} placeholder={'HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Run | Updater'} className="font-mono text-xs" />
          </FormField>
          <FormField label="Indicator hashes to match (optional: SHA-256, SHA-1 or MD5)">
            <Textarea rows={2} value={hashText} onChange={(e) => setHashText(e.target.value)} className="font-mono text-xs" />
          </FormField>
          <div className="flex flex-wrap items-center gap-3 text-xs text-muted">
            <span>Also compute, for matching only:</span>
            {(['sha1', 'md5'] as const).map((a) => (
              <label key={a} className="flex items-center gap-1">
                <input type="checkbox" checked={extra.has(a)} onChange={() => toggler(setExtra)(a)} />{a === 'sha1' ? 'SHA-1' : 'MD5'}
              </label>
            ))}
          </div>
          <FormField label="Reason (kept with the check and in the audit log)">
            <Input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} placeholder="Indicator from incident 2026-12" />
          </FormField>
          {problem && <p className="text-xs text-danger">{problem}</p>}
          <Button disabled={!(paths.length || registry.length) || !chosen || !!problem || start.isPending} onClick={() => start.mutate()}>
            <FileSearch className="h-4 w-4" />Check {paths.length + registry.length || ''} item{paths.length + registry.length === 1 ? '' : 's'}
          </Button>
        </div>
        <div className="space-y-3">
          <FormField label="Servers with these tags">
            <Chips items={tagCatalog.data || []} picked={tags} toggle={toggler(setTags)} empty="No server tags." />
          </FormField>
          <FormField label="Servers in these groups (subgroups included)">
            <Chips items={serverGroups} picked={groups} toggle={toggler(setGroups)} empty="No groups that hold servers." />
          </FormField>
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <div className="relative flex-1">
                <Search className="absolute left-2 top-2.5 h-4 w-4 text-muted" />
                <Input className="pl-8" value={q} onChange={(e) => setQ(e.target.value)} placeholder="And individual Windows servers" />
              </div>
              <Button size="sm" variant="outline" onClick={() => setPicked(new Set(shown.map((r) => r.server_id)))}>Select shown</Button>
              <Button size="sm" variant="outline" onClick={() => setPicked(new Set())}>Clear</Button>
            </div>
            <div className="max-h-48 overflow-auto rounded border border-border">
              {shown.map((r) => (
                <label key={r.server_id} className="flex cursor-pointer items-center gap-2 px-2 py-1 text-sm hover:bg-surface-2">
                  <input type="checkbox" checked={picked.has(r.server_id)} onChange={() => toggler(setPicked)(r.server_id)} />
                  <span className="truncate">{r.server_name}</span>
                  <span className="ml-auto text-2xs text-muted">{r.ip} · {r.version || 'unknown version'}</span>
                </label>
              ))}
              {!shown.length && <div className="p-2 text-xs text-muted">{coverage.isLoading ? 'Loading…' : 'No Windows agent servers.'}</div>}
            </div>
          </div>
          <p className="text-2xs text-muted">
            Tags and groups pick every server in your scope that has them, up to {maxServers} in all. Servers without
            an agent, or whose agent is not Windows 1.17.0 or newer, are listed as unavailable.
          </p>
        </div>
      </CardContent>
    </Card>
  )
}

function details(a: FileAnswer | null, reason: string | null): string {
  if (a?.matches) {
    const names = a.matches.filter((m) => m.state === 'found').map((m) => m.path)
    return [names.length ? `${names.length} match${names.length === 1 ? '' : 'es'}: ${names.slice(0, 5).join(', ')}${names.length > 5 ? ', …' : ''}` : '',
      reason].filter(Boolean).join(' · ')
  }
  if (!a || a.state !== 'found') return reason || ''
  return [a.kind === 'directory' ? 'folder' : a.size != null && `${a.size.toLocaleString()} bytes`,
    a.created && `created ${a.created}`, a.modified && `modified ${a.modified}`, a.owner && `owner ${a.owner}`,
    a.signature, a.sha256 && `SHA-256 ${a.sha256}`, a.sha1 && `SHA-1 ${a.sha1}`, a.md5 && `MD5 ${a.md5}`, reason]
    .filter(Boolean).join(' · ')
}

function registryDetails(a: RegistryAnswer | null, reason: string | null): string {
  if (!a || a.state !== 'found') return reason || ''
  return [a.last_write && `last write ${a.last_write}`, a.subkeys != null && `${a.subkeys} subkeys`,
    a.values != null && `${a.values} values`, a.value_type && `value ${a.value_type}, ${a.value_size ?? '?'} bytes`, reason]
    .filter(Boolean).join(' · ')
}

function CheckResult({ id }: { id: string }) {
  const [only, setOnly] = useState<PathState | 'matched' | null>(null)
  const query = useQuery<FileCheck>({
    queryKey: ['agent-fleet', 'file-check', id],
    queryFn: async () => (await api.get(`/agent-fleet/file-checks/${id}`)).data,
    refetchInterval: (q) => (q.state.data?.summary.servers.pending ? 5_000 : false),
  })
  const check = query.data
  if (query.isError) return <Card><CardContent className="p-4 text-sm text-danger">{apiErrorMessage(query.error, 'The file check could not be loaded.')}</CardContent></Card>
  if (!check) return null
  const s = check.summary.servers
  const matching = check.match_hashes.length > 0
  const exportCsv = () => {
    const blob = new Blob([fileCheckCsv(check)], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `file-check-${check.created_at.slice(0, 10)}-${check.id.slice(0, 8)}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }
  const rows = [
    ...check.targets.flatMap((t) => check.paths.map((p) => ({ t, p, ...answerFor(t, p) }))),
    ...check.targets.flatMap((t) => (check.registry || []).map((r) => {
      const got = registryAnswerFor(t, r)
      return { t, p: registryLabel(r), state: got.state, reason: registryDetails(got.answer, got.reason),
               answer: null as FileAnswer | null, checkedAt: got.answer?.checked_at }
    })),
  ].filter((r) => !only || (only === 'matched' ? r.answer?.matched : r.state === only))
  const columns: (PathState | 'matched')[] = [...PATH_STATES, ...(matching ? ['matched' as const] : [])]
  return (
    <Card>
      <CardContent className="space-y-3 p-4">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="text-xs text-muted">
            Started {relativeTime(check.created_at)}{check.requested_by && ` by ${check.requested_by}`}
            {check.reason && ` · ${check.reason}`} · {s.answered} answered, {s.pending} waiting, {s.could_not_check} could not check, {s.unavailable} unavailable
          </div>
          <Button size="sm" variant="outline" onClick={exportCsv}><FileDown className="h-4 w-4" />Export CSV</Button>
        </div>
        <Table>
          <THead><Tr><Th>Path</Th>{columns.map((k) => <Th key={k}>{k === 'matched' ? 'Matches an indicator' : PATH_STATE_LABEL[k]}</Th>)}</Tr></THead>
          <TBody>
            {[...check.summary.paths, ...(check.summary.registry || []).map((r) => ({ ...r, path: registryLabel({ key: r.key, value: r.value }), matched: 0 }))].map((p) => (
              <Tr key={p.path}>
                <Td className="font-mono text-xs">{p.path}</Td>
                {columns.map((k) => (
                  <Td key={k}>
                    <button type="button" className={cn('text-sm', p[k] ? 'underline' : 'text-muted')} onClick={() => setOnly(only === k ? null : k)}>{p[k]}</button>
                  </Td>
                ))}
              </Tr>
            ))}
          </TBody>
        </Table>
        <Table>
          <THead><Tr><Th>Server</Th><Th>Path</Th><Th>State</Th><Th>Checked</Th><Th>Details</Th></Tr></THead>
          <TBody>
            {rows.slice(0, 2000).map(({ t, p, state, answer, reason, ...rest }) => (
              <Tr key={`${t.server_id}|${p}`}>
                <Td><Link to={`/servers/${t.server_id}`} className="hover:underline">{t.server_name}</Link></Td>
                <Td className="font-mono text-xs">{p}</Td>
                <Td>
                  <Badge variant={PATH_STATE_TONE[state]}>{PATH_STATE_LABEL[state]}</Badge>
                  {answer?.matched && <Badge variant="danger" className="ml-1">Indicator</Badge>}
                </Td>
                <Td className="text-xs text-muted">{answer?.checked_at || ('checkedAt' in rest && rest.checkedAt) || t.completed_at ? relativeTime((answer?.checked_at || ('checkedAt' in rest && rest.checkedAt) || t.completed_at) as string) : ''}</Td>
                <Td className="break-all text-xs text-muted">{answer || state !== 'found' ? details(answer, reason) : reason}</Td>
              </Tr>
            ))}
          </TBody>
        </Table>
        {rows.length > 2000 && <p className="text-2xs text-muted">Showing 2,000 of {rows.length} rows; the CSV has them all.</p>}
      </CardContent>
    </Card>
  )
}
