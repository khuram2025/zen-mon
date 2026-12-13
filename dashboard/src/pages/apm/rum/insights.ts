/**
 * Sentences and rankings the RUM pages derive from the API figures.
 *
 * Every function here is pure: it reads only what the endpoints returned and
 * words only what those figures show. When a figure is missing the sentence
 * is left out rather than guessed.
 */
import type {
  RumBreakdownSide,
  RumError,
  RumErrorStateCounts,
  RumOverview,
  RumTimeseries,
  RumVitalAttribution,
  RumView,
} from '@/types/apm'
import { isLowConfidence, parseUtc, VITAL_LIMITS, vitalBand, type RumVitalBand, type RumVitalName } from './model'
import { phaseSegments, type PhaseSegment } from './RumBreakdown'

export type InsightTone = 'good' | 'warn' | 'bad' | 'neutral'

const CORE = ['lcp', 'inp', 'cls'] as const
type CoreVital = typeof CORE[number]

export const VITAL_SHORT: Record<RumVitalName, string> = { lcp: 'LCP', inp: 'INP', cls: 'CLS', fcp: 'FCP', ttfb: 'TTFB', load: 'Load' }
export const VITAL_NAME: Record<RumVitalName, string> = {
  lcp: 'Largest Contentful Paint',
  inp: 'Interaction to Next Paint',
  cls: 'Cumulative Layout Shift',
  fcp: 'First Contentful Paint',
  ttfb: 'Time to First Byte',
  load: 'Full page load',
}

export function fmtVital(name: RumVitalName, value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return 'no data'
  if (name === 'cls') return value.toFixed(3)
  if (value >= 1000) return `${(value / 1000).toFixed(2)} s`
  return `${Math.round(value)} ms`
}

/** Threshold as the boards write it (`2.5 s`, `200 ms`, `0.1`). */
export function fmtLimit(name: RumVitalName, value: number): string {
  if (name === 'cls') return String(value)
  if (value >= 1000) return `${Number((value / 1000).toFixed(1))} s`
  return `${value} ms`
}

function pctText(value: number, digits?: number): string {
  const places = digits ?? (Math.abs(value) < 10 && value !== 0 ? 1 : 0)
  return `${value.toFixed(places)}%`
}

/* ── Change against the prior window ───────────────────────────────────── */

export interface Change {
  text: string
  tone: InsightTone
}

/** `▼ 24.3% faster` / `▲ 16.9% worse` for a vital p75. */
export function vitalChange(name: RumVitalName, current: number | null | undefined, previous: number | null | undefined): Change | null {
  if (current == null || previous == null || !Number.isFinite(current) || !Number.isFinite(previous) || previous <= 0) return null
  const diff = (current - previous) / previous
  if (Math.abs(diff) < 0.0005) return { text: 'unchanged', tone: 'neutral' }
  const lower = diff < 0
  const word = name === 'cls' ? (lower ? 'better' : 'worse') : (lower ? 'faster' : 'slower')
  return { text: `${lower ? '▼' : '▲'} ${pctText(Math.abs(diff) * 100, 1)} ${word}`, tone: lower ? 'good' : 'warn' }
}

/** Relative change of a count (`▲ 35.7%`), `new` when the prior window had none. */
export function countChange(current: number | null | undefined, previous: number | null | undefined, { lowerIsBetter = false, neutral = false } = {}): Change | null {
  if (current == null || previous == null) return null
  if (previous === 0) return current > 0 ? { text: 'new', tone: neutral ? 'neutral' : lowerIsBetter ? 'bad' : 'good' } : null
  const diff = (current - previous) / previous
  if (Math.abs(diff) < 0.0005) return { text: 'unchanged', tone: 'neutral' }
  const better = lowerIsBetter ? diff < 0 : diff > 0
  const text = `${diff > 0 ? '▲' : '▼'} ${pctText(Math.abs(diff) * 100, Math.abs(diff) >= 1 ? 0 : 1)}`
  return { text, tone: neutral ? 'neutral' : better ? 'good' : 'bad' }
}

