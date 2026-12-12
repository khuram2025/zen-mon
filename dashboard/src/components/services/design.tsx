/**
 * The Service checks look (list and detail boards): cards, uppercase labels,
 * pills, 44px buttons, tables and the daily availability legend, written in
 * the design-system tokens so every density and the dark theme follow.
 */
import { forwardRef, type ButtonHTMLAttributes, type HTMLAttributes, type ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { BAND_FILL, type UptimeBand } from './uptime'

/** `.c` card. */
export function SvcCard({ className, children, ...rest }: HTMLAttributes<HTMLDivElement>) {
  return <div className={cn('rounded-[10px] border border-border bg-surface', className)} {...rest}>{children}</div>
}

/** `.l` uppercase label. */
export const LABEL = 'text-2xs font-semibold uppercase tracking-wider text-muted'
/** `.s` secondary line. */
export const SUB = 'text-xs text-muted'
/** `.h2` card title. */
export const H2 = 'm-0 text-base font-semibold text-text'
/** `.m` figures. */
export const MONO = 'font-mono tabular-nums'

export type Tone = 'g' | 'w' | 'r' | 'n' | 'i'

/** Status pills: g success, w warning, r danger, n neutral, i info. Text uses the 4.5:1 `*-fg` tokens. */
export const PILL_TONE: Record<Tone, string> = {
  g: 'bg-success/15 text-success-fg',
  w: 'bg-warning/15 text-warning-fg',
  r: 'bg-danger/15 text-danger-fg',
  n: 'bg-surface2 text-text2',
  i: 'bg-info/15 text-info-fg',
}

/** Text tone for a figure that carries state. */
export const FIG_TONE: Record<Tone, string> = {
  g: 'text-success-fg',
  w: 'text-warning-fg',
  r: 'text-danger-fg',
  n: 'text-text',
  i: 'text-info-fg',
}

export function Pill({ tone = 'n', className, children, title, mono }: {
  tone?: Tone
  className?: string
  children: ReactNode
  title?: string
  mono?: boolean
}) {
  return (
    <span title={title} className={cn('inline-block whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-semibold', PILL_TONE[tone], mono && MONO, className)}>
      {children}
    </span>
  )
}

/** `.b` button: 44px target, 8px radius; `on` is the filled primary action. */
export function btnClass(on = false, className?: string) {
  return cn(
    'inline-flex min-h-[44px] cursor-pointer items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border px-3 text-sm font-medium transition-colors',
    'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/50 disabled:cursor-not-allowed disabled:opacity-50',
    on
      ? 'border-primary bg-primary text-on-primary hover:bg-primary-hover'
      : 'border-border-strong bg-surface text-text2 hover:bg-surface2 hover:text-text',
    className,
  )
}

export const SvcButton = forwardRef<HTMLButtonElement, ButtonHTMLAttributes<HTMLButtonElement> & { on?: boolean }>(
  ({ on, className, type = 'button', ...rest }, ref) => <button ref={ref} type={type} className={btnClass(on, className)} {...rest} />,
)
SvcButton.displayName = 'SvcButton'

/** `.t` table cells. */
export const TABLE = 'w-full border-separate border-spacing-0 text-sm'
export const TH = 'border-b border-border bg-surface2/60 px-3.5 py-2 text-left text-2xs font-semibold uppercase tracking-wider text-muted'
export const TD = 'border-b border-border/60 px-3.5 py-2.5 text-left font-normal'

/** The availability colour scale, with the words the boards use. */
export const DAY_LEGEND: Array<{ band: UptimeBand; label: string }> = [
  { band: 'perfect', label: '99.95%+' },
  { band: 'good', label: '99%+' },
  { band: 'fair', label: '95%+' },
  { band: 'poor', label: 'under 95%' },
  { band: 'none', label: 'not monitored' },
]

export function DayLegend({ prefix, className, withNone = true }: { prefix?: string; className?: string; withNone?: boolean }) {
  return (
    <div className={cn('flex flex-wrap gap-x-3.5 gap-y-1 text-2xs text-muted', className)}>
      {prefix && <span>{prefix}</span>}
      {DAY_LEGEND.filter((l) => withNone || l.band !== 'none').map((l) => (
        <span key={l.band} className="inline-flex items-center gap-1">
          <span aria-hidden className="inline-block h-2.5 w-2.5 rounded-[2px]" style={{ backgroundColor: BAND_FILL[l.band] }} />
          {l.label}
        </span>
      ))}
    </div>
  )
}

/** Small "■ label" legend entry for chart keys. */
export function Key({ color, label }: { color: string; label: string }) {
  return (
    <span className="inline-flex items-center gap-1">
      <span aria-hidden className="inline-block h-2.5 w-2.5 rounded-[2px]" style={{ backgroundColor: color }} />
      {label}
    </span>
  )
}
