import { fmtCount } from '@/components/apm/viz'
import { cn } from '@/lib/utils'
import type { RumFilters, RumOverview, RumVitalAttribution, RumVitalBreakdownRow, RumVitalDimension, RumVitalDistribution, RumVitalsResponse } from '@/types/apm'
import { QueryErrorPanel, RumCoverageNotice } from './RumUi'
import { fmtLimit, rankRoutesByWorstVital, vitalChange, VITAL_NAME, VITAL_SHORT } from './insights'
import {
  Col,
  DASHED,
  DeltaText,
  EYEBROW,
  H2,
  MONO,
  MiniBar,
  PANEL,
  Pill,
  ROW_INTERACTIVE,
  SUB,
  ScoreRing,
  TABLE,
  TBODY,
  TD,
  TONE_BAR,
  TONE_TEXT,
  ThresholdBar,
  ToggleGroup,
  VitalPill,
  bandTone,
  formatVital,
  onRowKey,
  plural,
  type Tone,
} from './RumKit'
import {
  coreWebVitalsAssessment,
  isLowConfidence,
  MIN_CONFIDENT_SAMPLES,
  normalizeVitalDistribution,
  VITAL_LIMITS,
  vitalBand,
  type RumVitalName,
} from './model'

const ALL: RumVitalName[] = ['lcp', 'inp', 'cls', 'fcp', 'ttfb', 'load']
const CORE: Array<'lcp' | 'inp' | 'cls'> = ['lcp', 'inp', 'cls']

/** Bucket edges of the three distribution charts (a subset of the API's finer edges). */
const DISPLAY_EDGES: Record<'lcp' | 'inp' | 'cls', number[]> = {
  lcp: [0, 1000, 2000, 3000, 4000, 6000, 10000],
  inp: [0, 100, 200, 400, 750, 1500, 2000],
  cls: [0, 0.05, 0.1, 0.2, 0.35, 0.75, 1.0],
}
const EDGE_LABEL: Record<'lcp' | 'inp' | 'cls', string[]> = {
  lcp: ['0', '1 s', '2 s', '3 s', '4 s', '6 s', '10 s+'],
  inp: ['0', '100', '200', '400', '750', '1.5 s', '2 s+'],
  cls: ['0', '0.05', '0.10', '0.20', '0.35', '0.75', '1.0+'],
}

const GROUPS: Array<{ value: RumVitalDimension; label: string; column: string; noun: string; filter: keyof RumFilters }> = [
  { value: 'view_name', label: 'Route', column: 'Route', noun: 'Routes', filter: 'view_name' },
  { value: 'browser', label: 'Browser', column: 'Browser', noun: 'Browsers', filter: 'browser' },
  { value: 'client_ip', label: 'Client', column: 'Client', noun: 'Clients', filter: 'client_ip' },
]

export function mergeBuckets(name: 'lcp' | 'inp' | 'cls', distribution: RumVitalDistribution): Array<{ from: number; count: number; tone: Tone }> {
  const edges = DISPLAY_EDGES[name]
  const { good, poor } = VITAL_LIMITS[name]
  const merged = edges.map((from) => ({ from, count: 0, tone: (from < good ? 'good' : from < poor ? 'warn' : 'bad') as Tone }))
  for (const bucket of distribution.buckets) {
    let index = 0
    for (let i = edges.length - 1; i >= 0; i -= 1) {
      if (bucket.from >= edges[i] - 1e-9) { index = i; break }
    }
    merged[index].count += bucket.count
  }
  return merged
}

export function RumWebVitalsPanel({
  overview,
  vitals,
  loading,
  error,
  onRetry,
  dimension,
  onDimension,
  onFilter,
  compare,
  rangeLabel,
}: {
  overview: RumOverview
  vitals?: RumVitalsResponse
  loading?: boolean
  error?: unknown
  onRetry?: () => void
  dimension: RumVitalDimension
  onDimension: (dimension: RumVitalDimension) => void
  onFilter: (key: keyof RumFilters, value: string) => void
  compare: boolean
  rangeLabel: string
}) {
  return (
    <div className="flex flex-col gap-4">
      <section className="flex flex-wrap items-stretch gap-3">
        <ScoreCard overview={overview} />
        <MetricTable overview={overview} compare={compare} rangeLabel={rangeLabel} />
      </section>
      {error ? <QueryErrorPanel label="Web Vitals detail" error={error} onRetry={onRetry} /> : loading || !vitals ? (
        <div className="h-48 animate-pulse rounded-[10px] bg-surface2/60" aria-label="Loading Web Vitals detail" />
      ) : (
        <>
          <RumCoverageNotice coverage={vitals.coverage} />
          <Distributions vitals={vitals} />
          <WhereItIsSlow vitals={vitals} dimension={dimension} onDimension={onDimension} onFilter={onFilter} />
          <Attribution vitals={vitals} />
        </>
      )}
    </div>
  )
}

