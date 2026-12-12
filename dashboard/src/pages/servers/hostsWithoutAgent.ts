/** Hosts without an agent (GET /agent-fleet/hosts-without-agent; docs/hosts-without-agent.md):
 *  hosts other sources see that match no server with an agent. A review list only. */

import { csvField } from './collectionCoverage'

export type GapVerdict = 'conflict' | 'not_in_inventory' | 'no_agent'
export type GapSource = 'inventory' | 'vm' | 'discovery' | 'device_tracker'
export type SourceState = 'ok' | 'stale' | 'not_configured'

export interface GapRef { kind: string; id: string | null }

export interface GapSighting {
  kind: string
  label: string
  name: string | null
  ips: string[]
  seen_at: string | null
  origin: string | null
  os: string | null
  detail: string | null
  ref: GapRef | null
}

export interface GapReview {
  key: string
  reason: string
  reason_label: string
  note: string | null
  reviewed_by: string | null
  reviewed_at: string | null
}

export interface GapItem {
  key: string
  name: string
  names: string[]
  ips: string[]
  os: string | null
  verdict: GapVerdict
  verdict_label: string
  agent_server: { id: string; name: string } | null
  inventory: { kind: 'server' | 'device'; id: string; name: string; collection_mode: string | null } | null
  sources: GapSource[]
  sightings: GapSighting[]
  last_seen: string | null
  review: GapReview | null
}

export interface GapSourceSummary {
  key: GapSource
  label: string
  state: SourceState
  count: number
  detail: string
  seen_at: string | null
  truncated: boolean
}

export interface GapsResponse {
  generated_at: string
  sources: GapSourceSummary[]
  skipped: { powered_off_vms: number; not_server_like: number }
  verdicts: { key: GapVerdict; label: string }[]
  reasons: { key: string; label: string }[]
  counts: Record<GapVerdict | 'reviewed' | 'covered', number>
  total: number
  truncated: boolean
  items: GapItem[]
}

export const VERDICT_SHORT: Record<GapVerdict, string> = {
  conflict: 'Address conflict',
  not_in_inventory: 'Not in ZenPlus',
  no_agent: 'No agent',
}
export const VERDICT_TONE: Record<GapVerdict, 'danger' | 'warning' | 'info'> = {
  conflict: 'danger',
  not_in_inventory: 'warning',
  no_agent: 'info',
}
export const SOURCE_SHORT: Record<GapSource, string> = {
  inventory: 'Inventory',
  vm: 'Virtualisation',
  discovery: 'Discovery',
  device_tracker: 'Device Tracker',
}
export const SOURCE_STATE: Record<SourceState, { label: string; tone: 'success' | 'warning' | 'outline' }> = {
  ok: { label: 'Read', tone: 'success' },
  stale: { label: 'Out of date', tone: 'warning' },
  not_configured: { label: 'Not set up', tone: 'outline' },
}

/** Where a sighting's own record lives in the dashboard, or null when it has no page. */
export function refLink(ref: GapRef | null): string | null {
  if (!ref || !ref.id) return null
  switch (ref.kind) {
    case 'server': return `/servers/${ref.id}`
    case 'device': return `/devices/${ref.id}`
    case 'udt_endpoint': return `/udt/endpoints/${ref.id}`
    case 'discovery_run': return `/discovery/runs/${ref.id}`
    case 'virtualization_connector': return '/virtualization'
    case 'udt_domain_controller': return '/udt/settings'
    default: return null
  }
}

/** The keys a review may name for a host: each short name, then each address. */
export function reviewKeys(item: GapItem): { key: string; label: string }[] {
  return [
    ...item.names.map((n) => ({ key: `name:${n}`, label: `Name ${n}` })),
    ...item.ips.map((a) => ({ key: `ip:${a}`, label: `Address ${a}` })),
  ]
}

export type GapFilter = { q: string; verdict: GapVerdict | ''; source: GapSource | ''; reviewed: boolean }
export const EMPTY_GAP_FILTER: GapFilter = { q: '', verdict: '', source: '', reviewed: false }

/** Rows shown: reviewed hosts only when asked for, then verdict, source and free text. */
export function filterGaps(items: GapItem[], f: GapFilter): GapItem[] {
  const q = f.q.trim().toLowerCase()
  return items.filter((i) => {
    if (!f.reviewed && i.review) return false
    if (f.verdict && i.verdict !== f.verdict) return false
    if (f.source && !i.sources.includes(f.source)) return false
    if (!q) return true
    const hay = [i.name, ...i.names, ...i.ips, i.os, i.agent_server?.name,
      ...i.sightings.flatMap((s) => [s.origin, s.detail, s.name])].filter(Boolean).join(' ').toLowerCase()
    return hay.includes(q)
  })
}

/** CSV of the rows shown. */
export function gapsCsv(items: GapItem[]): string {
  const header = ['Host', 'Names', 'Addresses', 'Verdict', 'Agent server with this address', 'In ZenPlus as',
    'Seen by', 'Operating system', 'Last seen', 'Review', 'Review note']
  const lines = [header.map(csvField).join(',')]
  for (const i of items) {
    lines.push([i.name, i.names.join(' '), i.ips.join(' '), i.verdict_label, i.agent_server?.name || '',
      i.inventory ? `${i.inventory.kind} ${i.inventory.name}` : '',
      [...new Set(i.sightings.map((s) => s.label))].join('; '), i.os || '', i.last_seen || '',
      i.review?.reason_label || '', i.review?.note || ''].map(csvField).join(','))
  }
  return lines.join('\r\n') + '\r\n'
}
