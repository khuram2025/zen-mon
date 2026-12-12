/**
 * The five RUM explorers (Views, Sessions, Errors, Resources, Actions): a
 * summary row, the table with its quick filters, sort and CSV export, and —
 * for views, sessions and errors — a detail panel beside the table for the
 * selected row. Every figure comes from the API; panels say so when a figure
 * is not available rather than estimating it.
 */
import { Fragment, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Loader2 } from 'lucide-react'
import { cn, formatBytes, relativeTime } from '@/lib/utils'
import { fmtCount } from '@/components/apm/viz'
import { Badge } from '@/components/ui/Badge'
import type {
  RumAction,
  RumActionSummary,
  RumError,
  RumErrorDetail,
  RumErrorStateCounts,
  RumFacets,
  RumFilters,
  RumIssueState,
  RumIssueStatus,
  RumListResponse,
  RumOverview,
  RumResource,
  RumResourceKind,
  RumResourceSummary,
  RumSession,
  RumSessionDetail,
  RumTab,
  RumTimelineEvent,
  RumVitalAttribution,
  RumView,
} from '@/types/apm'
import { StackFrames } from './RumDetailDialog'
import { QueryErrorPanel, RumCoverageNotice, RumSamplingNotice, TracePivot, rumCountLabel } from './RumUi'
import { errorNewness, isPrivateAddress, likelyCause, pointChange, VITAL_SHORT } from './insights'
import {
  BTN,
  BTN_ON,
  CardHead,
  Col,
  DASHED,
  DeltaText,
  EYEBROW,
  Finding,
  H2,
  LINK,
  ListFooter,
  MONO,
  MiniBar,
  MiniStat,
  PANEL,
  Pill,
  ROW_INTERACTIVE,
  ROW_SELECTED,
  SUB,
  ShareBar,
  SortMenu,
  StatTile,
  StateRow,
  TABLE,
  TBODY,
  TD,
  ToggleGroup,
  VitalPill,
  bandTone,
  formatVital,
  onRowKey,
  pct,
  plural,
  type Tone,
} from './RumKit'
import { formatDurationMs, isLowConfidence, parseUtc, vitalBand } from './model'

/* ── Row keys (URL detail ids) ─────────────────────────────────────────── */

export function viewRowKey(view: RumView): string {
  return [view.application_id, view.env, view.view_name].join('\u001f')
}

export function errorRowKey(error: RumError): string {
  return error.fingerprint
}

export function resourceRowKey(resource: RumResource): string {
  return [resource.application_id, resource.env, resource.view_name, resource.name, resource.method ?? '', resource.status_code ?? ''].join('\u001f')
}

export function actionRowKey(action: RumAction): string {
  return [action.application_id, action.env, action.view_name, action.action_type, action.name, action.target ?? ''].join('\u001f')
}

/* ── Issue state ───────────────────────────────────────────────────────── */

export const ISSUE_STATUS_STYLE: Record<RumIssueStatus, { label: string; variant: 'danger' | 'warning' | 'outline' | 'success' | 'info'; tone: Tone; hint: string }> = {
  new: { label: 'New', variant: 'warning', tone: 'warn', hint: 'First seen in this window and never before that within retention' },
  regressed: { label: 'Regressed', variant: 'danger', tone: 'bad', hint: 'Marked resolved, but it happened again afterwards' },
  open: { label: 'Open', variant: 'outline', tone: 'neutral', hint: 'Occurring; no lifecycle decision recorded' },
  resolved: { label: 'Resolved', variant: 'success', tone: 'good', hint: 'Marked resolved and not seen since' },
  ignored: { label: 'Ignored', variant: 'info', tone: 'neutral', hint: 'Deliberately muted; still counted in totals' },
}

export function IssueStatusBadge({ issue, className }: { issue?: RumIssueState; className?: string }) {
  const status = issue?.status ?? 'open'
  const style = ISSUE_STATUS_STYLE[status]
  return <Badge variant={style.variant} className={className} title={issue?.note ? `${style.hint}. Note: ${issue.note}` : style.hint}>{style.label}</Badge>
}

/* ── Shared pieces ─────────────────────────────────────────────────────── */

export interface ExplorerListProps<T, S = never> {
  data?: RumListResponse<T, S>
  loading: boolean
  error: unknown
  onRetry: () => void
  page: number
  pageSize: number
  onPage: (page: number) => void
  sort: string
  onSortKey: (key: string) => void
  onExport: () => void
  exporting: boolean
  filtered: boolean
}

function ExportButton({ onExport, exporting, disabled, noun }: { onExport: () => void; exporting: boolean; disabled?: boolean; noun: string }) {
  return (
    <button type="button" className={BTN} onClick={onExport} disabled={exporting || disabled} title={`Download up to 5,000 ${noun} matching the current filters as CSV`}>
      {exporting && <Loader2 className="h-4 w-4 animate-spin" aria-hidden />}
      Export CSV
    </button>
  )
}

function emptyText(filtered: boolean, noun: string) {
  return filtered ? `No ${noun} match the current range and filters.` : `No ${noun} were received in this time range.`
}

/** Duration with a thin bar against the longest on the page. */
function DurationTimeline({ ms, maxMs, tone = 'neutral' }: { ms: number | null | undefined; maxMs: number; tone?: Tone }) {
  if (ms == null || !Number.isFinite(ms) || ms <= 0) return <span className="text-muted">—</span>
  return (
    <div className="flex items-center justify-end gap-2">
      <MiniBar width={maxMs > 0 ? Math.max(4, (ms / maxMs) * 100) : 0} className="w-16 shrink-0" barClass={tone === 'warn' ? 'bg-warning' : 'bg-primary'} />
      <span className={cn(MONO, 'whitespace-nowrap')}>{formatDurationMs(ms)}</span>
    </div>
  )
}

function AsideHead({ eyebrow, title, caption, onClose }: { eyebrow: ReactNode; title: ReactNode; caption?: ReactNode; onClose: () => void }) {
  return (
    <div className="flex items-start justify-between gap-2">
      <div className="min-w-0">
        <span className={EYEBROW}>{eyebrow}</span>
        <div className="break-words text-lg font-semibold text-text">{title}</div>
        {caption && <div className={SUB}>{caption}</div>}
      </div>
      <button type="button" className={BTN} aria-label="Close detail" onClick={onClose}>Close</button>
    </div>
  )
}

const ASIDE = cn(PANEL, 'flex min-w-0 flex-[1.3_1_21rem] flex-col gap-3.5 self-start p-[18px] lg:sticky lg:top-4')

/* ── Views ─────────────────────────────────────────────────────────────── */

const VIEW_SORTS = [
  { value: 'views', label: 'Views' }, { value: 'sessions', label: 'Sessions' }, { value: 'lcp_p75', label: 'LCP' },
  { value: 'inp_p75', label: 'INP' }, { value: 'cls_p75', label: 'CLS' }, { value: 'error_session_rate', label: 'Error sessions' }, { value: 'last_seen', label: 'Last seen' },
]

export interface ViewFocus {
  /** Errors on the selected view (most frequent first). */
  errors?: RumError[]
  /** Attribution of the selected view (vitals endpoint filtered to it). */
  attribution?: Partial<Record<'lcp' | 'inp' | 'cls', RumVitalAttribution[]>>
  /** Long tasks on the selected view. */
  actions?: RumActionSummary | null
  loading?: boolean
}

