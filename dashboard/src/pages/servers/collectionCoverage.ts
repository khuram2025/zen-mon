/** Collection coverage (GET /agent-fleet/coverage, app.services.collection_coverage):
 *  one row per agent server, one cell per module, one state per cell. */

export type CoverageState = 'ok' | 'warning' | 'late' | 'error' | 'off' | 'unsupported' | 'never' | 'unknown' | 'na'
export type CoverageModule =
  | 'heartbeat' | 'enrolment' | 'version' | 'policy' | 'metrics' | 'processes' | 'events'
  | 'services' | 'inventory' | 'patches' | 'executions' | 'file_integrity' | 'clock' | 'prerequisites' | 'data_loss'

export interface CoverageCell { state: CoverageState; at: string | null; detail: string | null }

export interface CoverageRow {
  server_id: string
  server_name: string
  ip: string
  agent_id: string
  platform: string | null
  version: string | null
  policy: string | null
  status_reported_at: string | null
  time_source: { source: string | null; type: string | null; synchronized: boolean | null; last_sync: string | null; detail: string | null } | null
  prerequisites: { key: string; state: 'ok' | 'missing' | 'unknown'; detail: string | null }[]
  overall: 'problem' | 'attention' | 'ok'
  cells: Record<CoverageModule, CoverageCell>
}

export interface CoverageResponse {
  generated_at: string
  modules: { key: CoverageModule; label: string }[]
  states: { key: CoverageState; label: string }[]
  prerequisite_labels: Record<string, string>
  counts: Record<CoverageModule, Record<CoverageState, number>>
  overall: { problem: number; attention: number; ok: number }
  total: number
  items: CoverageRow[]
}

/** Short cell words; the server's labels are the long form. */
export const STATE_SHORT: Record<CoverageState, string> = {
  ok: 'OK', warning: 'Attention', late: 'Late', error: 'Error', off: 'Off', unsupported: 'Not supported',
  never: 'Never', unknown: 'Unknown', na: '—',
}

/** Badge tone per state: problems red/amber, quiet states neutral. Unknown is never shown as OK. */
export const STATE_TONE: Record<CoverageState, 'success' | 'warning' | 'danger' | 'default' | 'info'> = {
  ok: 'success', warning: 'warning', late: 'danger', error: 'danger', off: 'default', unsupported: 'default',
  never: 'default', unknown: 'info', na: 'default',
}

export type CoverageFilter = {
  q: string
  /** '' = any module; with a state, only rows whose cell in that module has it. */
  module: CoverageModule | ''
  /** '' | a state | 'problem' (error or late) | 'attention' (warning or unknown). */
  state: CoverageState | 'problem' | 'attention' | ''
  platform: string
}

export const EMPTY_FILTER: CoverageFilter = { q: '', module: '', state: '', platform: '' }

function cellMatches(cell: CoverageCell | undefined, state: CoverageFilter['state']): boolean {
  if (!cell) return false
  if (state === 'problem') return cell.state === 'error' || cell.state === 'late'
  if (state === 'attention') return cell.state === 'warning' || cell.state === 'unknown'
  return cell.state === state
}

export function filterRows(rows: CoverageRow[], f: CoverageFilter): CoverageRow[] {
  const q = f.q.trim().toLowerCase()
  return rows.filter((r) => {
    if (q && !`${r.server_name} ${r.ip} ${r.version || ''} ${r.policy || ''}`.toLowerCase().includes(q)) return false
    if (f.platform && r.platform !== f.platform) return false
    if (!f.state) return true
    if (f.module) return cellMatches(r.cells[f.module], f.state)
    return Object.values(r.cells).some((c) => cellMatches(c, f.state))
  })
}

export function csvField(value: unknown): string {
  const s = value === null || value === undefined ? '' : String(value)
  // Leading = + - @ would run as a formula in a spreadsheet.
  const safe = /^[=+\-@]/.test(s) ? `'${s}` : s
  return /[",\n\r]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe
}

/** CSV of the rows shown: server, IP, platform, version, policy, then state and detail per module. */
export function coverageCsv(rows: CoverageRow[], modules: { key: CoverageModule; label: string }[]): string {
  const header = ['Server', 'IP address', 'Platform', 'Agent version', 'Policy', 'Overall',
    ...modules.flatMap((m) => [m.label, `${m.label} detail`, `${m.label} time`])]
  const lines = [header.map(csvField).join(',')]
  for (const r of rows) {
    lines.push([r.server_name, r.ip, r.platform, r.version, r.policy, r.overall,
      ...modules.flatMap((m) => {
        const c = r.cells[m.key]
        return [c ? STATE_SHORT[c.state] : '', c?.detail || '', c?.at || '']
      })].map(csvField).join(','))
  }
  return lines.join('\r\n') + '\r\n'
}
