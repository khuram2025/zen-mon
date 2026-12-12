/**
 * Building blocks of the RUM pages (2026-12 redesign): cards, labels, pills,
 * buttons, tables and the small bar charts the boards use. Everything maps the
 * design onto the dashboard tokens (rem type scale, status colours, surfaces),
 * so the display density and the dark NOC theme keep working.
 */
import type { ComponentPropsWithoutRef, KeyboardEvent, ReactNode } from 'react'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/Select'
import { cn } from '@/lib/utils'
import { isLowConfidence, VITAL_LIMITS, vitalBand, type RumVitalBand, type RumVitalName } from './model'

export type Tone = 'good' | 'warn' | 'bad' | 'neutral'

/** Uppercase section / tile label (`.l` in the boards). */
export const EYEBROW = 'text-2xs font-semibold uppercase tracking-wider text-muted'
/** Secondary caption (`.s`). */
export const SUB = 'text-xs text-muted'
/** Card and section title (`.h2`). */
export const H2 = 'text-base font-semibold text-text'
/** Figures that line up (`.m`). */
export const MONO = 'font-mono tabular-nums'
/** Card surface (`.c`). */
export const PANEL = 'rounded-[10px] border border-border bg-surface'
/** Dashed "missing / not yet" box. */
export const DASHED = 'rounded-lg border border-dashed border-border-strong'
/** Outlined button with a 44 px target (`.b`); `BTN_ON` is the pressed / primary state. */
export const BTN = 'inline-flex min-h-[44px] items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border border-border-strong bg-surface px-3 text-sm font-medium text-text2 transition-colors hover:bg-surface2 hover:text-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40 disabled:cursor-not-allowed disabled:opacity-50'
export const BTN_ON = 'border-primary bg-primary text-on-primary hover:bg-primary-hover hover:text-on-primary'
/** Text link in a card. */
export const LINK = 'font-semibold text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40'

export const TONE_TEXT: Record<Tone, string> = {
  good: 'text-success-fg',
  warn: 'text-warning-fg',
  bad: 'text-danger-fg',
  neutral: 'text-text',
}
export const TONE_BAR: Record<Tone, string> = {
  good: 'bg-success',
  warn: 'bg-warning',
  bad: 'bg-danger',
  neutral: 'bg-muted2',
}
export const TONE_PILL: Record<Tone, string> = {
  good: 'bg-success/15 text-success-fg',
  warn: 'bg-warning/15 text-warning-fg',
  bad: 'bg-danger/15 text-danger-fg',
  neutral: 'bg-surface2 text-text2',
}
/** Tinted card (attention cards, notices). */
export const TONE_CARD: Record<Tone | 'info', string> = {
  good: 'border-success/30 bg-success/5',
  warn: 'border-warning/35 bg-warning/5',
  bad: 'border-danger/30 bg-danger/5',
  neutral: 'border-border bg-surface2/50',
  info: 'border-primary/25 bg-primary/5',
}

export function bandTone(band: RumVitalBand): Tone {
  if (band === 'good') return 'good'
  if (band === 'needs-improvement') return 'warn'
  if (band === 'poor') return 'bad'
  return 'neutral'
}

export const BAND_WORD: Record<RumVitalBand, string> = {
  good: 'good',
  'needs-improvement': 'fair',
  poor: 'poor',
  'no-data': 'no data',
}

export function Panel({ className, ...props }: ComponentPropsWithoutRef<'div'>) {
  return <div className={cn(PANEL, className)} {...props} />
}

export function Pill({ tone = 'neutral', mono = false, className, children, title }: { tone?: Tone; mono?: boolean; className?: string; children: ReactNode; title?: string }) {
  return <span title={title} className={cn('inline-block whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-semibold', TONE_PILL[tone], mono && MONO, className)}>{children}</span>
}

/** Section heading with an optional caption on the right (`h2` + `.s`). */
export function SectionHead({ title, caption, id, action, className }: { title: ReactNode; caption?: ReactNode; id?: string; action?: ReactNode; className?: string }) {
  return (
    <div className={cn('flex flex-wrap items-baseline justify-between gap-3', className)}>
      <h2 id={id} className={H2}>{title}</h2>
      {caption && <span className={SUB}>{caption}</span>}
      {action}
    </div>
  )
}

