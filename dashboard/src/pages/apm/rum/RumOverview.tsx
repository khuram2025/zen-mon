import { Fragment, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { fmtCount } from '@/components/apm/viz'
import { kbUrl } from '@/components/apm/KbLink'
import { regionalDate, regionalZoneLabel } from '@/lib/regionalTime'
import { cn, relativeTime } from '@/lib/utils'
import type {
  RumActionSummary,
  RumBreakdown,
  RumError,
  RumErrorStateCounts,
  RumFacetValue,
  RumFacets,
  RumFilters,
  RumIngestHealth,
  RumOverview,
  RumTab,
  RumTimeseries,
  RumVitalAttribution,
  RumView,
} from '@/types/apm'
import { QueryErrorPanel, RumExperienceCard, RumMetricCell, formatDurationMs } from './RumUi'
import {
  attentionCards,
  bottleneckSentence,
  pageLoadSummary,
  busiestStretch,
  countChange,
  errorNewness,
  fmtLimit,
  isPrivateAddress,
  pointChange,
  rankRoutesByWorstVital,
  sidePhases,
  stepLabel,
  trafficBuckets,
  viewVitals,
  vitalChange,
  VITAL_NAME,
  VITAL_SHORT,
  type AttentionCard,
} from './insights'
import {
  Col,
  DASHED,
  DeltaText,
  EYEBROW,
  H2,
  LINK,
  MONO,
  MiniBar,
  PANEL,
  Pill,
  ROW_INTERACTIVE,
  SUB,
  ShareBar,
  StatTile,
  TABLE,
  TBODY,
  TD,
  TONE_CARD,
  TONE_TEXT,
  ThresholdBar,
  VitalPill,
  bandTone,
  formatVital,
  onRowKey,
  pct,
  plural,
  type Tone,
} from './RumKit'
import { normalizeVitalDistribution, VITAL_LIMITS, vitalBand } from './model'

const CORE: Array<'lcp' | 'inp' | 'cls'> = ['lcp', 'inp', 'cls']

export interface RumOverviewProps {
  overview: RumOverview
  compare: boolean
  rangeLabel: string
  timeseries?: RumTimeseries
  timeseriesLoading?: boolean
  timeseriesError?: unknown
  onRetryTimeseries?: () => void
  health?: RumIngestHealth
  breakdown?: RumBreakdown
  breakdownError?: unknown
  onRetryBreakdown?: () => void
  /** The busiest routes (by page views), ranked here by their worst vital. */
  views?: RumView[]
  viewsLoading?: boolean
  viewsError?: unknown
  onRetryViews?: () => void
  errors?: RumError[]
  errorCounts?: RumErrorStateCounts | null
  errorsLoading?: boolean
  errorsError?: unknown
  onRetryErrors?: () => void
  actionSummary?: RumActionSummary | null
  attribution?: Partial<Record<'lcp' | 'inp' | 'cls', RumVitalAttribution[]>>
  facets?: Partial<RumFacets>
  onOpenView: (row: RumView) => void
  onOpenError: (row: RumError) => void
  onTab: (tab: RumTab) => void
  onFilter: (key: keyof RumFilters, value: string) => void
  tabHref: (tab: RumTab) => string
}

/** In-page link to another RUM section: a real link, switched in place on a plain click. */
export function TabLink({ tab, onTab, href, className, children }: { tab: RumTab; onTab: (tab: RumTab) => void; href: string; className?: string; children: ReactNode }) {
  return (
    <Link
      to={href}
      className={className ?? cn(LINK, 'text-sm')}
      onClick={(event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return
        event.preventDefault()
        onTab(tab)
      }}
    >
      {children}
    </Link>
  )
}

export function RumOverviewPanel(props: RumOverviewProps) {
  const d = props.overview
  const cards = attentionCards({
    overview: d,
    errors: props.errors,
    errorGroups: props.errorCounts?.all ?? d.explorer?.errors,
    views: props.views,
    attribution: props.attribution,
    health: props.health,
  })
  return (
    <div className="flex flex-col gap-4">
      <AttentionSection cards={cards} compare={props.compare && !!d.previous} rangeLabel={props.rangeLabel} tabHref={props.tabHref} onTab={props.onTab} />

      <section aria-label="Core Web Vitals" className="flex flex-wrap gap-3">
        <RumExperienceCard vitals={d.vitals} className="flex-[1_1_280px]" />
        {CORE.map((name) => <VitalCard key={name} name={name} overview={d} compare={props.compare} />)}
      </section>

      <VolumeTiles overview={d} compare={props.compare} errorCounts={props.errorCounts} />

      <section className="flex flex-wrap gap-3">
        <TrafficCard {...props} />
        <CollectionHealth health={props.health} />
      </section>

      <WhereTheTimeGoes breakdown={props.breakdown} error={props.breakdownError} onRetry={props.onRetryBreakdown} actionSummary={props.actionSummary} />

      <section className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,26rem),1fr))]">
        <ViewsToFix {...props} />
        <TopErrors {...props} />
      </section>

      <Audience overview={d} facets={props.facets} health={props.health} onFilter={props.onFilter} tabHref={props.tabHref} onTab={props.onTab} />

      {!!d.releases?.length && <ReleaseHealth overview={d} onFilter={props.onFilter} />}
    </div>
  )
}

