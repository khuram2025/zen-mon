/** Executions — the process execution record (Windows agent 1.17.0+,
 *  docs/process-execution-record.md): every process start the agent read
 *  from Security 4688 or Sysmon 1, however short-lived, with its parent.
 *  Filters match the image name, account or SHA-256, never command-line text.
 *  A masked command line is shown to administrators only (the API omits it
 *  for everyone else). */

import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { History, ListTree, Search, ShieldCheck } from 'lucide-react'
import { api } from '@/lib/api'
import { regionalDate } from '@/lib/regionalTime'
import { cn } from '@/lib/utils'
import { Input } from '@/components/ui/Input'
import { Skeleton } from '@/components/ui/Skeleton'
import { QueryError } from '@/components/servers/tables'
import type { ServerItem } from '@/types/servers'
import { EmptyState, Panel, Pill, Segmented, type Tone } from '../ui'

export type Execution = {
  event_uid: string
  event_time: string
  source: 'security_4688' | 'sysmon_1'
  action: 'start' | 'exit'
  pid: number
  parent_pid: number
  image: string
  image_name: string
  parent_image: string
  command_line: string | null
  command_line_mode: 'shape' | 'masked' | 'absent' | 'refused'
  command_line_hidden?: boolean
  account: string | null
  elevation: string
  integrity: string
  sha256: string
  hash_status: string
  signature: string
  exit_status: string
  parent_uid: string | null
}

type ExecutionsResponse = {
  items: Execution[]
  hours: number
  truncated: boolean
  record: 'on' | 'off' | 'unsupported' | 'not_windows'
  command_lines_visible: boolean
}

const WINDOWS = [
  { key: '1', label: '1 h', hours: 1 },
  { key: '24', label: '24 h', hours: 24 },
  { key: '168', label: '7 days', hours: 168 },
  { key: '336', label: '14 days', hours: 336 },
] as const
type WindowKey = (typeof WINDOWS)[number]['key']

const SIGNATURE: Record<string, { label: string; tone: Tone }> = {
  signed: { label: 'Signed', tone: 'success' },
  signed_catalog: { label: 'Signed (catalog)', tone: 'success' },
  unsigned: { label: 'Unsigned', tone: 'warning' },
  invalid: { label: 'Signature invalid', tone: 'danger' },
  untrusted: { label: 'Untrusted signer', tone: 'danger' },
  not_local: { label: 'Not a local file', tone: 'muted' },
}

/** Why there is no list, in the record's own words. */
const RECORD_NOTE: Record<Exclude<ExecutionsResponse['record'], 'on'>, string> = {
  off: 'The execution record is off for this server. An administrator or policy manager can turn it on under Servers › Agent policies.',
  unsupported: 'This agent does not record executions. Windows agent 1.17.0 or later does.',
  not_windows: 'The execution record is available for Windows servers.',
}

function commandLineText(e: Execution): { text: string; muted: boolean } {
  if (e.command_line_hidden) return { text: 'Detailed command line (administrators only)', muted: true }
  if (e.command_line_mode === 'absent') return { text: 'Not in the event (command-line auditing is off)', muted: true }
  if (e.command_line_mode === 'refused') return { text: 'Not stored (not in the agent format)', muted: true }
  return { text: e.command_line || '', muted: false }
}