export function RumViewsExplorer(props: ExplorerListProps<RumView> & {
  overview?: RumOverview
  facets?: Partial<RumFacets>
  selectedId: string
  onSelect: (row: RumView) => void
  onClose: () => void
  onOpenFull: () => void
  focus: ViewFocus
  onOpenError: (row: RumError) => void
  onDrill: (tab: RumTab, filters: Partial<RumFilters>) => void
  onFilter: (key: keyof RumFilters, value: string) => void
  tabHref: (tab: RumTab) => string
}) {
  const items = props.data?.items ?? []
  const selected = items.find((row) => viewRowKey(row) === props.selectedId)
  const maxViews = Math.max(1, ...items.map((row) => row.views))
  const pageViews = props.overview?.totals.views
  return (
    <section className="flex flex-wrap items-start gap-3">
      <div className="flex min-w-0 flex-[3_1_38rem] flex-col gap-3">
        <div className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
          <CardHead
            title={`${rumCountLabel(props.data?.total, 'routes')}${pageViews != null ? ` · ${plural(pageViews, 'page view')}` : ''}`}
            caption="Vitals are p75. A small n marks a low sample. Select a row for detail."
            actions={<><SortMenu value={props.sort} options={VIEW_SORTS} onChange={props.onSortKey} /><ExportButton onExport={props.onExport} exporting={props.exporting} disabled={!props.data?.total} noun="routes" /></>}
          />
          <RumCoverageNotice coverage={props.data?.coverage} />
          {props.error ? <div className="p-3"><QueryErrorPanel label="view analytics" error={props.error} onRetry={props.onRetry} /></div> : (
            <table className={TABLE}>
              <thead><tr>
                <Col style={{ width: '25%' }}>View</Col><Col right style={{ width: '15%' }}>Views</Col><Col right style={{ width: '9%' }}>Sessions</Col>
                <Col right style={{ width: '11%' }}>LCP</Col><Col right style={{ width: '11%' }}>INP</Col><Col right style={{ width: '10%' }}>CLS</Col>
                <Col right style={{ width: '11%' }}>Error sessions</Col><Col right style={{ width: '8%' }}>Last seen</Col>
              </tr></thead>
              <tbody className={TBODY}>
                {props.loading && <StateRow columns={8}>Loading views…</StateRow>}
                {!props.loading && !items.length && <StateRow columns={8}>{emptyText(props.filtered, 'views')}</StateRow>}
                {items.map((view) => {
                  const key = viewRowKey(view)
                  const isSelected = key === props.selectedId
                  const rate = view.error_session_rate
                  const errors = view.error_count ?? view.errors
                  return (
                    <tr key={key} tabIndex={0} aria-selected={isSelected} aria-label={`Open view ${view.view_name || '/'}`} className={cn(ROW_INTERACTIVE, isSelected && ROW_SELECTED)} onClick={() => props.onSelect(view)} onKeyDown={(event) => onRowKey(event, () => props.onSelect(view))}>
                      <th scope="row" className={TD}><span className={cn(MONO, 'break-all font-semibold')}>{view.view_name || '/'}</span></th>
                      <td className={TD}><div className="flex items-center justify-end gap-2"><MiniBar width={(view.views / maxViews) * 100} className="w-16" /><span className={MONO}>{fmtCount(view.views)}</span></div></td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(view.sessions)}</td>
                      <td className={cn(TD, 'text-right')}><VitalPill name="lcp" value={view.lcp_p75} samples={view.lcp_samples} showSamples /></td>
                      <td className={cn(TD, 'text-right')}><VitalPill name="inp" value={view.inp_p75} samples={view.inp_samples} showSamples /></td>
                      <td className={cn(TD, 'text-right')}><VitalPill name="cls" value={view.cls_p75} samples={view.cls_samples} showSamples /></td>
                      <td className={cn(TD, 'text-right')}>
                        {(rate ?? 0) > 0
                          ? <><Pill tone="bad" mono>{pct((rate ?? 0) * 100, 1)}</Pill><div className={SUB}>{plural(errors, 'error')}</div></>
                          : <span className={cn(MONO, 'text-text2')}>{rate == null ? '—' : '0%'}</span>}
                      </td>
                      <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{view.last_seen ? relativeTime(view.last_seen) : '—'}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          )}
          <ListFooter page={props.page} pageSize={props.pageSize} total={props.data?.total ?? 0} noun="routes" onPage={props.onPage} />
        </div>
        <WhoIsViewing facets={props.facets} events={props.overview?.totals.events ?? 0} onFilter={props.onFilter} tabHref={props.tabHref} />
      </div>
      {selected && <ViewAside view={selected} {...props} slowestLcp={Math.max(0, ...items.map((row) => row.lcp_p75 ?? 0))} />}
    </section>
  )
}

function WhoIsViewing({ facets, events, onFilter, tabHref }: { facets?: Partial<RumFacets>; events: number; onFilter: (key: keyof RumFilters, value: string) => void; tabHref: (tab: RumTab) => string }) {
  const share = (count: number) => (events > 0 ? `${Math.round((count / events) * 100)}%` : '—')
  const bars = (key: 'browser' | 'browser_version', limit: number) => (facets?.[key] ?? []).filter((item) => item.value).slice(0, limit)
  const list = (key: 'os' | 'device_type') => (facets?.[key] ?? []).filter((item) => item.value).slice(0, 3)
  const clients = (facets?.client_ip ?? []).filter((item) => item.value)
  const BarRow = ({ k, value, count, filter }: { k: string; value: string; count: number; filter: keyof RumFilters }) => (
    <button type="button" onClick={() => onFilter(filter, value)} className="grid grid-cols-[5rem_1fr_2.5rem] items-center gap-2 rounded text-left text-xs hover:bg-surface2/60" aria-label={`Filter by ${k} ${value}`}>
      <span className="truncate">{value}</span>
      <MiniBar width={events > 0 ? (count / events) * 100 : 0} />
      <span className={cn(MONO, 'text-right text-text2')}>{share(count)}</span>
    </button>
  )
  return (
    <div className={cn(PANEL, 'flex flex-col gap-3 px-[18px] py-4')}>
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h2 className={H2}>Who is viewing</h2>
        <span className={SUB}>Share of {fmtCount(events)} events · select a value to filter</span>
      </div>
      <div className="grid gap-5 [grid-template-columns:repeat(auto-fit,minmax(min(100%,12.5rem),1fr))]">
        <div className="flex flex-col gap-1.5"><span className={EYEBROW}>Browser</span>{bars('browser', 4).map((item) => <BarRow key={item.value} k="browser" value={item.value} count={item.count} filter="browser" />)}{!bars('browser', 1).length && <span className="text-xs text-muted">Not reported</span>}</div>
        <div className="flex flex-col gap-1.5"><span className={EYEBROW}>Browser version</span>{bars('browser_version', 3).map((item) => <BarRow key={item.value} k="browser version" value={item.value} count={item.count} filter="browser_version" />)}{!bars('browser_version', 1).length && <span className="text-xs text-muted">Not reported</span>}</div>
        <div className="flex flex-col gap-1.5">
          <span className={EYEBROW}>Operating system</span>
          {list('os').map((item) => <button key={item.value} type="button" className="text-left text-xs hover:underline" onClick={() => onFilter('os', item.value)}>{item.value} <span className={cn(MONO, 'text-text2')}>{share(item.count)}</span></button>)}
          <span className={cn(EYEBROW, 'mt-1.5')}>Device</span>
          {list('device_type').map((item) => <button key={item.value} type="button" className="text-left text-xs capitalize hover:underline" onClick={() => onFilter('device_type', item.value)}>{item.value} <span className={cn(MONO, 'text-text2')}>{share(item.count)}</span></button>)}
        </div>
        <div className="flex flex-col gap-1.5">
          <span className={EYEBROW}>Top client</span>
          {clients[0] ? <button type="button" className="text-left text-xs hover:underline" onClick={() => onFilter('client_ip', clients[0].value)}><span className={MONO}>{clients[0].value}</span> <span className={cn(MONO, 'text-text2')}>{share(clients[0].count)}</span></button> : <span className="text-xs text-muted">Not reported</span>}
          {clients.length > 0 && <Link to={tabHref('geo')} className={cn(LINK, 'text-xs')}>All {plural(clients.length, 'client')}{clients.length >= 200 ? '+' : ''} by network</Link>}
        </div>
      </div>
    </div>
  )
}

const VITAL_TILE: Record<Tone, string> = {
  good: 'bg-success/10 text-success-fg',
  warn: 'bg-warning/15 text-warning-fg',
  bad: 'bg-danger/10 text-danger-fg',
  neutral: 'bg-surface2 text-text2',
}
const BAND_LABEL = { good: 'good', 'needs-improvement': 'fair', poor: 'poor', 'no-data': 'no data' } as const

function ViewAside({ view, focus, overview, onClose, onOpenFull, onOpenError, onDrill, slowestLcp, tabHref }: {
  view: RumView
  focus: ViewFocus
  overview?: RumOverview
  onClose: () => void
  onOpenFull: () => void
  onOpenError: (row: RumError) => void
  onDrill: (tab: RumTab, filters: Partial<RumFilters>) => void
  slowestLcp: number
  tabHref: (tab: RumTab) => string
}) {
  const findings: ReactNode[] = []
  const errorSessions = view.error_sessions ?? Math.round((view.error_session_rate ?? 0) * view.sessions)
  const topError = focus.errors?.[0]
  if (errorSessions > 0 || topError) {
    findings.push(
      <Finding key="errors" tone="bad" title={errorSessions > 0 ? `${errorSessions} of ${plural(view.sessions, 'session')} threw an error` : 'Errors on this view'}
        action={topError && <button type="button" className={cn(LINK, 'self-start text-xs')} onClick={() => onOpenError(topError)}>Open error group</button>}>
        {topError ? <>{topError.error_type ? `${topError.error_type}: ` : ''}{topError.message}. First seen {relativeTime(topError.issue?.first_seen_ever || topError.first_seen)}.</> : null}
      </Finding>,
    )
  }
  const lcpBand = vitalBand('lcp', view.lcp_p75)
  const lcpRow = focus.attribution?.lcp?.find((row) => row.view_name === view.view_name)
  if (lcpBand === 'needs-improvement' || lcpBand === 'poor') {
    findings.push(
      <Finding key="lcp" tone={lcpBand === 'poor' ? 'bad' : 'warn'} title={view.lcp_p75 != null && view.lcp_p75 >= slowestLcp ? 'Slowest paint in the app' : `Paint is ${BAND_LABEL[lcpBand]} at ${formatVital('lcp', view.lcp_p75)}`}>
        {lcpRow ? <>LCP element <span className={MONO}>{lcpRow.element}</span>{lcpRow.detail ? <> waits for <span className={MONO}>{lcpRow.detail.split('/').filter(Boolean).pop()}</span></> : ' is part of the document'}.</> : 'No LCP element was attributed on this view.'}
      </Finding>,
    )
  }
  const tasks = focus.actions?.long_tasks ?? 0
  if (tasks > 0) {
    const all = overview?.totals.long_tasks ?? 0
    findings.push(
      <Finding key="tasks" tone="warn" title={`${plural(tasks, 'long task')}${focus.actions?.long_task_p75 != null ? `, ${formatDurationMs(focus.actions.long_task_p75)} at p75` : ''}`}
        action={<button type="button" className={cn(LINK, 'self-start text-xs')} onClick={() => onDrill('actions', { view_name: view.view_name })}>Open long tasks</button>}>
        {all > 0 && tasks <= all ? `${Math.round((tasks / all) * 100)}% of all long tasks in this window block the main thread here.` : null}
      </Finding>,
    )
  }
  const clsBand = vitalBand('cls', view.cls_p75)
  const clsRow = focus.attribution?.cls?.find((row) => row.view_name === view.view_name && vitalBand('cls', row.p75) !== 'good')
  if (clsRow || clsBand === 'needs-improvement' || clsBand === 'poor') {
    const band = clsRow ? vitalBand('cls', clsRow.p75) : clsBand
    findings.push(
      <Finding key="cls" tone={band === 'poor' ? 'bad' : 'warn'} title={clsRow ? `An element shifts ${formatVital('cls', clsRow.p75)}` : `Layout shift is ${BAND_LABEL[clsBand]} at ${formatVital('cls', view.cls_p75)}`}>
        {clsRow ? <><span className={MONO}>{clsRow.element}</span> moved on {plural(clsRow.count, 'view')}{clsRow.poor_pct === 100 ? ', all in the poor band' : (clsRow.poor_pct ?? 0) > 0 ? `, ${Math.round(clsRow.poor_pct ?? 0)}% in the poor band` : ''}.</> : 'No shifting element was attributed on this view.'}
      </Finding>,
    )
  }
  return (
    <aside aria-label="Selected view" className={ASIDE}>
      <AsideHead eyebrow="Selected view" title={<span className={MONO}>{view.view_name || '/'}</span>} caption={`${plural(view.views, 'view')} · ${plural(view.sessions, 'session')} · last seen ${view.last_seen ? relativeTime(view.last_seen) : 'unknown'}`} onClose={onClose} />
      <div className="grid grid-cols-3 gap-2">
        {(['lcp', 'inp', 'cls'] as const).map((name) => {
          const value = view[`${name}_p75`]
          const samples = view[`${name}_samples`]
          const band = vitalBand(name, value)
          const tone = bandTone(band)
          return (
            <div key={name} className={cn('rounded-lg p-2.5', VITAL_TILE[tone])} title={isLowConfidence(samples) && samples > 0 ? 'Low sample: a single visit can move this figure.' : undefined}>
              <div className="text-2xs font-semibold uppercase tracking-wider">{VITAL_SHORT[name]}</div>
              <div className={cn(MONO, 'text-lg font-semibold')}>{formatVital(name, value)}</div>
              <div className="text-xs">{BAND_LABEL[band]}{band !== 'no-data' ? ` · n=${samples}` : ''}</div>
            </div>
          )
        })}
      </div>
      <div className="flex flex-col gap-2.5">
        <span className={EYEBROW}>Why this view is flagged</span>
        {focus.loading && !findings.length ? <span className="text-xs text-muted">Reading the view's errors, elements and long tasks…</span>
          : findings.length ? findings : <span className="text-sm text-text2">Nothing stands out on this view: its vitals are good, no session threw an error and no long task was recorded.</span>}
      </div>
      <div className="flex flex-wrap gap-2 border-t border-border/60 pt-3.5">
        <Link to={tabHref('sessions')} className={BTN} onClick={(event) => { event.preventDefault(); onDrill('sessions', { view_name: view.view_name }) }}>{plural(view.sessions, 'session')}</Link>
        <Link to={tabHref('resources')} className={BTN} onClick={(event) => { event.preventDefault(); onDrill('resources', { view_name: view.view_name }) }}>Resources</Link>
        <Link to={tabHref('web-vitals')} className={BTN} onClick={(event) => { event.preventDefault(); onDrill('web-vitals', { view_name: view.view_name }) }}>Vitals</Link>
        <button type="button" className={BTN} onClick={onOpenFull}>Full detail</button>
      </div>
    </aside>
  )
}

/* ── Sessions ──────────────────────────────────────────────────────────── */

const SESSION_SORTS = [
  { value: 'last_seen', label: 'Last seen' }, { value: 'started_at', label: 'Started' }, { value: 'duration_ms', label: 'Duration' },
  { value: 'views', label: 'Views' }, { value: 'actions', label: 'Actions' }, { value: 'errors', label: 'Errors' }, { value: 'long_tasks', label: 'Long tasks' },
]

function shortId(id: string) {
  const parts = id.split('-')
  return parts.length >= 2 ? `${parts[0]}-${parts[1]}` : id.slice(0, 13)
}

function clientLabel(row: { browser?: string; browser_version?: string; os?: string }) {
  const browser = [row.browser, row.browser_version?.split('.')[0]].filter(Boolean).join(' ')
  return [browser, row.os].filter(Boolean).join(' · ') || 'Unknown client'
}

export function RumSessionsExplorer(props: ExplorerListProps<RumSession> & {
  overview?: RumOverview
  facets?: Partial<RumFacets>
  rangeLabel: string
  quick: '' | 'errors' | 'trace' | 'long'
  onQuick: (value: '' | 'errors' | 'trace' | 'long') => void
  selectedId: string
  onSelect: (row: RumSession) => void
  onClose: () => void
  onOpenFull: () => void
  detail?: RumSessionDetail
  detailLoading?: boolean
  detailError?: unknown
  onRetryDetail?: () => void
  onDrill: (tab: RumTab, filters: Partial<RumFilters>) => void
}) {
  const items = props.data?.items ?? []
  const selected = items.find((row) => row.session_id === props.selectedId) ?? (props.detail?.session.session_id === props.selectedId ? props.detail.session : undefined)
  const totals = props.overview?.totals
  const sessions = totals?.sessions ?? 0
  const withErrors = totals?.error_sessions ?? 0
  const healthy = Math.max(0, sessions - withErrors)
  const clients = (props.facets?.client_ip ?? []).filter((item) => item.value)
  const privateClients = clients.filter((item) => isPrivateAddress(item.value)).length
  const browsers = (props.facets?.browser ?? []).filter((item) => item.value)
  const browserEvents = browsers.reduce((sum, item) => sum + item.count, 0)
  const maxDuration = Math.max(1, ...items.map((row) => row.duration_ms))
  return (
    <div className="flex flex-col gap-3">
      <section aria-label="Session summary" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr))]">
        <div className={cn(PANEL, 'col-span-1 flex flex-col gap-2 px-4 py-3.5 sm:col-span-2')}>
          <div className="flex items-baseline justify-between gap-2"><span className={EYEBROW}>Session health</span><span className={SUB}>{plural(sessions, 'session')} in {props.rangeLabel}</span></div>
          <ShareBar label={`${healthy} healthy sessions, ${withErrors} with errors`} segments={[{ value: healthy, className: 'bg-success' }, { value: withErrors, className: 'bg-danger' }]} />
          <div className="flex flex-wrap justify-between gap-2 text-sm">
            <span><b className={MONO}>{fmtCount(healthy)}</b> healthy · {sessions ? pct((healthy / sessions) * 100, 1) : '—'}</span>
            <span className="text-danger-fg"><b className={MONO}>{fmtCount(withErrors)}</b> with errors · {sessions ? pct((withErrors / sessions) * 100, 1) : '—'}</span>
          </div>
        </div>
        <StatTile label="Views per session" value={sessions ? (totals!.views / sessions).toFixed(1) : '—'} caption={`${plural(totals?.views ?? 0, 'page view')} in total`} />
        <StatTile label="Unique clients" value={clients.length >= 200 ? '200+' : fmtCount(clients.length)} caption={clients.length === 0 ? 'no client address reported' : privateClients === clients.length ? 'all on private addresses' : `${fmtCount(privateClients)} on private addresses`} />
        <StatTile label="Browsers" value={fmtCount(browsers.length)} caption={browsers.slice(0, 3).map((item) => `${item.value} ${browserEvents ? Math.round((item.count / browserEvents) * 100) : 0}%`).join(' · ') || 'not reported'} />
      </section>
      <section className="flex flex-wrap items-start gap-3">
        <div className={cn(PANEL, 'min-w-0 flex-[3_1_38rem] overflow-x-auto')}>
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
            <ToggleGroup label="Quick filters" value={props.quick} onChange={props.onQuick} options={[
              { value: '', label: `All ${fmtCount(sessions)}` },
              { value: 'errors', label: `With errors ${fmtCount(withErrors)}` },
              { value: 'trace', label: 'Has backend trace' },
              { value: 'long', label: 'Longer than 1 min' },
            ]} />
            <div className="flex gap-2"><SortMenu value={props.sort} options={SESSION_SORTS} onChange={props.onSortKey} /><ExportButton onExport={props.onExport} exporting={props.exporting} disabled={!props.data?.total} noun="sessions" /></div>
          </div>
          <RumCoverageNotice coverage={props.data?.coverage} />
          {props.error ? <div className="p-3"><QueryErrorPanel label="sessions" error={props.error} onRetry={props.onRetry} /></div> : (
            <table className={TABLE}>
              <thead><tr><Col>Session</Col><Col>Client</Col><Col right>Duration</Col><Col right>Views</Col><Col right>Actions</Col><Col right>Errors</Col><Col right>Last seen</Col></tr></thead>
              <tbody className={TBODY}>
                {props.loading && <StateRow columns={7}>Loading sessions…</StateRow>}
                {!props.loading && !items.length && <StateRow columns={7}>{emptyText(props.filtered || !!props.quick, 'sessions')}</StateRow>}
                {items.map((row) => {
                  const isSelected = row.session_id === props.selectedId
                  const traced = !!(row.backend_trace_id || row.backend_trace_ids?.length)
                  return (
                    <tr key={row.session_id} tabIndex={0} aria-selected={isSelected} aria-label={`Open session ${row.session_id}`} className={cn(ROW_INTERACTIVE, isSelected && ROW_SELECTED)} onClick={() => props.onSelect(row)} onKeyDown={(event) => onRowKey(event, () => props.onSelect(row))}>
                      <th scope="row" className={TD}>
                        <span className={MONO} title={row.session_id}>{shortId(row.session_id)}</span>
                        <div className={SUB}>{row.application_id} · {row.env}{traced && <> · <span className="text-primary">trace linked</span></>}</div>
                      </th>
                      <td className={TD}>{clientLabel(row)}<div className={cn(SUB, MONO)}>{row.client_ip || '—'}</div></td>
                      <td className={TD}><DurationTimeline ms={row.duration_ms} maxMs={maxDuration} /></td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.views)}</td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.actions)}</td>
                      <td className={cn(TD, 'text-right')}><Pill tone={row.errors > 0 ? 'bad' : 'good'} mono>{fmtCount(row.errors)}</Pill></td>
                      <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(row.last_seen)}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          )}
          <ListFooter page={props.page} pageSize={props.pageSize} total={props.data?.total ?? 0} noun="sessions" onPage={props.onPage} />
        </div>
        {props.selectedId && (
          <SessionAside
            session={selected}
            detail={props.detail}
            loading={props.detailLoading}
            error={props.detailError}
            onRetry={props.onRetryDetail}
            onClose={props.onClose}
            onOpenFull={props.onOpenFull}
            onDrill={props.onDrill}
          />
        )}
      </section>
    </div>
  )
}