/** Title + caption stacked, with actions on the right: the table-card header. */
export function CardHead({ title, caption, actions, id }: { title: ReactNode; caption?: ReactNode; actions?: ReactNode; id?: string }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
      <div className="min-w-0">
        <h2 id={id} className={H2}>{title}</h2>
        {caption && <div className={SUB}>{caption}</div>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  )
}

/** Pressed-state button group (`role="group"`, `aria-pressed`). */
export function ToggleGroup<T extends string>({ label, value, options, onChange, className }: {
  label: string
  value: T
  options: Array<{ value: T; label: ReactNode; title?: string; disabled?: boolean }>
  onChange: (value: T) => void
  className?: string
}) {
  return (
    <div role="group" aria-label={label} className={cn('flex flex-wrap gap-1.5', className)}>
      {options.map((option) => {
        const on = option.value === value
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={on}
            title={option.title}
            disabled={option.disabled}
            onClick={() => onChange(option.value)}
            className={cn(BTN, on && BTN_ON)}
          >
            {option.label}
          </button>
        )
      })}
    </div>
  )
}

/** "Sort: Views" menu button over the explorer's sort keys. */
export function SortMenu({ value, options, onChange }: { value: string; options: Array<{ value: string; label: string }>; onChange: (value: string) => void }) {
  const current = options.find((option) => option.value === value)
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger className={cn(BTN, 'h-auto w-auto py-0')} aria-label="Sort by">
        <span>Sort: {current?.label ?? value}</span>
      </SelectTrigger>
      <SelectContent>
        {options.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}
      </SelectContent>
    </Select>
  )
}

/* ── Tables (`.t`) ─────────────────────────────────────────────────────── */

export const TABLE = 'w-full border-separate border-spacing-0 text-sm'
export const TH = 'border-b border-border bg-surface2/60 px-3.5 py-2 text-left text-2xs font-semibold uppercase tracking-wider text-muted'
export const TD = 'border-b border-border/60 px-3.5 py-2.5 text-left align-middle font-normal'
export const TBODY = '[&>tr:last-child>*]:border-b-0'
export const ROW_INTERACTIVE = 'cursor-pointer hover:bg-surface2/50 focus:outline-none focus-visible:bg-surface2 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary/40'
/** Selected row: tinted cells, a primary rule on the row header. */
export const ROW_SELECTED = '[&>*]:bg-primary/5 [&>th]:border-l-[3px] [&>th]:border-l-primary'

export function onRowKey(event: KeyboardEvent<HTMLElement>, open: () => void) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  open()
}

/** Plain column header (`<th scope="col">`). */
export function Col({ children, right, className, style }: { children?: ReactNode; right?: boolean; className?: string; style?: React.CSSProperties }) {
  return <th scope="col" style={style} className={cn(TH, right && 'text-right', className)}>{children}</th>
}

/* ── Small charts ──────────────────────────────────────────────────────── */

/** Thin horizontal bar with a track (`width` 0–100). */
export function MiniBar({ width, className, barClass = 'bg-primary', height = 'h-1.5' }: { width: number; className?: string; barClass?: string; height?: string }) {
  return (
    <div className={cn('rounded-full bg-surface3', height, className)} aria-hidden>
      <div className={cn('rounded-full', height, barClass)} style={{ width: `${Math.max(0, Math.min(100, width))}%` }} />
    </div>
  )
}

/** Stacked share bar (`role="img"` with its own description). */
export function ShareBar({ segments, label, height = 'h-3' }: { segments: Array<{ value: number; className: string }>; label: string; height?: string }) {
  const total = segments.reduce((sum, segment) => sum + Math.max(0, segment.value), 0)
  return (
    <div role="img" aria-label={label} className={cn('flex overflow-hidden rounded-full bg-surface3', height)}>
      {total > 0 && segments.map((segment, index) => segment.value > 0 && (
        <div key={index} className={segment.className} style={{ width: `${(segment.value / total) * 100}%` }} />
      ))}
    </div>
  )
}