/* ── Score and metric table ────────────────────────────────────────────── */

function ScoreCard({ overview }: { overview: RumOverview }) {
  const assessment = coreWebVitalsAssessment(overview.vitals)
  const low = ALL.filter((name) => overview.vitals[name].samples > 0 && isLowConfidence(overview.vitals[name].samples)).length
  const measured = ALL.filter((name) => overview.vitals[name].samples > 0).length
  const word = assessment.band === 'good' ? 'Good' : assessment.band === 'needs-improvement' ? 'Needs improvement' : assessment.band === 'poor' ? 'Poor' : 'No data'
  return (
    <div className={cn(PANEL, 'flex flex-[1_1_18rem] flex-col gap-3 p-[18px]')}>
      <span className={EYEBROW}>Field experience</span>
      <div className="flex items-center gap-4">
        <ScoreRing score={assessment.score} band={assessment.band} label={assessment.score == null ? 'Experience score not available yet' : `Experience score ${assessment.score} of 100`} />
        <div>
          <div className={cn('text-xl font-bold', TONE_TEXT[bandTone(assessment.band)])}>{word}</div>
          <div className="text-sm text-text2">{assessment.rated ? `${assessment.goodCount} of ${assessment.rated} core vitals pass` : 'No finalized samples yet'}</div>
        </div>
      </div>
      <p className="text-xs text-text2">At least 75% of measured visits were at or better than each p75 below. Views with no sample are left out of the score.</p>
      {low > 0 && (
        <span className="self-start rounded-md bg-surface2 px-2 py-0.5 text-xs font-semibold text-text2">
          Indicative · under {MIN_CONFIDENT_SAMPLES} samples on {low} of {measured} metrics
        </span>
      )}
    </div>
  )
}