type TimelineTone = 'view' | 'error' | 'action' | 'paint' | 'end' | 'task'
const TIMELINE_DOT: Record<TimelineTone, string> = {
  view: 'bg-info', paint: 'bg-info', error: 'bg-danger', action: 'bg-accent', task: 'bg-warning', end: 'bg-muted2',
}

function timelineRows(detail: RumSessionDetail): Array<{ at: number; tone: TimelineTone; head: string; sub: string }> {
  const start = parseUtc(detail.session.started_at)
  const rows: Array<{ at: number; tone: TimelineTone; head: string; sub: string }> = []
  const offset = (event: RumTimelineEvent) => Math.max(0, parseUtc(event.timestamp) - start)
  for (const event of detail.timeline) {
    if (event.event_type === 'view') {
      if (event.is_final === false) continue
      rows.push({ at: offset(event), tone: 'view', head: `View ${event.view_name || '/'}`, sub: event.url || event.page_url || '' })
      const lcp = event.vitals?.lcp ?? event.lcp
      if (lcp != null && lcp > 0) rows.push({ at: offset(event) + lcp, tone: 'paint', head: 'Largest paint', sub: `LCP ${formatVital('lcp', lcp)}` })
    } else if (event.event_type === 'error') {
      rows.push({ at: offset(event), tone: 'error', head: event.error_type || 'Error', sub: event.error_message || '' })
    } else if (event.event_type === 'action') {
      const type = event.action_type === 'rage_click' ? 'Rage click' : event.action_type === 'custom' ? 'Action' : 'Click'
      rows.push({ at: offset(event), tone: 'action', head: type, sub: [event.action_name || event.name || event.target, event.backend_trace_id ? `backend trace ${event.backend_trace_id.slice(0, 10)}` : ''].filter(Boolean).join(' · ') })
    } else if (event.event_type === 'long_task') {
      rows.push({ at: offset(event), tone: 'task', head: 'Long task', sub: event.duration_ms != null ? `${formatDurationMs(event.duration_ms)} on the main thread` : '' })
    }
  }
  rows.sort((a, b) => a.at - b.at)
  const last = detail.timeline.length ? Math.max(...detail.timeline.map(offset)) : 0
  const lastView = detail.timeline[detail.timeline.length - 1]?.view_name
  rows.push({ at: Math.max(last, detail.session.duration_ms || 0), tone: 'end', head: 'Last event', sub: lastView ? `Last activity on ${lastView}` : '' })
  return rows
}