/**
 * Where a p75 sits against the Core Web Vitals bands: good fills the first
 * half of the track, needs-improvement the next quarter, poor the last.
 */
export function thresholdPosition(name: RumVitalName, value: number | null | undefined): number | null {
  if (value == null || !Number.isFinite(value)) return null
  const { good, poor } = VITAL_LIMITS[name]
  if (value <= good) return (value / good) * 50
  if (value <= poor) return 50 + ((value - good) / (poor - good)) * 25
  return Math.min(100, 75 + ((value - poor) / poor) * 25)
}

export function ThresholdBar({ name, value, className }: { name: RumVitalName; value: number | null | undefined; className?: string }) {
  const position = thresholdPosition(name, value)
  return (
    <div className={cn('relative flex h-2 min-w-[8rem]', className)} aria-hidden>
      <div className="w-1/2 rounded-l bg-success/30" />
      <div className="w-1/4 bg-warning/35" />
      <div className="w-1/4 rounded-r bg-danger/30" />
      {position != null && <div className="absolute -top-[5px] h-[18px] w-1 -translate-x-1/2 rounded-sm bg-text" style={{ left: `${position}%` }} />}
    </div>
  )
}

/** Field-experience ring (0–100). */
export function ScoreRing({ score, band, label }: { score: number | null; band: RumVitalBand; label: string }) {
  const radius = 40
  const circumference = 2 * Math.PI * radius
  const shown = score == null ? 0 : Math.max(0, Math.min(100, score))
  const stroke = band === 'good' ? 'stroke-success' : band === 'needs-improvement' ? 'stroke-warning' : band === 'poor' ? 'stroke-danger' : 'stroke-muted2'
  return (
    <svg viewBox="0 0 96 96" className="h-24 w-24 shrink-0" role="img" aria-label={label}>
      <circle cx="48" cy="48" r={radius} fill="none" strokeWidth="9" className="stroke-surface3" />
      {score != null && (
        <circle cx="48" cy="48" r={radius} fill="none" strokeWidth="9" strokeLinecap="round" className={stroke}
          strokeDasharray={`${(shown / 100) * circumference} ${circumference}`} transform="rotate(-90 48 48)" />
      )}
      <text x="48" y="56" textAnchor="middle" fontSize="26" fontWeight="700" className="fill-text font-sans">{score == null ? '—' : Math.round(score)}</text>
    </svg>
  )
}

/** One vital as a toned pill (`no data` when nothing was measured). */
export function VitalPill({ name, value, samples, showSamples = false }: { name: RumVitalName; value: number | null | undefined; samples?: number; showSamples?: boolean }) {
  const band = vitalBand(name, value)
  const low = isLowConfidence(samples)
  return (
    <div className="text-right">
      <Pill tone={bandTone(band)} mono title={low ? `Low sample: n=${samples}. A single visit can move this figure.` : undefined}>{band === 'no-data' ? 'no data' : formatVital(name, value)}</Pill>
      {showSamples && band !== 'no-data' && samples != null && <div className={cn(SUB, MONO)}>n={samples.toLocaleString()}</div>}
    </div>
  )
}

/** Vital value as the boards print it (`1.27 s`, `152 ms`, `0.059`). */
export function formatVital(name: RumVitalName, value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return 'no data'
  if (name === 'cls') return value.toFixed(3)
  if (value >= 1000) return `${(value / 1000).toFixed(2)} s`
  return `${Math.round(value)} ms`
}

/** `n` with its noun, singular for one (`1 view`, `6 views`). */
export function plural(count: number, noun: string, pluralNoun = `${noun}s`): string {
  return `${count.toLocaleString()} ${count === 1 ? noun : pluralNoun}`
}

/** Percent with one decimal below 10 and whole numbers above (`26.3%`, `78%`). */
export function pct(value: number | null | undefined, digits?: number): string {
  if (value == null || !Number.isFinite(value)) return '—'
  const places = digits ?? (Math.abs(value) < 10 && value !== 0 ? 1 : 0)
  return `${value.toFixed(places)}%`
}

