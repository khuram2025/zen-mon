import { Link } from 'react-router-dom'
import { Loader2 } from 'lucide-react'
import { cn, formatDuration, relativeTime } from '@/lib/utils'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from '@/components/ui/DropdownMenu'
import { UptimeBars, buildDaySeries, dayTitle, uptimeBand } from '@/components/services/uptime'
import { shortFailureCause } from '@/components/services/failureReason'
import { formatAvailability } from '@/components/services/detail/format'
import { MONO, Pill, SUB, TD, btnClass, type Tone } from '@/components/services/design'
import { bareTarget, formatExact, parseUtc, type DailyRow, type ListRow } from './model'

export const BAR_DAYS = 30

export type LoadState = 'loading' | 'error' | 'ready'

const TEST_HINT = 'Runs one probe immediately and records its result. It does not change the schedule or the SLA confirmation policy.'

function statusWord(status: string): string {
  if (status === 'up') return 'Up'
  if (status === 'down') return 'Down'
  if (status === 'degraded') return 'Degraded'
  if (status === 'warning') return 'Warning'
  return 'Unknown'
}

/** The row's state pill: paused and stale evidence come before the stored status. */
export function rowPill(c: ListRow, stale: boolean): { label: string; tone: Tone; title?: string } {
  if (!c.enabled) return { label: 'Paused', tone: 'n', title: c.status === 'unknown' ? 'Not probing or alerting' : `Not probing or alerting · last ${statusWord(c.status)}` }
  if (stale) {
    return {
      label: 'Stale', tone: 'w',
      title: !c.last_check_at ? 'No probe result has been recorded yet.' : `Last known ${statusWord(c.status)}: the newest result is older than the check interval allows.`,
    }
  }
  if (c.status === 'up') return { label: 'Up', tone: 'g' }
  if (c.status === 'down') return { label: 'Down', tone: 'r' }
  if (c.status === 'warning' || c.status === 'degraded') return { label: statusWord(c.status), tone: 'w' }
  return { label: c.last_check_at ? 'Unknown' : 'Pending', tone: 'n', title: c.last_check_at ? 'No current result' : 'Waiting for the first probe' }
}

/** 24 h figure colour as the board draws it: only 99.95%+ reads as healthy. */
export function uptimeTone(p: number | null | undefined): string {
  const band = uptimeBand(p)
  if (band === 'perfect') return 'text-success-fg'
  if (band === 'good' || band === 'fair') return 'text-warning-fg'
  if (band === 'poor') return 'text-danger-fg'
  return 'text-muted'
}

/** A response is called out when it is well above the fleet's median. */
export function isSlowResponse(ms: number | null | undefined, medianMs: number | null | undefined): boolean {
  if (ms == null || medianMs == null || !Number.isFinite(ms) || !Number.isFinite(medianMs)) return false
  return ms >= Math.max(200, medianMs * 3)
}