export function ExecutionsPanel({ server }: { server: ServerItem }) {
  const [win, setWin] = useState<WindowKey>('24')
  const [image, setImage] = useState('')
  const [account, setAccount] = useState('')
  const [view, setView] = useState<'list' | 'tree'>('list')
  const hours = WINDOWS.find((w) => w.key === win)?.hours ?? 24
  const sha = /^[0-9a-f]{64}$/i.test(image.trim()) ? image.trim() : ''

  const q = useQuery({
    queryKey: ['server-process-executions', server.id, hours, sha ? '' : image.trim(), sha, account.trim()],
    queryFn: async () => (await api.get<ExecutionsResponse>(`/servers/${server.id}/process-executions`, {
      params: {
        hours, action: 'start', limit: 1000,
        ...(sha ? { sha256: sha } : image.trim() ? { image: image.trim() } : {}),
        ...(account.trim() ? { account: account.trim() } : {}),
      },
    })).data,
    staleTime: 30_000,
  })
  const items = useMemo(() => q.data?.items ?? [], [q.data])

  const tree = useMemo(() => {
    const byUid = new Map(items.map((e) => [e.event_uid, e]))
    const children = new Map<string, Execution[]>()
    const roots: Execution[] = []
    for (const e of items) {
      if (e.parent_uid && byUid.has(e.parent_uid)) {
        const list = children.get(e.parent_uid) ?? []
        list.push(e)
        children.set(e.parent_uid, list)
      } else roots.push(e)
    }
    const out: { e: Execution; depth: number }[] = []
    const walk = (e: Execution, depth: number) => {
      out.push({ e, depth })
      for (const c of (children.get(e.event_uid) ?? []).sort((a, b) => a.event_time.localeCompare(b.event_time))) {
        if (depth < 12) walk(c, depth + 1)
      }
    }
    roots.forEach((r) => walk(r, 0))
    return out
  }, [items])

  const rows = view === 'tree' ? tree : items.map((e) => ({ e, depth: 0 }))

  return (
    <Panel
      title="Executions"
      subtitle="Every process start recorded by the agent, however short-lived"
      icon={History}
      actions={<Segmented size="sm" value={win} onChange={setWin} items={WINDOWS.map(({ key, label }) => ({ key, label }))} />}
    >
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2 top-2 h-4 w-4 text-muted" />
          <Input className="h-8 w-60 pl-8" placeholder="Image name or SHA-256" value={image}
            onChange={(e) => setImage(e.target.value)} aria-label="Image name or SHA-256" />
        </div>
        <Input className="h-8 w-52" placeholder="Account or SID" value={account}
          onChange={(e) => setAccount(e.target.value)} aria-label="Account or SID" />
        <Segmented size="sm" value={view} onChange={setView}
          items={[{ key: 'list', label: 'List', icon: History }, { key: 'tree', label: 'Tree', icon: ListTree }]} />
        {q.data?.truncated && <span className="text-xs text-warning">Showing the newest 1,000: narrow the filters or the time range.</span>}
      </div>

      {q.isLoading && <Skeleton className="h-[320px] rounded-xl" />}
      {q.isError && <QueryError error={q.error} onRetry={() => q.refetch()} />}
      {q.data && q.data.record !== 'on' && items.length === 0 && (
        <EmptyState icon={ShieldCheck} title="No execution record" hint={RECORD_NOTE[q.data.record]} />
      )}
      {q.data && q.data.record === 'on' && items.length === 0 && (
        <EmptyState icon={History} title="No process starts in this range" compact />
      )}
      {items.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead className="text-left text-muted">
              <tr>
                <th className="px-2 py-1.5 font-medium">Time</th>
                <th className="px-2 py-1.5 font-medium">Process</th>
                <th className="px-2 py-1.5 font-medium">Parent</th>
                <th className="px-2 py-1.5 font-medium">Account</th>
                <th className="px-2 py-1.5 font-medium">Command line</th>
                <th className="px-2 py-1.5 font-medium">File</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(({ e, depth }) => {
                const cmd = commandLineText(e)
                const sig = SIGNATURE[e.signature]
                return (
                  <tr key={e.event_uid} className="border-t border-border align-top">
                    <td className="whitespace-nowrap px-2 py-1.5 tabular-nums">{regionalDate(new Date(e.event_time), 'datetime')}</td>
                    <td className="px-2 py-1.5" style={{ paddingLeft: `${0.5 + depth * 1}rem` }}>
                      <div className="font-medium" title={e.image}>{e.image_name || e.image}</div>
                      <div className="text-muted">PID {e.pid}{e.source === 'sysmon_1' ? ' · Sysmon' : ''}{e.elevation === 'full' ? ' · elevated' : ''}</div>
                    </td>
                    <td className="px-2 py-1.5" title={e.parent_image}>
                      {(e.parent_image || '').split(/[\\/]/).pop() || '—'}
                      <div className="text-muted">PID {e.parent_pid}</div>
                    </td>
                    <td className="px-2 py-1.5">{e.account || '—'}</td>
                    <td className={cn('max-w-[28rem] break-all px-2 py-1.5 font-mono', cmd.muted && 'font-sans text-muted')}>{cmd.text}</td>
                    <td className="px-2 py-1.5">
                      {sig ? <Pill tone={sig.tone}>{sig.label}</Pill> : null}
                      <div className="mt-0.5 font-mono text-muted" title={e.sha256 || undefined}>
                        {e.sha256 ? `${e.sha256.slice(0, 12)}…` : e.hash_status === 'disabled' ? 'not hashed' : 'hash unavailable'}
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  )
}