/** Change of a rate in percentage points (`▲ 26.3 pp`). Rates are fractions. */
export function pointChange(current: number | null | undefined, previous: number | null | undefined, lowerIsBetter = true): Change | null {
  if (current == null || previous == null || !Number.isFinite(current) || !Number.isFinite(previous)) return null
  const diff = (current - previous) * 100
  if (Math.abs(diff) < 0.05) return { text: 'unchanged', tone: 'neutral' }
  const better = lowerIsBetter ? diff < 0 : diff > 0
  return { text: `${diff > 0 ? '▲' : '▼'} ${Math.abs(diff).toFixed(1)} pp`, tone: better ? 'good' : 'bad' }
}

/* ── Vital severity and route ranking ──────────────────────────────────── */

const BAND_RANK: Record<RumVitalBand, number> = { poor: 2, 'needs-improvement': 1, good: 0, 'no-data': -1 }

/** Higher is worse: the band first, then how far past the good limit. */
export function vitalSeverity(name: RumVitalName, value: number | null | undefined): number {
  const band = vitalBand(name, value)
  if (band === 'no-data' || value == null) return -1
  return BAND_RANK[band] * 10 + Math.min(value / VITAL_LIMITS[name].good, 9.99)
}

export interface RouteVitals {
  lcp: number | null
  inp: number | null
  cls: number | null
}

export function worstVital(row: RouteVitals): { name: CoreVital; severity: number } | null {
  let worst: { name: CoreVital; severity: number } | null = null
  for (const name of CORE) {
    const severity = vitalSeverity(name, row[name])
    if (severity < 0) continue
    if (!worst || severity > worst.severity) worst = { name, severity }
  }
  return worst
}

/** Routes ordered by their worst Core Web Vital (unmeasured routes last, then by traffic). */
export function rankRoutesByWorstVital<T extends { views: number }>(rows: T[], vitalsOf: (row: T) => RouteVitals): T[] {
  return [...rows].sort((a, b) => {
    const wa = worstVital(vitalsOf(a))?.severity ?? -1
    const wb = worstVital(vitalsOf(b))?.severity ?? -1
    if (wa !== wb) return wb - wa
    return b.views - a.views
  })
}

export const viewVitals = (view: RumView): RouteVitals => ({ lcp: view.lcp_p75, inp: view.inp_p75, cls: view.cls_p75 })

/* ── What needs attention ──────────────────────────────────────────────── */

export interface AttentionCard {
  key: 'reliability' | 'experience' | 'data'
  tone: InsightTone
  tag: string
  figure: string
  title: string
  /** Sentence parts; `code` parts render in mono. */
  body: Array<{ text: string; code?: boolean }>
  link: { label: string; target: 'errors' | 'web-vitals' | 'collection' }
  /** Sessions or page views affected, the ranking key. */
  affected: number
}

export interface AttentionInput {
  overview: RumOverview
  errors?: RumError[]
  errorGroups?: number
  views?: RumView[]
  attribution?: Partial<Record<CoreVital, RumVitalAttribution[]>>
  health?: { accepted?: number; rejected?: number; dropped?: number }
}

const VERB: Record<CoreVital, string> = { lcp: 'paints in', inp: 'responds in', cls: 'shifts' }
const VITAL_TITLE: Record<CoreVital, (routes: number) => string> = {
  lcp: (n) => (n ? `Pages paint slowly on ${n === 1 ? 'one route' : n === 2 ? 'two routes' : `${n} routes`}` : 'Some pages paint slowly'),
  inp: (n) => (n ? `Interactions respond slowly on ${n === 1 ? 'one route' : n === 2 ? 'two routes' : `${n} routes`}` : 'Some interactions respond slowly'),
  cls: (n) => (n ? `Layout shifts are poor on ${n === 1 ? 'one route' : n === 2 ? 'two routes' : `${n} routes`}` : 'Some page views shift their layout'),
}
const VITAL_LINK: Record<CoreVital, string> = { lcp: 'See the slowest paints', inp: 'See the slow interactions', cls: 'See the shifting elements' }

function oneIn(rate: number): string {
  if (rate >= 0.95) return 'Nearly every session hit a JavaScript error'
  const n = Math.round(1 / rate)
  if (n <= 1) return 'Most sessions hit a JavaScript error'
  return `1 in ${n} sessions hit a JavaScript error`
}

