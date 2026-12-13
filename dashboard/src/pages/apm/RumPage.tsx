import { canOpenPath } from '@/components/layout/RouteGate'
import { useAuth } from '@/stores/auth'
import { useCallback, useMemo, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Globe2, Settings2 } from 'lucide-react'
import { catalogFacets, Investigations, useExperience, Workspace } from './rum/RumWorkspace'
import { CollectionHealth } from './rum/RumOverview'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import type {
  RumAction,
  RumActionSummary,
  RumBreakdown,
  RumError,
  RumErrorDetail,
  RumFacets,
  RumFunnel,
  RumFunnelResults,
  RumGeo,
  RumJourneys,
  RumIngestHealth,
  RumListResponse,
  RumOverview,
  RumResource,
  RumResourceSummary,
  RumSession,
  RumSessionDetail,
  RumTab,
  RumTimeseries,
  RumVitalDimension,
  RumVitalsResponse,
  RumView,
} from '@/types/apm'
import { RumDetailDialog } from './rum/RumDetailDialog'
import { RumOverviewPanel } from './rum/RumOverview'
import { RumWebVitalsPanel } from './rum/RumVitals'
import { RumJourneysPanel } from './rum/RumJourneys'
import { RumGeoPanel } from './rum/RumGeo'
import {
  RumActionsExplorer,
  RumErrorsExplorer,
  RumResourcesExplorer,
  RumSessionsExplorer,
  RumViewsExplorer,
  actionRowKey,
  errorRowKey,
  resourceRowKey,
  viewRowKey,
} from './rum/RumTables'
import {
  QueryErrorPanel,
  RefreshIndicator,
  RumEmptyState,
  RumFilterBar,
  RumPageSkeleton,
  RumRangePicker,
  RumTabBar,
} from './rum/RumUi'
import { BTN, BTN_ON, Pill, type Tone } from './rum/RumKit'
import { useRumUrlState, type RumDetailKind } from './rum/useRumUrlState'
import { buildRumQuery, formatWindowLabel, parseUtc } from './rum/model'
import { toast } from '@/components/ui/Toast'
import { cn, relativeTime } from '@/lib/utils'

const REFRESH_MS = 30_000
/** The header reads "Collecting" while the newest event is at most this old. */
const COLLECTING_WINDOW_MS = 6 * 3_600_000
const SESSION_PAGE_SIZE = 500
const MAX_SESSION_TIMELINE_EVENTS = 2_000
/** Routes read for the overview ranking and the errors/actions context (busiest first). */
const TOP_VIEWS = 50
/** The explorer tab that owns each kind of detail panel. */
const DETAIL_TAB: Record<RumDetailKind, RumTab> = { view: 'views', session: 'sessions', error: 'errors', resource: 'resources', action: 'actions' }

async function get<T>(path: string): Promise<T> {
  return (await api.get<T>(path)).data
}

async function getRumSessionDetail(sessionId: string, baseQuery: string): Promise<RumSessionDetail> {
  const path = `/apm/rum/sessions/${encodeURIComponent(sessionId)}`
  const params = new URLSearchParams(baseQuery)
  params.set('page', '1')
  params.set('page_size', String(SESSION_PAGE_SIZE))
  const first = await get<RumSessionDetail>(`${path}?${params}`)
  const available = Math.min(first.total ?? first.timeline.length, MAX_SESSION_TIMELINE_EVENTS)
  const pageCount = Math.max(1, Math.ceil(available / SESSION_PAGE_SIZE))
  if (pageCount === 1) return first

  const remaining = await Promise.all(Array.from({ length: pageCount - 1 }, (_, index) => {
    const pageParams = new URLSearchParams(params)
    pageParams.set('page', String(index + 2))
    return get<RumSessionDetail>(`${path}?${pageParams}`)
  }))
  return {
    ...first,
    page: 1,
    page_size: SESSION_PAGE_SIZE,
    timeline: [first, ...remaining].flatMap((response) => response.timeline).slice(0, available),
  }
}