function SessionAside({ session, detail, loading, error, onRetry, onClose, onOpenFull, onDrill }: {
  session?: RumSession
  detail?: RumSessionDetail
  loading?: boolean
  error?: unknown
  onRetry?: () => void
  onClose: () => void
  onOpenFull: () => void
  onDrill: (tab: RumTab, filters: Partial<RumFilters>) => void
}) {
  const row = session ?? detail?.session
  if (!row) {
    return (
      <aside aria-label="Selected session" className={ASIDE}>
        <AsideHead eyebrow="Selected session" title="Loading…" onClose={onClose} />
        {error ? <QueryErrorPanel label="session timeline" error={error} onRetry={onRetry} /> : <span className="text-xs text-muted">Reading the session…</span>}
      </aside>
    )
  }
  const rows = detail ? timelineRows(detail) : []
  const total = Math.max(1, ...rows.map((item) => item.at))
  const shown = rows.slice(0, 10)
  const trace = row.backend_trace_id || row.backend_trace_ids?.[0]
  return (
    <aside aria-label="Selected session" className={ASIDE}>
      <AsideHead eyebrow="Selected session" title={<span className={MONO} title={row.session_id}>{shortId(row.session_id)}</span>} caption={<>{clientLabel(row)}{row.device_type ? ` ${row.device_type}` : ''}{row.client_ip ? <> · <span className={MONO}>{row.client_ip}</span></> : null}</>} onClose={onClose} />
      <div className="grid grid-cols-4 gap-2">
        <MiniStat value={formatDurationMs(row.duration_ms)} label="duration" />
        <MiniStat value={fmtCount(row.views)} label={row.views === 1 ? 'view' : 'views'} />
        <MiniStat value={fmtCount(row.actions)} label={row.actions === 1 ? 'action' : 'actions'} />
        <MiniStat value={fmtCount(row.errors)} label={row.errors === 1 ? 'error' : 'errors'} tone={row.errors > 0 ? 'bad' : 'neutral'} />
      </div>
      <div className="flex flex-col gap-2">
        <div className="flex items-baseline justify-between gap-2"><span className={EYEBROW}>Session timeline</span><span className={SUB}>offset from session start</span></div>
        {error ? <QueryErrorPanel label="session timeline" error={error} onRetry={onRetry} /> : loading || !detail ? <span className="text-xs text-muted">Loading the timeline…</span> : (
          <>
            <div className="relative h-3 rounded-full bg-surface3" role="img" aria-label={`Timeline: ${rows.filter((item) => item.tone !== 'end').map((item) => `${item.head} at ${formatDurationMs(item.at)}`).join(', ')}`}>
              {rows.map((item, index) => <span key={index} className={cn('absolute top-0 h-3 w-1 -translate-x-1/2 rounded-sm', TIMELINE_DOT[item.tone])} style={{ left: `${(item.at / total) * 100}%` }} />)}
            </div>
            <ol className="flex flex-col gap-2">
              {shown.map((item, index) => (
                <li key={index} className="grid grid-cols-[4.5rem_0.625rem_1fr] items-start gap-2">
                  <span className={cn(MONO, 'text-right text-xs text-text2')}>{formatDurationMs(item.at)}</span>
                  <span className={cn('mt-1.5 h-2.5 w-2.5 rounded-full', TIMELINE_DOT[item.tone])} aria-hidden />
                  <div className="min-w-0"><div className="font-semibold text-text">{item.head}</div>{item.sub && <div className={cn(SUB, 'break-words')}>{item.sub}</div>}</div>
                </li>
              ))}
            </ol>
            {rows.length > shown.length && <span className={SUB}>{plural(rows.length - shown.length, 'more event')} in the full detail.</span>}
          </>
        )}
      </div>
      <div className="flex flex-wrap gap-2 border-t border-border/60 pt-3.5">
        {trace && <Link className={cn(BTN, BTN_ON)} to={`/apm/traces/${trace}`}>Open backend trace {trace.slice(0, 10)}</Link>}
        {row.errors > 0 && <button type="button" className={BTN} onClick={() => onDrill('errors', { q: row.session_id })}>{plural(row.errors, 'error')}</button>}
        <button type="button" className={BTN} onClick={onOpenFull}>Full detail</button>
      </div>
    </aside>
  )
}

