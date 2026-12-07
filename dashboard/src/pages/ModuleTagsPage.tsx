import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, Pencil, Plus, Trash2, X } from 'lucide-react'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { toast } from '@/components/ui/Toast'
import { api } from '@/lib/api'
import { apiErrorMessage } from '@/lib/utils'
import { useCan } from '@/stores/auth'
import { TAG_PALETTE, autoTagColor, tagModuleNames, type TagDef, type TagModule } from '@/hooks/useTags'

type CatalogTag = Pick<TagDef, 'id' | 'name' | 'color' | 'description'>
type Asset = { kind: string; id: string; name: string; context: string | null; parent_id: string | null }
const managePermission = { network: 'devices.manage', servers: 'servers.manage', services: 'service_checks.manage', apm: 'apm.manage' } as const

function assetPath(asset: Asset) {
  switch (asset.kind) {
    case 'Device': return `/devices/${asset.id}`
    case 'Interface': return `/devices/${asset.parent_id}/interfaces`
    case 'Server': return `/servers/${asset.id}`
    case 'Service check': return `/services/${asset.id}`
    case 'APM service': return `/apm/services/${encodeURIComponent(asset.name)}`
    case 'NetPath probe': return `/netpath/probes/${asset.id}`
    default: return null
  }
}

function AssignedAssets({ module, tag }: { module: TagModule; tag: CatalogTag }) {
  const [offset, setOffset] = useState(0)
  const limit = 50
  const result = useQuery<{ items: Asset[]; more: boolean }>({
    queryKey: ['tags', 'assets', module, tag.id, offset],
    queryFn: async () => (await api.get(`/tags/catalog/${module}/${tag.id}/assets`, { params: { offset, limit } })).data,
  })
  return <section className="min-w-0 rounded-lg border border-border bg-surface">
    <div className="border-b border-border p-4">
      <p className="text-xs font-medium text-muted">Assigned assets</p>
      <h2 className="break-all text-lg font-semibold">{tag.name}</h2>
      {tag.description && <p className="mt-1 text-sm text-muted">{tag.description}</p>}
    </div>
    {result.isLoading && <p className="p-4 text-sm text-muted">Loading assets…</p>}
    {result.isError && <div className="p-4 text-sm" role="alert">{apiErrorMessage(result.error)} <Button size="sm" variant="ghost" onClick={() => result.refetch()}>Retry</Button></div>}
    {result.data && (result.data.items.length ? <div className="overflow-x-auto"><table className="w-full text-left text-sm">
      <thead className="text-xs text-muted"><tr>{['Asset', 'Type', 'Details'].map(h => <th key={h} className="px-4 py-3">{h}</th>)}</tr></thead>
      <tbody>{result.data.items.map(asset => {
        const path = assetPath(asset)
        return <tr key={asset.kind + asset.id} className="border-t border-border">
          <td className="break-words px-4 py-3">{path ? <Link className="text-primary hover:underline" to={path}>{asset.name}</Link> : asset.name}</td>
          <td className="px-4 py-3">{asset.kind}</td><td className="px-4 py-3 text-muted">{asset.context || '—'}</td>
        </tr>
      })}</tbody>
    </table></div> : <p className="p-4 text-sm text-muted">{offset ? 'No more assignments on this page.' : 'No assets visible to you are assigned this tag.'}</p>)}
    {(offset > 0 || result.data?.more) && <div className="flex items-center justify-end gap-3 border-t border-border p-3 text-sm">
      <Button variant="outline" size="sm" disabled={!offset} onClick={() => setOffset(offset - limit)}>Previous</Button>
      Page {1 + offset / limit}
      <Button variant="outline" size="sm" disabled={!result.data?.more} onClick={() => setOffset(offset + limit)}>Next</Button>
    </div>}
  </section>
}

export function ModuleTagsPage({ module }: { module: TagModule }) {
  const canManage = useCan()(managePermission[module])
  const qc = useQueryClient()
  const [selected, setSelected] = useState('')
  const [newName, setNewName] = useState('')
  const [search, setSearch] = useState('')
  const catalog = useQuery<CatalogTag[]>({
    queryKey: ['tags', 'catalog', module],
    queryFn: async () => (await api.get(`/tags/catalog/${module}`)).data,
  })
  const visible = (catalog.data || []).filter(t => t.name.toLowerCase().includes(search.trim().toLowerCase()))
  const active = visible.find(t => t.id === selected) || visible[0]
  function refresh() {
    const affected = {
      network: ['device', 'devices', 'device-interfaces', 'link-utilization', 'netpath'],
      servers: ['servers', 'server-monitoring'],
      services: ['service-checks', 'service-check-templates'],
      apm: ['apm'],
    }
    for (const key of ['tags', ...affected[module]]) qc.invalidateQueries({ queryKey: [key] })
  }
  const create = useMutation({
    mutationFn: async () => (await api.post('/tags', { module, name: newName.trim() })).data as CatalogTag,
    onSuccess: tag => { setNewName(''); setSearch(''); setSelected(tag.id); refresh(); toast.success(`Tag “${tag.name}” created`) },
    onError: error => toast.error('Create failed', apiErrorMessage(error)),
  })
  return <main className="space-y-5">
    <header><h1 className="text-2xl font-semibold">{tagModuleNames[module]} tags</h1>
      {module === 'network' && <p className="mt-1 text-sm text-muted">Devices and interfaces share this catalog.</p>}
    </header>
    <div className="grid items-start gap-5 lg:grid-cols-[minmax(18rem,1fr)_minmax(0,2fr)]">
      <section aria-label="Tag catalog" className="rounded-lg border border-border bg-surface">
        <div className="space-y-3 border-b border-border p-4">
          {canManage && <form className="flex gap-2" onSubmit={e => { e.preventDefault(); if (newName.trim() && !create.isPending) create.mutate() }}>
            <Input aria-label="New tag name" placeholder="New tag name" value={newName} maxLength={64} onChange={e => setNewName(e.target.value)} />
            <Button disabled={!newName.trim() || create.isPending} type="submit"><Plus className="h-4 w-4" />Create</Button>
          </form>}
          <Input type="search" aria-label="Find a tag" placeholder="Find a tag…" value={search} onChange={e => setSearch(e.target.value)} />
        </div>
        {catalog.isLoading && <p className="p-4 text-sm text-muted">Loading tags…</p>}
        {catalog.isError && <div role="alert" className="p-4 text-sm">{apiErrorMessage(catalog.error)} <Button variant="ghost" size="sm" onClick={() => catalog.refetch()}>Retry</Button></div>}
        {catalog.isSuccess && !visible.length && <p className="p-4 text-sm text-muted">{search ? 'No matching tags.' : 'This catalog has no tags yet.'}</p>}
        <div className="divide-y divide-border">{visible.map(tag => <TagRow key={tag.id} tag={tag} active={active?.id === tag.id}
          canManage={canManage} select={() => setSelected(tag.id)} onChanged={refresh} />)}</div>
      </section>
      {active && <AssignedAssets key={active.id} module={module} tag={active} />}
    </div>
  </main>
}

