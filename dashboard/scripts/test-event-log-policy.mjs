// Agent policy event-log editor and the server Events tab. Policies stored an empty filter list, which agents read as
// "query no channel", so the Events tab of every Windows server went empty after enrolment and blamed a collector
// switch that did not exist. The editor now writes channels or [] (= the defaults) and the event_log on/off flag.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { build } from 'esbuild'

const src = path.join(process.cwd(), 'src')
const aliasPlugin = {
  name: 'app-alias',
  setup(b) {
    b.onResolve({ filter: /^@\// }, (args) => b.resolve(`./${args.path.slice(2)}`, { resolveDir: src, kind: args.kind }))
  },
}
const out = await build({
  stdin: { contents: `export * from './src/lib/eventLogFilters'`, resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022', plugins: [aliasPlugin], logLevel: 'silent',
})
const E = await import(`data:text/javascript;base64,${Buffer.from(out.outputFiles[0].text).toString('base64')}`)

let r = E.parseEventLogFilters('')
assert.deepEqual(r, { filters: [] }, 'blank = the default channels')
r = E.parseEventLogFilters('System: Critical, error, error\n\nSecurity: info | 4625, 4740, 4625')
assert.deepEqual(r.filters, [
  { channel: 'System', levels: ['critical', 'error'] },
  { channel: 'Security', levels: ['information'], ids: [4625, 4740] },
])
assert.match(E.parseEventLogFilters('System').error, /Line 1/)
assert.match(E.parseEventLogFilters('System: loud').error, /not a level/)
// One condition per line: a channel may be listed again (the appliance merges overlap before sending).
assert.deepEqual(E.parseEventLogFilters('Application: error\napplication: warning | 825').filters, [
  { channel: 'Application', levels: ['error'] }, { channel: 'application', levels: ['warning'], ids: [825] },
])
assert.match(E.parseEventLogFilters('System:').error, /at least one level/)
assert.match(E.parseEventLogFilters('System: error | 0').error, /not an event ID/)

const text = E.formatEventLogFilters([{ channel: 'Security', levels: ['information'], ids: [4625] }, { channel: 'System', levels: ['error'] }])
assert.equal(text, 'Security: information | 4625\nSystem: error')
assert.deepEqual(E.parseEventLogFilters(text).filters, [{ channel: 'Security', levels: ['information'], ids: [4625] }, { channel: 'System', levels: ['error'] }])
assert.deepEqual(E.parseEventLogFilters(E.DEFAULT_EVENT_LOG_TEXT).filters.map((f) => f.channel), ['System', 'Application'])

// Conditions (Windows agent 1.16.0): provider, excluded IDs, one field, message text.
const cond = E.parseEventLogFilters([
  'System: information, error | 19, 20 | provider: Microsoft-Windows-WindowsUpdateClient',
  'Security: audit | 4625 | field: TargetUserName = Administrator',
  'Application: error | NOT 1000, 1001 | message: access denied; provider: MsiInstaller',
].join('\n'))
assert.deepEqual(cond.filters, [
  { channel: 'System', levels: ['information', 'error'], ids: [19, 20], provider: 'Microsoft-Windows-WindowsUpdateClient' },
  { channel: 'Security', levels: ['audit'], ids: [4625], field: { name: 'TargetUserName', value: 'Administrator' } },
  { channel: 'Application', levels: ['error'], exclude_ids: [1000, 1001], message: 'access denied', provider: 'MsiInstaller' },
])
assert.deepEqual(E.parseEventLogFilters(E.formatEventLogFilters(cond.filters)).filters, cond.filters, 'format and parse round trip')
assert.equal(E.formatEventLogFilter({ channel: 'System', levels: ['error'], provider: 'X' }), 'System: error |  | provider: X')
assert(E.hasConditions(cond.filters[2]) && !E.hasConditions({ channel: 'System', levels: ['error'], ids: [1] }))
assert.match(E.parseEventLogFilters("System: error | | provider: a'b").error, /provider/)
assert.match(E.parseEventLogFilters('System: error | | field: bad name = x').error, /field: Name = value/)
assert.match(E.parseEventLogFilters('System: error | | message: ab').error, /3 to 128/)
assert.match(E.parseEventLogFilters('System: error | | colour: red').error, /not a condition/)
assert.match(E.parseEventLogFilters('System: error | not').error, /after "not"/)
assert.match(E.parseEventLogFilters('System: error | 1 | provider: X | extra').error, /at most/)
assert.match(E.parseEventLogFilters(`System: error | not ${Array.from({ length: 21 }, (_, i) => i + 1).join(', ')}`).error, /at most 20/)

assert.equal(E.eventLogSummary({ event_log_filters: [], feature_flags: {} }), 'Default (System, Application)')
assert.equal(E.eventLogSummary({ event_log_filters: [{ channel: 'Security' }], feature_flags: {} }), 'Security', 'no mode = the filters replace the preset')
assert.equal(E.eventLogSummary({ event_log_filters: [{ channel: 'Security' }, { channel: 'Security' }], feature_flags: {},
  cardinality_limits: { event_profile: 2, event_filter_mode: 'add' } }), 'IIS web server + Security')
assert.equal(E.eventFilterMode({}), 'replace')
assert.equal(E.eventFilterMode({ event_filter_mode: 'add' }), 'add')
assert.equal(E.eventLogSummary({ event_log_filters: [], feature_flags: { event_log: false } }), 'Off')
assert.equal(E.eventLogSummary({ feature_flags: { event_log: false, collect_event_log: true } }), 'Default (System, Application)', 'the agent applies collect_event_log last')

// The page /agent-policies actually renders (an older, unrouted copy lives at src/pages/AgentPoliciesPage.tsx).
const app = fs.readFileSync('src/App.tsx', 'utf8')
assert(app.includes("import { AgentPoliciesPage } from '@/pages/servers/AgentPoliciesPage'"), '/agent-policies renders pages/servers/AgentPoliciesPage')
const page = fs.readFileSync('src/pages/servers/AgentPoliciesPage.tsx', 'utf8')
assert(page.includes('feature_flags: { ...s.other_flags, event_log: s.event_log_enabled }'), 'the switch writes the event_log flag and keeps other flags')
assert(page.includes("event_log_filters: 'filters' in parsedEventLog ? parsedEventLog.filters : []"), 'filters are sent')
assert(page.includes('event_filter_mode: s.event_filter_mode'), 'the add/replace choice is saved with the limits')
assert(page.includes("event_filter_mode: 'add'") && page.includes('eventFilterMode(policy.cardinality_limits)'),
  'new policies add to the preset; an existing policy keeps its stored mode (legacy = replace)')
assert(page.includes("'/agent-policies/event-log-preview'"), 'the editor shows what agents will collect before saving')
assert(page.includes("api.get('/agent-policies/event-templates')") && page.includes('disabled={!t.offered}'),
  'templates are one click; high-volume ones are listed but cannot be added')
assert(page.includes('preview.data.conditions') && page.includes('lines with conditions are left out'),
  'the preview shows what agents before 1.16.0 collect without the conditioned lines')

const tab = fs.readFileSync('src/pages/servers/detail/tabs/EventsTab.tsx', 'utf8')
assert(tab.includes('useTimeRange()') && tab.includes('<TimeRangePicker'), 'the Events tab follows the page time range')
assert(tab.includes("isCustom ? { from: range.fromISO, to: range.toISO } : { hours: range.hours }"), 'a custom range is sent as from/to')
assert(!tab.includes('Enable the event log collector'), 'no advice to flip a switch that did not exist')
assert(!tab.includes('EVENT_WINDOWS'), 'no second, tab-only time window')

console.log('Event log policy: channel editor parses and formats filters (blank = preset, channels may repeat, conditions and exclusions), templates, add/replace mode, preview, on/off is the event_log flag, list summary; the Events tab follows the page range and explains an empty period.')