export function attentionCards(input: AttentionInput): AttentionCard[] {
  const { overview: d } = input
  const cards: AttentionCard[] = []
  const prev = d.previous

  // Reliability: sampled sessions with at least one JavaScript error.
  const rate = d.rates.error_session_rate
  if (rate != null && rate > 0 && d.totals.error_sessions > 0) {
    const body: AttentionCard['body'] = [{ text: `${pctText(rate * 100, 1)} errored sessions` }]
    const prevRate = prev?.rates.error_session_rate
    if (prevRate != null) {
      const diff = rate - prevRate
      body[0].text += Math.abs(diff) < 0.0005 ? `, unchanged from the prior window.` : `, ${diff > 0 ? 'up' : 'down'} from ${pctText(prevRate * 100, prevRate === 0 ? 0 : 1)}.`
    } else body[0].text += '.'
    const top = input.errors?.[0]
    const totalErrors = d.totals.errors
    if (top && totalErrors > 0) {
      const label = top.error_type || 'error'
      if (top.count / totalErrors > 0.5) body.push({ text: ` Most come from one ${label} on ` }, { text: top.view_name || '/', code: true }, { text: '.' })
      else body.push({ text: ` The most frequent is a ${label} on ` }, { text: top.view_name || '/', code: true }, { text: ` (${top.count.toLocaleString()} of ${totalErrors.toLocaleString()} events).` })
    }
    const groups = input.errorGroups ?? d.explorer?.errors
    cards.push({
      key: 'reliability',
      tone: 'bad',
      tag: 'Reliability',
      figure: `${d.totals.error_sessions.toLocaleString()} of ${d.totals.sessions.toLocaleString()} sessions`,
      title: oneIn(rate),
      body,
      link: { label: groups ? `Open the ${groups.toLocaleString()} error group${groups === 1 ? '' : 's'}` : 'Open the errors', target: 'errors' },
      affected: d.totals.error_sessions,
    })
  }

  // Experience: the Core Web Vital with the largest share of poor page views.
  const candidates = CORE
    .map((name) => ({ name, metric: d.vitals[name], band: vitalBand(name, d.vitals[name].p75) }))
    .filter((item) => item.metric.samples > 0 && ((item.metric.poor_pct ?? 0) > 0 || item.band === 'needs-improvement' || item.band === 'poor'))
    .sort((a, b) => (b.metric.poor_pct ?? 0) - (a.metric.poor_pct ?? 0) || BAND_RANK[b.band] - BAND_RANK[a.band])
  const worst = candidates[0]
  if (worst) {
    const name = worst.name
    const poorShare = worst.metric.poor_pct ?? 0
    const routes = (input.views ?? []).filter((view) => vitalBand(name, view[`${name}_p75`]) === 'poor')
      .sort((a, b) => (b[`${name}_p75`] ?? 0) - (a[`${name}_p75`] ?? 0))
    const parts: AttentionCard['body'] = []
    const mentions: Array<{ route: string; element?: string; value: number }> = routes.slice(0, 2).map((view) => ({ route: view.view_name || '/', value: view[`${name}_p75`] as number }))
    if (mentions.length < 2) {
      const named = new Set(mentions.map((mention) => mention.route))
      for (const row of input.attribution?.[name] ?? []) {
        if (mentions.length >= 2) break
        if (row.p75 == null || vitalBand(name, row.p75) !== 'poor' || named.has(row.view_name)) continue
        mentions.push({ route: row.view_name || '/', element: row.element, value: row.p75 })
        named.add(row.view_name)
      }
    }
    mentions.forEach((mention, index) => {
      if (index > 0) parts.push({ text: ' and ' })
      if (mention.element) parts.push({ text: index === 0 ? 'The element ' : 'the element ' }, { text: mention.element, code: true }, { text: ' on ' }, { text: mention.route, code: true }, { text: ` ${VERB[name]} ${fmtVital(name, mention.value)}` })
      else parts.push({ text: mention.route, code: true }, { text: ` ${VERB[name]} ${fmtVital(name, mention.value)}` })
    })
    if (parts.length) parts.push({ text: '. ' })
    else parts.push({ text: `${VITAL_SHORT[name]} p75 is ${fmtVital(name, worst.metric.p75)}. ` })
    parts.push({ text: `Good is ${fmtLimit(name, VITAL_LIMITS[name].good)} or less.` })
    const affected = Math.round((poorShare / 100) * worst.metric.samples)
    cards.push({
      key: 'experience',
      tone: poorShare >= 25 || worst.band === 'poor' ? 'bad' : 'warn',
      tag: 'Experience',
      figure: poorShare > 0 ? `${pctText(poorShare, 0)} poor ${VITAL_SHORT[name]}` : `${VITAL_SHORT[name]} ${fmtVital(name, worst.metric.p75)}`,
      title: VITAL_TITLE[name](routes.length),
      body: parts,
      link: { label: VITAL_LINK[name], target: 'web-vitals' },
      affected,
    })
  }

  // Data quality: events the browser SDK discarded, and thin vital samples.
  const accepted = input.health?.accepted ?? 0
  const rejected = input.health?.rejected ?? 0
  const dropped = input.health?.dropped ?? 0
  const samples = CORE.map((name) => d.vitals[name].samples).filter((n) => n > 0)
  const thin = samples.length > 0 && samples.some((n) => isLowConfidence(n))
  const sampleText = thin ? ` Vitals rest on ${Math.min(...samples) === Math.max(...samples) ? Math.min(...samples) : `${Math.min(...samples)} to ${Math.max(...samples)}`} samples, so treat them as indicative.` : ''
  if (dropped > 0) {
    const share = dropped / Math.max(accepted + dropped, 1)
    cards.push({
      key: 'data',
      tone: 'warn',
      tag: 'Data quality',
      figure: `${dropped.toLocaleString()} dropped`,
      title: share >= 0.5 ? `${pctText(share * 100, 0)} of browser events never landed` : `${dropped.toLocaleString()} browser events never landed`,
      body: [{ text: `${accepted.toLocaleString()} accepted and ${dropped.toLocaleString()} dropped by the browser SDK in this window${rejected ? `; ${rejected.toLocaleString()} rejected since the collector started` : ''}.${sampleText}` }],
      link: { label: 'Check sampling and quota', target: 'collection' },
      affected: 0,
    })
  } else if (thin) {
    cards.push({
      key: 'data',
      tone: 'neutral',
      tag: 'Data quality',
      figure: `n = ${Math.min(...samples)}`,
      title: 'Vitals rest on few samples',
      body: [{ text: sampleText.trim() }],
      link: { label: 'Check sampling and quota', target: 'collection' },
      affected: 0,
    })
  }
  return cards.sort((a, b) => b.affected - a.affected)
}

