import { canOpenPath } from '@/components/layout/RouteGate'
import { useAuth } from '@/stores/auth'
import { useEffect, useState, type ReactNode } from 'react'
import { ScoreRing } from './RumKit'
import { Link, useLocation } from 'react-router-dom'
import type { LucideIcon } from 'lucide-react'
import {
  Bell, Settings, Tag,
  Activity,
  AlertTriangle,
  BarChart3,
  ChevronLeft,
  ChevronRight,
  Clock3,
  ExternalLink,
  FileWarning,
  Gauge,
  Globe2,
  Layers3,
  Loader2,
  MousePointerClick,
  Network,
  RefreshCw,
  Route,
  Users,
  X,
} from 'lucide-react'
import { apiErrorMessage, cn } from '@/lib/utils'
import { fmtCount } from '@/components/apm/viz'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/Select'
import { Skeleton } from '@/components/ui/Skeleton'
import { Th } from '@/components/ui/Table'
import type {
  RumFacetValue,
  RumCoverage,
  RumFacets,
  RumFilters,
  RumRange,
  RumSamplingMetadata,
  RumTab,
  RumVitalMetric,
} from '@/types/apm'
import type { RumSortOrder } from './useRumUrlState'
import {
  MIN_CONFIDENT_SAMPLES,
  confidenceTitle,
  coreWebVitalsAssessment,
  formatRumVital,
  formatWindowLabel,
  isLowConfidence,
  isoToLocalInput,
  localInputToIso,
  normalizeVitalDistribution,
  vitalBand,
  VITAL_LIMITS,
  type RumCustomBounds,
  type RumVitalName,
} from './model'

export { formatDurationMs, formatRumVital, vitalBand } from './model'

const ALL = '__all__'

const VITAL_LABEL: Record<RumVitalName, string> = {
  lcp: 'Largest Contentful Paint',
  inp: 'Interaction to Next Paint',
  cls: 'Cumulative Layout Shift',
  fcp: 'First Contentful Paint',
  ttfb: 'Time to First Byte',
  load: 'Page load',
}

const VITAL_SHORT: Record<RumVitalName, string> = {
  lcp: 'LCP', inp: 'INP', cls: 'CLS', fcp: 'FCP', ttfb: 'TTFB', load: 'Load',
}

const RANGES: Array<{ value: Exclude<RumRange, 'custom'>; label: string; short: string }> = [
  { value: '15m', label: 'Last 15 minutes', short: '15m' },
  { value: '1h', label: 'Last hour', short: '1h' },
  { value: '6h', label: 'Last 6 hours', short: '6h' },
  { value: '24h', label: 'Last 24 hours', short: '24h' },
  { value: '7d', label: 'Last 7 days', short: '7d' },
  { value: '30d', label: 'Last 30 days', short: '30d' },
  { value: '90d', label: 'Last 90 days', short: '90d' },
]
/** Presets the header always shows; 15m and 90d appear only while selected (from a link). */
const SHOWN_RANGES = new Set(['1h', '6h', '24h', '7d', '30d'])

export const RUM_TABS: Array<{ value: RumTab; label: string; hint: string; icon: LucideIcon }> = [
  { value: 'overview', label: 'Overview', hint: 'Experience at a glance', icon: BarChart3 },
  { value: 'web-vitals', label: 'Web Vitals', hint: 'Field performance', icon: Gauge },
  { value: 'views', label: 'Pages & Views', hint: 'Routes and pages', icon: Layers3 },
  { value: 'sessions', label: 'Sessions', hint: 'User journeys', icon: Users },
  { value: 'errors', label: 'Errors', hint: 'JavaScript failures', icon: FileWarning },
  { value: 'resources', label: 'API & Resources', hint: 'Assets and XHR', icon: Network },
  { value: 'actions', label: 'User Actions', hint: 'Clicks and frustration', icon: MousePointerClick },
  { value: 'journeys', label: 'Journeys', hint: 'Paths and funnels', icon: Route },
  { value: 'geo', label: 'Locations', hint: 'Experience by country', icon: Globe2 },
  { value: 'releases', label: 'Releases', hint: 'Compare deployments', icon: Tag },
  { value: 'alerts', label: 'Alerts', hint: 'Rules and incidents', icon: Bell },
  { value: 'settings', label: 'Settings', hint: 'Installation, offices and targets', icon: Settings },
]