export function MonitorRow({
  check: c, stale, nowMs, selected, onToggle, uptime24h, uptimeState, dailyRows, barsState, medianMs,
  canOperate, testing, onOpen, onTest, onEdit, onClone, onDelete,
}: {
  check: ListRow
  stale: boolean
  nowMs: number
  selected: boolean
  onToggle: () => void
  uptime24h: number | null | undefined
  uptimeState: LoadState
  dailyRows?: DailyRow[]
  barsState: LoadState
  medianMs: number | null | undefined
  canOperate: boolean
  testing: boolean
  onOpen: () => void
  onTest: () => void
  onEdit: () => void
  onClone: () => void
  onDelete: () => void
}) {
  const pill = rowPill(c, stale)
  const target = bareTarget(c)
  const failing = c.enabled && !stale && (c.status === 'down' || c.status === 'warning' || c.status === 'degraded')
  const liveDown = c.enabled && !stale && c.status === 'down'
  const sinceMs = failing ? parseUtc(c.status_since) : null
  const failingFor = sinceMs != null && nowMs >= sinceMs ? formatDuration((nowMs - sinceMs) / 1000) : null
  const reason = failing ? `${shortFailureCause(c.last_error)}${failingFor ? ` · ${c.status === 'down' ? 'down' : statusWord(c.status).toLowerCase()} ${failingFor}` : ''}` : null
  const tint = liveDown ? 'bg-danger/[0.07]' : selected ? 'bg-primary/[0.05]' : ''
  const cell = cn(TD, tint)
  const lastExact = formatExact(c.last_check_at)
  const cells = buildDaySeries(dailyRows || [], BAR_DAYS, nowMs).map((d) => ({ key: d.key, pct: d.pct, title: dayTitle(d) }))
  const slow = !liveDown && isSlowResponse(c.last_response_ms, medianMs)

  return (
    <tr className="group cursor-pointer transition-colors hover:bg-surface2/40" onClick={onOpen}>
      <th scope="row" className={cn(cell, 'min-w-[16rem]')}>
        <div className="flex items-center gap-2.5">
          {canOperate && (
            <input
              type="checkbox"
              checked={selected}
              onChange={onToggle}
              onClick={(e) => e.stopPropagation()}
              className="h-4 w-4 shrink-0 accent-primary"
              aria-label={`Select ${c.name}`}
            />
          )}
          <Pill tone={pill.tone} title={pill.title}>{pill.label}</Pill>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <Link
                to={`/services/${c.id}`}
                onClick={(e) => e.stopPropagation()}
                className="font-semibold text-text hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/50"
              >
                {c.name}
              </Link>
              {c.in_maintenance && <Pill tone="i" title="In maintenance: alerts suppressed, downtime excluded">Maintenance</Pill>}
              {c.check_type === 'tls' && c.tls_days_remaining != null && c.tls_days_remaining < 30 && (
                <Pill tone={c.tls_days_remaining < 7 ? 'r' : 'w'} mono title="Days until the certificate expires">cert {c.tls_days_remaining}d</Pill>
              )}
            </div>
            <div className={cn(SUB, MONO, 'max-w-[22rem] truncate')} title={target}>{target}</div>
            {reason && (
              <div className={cn(SUB, c.status === 'down' ? 'text-danger-fg' : 'text-warning-fg')} title={c.last_error || undefined}>{reason}</div>
            )}
          </div>
        </div>
      </th>
      <td className={cn(cell, 'min-w-[12rem]')}>
        {barsState === 'loading'
          ? <div className="h-[22px] w-full animate-pulse rounded-sm bg-surface3/50" aria-label="Loading daily history" />
          : barsState === 'error'
            ? <div className="flex h-[22px] w-full items-center justify-center rounded-sm border border-dashed border-border text-2xs text-muted" title="The daily availability request failed; this is not a monitoring gap.">History unavailable</div>
            : <UptimeBars cells={cells} className="h-[22px] gap-[2px]" barClassName="rounded-[2px]" />}
      </td>
      <td
        className={cn(cell, MONO, 'text-right font-semibold', uptimeState === 'ready' ? uptimeTone(uptime24h) : 'text-muted')}
        title={uptimeState === 'error' ? '24 h availability could not be loaded' : uptimeState === 'ready' && uptime24h == null ? 'No confirmed evidence in the last 24 h' : 'Confirmed availability, last 24 h'}
      >
        {uptimeState === 'loading'
          ? <span className="ml-auto block h-3 w-12 animate-pulse rounded bg-surface3/60" />
          : uptimeState === 'error' ? '?' : uptime24h != null ? formatAvailability(uptime24h, undefined, 2) : '—'}
      </td>
      <td className={cn(cell, 'text-right')} title={liveDown ? 'The last probe failed, so there is no response time' : 'Last response time'}>
        {liveDown
          ? <span className={cn(MONO, 'text-muted')}>none</span>
          : c.last_response_ms == null
            ? <span className={cn(MONO, 'text-muted')}>—</span>
            : slow
              ? <Pill tone="w" mono title="Well above the fleet median">{Math.round(c.last_response_ms)} ms</Pill>
              : <span className={MONO}>{Math.round(c.last_response_ms)} ms</span>}
      </td>
      <td className={cn(cell, SUB, 'whitespace-nowrap text-right', stale && 'text-warning-fg')} title={`Last result: ${lastExact} · every ${c.check_interval}s`}>
        {c.last_check_at ? relativeTime(c.last_check_at) : 'never'}
      </td>
      <td className={cn(cell, 'text-right')} onClick={(e) => e.stopPropagation()}>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button type="button" className={btnClass(false, 'px-2.5')} aria-label={`More actions for ${c.name}`}>
              {testing ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : <span aria-hidden>···</span>}
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-[180px]">
            <DropdownMenuItem onSelect={onOpen}>Open check</DropdownMenuItem>
            {canOperate && (
              <>
                <DropdownMenuItem onSelect={onTest} disabled={testing} title={TEST_HINT}>Run probe now</DropdownMenuItem>
                <DropdownMenuItem onSelect={onEdit}>Edit</DropdownMenuItem>
                <DropdownMenuItem onSelect={onClone}>Duplicate</DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuItem onSelect={onDelete} destructive>Delete</DropdownMenuItem>
              </>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      </td>
    </tr>
  )
}
