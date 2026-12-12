/** A server's installed updates, restart state and scheduled tasks (docs/patch-inventory.md; Windows agent 1.18.0
 *  with the lists turned on in its policy). A title the server did not report is shown as not reported. */

import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { CalendarClock, ShieldCheck } from 'lucide-react'
import { api } from '@/lib/api'
import { relativeTime } from '@/lib/utils'
import { Input } from '@/components/ui/Input'
import { Table, TBody, Td, Th, THead, Tr } from '@/components/ui/Table'
import { QueryError } from '@/components/servers/tables'
import type { ServerItem } from '@/types/servers'
import { patchName } from '@/pages/inventory/patches'
import { EmptyState, Panel } from '../ui'

interface ServerPatches {
  status: null | {
    updates_complete: boolean | null; update_count: number | null; pending_restart: boolean | null
    pending_reasons: string[]; last_search_success: string | null; last_install_success: string | null
    updates_reported_at: string | null; tasks_complete: boolean | null; task_count: number | null; tasks_reported_at: string | null
  }
  updates: { kb: string; title: string | null; description: string | null; installed_on: string | null; installed_by: string | null }[]
  scheduled_tasks: { path: string; enabled: boolean | null; state: string | null; author: string | null; run_as: string | null
                     hidden: boolean | null; images: string[]; last_run: string | null; next_run: string | null }[]
}

const REASONS: Record<string, string> = {
  component_servicing: 'component servicing', windows_update: 'Windows Update', file_rename: 'pending file renames',
}

export function PatchesPanel({ server }: { server: ServerItem }) {
  const [q, setQ] = useState('')
  const { data, isError, error, refetch } = useQuery<ServerPatches>({
    queryKey: ['server', server.id, 'patches'],
    queryFn: async () => (await api.get(`/servers/${server.id}/patches`)).data,
  })
  if (isError) return <Panel icon={ShieldCheck} title="Updates"><QueryError error={error} onRetry={() => refetch()} /></Panel>
  if (!data) return null
  const st = data.status
  if (!st) {
    return (
      <Panel icon={ShieldCheck} title="Updates and scheduled tasks">
        <EmptyState icon={ShieldCheck} title="Not reported"
          hint="Windows agent 1.18.0 or later reports installed updates and scheduled tasks when its policy turns them on (Agent Policies)." />
      </Panel>
    )
  }
  const tasks = data.scheduled_tasks.filter((t) => !q || `${t.path} ${t.images.join(' ')} ${t.run_as || ''}`.toLowerCase().includes(q.toLowerCase()))
  return (
    <div className="space-y-4">
      <Panel icon={ShieldCheck} title="Installed updates"
        subtitle={st.updates_reported_at ? `${st.update_count ?? 0} updates · reported ${relativeTime(st.updates_reported_at)}${st.updates_complete === false ? ' · list cut at 2,000' : ''}` : 'Not reported'}>
        {st.updates_reported_at && (
          <div className="mb-3 flex flex-wrap gap-4 text-xs">
            <span>Restart pending: {st.pending_restart == null ? <span className="text-muted">unknown</span>
              : st.pending_restart ? <span className="text-warning">yes ({st.pending_reasons.map((r) => REASONS[r] || r).join(', ')})</span> : 'no'}</span>
            <span>Last successful search: {st.last_search_success ? relativeTime(st.last_search_success) : <span className="text-muted">unknown</span>}</span>
            <span>Last successful install: {st.last_install_success ? relativeTime(st.last_install_success) : <span className="text-muted">unknown</span>}</span>
          </div>
        )}
        <Table>
          <THead><Tr><Th>Update</Th><Th>Name</Th><Th>Installed on</Th><Th>Installed by</Th></Tr></THead>
          <TBody>
            {data.updates.map((u) => {
              const n = patchName(u)
              return (
                <Tr key={u.kb}>
                  <Td className="font-mono text-xs">{u.kb}</Td>
                  <Td className="text-xs">{n.text}{n.note && <div className="text-2xs text-muted">{n.note}</div>}</Td>
                  <Td className="text-xs">{u.installed_on || <span className="text-muted">Not reported</span>}</Td>
                  <Td className="text-xs text-muted">{u.installed_by || ''}</Td>
                </Tr>
              )
            })}
          </TBody>
        </Table>
      </Panel>
      <Panel icon={CalendarClock} title="Scheduled tasks"
        subtitle={st.tasks_reported_at ? `${st.task_count ?? 0} tasks · reported ${relativeTime(st.tasks_reported_at)}${st.tasks_complete === false ? ' · list cut at 2,000' : ''}` : 'Not reported'}>
        {st.tasks_reported_at && (
          <>
            <Input className="mb-2 max-w-sm" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Task, program or account" />
            <Table>
              <THead><Tr><Th>Task</Th><Th>State</Th><Th>Runs as</Th><Th>Programs</Th><Th>Last run</Th></Tr></THead>
              <TBody>
                {tasks.slice(0, 500).map((t) => (
                  <Tr key={t.path}>
                    <Td className="break-all font-mono text-xs">{t.path}{t.hidden && <span className="ml-1 text-2xs text-warning">hidden</span>}
                      {t.author && <div className="text-2xs text-muted">by {t.author}</div>}</Td>
                    <Td className="text-xs">{t.enabled === false ? 'Disabled' : t.state || 'Unknown'}</Td>
                    <Td className="text-xs">{t.run_as || ''}</Td>
                    <Td className="break-all font-mono text-2xs">{t.images.join(', ') || <span className="text-muted">no program action</span>}</Td>
                    <Td className="text-xs text-muted">{t.last_run ? relativeTime(t.last_run) : ''}</Td>
                  </Tr>
                ))}
              </TBody>
            </Table>
            {tasks.length > 500 && <p className="text-2xs text-muted">Showing 500 of {tasks.length}; search to narrow.</p>}
          </>
        )}
      </Panel>
    </div>
  )
}
