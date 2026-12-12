/**
 * Server (agent) rules in the alert wizard and the Alert Manager list.
 *
 * Server rules are the host_* metrics evaluated by host_alert_service. They are
 * stored in alert_rules like every other rule but saved through
 * /host-alert-rules, which accepts a server scope and none of the device
 * columns. The server's own Alerts tab writes the same rules.
 */
import { OP_SYMBOL, isServerMetric, isServerPercent, serverMetric, serverMetricKind, serverMetricLabel, serverOperators, type ServerMetricKind } from './serverMetrics'
import {
  COMBINABLE_SERVER_METRICS, conditionTreePayload, newCondition, treeConditions, treeLabel, treeProblem,
  type ConditionTree, type TreeCondition, type TreeGroup,
} from './conditionTree'

export * from './serverMetrics'
import { MAX_SERVICE_TARGET, joinServiceTargets, serviceRuleLabel, splitServiceTargets } from './servicePickerModel'
export { COMBINABLE_SERVER_METRICS, MAX_TREE_CONDITIONS, TREE_INSTANCE, isTreeGroup, treeConditions } from './conditionTree'

/** Heartbeat silence before an Agent offline rule fires when it sets none (server_availability.DOWN_AFTER_S). */
export const DEFAULT_SILENCE_SECONDS = 180
/** The shortest silence a rule may set (server_availability.MIN_DOWN_AFTER_S). */
export const MIN_SILENCE_SECONDS = 90

/** One line describing when the rule fires, for the rule list and the Review step. */
export function serverRuleCondition(r: { metric: string; operator?: string | null; threshold?: number | null; target?: string | null; min_duration?: number | null; condition_tree?: ServerTree | null; event_match?: EventMatch | null; file_match?: FileMatch | null; exec_match?: ExecMatch | null }): string {
  if (r.condition_tree && Array.isArray(r.condition_tree.items)) return serverTreeLabel(r.condition_tree)
  const kind = serverMetricKind(r.metric)
  if (kind === 'winevent') return eventMatchLabel(r.event_match)
  if (kind === 'filechange') return fileMatchLabel(r.file_match)
  if (kind === 'procexec') return execMatchLabel(r.exec_match)
  if (kind === 'svc') return serviceRuleLabel(r.target)
  if (kind === 'proc') return `Process ${r.target || '?'} not running`
  if (kind === 'event') return serverMetricLabel(r.metric)
  if (kind === 'auto') {
    const left = String(r.target || '').trim()
    return left ? `Automatic service stopped (except ${left})` : 'Automatic service stopped'
  }
  if (kind === 'flag') {
    const after = Math.max(Number(r.min_duration) || DEFAULT_SILENCE_SECONDS, MIN_SILENCE_SECONDS)
    return `Agent silent for ${after >= 120 ? `${Math.round(after / 60)} min` : `${after}s`}`
  }
  const op = OP_SYMBOL[String(r.operator || '')] || r.operator || '>'
  const spec = serverMetric(r.metric)
  // An unknown (newer) metric shows its value without a unit rather than as a percentage.
  const label = spec ? spec.label.replace(/ \([^)]*\)$/, '') : r.metric
  return `${label} ${op} ${r.threshold ?? 0}${spec?.unit ?? ''}`
}

/* ── Windows event rules (host_windows_event, migrate-222; server: windows_event_alerts) ──────────── */

/** The most event IDs one rule may match (windows_event_alerts.MAX_EVENT_IDS). */
export const MAX_EVENT_IDS = 20

/** What a Windows event rule matches, as stored (``alert_rules.event_match``). */
export type EventMatch = { channel: string; event_ids: number[]; provider?: string; field?: { name: string; value: string } }

/** The editor's fields for it: IDs as typed ("4697, 4698"), provider and field optional. */
export type EventMatchDraft = { channel: string; event_ids: string; provider: string; field_name: string; field_value: string }

export const EMPTY_EVENT_MATCH: EventMatchDraft = { channel: 'Security', event_ids: '', provider: '', field_name: '', field_value: '' }

/** Channels offered in the editor; any other channel name may be typed. */
export const COMMON_EVENT_CHANNELS = ['Security', 'System', 'Application', 'Microsoft-Windows-PowerShell/Operational',
  'Microsoft-Windows-Sysmon/Operational', 'Microsoft-Windows-WindowsUpdateClient/Operational'] as const