/** Filters shown as buttons in the filter row ("Application: …"). */
const PRIMARY_FILTERS: Array<{ key: keyof RumFilters; label: string; any: string }> = [
  { key: 'application_id', label: 'Application', any: 'All applications' },
  { key: 'env', label: 'Environment', any: 'All' },
  { key: 'view_name', label: 'View', any: 'All views' },
  { key: 'browser', label: 'Browser', any: 'Any' },
]

/** Filters behind "Add filter". */
const ADVANCED_FILTERS: Array<{ key: keyof RumFilters; label: string; any: string }> = [
  { key: 'browser_version', label: 'Browser version', any: 'Any' },
  { key: 'os', label: 'Operating system', any: 'Any' },
  { key: 'device_type', label: 'Device', any: 'Any' },
  { key: 'country', label: 'Country', any: 'Any' },
  { key: 'client_ip', label: 'Client', any: 'Any' },
  { key: 'user_id', label: 'User', any: 'Any' },
  { key: 'service_version', label: 'Release', any: 'Any' },
]

/** Free-text search box: commits on Enter or after a short pause, clears with the × button. */
function SearchBox({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const [draft, setDraft] = useState(value)
  useEffect(() => { setDraft(value) }, [value])
  useEffect(() => {
    if (draft === value) return
    const handle = window.setTimeout(() => onChange(draft.trim()), 450)
    return () => window.clearTimeout(handle)
  }, [draft, onChange, value])
  return (
    <div className="relative min-w-[16rem] flex-1">
      <input
        type="search"
        value={draft}
        aria-label="Search sessions, users, URLs and errors"
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => { if (event.key === 'Enter') onChange(draft.trim()) }}
        placeholder="Search session, user, URL or error"
        className="min-h-[44px] w-full rounded-lg border border-border-strong bg-surface px-3 pr-9 text-sm text-text outline-none placeholder:text-muted focus:border-primary focus:ring-2 focus:ring-primary/20"
      />
      {draft && (
        <button type="button" aria-label="Clear search" onClick={() => { setDraft(''); onChange('') }} className="absolute right-1 top-1/2 inline-flex h-9 w-9 -translate-y-1/2 items-center justify-center text-muted hover:text-text">
          <X className="h-4 w-4" />
        </button>
      )}
    </div>
  )
}

const PILL_BUTTON = 'inline-flex min-h-[44px] items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border border-border-strong bg-surface px-3 text-sm font-medium text-text2 transition-colors hover:bg-surface2 hover:text-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40'
const PILL_BUTTON_ON = 'border-primary bg-primary text-on-primary hover:bg-primary-hover hover:text-on-primary'