/* ── Errors ────────────────────────────────────────────────────────────── */

const ERROR_SORTS = [{ value: 'count', label: 'Events' }, { value: 'sessions', label: 'Sessions' }, { value: 'first_seen', label: 'First seen' }, { value: 'last_seen', label: 'Last seen' }]

export function RumErrorsExplorer(props: ExplorerListProps<RumError> & {
  overview?: RumOverview
  compare: boolean
  rangeLabel: string
  views?: RumView[]
  status: string
  onStatus: (value: string) => void
  selectedId: string
  onSelect: (row: RumError) => void
  onClose: () => void
  onOpenFull: () => void
  detail?: RumErrorDetail
  detailLoading?: boolean
  detailError?: unknown
  onRetryDetail?: () => void
  onIssueStatus: (input: { fingerprint: string; application_id: string; env: string; status: 'open' | 'resolved' | 'ignored'; note: string; release: string }) => void
  issueUpdating: boolean
  onOpenSession: (sessionId: string) => void
}) {
  const items = props.data?.items ?? []
  const counts: RumErrorStateCounts | null | undefined = props.data?.status_counts
  const selected = items.find((row) => errorRowKey(row) === props.selectedId)
  const t = props.overview?.totals
  const prevErrors = props.compare ? props.overview?.previous?.totals.errors : undefined
  const viewsWithErrors = (props.views ?? []).filter((view) => (view.error_count ?? view.errors) > 0).sort((a, b) => (b.error_count ?? b.errors) - (a.error_count ?? a.errors)).slice(0, 3)
  const stateOptions: Array<{ value: string; label: string }> = [
    { value: '', label: `All${counts ? ` ${fmtCount(counts.all)}` : ''}` },
    { value: 'new', label: `New${counts ? ` ${fmtCount(counts.new)}` : ''}` },
    ...(props.status === 'open' ? [{ value: 'open', label: `Open${counts ? ` ${fmtCount(counts.open)}` : ''}` }] : []),
    { value: 'regressed', label: `Regressed${counts ? ` ${fmtCount(counts.regressed)}` : ''}` },
    { value: 'resolved', label: `Resolved${counts ? ` ${fmtCount(counts.resolved)}` : ''}` },
    { value: 'ignored', label: `Ignored${counts ? ` ${fmtCount(counts.ignored)}` : ''}` },
  ]
  const newness = errorNewness(counts)
  return (
    <div className="flex flex-col gap-3">
      <section aria-label="Error summary" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr))]">
        <StatTile label="Error groups" value={counts ? fmtCount(counts.all) : fmtCount(props.overview?.explorer?.errors ?? 0)} caption={newness ? newness.charAt(0).toLowerCase() + newness.slice(1) : 'distinct errors'} />
        <StatTile label="Events" value={fmtCount(t?.errors ?? 0)} caption={prevErrors == null ? 'JavaScript error events' : prevErrors === 0 ? `none in the prior ${props.rangeLabel}` : `${fmtCount(prevErrors)} in the prior ${props.rangeLabel}`} />
        <StatTile label="Sessions affected" value={props.overview?.rates.error_session_rate == null ? '—' : pct(props.overview.rates.error_session_rate * 100, 1)} tone={(t?.error_sessions ?? 0) > 0 ? 'bad' : 'neutral'} caption={`${fmtCount(t?.error_sessions ?? 0)} of ${plural(t?.sessions ?? 0, 'sampled session')}`} />
        <div className={cn(PANEL, 'col-span-1 flex flex-col gap-2 px-4 py-3.5 sm:col-span-2')}>
          <div className="flex items-baseline justify-between gap-2"><span className={EYEBROW}>Where errors happen</span><span className={SUB}>events by view</span></div>
          {viewsWithErrors.length ? (
            <>
              <ShareBar label={viewsWithErrors.map((view) => `${view.view_name}: ${view.error_count ?? view.errors} events`).join(', ')} segments={viewsWithErrors.map((view, index) => ({ value: view.error_count ?? view.errors, className: ['bg-danger', 'bg-danger/60', 'bg-danger/35'][index] }))} />
              <div className="flex flex-col gap-0.5 text-xs text-text2">
                {viewsWithErrors.map((view) => <span key={viewRowKey(view)}><span className={MONO}>{view.view_name || '/'}</span> · {plural(view.error_count ?? view.errors, 'event')} · {view.error_session_rate == null ? '—' : pct(view.error_session_rate * 100, 0)} of its sessions</span>)}
              </div>
            </>
          ) : <span className="text-sm text-text2">No view recorded a JavaScript error in this window.</span>}
        </div>
      </section>
      <section className="flex flex-wrap items-start gap-3">
        <div className={cn(PANEL, 'min-w-0 flex-[3_1_38rem] overflow-x-auto')}>
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
            <ToggleGroup label="State" value={props.status} onChange={props.onStatus} options={stateOptions} />
            <div className="flex gap-2"><SortMenu value={props.sort} options={ERROR_SORTS} onChange={props.onSortKey} /><ExportButton onExport={props.onExport} exporting={props.exporting} disabled={!props.data?.total} noun="error groups" /></div>
          </div>
          <RumCoverageNotice coverage={props.data?.coverage} />
          <RumSamplingNotice sampling={props.data?.sampling} />
          {props.error ? <div className="p-3"><QueryErrorPanel label="browser errors" error={props.error} onRetry={props.onRetry} /></div> : (
            <table className={TABLE}>
              <thead><tr><Col style={{ width: '40%' }}>Error</Col><Col>State</Col><Col>View</Col><Col right>Events</Col><Col right>Sessions</Col><Col right>First</Col><Col right>Last</Col></tr></thead>
              <tbody className={TBODY}>
                {props.loading && <StateRow columns={7}>Loading errors…</StateRow>}
                {!props.loading && !items.length && <StateRow columns={7}>{emptyText(props.filtered || !!props.status, 'error groups')}</StateRow>}
                {items.map((row) => {
                  const key = errorRowKey(row)
                  const isSelected = key === props.selectedId
                  const state = ISSUE_STATUS_STYLE[row.issue?.status ?? 'open']
                  return (
                    <tr key={key} tabIndex={0} aria-selected={isSelected} aria-label={`Open error ${row.message}`} className={cn(ROW_INTERACTIVE, isSelected && ROW_SELECTED)} onClick={() => props.onSelect(row)} onKeyDown={(event) => onRowKey(event, () => props.onSelect(row))}>
                      <th scope="row" className={TD}>
                        {row.error_type && <Pill tone="bad">{row.error_type}</Pill>}
                        <div className="mt-0.5 break-words font-semibold text-text">{row.message || 'Unknown error'}</div>
                        {row.source && <div className={cn(SUB, MONO, 'break-all')}>{row.source.replace(/^https?:\/\//, '')}</div>}
                      </th>
                      <td className={TD}><Pill tone={state.tone} title={state.hint}>{state.label}</Pill></td>
                      <td className={cn(TD, MONO, 'break-all')}>{row.view_name || '/'}</td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.count)}</td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.sessions)}</td>
                      <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(row.issue?.first_seen_ever || row.first_seen)}</td>
                      <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(row.last_seen)}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          )}
          <ListFooter page={props.page} pageSize={props.pageSize} total={props.data?.total ?? 0} noun="error groups" onPage={props.onPage} />
          <div className={cn(SUB, 'px-4 pb-3')}>Errors are kept even when their session is outside the sample. Session impact uses sampled sessions only.</div>
        </div>
        {selected && <ErrorAside {...props} error={selected} />}
      </section>
    </div>
  )
}

