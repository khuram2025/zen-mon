/**
 * Windows Event Log filters in an agent policy, edited as text: one channel per line,
 *
 *   System: critical, error, warning
 *   Security: information | 4625, 4740
 *
 * (levels after the colon, optional event IDs after "|"). Windows agent 1.16.0 and later also take conditions after a
 * second "|", separated by ";", and excluded IDs written "not 4624, 4634" in place of IDs:
 *
 *   System: information, error | 19, 20 | provider: Microsoft-Windows-WindowsUpdateClient
 *   Security: audit | 4625 | field: TargetUserName = Administrator
 *   Application: error | not 1000, 1001 | message: access denied
 *
 * (provider, one EventData field matched exactly, message text contained ignoring case; the appliance sends lines
 * with conditions only to agents that support them). An empty list means the role preset (or the default
 * channels below for agents without detailed events), which the appliance sends to agents
 * (server/app/services/event_log_policy.py); collection is switched off with the policy's `event_log` feature
 * flag, never with an empty list.
 *
 * A channel may be listed on several lines, one condition each. The policy's `event_filter_mode` (in its
 * cardinality limits) decides whether the lines are added to the role preset (`add`, what the editor creates) or
 * replace it (`replace`, the behaviour of every policy saved before the mode existed). The appliance merges
 * overlapping lines before it sends them, so nothing is queried or counted twice.
 */

export type EventLogFilter = {
  channel: string
  levels: string[]
  ids?: number[]
  provider?: string
  exclude_ids?: number[]
  field?: { name: string; value: string }
  message?: string
}

export const EVENT_FILTER_LIMITS = { excludeIds: 20, provider: 256, fieldName: 64, fieldValue: 256, message: [3, 128] as const }

/** Whether a line uses conditions (only Windows agent 1.16.0 and later collect it). */
export function hasConditions(f: Record<string, unknown>): boolean {
  return Boolean(f.provider || (Array.isArray(f.exclude_ids) && f.exclude_ids.length) || f.field || f.message)
}

export type EventFilterMode = 'add' | 'replace'

export const EVENT_ROLE_NAMES = ['General server', 'Domain controller / DNS', 'IIS web server', 'SQL Server'] as const

/** The stored mode; a policy saved before the mode existed replaces the preset. */
export function eventFilterMode(limits: Record<string, unknown> | null | undefined): EventFilterMode {
  return limits?.event_filter_mode === 'add' ? 'add' : 'replace'
}

export const EVENT_LOG_LEVELS = ['critical', 'error', 'warning', 'information', 'verbose', 'audit'] as const

export const DEFAULT_EVENT_LOG_TEXT = 'System: critical, error, warning\nApplication: critical, error, warning'

export function formatEventLogFilter(f: Record<string, unknown>): string {
  const levels = Array.isArray(f.levels) ? f.levels.join(', ') : ''
  const exclude = Array.isArray(f.exclude_ids) && f.exclude_ids.length ? `not ${f.exclude_ids.join(', ')}` : ''
  const ids = Array.isArray(f.ids) && f.ids.length ? f.ids.join(', ') : exclude
  const conditions: string[] = []
  if (f.provider) conditions.push(`provider: ${String(f.provider)}`)
  const field = f.field as { name?: string; value?: string } | undefined
  if (field?.name) conditions.push(`field: ${field.name} = ${field.value ?? ''}`)
  if (f.message) conditions.push(`message: ${String(f.message)}`)
  const tail = conditions.length ? ` | ${ids} | ${conditions.join('; ')}` : ids ? ` | ${ids}` : ''
  return `${String(f.channel ?? '')}: ${levels}${tail}`
}

export function formatEventLogFilters(filters: ReadonlyArray<Record<string, unknown>> | null | undefined): string {
  return (filters || []).map(formatEventLogFilter).join('\n')
}