export function RumRangePicker({ value, bounds, onChange, onCustom }: {
  value: RumRange
  bounds?: RumCustomBounds
  onChange: (value: RumRange) => void
  onCustom: (from: string, to: string) => void
}) {
  const [open, setOpen] = useState(false)
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [error, setError] = useState<string | null>(null)
  const openEditor = () => {
    const end = bounds ? new Date(bounds.to) : new Date()
    const start = bounds ? new Date(bounds.from) : new Date(end.getTime() - 24 * 3_600_000)
    setFrom(isoToLocalInput(start.toISOString()))
    setTo(isoToLocalInput(end.toISOString()))
    setError(null)
    setOpen((current) => !current)
  }
  const apply = () => {
    const startIso = localInputToIso(from)
    const endIso = localInputToIso(to)
    if (!startIso || !endIso) return setError('Pick both a start and an end.')
    const span = new Date(endIso).getTime() - new Date(startIso).getTime()
    if (span <= 0) return setError('The end must be after the start.')
    if (span > 90 * 86_400_000) return setError('Windows are limited to 90 days.')
    if (Date.now() - new Date(startIso).getTime() > 91 * 86_400_000) return setError('RUM data is retained for 90 days.')
    setOpen(false)
    onCustom(startIso, endIso)
  }
  const custom = value === 'custom'
  return (
    <div className="relative">
      <div role="group" aria-label="Time range" className="flex gap-0.5">
        {RANGES.filter((range) => SHOWN_RANGES.has(range.value) || range.value === value).map((range) => {
          const active = value === range.value
          return (
            <button
              key={range.value}
              type="button"
              title={range.label}
              aria-pressed={active}
              onClick={() => onChange(range.value)}
              className={cn(PILL_BUTTON, active && PILL_BUTTON_ON)}
            >
              {range.short}
            </button>
          )
        })}
        <button
          type="button"
          aria-pressed={custom}
          aria-expanded={open}
          title={custom ? formatWindowLabel(bounds) : 'Pick an absolute start and end'}
          onClick={openEditor}
          className={cn(PILL_BUTTON, custom && PILL_BUTTON_ON)}
        >
          {custom ? formatWindowLabel(bounds) : 'Custom'}
        </button>
      </div>
      {open && (
        <div className="absolute right-0 z-30 mt-1 w-[300px] rounded-lg border border-border bg-surface p-3 shadow-lg" role="dialog" aria-label="Custom time range">
          <div className="grid gap-2">
            <label className="text-2xs font-semibold uppercase tracking-wider text-muted">
              From
              <input type="datetime-local" value={from} onChange={(event) => setFrom(event.target.value)} className="mt-1 h-9 w-full rounded-md border border-border bg-surface2 px-2 text-sm font-normal normal-case tracking-normal text-text" />
            </label>
            <label className="text-2xs font-semibold uppercase tracking-wider text-muted">
              To
              <input type="datetime-local" value={to} onChange={(event) => setTo(event.target.value)} className="mt-1 h-9 w-full rounded-md border border-border bg-surface2 px-2 text-sm font-normal normal-case tracking-normal text-text" />
            </label>
            {error && <p className="text-xs text-danger-fg">{error}</p>}
            <p className="text-2xs text-muted">Times are in your local zone. Windows longer than 14 days read the 5-minute rollup.</p>
            <div className="flex justify-end gap-1.5">
              <Button variant="ghost" size="sm" onClick={() => setOpen(false)}>Cancel</Button>
              <Button size="sm" onClick={apply}>Apply</Button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

/** RUM sections as links (they keep the range and filters), with explorer row counts. */
export function RumTabBar({
  value,
  onChange,
  counts,
}: {
  value: RumTab
  onChange: (value: RumTab) => void
  counts?: Partial<Record<RumTab, number>>
}) {
  const location = useLocation()
  const user = useAuth(s => s.user)
  const hrefFor = (tab: RumTab) => {
    const next = new URLSearchParams(location.search)
    if (tab === 'overview' && next.has('application_id')) next.delete('tab')
    else next.set('tab', tab)
    ;['page', 'sort', 'order', 'detail', 'detail_kind', 'quick', 'kind', 'failed', 'issue'].forEach((key) => next.delete(key))
    const search = next.toString()
    return `${location.pathname}${search ? `?${search}` : ''}`
  }
  return (
    <nav aria-label="RUM sections" className="flex flex-wrap rounded-[10px] border border-border bg-surface px-2">
      {RUM_TABS.filter(tab => canOpenPath(user, hrefFor(tab.value))).map((tab) => {
        const current = value === tab.value
        const count = counts?.[tab.value]
        return (
          <Link
            key={tab.value}
            to={hrefFor(tab.value)}
            title={tab.hint}
            aria-current={current ? 'page' : undefined}
            onClick={(event) => {
              if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return
              event.preventDefault()
              onChange(tab.value)
            }}
            className={cn(
              'inline-flex min-h-[44px] items-center gap-1.5 border-b-2 px-3 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary/40',
              current ? 'border-primary font-semibold text-primary' : 'border-transparent text-text2 hover:text-text',
            )}
          >
            {tab.label}
            {count != null && (
              <span className={cn('rounded-full px-1.5 font-mono text-2xs font-semibold not-italic tabular-nums', current ? 'bg-primary/10 text-primary' : 'bg-surface2 text-text2')}>
                {fmtCount(count)}
              </span>
            )}
          </Link>
        )
      })}
    </nav>
  )
}

function facetOptions(items: RumFacetValue[] | undefined, selected: string): RumFacetValue[] {
  const list = items ?? []
  if (!selected || list.some((item) => item.value === selected)) return list
  return [{ value: selected, count: 0 }, ...list]
}

/** "Application: <b>portal</b>" button opening the values of one facet. */
function FilterSelect({
  filterKey,
  label,
  any,
  filters,
  facets,
  onChange,
}: {
  filterKey: keyof RumFilters
  label: string
  any: string
  filters: RumFilters
  facets?: Partial<RumFacets>
  onChange: (key: keyof RumFilters, value: string) => void
}) {
  const values = facetOptions(facets?.[filterKey], filters[filterKey])
  const current = filters[filterKey]
  return (
    <Select value={current || ALL} onValueChange={(value) => onChange(filterKey, value === ALL ? '' : value)}>
      <SelectTrigger
        aria-label={`${label}: ${current || any}`}
        className={cn(PILL_BUTTON, 'h-auto w-auto max-w-[20rem] py-0 [&>svg]:hidden', current && 'border-primary/50 bg-primary/5')}
      >
        <span className="truncate">{label}: <b className="font-semibold text-text">{current || any}</b></span>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{any}</SelectItem>
        {values.filter((item) => item.value).map((item) => (
          <SelectItem key={item.value} value={item.value}>
            {item.value}{item.count > 0 ? ` (${fmtCount(item.count)} events)` : ''}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

export function RumFilterBar({
  filters,
  facets,
  loading,
  error,
  activeCount,
  onChange,
  onClear,
  onRetry,
}: {
  filters: RumFilters
  facets?: Partial<RumFacets>
  loading?: boolean
  error?: boolean
  activeCount: number
  onChange: (key: keyof RumFilters, value: string) => void
  onClear: () => void
  onRetry?: () => void
}) {
  const advancedActive = ADVANCED_FILTERS.filter(({ key }) => filters[key]).length
  const [advancedOpen, setAdvancedOpen] = useState(false)
  // Filters behind "Add filter" read back as removable chips.
  const chips = ADVANCED_FILTERS.filter(({ key }) => filters[key])
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        {PRIMARY_FILTERS.map((filter) => (
          <FilterSelect key={filter.key} filterKey={filter.key} label={filter.label} any={filter.any} filters={filters} facets={facets} onChange={onChange} />
        ))}
        {chips.map(({ key, label }) => (
          <button
            key={key}
            type="button"
            onClick={() => onChange(key, '')}
            className={cn(PILL_BUTTON, 'border-primary/50 bg-primary/5')}
            aria-label={`Remove ${label} filter (${filters[key]})`}
          >
            <span className="max-w-[14rem] truncate">{label}: <b className="font-semibold text-text">{filters[key]}</b></span>
            <X className="h-3.5 w-3.5 shrink-0" aria-hidden />
          </button>
        ))}
        <button type="button" className={PILL_BUTTON} aria-expanded={advancedOpen} onClick={() => setAdvancedOpen((open) => !open)}>
          Add filter{advancedActive > 0 ? ` (${advancedActive})` : ''}
        </button>
        {activeCount > 0 && <button type="button" className={PILL_BUTTON} onClick={onClear}>Clear filters</button>}
        <SearchBox value={filters.q} onChange={(value) => onChange('q', value)} />
        {loading && <Loader2 className="h-4 w-4 animate-spin text-muted" aria-label="Loading filter values" />}
        {error && (
          <button type="button" className="text-xs text-warning-fg hover:underline" onClick={onRetry}>
            Filter values unavailable · retry
          </button>
        )}
      </div>
      {advancedOpen && (
        <div className="flex flex-wrap gap-2 rounded-[10px] border border-border bg-surface2/40 p-2" role="group" aria-label="More filters">
          {ADVANCED_FILTERS.map((filter) => (
            <FilterSelect key={filter.key} filterKey={filter.key} label={filter.label} any={filter.any} filters={filters} facets={facets} onChange={onChange} />
          ))}
        </div>
      )}
    </div>
  )
}

const BAND_STYLE = {
  good: { label: 'Good', text: 'text-success-fg', bar: 'bg-success', fill: 'stroke-success', border: 'border-success/30', badge: 'success' as const },
  'needs-improvement': { label: 'Needs improvement', text: 'text-warning-fg', bar: 'bg-warning', fill: 'stroke-warning', border: 'border-warning/30', badge: 'warning' as const },
  poor: { label: 'Poor', text: 'text-danger-fg', bar: 'bg-danger', fill: 'stroke-danger', border: 'border-danger/30', badge: 'danger' as const },
  'no-data': { label: 'No data', text: 'text-muted', bar: 'bg-muted/40', fill: 'stroke-muted', border: 'border-border', badge: 'outline' as const },
} as const

export function RumVitalCard({ name, metric, compact = false, delta }: { name: RumVitalName; metric: RumVitalMetric; compact?: boolean; delta?: ReactNode }) {
  const band = vitalBand(name, metric.p75)
  const lowConfidence = isLowConfidence(metric.samples)
  const style = BAND_STYLE[band]
  const limits = VITAL_LIMITS[name]
  const max = limits.poor * 1.35 || 1
  const width = metric.p75 == null ? 0 : Math.max(2, Math.min(100, metric.p75 / max * 100))
  const hasDistribution = metric.good_pct != null || metric.needs_improvement_pct != null || metric.poor_pct != null
  const distribution = normalizeVitalDistribution(metric)
  return (
    <Card className={cn('relative h-full overflow-hidden', style.border)}>
      <div className={cn('absolute inset-x-0 top-0 h-0.5', style.bar)} />
      <CardContent className={cn('p-3', compact && 'p-2.5')}>
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="text-2xs font-semibold uppercase tracking-wider text-muted">{VITAL_SHORT[name]} p75</div>
            <div className={cn('mt-0.5 font-bold tabular-nums tracking-tight', compact ? 'text-xl' : 'text-[1.5rem] leading-none', style.text)}>
              {formatRumVital(name, metric.p75)}
            </div>
            <div className="mt-0.5 truncate text-2xs text-muted">{VITAL_LABEL[name]}</div>
          </div>
          <Badge variant={lowConfidence ? 'outline' : style.badge} title={confidenceTitle(metric.samples)}>{lowConfidence ? `${style.label} · indicative` : style.label}</Badge>
        </div>
        <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-surface2" aria-hidden>
          <div className={cn('h-full rounded-full', style.bar)} style={{ width: `${width}%` }} />
        </div>
        <div className="mt-1 flex items-center justify-between gap-2 text-2xs text-muted">
          <span title={confidenceTitle(metric.samples)}>{metric.samples.toLocaleString()} {metric.samples === 1 ? 'sample' : 'samples'}{lowConfidence ? ` · fewer than ${MIN_CONFIDENT_SAMPLES}` : ''}</span>
          {delta}
          <span>Good ≤ {formatRumVital(name, limits.good)}</span>
        </div>
        {hasDistribution && (
          <div className="mt-2">
            <div className="flex h-1.5 overflow-hidden rounded-full bg-surface2" aria-label="Experience distribution">
              <div className="bg-success" style={{ width: `${Math.max(0, distribution.good ?? 0)}%` }} />
              <div className="bg-warning" style={{ width: `${Math.max(0, distribution.needsImprovement ?? 0)}%` }} />
              <div className="bg-danger" style={{ width: `${Math.max(0, distribution.poor ?? 0)}%` }} />
            </div>
            <div className="mt-1 flex justify-between text-2xs text-muted">
              <span>{distribution.good == null ? '—' : `${distribution.good.toFixed(0)}% good`}</span>
              {metric.rated_samples != null && metric.rated_samples < metric.samples && (
                <span title="Buckets written before the distribution counters existed contribute to p75 but not to this split.">split over {metric.rated_samples.toLocaleString()} rated</span>
              )}
              <span>{distribution.poor == null ? '—' : `${distribution.poor.toFixed(0)}% poor`}</span>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}

/**
 * Field-experience score: the ring, the band and how many Core Web Vitals
 * pass at p75. A thin sample keeps the "Low sample · indicative" marker.
 */
export function RumExperienceCard({
  vitals,
  className,
}: {
  vitals: { lcp: RumVitalMetric; inp: RumVitalMetric; cls: RumVitalMetric }
  className?: string
}) {
  const assessment = coreWebVitalsAssessment(vitals)
  const style = BAND_STYLE[assessment.band]
  const measured = assessment.parts.filter((part) => part.samples > 0)
  const lowSample = measured.some((part) => isLowConfidence(part.samples))
  return (
    <div className={cn('flex items-center gap-4 rounded-[10px] border border-border bg-surface p-[18px]', className)}>
      <ScoreRing score={assessment.score} band={assessment.band} label={assessment.score == null ? 'Experience score not available yet' : `Experience score ${assessment.score} of 100`} />
      <div className="flex min-w-0 flex-col gap-1">
        <span className="text-2xs font-semibold uppercase tracking-wider text-muted">Field experience</span>
        <span className={cn('text-xl font-bold', style.text)}>{assessment.rated === 0 ? 'No data' : style.label}</span>
        <span className="text-sm text-text2">
          {assessment.rated === 0
            ? 'Waiting for finalized Core Web Vital samples.'
            : `${assessment.goodCount} of ${assessment.rated} Core Web Vitals pass at p75.`}
        </span>
        {lowSample && (
          <span className="self-start whitespace-nowrap rounded-md bg-surface2 px-2 py-0.5 text-xs font-semibold text-text2" title={`At least one Core Web Vital has fewer than ${MIN_CONFIDENT_SAMPLES} samples.`}>
            Low sample · indicative
          </span>
        )}
      </div>
    </div>
  )
}

export function RumMetricCell({ name, value, samples }: { name: RumVitalName; value: number | null | undefined; samples?: number }) {
  const band = vitalBand(name, value)
  const lowConfidence = isLowConfidence(samples)
  return (
    <div className="text-right" title={confidenceTitle(samples)}>
      <div className={cn(
        'whitespace-nowrap font-mono text-xs tabular-nums',
        band === 'good' && 'text-success',
        band === 'needs-improvement' && 'text-warning',
        band === 'poor' && 'text-danger',
        band === 'no-data' && 'text-muted',
        lowConfidence && 'opacity-60',
      )}>{value == null ? '—' : formatRumVital(name, value)}{lowConfidence && <span aria-hidden className="ml-0.5 text-muted">~</span>}</div>
      {samples != null && <div className="text-2xs text-muted">n={samples.toLocaleString()}{lowConfidence ? ' · low' : ''}</div>}
    </div>
  )
}

/** Labelled p75 tile with its Core Web Vitals rating, for detail panels. */
export function RumVitalTile({ name, value, samples }: { name: RumVitalName; value: number | null | undefined; samples?: number }) {
  const band = vitalBand(name, value)
  const style = BAND_STYLE[band]
  const lowConfidence = isLowConfidence(samples)
  return (
    <div className={cn('rounded-lg border bg-surface2/35 p-2.5', lowConfidence ? 'border-dashed border-border' : style.border)} title={confidenceTitle(samples)}>
      <div className="flex items-center justify-between gap-2">
        <span className="text-2xs font-semibold uppercase tracking-wider text-muted">{VITAL_SHORT[name]} p75</span>
        <span className={cn('h-1.5 w-1.5 rounded-full', style.bar, lowConfidence && 'opacity-50')} aria-hidden />
      </div>
      <div className={cn('mt-1 font-mono text-sm font-semibold tabular-nums', style.text, lowConfidence && 'opacity-70')}>{formatRumVital(name, value)}{lowConfidence && <span aria-hidden className="ml-0.5 text-muted">~</span>}</div>
      <div className="mt-0.5 truncate text-2xs text-muted" title={VITAL_LABEL[name]}>
        {band === 'no-data' ? VITAL_LABEL[name] : lowConfidence ? `Indicative · n=${samples!.toLocaleString()}` : `${style.label}${samples != null ? ` · n=${samples.toLocaleString()}` : ''}`}
      </div>
    </div>
  )
}

export function QueryErrorPanel({ error, label = 'RUM data', onRetry }: { error: unknown; label?: string; onRetry?: () => void }) {
  return (
    <Card className="border-danger/30">
      <CardContent className="flex flex-col items-center py-8 text-center">
        <AlertTriangle className="h-7 w-7 text-danger/70" aria-hidden />
        <div className="mt-2 text-sm font-semibold text-text">Could not load {label}</div>
        <p className="mt-1 max-w-lg text-xs text-muted">{apiErrorMessage(error, 'The analytics service did not respond.')}</p>
        {onRetry && <Button variant="outline" size="sm" className="mt-3" onClick={onRetry}><RefreshCw className="h-3.5 w-3.5" /> Retry</Button>}
      </CardContent>
    </Card>
  )
}

export function RumPageSkeleton() {
  return (
    <div className="space-y-4" aria-label="Loading RUM dashboard">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-6">
        {Array.from({ length: 6 }).map((_, index) => <Skeleton key={index} className="h-24" />)}
      </div>
      <div className="grid gap-3 xl:grid-cols-4">
        <Skeleton className="h-36" />
        <Skeleton className="h-36" />
        <Skeleton className="h-36" />
        <Skeleton className="h-36" />
      </div>
      <Skeleton className="h-72" />
      <div className="grid gap-3 lg:grid-cols-2"><Skeleton className="h-60" /><Skeleton className="h-60" /></div>
    </div>
  )
}

export function RumEmptyState({
  title,
  description,
  action,
  icon: Icon = Globe2,
}: {
  title: string
  description: string
  action?: ReactNode
  icon?: LucideIcon
}) {
  return (
    <div className="flex flex-col items-center justify-center px-4 py-10 text-center">
      <span className="flex h-10 w-10 items-center justify-center rounded-xl bg-primary/10 text-primary"><Icon className="h-4 w-4" /></span>
      <h3 className="mt-2.5 text-sm font-semibold text-text">{title}</h3>
      <p className="mt-1 max-w-xl text-xs leading-relaxed text-muted">{description}</p>
      {action && <div className="mt-3">{action}</div>}
    </div>
  )
}

export function RumSectionHeader({
  id,
  title,
  description,
  action,
}: {
  id?: string
  title: string
  description?: string
  action?: ReactNode
}) {
  return (
    <div className="mb-1.5 flex items-end justify-between gap-3">
      <div className="min-w-0">
        <h3 id={id} className="text-sm font-semibold tracking-tight text-text">{title}</h3>
        {description && <p className="text-xs text-muted">{description}</p>}
      </div>
      {action}
    </div>
  )
}

/** "6 routes" / "1 route": explorer counts singularize a count of one. */
export function rumCountLabel(total: number | undefined, noun: string): string {
  const shown = total ?? 0
  const label = shown === 1 && noun.endsWith('s') ? noun.slice(0, -1) : noun
  return `${fmtCount(shown)} ${label}`
}

export function RumTableCard({ title, description, actions, notice, children, footer, embedded }: {
  title: string
  description?: string
  actions?: ReactNode
  notice?: ReactNode
  children: ReactNode
  footer?: ReactNode
  embedded?: boolean
}) {
  if (embedded) {
    return (
      <div>
        {notice}
        {children}
        {footer}
      </div>
    )
  }
  return (
    <Card className="overflow-hidden">
      <CardHeader className="flex-row items-center justify-between gap-3 border-b border-border px-3 py-2">
        <div className="min-w-0">
          <CardTitle className="text-sm">{title}</CardTitle>
          {description && <p className="text-xs text-muted">{description}</p>}
        </div>
        {actions}
      </CardHeader>
      {notice}
      <CardContent className="p-0">{children}</CardContent>
      {footer}
    </Card>
  )
}

export function RumCoverageNotice({ coverage, showRetention = false }: { coverage?: RumCoverage; showRetention?: boolean }) {
  if (!coverage || (!coverage.partial && !showRetention)) return null
  return (
    <div role="status" className="flex items-start gap-2 border-b border-warning/25 bg-warning/10 px-3 py-1.5 text-xs leading-snug text-text2">
      <Clock3 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" aria-hidden />
      {coverage.partial ? <span>
        <span className="font-semibold text-text">90-day rollup:</span>{' '}
        overview and trends cover {coverage.rollup_retention_days} days; event-level rows cover the latest {coverage.raw_retention_days} days.
      </span> : <span>{coverage.message || `Event-level detail is retained for ${coverage.raw_retention_days} days.`}</span>}
    </div>
  )
}

export function RumSamplingNotice({ sampling }: { sampling?: RumSamplingMetadata }) {
  if (!sampling?.includes_retained_unsampled_errors) return null
  return (
    <div role="status" className="flex items-start gap-2 border-b border-info/25 bg-info/5 px-3 py-1.5 text-xs leading-snug text-text2">
      <Activity className="mt-0.5 h-3.5 w-3.5 shrink-0 text-info" aria-hidden />
      <span><span className="font-semibold text-text">Sampling-aware errors:</span> forced unsampled errors remain visible here; aggregate session-impact rates use the sampled cohort.</span>
    </div>
  )
}

export function SortableTh({
  label,
  sortKey,
  activeSort,
  order,
  onSort,
  className,
}: {
  label: string
  sortKey: string
  activeSort: string
  order: RumSortOrder
  onSort: (key: string) => void
  className?: string
}) {
  const active = activeSort === sortKey
  return (
    <Th className={className} aria-sort={active ? (order === 'asc' ? 'ascending' : 'descending') : 'none'}>
      <button
        type="button"
        onClick={() => onSort(sortKey)}
        className={cn('inline-flex w-full items-center gap-1 whitespace-nowrap hover:text-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40', className?.includes('text-right') && 'justify-end')}
      >
        {label}<span aria-hidden className={active ? 'text-primary' : 'text-muted/40'}>{active ? order === 'asc' ? '↑' : '↓' : '↕'}</span>
      </button>
    </Th>
  )
}

export function RumPager({
  page,
  pageSize,
  total,
  noun,
  onPage,
  onPageSize,
}: {
  page: number
  pageSize: number
  total: number
  noun: string
  onPage: (page: number) => void
  onPageSize: (size: number) => void
}) {
  if (!total) return null
  const pageCount = Math.max(1, Math.ceil(total / pageSize))
  const safePage = Math.min(page, pageCount)
  const first = (safePage - 1) * pageSize + 1
  const last = Math.min(total, safePage * pageSize)
  const nounLabel = total === 1 && noun.endsWith('s') ? noun.slice(0, -1) : noun
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border px-3 py-1.5 text-xs">
      <span className="text-muted">{first.toLocaleString()}–{last.toLocaleString()} of <span className="font-medium text-text2">{total.toLocaleString()}</span> {nounLabel}</span>
      <div className="flex items-center gap-2">
        <select
          aria-label={`${noun} per page`}
          value={pageSize}
          onChange={(event) => onPageSize(Number(event.target.value))}
          className="h-7 rounded-md border border-border bg-surface px-1.5 text-xs text-text2"
        >
          {[25, 50, 100].map((size) => <option key={size} value={size}>{size} / page</option>)}
        </select>
        <Button size="sm" variant="outline" className="h-7 w-7 p-0" aria-label="Previous page" disabled={safePage <= 1} onClick={() => onPage(safePage - 1)}><ChevronLeft className="h-3.5 w-3.5" /></Button>
        <span className="min-w-[64px] text-center tabular-nums text-muted">{safePage} / {pageCount}</span>
        <Button size="sm" variant="outline" className="h-7 w-7 p-0" aria-label="Next page" disabled={safePage >= pageCount} onClick={() => onPage(safePage + 1)}><ChevronRight className="h-3.5 w-3.5" /></Button>
      </div>
    </div>
  )
}

export function TracePivot({ traceId, label = 'View trace', compact = false }: { traceId?: string | null; label?: string; compact?: boolean }) {
  const location = useLocation()
  if (!traceId) return <span className="text-xs text-muted">—</span>
  const returnTo = `${location.pathname}${location.search}`
  const query = new URLSearchParams({ from: 'rum', rum_return: returnTo })
  return (
    <Link
      to={`/apm/traces/${traceId}?${query}`}
      state={{ returnTo }}
      onClick={(event) => event.stopPropagation()}
      className={cn('inline-flex items-center gap-1 font-medium text-primary hover:underline', compact ? 'font-mono text-2xs' : 'text-xs')}
      title={`Open backend trace ${traceId}`}
    >
      {compact ? `${traceId.slice(0, 10)}…` : label}<ExternalLink className="h-3 w-3" aria-hidden />
    </Link>
  )
}

export function RefreshIndicator({ active }: { active: boolean }) {
  return active ? <Loader2 className="h-3.5 w-3.5 animate-spin text-muted" aria-label="Refreshing RUM data" /> : null
}

export function SignalTile({ icon: Icon = Activity, label, value, hint, tone = 'primary' }: {
  icon?: LucideIcon
  label: string
  value: ReactNode
  hint?: ReactNode
  tone?: 'primary' | 'success' | 'warning' | 'danger' | 'info' | 'accent' | 'muted'
}) {
  const colors = {
    primary: 'bg-primary/10 text-primary', success: 'bg-success/10 text-success', warning: 'bg-warning/10 text-warning',
    danger: 'bg-danger/10 text-danger', info: 'bg-info/10 text-info', accent: 'bg-accent/10 text-accent', muted: 'bg-surface2 text-muted',
  }
  return (
    <Card>
      <CardContent className="flex items-start gap-2.5 p-3">
        <span className={cn('flex h-8 w-8 shrink-0 items-center justify-center rounded-lg', colors[tone])}><Icon className="h-4 w-4" /></span>
        <div className="min-w-0">
          <div className="text-2xs font-semibold uppercase tracking-wider text-muted">{label}</div>
          <div className="mt-0.5 text-xl font-bold tabular-nums text-text">{value}</div>
          {hint && <div className="mt-1 text-2xs text-muted">{hint}</div>}
        </div>
      </CardContent>
    </Card>
  )
}