function ErrorAside({ error, detail, detailLoading, detailError, onRetryDetail, views, onClose, onOpenFull, onIssueStatus, issueUpdating, onOpenSession }: {
  error: RumError
  detail?: RumErrorDetail
  detailLoading?: boolean
  detailError?: unknown
  onRetryDetail?: () => void
  views?: RumView[]
  onClose: () => void
  onOpenFull: () => void
  onIssueStatus: (input: { fingerprint: string; application_id: string; env: string; status: 'open' | 'resolved' | 'ignored'; note: string; release: string }) => void
  issueUpdating: boolean
  onOpenSession: (sessionId: string) => void
}) {
  const issue = detail?.issue ?? error.issue
  const status = issue?.status ?? 'open'
  const stored = issue?.stored_status ?? 'open'
  const view = (views ?? []).find((row) => row.view_name === error.view_name && row.application_id === error.application_id)
  const share = view && view.sessions > 0 ? error.sessions / view.sessions : null
  const cause = likelyCause(error.message, error.error_type)
  const firstSeen = issue?.first_seen_ever || error.first_seen
  const lastAgo = relativeTime(error.last_seen)
  const sameMoment = Math.abs(parseUtc(error.last_seen) - parseUtc(error.first_seen)) < 60_000
  const actions: Array<{ status: 'open' | 'resolved' | 'ignored'; label: string }> = [
    ...(stored !== 'resolved' || status === 'regressed' ? [{ status: 'resolved' as const, label: 'Resolve' }] : []),
    ...(stored !== 'ignored' ? [{ status: 'ignored' as const, label: 'Ignore' }] : []),
    ...(stored !== 'open' ? [{ status: 'open' as const, label: 'Reopen' }] : []),
  ]
  const trace = detail?.latest.backend_trace_id || error.backend_trace_id
  return (
    <aside aria-label="Selected error" className={ASIDE}>
      <AsideHead
        eyebrow={`Selected error${error.error_type ? ` · ${error.error_type}` : ''}`}
        title={<span className="text-base">{error.message || 'Unknown error'}</span>}
        caption={<><span className={MONO}>{error.view_name || '/'}</span> · first seen {relativeTime(firstSeen)} · {sameMoment ? 'not seen since' : `last seen ${lastAgo}`}</>}
        onClose={onClose}
      />
      <div className="flex flex-wrap gap-2">
        {actions.map((action, index) => (
          <button key={action.status} type="button" className={cn(BTN, index === 0 && BTN_ON)} disabled={issueUpdating} title={ISSUE_STATUS_STYLE[action.status === 'open' ? 'open' : action.status].hint}
            onClick={() => onIssueStatus({ fingerprint: error.fingerprint, application_id: error.application_id, env: error.env, status: action.status, note: '', release: detail?.latest.service_version ?? error.service_version ?? '' })}>
            {issueUpdating && <Loader2 className="h-4 w-4 animate-spin" aria-hidden />}{action.label}
          </button>
        ))}
      </div>
      <div className="grid grid-cols-3 gap-2">
        <MiniStat value={fmtCount(error.count)} label="events" />
        <MiniStat value={fmtCount(error.sessions)} label="sessions" />
        <MiniStat value={share == null ? '—' : pct(share * 100, 0)} label={<>of <span className={MONO}>{error.view_name || '/'}</span> sessions</>} />
      </div>
      {cause && (
        <div className="flex flex-col gap-1">
          <span className={EYEBROW}>Likely cause</span>
          <div className="text-sm text-text2">{cause.map((part, index) => part.code ? <span key={index} className={MONO}>{part.text}</span> : <Fragment key={index}>{part.text}</Fragment>)}</div>
        </div>
      )}
      <div className="flex flex-col gap-1.5">
        <span className={EYEBROW}>Stack trace</span>
        {detailError ? <QueryErrorPanel label="error detail" error={detailError} onRetry={onRetryDetail} /> : detailLoading || !detail ? <span className="text-xs text-muted">Loading the stack…</span> : detail.symbolication.resolved === 0 && detail.latest.stack ? (
          <div className="rounded-lg border border-warning/35 bg-warning/5 px-3 py-2.5 text-xs text-text2">
            <div className="font-semibold text-text">Frames are minified</div>
            Upload source maps for {detail.symbolication.release ? <>release <span className={MONO}>{detail.symbolication.release}</span></> : 'this release'} to see the original file, function and line for each frame.
            <div className="mt-2"><Link className={BTN} to="/apm/settings?tab=maps">Upload source maps</Link></div>
          </div>
        ) : <StackFrames detail={detail} />}
      </div>
      <div className="flex flex-col gap-1.5">
        <span className={EYEBROW}>Affected sessions</span>
        {detail?.recent_sessions?.length ? detail.recent_sessions.slice(0, 5).map((session) => (
          <div key={session.session_id} className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <button type="button" className={cn(LINK, MONO, 'text-sm')} onClick={() => onOpenSession(session.session_id)} title={session.session_id}>{shortId(session.session_id)}</button>
              <div className={SUB}>{[session.browser, session.view_name].filter(Boolean).join(' · ')}{session.count > 1 ? ` · ${session.count} events` : ''}</div>
            </div>
            <span className={cn(SUB, 'whitespace-nowrap')}>{relativeTime(session.last_seen)}</span>
          </div>
        )) : <span className="text-xs text-muted">{detailLoading ? 'Loading…' : 'No sampled session recorded this error.'}</span>}
        <span className={SUB}>{trace ? <>Backend trace: <TracePivot traceId={trace} compact /></> : 'Backend trace: none linked to this error.'}</span>
      </div>
      <div className="border-t border-border/60 pt-3.5"><button type="button" className={BTN} onClick={onOpenFull}>Full detail and notes</button></div>
    </aside>
  )
}

/* ── Resources ─────────────────────────────────────────────────────────── */

const RESOURCE_SORTS = [{ value: 'count', label: 'Requests' }, { value: 'failed_count', label: 'Failed' }, { value: 'duration_p75', label: 'Duration' }, { value: 'size_avg', label: 'Size' }, { value: 'last_seen', label: 'Last seen' }]
/** Singular and plural nouns for the heaviest-view summary. */
const KIND_NOUN: Record<'css' | 'script' | 'image' | 'font' | 'api', [string, string]> = {
  css: ['stylesheet', 'stylesheets'], script: ['script', 'scripts'], image: ['image', 'images'], font: ['font', 'fonts'], api: ['fetch or XHR call', 'fetch or XHR calls'],
}
const KIND_LABEL: Record<RumResourceKind, string> = { api: 'XHR', css: 'CSS', script: 'Script', image: 'Image', font: 'Font', other: 'Other' }

function resourceKindLabel(row: RumResource): string {
  if (row.kind === 'api') return row.resource_type === 'fetch' ? 'Fetch' : 'XHR'
  return KIND_LABEL[row.kind ?? 'other']
}

function shortName(row: RumResource): string {
  const value = row.name || row.url || ''
  try {
    const parsed = new URL(value)
    return parsed.pathname.split('/').filter(Boolean).pop() || parsed.host
  } catch {
    return value.split('?')[0].split('/').filter(Boolean).pop() || value
  }
}