/** The IDs typed in the editor ("4697, 4698"), or why they cannot be used. */
export function parseEventIds(text: string): number[] | string {
  const ids: number[] = []
  for (const part of String(text || '').split(/[\s,;]+/)) {
    if (!part) continue
    if (!/^\d+$/.test(part)) return `Event ID ${part} is not a number.`
    const n = Number(part)
    if (n > 2147483647) return `Event ID ${part} is out of range.`
    if (!ids.includes(n)) ids.push(n)
  }
  if (!ids.length) return 'Name at least one event ID.'
  if (ids.length > MAX_EVENT_IDS) return `A rule matches at most ${MAX_EVENT_IDS} event IDs: split them over two rules.`
  return ids.sort((a, b) => a - b)
}

/** What stops the match from being saved, or null (mirrors windows_event_alerts.validate_match). */
export function eventMatchProblem(d: EventMatchDraft): string | null {
  if (!d.channel.trim()) return 'Name the event log channel (for example Security or System).'
  const ids = parseEventIds(d.event_ids)
  if (typeof ids === 'string') return ids
  if (!!d.field_name.trim() !== !!d.field_value.trim()) return 'The event field needs both a name and a value.'
  return null
}

/** The stored match for the draft, or null when it cannot be saved yet. */
export function eventMatchPayload(d: EventMatchDraft): EventMatch | null {
  const ids = parseEventIds(d.event_ids)
  if (!d.channel.trim() || typeof ids === 'string') return null
  const out: EventMatch = { channel: d.channel.trim(), event_ids: ids }
  if (d.provider.trim()) out.provider = d.provider.trim()
  if (d.field_name.trim() && d.field_value.trim()) out.field = { name: d.field_name.trim(), value: d.field_value.trim() }
  return out
}

/** The editor's fields for a stored match (an empty draft for none). */
export function eventMatchDraft(m: EventMatch | null | undefined): EventMatchDraft {
  if (!m || !m.channel) return { ...EMPTY_EVENT_MATCH }
  return { channel: m.channel, event_ids: (m.event_ids || []).join(', '), provider: m.provider || '',
    field_name: m.field?.name || '', field_value: m.field?.value || '' }
}

/** "Security event 1102 from Microsoft-Windows-Eventlog where ServiceName is X" (windows_event_alerts.describe). */
export function eventMatchLabel(m: EventMatch | null | undefined): string {
  if (!m || !m.channel || !m.event_ids?.length) return 'Windows event'
  let words = `${m.channel} event${m.event_ids.length > 1 ? 's' : ''} ${m.event_ids.join(', ')}`
  if (m.provider) words += ` from ${m.provider}`
  if (m.field) words += ` where ${m.field.name} is ${m.field.value}`
  return words
}

/* ── File change rules (host_file_change, migrate-234; server: file_change_alerts) ──────────── */

export const FILE_ACTIONS = ['created', 'modified', 'renamed', 'deleted', 'permissions_changed'] as const
export type FileAction = typeof FILE_ACTIONS[number]
export const FILE_ACTION_WORDS: Record<FileAction, string> = {
  created: 'added', modified: 'changed', renamed: 'renamed', deleted: 'deleted', permissions_changed: 'permissions changed',
}
/** Limits of one rule (file_change_alerts.MAX_EXTENSIONS / MAX_NAMES / MAX_PUBLISHERS). */
export const MAX_FILE_EXTENSIONS = 30
export const MAX_FILE_NAMES = 20
export const MAX_TRUSTED_PUBLISHERS = 20

/** What a file change rule matches, as stored (``alert_rules.file_match``). */
export type FileMatch = { actions: FileAction[]; folder?: string; extensions?: string[]; names?: string[]; trusted_publishers?: string[] }

/** The editor's fields: lists as typed, comma separated. */
export type FileMatchDraft = { actions: FileAction[]; folder: string; extensions: string; names: string; trusted_publishers: string }

export const EMPTY_FILE_MATCH: FileMatchDraft = { actions: ['created', 'modified', 'renamed'], folder: '', extensions: '', names: '', trusted_publishers: '' }

function fileList(text: string): string[] {
  const out: string[] = []
  for (const part of String(text || '').split(',')) {
    const v = part.trim()
    if (v && !out.includes(v)) out.push(v)
  }
  return out
}

const FILE_FOLDER = /^[A-Za-z]:\\(?:[^\\/:*?"<>|\u0000-\u001f]+(?:\\[^\\/:*?"<>|\u0000-\u001f]+)*)?$/

/** The folder as stored ("C:" becomes "C:\\", a trailing backslash is dropped), or null when it is not one. */
export function fileFolder(text: string): string | null {
  let f = String(text || '').trim().replace(/\\+$/, '')
  if (!f) return ''
  if (/^[A-Za-z]:$/.test(f)) f += '\\'
  if (f.length > 260 || !FILE_FOLDER.test(f) || f.split('\\').some((p) => p === '.' || p === '..')) return null
  return f
}