/* ── What needs attention ──────────────────────────────────────────────── */

function AttentionSection({ cards, compare, rangeLabel, tabHref, onTab }: { cards: AttentionCard[]; compare: boolean; rangeLabel: string; tabHref: (tab: RumTab) => string; onTab: (tab: RumTab) => void }) {
  const caption = `Ranked by users affected · last ${rangeLabel}${compare ? ` vs prior ${rangeLabel}` : ''}`
  return (
    <section aria-label="What needs attention" className={cn(PANEL, 'flex flex-col gap-3 px-[18px] py-4')}>
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h2 className={H2}>What needs attention</h2>
        <span className={SUB}>{caption}</span>
      </div>
      {cards.length === 0 ? (
        <p className="text-sm text-text2">Nothing stands out in this window: no errored sessions, no Core Web Vital outside the good band and no events dropped by the browser SDK.</p>
      ) : (
        <div className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,17.5rem),1fr))]">
          {cards.map((card) => (
            <div key={card.key} className={cn('flex flex-col gap-1.5 rounded-lg border p-3.5', TONE_CARD[card.tone])}>
              <div className="flex justify-between gap-2">
                <Pill tone={card.tone}>{card.tag}</Pill>
                <span className={cn(MONO, 'text-sm font-semibold', TONE_TEXT[card.tone])}>{card.figure}</span>
              </div>
              <div className="text-base font-semibold text-text">{card.title}</div>
              <div className="text-sm text-text2">
                {card.body.map((part, index) => part.code ? <span key={index} className={MONO}>{part.text}</span> : <Fragment key={index}>{part.text}</Fragment>)}
              </div>
              {card.link.target === 'collection'
                ? <a href="#rum-collection" className={cn(LINK, 'text-sm')}>{card.link.label}</a>
                : <TabLink tab={card.link.target} onTab={onTab} href={tabHref(card.link.target)}>{card.link.label}</TabLink>}
            </div>
          ))}
        </div>
      )}
    </section>
  )
}

/* ── Core Web Vitals ───────────────────────────────────────────────────── */

function VitalCard({ name, overview, compare }: { name: 'lcp' | 'inp' | 'cls'; overview: RumOverview; compare: boolean }) {
  const metric = overview.vitals[name]
  const band = vitalBand(name, metric.p75)
  const shares = normalizeVitalDistribution(metric)
  const change = compare ? vitalChange(name, metric.p75, overview.previous?.vitals[name]?.p75) : null
  const share = (value: number | null) => (value == null ? '—' : `${Math.round(value)}%`)
  return (
    <div className={cn(PANEL, 'flex flex-[1_1_280px] flex-col p-[18px]')}>
      <div className="flex justify-between gap-2">
        <span className={EYEBROW}>{VITAL_SHORT[name]} p75</span>
        {change && <DeltaText text={change.text} tone={change.tone} />}
      </div>
      <div className="mt-1 flex flex-wrap items-baseline gap-2">
        <span className={cn(MONO, 'text-3xl font-semibold', TONE_TEXT[bandTone(band)])}>{formatVital(name, metric.p75)}</span>
        <span className={SUB}>{VITAL_NAME[name]}</span>
      </div>
      <ThresholdBar name={name} value={metric.p75} className="mt-4" />
      <div className="mt-1.5 flex text-2xs text-muted">
        <span className="w-1/2">Good up to {fmtLimit(name, VITAL_LIMITS[name].good)}</span>
        <span className="w-1/2 text-right">Poor over {fmtLimit(name, VITAL_LIMITS[name].poor)}</span>
      </div>
      <div className="mt-2.5 flex justify-between gap-2 border-t border-border/60 pt-2.5 text-xs text-text2">
        <span>
          <b className="text-success-fg">{share(shares.good)}</b> good · <b className="text-warning-fg">{share(shares.needsImprovement)}</b> fair · <b className="text-danger-fg">{share(shares.poor)}</b> poor
        </span>
        <span className={MONO}>n = {fmtCount(metric.samples)}</span>
      </div>
    </div>
  )
}

/* ── Volume tiles ──────────────────────────────────────────────────────── */