const QUOTE_OR_CONTROL = /['"\u0000-\u001f\u007f]/

function parseConditions(part: string, n: number, f: EventLogFilter): string | null {
  for (const raw of part.split(';')) {
    const item = raw.trim()
    if (!item) continue
    const colon = item.indexOf(':')
    const key = colon > 0 ? item.slice(0, colon).trim().toLowerCase() : ''
    const value = colon > 0 ? item.slice(colon + 1).trim() : ''
    if (key === 'provider') {
      if (!value || new TextEncoder().encode(value).length > EVENT_FILTER_LIMITS.provider || QUOTE_OR_CONTROL.test(value)) {
        return `Line ${n}: the provider must be 1 to ${EVENT_FILTER_LIMITS.provider} characters without quotes.`
      }
      f.provider = value
    } else if (key === 'field') {
      const eq = value.indexOf('=')
      const name = eq > 0 ? value.slice(0, eq).trim() : ''
      const fieldValue = eq > 0 ? value.slice(eq + 1).trim() : ''
      if (!/^[A-Za-z0-9_.-]{1,64}$/.test(name) || !fieldValue || fieldValue.length > EVENT_FILTER_LIMITS.fieldValue
          || QUOTE_OR_CONTROL.test(fieldValue)) {
        return `Line ${n}: write "field: Name = value" (a field name of letters, digits, _ . -, and a value without quotes).`
      }
      f.field = { name, value: fieldValue }
    } else if (key === 'message') {
      const [lo, hi] = EVENT_FILTER_LIMITS.message
      if (value.length < lo || value.length > hi || QUOTE_OR_CONTROL.test(value.replace(/['"]/g, ''))) {
        return `Line ${n}: message text must be ${lo} to ${hi} characters.`
      }
      f.message = value
    } else {
      return `Line ${n}: "${item}" is not a condition (provider:, field: or message:).`
    }
  }
  return null
}

/** The filters in the text, or the first problem (line number and what is wrong). Blank text = []. */
export function parseEventLogFilters(text: string): { filters: EventLogFilter[] } | { error: string } {
  const filters: EventLogFilter[] = []
  const lines = text.split('\n')
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim()
    if (!line) continue
    const n = i + 1
    const colon = line.indexOf(':')
    if (colon <= 0) return { error: `Line ${n}: write "Channel: level, level", e.g. "System: critical, error".` }
    const channel = line.slice(0, colon).trim()
    const [levelPart, idPartRaw, conditionPart, ...rest] = line.slice(colon + 1).split('|')
    if (rest.length) return { error: `Line ${n}: at most "Channel: levels | IDs | conditions".` }
    let idPart = idPartRaw || ''
    const exclude = /^\s*not(\s+|$)/i.test(idPart)
    if (exclude) idPart = idPart.replace(/^\s*not(\s+|$)/i, '')
    const levels: string[] = []
    for (const raw of levelPart.split(',')) {
      let lv = raw.trim().toLowerCase()
      if (!lv) continue
      if (lv === 'info') lv = 'information'
      if (!(EVENT_LOG_LEVELS as readonly string[]).includes(lv)) {
        return { error: `Line ${n}: "${raw.trim()}" is not a level (${EVENT_LOG_LEVELS.join(', ')}).` }
      }
      if (!levels.includes(lv)) levels.push(lv)
    }
    if (!levels.length) return { error: `Line ${n}: ${channel} needs at least one level.` }
    const ids: number[] = []
    for (const raw of (idPart || '').split(',')) {
      const s = raw.trim()
      if (!s) continue
      const id = Number(s)
      if (!Number.isInteger(id) || id < 1) return { error: `Line ${n}: "${s}" is not an event ID.` }
      if (!ids.includes(id)) ids.push(id)
    }
    const f: EventLogFilter = { channel, levels }
    if (exclude) {
      if (!ids.length) return { error: `Line ${n}: write the event IDs to leave out after "not".` }
      if (ids.length > EVENT_FILTER_LIMITS.excludeIds) {
        return { error: `Line ${n}: at most ${EVENT_FILTER_LIMITS.excludeIds} excluded event IDs.` }
      }
      f.exclude_ids = ids
    } else if (ids.length) {
      f.ids = ids
    }
    const problem = parseConditions(conditionPart || '', n, f)
    if (problem) return { error: problem }
    filters.push(f)
  }
  return { filters }
}

/** One line for the policy list: Off, the role preset, the channels, or the preset plus the channels. */
export function eventLogSummary(policy: { event_log_filters?: ReadonlyArray<Record<string, unknown>> | null; feature_flags?: Record<string, unknown> | null; cardinality_limits?: Record<string, unknown> | null }): string {
  const flags = policy.feature_flags || {}
  const flag = 'collect_event_log' in flags ? flags.collect_event_log : flags.event_log
  if (flag === false) return 'Off'
  const filters = policy.event_log_filters || []
  const role = policy.cardinality_limits?.event_profile
  const preset = role != null ? (EVENT_ROLE_NAMES[Number(role)] || 'General server') : 'Default (System, Application)'
  if (!filters.length) return preset
  const channels = [...new Set(filters.map((f) => String(f.channel)))].join(', ')
  return eventFilterMode(policy.cardinality_limits) === 'add' ? `${preset} + ${channels}` : channels
}