/* ── Traffic by bucket ─────────────────────────────────────────────────── */

export interface TrafficBucket {
  start: number
  views: number
  errors: number
}

const DISPLAY_STEPS = [60, 300, 900, 1800, 3600, 10_800, 21_600, 43_200, 86_400]

/** Bar width for the traffic chart: at most about 30 bars, never finer than the API bucket. */
export function displayStep(bucketSeconds: number, spanMs: number): number {
  const target = spanMs / 1000 / 30
  return DISPLAY_STEPS.find((step) => step >= target && step >= bucketSeconds) ?? Math.max(bucketSeconds, 86_400)
}

export function stepLabel(seconds: number): string {
  if (seconds === 3600) return 'hour'
  if (seconds === 86_400) return 'day'
  if (seconds < 3600) return `${seconds / 60} minutes`
  return `${seconds / 3600} hours`
}

export function trafficBuckets(timeseries: RumTimeseries | undefined, fromIso: string | undefined, toIso: string | undefined): { step: number; buckets: TrafficBucket[] } {
  if (!timeseries?.bucket_seconds) return { step: 0, buckets: [] }
  const to = parseUtc(toIso) || Date.now()
  const fromParsed = parseUtc(fromIso)
  const from = Number.isFinite(fromParsed) && fromParsed < to ? fromParsed : to - 86_400_000
  const step = displayStep(timeseries.bucket_seconds, to - from)
  const size = step * 1000
  const start = Math.floor(from / size) * size
  const count = Math.min(400, Math.max(1, Math.ceil((to - start) / size)))
  const buckets: TrafficBucket[] = Array.from({ length: count }, (_, index) => ({ start: start + index * size, views: 0, errors: 0 }))
  for (const point of timeseries.series) {
    const index = Math.floor((parseUtc(point.timestamp) - start) / size)
    if (index < 0 || index >= count) continue
    buckets[index].views += point.views
    buckets[index].errors += point.errors
  }
  return { step, buckets }
}