export function RumPage() {
  const state = useRumUrlState()
  const user = useAuth(s => s.user)
  const location = useLocation()
  const commonQuery = state.query()
  const filtered = state.activeFilterCount > 0
  const tab = state.tab
  const overviewMode = tab === 'overview'
  const inventory = tab === 'applications'
  const catalogQuery = new URLSearchParams({range: state.range, ...state.bounds}).toString()
  const catalog = useExperience(inventory ? '' : 'catalog', catalogQuery)
  const mode = inventory || tab === 'settings' || tab === 'resources' || (overviewMode && state.filters.application_id)
    ? 'applications' : tab === 'geo' && state.filters.application_id ? 'offices'
    : tab === 'releases' || tab === 'users' ? tab : tab === 'journeys' ? 'policy' : ''
  const experience = useExperience(mode, inventory ? catalogQuery : commonQuery)
  const detailOf = (kind: RumDetailKind) => (state.detailKind === kind && state.detailId ? state.detailId : '')

  const overviewQ = useQuery<RumOverview>({
    enabled: !inventory,
    queryKey: ['apm', 'rum', 'overview', commonQuery, state.compare],
    // compare=1 adds the same figures for the previous window of equal length.
    queryFn: () => get(`/apm/rum/overview?${commonQuery}${state.compare ? '&compare=1' : ''}`),
    refetchInterval: REFRESH_MS,
  })
  const timeseriesQ = useQuery<RumTimeseries>({
    queryKey: ['apm', 'rum', 'timeseries', commonQuery],
    queryFn: () => get(`/apm/rum/timeseries?${commonQuery}`),
    enabled: overviewMode,
    refetchInterval: REFRESH_MS,
  })
  const facetsQ = useQuery<RumFacets>({
    enabled: !inventory,
    queryKey: ['apm', 'rum', 'facets', commonQuery],
    queryFn: () => get(`/apm/rum/facets?${commonQuery}`),
    staleTime: 30_000,
    refetchInterval: 60_000,
  })
  const healthQ = useQuery<RumIngestHealth>({
    enabled: !inventory,
    queryKey: ['apm', 'rum', 'health', commonQuery],
    queryFn: () => get(`/apm/rum/health?${commonQuery}`),
    refetchInterval: REFRESH_MS,
  })
  const [vitalDimension, setVitalDimension] = useState<RumVitalDimension>('view_name')
  const dimension: RumVitalDimension = tab === 'web-vitals' ? vitalDimension : 'view_name'
  const vitalsQ = useQuery<RumVitalsResponse>({
    queryKey: ['apm', 'rum', 'vitals', commonQuery, dimension],
    queryFn: () => get(`/apm/rum/vitals?${commonQuery}&dimension=${dimension}&vital=lcp`),
    enabled: tab === 'web-vitals' || overviewMode,
    refetchInterval: REFRESH_MS,
  })
  const breakdownQ = useQuery<RumBreakdown>({
    queryKey: ['apm', 'rum', 'breakdown', commonQuery],
    queryFn: () => get(`/apm/rum/breakdown?${commonQuery}`),
    enabled: overviewMode,
    refetchInterval: REFRESH_MS,
  })

  // The busiest routes: ranked by worst vital on the overview, and the
  // per-view context of the errors and actions explorers.
  const topViewsQuery = state.query({ page: 1, page_size: TOP_VIEWS, sort: 'views', order: 'desc' })
  const topViewsQ = useQuery<RumListResponse<RumView>>({
    queryKey: ['apm', 'rum', 'views', topViewsQuery],
    queryFn: () => get(`/apm/rum/views?${topViewsQuery}`),
    enabled: overviewMode || tab === 'errors' || tab === 'actions',
    refetchInterval: REFRESH_MS,
  })
  const listQuery = state.query({ page: state.page, page_size: state.pageSize, sort: state.sort, order: state.order })
  const viewsQ = useQuery<RumListResponse<RumView>>({
    queryKey: ['apm', 'rum', 'views', listQuery],
    queryFn: () => get(`/apm/rum/views?${listQuery}`),
    enabled: tab === 'views',
    refetchInterval: REFRESH_MS,
  })

  const errorsQuery = state.query({
    page: overviewMode ? 1 : state.page,
    page_size: overviewMode ? 5 : state.pageSize,
    sort: overviewMode ? 'count' : state.sort,
    order: overviewMode ? 'desc' : state.order,
    status: overviewMode ? undefined : state.issueStatus || undefined,
    counts: 1,
  })
  const errorsQ = useQuery<RumListResponse<RumError>>({
    queryKey: ['apm', 'rum', 'errors', errorsQuery],
    queryFn: () => get(`/apm/rum/errors?${errorsQuery}`),
    enabled: overviewMode || tab === 'errors',
    refetchInterval: REFRESH_MS,
  })

  const sessionsQuery = state.query({ page: state.page, page_size: state.pageSize, sort: state.sort, order: state.order, session_filter: state.sessionFilter || undefined })
  const sessionsQ = useQuery<RumListResponse<RumSession>>({
    queryKey: ['apm', 'rum', 'sessions', sessionsQuery],
    queryFn: () => get(`/apm/rum/sessions?${sessionsQuery}`),
    enabled: tab === 'sessions',
    refetchInterval: REFRESH_MS,
  })
  const resourcesQuery = state.query({ page: state.page, page_size: state.pageSize, sort: state.sort, order: state.order, resource_kind: state.resourceKind || undefined, failed_only: state.failedOnly ? 1 : undefined, summary: 1 })
  const resourcesQ = useQuery<RumListResponse<RumResource, RumResourceSummary>>({
    queryKey: ['apm', 'rum', 'resources', resourcesQuery],
    queryFn: () => get(`/apm/rum/resources?${resourcesQuery}`),
    enabled: tab === 'resources',
    refetchInterval: REFRESH_MS,
  })
  const actionsQuery = state.query({ page: state.page, page_size: state.pageSize, sort: state.sort, order: state.order, action_kind: 'interactions', summary: 1 })
  const actionsQ = useQuery<RumListResponse<RumAction, RumActionSummary>>({
    queryKey: ['apm', 'rum', 'actions', actionsQuery],
    queryFn: () => get(`/apm/rum/actions?${actionsQuery}`),
    enabled: tab === 'actions',
    refetchInterval: REFRESH_MS,
  })
  const actionSummaryQuery = state.query({ page: 1, page_size: 1, summary: 1 })
  const actionSummaryQ = useQuery<RumListResponse<RumAction, RumActionSummary>>({
    queryKey: ['apm', 'rum', 'actions', actionSummaryQuery],
    queryFn: () => get(`/apm/rum/actions?${actionSummaryQuery}`),
    enabled: overviewMode,
    refetchInterval: REFRESH_MS,
  })

  // Context of the selected view: its errors, attributed elements and long tasks.
  const focusView = tab === 'views' ? viewsQ.data?.items.find((row) => viewRowKey(row) === detailOf('view')) : undefined
  const focusQuery = focusView ? buildRumQuery(state.range, { ...state.filters, view_name: focusView.view_name }, undefined, state.bounds) : ''
  const focusErrorsQ = useQuery<RumListResponse<RumError>>({
    queryKey: ['apm', 'rum', 'errors', 'focus', focusQuery],
    queryFn: () => get(`/apm/rum/errors?${focusQuery}&page=1&page_size=1&sort=count&order=desc`),
    enabled: !!focusView,
  })
  const focusVitalsQ = useQuery<RumVitalsResponse>({
    queryKey: ['apm', 'rum', 'vitals', 'focus', focusQuery],
    queryFn: () => get(`/apm/rum/vitals?${focusQuery}&dimension=view_name&vital=lcp`),
    enabled: !!focusView,
  })
  const focusActionsQ = useQuery<RumListResponse<RumAction, RumActionSummary>>({
    queryKey: ['apm', 'rum', 'actions', 'focus', focusQuery],
    queryFn: () => get(`/apm/rum/actions?${focusQuery}&page=1&page_size=1&summary=1`),
    enabled: !!focusView,
  })

  const [journeyStart, setJourneyStart] = useState('')
  const journeysQ = useQuery<RumJourneys>({
    queryKey: ['apm', 'rum', 'journeys', commonQuery, journeyStart],
    queryFn: () => get(`/apm/rum/journeys?${commonQuery}${journeyStart ? `&start=${encodeURIComponent(journeyStart)}` : ''}&depth=4`),
    enabled: tab === 'journeys',
    refetchInterval: REFRESH_MS,
  })
  const geoQ = useQuery<RumGeo>({
    queryKey: ['apm', 'rum', 'geo', commonQuery],
    queryFn: () => get(`/apm/rum/geo?${commonQuery}`),
    enabled: tab === 'geo',
    refetchInterval: REFRESH_MS,
  })
  const funnelsQ = useQuery<{ items: RumFunnel[] }>({
    queryKey: ['apm', 'rum', 'funnels', state.filters.application_id],
    queryFn: () => get(`/apm/rum/funnels${state.filters.application_id ? `?application_id=${encodeURIComponent(state.filters.application_id)}` : ''}`),
    enabled: tab === 'journeys',
  })
  const [selectedFunnel, setSelectedFunnel] = useState('')
  const activeFunnel = selectedFunnel && funnelsQ.data?.items.some((funnel) => funnel.id === selectedFunnel) ? selectedFunnel : (funnelsQ.data?.items[0]?.id ?? '')
  const funnelQuery = state.query()
  const funnelResultsQ = useQuery<RumFunnelResults>({
    queryKey: ['apm', 'rum', 'funnel-results', activeFunnel, funnelQuery],
    queryFn: () => get(`/apm/rum/funnels/${activeFunnel}/results?${funnelQuery}`),
    enabled: tab === 'journeys' && !!activeFunnel,
    refetchInterval: REFRESH_MS,
  })
  const queryClient = useQueryClient()
  const createFunnel = useMutation({
    mutationFn: async (body: { application_id: string; name: string; description: string; steps: RumFunnel['steps']; window_seconds: number }) => (await api.post<RumFunnel>('/apm/rum/funnels', body)).data,
    onSuccess: (funnel) => { toast.success('Funnel created', funnel.name); setSelectedFunnel(funnel.id); queryClient.invalidateQueries({ queryKey: ['apm', 'rum', 'funnels'] }) },
    onError: () => toast.error('Could not create the funnel'),
  })
  const deleteFunnel = useMutation({
    mutationFn: async (id: string) => { await api.delete(`/apm/rum/funnels/${id}`) },
    onSuccess: () => { toast.success('Funnel deleted'); queryClient.invalidateQueries({ queryKey: ['apm', 'rum', 'funnels'] }) },
    onError: () => toast.error('Could not delete the funnel'),
  })
  const errorDetailQ = useQuery<RumErrorDetail>({
    queryKey: ['apm', 'rum', 'error', state.detailId, commonQuery],
    queryFn: () => get(`/apm/rum/errors/${encodeURIComponent(state.detailId)}?${commonQuery}`),
    enabled: state.detailKind === 'error' && !!state.detailId,
  })
  const issueMutation = useMutation({
    mutationFn: async (input: { fingerprint: string; application_id: string; env: string; status: 'open' | 'resolved' | 'ignored'; note: string; release: string }) => {
      const { fingerprint, ...body } = input
      return (await api.patch(`/apm/rum/errors/${encodeURIComponent(fingerprint)}/status`, body)).data
    },
    onSuccess: (_data, input) => {
      toast.success(`Error group marked ${input.status}`)
      queryClient.invalidateQueries({ queryKey: ['apm', 'rum', 'errors'] })
      queryClient.invalidateQueries({ queryKey: ['apm', 'rum', 'error', input.fingerprint] })
    },
    onError: () => toast.error('Could not update the error group'),
  })
  const sessionDetailQ = useQuery<RumSessionDetail>({
    queryKey: ['apm', 'rum', 'session', state.detailId, commonQuery],
    queryFn: () => getRumSessionDetail(state.detailId, commonQuery),
    enabled: state.detailKind === 'session' && !!state.detailId,
  })

  const tabHref = useCallback((next: RumTab) => {
    const params = new URLSearchParams(location.search)
    if (next === 'overview' && params.has('application_id')) params.delete('tab')
    else params.set('tab', next)
    ;['page', 'sort', 'order', 'detail', 'detail_kind', 'quick', 'kind', 'failed', 'issue'].forEach((key) => params.delete(key))
    const search = params.toString()
    return `${location.pathname}${search ? `?${search}` : ''}`
  }, [location.pathname, location.search])
  const rangeLabel = state.range === 'custom' ? formatWindowLabel(state.bounds) : state.range

  // CSV export of the active explorer: fetch through the authenticated API
  // client and hand the file to the browser (a plain link cannot carry the
  // bearer token). The explorer's own narrowing travels with it.
  const [exporting, setExporting] = useState(false)
  const exportCsv = async (exportTab: 'views' | 'sessions' | 'errors' | 'resources' | 'actions') => {
    if (exporting) return
    setExporting(true)
    try {
      const extra: Record<string, string | number | undefined> = { sort: state.sort, order: state.order }
      if (exportTab === 'errors') extra.status = state.issueStatus || undefined
      if (exportTab === 'sessions') extra.session_filter = state.sessionFilter || undefined
      if (exportTab === 'resources') { extra.resource_kind = state.resourceKind || undefined; extra.failed_only = state.failedOnly ? 1 : undefined }
      if (exportTab === 'actions') extra.action_kind = 'interactions'
      const params = new URLSearchParams(state.query(extra))
      params.set('tab', exportTab)
      const response = await api.get<Blob>(`/apm/rum/export?${params}`, { responseType: 'blob' })
      const disposition = String(response.headers['content-disposition'] || '')
      const name = /filename="([^"]+)"/.exec(disposition)?.[1] || `rum-${exportTab}.csv`
      const url = URL.createObjectURL(response.data)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = name
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
    } catch {
      toast.error('Could not export the CSV')
    } finally {
      setExporting(false)
    }
  }

  const selected = useMemo(() => {
    if (!state.detailId) return undefined
    if (state.detailKind === 'session') return sessionsQ.data?.items.find((row) => row.session_id === state.detailId) ?? sessionDetailQ.data?.session
    if (state.detailKind === 'view') return viewsQ.data?.items.find((row) => viewRowKey(row) === state.detailId) ?? topViewsQ.data?.items.find((row) => viewRowKey(row) === state.detailId)
    if (state.detailKind === 'error') return errorsQ.data?.items.find((row) => errorRowKey(row) === state.detailId)
    if (state.detailKind === 'resource') return resourcesQ.data?.items.find((row) => resourceRowKey(row) === state.detailId)
    if (state.detailKind === 'action') return actionsQ.data?.items.find((row) => actionRowKey(row) === state.detailId)
    return undefined
  }, [actionsQ.data?.items, errorsQ.data?.items, resourcesQ.data?.items, sessionDetailQ.data?.session, sessionsQ.data?.items, state.detailId, state.detailKind, topViewsQ.data?.items, viewsQ.data?.items])

  // Views, sessions and errors open beside their table; "Full detail" (and any
  // other section, or resources and actions) uses the side sheet.
  const [fullDetail, setFullDetail] = useState(false)
  const panelKind = state.detailKind === 'view' || state.detailKind === 'session' || state.detailKind === 'error'
  const dialogOpen = !!state.detailId && (!panelKind || fullDetail || DETAIL_TAB[state.detailKind] !== tab)
  const closeDialog = () => {
    if (panelKind && fullDetail && DETAIL_TAB[state.detailKind] === tab) setFullDetail(false)
    else { setFullDetail(false); state.closeDetail() }
  }

  const anyFetching = overviewQ.isFetching || timeseriesQ.isFetching || vitalsQ.isFetching || facetsQ.isFetching || viewsQ.isFetching || errorsQ.isFetching || sessionsQ.isFetching || resourcesQ.isFetching || actionsQ.isFetching
  const noTelemetry = !filtered && overviewQ.data?.totals.events === 0
  const health = healthQ.data
  const lastEventAt = health?.last_event_at
  const lastEventAge = lastEventAt ? Date.now() - parseUtc(lastEventAt) : Number.NaN
  const status: { tone: Tone; label: string } = !lastEventAt
    ? { tone: 'neutral', label: healthQ.isLoading ? 'Checking collection' : 'No data yet' }
    : health?.issues?.length
      ? { tone: 'warn', label: `Degraded · last event ${relativeTime(lastEventAt)}` }
      : Number.isFinite(lastEventAge) && lastEventAge <= COLLECTING_WINDOW_MS
        ? { tone: 'good', label: `Collecting · last event ${relativeTime(lastEventAt)}` }
        : { tone: 'neutral', label: `Idle · last event ${relativeTime(lastEventAt)}` }
  const explorerCounts = overviewQ.data?.explorer ?? (overviewQ.data ? {
    views: overviewQ.data.totals.views,
    sessions: overviewQ.data.totals.sessions,
    errors: overviewQ.data.totals.errors,
    resources: overviewQ.data.totals.resources,
    actions: overviewQ.data.totals.actions,
  } : undefined)
  const listProps = {
    page: state.page,
    pageSize: state.pageSize,
    onPage: state.setPage,
    sort: state.sort,
    onSortKey: state.setSortKey,
    exporting,
    filtered,
  }
  const openFull = () => setFullDetail(true)
  const select = (kind: RumDetailKind, id: string) => { setFullDetail(false); state.openDetail(kind, id) }

  const content = (() => {
    if ((tab === 'overview' || tab === 'web-vitals') && overviewQ.isLoading) return <RumPageSkeleton />
    if ((tab === 'overview' || tab === 'web-vitals') && overviewQ.isError) return <QueryErrorPanel label="RUM overview" error={overviewQ.error} onRetry={() => overviewQ.refetch()} />
    if (tab === 'health') return healthQ.isError ? <QueryErrorPanel label="Collection health" error={healthQ.error} onRetry={() => healthQ.refetch()} /> : <CollectionHealth health={health}/>
    if (inventory || ['releases','users','settings','alerts'].includes(tab)) return null
    if (noTelemetry) return (
      <Card>
        <RumEmptyState
          icon={Globe2}
          title="Connect your first web application"
          description="Create an origin-scoped Browser RUM key and install the controller-hosted SDK. Data is self-hosted, form values are masked, and no third-party network dependency is required."
          action={<Button asChild><Link to="/apm/settings?tab=keys&create=rum"><Settings2 className="h-4 w-4" /> Configure Browser RUM</Link></Button>}
        />
      </Card>
    )
    if (tab === 'overview' && overviewQ.data) return (
      <RumOverviewPanel
        overview={overviewQ.data}
        compare={state.compare}
        rangeLabel={rangeLabel}
        timeseries={timeseriesQ.data}
        timeseriesLoading={timeseriesQ.isLoading}
        timeseriesError={timeseriesQ.error}
        onRetryTimeseries={() => timeseriesQ.refetch()}
        health={healthQ.data}
        breakdown={breakdownQ.data}
        breakdownError={breakdownQ.error}
        onRetryBreakdown={() => breakdownQ.refetch()}
        views={topViewsQ.data?.items}
        viewsLoading={topViewsQ.isLoading}
        viewsError={topViewsQ.error}
        onRetryViews={() => topViewsQ.refetch()}
        errors={errorsQ.data?.items}
        errorCounts={errorsQ.data?.status_counts}
        errorsLoading={errorsQ.isLoading}
        errorsError={errorsQ.error}
        onRetryErrors={() => errorsQ.refetch()}
        actionSummary={actionSummaryQ.data?.summary}
        attribution={vitalsQ.data?.attribution}
        facets={facetsQ.data}
        onOpenView={(row) => state.openOnTab('views', 'view', viewRowKey(row))}
        onOpenError={(row) => state.openOnTab('errors', 'error', errorRowKey(row))}
        onTab={state.setTab}
        onFilter={state.setFilter}
        tabHref={tabHref}
      />
    )
    if (tab === 'web-vitals' && overviewQ.data) return (
      <RumWebVitalsPanel
        overview={overviewQ.data}
        vitals={vitalsQ.data}
        loading={vitalsQ.isLoading}
        error={vitalsQ.error}
        onRetry={() => vitalsQ.refetch()}
        dimension={vitalDimension}
        onDimension={setVitalDimension}
        onFilter={state.setFilter}
        compare={state.compare}
        rangeLabel={rangeLabel}
      />
    )
    if (tab === 'views') return (
      <RumViewsExplorer
        {...listProps}
        data={viewsQ.data}
        loading={viewsQ.isLoading}
        error={viewsQ.error}
        onRetry={() => viewsQ.refetch()}
        onExport={() => exportCsv('views')}
        overview={overviewQ.data}
        facets={facetsQ.data}
        selectedId={detailOf('view')}
        onSelect={(row) => select('view', viewRowKey(row))}
        onClose={state.closeDetail}
        onOpenFull={openFull}
        focus={{
          errors: focusErrorsQ.data?.items,
          attribution: focusVitalsQ.data?.attribution,
          actions: focusActionsQ.data?.summary,
          loading: focusErrorsQ.isLoading || focusVitalsQ.isLoading || focusActionsQ.isLoading,
        }}
        onOpenError={(row) => state.openOnTab('errors', 'error', errorRowKey(row))}
        onDrill={state.drillTo}
        onFilter={state.setFilter}
        tabHref={tabHref}
      />
    )
    if (tab === 'sessions') return (
      <RumSessionsExplorer
        {...listProps}
        data={sessionsQ.data}
        loading={sessionsQ.isLoading}
        error={sessionsQ.error}
        onRetry={() => sessionsQ.refetch()}
        onExport={() => exportCsv('sessions')}
        overview={overviewQ.data}
        facets={facetsQ.data}
        rangeLabel={rangeLabel}
        quick={state.sessionFilter}
        onQuick={(value) => state.setParam('quick', value)}
        selectedId={detailOf('session')}
        onSelect={(row) => select('session', row.session_id)}
        onClose={state.closeDetail}
        onOpenFull={openFull}
        detail={sessionDetailQ.data}
        detailLoading={sessionDetailQ.isLoading}
        detailError={sessionDetailQ.error}
        onRetryDetail={() => sessionDetailQ.refetch()}
        onDrill={state.drillTo}
      />
    )
    if (tab === 'errors') return (
      <RumErrorsExplorer
        {...listProps}
        data={errorsQ.data}
        loading={errorsQ.isLoading}
        error={errorsQ.error}
        onRetry={() => errorsQ.refetch()}
        onExport={() => exportCsv('errors')}
        overview={overviewQ.data}
        compare={state.compare}
        rangeLabel={rangeLabel}
        views={topViewsQ.data?.items}
        status={state.issueStatus}
        onStatus={state.setIssueStatus}
        selectedId={detailOf('error')}
        onSelect={(row) => select('error', errorRowKey(row))}
        onClose={state.closeDetail}
        onOpenFull={openFull}
        detail={errorDetailQ.data}
        detailLoading={errorDetailQ.isLoading}
        detailError={errorDetailQ.error}
        onRetryDetail={() => errorDetailQ.refetch()}
        onIssueStatus={(input) => issueMutation.mutate(input)}
        issueUpdating={issueMutation.isPending}
        onOpenSession={(sessionId) => state.openOnTab('sessions', 'session', sessionId)}
      />
    )
    if (tab === 'resources') return (
      <RumResourcesExplorer
        {...listProps}
        data={resourcesQ.data}
        loading={resourcesQ.isLoading}
        error={resourcesQ.error}
        onRetry={() => resourcesQ.refetch()}
        onExport={() => exportCsv('resources')}
        overview={overviewQ.data}
        compare={state.compare}
        rangeLabel={rangeLabel}
        kind={state.resourceKind}
        failedOnly={state.failedOnly}
        onKind={(value) => state.setParam('kind', value)}
        onFailedOnly={(value) => state.setParam('failed', value ? '1' : '')}
        onOpen={(row) => select('resource', resourceRowKey(row))}
      />
    )
    if (tab === 'actions') return (
      <RumActionsExplorer
        {...listProps}
        data={actionsQ.data}
        loading={actionsQ.isLoading}
        error={actionsQ.error}
        onRetry={() => actionsQ.refetch()}
        onExport={() => exportCsv('actions')}
        overview={overviewQ.data}
        compare={state.compare}
        rangeLabel={rangeLabel}
        views={topViewsQ.data?.items}
        onOpen={(action) => select('action', actionRowKey(action))}
      />
    )
    if (tab === 'journeys') return (
      <RumJourneysPanel
        data={journeysQ.data}
        loading={journeysQ.isLoading}
        error={journeysQ.error}
        onRetry={() => journeysQ.refetch()}
        start={journeyStart}
        onStart={setJourneyStart}
        onFilter={state.setFilter}
        funnels={funnelsQ.data?.items}
        funnelResults={funnelResultsQ.data}
        selectedFunnel={activeFunnel}
        onSelectFunnel={setSelectedFunnel}
        onCreateFunnel={(body) => createFunnel.mutate(body)}
        onDeleteFunnel={(id) => deleteFunnel.mutate(id)}
        creatingFunnel={createFunnel.isPending}
        applications={(facetsQ.data?.application_id ?? []).map((item) => item.value).filter(Boolean)}
        overview={overviewQ.data}
        application={state.filters.application_id}
      />
    )
    if (tab === 'geo') return (
      <RumGeoPanel data={geoQ.data} loading={geoQ.isLoading} error={geoQ.error} onRetry={() => geoQ.refetch()} onFilter={state.setFilter} />
    )
    return null
  })()

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <Link className="text-xs text-primary hover:underline" to={'/apm/rum?' + catalogQuery}>RUM / Applications</Link>
            <div className="flex flex-wrap items-center gap-2.5">
              <h1 className="text-2xl font-bold tracking-tight text-text">{inventory ? 'RUM applications' : state.filters.application_id || 'Real User Monitoring'}</h1>
              {!inventory && <Pill tone={status.tone} title={lastEventAt ? `Last event received ${relativeTime(lastEventAt)}` : undefined}>{status.label}</Pill>}
              <RefreshIndicator active={anyFetching && !overviewQ.isLoading} />
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <RumRangePicker value={state.range} bounds={state.bounds} onChange={state.setRange} onCustom={state.setCustomRange} />
            {inventory ? (canOpenPath(user, '/apm/rum?tab=overview') && <Link className={BTN} to={'/apm/rum?tab=overview&' + catalogQuery}>Global Overview</Link>) : <button
              type="button"
              aria-pressed={state.compare}
              className={cn(BTN, state.compare && 'border-primary/50 bg-primary/5 text-text')}
              title={state.compare ? 'Deltas compare with the window of equal length just before. Select to turn off.' : 'Turn on deltas against the window of equal length just before'}
              onClick={() => state.setParam('compare', state.compare ? '0' : '')}
            >
              Compare: prior {rangeLabel}
            </button>}
            {canOpenPath(user, '/apm/settings') && <Link to="/apm/settings?tab=keys&create=rum" className={cn(BTN, !overviewQ.data?.totals.events && BTN_ON)}>Setup</Link>}
          </div>
        </div>
        {!inventory && <>
        <RumTabBar value={tab} onChange={state.setTab} counts={explorerCounts} />
        <RumFilterBar filters={state.filters} facets={{...facetsQ.data, ...catalogFacets(catalog.data)}} loading={facetsQ.isLoading} error={facetsQ.isError} activeCount={state.activeFilterCount} onChange={state.setFilter} onClear={state.clearFilters} onRetry={() => facetsQ.refetch()} />
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Investigations />
          <div className="flex gap-4 text-xs font-medium text-primary">
            {canOpenPath(user, tabHref('users')) && <Link to={tabHref('users')}>User Explorer</Link>}
            {canOpenPath(user, tabHref('health')) && <Link to={tabHref('health')}>Collection Health</Link>}
          </div>
        </div>
        </>}
      </header>

      {experience.isError ? <QueryErrorPanel label="RUM application data" error={experience.error} onRetry={() => experience.refetch()} /> :
        experience.isLoading && mode ? <RumPageSkeleton /> : <Workspace state={state} data={experience.data} funnel={funnelResultsQ.data} />}
      {content}

      <RumDetailDialog
        open={dialogOpen}
        kind={state.detailKind}
        selected={selected}
        sessionDetail={sessionDetailQ.data}
        sessionLoading={sessionDetailQ.isLoading}
        sessionError={sessionDetailQ.error}
        onRetrySession={() => sessionDetailQ.refetch()}
        errorDetail={errorDetailQ.data}
        errorLoading={errorDetailQ.isLoading}
        errorError={errorDetailQ.error}
        onRetryError={() => errorDetailQ.refetch()}
        onIssueStatus={(input) => issueMutation.mutate(input)}
        issueUpdating={issueMutation.isPending}
        onOpenSession={(sessionId) => state.openOnTab('sessions', 'session', sessionId)}
        onClose={closeDialog}
        onDrill={(next, viewName) => state.drillTo(next, { view_name: viewName })}
      />
    </div>
  )
}