function VolumeTiles({ overview: d, compare, errorCounts }: { overview: RumOverview; compare: boolean; errorCounts?: RumErrorStateCounts | null }) {
  const prev = compare ? d.previous : null
  const t = d.totals
  const errorRate = d.rates.error_session_rate
  const failureRate = d.rates.resource_failure_rate
  const viewsPerSession = t.sessions > 0 ? (t.views / t.sessions).toFixed(1) : null
  const groups = errorCounts?.all ?? d.explorer?.errors
  const seenBefore = errorCounts ? errorCounts.all - errorCounts.new : null
  const delta = (change: ReturnType<typeof countChange>) => change && <DeltaText text={change.text} tone={change.tone} />
  const tiles: Array<{ label: string; value: string; tone: Tone; delta: ReactNode; caption: string }> = [
    {
      label: 'Sessions', value: fmtCount(t.sessions), tone: 'neutral',
      delta: delta(prev ? countChange(t.sessions, prev.totals.sessions, { neutral: true }) : null),
      caption: viewsPerSession ? `${viewsPerSession} views per session` : 'No sessions in this window',
    },
    {
      label: 'Page views', value: fmtCount(t.views), tone: 'neutral',
      delta: delta(prev ? countChange(t.views, prev.totals.views, { neutral: true }) : null),
      caption: `${fmtCount(t.events)} collected events`,
    },
    {
      label: 'Errored sessions', value: errorRate == null ? '—' : pct(errorRate * 100, 1), tone: (errorRate ?? 0) > 0 ? 'bad' : 'good',
      delta: delta(prev ? pointChange(errorRate, prev.rates.error_session_rate) : null),
      caption: `${plural(t.error_sessions, 'session')} with an error`,
    },
    {
      label: 'JS errors', value: fmtCount(t.errors), tone: t.errors > 0 ? 'bad' : 'good',
      delta: delta(prev ? countChange(t.errors, prev.totals.errors, { lowerIsBetter: true }) : null),
      caption: groups == null
        ? 'error events'
        : `${plural(groups, 'group')}${seenBefore == null || groups === 0 ? '' : seenBefore === 0 ? ', none seen before' : `, ${fmtCount(seenBefore)} seen before`}`,
    },
    {
      label: 'Failed resources', value: failureRate == null ? '—' : pct(failureRate * 100, 2), tone: failureRate == null ? 'neutral' : failureRate > 0.05 ? 'bad' : failureRate > 0 ? 'warn' : 'good',
      delta: delta(prev ? pointChange(failureRate, prev.rates.resource_failure_rate) : null),
      caption: `of ${plural(t.resources, 'request')}`,
    },
    {
      label: 'Long tasks', value: fmtCount(t.long_tasks), tone: t.long_tasks > 0 ? 'warn' : 'good',
      delta: delta(prev ? countChange(t.long_tasks, prev.totals.long_tasks, { neutral: true }) : null),
      caption: `${plural(t.actions, 'user interaction')} recorded`,
    },
  ]
  return (
    <section aria-label="Volume" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,12.5rem),1fr))]">
      {tiles.map((tile) => <StatTile key={tile.label} label={tile.label} value={tile.value} tone={tile.tone} delta={tile.delta} caption={tile.caption} />)}
    </section>
  )
}

/* ── Traffic and errors ────────────────────────────────────────────────── */