/**
 * The shortest run of buckets holding at least 60 % of the page views, when
 * that run is short enough (a quarter of the window or less) to call the
 * traffic concentrated.
 */
export function busiestStretch(buckets: TrafficBucket[]): { from: number; to: number; share: number } | null {
  const total = buckets.reduce((sum, bucket) => sum + bucket.views, 0)
  if (total <= 0 || buckets.length < 4) return null
  let best: { i: number; j: number } | null = null
  let sum = 0
  let i = 0
  for (let j = 0; j < buckets.length; j += 1) {
    sum += buckets[j].views
    while (i < j && sum - buckets[i].views >= total * 0.6) { sum -= buckets[i].views; i += 1 }
    if (sum >= total * 0.6 && (!best || j - i < best.j - best.i)) best = { i, j }
  }
  if (!best || best.j - best.i + 1 > buckets.length / 4) return null
  const share = buckets.slice(best.i, best.j + 1).reduce((s, b) => s + b.views, 0) / total
  return { from: buckets[best.i].start, to: buckets[best.j].start, share }
}

/* ── Where the time goes ───────────────────────────────────────────────── */

const SHORT_PHASE: Record<string, string> = { wait: 'Wait', processing: 'Render', blocked: 'Queued' }

export function sidePhases(side?: RumBreakdownSide): PhaseSegment[] {
  if (!side || side.samples <= 0) return []
  return phaseSegments({
    redirect_ms: side.phases.redirect ?? 0,
    dns_ms: side.phases.dns ?? 0,
    connect_ms: side.phases.connect ?? 0,
    tls_ms: side.phases.tls ?? 0,
    wait_ms: side.phases.wait ?? 0,
    download_ms: side.phases.download ?? 0,
    blocked_ms: side.phases.blocked ?? 0,
    processing_ms: side.phases.processing ?? 0,
    server_ms: side.server_p75 ?? 0,
    db_ms: side.db_p75 ?? 0,
    has_server_timing: side.server_samples > 0,
  }).map((segment) => ({ ...segment, label: SHORT_PHASE[segment.key] ?? segment.label }))
}

/**
 * Page loads headline: every timed load is counted, and the headline time is
 * the phase-split population's p75 when there is one (so it matches the bar),
 * else the p75 load time of all loads. `unsplit` loads carry no phase split.
 */
export function pageLoadSummary(side?: RumBreakdownSide): { count: number; total: number | null; split: number; unsplit: number } {
  const split = side?.samples ?? 0
  const count = Math.max(side?.loads ?? 0, split)
  const total = split > 0 && side?.duration_p75 != null ? side.duration_p75 : side?.load_p75 ?? side?.duration_p75 ?? null
  return { count, total, split, unsplit: Math.max(0, count - split) }
}

export function bottleneckSentence(segments: PhaseSegment[]): string | null {
  const total = segments.reduce((sum, segment) => sum + segment.ms, 0)
  if (total <= 0) return null
  const top = [...segments].sort((a, b) => b.ms - a.ms)[0]
  const share = top.ms / total
  const pctLabel = pctText(share * 100, 0)
  switch (top.key) {
    case 'processing':
      return share >= 0.5
        ? 'Rendering in the browser is the bottleneck, not the network or server.'
        : `Rendering in the browser is the largest phase (${pctLabel}).`
    case 'wait':
      return `Waiting for the first byte, network plus server time, is the largest phase (${pctLabel}).`
    case 'network':
      return `Network time is the largest phase (${pctLabel}).`
    case 'server':
      return `Application execution on the server is the largest phase (${pctLabel}).`
    case 'db':
      return `Database time is the largest phase (${pctLabel}).`
    case 'download':
      return `Downloading the response is the largest phase (${pctLabel}).`
    case 'blocked':
      return `Requests wait in the browser's queue longest (${pctLabel}).`
    default:
      return `Connection setup (${top.label}) is the largest phase (${pctLabel}).`
  }
}

