/** Fleet search (docs/fleet-search.md): types, indicator checks and CSV for FleetSearchPage. */

import { csvField } from './collectionCoverage'

export type SourceState = 'found' | 'not_found' | 'unavailable' | 'pending'

export interface SourceAnswer {
  state: SourceState
  reason: string | null
  hits: number | null
  first_seen: string | null
  last_seen: string | null
  sample: string | null
}

export interface Indicator { type: string; value: string }

export interface SearchServer {
  server_id: string
  server_name: string
  indicators: { state: SourceState; sources: Record<string, SourceAnswer> }[]
}

export interface FleetSearch {
  id: string
  name: string | null
  requested_by: string | null
  indicators: Indicator[]
  hours: number
  reason: string | null
  server_count: number
  file_check_id: string | null
  created_at: string
  summary: Record<SourceState, number>[]
  servers: SearchServer[]
  sources: Record<string, string>
}

export interface FleetSearchList {
  items: { id: string; name: string | null; requested_by: string | null; indicators: Indicator[]; server_count: number; hours: number; live: boolean; created_at: string }[]
  types: Record<string, string>
  sources: Record<string, string>
  type_sources: Record<string, string[]>
  limits: { indicators: number; servers: number; live_servers: number; max_hours: number; retention_days: number }
}

export const STATES: SourceState[] = ['found', 'not_found', 'unavailable', 'pending']
export const STATE_LABEL: Record<SourceState, string> = {
  found: 'Found', not_found: 'Not found', unavailable: 'Unavailable', pending: 'Waiting',
}
export const STATE_TONE: Record<SourceState, 'danger' | 'success' | 'default' | 'info'> = {
  found: 'danger', not_found: 'success', unavailable: 'default', pending: 'info',
}

export const PLACEHOLDER: Record<string, string> = {
  file: 'C:\\inetpub\\wwwroot\\*.aspx or evil.exe', sha256: '64 hex characters', sha1: '40 hex characters',
  md5: '32 hex characters', process: 'rundll32.exe', account: 'CONTOSO\\svc-backup', service: 'Service name',
  software: 'AnyDesk', kb: 'KB5034441', event_id: '4625 or Security:4625', event_text: 'Text in an event message',
  ip: '198.51.100.7', domain: 'bad.example.com', url: 'https://bad.example.com/payload', scheduled_task: '\\Updater',
  registry: 'HKLM\\SOFTWARE\\Vendor',
}

/** Indicator types a live check answers (administrators). */
export const LIVE_TYPES = new Set(['file', 'registry', 'sha256', 'sha1', 'md5'])

/** A quick check of a value before it is sent (the server validates again). */
export function indicatorProblem(i: Indicator): string | null {
  const v = i.value.trim()
  if (!v) return null
  const hex: Record<string, number> = { sha256: 64, sha1: 40, md5: 32 }
  if (hex[i.type] && !new RegExp(`^[0-9a-fA-F]{${hex[i.type]}}$`).test(v)) return `Not a ${i.type.toUpperCase()}`
  if (i.type === 'kb' && !/^(KB)?\d{6,8}$/i.test(v)) return 'Not a KB number'
  if (i.type === 'event_id' && !/^([^:]{1,128}:)?\d{1,5}$/.test(v)) return 'An event ID, optionally after its channel'
  if (i.type === 'event_text' && (v.length < 3 || v.length > 200)) return 'Event text must be 3 to 200 characters'
  if (i.type === 'file' && !/^[A-Za-z]:\\/.test(v) && /[\\/:"<>|]/.test(v)) return 'A full local path (C:\\...) or a file name'
  return null
}

/** One CSV line per server, indicator and source. */
export function fleetSearchCsv(search: FleetSearch): string {
  const header = ['Server', 'Indicator type', 'Indicator', 'Server result', 'Source', 'Source result', 'Reason',
    'Hits', 'First seen', 'Last seen', 'Sample']
  const lines = [header.map(csvField).join(',')]
  for (const s of search.servers) {
    s.indicators.forEach((x, i) => {
      const ind = search.indicators[i]
      for (const [src, a] of Object.entries(x.sources)) {
        lines.push([s.server_name, ind.type, ind.value, STATE_LABEL[x.state], search.sources[src] || src, STATE_LABEL[a.state],
          a.reason || '', a.hits ?? '', a.first_seen || '', a.last_seen || '', a.sample || ''].map(csvField).join(','))
      }
    })
  }
  return lines.join('\r\n') + '\r\n'
}
