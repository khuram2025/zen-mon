/** Ready-made agent policy settings (NemesIIS plan, Phase 4: the IIS preset; docs/file-integrity.md "IIS preset").
 *  A preset only fills the policy form: nothing is saved until the operator saves it (with the usual permission and
 *  audit checks), and alert rules stay recommendations to accept on Alert rules › Recommended. */
import { formatEventLogFilter } from '@/lib/eventLogFilters'

/** The parts of the policy form a preset sets (AgentPoliciesPage's form has more). */
export type PresetForm = {
  platform: string
  service_watchlist: string
  event_log_enabled: boolean
  event_log_text: string
  event_profile: number
  event_filter_mode: 'add' | 'replace'
  process_execution: { enabled: boolean; command_line: 'shape' | 'masked' } & Record<string, unknown>
  file_integrity: { enabled: boolean; iis_sites?: boolean; exclude: string[] } & Record<string, unknown>
}

/** Event lines of the IIS preset: the Phase 1 templates that are low volume on a web server. */
export const IIS_EVENT_LINES = [
  { channel: 'Security', levels: ['information'], ids: [1102] },
  { channel: 'System', levels: ['information'], ids: [7045], provider: 'Service Control Manager' },
  { channel: 'Security', levels: ['audit'], ids: [4697] },
  { channel: 'Security', levels: ['audit'], ids: [4698] },
  { channel: 'Security', levels: ['audit'], ids: [4720] },
].map((f) => formatEventLogFilter(f))

export const IIS_SERVICES = ['W3SVC', 'WAS']
export const IIS_EXCLUDE = ['*.log', '*.tmp']

/** The recommended rules that go with the preset (accepted separately, off until then). */
export const IIS_RECOMMENDED_RULES = [
  'Web page or script added or changed', 'Web server configuration changed',
  'Program added or changed in a watched folder', 'Program started by the IIS worker process',
  'Program started from a temporary or web folder',
]

function addLines(text: string, lines: string[]): string {
  const have = new Set(text.split('\n').map((l) => l.trim().toLowerCase()).filter(Boolean))
  const extra = lines.filter((l) => !have.has(l.toLowerCase()))
  return [text.trimEnd(), ...extra].filter(Boolean).join('\n')
}

/** The form with the IIS web server preset applied. It only adds: lines, services and exclusions already there
 *  stay, and nothing is turned off. Command lines stay at their shape (never masked by a preset). */
export function applyIISPreset<F extends PresetForm>(f: F): F {
  return {
    ...f,
    platform: f.platform === 'linux' ? 'windows' : f.platform,
    service_watchlist: addLines(f.service_watchlist, IIS_SERVICES),
    event_log_enabled: true,
    event_profile: 2,
    // Own lines add to the role preset; a legacy policy that replaced it keeps replacing.
    event_filter_mode: f.event_filter_mode,
    event_log_text: addLines(f.event_log_text, IIS_EVENT_LINES),
    process_execution: { ...f.process_execution, enabled: true },
    file_integrity: { ...f.file_integrity, enabled: true, iis_sites: true,
      exclude: [...f.file_integrity.exclude, ...IIS_EXCLUDE.filter((x) => !f.file_integrity.exclude.includes(x))] },
  }
}
