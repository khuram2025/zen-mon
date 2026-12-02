import { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { AlertTriangle, BellPlus, Search, X } from 'lucide-react'
import { AlertRuleWizardDialog } from '@/components/forms/AlertRuleWizardDialog'
import { joinServiceTargets, MAX_SERVICE_TARGET } from '@/components/forms/servicePickerModel'
import { FilterSelect } from '@/components/inventory/SoftwareFilterSelect'
import { InventoryEmpty } from '@/components/inventory/InventoryEmpty'
import { useInventoryAccess } from '@/components/inventory/InventoryAccess'
import { Sheet } from '@/components/inventory/Sheet'
import { useDebouncedSearch } from '@/components/inventory/useDebouncedSearch'
import { TablePager } from '@/components/servers/tables'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { Input } from '@/components/ui/Input'
import { QueryFailure } from '@/components/ui/QueryState'
import { Skeleton } from '@/components/ui/Skeleton'
import { SortableTh } from '@/components/ui/SortableTh'
import { Switch } from '@/components/ui/Switch'
import { Table, TBody, THead, Td, Th, Tr } from '@/components/ui/Table'
import { serviceStateHint, serviceStateLabel } from '@/lib/serviceState'
import { cn, relativeTime } from '@/lib/utils'
import { useCan } from '@/stores/auth'
import {
  defaultOrder, SERVICE_SORTS, servicesApi, servicesKeys,
  type ServiceCatalogQuery, type ServiceCatalogRow, type ServicePlatform, type ServiceSort, type ServiceState,
} from './servicesApi'

const PAGE_SIZES = [25, 50, 100, 200]
const PLATFORM_WORD: Record<string, string> = { windows: 'Windows', linux: 'Linux' }
const STATE_OPTIONS = [
  { value: 'auto_stopped', label: 'Stopped, starts automatically' },
  { value: 'stopped', label: 'Stopped on a server' },
  { value: 'running', label: 'Running on a server' },
]
const PLATFORM_OPTIONS = [
  { value: 'windows', label: 'Windows' },
  { value: 'linux', label: 'Linux' },
  { value: 'other', label: 'Other' },
]

function platformText(platforms: string[]): string {
  return Array.from(new Set(platforms.map((p) => PLATFORM_WORD[p] ?? 'Other'))).join(' + ') || '—'
}

/** The address bar is the page's state: the API's own parameter names. */
function useServicesUrl() {
  const [params, setParams] = useSearchParams()
  const sortRaw = params.get('sort') || 'servers'
  const sort: ServiceSort = (SERVICE_SORTS as readonly string[]).includes(sortRaw) ? sortRaw as ServiceSort : 'servers'
  const orderRaw = params.get('order')
  const order: 'asc' | 'desc' = orderRaw === 'asc' || orderRaw === 'desc' ? orderRaw : defaultOrder(sort)
  const page = Math.max(1, Number(params.get('page')) || 1)
  const sizeRaw = Number(params.get('page_size'))
  const pageSize = PAGE_SIZES.includes(sizeRaw) ? sizeRaw : 50
  const query: ServiceCatalogQuery = {
    q: params.get('q') || undefined,
    category: params.get('category') || undefined,
    platform: (params.get('platform') || '') as ServicePlatform | '',
    state: (params.get('state') || '') as ServiceState | '',
    include_os: params.get('include_os') === 'true',
    sort, order, page, page_size: pageSize,
  }
  function patch(next: Record<string, string | number | boolean | undefined | null>, keepPage = false) {
    setParams((live) => {
      const out = new URLSearchParams(live)
      for (const [k, v] of Object.entries(next)) {
        if (v === undefined || v === null || v === '' || v === false) out.delete(k)
        else out.set(k, String(v))
      }
      if (!keepPage && !('page' in next)) out.delete('page')
      return out
    }, { replace: false })
  }
  return { query, patch, params }
}

/**
 * /inventory/services: every service the servers report (Windows services and systemd units), one row per
 * service name across servers, classified (server_service_catalog.classify). The operating system's own services
 * are left out unless asked. A row opens the servers that report it; selected rows become a "Service stopped"
 * alert rule (one alert per server and service).
 */
export function InventoryServicesPage() {
  const access = useInventoryAccess()
  const allowed = access === 'allowed'
  const can = useCan()
  const canAlert = can('alerts.manage')
  const { query, patch } = useServicesUrl()
  const search = useDebouncedSearch({ value: query.q || '', onCommit: (next) => patch({ q: next || undefined }) })
  const [openService, setOpenService] = useState<ServiceCatalogRow | null>(null)
  const [selected, setSelected] = useState<Map<string, string>>(new Map())
  const [ruleFor, setRuleFor] = useState<string[] | null>(null)

  const apiKey = JSON.stringify(query)
  const list = useQuery({
    queryKey: servicesKeys.catalog(apiKey),
    queryFn: () => servicesApi.catalog(query),
    staleTime: 60_000,
    refetchInterval: 300_000,
    placeholderData: keepPreviousData,
    enabled: allowed,
  })
  const data = list.data
  const categoryOptions = useMemo(
    () => (data?.categories ?? []).map((c) => ({ value: c.key, label: c.label, hint: c.count ? String(c.count) : undefined })),
    [data?.categories],
  )
  const pageCount = data ? Math.max(1, Math.ceil(data.total / query.page_size)) : 1
  const hasFilters = !!(query.q || query.category || query.platform || query.state)

  const onSort = (column: string) => {
    const col = column as ServiceSort
    const order = col === query.sort ? (query.order === 'asc' ? 'desc' : 'asc') : defaultOrder(col)
    patch({ sort: col === 'servers' ? undefined : col, order: order === defaultOrder(col) ? undefined : order })
  }

  const toggle = (r: ServiceCatalogRow) => setSelected((m) => {
    const next = new Map(m)
    if (next.has(r.key)) next.delete(r.key)
    else next.set(r.key, r.name)
    return next
  })
  const pageRows = (data?.items ?? []).filter((r) => !r.per_user)
  const allOnPage = pageRows.length > 0 && pageRows.every((r) => selected.has(r.key))
  const togglePage = () => setSelected((m) => {
    const next = new Map(m)
    if (allOnPage) pageRows.forEach((r) => next.delete(r.key))
    else pageRows.forEach((r) => next.set(r.key, r.name))
    return next
  })
  const selectedNames = Array.from(selected.values())
  const selectedTooLong = joinServiceTargets(selectedNames).length > MAX_SERVICE_TARGET

  const ruleDraft = useMemo(() => {
    if (!ruleFor) return null
    const label = ruleFor.length <= 3 ? `${ruleFor.join(', ')} stopped` : `${ruleFor.length} services stopped`
    return {
      name: label, metric: 'host_service_down', target: joinServiceTargets(ruleFor), severity: 'critical',
      operator: 'gt', threshold: 0, enabled: true, recovery_alert: true, notify_channels: [], cooldown: 300,
    }
  }, [ruleFor])

  if (access === 'denied') return null

  const body = () => {
    if (list.isLoading || (access === 'unknown' && !data)) {
      return <div className="space-y-2 p-4" aria-busy="true" aria-label="Loading services">{Array.from({ length: 10 }).map((_, i) => <Skeleton key={i} className="h-8 w-full" />)}</div>
    }
    if (list.isError && !data) {
      return <div className="p-4"><QueryFailure error={list.error} what="the services" onRetry={() => void list.refetch()} retrying={list.isFetching} /></div>
    }
    if (!data) return null
    if (data.total === 0) {
      if (hasFilters) {
        return (
          <InventoryEmpty kind="no-match" action={<Button size="sm" variant="outline" onClick={() => { search.reset(); patch({ q: undefined, category: undefined, platform: undefined, state: undefined }) }}>Clear all filters</Button>}>
            No service matches every one of the active filters.
            {!query.include_os && data.hidden_os > 0 && <> {data.hidden_os.toLocaleString()} operating system {data.hidden_os === 1 ? 'service matches' : 'services match'} but {data.hidden_os === 1 ? 'is' : 'are'} hidden.</>}
          </InventoryEmpty>
        )
      }
      if (data.hidden_os > 0) {
        return (
          <InventoryEmpty kind="no-match" title="Only operating system services so far"
            action={<Button size="sm" variant="outline" onClick={() => patch({ include_os: true })}>Show them</Button>}>
            {data.hidden_os.toLocaleString()} operating system services are hidden by default.
          </InventoryEmpty>
        )
      }
      if (data.scope.restricted) {
        return <InventoryEmpty kind="no-scope">Your role limits Inventory to assets tagged {data.scope.tags.join(', ') || 'for your team'}, and none of those servers has reported its services yet.</InventoryEmpty>
      }
      return (
        <InventoryEmpty kind="no-data" title="No services reported yet">
          Servers report their services through the agent: Windows services, and systemd services from Linux agents that collect them.
        </InventoryEmpty>
      )
    }
    return (
      <>
        <div className={cn('overflow-auto lg:max-h-[calc(100dvh-19rem)]', list.isFetching && list.isPlaceholderData && 'opacity-60 transition-opacity')} aria-busy={list.isFetching}>
          <Table>
            <caption className="sr-only">Services, sorted by {query.sort} {query.order === 'asc' ? 'ascending' : 'descending'}</caption>
            <THead className="sticky top-0 z-10 bg-surface">
              <Tr>
                {canAlert && (
                  <Th className="w-8">
                    <input type="checkbox" className="h-3.5 w-3.5 accent-primary" aria-label="Select every service on this page"
                      checked={allOnPage} onChange={togglePage} />
                  </Th>
                )}
                <SortableTh column="name" label="Service" sort={query.sort} order={query.order} onSort={onSort} />
                <SortableTh column="category" label="Category" sort={query.sort} order={query.order} onSort={onSort} />
                <Th>Platform</Th>
                <SortableTh column="servers" label="Servers" sort={query.sort} order={query.order} onSort={onSort} />
                <SortableTh column="running" label="Running" sort={query.sort} order={query.order} onSort={onSort} />
                <SortableTh column="stopped" label="Stopped" sort={query.sort} order={query.order} onSort={onSort} />
                <SortableTh column="auto_stopped" label="Stopped (automatic)" sort={query.sort} order={query.order} onSort={onSort} />
                <SortableTh column="rules" label="Alert rules" sort={query.sort} order={query.order} onSort={onSort} />
              </Tr>
            </THead>
            <TBody>
              {data.items.map((r) => (
                <Tr key={r.key} className={cn(selected.has(r.key) && 'bg-primary/[0.04]')}>
                  {canAlert && (
                    <Td className="w-8">
                      {r.per_user ? null : (
                        <input type="checkbox" className="h-3.5 w-3.5 accent-primary" aria-label={`Select ${r.name}`}
                          checked={selected.has(r.key)} onChange={() => toggle(r)} />
                      )}
                    </Td>
                  )}
                  <Td className="max-w-[28rem]">
                    <button type="button" onClick={() => setOpenService(r)}
                      className="block max-w-full rounded text-left outline-none hover:underline focus-visible:ring-2 focus-visible:ring-primary">
                      <span className="block truncate font-medium text-text">{r.display_name || r.name}</span>
                      <span className="block truncate font-mono text-xs text-muted">
                        {r.name}{r.per_user && <span className="font-sans"> · per-user service (one instance per signed-in user)</span>}
                      </span>
                    </button>
                  </Td>
                  <Td><Badge className="whitespace-nowrap" variant={r.category === 'other' ? 'outline' : 'default'}>{r.category_label}</Badge></Td>
                  <Td className="whitespace-nowrap text-xs text-muted">{platformText(r.platforms)}</Td>
                  <Td className="tabular-nums">{r.servers.toLocaleString()}</Td>
                  <Td className="tabular-nums text-muted">{r.running.toLocaleString()}</Td>
                  <Td className={cn('tabular-nums', r.stopped ? 'text-text' : 'text-muted')}>{r.stopped.toLocaleString()}</Td>
                  <Td className="tabular-nums">
                    {r.auto_stopped > 0
                      ? <span className="inline-flex items-center gap-1 font-medium text-warning-fg"><AlertTriangle className="h-3.5 w-3.5" aria-hidden />{r.auto_stopped.toLocaleString()}</span>
                      : <span className="text-muted">0</span>}
                  </Td>
                  <Td className="whitespace-nowrap text-xs">
                    {r.rules > 0
                      ? <Link to="/alert-rules" className="text-primary hover:underline">{r.rules} {r.rules === 1 ? 'rule' : 'rules'}</Link>
                      : canAlert && !r.per_user
                        ? <button type="button" onClick={() => setRuleFor([r.name])} className="inline-flex items-center gap-1 rounded text-muted outline-none hover:text-primary focus-visible:ring-2 focus-visible:ring-primary"><BellPlus className="h-3.5 w-3.5" aria-hidden />Alert</button>
                        : <span className="text-muted">—</span>}
                  </Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </div>
        <TablePager page={query.page} pageCount={pageCount} pageSize={query.page_size} total={data.total}
          setPage={(p) => patch({ page: p > 1 ? p : undefined }, true)} setPageSize={(n) => patch({ page_size: n === 50 ? undefined : n })} noun="services" />
      </>
    )
  }

  return (
    <section aria-label="Services" className="space-y-3" data-page="services">
      <h2 className="sr-only">Server services</h2>
      {data && (
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Figure label="Services" value={data.totals.services} hint={`on ${data.servers_reporting.toLocaleString()} ${data.servers_reporting === 1 ? 'server' : 'servers'}`} />
          <Figure label="Stopped, start automatically" value={data.totals.stopped_automatic} tone={data.totals.stopped_automatic ? 'warning' : undefined}
            onClick={() => patch({ state: 'auto_stopped' })} hint="services on at least one server" />
          <Figure label="Watched by alert rules" value={data.totals.watched} hint="Service stopped rules" />
          <Figure label="Categories" value={data.categories.filter((c) => c.count > 0).length} hint="from the service names" />
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[260px] flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted" aria-hidden />
          <Input value={search.text} onChange={(e) => search.onChange(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') search.flush() }}
            placeholder="Search name, display name or description" aria-label="Search services" className="pl-8 pr-8" />
          {search.text && (
            <button type="button" onClick={search.clear} aria-label="Clear the search" className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-0.5 text-muted hover:text-text">
              <X className="h-3.5 w-3.5" aria-hidden />
            </button>
          )}
        </div>
        <FilterSelect label="Category" allLabel="All categories" value={query.category || ''} options={categoryOptions}
          onChange={(v) => patch({ category: v || undefined })} className="w-[15rem]" contentClassName="max-h-80" />
        <FilterSelect label="Platform" allLabel="All platforms" value={query.platform || ''} options={PLATFORM_OPTIONS}
          onChange={(v) => patch({ platform: v || undefined })} className="w-[11rem]" />
        <FilterSelect label="State" allLabel="Any state" value={query.state || ''} options={STATE_OPTIONS}
          onChange={(v) => patch({ state: v || undefined })} className="w-[16rem]" />
        <label className="inline-flex items-center gap-2 whitespace-nowrap text-sm text-muted">
          <Switch checked={!!query.include_os} onCheckedChange={(v) => patch({ include_os: v || undefined })} aria-label="Include operating system services" />
          Operating system services{!query.include_os && data && data.hidden_os > 0 ? ` (${data.hidden_os.toLocaleString()} hidden)` : ''}
        </label>
      </div>
      {canAlert && selected.size > 0 && (
        <div className="flex flex-wrap items-center gap-2 rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-sm" role="status">
          <span className="font-medium">{selected.size} {selected.size === 1 ? 'service' : 'services'} selected</span>
          <span className="truncate text-xs text-muted">{selectedNames.slice(0, 6).join(', ')}{selectedNames.length > 6 ? ` and ${selectedNames.length - 6} more` : ''}</span>
          <span className="flex-1" />
          {selectedTooLong && <span className="text-xs text-danger-fg">Too many for one rule: select fewer.</span>}
          <Button size="sm" variant="ghost" onClick={() => setSelected(new Map())}>Clear</Button>
          <Button size="sm" disabled={selectedTooLong} onClick={() => setRuleFor(selectedNames)}>
            <BellPlus className="h-4 w-4" aria-hidden /> Alert when stopped
          </Button>
        </div>
      )}
      <Card className="overflow-hidden">{body()}</Card>
      <p className="text-xs text-muted">
        Grouped by service name across servers; the category is read from the name and display name. A server counts
        with its newest service list. Per-user services (one instance per signed-in user) are grouped under their template name.
      </p>
      <ServiceServersSheet service={openService} onClose={() => setOpenService(null)}
        onAlert={canAlert ? (name) => { setOpenService(null); setRuleFor([name]) } : undefined} />
      {canAlert && (
        <AlertRuleWizardDialog open={ruleDraft !== null} onOpenChange={(o) => { if (!o) setRuleFor(null) }} rule={ruleDraft ?? undefined} />
      )}
    </section>
  )
}

function Figure({ label, value, hint, tone, onClick }: { label: string; value: number; hint?: string; tone?: 'warning'; onClick?: () => void }) {
  const inner = (
    <>
      <span className="block text-xs text-muted">{label}</span>
      <span className={cn('block text-2xl font-semibold tabular-nums', tone === 'warning' ? 'text-warning-fg' : 'text-text')}>{value.toLocaleString()}</span>
      {hint && <span className="block text-xs text-muted">{hint}</span>}
    </>
  )
  return onClick
    ? <button type="button" onClick={onClick} className="rounded-lg border border-border bg-surface p-3 text-left outline-none transition-colors hover:border-primary/50 focus-visible:ring-2 focus-visible:ring-primary">{inner}</button>
    : <div className="rounded-lg border border-border bg-surface p-3">{inner}</div>
}

const STATE_TONE: Record<string, 'success' | 'danger' | 'default'> = { running: 'success', stopped: 'danger', other: 'default' }

function ServiceServersSheet({ service, onClose, onAlert }: { service: ServiceCatalogRow | null; onClose: () => void; onAlert?: (name: string) => void }) {
  const [state, setState] = useState<ServiceState | ''>('')
  const servers = useQuery({
    queryKey: servicesKeys.servers(service?.name ?? '', state),
    queryFn: () => servicesApi.servers(service!.name, state),
    enabled: !!service,
    staleTime: 60_000,
  })
  return (
    <Sheet open={!!service} onOpenChange={(o) => { if (!o) { onClose(); setState('') } }} width="max-w-[560px]"
      title={service ? (service.display_name || service.name) : ''}
      description={service ? `${service.name} · ${service.category_label} · ${service.servers.toLocaleString()} ${service.servers === 1 ? 'server' : 'servers'}` : undefined}
      footer={service && onAlert && !service.per_user ? (
        <Button size="sm" onClick={() => onAlert(service.name)}><BellPlus className="h-4 w-4" aria-hidden /> Alert when stopped</Button>
      ) : undefined}>
      {service && (
        <div className="space-y-3 p-4">
          {service.description && <p className="text-xs text-muted">{service.description}</p>}
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="Show servers">
            {([['', `All (${service.servers})`], ['running', `Running (${service.running})`], ['stopped', `Stopped (${service.stopped})`], ['auto_stopped', `Stopped, automatic (${service.auto_stopped})`]] as const).map(([v, label]) => (
              <button key={v} type="button" onClick={() => setState(v)} aria-pressed={state === v}
                className={cn('rounded-full border px-2.5 py-0.5 text-xs outline-none focus-visible:ring-2 focus-visible:ring-primary',
                  state === v ? 'border-primary bg-primary/10 text-text' : 'border-border text-muted hover:text-text')}>
                {label}
              </button>
            ))}
          </div>
          {servers.isLoading && <div className="space-y-2">{Array.from({ length: 5 }).map((_, i) => <Skeleton key={i} className="h-8 w-full" />)}</div>}
          {servers.isError && <QueryFailure error={servers.error} what="the servers" onRetry={() => void servers.refetch()} retrying={servers.isFetching} />}
          {servers.data && servers.data.items.length === 0 && <p className="text-sm text-muted">No server in this state.</p>}
          {servers.data && servers.data.items.length > 0 && (
            <ul className="divide-y divide-border rounded-md border border-border">
              {servers.data.items.map((s) => (
                <li key={`${s.server_id}:${s.service_name}`} className="flex items-center justify-between gap-3 px-3 py-2">
                  <div className="min-w-0">
                    <Link to={`/servers/${s.server_id}?tab=services`} className="block truncate text-sm font-medium text-primary hover:underline">{s.server_name}</Link>
                    <span className="block truncate text-xs text-muted">
                      {[s.ip_address, s.os_name || PLATFORM_WORD[s.os_type], s.service_name !== service.name ? s.service_name : null].filter(Boolean).join(' · ')}
                    </span>
                  </div>
                  <div className="shrink-0 text-right">
                    <Badge variant={STATE_TONE[s.state_class]} title={serviceStateHint(s.state)}>{serviceStateLabel(s.state)}</Badge>
                    <span className="mt-0.5 block text-2xs text-muted">{s.start_mode || 'start mode unknown'}{s.updated_at ? ` · ${relativeTime(s.updated_at)}` : ''}</span>
                  </div>
                </li>
              ))}
            </ul>
          )}
          {servers.data && servers.data.total > servers.data.items.length && (
            <p className="text-xs text-muted">Showing {servers.data.items.length} of {servers.data.total.toLocaleString()} servers.</p>
          )}
        </div>
      )}
    </Sheet>
  )
}
