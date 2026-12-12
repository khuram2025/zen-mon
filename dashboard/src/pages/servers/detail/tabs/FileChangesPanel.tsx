/** File changes: file integrity monitoring (Windows agent 1.19.0+, docs/file-integrity.md). What changed in the
 *  folders the agent policy watches: created, modified (old and new SHA-256), renamed, deleted, permissions changed,
 *  with the signature and publisher of programs, and the agent's status per folder. Never file content. */

import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { FileDiff, FolderSearch, Search } from 'lucide-react'
import { api } from '@/lib/api'
import { regionalDate } from '@/lib/regionalTime'
import { relativeTime } from '@/lib/utils'
import { Input } from '@/components/ui/Input'
import { Skeleton } from '@/components/ui/Skeleton'
import { QueryError } from '@/components/servers/tables'
import type { ServerItem } from '@/types/servers'
import { EmptyState, Panel, Pill, Segmented, type Tone } from '../ui'
import { hashText, type FileChange } from '../../fileIntegrity'


type FolderStatus = { path: string; recursive: boolean; state: 'ok' | 'baselining' | 'limit' | 'refused' | 'error'
                      files: number; error: string | null; source?: 'iis' | null }

type IISStatus = { state: 'ok' | 'not_installed' | 'error'; sites: number; error: string | null
                   skipped: { variable: number; not_local: number; limit: number } }

type FileChangesResponse = {
  items: FileChange[]
  hours: number
  truncated: boolean
  monitoring: 'on' | 'off' | 'unsupported' | 'not_windows'
  policy: { paths: { path: string; recursive: boolean }[]; exclude: string[] }
  status: null | { roots: FolderStatus[]; pending: number; not_hashed: number; overflows: number; iis?: IISStatus }
  status_at: string | null
}

const FILE_ACTIONS: Record<FileChange['action'], { label: string; tone: Tone }> = {
  created: { label: 'Created', tone: 'info' },
  modified: { label: 'Modified', tone: 'warning' },
  renamed: { label: 'Renamed', tone: 'info' },
  deleted: { label: 'Deleted', tone: 'danger' },
  permissions_changed: { label: 'Permissions changed', tone: 'warning' },
}

const FOLDER_STATE: Record<FolderStatus['state'], { label: string; tone: Tone }> = {
  ok: { label: 'Watched', tone: 'success' },
  baselining: { label: 'Recording baseline', tone: 'info' },
  limit: { label: 'File limit reached', tone: 'warning' },
  refused: { label: 'Refused', tone: 'danger' },
  error: { label: 'Error', tone: 'danger' },
}

const SIGNATURE: Record<string, { label: string; tone: Tone }> = {
  signed: { label: 'Signed', tone: 'success' },
  unsigned: { label: 'Unsigned', tone: 'warning' },
  invalid: { label: 'Signature invalid', tone: 'danger' },
  untrusted: { label: 'Untrusted signer', tone: 'danger' },
}

const MONITORING_NOTE: Record<Exclude<FileChangesResponse['monitoring'], 'on'>, string> = {
  off: 'File integrity is off for this server. A policy manager can name folders to watch under Servers › Agent policies.',
  unsupported: 'This agent does not watch folders. Windows agent 1.19.0 or later does.',
  not_windows: 'File integrity monitoring is available for Windows servers.',
}

const WINDOWS = [
  { key: '24', label: '24 h', hours: 24 },
  { key: '168', label: '7 days', hours: 168 },
  { key: '336', label: '14 days', hours: 336 },
] as const
type WindowKey = (typeof WINDOWS)[number]['key']
type ActionKey = 'all' | FileChange['action']