/* ── Errors ────────────────────────────────────────────────────────────── */

/** "All new in this window" style caption for an error list. */
export function errorNewness(counts: RumErrorStateCounts | null | undefined): string | null {
  if (!counts || counts.all === 0) return null
  if (counts.new === counts.all) return counts.all === 1 ? 'New in this window' : 'All new in this window'
  if (counts.new === 0) return 'All seen before this window'
  return `${counts.new.toLocaleString()} of ${counts.all.toLocaleString()} new in this window`
}

/**
 * What a browser error message usually means. Only well-defined engine
 * messages are explained; anything else gets no "likely cause".
 */
export function likelyCause(message: string, type?: string): Array<{ text: string; code?: boolean }> | null {
  const text = message || ''
  let match = /^"?\[object Object\]"? is not valid JSON/i.exec(text) || /Unexpected token o in JSON/i.exec(text)
  if (match) return [{ text: 'An object is being passed to ' }, { text: 'JSON.parse', code: true }, { text: ' where a string is expected. The value is usually already parsed, so the second parse fails.' }]
  match = /Cannot read propert(?:y|ies) of (undefined|null)(?: \(reading '([^']+)'\))?/i.exec(text)
  if (match) return match[2]
    ? [{ text: 'Code reads ' }, { text: match[2], code: true }, { text: ` from a value that is ${match[1]}: the object it expects was not there yet, or the request that should fill it failed.` }]
    : [{ text: `Code reads a property from a value that is ${match[1]}.` }]
  match = /^([\w$.]+) is not defined/i.exec(text)
  if (match && (type === 'ReferenceError' || !type)) return [{ text: 'The script uses ' }, { text: match[1], code: true }, { text: ' before it is declared, or the script that declares it did not load on this page.' }]
  match = /^([\w$.]+) is not a function/i.exec(text)
  if (match) return [{ text: 'The script calls ' }, { text: match[1], code: true }, { text: ' but the value there is not a function: often a library that did not load or loaded in another version.' }]
  if (/Script error\.?$/i.test(text)) return [{ text: 'The browser hid the details because the script came from another origin. Serve it with CORS (' }, { text: 'crossorigin', code: true }, { text: ' attribute plus an Access-Control-Allow-Origin header) to see the message.' }]
  if (/Failed to fetch|NetworkError|Load failed/i.test(text)) return [{ text: 'A network request failed before a response arrived: the server was unreachable, the connection dropped, or the browser blocked it.' }]
  return null
}

/* ── Client addresses ──────────────────────────────────────────────────── */

function ipv4(value: string): number[] | null {
  const parts = value.split('.')
  if (parts.length !== 4) return null
  const numbers = parts.map((part) => (/^\d{1,3}$/.test(part) ? Number(part) : Number.NaN))
  return numbers.every((n) => Number.isInteger(n) && n >= 0 && n <= 255) ? numbers : null
}

/** Private, loopback, link-local, CGNAT and unique-local addresses have no country. */
export function isPrivateAddress(value: string): boolean {
  const v4 = ipv4(value)
  if (v4) {
    const [a, b] = v4
    return a === 10 || a === 127 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 169 && b === 254) || (a === 100 && b >= 64 && b <= 127)
  }
  const lower = value.toLowerCase()
  return lower === '::1' || /^f[cd][0-9a-f]{0,2}:/.test(lower) || /^fe[89ab][0-9a-f]?:/.test(lower)
}

/** The /24 (IPv4) or /64 (IPv6) network an address belongs to. */
export function networkOf(value: string): string {
  const v4 = ipv4(value)
  if (v4) return `${v4[0]}.${v4[1]}.${v4[2]}.0/24`
  if (value.includes(':')) {
    const [head] = value.split('::')
    const groups = head.split(':').filter(Boolean)
    if (groups.length >= 4) return `${groups.slice(0, 4).join(':')}::/64`
    return `${value}/64`
  }
  return value
}
