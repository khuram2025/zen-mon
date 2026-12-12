/** Server timeline (docs/server-timeline.md): types, row text and the links into the Timeline tab of the server page
 *  (from fleet search results). The appliance never sends command-line text; nothing here builds any. */

export type TimelineSource = 'executions' | 'files' | 'events' | 'services' | 'software' | 'updates' | 'restarts' | 'alerts'
export type SourceState = 'available' | 'off' | 'unsupported' | 'unavailable'

export const TIMELINE_SOURCES: { key: TimelineSource; label: string; tone: 'info' | 'warning' | 'danger' | 'success' | 'muted' | 'default' }[] = [
  { key: 'executions', label: 'Executions', tone: 'info' },
  { key: 'files', label: 'File changes', tone: 'warning' },
  { key: 'events', label: 'Windows events', tone: 'default' },
  { key: 'services', label: 'Services', tone: 'muted' },
  { key: 'software', label: 'Software', tone: 'success' },
  { key: 'updates', label: 'Updates', tone: 'success' },
  { key: 'restarts', label: 'Restarts', tone: 'warning' },
  { key: 'alerts', label: 'Alerts', tone: 'danger' },
]

export interface TimelineRow {
  source: TimelineSource
  /** The original time: the server's clock (agent), the appliance's (appliance), or a day (date). */
  time: string | null
  time_basis: 'agent' | 'appliance' | 'date'
  received_at: string | null
  clock_offset_s: number | null
  /** true: the agent clock was off by more than clock_flag_s; null: not measured (never "in sync"). */
  clock_flag: boolean | null
  title: string
  detail: Record<string, string | number | boolean | null>
  ref: string
}

export interface SourceStatus {
  label: string
  state: SourceState
  reason: string | null
  note: string | null
  requested: boolean
  shown?: number
  more?: boolean
}

export interface TimelineResponse {
  server_id: string
  since: string
  until: string
  hours: number
  limit: number
  clock_flag_s: number
  server_clock: { measured_at: string | null; clock_offset_s: number | null; clock_flag: boolean | null }
  sources: Record<TimelineSource, SourceStatus>
  items: TimelineRow[]
  truncated: boolean
}

export const STATE_LABEL: Record<SourceState, string> = {
  available: 'Available', off: 'Off', unsupported: 'Not supported', unavailable: 'Unavailable',
}

/** "6 min 40 s ahead", "3 s behind". */
export function offsetText(seconds: number): string {
  const abs = Math.abs(seconds)
  const side = seconds > 0 ? 'ahead' : seconds < 0 ? 'behind' : ''
  const h = Math.floor(abs / 3600)
  const m = Math.floor((abs % 3600) / 60)
  const s = abs % 60
  const span = h ? `${h} h ${m} min` : m ? `${m} min${s ? ` ${s} s` : ''}` : `${s} s`
  return side ? `${span} ${side}` : 'in step'
}

/** The clock cell: what can be said about the time's clock. */
export function clockText(r: Pick<TimelineRow, 'time_basis' | 'clock_offset_s' | 'clock_flag'>): { text: string; warn: boolean } {
  if (r.time_basis === 'appliance') return { text: 'appliance time', warn: false }
  if (r.time_basis === 'date') return { text: 'date only', warn: false }
  if (r.clock_flag === null || r.clock_offset_s === null) return { text: 'offset not measured', warn: false }
  return { text: offsetText(r.clock_offset_s), warn: r.clock_flag }
}

const short = (h: unknown) => (typeof h === 'string' && h.length > 12 ? `${h.slice(0, 12)}…` : String(h ?? ''))

/** One line of detail under a row's title. Built only from the fields the appliance sends. */
export function detailText(r: TimelineRow): string {
  const d = r.detail
  const parts: unknown[] = []
  switch (r.source) {
    case 'executions':
      parts.push(d.image as string, d.parent_image && `parent ${d.parent_image}`, d.account && `as ${d.account}`,
        d.sha256 && `SHA-256 ${short(d.sha256)}`, d.signature && String(d.signature).replace('_', ' '))
      break
    case 'files':
      parts.push(d.path as string, d.old_path && `from ${d.old_path}`,
        d.sha256 ? `SHA-256 ${short(d.sha256)}` : d.old_sha256 && `was ${short(d.old_sha256)}`,
        d.publisher as string, d.transient && 'briefly present')
      break
    case 'events':
      parts.push(d.level as string, d.component as string, d.excerpt as string)
      break
    case 'services':
      parts.push(`event ${d.event_id}`, d.start_type && `start type ${d.start_type}`, d.account && `runs as ${d.account}`)
      break
    case 'software':
      parts.push(d.vendor as string, d.list_was_cut && 'the software list was cut at its limit')
      break
    case 'updates':
      parts.push(d.title as string, d.installed_by && `by ${d.installed_by}`)
      break
    case 'restarts':
      parts.push(d.provider && `${d.provider}${d.event_id ? ` ${d.event_id}` : ''}`, d.maintenance && 'in maintenance')
      break
    case 'alerts':
      parts.push(d.severity as string, d.status as string, d.message as string)
      break
  }
  return parts.filter((x) => x !== null && x !== undefined && x !== false && x !== '').map(String).join(' · ')
}

/** The Timeline tab of a server around a time range (?tab=timeline&since=&until=). */
export function timelineHref(serverId: string, since: Date | string, until: Date | string, sources?: TimelineSource[]): string {
  const iso = (v: Date | string) => (typeof v === 'string' ? new Date(v) : v).toISOString()
  const p = new URLSearchParams({ tab: 'timeline', since: iso(since), until: iso(until) })
  if (sources?.length) p.set('sources', sources.join(','))
  return `/servers/${serverId}?${p.toString()}`
}

/** A fleet search result's server opens its timeline over the search window, or around what was found (an hour
 *  either side of the first and last hit) when that is narrower. The window never runs past the search time. */
export function searchTimelineHref(serverId: string, search: { created_at: string; hours: number },
  found?: { first_seen: string | null; last_seen: string | null }[]): string {
  const until = new Date(search.created_at)
  const since = new Date(until.getTime() - search.hours * 3600_000)
  const firsts = (found ?? []).map((f) => f.first_seen && Date.parse(f.first_seen)).filter((t): t is number => Number.isFinite(t))
  const lasts = (found ?? []).map((f) => f.last_seen && Date.parse(f.last_seen)).filter((t): t is number => Number.isFinite(t))
  if (firsts.length && lasts.length) {
    const lo = Math.max(since.getTime(), Math.min(...firsts) - 3600_000)
    const hi = Math.min(until.getTime(), Math.max(...lasts) + 3600_000)
    if (lo < hi) return timelineHref(serverId, new Date(lo), new Date(hi))
  }
  return timelineHref(serverId, since, until)
}
