import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'

type Key = 'device_ids' | 'group_ids' | 'interface_ids' | 'tag_ids'
export type InterfaceScope = Partial<Record<Key, string[]>>
type Option = { id: string; name: string }
const fields: { key: Key; label: string; remote?: 'devices' | 'interfaces' }[] = [
  { key: 'device_ids', label: 'Devices', remote: 'devices' },
  { key: 'group_ids', label: 'Device groups' },
  { key: 'interface_ids', label: 'Individual interfaces', remote: 'interfaces' },
  { key: 'tag_ids', label: 'Interface tags' },
]

export function selectionSummary(scope: InterfaceScope) {
  return fields.filter(f => scope[f.key]?.length).map(f => f.label + ' (' + scope[f.key]!.length + ')').join(' · ')
}

function TargetField({ field, ids, options, onChange }: {
  field: typeof fields[number]; ids: string[]; options: Option[]; onChange: (ids: string[]) => void
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const query = useQuery<{id: string; label: string}[]>({
    queryKey: ['interface-targets', field.remote, search, ids],
    queryFn: async () => (await api.post('/link-utilization/target-options/' + field.remote, { search, selected: ids })).data,
    enabled: !!field.remote && (open || ids.length > 0),
    staleTime: 30000,
  })
  const choices = field.remote ? (query.data || []).map(o => ({id: o.id, name: o.label})) : options
  const matching = choices.filter(o => o.name.toLowerCase().includes(search.toLowerCase()))
  return <div className="space-y-1">
    <Button type="button" variant="outline" size="sm" aria-expanded={open} onClick={() => setOpen(!open)}>
      {field.label} · {ids.length || 'Any'}
    </Button>
    {ids.length > 0 && <div className="flex flex-wrap gap-1">{ids.map(id => {
      const name = choices.find(o => o.id === id)?.name || (query.isFetching ? 'Loading…' : 'Unavailable (' + id.slice(0, 8) + ')')
      return <button type="button" key={id} aria-label={'Remove ' + name} onClick={() => onChange(ids.filter(i => i !== id))}
        className="rounded border border-border px-2 py-1 text-xs">{name} ×</button>
    })}</div>}
    {open && <div className="rounded border border-border p-2">
      <Input aria-label={'Search ' + field.label} placeholder={'Search ' + field.label.toLowerCase()} value={search} onChange={e => setSearch(e.target.value)} />
      <div className="mt-1 max-h-44 space-y-1 overflow-auto">
        {query.isError && <p role="alert" className="text-xs text-danger">Could not load inventory.</p>}
        {field.remote && query.isFetching && <p className="text-xs text-muted">Loading…</p>}
        {!matching.length && !query.isFetching && !query.isError && <p className="text-xs text-muted">No matches</p>}
        {matching.map(o => <label key={o.id} className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={ids.includes(o.id)} disabled={!ids.includes(o.id) && ids.length >= 250}
            onChange={e => onChange(e.target.checked ? [...ids, o.id] : ids.filter(id => id !== o.id))} />{o.name}
        </label>)}
      </div>
    </div>}
  </div>
}

export function InterfaceTargets({ scope, groups, tags, onChange }: {
  scope: InterfaceScope; groups: Option[]; tags: Option[]; onChange: (next: InterfaceScope) => void
}) {
  return <fieldset className="col-span-full space-y-2 rounded-lg border border-border p-3">
    <legend className="px-1 text-sm font-semibold">Interface targets</legend>
    <p className="text-xs text-muted">Choose any number in each field. An interface must match every field you use and the device scope in the Scope step.</p>
    <div className="grid items-start gap-3 sm:grid-cols-2">{fields.map(f =>
      <TargetField key={f.key} field={f} ids={scope[f.key] || []} options={f.key === 'tag_ids' ? tags : groups}
        onChange={ids => onChange({ ...scope, [f.key]: ids })} />)}</div>
  </fieldset>
}