/** Change marker (`▼ 24.3% faster`, `▲ 26.3 pp`) in a tone. */
export function DeltaText({ text, tone, className }: { text: string | null; tone: Tone; className?: string }) {
  if (!text) return null
  return <span className={cn('whitespace-nowrap text-xs font-semibold', tone === 'neutral' ? 'text-text2' : TONE_TEXT[tone], className)}>{text}</span>
}

/** Stat tile of the boards: label, large mono value, optional delta, caption. */
export function StatTile({ label, value, tone = 'neutral', delta, caption, className }: {
  label: ReactNode
  value: ReactNode
  tone?: Tone
  delta?: ReactNode
  caption?: ReactNode
  className?: string
}) {
  return (
    <div className={cn(PANEL, 'flex min-w-0 flex-col gap-0.5 px-4 py-3.5', className)}>
      <span className={EYEBROW}>{label}</span>
      <div className="flex flex-wrap items-baseline gap-2">
        <span className={cn(MONO, 'text-3xl font-semibold leading-tight', TONE_TEXT[tone])}>{value}</span>
        {delta}
      </div>
      {caption && <span className={SUB}>{caption}</span>}
    </div>
  )
}

/** Left-ruled finding ("Why this view is flagged"). */
export function Finding({ tone, title, children, action }: { tone: Tone; title: ReactNode; children?: ReactNode; action?: ReactNode }) {
  const rule = tone === 'bad' ? 'border-l-danger' : tone === 'warn' ? 'border-l-warning' : tone === 'good' ? 'border-l-success' : 'border-l-border-strong'
  return (
    <div className={cn('border-l-[3px] py-0.5 pl-3', rule)}>
      <div className="font-semibold text-text">{title}</div>
      {children && <div className="text-xs text-text2">{children}</div>}
      {action}
    </div>
  )
}

/** Compact figure box used in the detail asides. */
export function MiniStat({ value, label, tone = 'neutral' }: { value: ReactNode; label: ReactNode; tone?: Tone }) {
  return (
    <div className={cn('rounded-lg p-2 text-center', tone === 'bad' ? 'bg-danger/10' : 'bg-surface2/70')}>
      <div className={cn(MONO, 'text-base font-semibold', tone === 'bad' ? 'text-danger-fg' : 'text-text')}>{value}</div>
      <div className={cn(SUB, tone === 'bad' && 'text-danger-fg')}>{label}</div>
    </div>
  )
}

/** "Showing 1–25 of 155 resources" footer with previous / next pages. */
export function ListFooter({ page, pageSize, total, noun, onPage }: { page: number; pageSize: number; total: number; noun: string; onPage: (page: number) => void }) {
  if (!total) return null
  const pages = Math.max(1, Math.ceil(total / pageSize))
  const safe = Math.min(page, pages)
  const first = (safe - 1) * pageSize + 1
  const last = Math.min(total, safe * pageSize)
  const remaining = total - last
  const nounLabel = total === 1 && noun.endsWith('s') ? noun.slice(0, -1) : noun
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 px-4 py-2.5">
      <span className={SUB}>{pages === 1 ? `Showing ${total.toLocaleString()} of ${total.toLocaleString()} ${nounLabel}` : `Showing ${first.toLocaleString()}–${last.toLocaleString()} of ${total.toLocaleString()} ${nounLabel}`}</span>
      {pages > 1 && (
        <div className="flex gap-2">
          <button type="button" className={BTN} disabled={safe <= 1} onClick={() => onPage(safe - 1)}>Previous</button>
          <button type="button" className={BTN} disabled={remaining <= 0} onClick={() => onPage(safe + 1)}>Next {Math.min(pageSize, remaining).toLocaleString()}</button>
        </div>
      )}
    </div>
  )
}

/** Loading / empty / failed body row spanning the table. */
export function StateRow({ columns, children }: { columns: number; children: ReactNode }) {
  return <tr><td colSpan={columns} className="px-4 py-10 text-center text-xs text-muted">{children}</td></tr>
}