function clock(at: number) {
  return regionalDate(new Date(at), 'time', undefined, { hour: '2-digit', minute: '2-digit' })
}
function dayClock(at: number) {
  return regionalDate(new Date(at), 'datetime', undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

function TrafficCard(props: RumOverviewProps) {
  const range = props.overview.window
  const { step, buckets } = trafficBuckets(props.timeseries, range?.from, range?.to)
  const max = Math.max(1, ...buckets.map((bucket) => bucket.views + bucket.errors))
  const top = Math.max(2, Math.ceil(max / 2) * 2)
  const stretch = busiestStretch(buckets)
  const stepMs = step * 1000
  const groups = props.errorCounts?.all ?? 0
  const errorsInStretch = stretch && props.errors && props.errorCounts && props.errors.length >= groups
    ? props.errors.filter((row) => {
      const first = Date.parse(row.issue?.first_seen_ever || row.first_seen)
      return first >= stretch.from && first < stretch.to + stepMs
    }).length
    : null
  const ticks = buckets.length > 1 ? [0, 0.25, 0.5, 0.75, 1].map((f) => Math.round(f * (buckets.length - 1))) : [0]
  const unit = step ? stepLabel(step) : 'hour'
  const totalViews = buckets.reduce((sum, bucket) => sum + bucket.views, 0)
  const totalErrors = buckets.reduce((sum, bucket) => sum + bucket.errors, 0)
  return (
    <div className={cn(PANEL, 'flex min-w-0 flex-[2_1_560px] flex-col gap-3 p-[18px]')}>
      <div className="flex flex-wrap justify-between gap-3">
        <div>
          <h2 className={H2}>Traffic and errors by {unit}</h2>
          <div className={SUB}>Page views per {unit} with JavaScript errors stacked on top · {regionalZoneLabel()}</div>
        </div>
        <div className="flex items-center gap-3.5 text-xs text-text2">
          <span className="inline-flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm bg-primary" aria-hidden />Page views</span>
          <span className="inline-flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm bg-danger" aria-hidden />JS errors</span>
        </div>
      </div>
      {props.timeseriesError ? (
        <QueryErrorPanel label="RUM traffic" error={props.timeseriesError} onRetry={props.onRetryTimeseries} />
      ) : props.timeseriesLoading || !buckets.length ? (
        <div className="h-[190px] animate-pulse rounded-lg bg-surface2/60" aria-label="Loading traffic" />
      ) : (
        <div className="flex gap-2">
          <div className={cn(MONO, 'flex h-[190px] flex-col justify-between text-right text-2xs text-muted')} aria-hidden>
            <span>{top}</span><span>{top / 2}</span><span>0</span>
          </div>
          <div className="min-w-0 flex-1">
            <div
              role="img"
              aria-label={`${fmtCount(totalViews)} page views and ${fmtCount(totalErrors)} JavaScript errors, one bar per ${unit}`}
              className="relative flex h-[190px] items-end gap-1 border-b border-border-strong"
            >
              <div className="pointer-events-none absolute inset-x-0 top-1/2 border-t border-border/60" aria-hidden />
              {buckets.map((bucket) => (
                <div key={bucket.start} className="relative flex h-full min-w-0 flex-1 flex-col items-stretch justify-end" title={`${dayClock(bucket.start)} · ${bucket.views} page views · ${bucket.errors} JS errors`}>
                  {bucket.errors > 0 && <span className={cn(MONO, 'text-center text-2xs font-semibold text-danger-fg')}>{bucket.errors}</span>}
                  {bucket.errors > 0 && <div className="rounded-t-[3px] bg-danger" style={{ height: `${(bucket.errors / top) * 170}px` }} />}
                  <div className={cn('bg-primary', bucket.errors === 0 && 'rounded-t-[3px]')} style={{ height: `${(bucket.views / top) * 170}px` }} />
                </div>
              ))}
            </div>
            <div className={cn(MONO, 'mt-1.5 flex justify-between text-2xs text-muted')} aria-hidden>
              {ticks.map((index, i) => <span key={i}>{i === 0 || i === ticks.length - 1 ? dayClock(buckets[index].start) : clock(buckets[index].start)}</span>)}
            </div>
          </div>
        </div>
      )}
      {stretch && (
        <div className="text-xs text-text2">
          Activity is concentrated between {clock(stretch.from)} and {clock(stretch.to + stepMs)}
          {stretch.share < 0.95 ? ` (${Math.round(stretch.share * 100)}% of page views)` : ''}.
          {errorsInStretch != null && groups > 0 && errorsInStretch > 0 && (
            errorsInStretch === groups
              ? ` ${groups === 1 ? 'The error group' : groups === 2 ? 'Both error groups' : `All ${groups} error groups`} first appeared in that window.`
              : ` ${errorsInStretch} of ${groups} error groups first appeared in that window.`
          )}
        </div>
      )}
    </div>
  )
}

/* ── Collection health ─────────────────────────────────────────────────── */

export function CollectionHealth({ health }: { health?: RumIngestHealth }) {
  const accepted = health?.accepted ?? 0
  const rejected = health?.rejected ?? 0
  const dropped = health?.dropped ?? 0
  const total = accepted + dropped
  const droppedShare = total > 0 ? dropped / total : 0
  const pill: { tone: Tone; text: string } = !health
    ? { tone: 'neutral', text: 'Checking' }
    : dropped > 0
      ? { tone: 'warn', text: `${(droppedShare * 100).toFixed(2)}% dropped` }
      : health.status === 'healthy'
        ? { tone: 'good', text: 'Healthy' }
        : health.status === 'no_data'
          ? { tone: 'neutral', text: 'No data' }
          : { tone: 'warn', text: 'Degraded' }
  const rows: Array<[string, ReactNode]> = [
    ['Browser SDK', health?.sdk_versions?.length ? health.sdk_versions.join(', ') : (health?.sdk_version || 'not reported')],
    ['Last event', health?.last_event_at ? relativeTime(health.last_event_at) : 'none yet'],
    ['Rejected', fmtCount(rejected)],
    ['Rate limited', fmtCount(health?.rate_limited ?? 0)],
    ['Write errors', fmtCount(health?.storage_errors ?? 0)],
    ['Duplicates', fmtCount(health?.duplicates ?? 0)],
  ]
  return (
    <div id="rum-collection" className={cn(PANEL, 'flex flex-[1_1_320px] scroll-mt-4 flex-col gap-3 p-[18px]')}>
      <div className="flex items-center justify-between gap-2">
        <h2 className={H2}>Collection health</h2>
        <Pill tone={pill.tone}>{pill.text}</Pill>
      </div>
      <ShareBar
        label={`${fmtCount(accepted)} accepted, ${fmtCount(dropped)} dropped`}
        segments={[
          { value: accepted, className: 'bg-success' },
          { value: dropped, className: 'bg-warning' },
        ]}
      />
      <div className="grid grid-cols-3 gap-2">
        <div><div className={cn(MONO, 'text-xl font-semibold text-success-fg')}>{fmtCount(accepted)}</div><div className={EYEBROW}>Accepted</div></div>
        <div><div className={cn(MONO, 'text-xl font-semibold text-text')}>{total ? (100 * droppedShare).toFixed(2) + '%' : '—'}</div><div className={EYEBROW}>Drop rate</div></div>
        <div><div className={cn(MONO, 'text-xl font-semibold', dropped > 0 ? 'text-warning-fg' : 'text-text')}>{fmtCount(dropped)}</div><div className={EYEBROW}>Dropped</div></div>
      </div>
      <p className="text-xs text-muted">SDK and last event reflect this window. Collector counters below them cover all applications since this worker started.</p>
      <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1.5 border-t border-border/60 pt-3 text-xs text-text2">
        {rows.map(([label, value]) => (
          <Fragment key={label}>
            <dt>{label}</dt>
            <dd className={cn(MONO, 'text-right text-text')}>{value}</dd>
          </Fragment>
        ))}
      </dl>
      <div className="rounded-lg bg-surface2/60 px-3 py-2.5 text-xs text-text2">
        {dropped > 0
          ? 'Dropped events were discarded by the browser SDK before they were sent (a full queue, an oversized batch or a refused send). Accepted and dropped cover this window; rejected, rate-limited, write-error and duplicate counts are since the collector last started.'
          : 'Accepted events cover this window; rejected, rate-limited, write-error and duplicate counts are since the collector last started.'}
      </div>
      {!!health?.issues?.length && (
        <ul className="list-disc pl-5 text-xs text-warning-fg">
          {health.issues.map((issue) => <li key={issue}>{issue}</li>)}
        </ul>
      )}
    </div>
  )
}

/* ── Where the time goes ───────────────────────────────────────────────── */

const PHASE_BG: Record<string, string> = {
  blocked: 'bg-muted2', redirect: 'bg-series-7', dns: 'bg-series-5', tcp: 'bg-series-3', tls: 'bg-series-6',
  wait: 'bg-warning', network: 'bg-warning', server: 'bg-success', db: 'bg-series-4', download: 'bg-info', processing: 'bg-accent',
}
const PHASE_FG: Record<string, string> = {
  blocked: 'text-muted2', redirect: 'text-series-7', dns: 'text-series-5', tcp: 'text-series-3', tls: 'text-series-6',
  wait: 'text-warning-fg', network: 'text-warning-fg', server: 'text-success-fg', db: 'text-series-4', download: 'text-info-fg', processing: 'text-accent',
}

function PhaseColumn({ title, count, total, side, footer, emptyText = 'No timed samples in this window.' }: { title: string; count: string; total: number | null; side: ReturnType<typeof sidePhases>; footer: ReactNode; emptyText?: string }) {
  const sum = side.reduce((acc, segment) => acc + segment.ms, 0)
  const top = [...side].sort((a, b) => b.ms - a.ms)[0]
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <div className="flex items-baseline justify-between gap-2">
        <span className="font-semibold text-text">{title} <span className="font-normal text-muted">· {count}</span></span>
        <span className={cn(MONO, 'text-lg font-semibold text-text')}>{total == null ? '—' : formatDurationMs(total)}</span>
      </div>
      {sum > 0 ? (
        <>
          <div className="flex h-[22px] overflow-hidden rounded-[5px]" role="img" aria-label={top ? `${top.label} is ${Math.round((top.ms / sum) * 100)} percent of ${title.toLowerCase()} time` : title}>
            {side.map((segment) => <div key={segment.key} className={PHASE_BG[segment.key] ?? 'bg-muted2'} style={{ width: `${(segment.ms / sum) * 100}%` }} title={`${segment.label} ${formatDurationMs(segment.ms)}`} />)}
          </div>
          <div className={cn(MONO, 'flex flex-wrap gap-x-4 gap-y-1 text-xs text-text2')}>
            {side.map((segment) => <span key={segment.key}><span className={PHASE_FG[segment.key] ?? 'text-muted2'} aria-hidden>■</span> {segment.label} {formatDurationMs(segment.ms)}</span>)}
          </div>
        </>
      ) : (
        <div className={cn(DASHED, 'px-3 py-2.5 text-xs text-text2')}>{emptyText}</div>
      )}
      <div className="text-xs text-text2">{footer}</div>
    </div>
  )
}

function WhereTheTimeGoes({ breakdown, error, onRetry, actionSummary }: { breakdown?: RumBreakdown; error?: unknown; onRetry?: () => void; actionSummary?: RumActionSummary | null }) {
  if (error) return <QueryErrorPanel label="Where the time goes" error={error} onRetry={onRetry} />
  const pages = sidePhases(breakdown?.page_loads)
  const api = sidePhases(breakdown?.api_requests)
  const pageSentence = bottleneckSentence(pages)
  const busiestTasks = actionSummary?.long_tasks_by_view?.[0]
  const slowest = breakdown?.slowest_endpoints?.[0]
  const anyServerSplit = (breakdown?.page_loads.server_samples ?? 0) + (breakdown?.api_requests.server_samples ?? 0) > 0
  const loads = pageLoadSummary(breakdown?.page_loads)
  const calls = breakdown?.api_requests
  return (
    <section aria-label="Where the time goes" className={cn(PANEL, 'flex flex-col gap-3.5 p-[18px]')}>
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h2 className={H2}>Where the time goes</h2>
        <span className={SUB}>p75 of real-user time, split by phase</span>
      </div>
      {!breakdown ? (
        <div className="h-28 animate-pulse rounded-lg bg-surface2/60" aria-label="Loading phase breakdown" />
      ) : (
        <div className="grid gap-5 [grid-template-columns:repeat(auto-fit,minmax(min(100%,23.75rem),1fr))]">
          <PhaseColumn
            title="Page loads"
            count={plural(loads.count, 'navigation')}
            total={loads.total}
            side={pages}
            emptyText={loads.count > 0
              ? `${loads.count === 1 ? 'This page load' : `These ${fmtCount(loads.count)} page loads`} reported a load time but no phase split, so the time cannot be divided into queued, wait, download and render.`
              : 'No page loads were timed in this window.'}
            footer={<>
              {pageSentence}
              {loads.split > 0 && loads.unsplit > 0 && <> Phases from {fmtCount(loads.split)} of {fmtCount(loads.count)} loads; the rest reported no phase split.</>}
              {busiestTasks && busiestTasks.count > 0 && <> <span className={MONO}>{busiestTasks.view_name || '/'}</span> also records {plural(busiestTasks.count, 'long task')}.</>}
            </>}
          />
          <PhaseColumn
            title="API requests"
            count={plural(calls?.samples ?? 0, 'fetch and XHR call', 'fetch and XHR calls')}
            total={calls?.duration_p75 ?? null}
            side={api}
            footer={slowest ? (
              <>Slowest endpoint: <span className={MONO}>{slowest.method ? `${slowest.method} ` : ''}{slowest.url}</span> · {plural(slowest.count, 'request')} · {slowest.duration_p75 == null ? 'no timing' : formatDurationMs(slowest.duration_p75)} · {plural(slowest.failures, 'failure')}.</>
            ) : (calls?.samples ?? 0) > 0 ? bottleneckSentence(api) : 'No fetch or XHR calls were timed in this window.'}
          />
        </div>
      )}
      {breakdown && !anyServerSplit && (
        <div className="rounded-lg border border-primary/25 bg-primary/5 px-3 py-2.5 text-xs text-text2">
          Wait cannot yet be split into network, application and database. Send a <span className={MONO}>Server-Timing</span> header such as <span className={MONO}>app;dur=12, db;dur=4</span> or instrument the backend with APM.{' '}
          <a href={kbUrl('rum')} target="_blank" rel="noreferrer" className={LINK}>How to set it up</a>
        </div>
      )}
    </section>
  )
}

/* ── Views to fix first / Top JavaScript errors ────────────────────────── */

function ViewsToFix(props: RumOverviewProps) {
  const ranked = rankRoutesByWorstVital(props.views ?? [], viewVitals).slice(0, 5)
  const total = props.overview.explorer?.views
  return (
    <div className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
      <div className="flex items-center justify-between gap-3 px-4 py-3.5">
        <div>
          <h2 className={H2}>Views to fix first</h2>
          <div className={SUB}>Worst vital per route · p75</div>
        </div>
        <TabLink tab="views" onTab={props.onTab} href={props.tabHref('views')}>{total != null ? `All ${plural(total, 'view')}` : 'All views'}</TabLink>
      </div>
      {props.viewsError ? <div className="p-3"><QueryErrorPanel label="Views" error={props.viewsError} onRetry={props.onRetryViews} /></div> : (
        <table className={TABLE}>
          <thead><tr><Col style={{ width: '40%' }}>View</Col><Col right style={{ width: '15%' }}>LCP</Col><Col right style={{ width: '15%' }}>INP</Col><Col right style={{ width: '15%' }}>CLS</Col><Col right style={{ width: '15%' }}>Views</Col></tr></thead>
          <tbody className={TBODY}>
            {props.viewsLoading && <tr><td colSpan={5} className="px-4 py-8 text-center text-xs text-muted">Loading views…</td></tr>}
            {!props.viewsLoading && ranked.length === 0 && <tr><td colSpan={5} className="px-4 py-8 text-center text-xs text-muted">No page views in this window.</td></tr>}
            {ranked.map((row) => (
              <tr key={`${row.application_id}|${row.env}|${row.view_name}`} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Open view ${row.view_name}`} onClick={() => props.onOpenView(row)} onKeyDown={(event) => onRowKey(event, () => props.onOpenView(row))}>
                <th scope="row" className={TD}><span className={cn(MONO, 'break-all')}>{row.view_name || '/'}</span></th>
                <td className={cn(TD, 'text-right')}><VitalPill name="lcp" value={row.lcp_p75} samples={row.lcp_samples} /></td>
                <td className={cn(TD, 'text-right')}><VitalPill name="inp" value={row.inp_p75} samples={row.inp_samples} /></td>
                <td className={cn(TD, 'text-right')}><VitalPill name="cls" value={row.cls_p75} samples={row.cls_samples} /></td>
                <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.views)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

function TopErrors(props: RumOverviewProps) {
  const rows = (props.errors ?? []).slice(0, 5)
  const groups = props.errorCounts?.all ?? props.overview.explorer?.errors
  const caption = errorNewness(props.errorCounts) ?? 'Most frequent error groups'
  return (
    <div className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
      <div className="flex items-center justify-between gap-3 px-4 py-3.5">
        <div>
          <h2 className={H2}>Top JavaScript errors</h2>
          <div className={SUB}>{caption}</div>
        </div>
        <TabLink tab="errors" onTab={props.onTab} href={props.tabHref('errors')}>{groups != null ? `All ${plural(groups, 'group')}` : 'All errors'}</TabLink>
      </div>
      {props.errorsError ? <div className="p-3"><QueryErrorPanel label="Errors" error={props.errorsError} onRetry={props.onRetryErrors} /></div> : (
        <table className={TABLE}>
          <thead><tr><Col style={{ width: '58%' }}>Error</Col><Col right style={{ width: '14%' }}>Sessions</Col><Col right style={{ width: '14%' }}>Events</Col><Col right style={{ width: '14%' }}>Last seen</Col></tr></thead>
          <tbody className={TBODY}>
            {props.errorsLoading && <tr><td colSpan={4} className="px-4 py-8 text-center text-xs text-muted">Loading errors…</td></tr>}
            {!props.errorsLoading && rows.length === 0 && <tr><td colSpan={4} className="px-4 py-8 text-center text-xs text-muted">No JavaScript errors in this window.</td></tr>}
            {rows.map((row) => (
              <tr key={`${row.application_id}|${row.env}|${row.fingerprint}`} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Open error ${row.message}`} onClick={() => props.onOpenError(row)} onKeyDown={(event) => onRowKey(event, () => props.onOpenError(row))}>
                <th scope="row" className={TD}>
                  <div className="break-words font-semibold text-text">{row.error_type ? `${row.error_type}: ` : ''}{row.message || 'Unknown error'}</div>
                  <div className={cn(MONO, 'text-xs text-muted')}>{row.view_name || '/'}</div>
                </th>
                <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.sessions)}</td>
                <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.count)}</td>
                <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(row.last_seen)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

/* ── Audience ──────────────────────────────────────────────────────────── */

const SHARE_SHADES = ['bg-primary', 'bg-primary/45', 'bg-series-3', 'bg-series-5', 'bg-series-7', 'bg-muted2']

function shareOf(items: RumFacetValue[] | undefined, total: number) {
  return (items ?? []).filter((item) => item.value).map((item) => ({ ...item, share: total > 0 ? (item.count / total) * 100 : 0 }))
}

function capitalise(value: string) {
  return value ? value[0].toUpperCase() + value.slice(1) : value
}

function Audience({ overview, facets, health, onFilter, tabHref, onTab }: { overview: RumOverview; facets?: Partial<RumFacets>; health?: RumIngestHealth; onFilter: (key: keyof RumFilters, value: string) => void; tabHref: (tab: RumTab) => string; onTab: (tab: RumTab) => void }) {
  const events = overview.totals.events
  const browsers = shareOf(facets?.browser, events).slice(0, 5)
  const devices = shareOf(facets?.device_type, events)
  const systems = shareOf(facets?.os, events)
  const allClients = (facets?.client_ip ?? []).filter((item) => item.value)
  const clients = allClients.slice(0, 6)
  const maxClient = Math.max(1, ...clients.map((item) => item.count))
  const countries = (facets?.country ?? []).filter((item) => item.value)
  const privateClients = allClients.filter((item) => isPrivateAddress(item.value)).length
  const releases = (facets?.service_version ?? []).filter((item) => item.value)
  const deviceOs = devices.length === 1 && systems.length === 1 ? `${capitalise(devices[0].value)} on ${systems[0].value}` : null
  return (
    <section aria-label="Audience" className={cn(PANEL, 'flex flex-col gap-3.5 p-[18px]')}>
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h2 className={H2}>Audience</h2>
        <span className={SUB}>Share of {fmtCount(events)} collected events · select a value to filter every RUM tab</span>
      </div>
      <div className="grid gap-6 [grid-template-columns:repeat(auto-fit,minmax(min(100%,16.25rem),1fr))]">
        <div className="flex flex-col gap-2">
          <span className={EYEBROW}>Browser</span>
          {browsers.length ? (
            <>
              <ShareBar height="h-2.5" label={browsers.map((item) => `${item.value} ${Math.round(item.share)}%`).join(', ')} segments={browsers.map((item, index) => ({ value: item.count, className: SHARE_SHADES[index] }))} />
              <div className="flex flex-wrap justify-between gap-x-4 gap-y-1">
                {browsers.map((item) => (
                  <button key={item.value} type="button" className="text-left text-sm text-text hover:underline" onClick={() => onFilter('browser', item.value)}>
                    {item.value} <span className={cn(MONO, 'text-muted')}>{fmtCount(item.count)} · {Math.round(item.share)}%</span>
                  </button>
                ))}
              </div>
            </>
          ) : <span className="text-sm text-muted">No browser reported.</span>}
          <span className={cn(EYEBROW, 'mt-2')}>Device and OS</span>
          {deviceOs ? (
            <div className="text-sm text-text2">{deviceOs} <span className={MONO}>{fmtCount(devices[0].count)} · {Math.round(devices[0].share)}%</span></div>
          ) : (
            <div className="flex flex-col gap-0.5 text-sm text-text2">
              {devices.slice(0, 3).map((item) => <button key={`d-${item.value}`} type="button" className="text-left hover:underline" onClick={() => onFilter('device_type', item.value)}>{capitalise(item.value)} <span className={MONO}>{Math.round(item.share)}%</span></button>)}
              {systems.slice(0, 3).map((item) => <button key={`o-${item.value}`} type="button" className="text-left hover:underline" onClick={() => onFilter('os', item.value)}>{item.value} <span className={MONO}>{Math.round(item.share)}%</span></button>)}
              {!devices.length && !systems.length && <span className="text-muted">Not reported.</span>}
            </div>
          )}
        </div>
        <div className="flex flex-col gap-1.5">
          <span className={EYEBROW}>Top clients</span>
          {clients.length ? clients.map((item) => (
            <button key={item.value} type="button" onClick={() => onFilter('client_ip', item.value)} className="grid min-h-[1.75rem] grid-cols-[7rem_1fr_2.5rem] items-center gap-2.5 rounded text-left hover:bg-surface2/60" aria-label={`Filter by client ${item.value}, ${item.count} events`}>
              <span className={cn(MONO, 'truncate text-xs')}>{item.value}</span>
              <MiniBar width={(item.count / maxClient) * 100} />
              <span className={cn(MONO, 'text-right text-xs text-text2')}>{fmtCount(item.count)}</span>
            </button>
          )) : <span className="text-sm text-muted">No client addresses in this window.</span>}
        </div>
        <div className="flex flex-col gap-2.5">
          <span className={EYEBROW}>{countries.length && releases.length ? 'Countries and releases' : 'Missing context'}</span>
          {countries.length ? (
            <div className="flex flex-col gap-1 text-sm">
              {countries.slice(0, 4).map((item) => <button key={item.value} type="button" className="text-left text-text hover:underline" onClick={() => onFilter('country', item.value)}>{item.value} <span className={cn(MONO, 'text-muted')}>{fmtCount(item.count)}</span></button>)}
            </div>
          ) : (
            <div className={cn(DASHED, 'px-3 py-2.5')}>
              <div className="font-semibold text-text">No countries</div>
              <div className="text-xs text-text2">
                {allClients.length > 0 && privateClients === allClients.length
                  ? `${allClients.length === 1 ? 'The only client address is' : `All ${allClients.length} client addresses are`} private, so they have no country. `
                  : health?.geoip && !health.geoip.available
                    ? 'The GeoIP database is not installed on this appliance. '
                    : 'No event in this window resolved to a country. '}
                <TabLink tab="geo" onTab={onTab} href={tabHref('geo')} className={LINK}>Open Geography</TabLink>
              </div>
            </div>
          )}
          {releases.length ? (
            <div className="flex flex-col gap-1 text-sm">
              {releases.slice(0, 4).map((item) => <button key={item.value} type="button" className="text-left text-text hover:underline" onClick={() => onFilter('service_version', item.value)}>Release <span className={MONO}>{item.value}</span> <span className={cn(MONO, 'text-muted')}>{fmtCount(item.count)}</span></button>)}
            </div>
          ) : (
            <div className={cn(DASHED, 'px-3 py-2.5')}>
              <div className="font-semibold text-text">No releases</div>
              <div className="text-xs text-text2">Add <span className={MONO}>data-version</span> to the SDK script tag to mark deploys and compare releases.</div>
            </div>
          )}
        </div>
      </div>
    </section>
  )
}

/* ── Release health ────────────────────────────────────────────────────── */

function ReleaseHealth({ overview, onFilter }: { overview: RumOverview; onFilter: (key: keyof RumFilters, value: string) => void }) {
  return (
    <section className={cn(PANEL, 'min-w-0 overflow-x-auto')} aria-labelledby="rum-release-health">
      <div className="px-4 py-3.5">
        <h2 id="rum-release-health" className={H2}>Release health</h2>
        <div className={SUB}>Reliability and Core Web Vitals by deployed version · select a release to filter every RUM tab</div>
      </div>
      <table className={TABLE}>
        <thead><tr><Col>Release</Col><Col right>Sessions</Col><Col right>Views</Col><Col right>Error sessions</Col><Col right>LCP p75</Col><Col right>INP p75</Col><Col right>CLS p75</Col><Col right>Last seen</Col></tr></thead>
        <tbody className={TBODY}>
          {(overview.releases ?? []).slice(0, 10).map((release) => (
            <tr key={release.service_version} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Filter by release ${release.service_version}`} onClick={() => onFilter('service_version', release.service_version)} onKeyDown={(event) => onRowKey(event, () => onFilter('service_version', release.service_version))}>
              <th scope="row" className={TD}><span className={MONO}>{release.service_version || 'Unknown'}</span></th>
              <td className={cn(TD, MONO, 'text-right')}>{fmtCount(release.sessions)}</td>
              <td className={cn(TD, MONO, 'text-right')}>{fmtCount(release.views)}</td>
              <td className={cn(TD, 'text-right')}><Pill tone={(release.error_session_rate ?? 0) > 0 ? 'bad' : 'neutral'} mono>{release.error_session_rate == null ? '—' : pct(release.error_session_rate * 100, 1)}</Pill></td>
              <td className={cn(TD, 'text-right')}><RumMetricCell name="lcp" value={release.lcp_p75} samples={release.lcp_samples} /></td>
              <td className={cn(TD, 'text-right')}><RumMetricCell name="inp" value={release.inp_p75} samples={release.inp_samples} /></td>
              <td className={cn(TD, 'text-right')}><RumMetricCell name="cls" value={release.cls_p75} samples={release.cls_samples} /></td>
              <td className={cn(TD, 'whitespace-nowrap text-right text-text2')}>{relativeTime(release.last_seen)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  )
}