export function RumResourcesExplorer(props: ExplorerListProps<RumResource, RumResourceSummary> & {
  overview?: RumOverview
  compare: boolean
  rangeLabel: string
  kind: '' | RumResourceKind
  failedOnly: boolean
  onKind: (value: '' | RumResourceKind) => void
  onFailedOnly: (value: boolean) => void
  onOpen: (row: RumResource) => void
}) {
  const items = props.data?.items ?? []
  const summary = props.data?.summary
  const failedRate = summary && summary.requests > 0 ? summary.failed / summary.requests : null
  const prevRate = props.compare ? props.overview?.previous?.rates.resource_failure_rate : undefined
  const failChange = pointChange(props.overview?.rates.resource_failure_rate, prevRate)
  const timed = summary ? summary.with_duration / Math.max(summary.requests, 1) : null
  const maxDuration = Math.max(1, ...items.map((row) => row.duration_p75 ?? 0))
  const kindOptions: Array<{ value: string; label: string }> = [
    { value: 'all', label: `All${summary ? ` ${fmtCount(summary.resources)}` : ''}` },
    { value: 'api', label: 'Fetch and XHR' }, { value: 'css', label: 'CSS' }, { value: 'script', label: 'Scripts' },
    { value: 'image', label: 'Images' }, { value: 'font', label: 'Fonts' },
  ]
  const slowest = [...items].filter((row) => (row.duration_p75 ?? 0) > 0).sort((a, b) => (b.duration_p75 ?? 0) - (a.duration_p75 ?? 0))[0]
  const byView = new Map<string, RumResource[]>()
  for (const row of items) byView.set(row.view_name, [...(byView.get(row.view_name) ?? []), row])
  const heaviest = [...byView.entries()].sort((a, b) => b[1].length - a[1].length)[0]
  const noServerSplit = items.length > 0 && items.every((row) => !(row.server_samples ?? 0) && !row.backend)
  return (
    <div className="flex flex-col gap-3">
      <section aria-label="Resource summary" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr))]">
        <StatTile label="Resources" value={summary ? fmtCount(summary.resources) : '—'} caption="distinct URLs" />
        <StatTile label="Requests" value={summary ? fmtCount(summary.requests) : '—'} caption={summary && summary.resources ? `${(summary.requests / summary.resources).toFixed(1)} per resource` : 'in this window'} />
        <StatTile label="Failed" value={failedRate == null ? '—' : pct(failedRate * 100, 2)} tone={failedRate == null ? 'neutral' : failedRate > 0 ? 'bad' : 'good'} caption={failChange ? <><DeltaText text={failChange.text} tone={failChange.tone} /> vs prior {props.rangeLabel}</> : `${fmtCount(summary?.failed ?? 0)} failed requests`} />
        {summary && timed != null && timed < 0.5 ? (
          <div className="col-span-1 flex flex-col gap-1 rounded-[10px] border border-warning/35 bg-warning/5 px-4 py-3.5 sm:col-span-2">
            <span className={cn(EYEBROW, 'text-warning-fg')}>Timing detail is missing</span>
            <div className="font-semibold text-text">{timed === 0 ? 'No request reports a duration' : `Only ${pct(timed * 100, 0)} of requests report a duration`}</div>
            <div className="text-xs text-text2">The browser hides timing for cached files and for other origins that do not send <span className={MONO}>Timing-Allow-Origin</span>. Add the header on the static host to measure them.{summary.opaque > 0 ? ` ${plural(summary.opaque, 'request')} came back with every phase hidden.` : ''}</div>
          </div>
        ) : (
          <StatTile className="sm:col-span-2" label="Timing detail" value={summary ? pct((timed ?? 0) * 100, 0) : '—'} caption={summary ? `${fmtCount(summary.with_duration)} of ${plural(summary.requests, 'request')} report a duration, ${fmtCount(summary.with_size)} a size` : 'share of requests with a duration'} />
        )}
      </section>
      <section className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
          <div className="flex flex-wrap gap-1.5">
            <ToggleGroup label="Resource type" value={props.kind || 'all'} onChange={(value) => props.onKind(value === 'all' ? '' : value as RumResourceKind)} options={kindOptions} />
            <button type="button" className={cn(BTN, props.failedOnly && BTN_ON)} aria-pressed={props.failedOnly} onClick={() => props.onFailedOnly(!props.failedOnly)}>Failed only</button>
          </div>
          <div className="flex gap-2"><SortMenu value={props.sort} options={RESOURCE_SORTS} onChange={props.onSortKey} /><ExportButton onExport={props.onExport} exporting={props.exporting} disabled={!props.data?.total} noun="resources" /></div>
        </div>
        <RumCoverageNotice coverage={props.data?.coverage} />
        {props.error ? <div className="p-3"><QueryErrorPanel label="resources" error={props.error} onRetry={props.onRetry} /></div> : (
          <table className={TABLE}>
            <thead><tr><Col style={{ width: '30%' }}>Resource</Col><Col>Type</Col><Col>View</Col><Col right>Requests</Col><Col right>Failed</Col><Col right>Duration p75</Col><Col right>Avg size</Col><Col right>Last seen</Col></tr></thead>
            <tbody className={TBODY}>
              {props.loading && <StateRow columns={8}>Loading resources…</StateRow>}
              {!props.loading && !items.length && <StateRow columns={8}>{emptyText(props.filtered || !!props.kind || props.failedOnly, 'resources')}</StateRow>}
              {items.map((row) => {
                const failed = row.failed_count > 0
                const status = row.status_code
                return (
                  <tr key={resourceRowKey(row)} tabIndex={0} aria-label={`Open resource ${row.name}`} className={ROW_INTERACTIVE} onClick={() => props.onOpen(row)} onKeyDown={(event) => onRowKey(event, () => props.onOpen(row))}>
                    <th scope="row" className={TD}>
                      <div className="flex flex-wrap items-center gap-1">
                        {row.method && <Pill mono>{row.method}</Pill>}
                        {status != null && status > 0 && <Pill mono tone={status >= 400 ? 'bad' : 'good'}>{status}</Pill>}
                        <span className={cn(MONO, 'break-all')} title={row.url || row.name}>{shortName(row)}</span>
                      </div>
                      {row.kind === 'api' && row.name.includes(':') && <div className={SUB}>templated URL</div>}
                    </th>
                    <td className={TD}><Pill>{resourceKindLabel(row)}</Pill></td>
                    <td className={cn(TD, MONO, 'break-all')}>{row.view_name || '/'}</td>
                    <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.count)}</td>
                    <td className={cn(TD, MONO, 'text-right', failed && 'text-danger-fg')}>{fmtCount(row.failed_count)}</td>
                    <td className={cn(TD, 'text-right')}>{(row.duration_p75 ?? 0) > 0 ? <DurationTimeline ms={row.duration_p75} maxMs={maxDuration} /> : <Pill tone="warn">no timing</Pill>}</td>
                    <td className={cn(TD, MONO, 'text-right')}>{row.size_avg != null && row.size_avg > 0 ? formatBytes(row.size_avg) : <span className="text-muted">no data</span>}</td>
                    <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(row.last_seen)}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
        <ListFooter page={props.page} pageSize={props.pageSize} total={props.data?.total ?? 0} noun="resources" onPage={props.onPage} />
      </section>
      {items.length > 0 && (
        <section className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr))]">
          {slowest && (
            <div className={cn(PANEL, 'flex flex-col gap-1.5 p-[18px]')}>
              <h2 className={H2}>Slowest request</h2>
              <div className="flex items-baseline justify-between gap-2"><span className={cn(MONO, 'break-all')}>{slowest.method ? `${slowest.method} ` : ''}{shortName(slowest)}</span><span className={cn(MONO, 'text-lg font-semibold')}>{formatDurationMs(slowest.duration_p75)}</span></div>
              <div className={SUB}>Called {plural(slowest.count, 'time')} from <span className={MONO}>{slowest.view_name || '/'}</span>{slowest.duration_samples != null ? `, ${fmtCount(slowest.duration_samples)} with timing` : ''}. {slowest.backend_trace_id || slowest.backend ? 'A backend trace is linked.' : 'No backend trace is linked yet.'}</div>
            </div>
          )}
          {heaviest && heaviest[1].length >= 3 && (
            <div className={cn(PANEL, 'flex flex-col gap-1.5 p-[18px]')}>
              <h2 className={H2}>Heaviest view</h2>
              <span className={cn(MONO, 'break-all')}>{heaviest[0] || '/'}</span>
              <span className={SUB}>{plural(heaviest[1].length, 'resource')} in the {plural(items.length, 'row')} shown</span>
              <div className={SUB}>{(['css', 'script', 'image', 'font', 'api'] as const).map((kind) => ({ kind, n: heaviest[1].filter((row) => row.kind === kind).length })).filter((item) => item.n > 0).map((item) => plural(item.n, KIND_NOUN[item.kind][0], KIND_NOUN[item.kind][1])).join(', ')}. Bundling stylesheets and scripts cuts the requests this route makes.</div>
            </div>
          )}
          {noServerSplit && (
            <div className={cn(PANEL, 'flex flex-col gap-1.5 p-[18px]')}>
              <h2 className={H2}>Split server time</h2>
              <div className={SUB}>Send a <span className={MONO}>Server-Timing</span> header such as <span className={MONO}>app;dur=12, db;dur=4</span> so fetch and XHR rows show application and database time.</div>
              <Link to="/apm/settings?tab=start" className={cn(LINK, 'text-sm')}>Setup guide</Link>
            </div>
          )}
        </section>
      )}
    </div>
  )
}

/* ── Actions ───────────────────────────────────────────────────────────── */

