import { useMutation, useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { apiErrorMessage, relativeTime } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import { toast } from '@/components/ui/Toast'
import { MigrationWizard } from './MigrationWizard'

type Member = {
  node: string; version: string; draining: boolean; online: boolean; seen: string | null
  diagnostics: { pg_sync?: boolean; cache_sync?: boolean; analytics_sync?: boolean; analytics_state?: 'ready' | 'pending' | 'degraded' | 'unknown'; analytics_pending?: number; analytics_delay_s?: number; redundant?: boolean; data_nodes?: number; witness?: boolean; voters?: number; quorum?: boolean }
}
type Site = { site_id: string; name: string; preferred: string; role: string; owner: string | null; epoch: number }
type Entry = { id: number; at: string; node: string; event: string; role: string | null; site_id: string | null }
type Queue = { name: string; worker: string; role: string; queued: number; quarantined: number; reported_at: string; oldest_s: number }
type Health = { node: string; members: Member[]; sites: Site[]; events: Entry[]; queues?: Queue[] }

export function HighAvailability() {
  const { data, isError, refetch } = useQuery<Health>({
    queryKey: ['controller-pair'], queryFn: async () => (await api.get('/ha/status')).data,
    refetchInterval: 5000, retry: false,
  })
  const action = useMutation({
    mutationFn: async (op: { member: Member } | { site: Site }) => 'site' in op
      ? api.post('/ha/sites/' + op.site.site_id + '/return')
      : api.put('/ha/members/' + op.member.node, { draining: !op.member.draining }),
    onSuccess: () => { toast.success('Request recorded. Check role ownership before maintenance.'); void refetch() },
    onError: e => toast.error('Change refused', apiErrorMessage(e)),
  })
  if (isError) return <p role="alert">Cannot verify cluster status. Maintenance controls are unavailable.</p>
  if (!data) return <p>Checking controller health…</p>
  if (!data.node) return <MigrationWizard />
  const complete = data.members.length === 2 && data.members.every(m => m.online && m.diagnostics.redundant && !m.draining)
  const sites = Array.from(new Map(data.sites.map(s => [s.site_id, s])).values())
  return <div className="space-y-4">
    <p className="text-sm">Connected to <strong>{data.node}</strong>. Draining stops renewal of this controller’s collector roles.
      Wait for the other member to own every role before servicing a node. Sender routing must follow the healthy endpoint.</p>
    <div className="grid gap-3 md:grid-cols-2">{data.members.map(m =>
      <section key={m.node} className="space-y-3 rounded-lg border border-border p-4">
        <h3 className="font-medium">{m.node} · {m.online ? m.draining ? 'Draining' : 'Online' : 'Offline'}</h3>
        <p className="text-xs text-muted">{m.version} · Last contact {m.seen ? relativeTime(m.seen) : 'unknown'}</p>
        {([['PostgreSQL',m.diagnostics.pg_sync],['ClickHouse',m.diagnostics.analytics_sync],['Redis',m.diagnostics.cache_sync]] as const)
          .map(([label,ok]) => <div className="flex justify-between text-sm" key={label}>{label}<span>{!m.online || (label === 'ClickHouse' && m.diagnostics.analytics_state === 'unknown')
            ? 'Unknown' : ok ? 'Replicated' : label === 'ClickHouse' && m.diagnostics.analytics_state === 'pending'
              ? `Sync pending · ${m.diagnostics.analytics_pending ?? 0} queued · ${m.diagnostics.analytics_delay_s ?? 0}s delay`
              : 'Check replication'}</span></div>)}
        <p className="text-sm">{m.online ? `${m.diagnostics.voters ?? 0}/3 voters · ${m.diagnostics.quorum ? 'Quorum available' : 'Quorum unavailable'} · ${m.diagnostics.data_nodes === 3 ? 'Third data voter' : 'Witness'} ${m.diagnostics.witness ? 'online' : 'unavailable'}` : 'Voting status unknown'}</p>
        <Button size="sm" disabled={action.isPending || !m.online || (!m.draining && !complete)}
          onClick={() => { if (window.confirm((m.draining ? 'Resume ' : 'Drain collector roles on ') + m.node + '?')) action.mutate({ member:m }) }}>
          {m.draining ? 'Resume' : 'Drain roles'}
        </Button>
      </section>)}</div>
    {!!data.queues?.length && <section className="rounded-lg border border-border p-4 space-y-2" role="status">
      <h3 className="font-medium">Collector delivery</h3>
      <p className="text-sm text-muted">Queued records are awaiting delivery. Quarantined files require review and still use disk space. Confirm fresh samples before changing assignments.</p>
      {data.queues.map(q => <div key={q.name + q.worker + q.role} className="grid gap-1 text-sm md:grid-cols-2">
        <span>{q.name} · {q.worker} · {q.role}</span>
        <span>{q.queued.toLocaleString()} bytes queued · {q.quarantined.toLocaleString()} held · oldest {q.oldest_s}s · {relativeTime(q.reported_at)}</span>
      </div>)}
    </section>}
    {sites.map(s => {
      const roles = data.sites.filter(r => r.site_id === s.site_id)
      return <section key={s.site_id} className="rounded-lg border border-border p-4 space-y-2">
        <h3>{s.name} · Preferred controller {s.preferred}</h3>
        {roles.map(r => <div className="flex justify-between text-sm" key={r.role}>{r.role || 'No active roles'}<span>{r.owner ?? 'Waiting for ownership'}</span></div>)}
        <Button size="sm" disabled={!complete || action.isPending || !roles.some(r => r.owner && r.owner !== s.preferred)}
          onClick={() => { if (window.confirm('Return ' + s.name + ' to ' + s.preferred + '? Collection may pause during transfer.')) action.mutate({ site:s }) }}>
          Return to preferred controller
        </Button>
      </section>
    })}
    <h3 className="font-medium">Recent changes</h3>
    {data.events.map(e => <p key={e.id} className="text-sm">{relativeTime(e.at)} · {e.node} · {sites.find(s => s.site_id === e.site_id)?.name} {e.role} {e.event.replaceAll('_', ' ')}</p>)}
  </div>
}