function TagRow({ tag, active, canManage, select, onChanged }: {
  tag: CatalogTag; active: boolean; canManage: boolean; select: () => void; onChanged: () => void
}) {
  const [editing, setEditing] = useState(false)
  const [name, setName] = useState(tag.name)
  const [color, setColor] = useState(tag.color || autoTagColor(tag.name))
  const [description, setDescription] = useState(tag.description || '')
  const [confirmDelete, setConfirmDelete] = useState(false)

  const update = useMutation({
    mutationFn: async (patch: { name: string; color: string; description: string }) =>
      (await api.patch(`/tags/${tag.id}`, patch)).data as CatalogTag,
    onSuccess: () => { setEditing(false); onChanged() },
    onError: (e: any) => toast.error('Update failed', apiErrorMessage(e)),
  })
  const del = useMutation({
    mutationFn: async () => api.delete(`/tags/${tag.id}`),
    onSuccess: () => { onChanged(); toast.success(`Tag “${tag.name}” deleted`) },
    onError: (e: any) => toast.error('Delete failed', apiErrorMessage(e)),
  })

  if (editing) {
    return (
      <div className="space-y-2 p-3">
        <div className="flex items-center gap-2">
          <Input
            aria-label="Tag name"
            value={name}
            maxLength={64}
            onChange={(e) => setName(e.target.value)}
            className="h-8 flex-1 text-sm"
            autoFocus
          />
          <Button
            size="sm" className="h-8"
            disabled={!name.trim() || update.isPending}
            onClick={() => update.mutate({ name: name.trim(), color, description: description.trim() })}
          >
            <Check className="h-3.5 w-3.5" /> Save
          </Button>
          <Button
            aria-label="Cancel edit" variant="ghost" size="sm" className="h-8"
            onClick={() => { setEditing(false); setName(tag.name); setColor(tag.color || autoTagColor(tag.name)) }}
          >
            <X className="h-3.5 w-3.5" />
          </Button>
        </div>
        <Input aria-label="Description" placeholder="Description (optional)" value={description} onChange={e => setDescription(e.target.value)} />
        <div className="flex flex-wrap items-center gap-1.5">
          {TAG_PALETTE.map((c) => (
            <button
              key={c}
              type="button"
              aria-label={`Color ${c}`} aria-pressed={color === c}
              title={c}
              onClick={() => setColor(c)}
              className={`h-5 w-5 rounded-full transition-transform hover:scale-110 ${
                color === c ? 'ring-2 ring-text ring-offset-1 ring-offset-surface' : ''
              }`}
              style={{ backgroundColor: c }}
            />
          ))}
        </div>
      </div>
    )
  }

  return (
    <div className={`flex flex-wrap items-center gap-2 p-3 ${active ? 'bg-primary/5' : ''}`}>
      <button type="button" onClick={select} aria-pressed={active}
        className="flex min-w-0 flex-1 items-center gap-2 break-all text-left text-sm font-medium hover:text-primary">
        <span aria-hidden className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: tag.color || autoTagColor(tag.name) }} />
        {tag.name}
      </button>
      {canManage && (confirmDelete ? (
        <>
          <span className="text-xs text-danger">Remove this tag from all assignments?</span>
          <Button
            variant="destructive" size="sm" className="h-7"
            disabled={del.isPending}
            onClick={() => del.mutate()}
          >
            Delete
          </Button>
          <Button aria-label="Cancel deletion" variant="ghost" size="sm" className="h-7" onClick={() => setConfirmDelete(false)}>
            <X className="h-3.5 w-3.5" />
          </Button>
        </>
      ) : (
        <>
          <Button
            variant="ghost" size="icon" className="h-7 w-7 text-muted hover:text-text"
            title={`Edit ${tag.name}`} onClick={() => { setName(tag.name); setColor(tag.color || autoTagColor(tag.name)); setDescription(tag.description || ''); setEditing(true) }}
          >
            <Pencil className="h-3.5 w-3.5" />
          </Button>
          <Button
            variant="ghost" size="icon" className="h-7 w-7 text-muted hover:text-danger"
            title={`Delete ${tag.name}`} onClick={() => setConfirmDelete(true)}
          >
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        </>
      ))}
    </div>
  )
}