const ACTION_SORTS = [{ value: 'count', label: 'Count' }, { value: 'duration_p75', label: 'Duration' }, { value: 'error_count', label: 'Errors' }, { value: 'last_seen', label: 'Last seen' }]
const ACTION_TYPE_LABEL: Record<string, string> = { click: 'Click', rage_click: 'Rage click', custom: 'Named', input: 'Input' }

export function RumActionsExplorer(props: ExplorerListProps<RumAction, RumActionSummary> & {
  overview?: RumOverview
  compare: boolean
  rangeLabel: string
  views?: RumView[]
  onOpen: (row: RumAction) => void
}) {
  const items = props.data?.items ?? []
  const summary = props.data?.summary
  const prevTasks = props.compare ? props.overview?.previous?.totals.long_tasks : undefined
  const taskChange = summary && prevTasks != null && prevTasks > 0 ? (summary.long_tasks - prevTasks) / prevTasks : null
  const byView = summary?.long_tasks_by_view ?? []
  const longest = [...byView].filter((row) => row.p75 != null).sort((a, b) => (b.p75 ?? 0) - (a.p75 ?? 0))[0]
  const maxTasks = Math.max(1, ...byView.map((row) => row.count), summary?.long_tasks_other_views ?? 0)
  const top = byView[0]
  const slowestView = [...(props.views ?? [])].filter((view) => view.lcp_p75 != null).sort((a, b) => (b.lcp_p75 ?? 0) - (a.lcp_p75 ?? 0))[0]
  return (
    <div className="flex flex-col gap-3">
      <section aria-label="Action summary" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr))]">
        <StatTile label="User interactions" value={summary ? fmtCount(summary.interactions) : '—'} caption={summary ? `${plural(summary.interaction_targets, 'distinct target')}` : 'clicks and named actions'} />
        <StatTile label="Long tasks" value={summary ? fmtCount(summary.long_tasks) : '—'} tone={(summary?.long_tasks ?? 0) > 0 ? 'warn' : 'neutral'} caption={taskChange != null ? <><DeltaText text={`${taskChange < 0 ? '▼' : '▲'} ${Math.abs(taskChange * 100).toFixed(1)}%`} tone="neutral" /> vs prior {props.rangeLabel}</> : prevTasks === 0 && props.compare ? `none in the prior ${props.rangeLabel}` : 'main-thread blocks over 50 ms'} />
        <StatTile label="Longest block, p75" value={longest?.p75 != null ? formatDurationMs(longest.p75) : '—'} caption={longest ? <>on <span className={MONO}>{longest.view_name || '/'}</span></> : 'no long task recorded'} />
        <StatTile label="Actions with errors" value={summary ? fmtCount(summary.actions_followed_by_error) : '—'} tone={(summary?.actions_followed_by_error ?? 0) > 0 ? 'bad' : 'neutral'} caption={summary ? (summary.actions_followed_by_error ? `followed by an error within ${summary.error_follow_ms / 1000} s in the same view` : 'no interaction was followed by an error') : 'interactions followed by an error'} />
      </section>
      <section className="flex flex-wrap items-start gap-3">
        <div className={cn(PANEL, 'flex min-w-0 flex-[1_1_22rem] flex-col gap-3 p-[18px]')}>
          <div>
            <h2 className={H2}>Main-thread long tasks by view</h2>
            <div className={SUB}>A long task blocks input for more than 50 ms. Bar length is the count; the figure is p75 duration.</div>
          </div>
          {props.error ? null : !summary ? <span className="text-xs text-muted">Loading long tasks…</span> : byView.length === 0 ? <span className="text-sm text-text2">No long task was recorded in this window.</span> : (
            <>
              {byView.map((row, index) => (
                <div key={row.view_name || '(none)'} className="flex flex-col gap-1">
                  <div className="flex justify-between gap-2"><span className={cn(MONO, 'break-all text-sm')}>{row.view_name || '/'}</span><span className="whitespace-nowrap text-sm"><span className={MONO}>{row.count}</span> <span className={SUB}>{row.count === 1 ? 'task' : 'tasks'} ·</span> <span className={cn(MONO, index === 0 && 'text-warning-fg')}>{row.p75 != null ? formatDurationMs(row.p75) : '—'}</span></span></div>
                  <MiniBar width={(row.count / maxTasks) * 100} height="h-2" barClass={index === 0 ? 'bg-warning' : 'bg-primary/50'} />
                </div>
              ))}
              {summary.long_tasks_other_views > 0 && (
                <div className="flex flex-col gap-1">
                  <div className="flex justify-between gap-2"><span className="text-sm">Other views</span><span className="text-sm"><span className={MONO}>{summary.long_tasks_other_views}</span> <span className={SUB}>{summary.long_tasks_other_views === 1 ? 'task' : 'tasks'}</span></span></div>
                  <MiniBar width={(summary.long_tasks_other_views / maxTasks) * 100} height="h-2" barClass="bg-primary/50" />
                </div>
              )}
              {top && summary.long_tasks > 0 && (
                <div className="rounded-lg bg-surface2/60 px-3 py-2.5 text-xs text-text2">
                  <span className="font-semibold text-text">{Math.round((top.count / summary.long_tasks) * 100)}% of long tasks are on <span className={MONO}>{top.view_name || '/'}</span>.</span>
                  {slowestView && slowestView.view_name === top.view_name ? <> It is also the route with the slowest paint, at {formatVital('lcp', slowestView.lcp_p75)}.</> : null} Start script profiling there.
                </div>
              )}
            </>
          )}
        </div>
        <div className="flex min-w-0 flex-[2_1_34rem] flex-col gap-3">
          <div className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
            <CardHead title="User interactions" caption="Clicks and named actions, grouped by target" actions={<><SortMenu value={props.sort} options={ACTION_SORTS} onChange={props.onSortKey} /><ExportButton onExport={props.onExport} exporting={props.exporting} disabled={!props.data?.total} noun="interactions" /></>} />
            <RumCoverageNotice coverage={props.data?.coverage} />
            {props.error ? <div className="p-3"><QueryErrorPanel label="user actions" error={props.error} onRetry={props.onRetry} /></div> : (
              <table className={TABLE}>
                <thead><tr><Col style={{ width: '38%' }}>Target</Col><Col>View</Col><Col right>Count</Col><Col right>Duration</Col><Col right>Errors</Col><Col right>Last seen</Col></tr></thead>
                <tbody className={TBODY}>
                  {props.loading && <StateRow columns={6}>Loading interactions…</StateRow>}
                  {!props.loading && !items.length && <StateRow columns={6}>{emptyText(props.filtered, 'interactions')}</StateRow>}
                  {items.map((action) => (
                    <tr key={actionRowKey(action)} className={ROW_INTERACTIVE} onClick={() => props.onOpen(action)}>
                      <th scope="row" className={TD}>
                        <button type="button" aria-label={`Open action ${action.name}`} className="flex flex-wrap items-center gap-1 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40" onClick={(event) => { event.stopPropagation(); props.onOpen(action) }}>
                          <Pill tone={action.action_type === 'rage_click' ? 'warn' : 'neutral'}>{ACTION_TYPE_LABEL[action.action_type] ?? action.action_type}</Pill>
                          <span className={cn(MONO, 'break-all')}>{action.action_type === 'custom' ? action.name : (action.target || action.name.replace(/^Click /, ''))}</span>
                        </button>
                      </th>
                      <td className={cn(TD, MONO, 'break-all')}>{action.view_name || '/'}</td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(action.count)}</td>
                      <td className={cn(TD, 'text-right')}>{action.duration_p75 != null && action.duration_p75 > 0 ? <span className={MONO}>{formatDurationMs(action.duration_p75)}</span> : <Pill>not timed</Pill>}</td>
                      <td className={cn(TD, MONO, 'text-right', action.error_count > 0 && 'text-danger-fg')}>{fmtCount(action.error_count)}</td>
                      <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(action.last_seen)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <ListFooter page={props.page} pageSize={props.pageSize} total={props.data?.total ?? 0} noun="targets" onPage={props.onPage} />
          </div>
          {summary && summary.custom_actions === 0 && summary.interactions > 0 && (
            <div className={cn(PANEL, 'flex flex-col gap-2 p-[18px]')}>
              <div>
                <h2 className={H2}>Targets are CSS selectors, not names</h2>
                <div className={SUB}>Selectors such as <span className={MONO}>{items.find((row) => row.target)?.target || 'div.align-right'}</span> do not say what the user did{summary.long_tasks > 0 && summary.long_tasks_with_target === 0 ? ', and long tasks carry no target at all' : ''}. Name the actions that matter and they appear here by name.</div>
              </div>
              <div className={cn(DASHED, MONO, 'px-3 py-2 text-sm')}>ZenPlusRUM.addAction(&quot;Approve request&quot;)</div>
            </div>
          )}
        </div>
      </section>
    </div>
  )
}