export function FileChangesPanel({ server }: { server: ServerItem }) {
  const [win, setWin] = useState<WindowKey>('24')
  const [action, setAction] = useState<ActionKey>('all')
  const [search, setSearch] = useState('')
  const hours = WINDOWS.find((w) => w.key === win)?.hours ?? 24
  const term = search.trim()
  const sha = /^[0-9a-f]{64}$/i.test(term) ? term : ''

  const q = useQuery({
    queryKey: ['server-file-events', server.id, hours, action, term],
    queryFn: async () => (await api.get<FileChangesResponse>(`/servers/${server.id}/file-events`, {
      params: { hours, limit: 1000, ...(action !== 'all' ? { action } : {}),
        ...(sha ? { sha256: sha } : term ? { path: term } : {}) },
    })).data,
    staleTime: 30_000,
  })
  const items = q.data?.items ?? []
  const roots = q.data?.status?.roots ?? []

  return (
    <Panel title="File changes" subtitle="Changes in the folders this server's policy watches (never file content)" icon={FileDiff}
      actions={<Segmented size="sm" value={win} onChange={setWin} items={WINDOWS.map(({ key, label }) => ({ key, label }))} />}>
      {q.isLoading && <Skeleton className="h-[240px] rounded-xl" />}
      {q.isError && <QueryError error={q.error} onRetry={() => q.refetch()} />}
      {q.data && q.data.monitoring !== 'on' && items.length === 0 && (
        <EmptyState icon={FolderSearch} title="No file integrity monitoring" hint={MONITORING_NOTE[q.data.monitoring]} />
      )}
      {q.data && (q.data.monitoring === 'on' || items.length > 0) && (
        <>
          {roots.length > 0 && (
            <div className="mb-3 space-y-1 text-xs" aria-label="Watched folders">
              {roots.map((r) => (
                <div key={r.path} className="flex flex-wrap items-center gap-2">
                  <Pill tone={FOLDER_STATE[r.state]?.tone ?? 'muted'}>{FOLDER_STATE[r.state]?.label ?? r.state}</Pill>
                  <span className="font-mono">{r.path}</span>
                  {r.source === 'iis' && <Pill tone="muted">IIS</Pill>}
                  <span className="text-muted">{r.recursive ? 'with subfolders' : 'this folder only'} · {r.files} items</span>
                  {r.error && <span className="text-warning">{r.error}</span>}
                </div>
              ))}
              {q.data.status?.iis && <div className="text-muted">{iisLine(q.data.status.iis)}</div>}
              {q.data.status_at && <div className="text-muted">Status reported {relativeTime(q.data.status_at)}
                {q.data.status && q.data.status.not_hashed > 0 ? ` · ${q.data.status.not_hashed} files not hashed yet` : ''}</div>}
            </div>
          )}
          {q.data.monitoring === 'on' && roots.length === 0 && (
            <p className="mb-3 text-xs text-muted">The agent has not reported its folders yet.</p>
          )}
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2 top-2 h-4 w-4 text-muted" />
              <Input className="h-8 w-72 pl-8" placeholder="Path or SHA-256" value={search}
                onChange={(e) => setSearch(e.target.value)} aria-label="Path or SHA-256" />
            </div>
            <Segmented size="sm" value={action} onChange={setAction}
              items={[{ key: 'all', label: 'All' }, ...Object.entries(FILE_ACTIONS).map(([key, a]) => ({ key: key as ActionKey, label: a.label }))]} />
            {q.data.truncated && <span className="text-xs text-warning">Showing the newest 1,000: narrow the filters or the time range.</span>}
          </div>
          {items.length === 0 ? (
            <EmptyState icon={FileDiff} title="No changes in this range" compact />
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="text-left text-muted">
                  <tr>
                    <th className="px-2 py-1.5 font-medium">Detected</th>
                    <th className="px-2 py-1.5 font-medium">Change</th>
                    <th className="px-2 py-1.5 font-medium">Path</th>
                    <th className="px-2 py-1.5 font-medium">SHA-256</th>
                    <th className="px-2 py-1.5 font-medium">Program</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((c) => {
                    const a = FILE_ACTIONS[c.action]
                    const sig = SIGNATURE[c.signature]
                    return (
                      <tr key={c.event_uid} className="border-t border-border align-top">
                        <td className="whitespace-nowrap px-2 py-1.5 tabular-nums">{regionalDate(new Date(c.event_time), 'datetime')}</td>
                        <td className="px-2 py-1.5"><Pill tone={a?.tone ?? 'muted'}>{a?.label ?? c.action}</Pill>
                          {c.kind === 'directory' && <div className="mt-0.5 text-muted">folder</div>}
                          {c.transient && <div className="mt-0.5 text-muted" title="Created and deleted before the agent compared it">briefly present</div>}</td>
                        <td className="max-w-[32rem] break-all px-2 py-1.5 font-mono">
                          {c.path}
                          {c.action === 'renamed' && c.old_path && <div className="text-muted">from {c.old_path}</div>}
                          {c.action === 'permissions_changed' && (
                            <div className="font-sans text-muted">Owner {c.old_owner && c.old_owner !== c.owner ? `${c.old_owner} → ` : ''}{c.owner || 'unknown'}; access list changed</div>
                          )}
                        </td>
                        <td className="whitespace-nowrap px-2 py-1.5 font-mono text-muted" title={[c.old_sha256, c.sha256].filter(Boolean).join(' → ') || undefined}>{hashText(c)}</td>
                        <td className="px-2 py-1.5">{sig ? <Pill tone={sig.tone}>{sig.label}</Pill> : null}
                          {c.publisher && <div className="mt-0.5">{c.publisher}</div>}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </Panel>
  )
}

/** "IIS: 3 sites watched; 2 left out (more than 20 folders)" from the agent's IIS status. */
export function iisLine(i: IISStatus): string {
  if (i.state === 'not_installed') return 'IIS sites: IIS is not installed on this server.'
  if (i.state === 'error') return `IIS sites: ${i.error || 'the IIS configuration could not be read'}.`
  const sk = i.skipped || { variable: 0, not_local: 0, limit: 0 }
  const parts = [`IIS sites: ${i.sites} site folder${i.sites === 1 ? '' : 's'} found`]
  if (sk.limit) parts.push(`${sk.limit} left out (more than 20 folders or 100 sites)`)
  if (sk.variable + sk.not_local) parts.push(`${sk.variable + sk.not_local} not a local folder or not a system path variable`)
  return parts.join('; ') + '.'
}