/** What stops the match from being saved, or null (mirrors file_change_alerts.validate_match). */
export function fileMatchProblem(d: FileMatchDraft): string | null {
  if (!d.actions.length) return 'Choose at least one kind of change.'
  if (fileFolder(d.folder) === null) return 'The folder must be a local drive-letter path such as C:\\inetpub.'
  const exts = fileList(d.extensions).map((e) => e.toLowerCase().replace(/^\./, ''))
  if (exts.some((e) => !/^[a-z0-9_-]{1,16}$/.test(e))) return 'An extension is letters and digits only, such as exe or aspx.'
  if (exts.length > MAX_FILE_EXTENSIONS) return `A rule matches at most ${MAX_FILE_EXTENSIONS} extensions.`
  const names = fileList(d.names)
  if (names.some((n) => n.length > 255 || /[\\/:*?"<>|]/.test(n) || n === '.' || n === '..')) return 'A file name is a name only, without a folder or wildcards.'
  if (names.length > MAX_FILE_NAMES) return `A rule matches at most ${MAX_FILE_NAMES} file names.`
  const pubs = fileList(d.trusted_publishers)
  if (pubs.some((p) => p.length > 256)) return 'A publisher name is at most 256 characters.'
  if (pubs.length > MAX_TRUSTED_PUBLISHERS) return `A rule trusts at most ${MAX_TRUSTED_PUBLISHERS} publishers.`
  return null
}

/** The stored match for the draft, or null when it cannot be saved yet. */
export function fileMatchPayload(d: FileMatchDraft): FileMatch | null {
  if (fileMatchProblem(d)) return null
  const out: FileMatch = { actions: FILE_ACTIONS.filter((a) => d.actions.includes(a)) }
  const folder = fileFolder(d.folder)
  if (folder) out.folder = folder
  const exts = [...new Set(fileList(d.extensions).map((e) => e.toLowerCase().replace(/^\./, '')))].sort()
  if (exts.length) out.extensions = exts
  const names = fileList(d.names)
  if (names.length) out.names = names
  const pubs = fileList(d.trusted_publishers)
  if (pubs.length) out.trusted_publishers = pubs
  return out
}

/** The editor's fields for a stored match (the default draft for none). */
export function fileMatchDraft(m: FileMatch | null | undefined): FileMatchDraft {
  if (!m || !Array.isArray(m.actions) || !m.actions.length) return { ...EMPTY_FILE_MATCH, actions: [...EMPTY_FILE_MATCH.actions] }
  return { actions: [...m.actions], folder: m.folder || '', extensions: (m.extensions || []).join(', '),
    names: (m.names || []).join(', '), trusted_publishers: (m.trusted_publishers || []).join(', ') }
}

/** "Files added or renamed under C:\\inetpub (.aspx), except programs signed by X" (file_change_alerts.describe). */
export function fileMatchLabel(m: FileMatch | null | undefined): string {
  if (!m || !m.actions?.length) return 'File change'
  const acts = m.actions.map((a) => FILE_ACTION_WORDS[a] || a)
  let what = 'Files ' + (acts.length > 1 ? `${acts.slice(0, -1).join(', ')} or ${acts[acts.length - 1]}` : acts[0])
  if (m.names?.length) what = `${m.names.join(', ')} ${acts.join(' or ')}`
  if (m.folder) what += ` under ${m.folder}`
  if (m.extensions?.length) what += ` (${m.extensions.map((e) => '.' + e).join(', ')})`
  if (m.trusted_publishers?.length) what += `, except programs signed by ${m.trusted_publishers.join(', ')}`
  return what
}

/* ── Process execution rules (host_process_exec, migrate-237; server: process_exec_alerts) ──────────── */

/** Limits of one rule (process_exec_alerts.MAX_NAMES / MAX_FRAGMENTS / MAX_PUBLISHERS). */
export const MAX_EXEC_NAMES = 20
export const MAX_EXEC_FRAGMENTS = 10
export const EXEC_FRAGMENT_MIN = 2
export const EXEC_FRAGMENT_MAX = 128

/** What a process execution rule matches, as stored (``alert_rules.exec_match``). Never a command line. */
export type ExecMatch = {
  image_names?: string[]
  parent_names?: string[]
  path_contains?: string[]
  trusted_publishers?: string[]
  unsigned_only?: boolean
}

/** The editor's fields: lists as typed, comma separated. */
export type ExecMatchDraft = {
  image_names: string
  parent_names: string
  path_contains: string
  trusted_publishers: string
  unsigned_only: boolean
}

export const EMPTY_EXEC_MATCH: ExecMatchDraft = { image_names: '', parent_names: '', path_contains: '', trusted_publishers: '', unsigned_only: false }

/** A comma-separated list without blanks or repeats (ignoring case), like process_exec_alerts._list. */
function execList(text: string): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  for (const part of String(text || '').split(',')) {
    const v = part.trim()
    if (v && !seen.has(v.toLowerCase())) {
      seen.add(v.toLowerCase())
      out.push(v)
    }
  }
  return out
}

/** What stops the match from being saved, or null (mirrors process_exec_alerts.validate_match). */
export function execMatchProblem(d: ExecMatchDraft): string | null {
  const badName = (n: string) => n.length > 255 || /[\\/:*?"<>|\u0000-\u001f]/.test(n) || n === '.' || n === '..'
  const images = execList(d.image_names)
  if (images.some(badName)) return 'Programs: a program is a file name only (such as cmd.exe), without a folder or wildcards.'
  if (images.length > MAX_EXEC_NAMES) return `A rule matches at most ${MAX_EXEC_NAMES} programs.`
  const parents = execList(d.parent_names)
  if (parents.some(badName)) return 'Parent programs: a program is a file name only (such as w3wp.exe), without a folder or wildcards.'
  if (parents.length > MAX_EXEC_NAMES) return `A rule matches at most ${MAX_EXEC_NAMES} parent programs.`
  const frags = execList(d.path_contains)
  if (frags.some((f) => f.length < EXEC_FRAGMENT_MIN || f.length > EXEC_FRAGMENT_MAX || /[*?"<>|\u0000-\u001f]/.test(f))) {
    return `A path fragment is plain text of ${EXEC_FRAGMENT_MIN} to ${EXEC_FRAGMENT_MAX} characters, without wildcards, such as \\temp\\.`
  }
  if (frags.length > MAX_EXEC_FRAGMENTS) return `A rule matches at most ${MAX_EXEC_FRAGMENTS} path fragments.`
  if (!images.length && !parents.length && !frags.length) return 'Name at least one program, parent program or path fragment.'
  const pubs = execList(d.trusted_publishers)
  if (pubs.some((p) => p.length > 256)) return 'A publisher name is at most 256 characters.'
  if (pubs.length > MAX_TRUSTED_PUBLISHERS) return `A rule trusts at most ${MAX_TRUSTED_PUBLISHERS} publishers.`
  return null
}

/** The stored match for the draft, or null when it cannot be saved yet. */
export function execMatchPayload(d: ExecMatchDraft): ExecMatch | null {
  if (execMatchProblem(d)) return null
  const out: ExecMatch = {}
  const images = execList(d.image_names)
  if (images.length) out.image_names = images
  const parents = execList(d.parent_names)
  if (parents.length) out.parent_names = parents
  const frags = execList(d.path_contains)
  if (frags.length) out.path_contains = frags
  const pubs = execList(d.trusted_publishers)
  if (pubs.length) out.trusted_publishers = pubs
  if (d.unsigned_only) out.unsigned_only = true
  return out
}

/** The editor's fields for a stored match (the empty draft for none). */
export function execMatchDraft(m: ExecMatch | null | undefined): ExecMatchDraft {
  if (!m || typeof m !== 'object') return { ...EMPTY_EXEC_MATCH }
  return {
    image_names: (m.image_names || []).join(', '), parent_names: (m.parent_names || []).join(', '),
    path_contains: (m.path_contains || []).join(', '), trusted_publishers: (m.trusted_publishers || []).join(', '),
    unsigned_only: m.unsigned_only === true,
  }
}

function execOr(items: string[]): string {
  return items.length === 1 ? items[0] : `${items.slice(0, -1).join(', ')} or ${items[items.length - 1]}`
}

/** "cmd.exe or powershell.exe started by w3wp.exe" (process_exec_alerts.describe). */
export function execMatchLabel(m: ExecMatch | null | undefined): string {
  if (!m || !(m.image_names?.length || m.parent_names?.length || m.path_contains?.length)) return 'Process started'
  let what = `${m.image_names?.length ? execOr(m.image_names) : 'Program'} started`
  if (m.parent_names?.length) what += ` by ${execOr(m.parent_names)}`
  if (m.path_contains?.length) what += ` from a path containing ${execOr(m.path_contains)}`
  if (m.unsigned_only) what += ', not signed'
  if (m.trusted_publishers?.length) what += `, except programs signed by ${m.trusted_publishers.join(', ')}`
  return what
}

/* ── Combined rules (condition_tree, migrate-211/212; the shared model is conditionTree.ts) ──────────── */

export type ServerTreeCondition = TreeCondition
export type ServerTreeGroup = TreeGroup
export type ServerTree = ConditionTree

/** A new server condition on a metric, with that metric's starting limit. */
export function newTreeCondition(metric = 'host_memory_pct'): ServerTreeCondition {
  return newCondition('server', metric)
}

/** The draft's single condition plus a second one, as a combined rule ("Add condition"). */
export function treeFromDraft(s: Pick<ServerDraft, 'conditions' | 'target'>): ServerTree {
  const c = s.conditions[0]
  const first: ServerTreeCondition = c && COMBINABLE_SERVER_METRICS.some((m) => m.value === c.metric)
    ? { metric: c.metric, operator: c.operator, threshold: Number(c.threshold), reset_threshold: c.reset_threshold ?? null, target: s.target || '' }
    : newTreeCondition('host_cpu_pct')
  const second = newTreeCondition(first.metric === 'host_memory_pct' ? 'host_cpu_pct' : 'host_memory_pct')
  return { logic: 'AND', items: [first, second] }
}

/** The single condition a combined rule falls back to ("Use one condition"): its first on the server itself. */
export function singleFromTree(tree: ServerTree): { conditions: ServerDraft['conditions']; target: string } {
  const c = treeConditions(tree).find((x) => !x.on || x.on === 'self') || newTreeCondition('host_cpu_pct')
  return { conditions: [{ metric: c.metric, operator: c.operator, threshold: Number(c.threshold), reset_threshold: c.reset_threshold ?? null }], target: c.target || '' }
}

/** "(CPU usage > 90% and Memory usage > 90%) or Service nginx stopped" for the list and the Review step. */
export function serverTreeLabel(tree: ServerTree): string {
  return treeLabel('server', tree)
}

/** What stops a combined server rule from being saved, or null (mirrors rule_conditions.validate_tree). */
export function serverTreeProblem(tree: ServerTree): string | null {
  // Mirrors rule_conditions.validate_tree: several services are a single-condition Service stopped rule.
  if (treeConditions(tree).some((c) => c.metric === 'host_service_down' && splitServiceTargets(c.target).length > 1)) {
    return 'A service condition in a combined rule watches one service: keep one, or use a Service stopped rule for several services.'
  }
  return treeProblem('server', tree)
}

/** The tree as /host-alert-rules stores it. */
export function treePayload(tree: ServerTree): ServerTree {
  return conditionTreePayload('server', tree)
}

/**
 * The automatic clear level (host_alert_rules._auto_reset): 2 points on the healthy side for percent rules,
 * one day above the limit for days-until-full, none for the other threshold metrics. Without a metric the
 * percent rule applies.
 */
export function serverAutoReset(operator: string, threshold: number, metric?: string): number | null {
  const op = OP_SYMBOL[operator] || operator
  if (!Number.isFinite(threshold)) return null
  if (metric === 'host_fs_days_left') return op === '<' || op === '<=' ? threshold + 1 : null
  if (metric && !isServerPercent(metric)) return null
  if ((op === '>' || op === '>=') && threshold - 2 >= 0) return threshold - 2
  if ((op === '<' || op === '<=') && threshold + 2 <= 100) return threshold + 2
  return null
}

/**
 * Which servers a rule covers: every server, one server, the servers carrying a tag, or the members of a device group
 * (static or dynamic, subgroups included). A tag and a group may both be set: a server must then match both.
 */
export type ServerScopeMode = 'all' | 'one' | 'tag' | 'group'

export const SERVER_SCOPE_OPTIONS: ReadonlyArray<{ value: ServerScopeMode; label: string }> = [
  { value: 'all', label: 'All servers' },
  { value: 'one', label: 'One server' },
  { value: 'tag', label: 'Servers with a tag' },
  { value: 'group', label: 'Servers in a group' },
]

/** The longest tag a rule may be scoped to (host_alert_rules.HostRuleCreate.scope_tag). */
export const MAX_SCOPE_TAG = 64

type ScopeFields = { server_scope?: ServerScopeMode | null; server_id?: string | null; scope_tag?: string | null; group_id?: string | null }

/**
 * The scope a draft or saved rule uses. A server id (or the '__pick__' placeholder) always means one server; otherwise
 * the wizard's choice, or without one the fields it implies.
 */
export function serverScopeOf(s: ScopeFields): ServerScopeMode {
  if (s.server_id) return 'one'
  if (s.server_scope && s.server_scope !== 'one') return s.server_scope
  if (s.group_id) return 'group'
  if (s.scope_tag) return 'tag'
  return 'all'
}

/** The draft fields after choosing a scope. A tag and a group survive switching between the two; one server drops them. */
export function serverScopeChange(mode: ServerScopeMode, s: ScopeFields): { server_scope: ServerScopeMode; server_id: string; scope_tag: string; group_id: string } {
  if (mode === 'one') return { server_scope: mode, server_id: '__pick__', scope_tag: '', group_id: '' }
  if (mode === 'all') return { server_scope: mode, server_id: '', scope_tag: '', group_id: '' }
  return { server_scope: mode, server_id: '', scope_tag: s.scope_tag || '', group_id: s.group_id || '' }
}

/**
 * The rule list's words for a server rule's scope: "All servers", the server's name, "Servers with tag prod",
 * "Servers in SQL hosts", "Servers in SQL hosts with tag prod".
 */
export function serverScopeLabel(r: ScopeFields, names: { server?: string | null; group?: string | null } = {}): string {
  if (r.server_id) return names.server || 'One server'
  const tag = String(r.scope_tag || '').trim()
  const group = r.group_id ? names.group || 'one device group' : ''
  if (group && tag) return `Servers in ${group} with tag ${tag}`
  if (group) return `Servers in ${group}`
  if (tag) return `Servers with tag ${tag}`
  return 'All servers'
}

/** The wizard fields a server rule is built from. */
export type ServerDraft = {
  name: string
  description: string
  enabled: boolean
  severity: string
  priority: string
  escalation_mode: string
  escalation_policy_id: string
  conditions: { metric: string; operator: string; threshold: number; reset_threshold?: number | null }[]
  target: string
  server_id: string
  /** The scope chosen in the wizard; derived from the fields when absent (see serverScopeOf). */
  server_scope?: ServerScopeMode
  /** Without one server: only servers carrying this tag ('' = any). */
  scope_tag?: string
  /** Without one server: only members of this device group ('' = any). */
  group_id?: string
  min_duration: number
  clear_duration: number | null
  reset_mode: 'auto' | 'none'
  notify_channels: string[]
  cooldown: number
  schedule_start: string
  schedule_end: string
  schedule_days: number[]
  /** A combined rule: two or more conditions joined by AND/OR. null = one condition (`conditions[0]`). */
  condition_tree?: ServerTree | null
  /** Windows event rules: what the rule matches. */
  event_match?: EventMatchDraft
  /** File change rules: what the rule matches. */
  file_match?: FileMatchDraft
  /** Process execution rules: what the rule matches. */
  exec_match?: ExecMatchDraft
}

/** Defaults when changing what a server rule watches; preserve valid zero values between percent metrics. */
export function serverWatchChange(s: Pick<ServerDraft, 'conditions' | 'min_duration' | 'reset_mode'>, metric: string) {
  const current = s.conditions[0]
  const previousKind = serverMetricKind(current?.metric)
  const nextKind = serverMetricKind(metric)
  // Events have no recovery: restarts close after their auto-clear time, Windows events expire.
  const eventKind = (k: ServerMetricKind) => k === 'event' || k === 'winevent' || k === 'filechange' || k === 'procexec'
  const resetMode = eventKind(nextKind) && !eventKind(previousKind) ? 'none' : s.reset_mode
  const next = serverMetric(metric)
  // A limit carries over only between metrics on the same scale (percent to percent).
  const sameScale = previousKind === 'pct' && serverMetric(current?.metric)?.unit === next?.unit
  const ops = serverOperators(metric)
  const prevOp = OP_SYMBOL[current?.operator] || current?.operator
  const held = (k: ServerMetricKind) => k === 'pct' || k === 'auto'
  return {
    target: '',
    min_duration: held(nextKind) ? (held(previousKind) ? s.min_duration : 300) : 0,
    conditions: [{ metric,
      operator: nextKind === 'pct' && previousKind === 'pct' && ops.includes(prevOp) ? prevOp : nextKind === 'pct' ? ops[0] : '>',
      threshold: nextKind === 'pct' ? (sameScale ? current.threshold : next?.defaultThreshold ?? 90) : 0,
      reset_threshold: null }],
    reset_mode: resetMode,
    recovery_alert: resetMode === 'auto',
  }
}

/** What is missing before the draft can be saved, or null. */
export function serverDraftProblem(s: ServerDraft): { step: 'trigger' | 'scope'; message: string } | null {
  if (s.condition_tree) {
    const problem = serverTreeProblem(s.condition_tree)
    if (problem) return { step: 'trigger', message: problem }
    return serverScopeProblem(s)
  }
  const c = s.conditions[0]
  const kind = serverMetricKind(c?.metric)
  if (!c || !isServerMetric(c.metric)) return { step: 'trigger', message: 'Choose what to watch on the server.' }
  if (kind === 'svc' && !splitServiceTargets(s.target).length) return { step: 'trigger', message: 'Choose at least one service.' }
  if (kind === 'svc' && joinServiceTargets(splitServiceTargets(s.target)).length > MAX_SERVICE_TARGET) {
    return { step: 'trigger', message: 'These services do not fit one rule: split them over two rules.' }
  }
  if (kind === 'proc' && !s.target.trim()) return { step: 'trigger', message: 'Enter the process name.' }
  if (kind === 'winevent') {
    const problem = eventMatchProblem(s.event_match || EMPTY_EVENT_MATCH)
    if (problem) return { step: 'trigger', message: problem }
  }
  if (kind === 'filechange') {
    const problem = fileMatchProblem(s.file_match || EMPTY_FILE_MATCH)
    if (problem) return { step: 'trigger', message: problem }
  }
  if (kind === 'procexec') {
    const problem = execMatchProblem(s.exec_match || EMPTY_EXEC_MATCH)
    if (problem) return { step: 'trigger', message: problem }
  }
  const spec = serverMetric(c.metric)
  if (kind === 'pct' && isServerPercent(c.metric) && !(Number(c.threshold) >= 0 && Number(c.threshold) <= 100)) {
    return { step: 'trigger', message: 'The threshold is a percentage from 0 to 100.' }
  }
  if (kind === 'pct' && !Number.isFinite(Number(c.threshold))) return { step: 'trigger', message: 'Enter the limit.' }
  if (kind === 'pct' && spec?.operators && !spec.operators.includes(OP_SYMBOL[c.operator] || c.operator)) {
    return { step: 'trigger', message: `${spec.label}: use ${spec.operators.join(' or ')}.` }
  }
  if (c.metric === 'host_fs_days_left' && !(Number(c.threshold) > 0)) return { step: 'trigger', message: 'Days until full must be more than 0.' }
  if (kind === 'pct' && spec && !isServerPercent(c.metric) && Number(c.threshold) < 0) {
    return { step: 'trigger', message: 'The limit cannot be negative.' }
  }
  return serverScopeProblem(s)
}

function serverScopeProblem(s: ServerDraft): { step: 'trigger' | 'scope'; message: string } | null {
  const scope = serverScopeOf(s)
  if (scope === 'one' && (!s.server_id || s.server_id === '__pick__')) return { step: 'scope', message: 'Select a server, or choose "All servers".' }
  if (scope === 'tag' && !String(s.scope_tag || '').trim()) return { step: 'scope', message: 'Choose a tag, or choose "All servers".' }
  if (scope === 'group' && !s.group_id) return { step: 'scope', message: 'Select a device group, or choose "All servers".' }
  if (String(s.scope_tag || '').trim().length > MAX_SCOPE_TAG) return { step: 'scope', message: `A tag is at most ${MAX_SCOPE_TAG} characters.` }
  return null
}

/** The /host-alert-rules body for the draft (create and update take the same fields). */
export function serverRulePayload(s: ServerDraft): Record<string, unknown> {
  if (s.condition_tree) return combinedRulePayload(s, s.condition_tree)
  const c = s.conditions[0]
  const kind = serverMetricKind(c.metric)
  const pct = kind === 'pct'
  // Windows events, file changes and process starts: event alerts stored as ">= 1" that never recover.
  const matchKind = kind === 'winevent' || kind === 'filechange' || kind === 'procexec'
  const scope = serverScopeOf(s)
  const filtered = scope === 'tag' || scope === 'group'
  return {
    name: s.name,
    description: s.description || null,
    enabled: s.enabled,
    metric: c.metric,
    operator: pct ? c.operator : matchKind ? 'gte' : 'gt',
    threshold: pct ? Number(c.threshold) : matchKind ? 1 : 0,
    severity: s.severity,
    // flag: heartbeat silence before it fires (0 = the default); auto: a breach hold per service;
    // svc/proc fire on the reported state.
    min_duration: pct || kind === 'flag' || kind === 'auto' ? Math.max(0, Math.round(Number(s.min_duration) || 0)) : 0,
    // pct/auto: how long the cleared condition must hold; event: how long the
    // restart/shutdown alert stays open after the last event (auto-clear).
    clear_duration: pct || kind === 'event' || kind === 'auto' ? s.clear_duration : null,
    reset_threshold: pct && c.reset_threshold != null ? Number(c.reset_threshold) : null,
    // A Windows event, file change or process start never recovers: its alert expires after the event-alert window.
    recovery_alert: matchKind ? false : s.reset_mode === 'auto',
    cooldown: s.cooldown,
    notify_channels: s.notify_channels,
    server_id: scope === 'one' && s.server_id && s.server_id !== '__pick__' ? s.server_id : null,
    // Windows event rules only (the API refuses it on every other metric).
    event_match: kind === 'winevent' ? eventMatchPayload(s.event_match || EMPTY_EVENT_MATCH) : null,
    // File change rules only (likewise).
    file_match: kind === 'filechange' ? fileMatchPayload(s.file_match || EMPTY_FILE_MATCH) : null,
    exec_match: kind === 'procexec' ? execMatchPayload(s.exec_match || EMPTY_EXEC_MATCH) : null,
    // Sent on every save, so an edit that returns to all servers or one server clears them.
    scope_tag: filtered ? String(s.scope_tag || '').trim() || null : null,
    group_id: filtered ? s.group_id || null : null,
    // auto: the services to leave out (patterns), optional.
    target: kind === 'svc' ? joinServiceTargets(splitServiceTargets(s.target)) : kind === 'proc' ? s.target.trim() : kind === 'auto' ? s.target.trim() || null : null,
    priority: s.priority || null,
    escalation_policy_id: s.escalation_mode === 'policy' ? s.escalation_policy_id || null : null,
    schedule_start: s.schedule_start || null,
    schedule_end: s.schedule_end || null,
    schedule_days: s.schedule_days.length ? s.schedule_days : null,
    // Sent on every save: an edit that goes back to one condition turns a combined rule single.
    condition_tree: null,
  }
}

/** The body of a combined rule: the tree carries every condition; the holds and the rest as for one condition. */
function combinedRulePayload(s: ServerDraft, tree: ServerTree): Record<string, unknown> {
  const scope = serverScopeOf(s)
  const filtered = scope === 'tag' || scope === 'group'
  return {
    name: s.name,
    description: s.description || null,
    enabled: s.enabled,
    condition_tree: treePayload(tree),
    severity: s.severity,
    min_duration: Math.max(0, Math.round(Number(s.min_duration) || 0)),
    clear_duration: s.clear_duration,
    recovery_alert: s.reset_mode === 'auto',
    cooldown: s.cooldown,
    notify_channels: s.notify_channels,
    server_id: scope === 'one' && s.server_id && s.server_id !== '__pick__' ? s.server_id : null,
    scope_tag: filtered ? String(s.scope_tag || '').trim() || null : null,
    group_id: filtered ? s.group_id || null : null,
    priority: s.priority || null,
    escalation_policy_id: s.escalation_mode === 'policy' ? s.escalation_policy_id || null : null,
    schedule_start: s.schedule_start || null,
    schedule_end: s.schedule_end || null,
    schedule_days: s.schedule_days.length ? s.schedule_days : null,
  }
}

/** A disabled copy of a saved server rule, for Duplicate on the rule list. */
export function serverRuleCopy(r: any): Record<string, unknown> {
  const reset = Array.isArray(r.conditions)
    ? r.conditions.find((c: any) => c?.metric === r.metric && c?.reset_threshold != null)?.reset_threshold ?? null
    : null
  return serverRulePayload({
    name: `${r.name} (copy)`,
    description: r.description || '',
    enabled: false,
    severity: r.severity || 'warning',
    priority: r.priority || '',
    escalation_mode: r.escalation_policy_id ? 'policy' : 'default',
    escalation_policy_id: r.escalation_policy_id || '',
    conditions: [{ metric: r.metric, operator: r.operator || 'gt', threshold: Number(r.threshold ?? 0), reset_threshold: reset }],
    target: r.target || '',
    server_id: r.server_id || '',
    scope_tag: r.server_id ? '' : r.scope_tag || '',
    group_id: r.server_id ? '' : r.group_id || '',
    min_duration: Number(r.min_duration ?? 0),
    clear_duration: typeof r.clear_duration === 'number' ? r.clear_duration : null,
    reset_mode: r.recovery_alert ? 'auto' : 'none',
    notify_channels: Array.isArray(r.notify_channels) ? r.notify_channels : [],
    cooldown: Number(r.cooldown ?? 300),
    schedule_start: r.schedule_start || '',
    schedule_end: r.schedule_end || '',
    schedule_days: Array.isArray(r.schedule_days) ? r.schedule_days : [],
    condition_tree: r.condition_tree && Array.isArray(r.condition_tree.items) ? r.condition_tree : null,
    event_match: eventMatchDraft(r.event_match),
    file_match: fileMatchDraft(r.file_match),
    exec_match: execMatchDraft(r.exec_match),
  })
}