function MetricTable({ overview, compare, rangeLabel }: { overview: RumOverview; compare: boolean; rangeLabel: string }) {
  const previous = compare ? overview.previous?.vitals : undefined
  return (
    <div className={cn(PANEL, 'min-w-0 flex-[3_1_40rem] overflow-x-auto')}>
      <table className={TABLE}>
        <thead>
          <tr>
            <Col>Metric</Col><Col right>p75</Col>{previous && <Col>Prior {rangeLabel} to now</Col>}<Col>Against thresholds</Col><Col right>Good / fair / poor</Col><Col right>Samples</Col>
          </tr>
        </thead>
        <tbody className={TBODY}>
          {ALL.map((name) => {
            const metric = overview.vitals[name]
            const band = vitalBand(name, metric.p75)
            const shares = normalizeVitalDistribution(metric)
            const before = previous?.[name]?.p75
            const change = vitalChange(name, metric.p75, before)
            const share = (value: number | null) => (value == null ? '—' : Math.round(value))
            return (
              <tr key={name}>
                <th scope="row" className={TD}>
                  <div className="font-semibold text-text">{VITAL_SHORT[name]} {CORE.includes(name as 'lcp') && <Pill tone="good" className="ml-1 text-2xs">Core</Pill>}</div>
                  <div className={SUB}>{VITAL_NAME[name]}</div>
                </th>
                <td className={cn(TD, MONO, 'text-right font-semibold', TONE_TEXT[bandTone(band)])}>{formatVital(name, metric.p75)}</td>
                {previous && (
                  <td className={cn(TD, 'whitespace-nowrap')}>
                    {before != null && metric.p75 != null
                      ? <><span className={MONO}>{formatVital(name, before)} → {formatVital(name, metric.p75)}</span> {change && <DeltaText text={change.text.replace(/ (faster|slower|better|worse)$/, '')} tone={change.tone} />}</>
                      : <span className="text-muted">no prior sample</span>}
                  </td>
                )}
                <td className={TD}>
                  <ThresholdBar name={name} value={metric.p75} />
                  <div className="mt-1 text-2xs text-muted">Good up to {fmtLimit(name, VITAL_LIMITS[name].good)}</div>
                </td>
                <td className={cn(TD, MONO, 'text-right')}>{metric.samples ? `${share(shares.good)} / ${share(shares.needsImprovement)} / ${share(shares.poor)}` : '—'}</td>
                <td className={cn(TD, MONO, 'text-right', isLowConfidence(metric.samples) && metric.samples > 0 && 'text-warning-fg')} title={isLowConfidence(metric.samples) && metric.samples > 0 ? 'Low sample: a single visit can move this figure.' : undefined}>{fmtCount(metric.samples)}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

/* ── Distributions ─────────────────────────────────────────────────────── */

function Distributions({ vitals }: { vitals: RumVitalsResponse }) {
  const poorVitals = CORE.filter((name) => (vitals.distribution[name].poor_pct ?? 0) > 0)
  const sentence = poorVitals.length === 0
    ? 'No page view falls in the poor band in this window.'
    : poorVitals.length === 1
      ? `The tail of ${VITAL_SHORT[poorVitals[0]]} is the only poor band in this window.`
      : `${poorVitals.map((name) => VITAL_SHORT[name]).join(' and ')} have page views in the poor band.`
  return (
    <>
      <section aria-label="Distribution" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr))]">
        {CORE.map((name) => <DistributionCard key={name} name={name} distribution={vitals.distribution[name]} />)}
      </section>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-text2">
        <span><span className="text-success" aria-hidden>■</span> Good</span>
        <span><span className="text-warning" aria-hidden>■</span> Needs improvement</span>
        <span><span className="text-danger" aria-hidden>■</span> Poor</span>
        <span>Bars count page views per bucket. {sentence}</span>
      </div>
    </>
  )
}

function DistributionCard({ name, distribution }: { name: 'lcp' | 'inp' | 'cls'; distribution: RumVitalDistribution }) {
  const buckets = mergeBuckets(name, distribution)
  const max = Math.max(1, ...buckets.map((bucket) => bucket.count))
  const p = distribution.percentiles
  return (
    <div className={cn(PANEL, 'flex flex-col gap-2.5 p-[18px]')}>
      <div className="flex items-baseline justify-between gap-2">
        <h2 className={H2}>{VITAL_SHORT[name]} distribution</h2>
        <span className={cn(MONO, SUB)}>{plural(distribution.samples, 'view')}</span>
      </div>
      {distribution.buckets.length ? (
        <>
          <div className="flex h-[110px] items-end gap-1.5 border-b border-border-strong" role="img" aria-label={`${VITAL_SHORT[name]} page views per bucket: ${buckets.map((bucket, index) => `${EDGE_LABEL[name][index]}: ${bucket.count}`).join(', ')}`}>
            {buckets.map((bucket, index) => (
              <div key={index} className="flex h-full flex-1 flex-col justify-end">
                <span className={cn(MONO, 'text-center text-2xs text-text2')}>{bucket.count || ''}</span>
                <div className={cn('rounded-t-[3px]', TONE_BAR[bucket.tone])} style={{ height: `${(bucket.count / max) * 92}px` }} />
              </div>
            ))}
          </div>
          <div className={cn(MONO, 'flex text-2xs text-muted')} aria-hidden>
            {EDGE_LABEL[name].map((label) => <span key={label} className="flex-1">{label}</span>)}
          </div>
        </>
      ) : (
        <div className={cn(DASHED, 'px-3 py-6 text-center text-xs text-text2')}>
          {distribution.samples ? 'Bucket counts are not kept for windows longer than 14 days; the percentiles below are measured.' : 'No samples in this window.'}
        </div>
      )}
      <div className={cn(MONO, 'flex flex-wrap justify-between gap-2 text-xs text-text2')}>
        <span>p50 {formatVital(name, p.p50)}</span><span>p75 {formatVital(name, p.p75)}</span><span>p90 {formatVital(name, p.p90)}</span><span>p95 {formatVital(name, p.p95)}</span>
      </div>
    </div>
  )
}

/* ── Where it is slow ──────────────────────────────────────────────────── */

const ACTION: Record<'lcp' | 'inp' | 'cls', (row: RumVitalAttribution) => string> = {
  cls: () => 'moves after load. Reserve its height.',
  lcp: (row) => (row.detail ? `waits for ${shortResource(row.detail)}.` : 'paints last.'),
  inp: (row) => `responds in ${formatVital('inp', row.p75)}${row.detail ? ` on ${row.detail}` : ''}.`,
}

function shortResource(url: string): string {
  try {
    const parsed = new URL(url)
    return parsed.pathname.split('/').filter(Boolean).pop() || parsed.host
  } catch {
    return url.split('/').filter(Boolean).pop() || url
  }
}

/** The worst attributed element of each failing vital on one route. */
function behindRoute(route: RumVitalBreakdownRow, attribution: RumVitalsResponse['attribution']) {
  const parts: Array<{ vital: 'lcp' | 'inp' | 'cls'; row: RumVitalAttribution }> = []
  for (const name of ['cls', 'lcp', 'inp'] as const) {
    const band = vitalBand(name, route.vitals[name]?.p75)
    if (band !== 'poor' && band !== 'needs-improvement') continue
    const row = attribution[name]?.find((item) => item.view_name === route.value)
    if (row) parts.push({ vital: name, row })
  }
  return parts
}

function WhereItIsSlow({ vitals, dimension, onDimension, onFilter }: { vitals: RumVitalsResponse; dimension: RumVitalDimension; onDimension: (dimension: RumVitalDimension) => void; onFilter: (key: keyof RumFilters, value: string) => void }) {
  const group = GROUPS.find((item) => item.value === dimension) ?? GROUPS[0]
  const rows = rankRoutesByWorstVital(vitals.breakdown.rows, (row) => ({ lcp: row.vitals.lcp?.p75 ?? null, inp: row.vitals.inp?.p75 ?? null, cls: row.vitals.cls?.p75 ?? null }))
  const routeMode = group.value === 'view_name'
  return (
    <section className={cn(PANEL, 'min-w-0 overflow-x-auto')} aria-labelledby="rum-where-slow">
      <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
        <div>
          <h2 id="rum-where-slow" className={H2}>Where it is slow</h2>
          <div className={SUB}>{group.noun} ranked by worst vital. Select a row to filter every RUM tab.</div>
        </div>
        <ToggleGroup label="Group by" value={group.value} options={GROUPS.map((item) => ({ value: item.value, label: item.label }))} onChange={onDimension} />
      </div>
      {!vitals.breakdown.available ? (
        <div className="px-4 pb-4 text-sm text-text2">This grouping needs raw events, which are kept for a shorter time than this window.</div>
      ) : (
        <table className={TABLE}>
          <thead><tr><Col>{group.column}</Col><Col right>Views</Col><Col right>LCP p75</Col><Col right>INP p75</Col><Col right>CLS p75</Col>{routeMode && <Col style={{ width: '34%' }}>What is behind it</Col>}</tr></thead>
          <tbody className={TBODY}>
            {rows.length === 0 && <tr><td colSpan={routeMode ? 6 : 5} className="px-4 py-8 text-center text-xs text-muted">No finalized page views in this window.</td></tr>}
            {rows.map((row) => {
              const behind = routeMode ? behindRoute(row, vitals.attribution) : []
              return (
                <tr key={row.value || '(unknown)'} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Filter every RUM tab by ${group.label.toLowerCase()} ${row.value || 'unknown'}`} onClick={() => row.value && onFilter(group.filter, row.value)} onKeyDown={(event) => onRowKey(event, () => row.value && onFilter(group.filter, row.value))}>
                  <th scope="row" className={TD}><span className={cn(MONO, 'break-all')}>{row.value || 'Unknown'}</span></th>
                  <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.views)}</td>
                  {CORE.map((name) => <td key={name} className={cn(TD, 'text-right')}><VitalPill name={name} value={row.vitals[name]?.p75} samples={row.vitals[name]?.samples} /></td>)}
                  {routeMode && (
                    <td className={cn(TD, 'text-text2')}>
                      {behind.length === 0 ? <span className="text-muted">{CORE.some((name) => ['poor', 'needs-improvement'].includes(vitalBand(name, row.vitals[name]?.p75))) ? 'No element attributed yet.' : '—'}</span> : behind.map(({ vital, row: item }, index) => (
                        <span key={vital}>{index > 0 && ' '}{VITAL_SHORT[vital]}: <span className={MONO}>{item.element}</span> {ACTION[vital](item)}</span>
                      ))}
                    </td>
                  )}
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </section>
  )
}

/* ── Attribution ───────────────────────────────────────────────────────── */

function bandSummary(row: RumVitalAttribution, name: 'lcp' | 'inp' | 'cls'): string {
  const band = vitalBand(name, row.p75)
  const views = plural(row.count, 'view')
  if (band === 'poor') return `${views}, ${Math.round(row.poor_pct ?? 0)}% poor`
  if (band === 'needs-improvement') return `${views}, needs improvement`
  return `${views}, good`
}

function AttributionCard({ name, title, caption, rows, coverage, max }: { name: 'lcp' | 'inp' | 'cls'; title: string; caption: string; rows: RumVitalAttribution[]; coverage?: { samples: number; attributed: number }; max: number }) {
  const shown = rows.slice(0, 5)
  const rest = rows.length - shown.length
  return (
    <div className={cn(PANEL, 'flex flex-col gap-3 p-[18px]')}>
      <div>
        <h2 className={H2}>{title}</h2>
        <div className={SUB}>{caption}</div>
      </div>
      {shown.length === 0 && <div className="text-sm text-muted">No attributed element in this window.</div>}
      {shown.map((row) => {
        const tone = bandTone(vitalBand(name, row.p75))
        return (
          <div key={`${row.view_name}|${row.element}|${row.detail}`} className="flex flex-col gap-1">
            <div className="flex justify-between gap-2">
              <span className={cn(MONO, 'min-w-0 break-all text-sm')}>{row.element}</span>
              <span className={cn(MONO, 'shrink-0 text-sm font-semibold', TONE_TEXT[tone])}>{formatVital(name, row.p75)}</span>
            </div>
            <MiniBar width={((row.p75 ?? 0) / max) * 100} barClass={TONE_BAR[tone]} />
            <span className="text-xs text-text2">
              <span className={MONO}>{row.view_name || '/'}</span> · {name === 'lcp' ? `${row.detail ? shortResource(row.detail) : 'document'} · ${plural(row.count, 'view')}` : name === 'inp' ? `${row.detail || 'interaction'} · ${plural(row.count, 'view')}` : bandSummary(row, name)}
            </span>
          </div>
        )
      })}
      {rest > 0 && <span className="text-xs text-text2">{plural(rest, 'more source')} in this window.</span>}
      {coverage && coverage.samples > 0 && coverage.attributed < coverage.samples && (
        <div className={cn(DASHED, 'px-3 py-2.5 text-xs text-text2')}>
          <div className="font-semibold text-text">Only {coverage.attributed} of {plural(coverage.samples, name === 'inp' ? 'interaction' : 'sample')} {coverage.attributed === 1 ? 'has' : 'have'} {name === 'inp' ? 'a target' : 'an element'}</div>
          {name === 'inp'
            ? <>The other {coverage.samples - coverage.attributed} INP samples arrived without an element. Controls named with <span className={MONO}>ZenPlusRUM.addAction(&quot;Approve request&quot;)</span> appear by name on the Actions tab.</>
            : <>The browser did not report an element for the other {coverage.samples - coverage.attributed}.</>}
        </div>
      )}
    </div>
  )
}

function Attribution({ vitals }: { vitals: RumVitalsResponse }) {
  const maxOf = (name: 'lcp' | 'inp' | 'cls') => Math.max(VITAL_LIMITS[name].poor, ...vitals.attribution[name].map((row) => row.p75 ?? 0))
  const coverage = vitals.attribution_coverage
  return (
    <section aria-label="Attribution" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr))]">
      <AttributionCard name="cls" title="Elements that shift" caption="Largest mover in the worst layout-shift window" rows={vitals.attribution.cls} coverage={coverage?.cls} max={Math.max(...vitals.attribution.cls.map((row) => row.p75 ?? 0), 0.25)} />
      <AttributionCard name="lcp" title="Elements that paint last" caption="LCP element and the resource it waited for" rows={vitals.attribution.lcp} coverage={coverage?.lcp} max={maxOf('lcp')} />
      <AttributionCard name="inp" title="Slow interaction targets" caption="Slowest target and its event type" rows={vitals.attribution.inp} coverage={coverage?.inp} max={maxOf('inp')} />
    </section>
  )
}
