import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { apiErrorMessage, relativeTime } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import { toast } from '@/components/ui/Toast'

const roles = {
  interfaces: 'Interface counters',
  discovery: 'Assigned device inventory',
  syslog: 'Syslog',
  traps: 'SNMP traps',
  netflow: 'NetFlow and IPFIX',
  sflow: 'sFlow',
  agents: 'Windows and Linux agents',
  apm: 'APM traces',
  ncm: 'Device configuration uploads',
}
type Policy = { members: string[]; roles: string[]; interval: number; legacy_syslog: boolean; native_reporting: boolean; addresses: Record<string,string> }
type Health = {
  id: string; name: string; status: string; role: string | null; active: boolean; reported_at: string | null
  receipt: null | { samples: number; observed_at: string; received_at: string }
  stats: null | { version: string; queued: number; errors: number; dropped: number; kernel_drops?: number; accepted: number; oldest_s: number }
}
type Data = { storage_available: boolean; revision: number; policy: Policy; health: Health[] }

function toggle(items: string[], value: string) {
  return items.includes(value) ? items.filter(item => item !== value) : items.concat(value)
}

export function CollectorPanel({ site }: { site: string }) {
  const url = '/sites/' + site + '/collector'
  const [aliasDraft, setAliasDraft] = useState<string | null>(null)
  const [draft, setDraft] = useState<{ revision: number; policy: Policy } | null>(null)
  const { data, refetch, isError } = useQuery<Data>({
    queryKey: ['collector', site], queryFn: async () => (await api.get(url)).data,
    refetchInterval: 10000, retry: false,
  })
  const save = useMutation({
    mutationFn: async (input: { revision: number; policy: Policy }) =>
      api.put(url, input.policy, { params: { revision: input.revision } }),
    onSuccess: () => { setAliasDraft(null); setDraft(null); void refetch(); toast.success('Site policy saved') },
    onError: e => toast.error('Unable to save site policy', apiErrorMessage(e)),
  })
  if (isError) return <p className="text-xs text-muted">Site policy requires access to manage settings and a compatible controller.</p>
  if (!data) return null
  const policy = draft?.policy ?? data.policy
  const change = (delta: Partial<Policy>) => setDraft({ revision: draft?.revision ?? data.revision, policy: { ...policy, ...delta } })
  const members = Array.from(new Map(data.health.map(row => [row.id, row])).values())
  const mapping = aliasDraft ?? Object.entries(policy.addresses ?? {}).map(([id, ip]) => id+' '+ip).join('\n')
  const lines = mapping.split('\n').map(line => line.trim()).filter(Boolean).map(line => line.split(/\s+/))
  const addresses = Object.fromEntries(lines.map(parts => [parts[0],parts[1]]))
  const invalidMap = lines.some(parts => parts.length !== 2) ||
    lines.length !== Object.keys(addresses).length || new Set(Object.values(addresses)).size !== lines.length
  const conflict = !!draft && draft.revision !== data.revision
  return <details className="my-4 rounded-lg border border-border p-3 text-sm">
    <summary className="cursor-pointer font-medium">Site collector · {data.policy.roles.length} enabled roles</summary>
    <p className="my-2 text-xs text-muted">Changes apply to the entire site. Choose one authorized collector or two with matching assignments. Each role has one active lease. External senders must route to the active receiver.</p>
    <fieldset disabled={save.isPending} className="space-y-3">
      <div className="flex flex-wrap gap-3">{members.map(m => <label key={m.id}>
        <input type="checkbox" checked={policy.members.includes(m.id)}
          disabled={!policy.members.includes(m.id) && (policy.members.length >= 2 || m.status === 'disabled')}
          onChange={() => change({ members: toggle(policy.members, m.id) })} /> {m.name} · {m.status}
      </label>)}</div>
      <div className="grid gap-2 sm:grid-cols-2">{Object.entries(roles).map(([role,label]) =>
        <label key={role}><input type="checkbox" checked={policy.roles.includes(role)}
          onChange={() => change({ roles: toggle(policy.roles, role) })} /> {label}</label>)}</div>
      <label className="block">Poll interval in seconds <input className="w-20 rounded border border-border bg-transparent p-1" type="number" min={30} max={3600} value={policy.interval}
        onChange={e => change({ interval: Number(e.target.value) })} /></label>
      {policy.roles.includes('syslog') && <label className="block"><input type="checkbox" checked={policy.legacy_syslog}
        onChange={e => change({ legacy_syslog: e.target.checked })} /> Use legacy UDP 514 instead of TLS 6514</label>}
      <p className="text-xs text-muted">Only assigned device IPs are accepted. Listener roles need a local bind address. HTTPS and TLS roles also need a certificate. Configuration uploads require a trusted device CA.</p>
      <label className="block"><input type="checkbox" checked={!!policy.native_reporting}
        onChange={e => change({ native_reporting: e.target.checked })} /> Send interfaces, traps and flows to native reports and existing alert rules</label>
      <p className="text-xs text-muted">Use one collection path per device or exporter to avoid double counting. Native tables follow their own retention settings.</p>
      <details>
        <summary className="cursor-pointer">Overlapping subnets · {lines.length} address mappings</summary>
        <label className="mt-2 block">Enter one unique inventory IP and its private site IP per line, separated by a space.
          <textarea className="mt-2 block w-full rounded border border-border bg-transparent p-2 font-mono text-xs"
            rows={4} placeholder="192.0.2.18 10.0.0.18" value={mapping}
            onChange={e => { setAliasDraft(e.target.value); change({}) }}/>
        </label>
        <p className="text-xs text-muted">Use an assigned device with a unique inventory IP. Device polling and incoming records use the site IP. Service check URLs stay unchanged.</p>
        {invalidMap && <p>Use two addresses per row. Each address must appear only once in its column.</p>}
      </details>
      {conflict && <p>Policy changed elsewhere. Discard this draft and reload.</p>}
      <div className="flex gap-2">
        <Button type="button" size="sm" disabled={!draft || conflict || invalidMap || (policy.roles.length > 0 && !policy.members.length) || policy.interval < 30 || policy.interval > 3600}
          onClick={() => draft && save.mutate({ ...draft, policy: { ...draft.policy, addresses: draft.policy.roles.length ? addresses : {} } })}>Save site policy</Button>
        {draft && <Button type="button" variant="outline" size="sm" onClick={() => { setAliasDraft(null); setDraft(null); void refetch() }}>Discard</Button>}
      </div>
    </fieldset>
    <div className="mt-3 space-y-2 text-xs">
      {data.storage_available === false && <p>Controller storage check unavailable. Worker reports are still shown.</p>}
      {data.policy.roles.map(role => {
        const rows = data.health.filter(row => row.role === role && data.policy.members.includes(row.id))
        if (!rows.length) return <div key={role}>{role} · Waiting for collector</div>
        return rows.map(r => <div key={role+r.id} className="border-t border-border pt-2">
          <b>{r.name} · {role} · {r.active ? 'Lease active' : 'No active lease'}</b> · {r.reported_at && relativeTime(r.reported_at)}
          {r.stats && <div>{r.stats.version} · {r.stats.accepted.toLocaleString()} accepted · {r.stats.queued.toLocaleString()} bytes queued · oldest {r.stats.oldest_s}s · {r.stats.dropped} dropped · {r.stats.kernel_drops ?? 0} socket drops · {r.stats.errors} errors</div>}
          {r.stats && (r.stats.oldest_s >= 120 || r.stats.dropped > 0 || (r.stats.kernel_drops ?? 0) > 0) &&
            <p className="text-warning">Review collection delays and dropped records in sensor events.</p>}
          {data.storage_available && !['agents', 'apm', 'ncm'].includes(role) &&
            <div>Stored in the last 15 minutes · {r.receipt
              ? <>{r.receipt.samples.toLocaleString()} records · last received {relativeTime(r.receipt.received_at)} · newest batch observed {relativeTime(r.receipt.observed_at)}</>
              : '0 records'}</div>}
        </div>)
      })}
    </div>
  </details>
}
