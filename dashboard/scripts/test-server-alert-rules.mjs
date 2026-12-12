// Server rules in the alert wizard: a saved host_* rule opens on the Server tab with its own condition, saves through
// /host-alert-rules with that API's fields, and the rule list describes it in words. The seeded "Agent offline" rule
// used to open as a "Ping status > 0" device rule and could not be saved.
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

async function load(contents) {
  const out = await build({
    stdin: { contents, resolveDir: process.cwd(), loader: 'ts' },
    bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022',
    plugins: [aliasPlugin], logLevel: 'silent',
  })
  return import(`data:text/javascript;base64,${Buffer.from(out.outputFiles[0].text).toString('base64')}`)
}

const wiz = fs.readFileSync('src/components/forms/AlertRuleWizardDialog.tsx', 'utf8')
const start = wiz.indexOf('const TEMPLATE_FIELDS =')
const end = wiz.indexOf('export function AlertRuleWizardDialog(')
assert(start >= 0 && end > start)
const W = await load(`import { defaultNetflowForm, formFromRule, isNetflowMetric, netflowPayload } from './src/components/forms/netflowAlertRule';
const INTERFACE_METRICS = new Set(['if_util_pct','if_in_bps','if_out_bps','if_errors','if_discards','if_oper_status']);
${wiz.slice(start, end)}
export { ruleToState };`)
const S = await load(`export * from './src/components/forms/serverAlertRule'`)

const S_DRAFT = () => ({ name: 'x', description: '', enabled: true, severity: 'warning', priority: '', escalation_mode: 'default',
  escalation_policy_id: '', conditions: [{ metric: 'host_cpu_pct', operator: '>', threshold: 90 }], target: '', server_id: '',
  min_duration: 0, clear_duration: null, reset_mode: 'auto', notify_channels: [], cooldown: 300, schedule_start: '',
  schedule_end: '', schedule_days: [] })

// The seeded Agent offline rule (migrate-168): warning, gt 0, no hold, recovery on.
const seeded = {
  id: 'r1', name: 'Agent offline', metric: 'host_agent_offline', operator: 'gt', threshold: 0, severity: 'warning',
  min_duration: 0, recovery_alert: true, priority: 'P3', notify_channels: [], cooldown: 300, server_id: null,
  trigger_on: 'any', conditions: null, schedule_days: [],
}
let st = W.ruleToState(seeded)
assert.equal(st.source, 'server', 'a host_* rule opens on the Server tab, not as a device rule')
assert.equal(st.conditions.length, 1)
assert.equal(st.conditions[0].metric, 'host_agent_offline')
assert.equal(st.server_id, '')
let pl = S.serverRulePayload(st)
assert.equal(pl.metric, 'host_agent_offline', 'saving keeps the metric')
assert.equal(pl.operator, 'gt'); assert.equal(pl.threshold, 0)
assert.equal(pl.min_duration, 0, '0 keeps the default heartbeat silence')
assert.equal(pl.server_id, null, 'all servers')
assert.equal(pl.recovery_alert, true)
assert.equal(pl.priority, 'P3')
assert.equal(pl.target, null)
assert.equal(pl.scope_tag, null, 'all servers: no tag scope')
assert.equal(pl.group_id, null, 'all servers: no group scope')
for (const k of ['trigger_on', 'device_id', 'device_type', 'location', 'conditions', 'email_subject', 'escalation_levels']) {
  assert(!(k in pl), `the server rule body has no ${k}`)
}
assert.equal(S.serverDraftProblem(st), null)

// A percent rule round-trips its operator (stored as words, edited as symbols), reset level, clear hold and scope.
st = W.ruleToState({
  name: 'Disk', metric: 'host_filesystem_pct', operator: 'gte', threshold: 85, severity: 'critical', min_duration: 600,
  clear_duration: 900, server_id: 'srv-9', recovery_alert: true,
  conditions: [{ metric: 'host_filesystem_pct', operator: 'gte', threshold: 85, reset_threshold: 80 }],
  schedule_start: '08:00', schedule_end: '18:00', schedule_days: [1, 2, 3], escalation_policy_id: 'pol-1',
})
assert.equal(st.source, 'server')
assert.equal(st.conditions[0].operator, '>=')
assert.equal(st.conditions[0].reset_threshold, 80)
pl = S.serverRulePayload(st)
assert.deepEqual(
  [pl.operator, pl.threshold, pl.reset_threshold, pl.min_duration, pl.clear_duration, pl.server_id, pl.escalation_policy_id],
  ['>=', 85, 80, 600, 900, 'srv-9', 'pol-1'],
)
assert.deepEqual([pl.schedule_start, pl.schedule_end, pl.schedule_days], ['08:00', '18:00', [1, 2, 3]])

// Service and process rules need a name; a picked-but-empty server scope is caught before saving.
const svc = { ...W.ruleToState({ name: 'SQL', metric: 'host_service_down', threshold: 0, operator: 'gt' }), target: '  ' }
assert.equal(S.serverDraftProblem(svc)?.step, 'trigger')
assert.equal(S.serverRulePayload({ ...svc, target: ' MSSQLSERVER ' }).target, 'MSSQLSERVER')
assert.equal(S.serverRulePayload({ ...svc, target: 'x' }).min_duration, 0, 'service state rules fire on the reported state')
assert.equal(S.serverDraftProblem({ ...svc, target: 'x', server_id: '__pick__' })?.step, 'scope')
assert.equal(S.serverRulePayload({ ...svc, target: 'x', server_id: '__pick__' }).server_id, null)
// Several services in one rule (the picker): stored as "a, b", one alert per server and service.
assert.equal(S.serverRulePayload({ ...svc, target: ' MSSQLSERVER ,SQLSERVERAGENT,, mssqlserver' }).target, 'MSSQLSERVER, SQLSERVERAGENT')
assert.equal(S.serverRuleCondition({ metric: 'host_service_down', target: 'MSSQLSERVER, SQLSERVERAGENT' }),
  'Any of 2 services stopped (MSSQLSERVER, SQLSERVERAGENT)')
assert.equal(S.serverRuleCondition({ metric: 'host_service_down', target: 'nginx' }), 'Service nginx stopped')
assert.equal(S.serverDraftProblem({ ...svc, target: ' , ' })?.message, 'Choose at least one service.')
assert.match(S.serverDraftProblem({ ...svc, target: Array.from({ length: 40 }, (_, i) => `Service${i}`).join(',') })?.message ?? '', /split them over two rules/)
assert.match(S.serverTreeProblem({ logic: 'OR', items: [{ metric: 'host_service_down', target: 'a, b' }, { metric: 'host_cpu_pct', operator: '>', threshold: 90 }] }) ?? '',
  /watches one service/, 'a combined rule names one service per condition (rule_conditions.validate_tree)')
assert(wiz.includes('<ServicePicker value={s.target}'), 'the wizard picks services from what the servers report')
assert(fs.readFileSync('src/components/forms/ServerConditionTree.tsx', 'utf8').includes('<ServicePicker multiple={false}'), 'a combined condition picks one service')
assert(fs.readFileSync('src/pages/servers/detail/tabs/AlertsTab.tsx', 'utf8').includes('<ServicePicker value={target}'), 'the server page picks from its services')
const P = await load(`export * from './src/components/forms/servicePickerModel'`)
assert.deepEqual(P.splitServiceTargets('a, B\nb ,c'), ['a', 'B', 'c'])
assert.equal(P.joinServiceTargets(['x', ' y ', 'X']), 'x, y')
assert(P.targetNamesService('MSSQLSERVER, SQLBrowser', 'sqlbrowser') && !P.targetNamesService('MSSQLSERVER', 'SQL'))
assert.equal(P.serviceRuleLabel('a,b,c,d,e,f'), 'Any of 6 services stopped (a, b, c, d and 2 more)')

// Tag and group scope (rules without a server): only servers with the tag and/or in the device group.
assert.equal(st.server_scope, 'one', 'a one-server rule opens on "One server"')
const grp = 'aaaaaaaa-0000-0000-0000-000000000001'
let scoped = W.ruleToState({ ...seeded, scope_tag: 'prod', group_id: grp })
assert.equal(scoped.server_scope, 'group', 'a rule with a group (and a tag) opens on "Servers in a group"')
assert.equal(scoped.scope_tag, 'prod'); assert.equal(scoped.group_id, grp)
pl = S.serverRulePayload(scoped)
assert.deepEqual([pl.server_id, pl.scope_tag, pl.group_id], [null, 'prod', grp], 'tag and group are saved together (AND)')
assert.equal(W.ruleToState({ ...seeded, scope_tag: 'prod' }).server_scope, 'tag')
assert.equal(W.ruleToState({ ...seeded, metric: 'ping_status', scope_tag: 'prod' }).server_scope, 'all', 'a device rule tag is not a server scope')
assert.equal(S.serverScopeOf({ server_id: '__pick__', server_scope: 'all' }), 'one', 'a server id always means one server')
assert.equal(S.serverScopeOf({ scope_tag: 'x' }), 'tag')
assert.equal(S.serverScopeOf({ group_id: grp, scope_tag: 'x' }), 'group')
assert.equal(S.serverScopeOf({ server_scope: 'tag' }), 'tag', 'the chosen scope holds while its value is still empty')
// Choosing a scope: one server drops tag and group, tag <-> group keeps both, all servers clears everything.
assert.deepEqual(S.serverScopeChange('one', scoped), { server_scope: 'one', server_id: '__pick__', scope_tag: '', group_id: '' })
assert.deepEqual(S.serverScopeChange('tag', scoped), { server_scope: 'tag', server_id: '', scope_tag: 'prod', group_id: grp })
assert.deepEqual(S.serverScopeChange('all', scoped), { server_scope: 'all', server_id: '', scope_tag: '', group_id: '' })
pl = S.serverRulePayload({ ...scoped, ...S.serverScopeChange('one', scoped), server_id: 'srv-1' })
assert.deepEqual([pl.server_id, pl.scope_tag, pl.group_id], ['srv-1', null, null], 'one server never sends a tag or group (the API refuses that)')
pl = S.serverRulePayload({ ...scoped, ...S.serverScopeChange('all', scoped) })
assert.deepEqual([pl.server_id, pl.scope_tag, pl.group_id], [null, null, null], 'back to all servers clears tag and group')
pl = S.serverRulePayload({ ...scoped, server_scope: 'tag', group_id: '', scope_tag: '  prod  ' })
assert.deepEqual([pl.scope_tag, pl.group_id], ['prod', null], 'the tag is trimmed; no group')
// An incomplete scope is caught before saving.
const tagMode = { ...scoped, ...S.serverScopeChange('all', scoped), server_scope: 'tag' }
assert.equal(S.serverDraftProblem(tagMode)?.step, 'scope', 'tag scope without a tag')
assert.equal(S.serverDraftProblem({ ...tagMode, server_scope: 'group' })?.step, 'scope', 'group scope without a group')
assert.equal(S.serverDraftProblem({ ...tagMode, scope_tag: 'x'.repeat(65) })?.message, 'A tag is at most 64 characters.')
assert.equal(S.serverDraftProblem({ ...tagMode, scope_tag: 'prod' }), null)
assert.equal(S.serverDraftProblem({ ...tagMode, server_scope: 'group', group_id: grp }), null, 'a group alone is enough')
// Rule list wording.
assert.equal(S.serverScopeLabel({}), 'All servers')
assert.equal(S.serverScopeLabel({ server_id: 'srv-1' }, { server: 'sql01' }), 'sql01')
assert.equal(S.serverScopeLabel({ server_id: 'srv-1' }), 'One server')
assert.equal(S.serverScopeLabel({ scope_tag: 'prod' }), 'Servers with tag prod')
assert.equal(S.serverScopeLabel({ group_id: grp }, { group: 'SQL hosts' }), 'Servers in SQL hosts')
assert.equal(S.serverScopeLabel({ group_id: grp, scope_tag: 'prod' }, { group: 'SQL hosts' }), 'Servers in SQL hosts with tag prod')
assert.equal(S.serverScopeLabel({ group_id: grp }), 'Servers in one device group', 'a group the viewer cannot name')
// Duplicate keeps the tag and group scope.
const scopedCopy = S.serverRuleCopy({ ...seeded, scope_tag: 'prod', group_id: grp })
assert.deepEqual([scopedCopy.server_id, scopedCopy.scope_tag, scopedCopy.group_id], [null, 'prod', grp])
assert.match(wiz, /SERVER_SCOPE_OPTIONS\.map/, 'the wizard offers every server scope')
assert.match(wiz, /<TagPicker[\s\S]{0,200}scope_tag/, 'the tag scope reuses the tag picker')
assert.match(wiz, /queryFn: groupsApi\.list/, 'the group scope lists GET /device-groups (static and dynamic)')
assert.match(wiz, /g\.kind === 'dynamic' \? 'dynamic' : 'static'/, 'the group picker shows the group kind')
const tab = fs.readFileSync('src/pages/servers/detail/tabs/AlertsTab.tsx', 'utf8')
assert(tab.includes("r.server_id ? 'This server' : sharedScope(r)"), 'the server Alerts tab names a shared rule\'s scope')

// The rule list says what the rule watches instead of "Any change / host_agent_offline".
assert.equal(S.serverMetricLabel('host_agent_offline'), 'Agent offline')
assert.equal(S.serverRuleCondition(seeded), 'Agent silent for 3 min')
assert.equal(S.serverRuleCondition({ ...seeded, min_duration: 60 }), 'Agent silent for 90s', 'never below the 90 s floor')
assert.equal(S.serverRuleCondition({ metric: 'host_cpu_pct', operator: 'gt', threshold: 90 }), 'CPU usage > 90%')
assert.equal(S.serverRuleCondition({ metric: 'host_process_down', target: 'nginx.exe' }), 'Process nginx.exe not running')
assert.equal(S.serverAutoReset('gt', 90), 88)
assert.equal(S.serverAutoReset('<', 10), 12)

// Lifecycle closing notices are optional; the selected value must survive Save and Duplicate.
for (const metric of ['host_restart', 'host_shutdown']) {
  const life = W.ruleToState({ ...seeded, metric, recovery_alert: false })
  assert.equal(S.serverRulePayload(life).recovery_alert, false)
  assert.equal(S.serverRulePayload({ ...life, reset_mode: 'auto' }).recovery_alert, true)
  assert.equal(S.serverRuleCopy({ ...seeded, metric, recovery_alert: true }).recovery_alert, true)
}
// Restart/shutdown alerts close on their own after "Auto-clear after" (clear_duration; null = 15 min).
for (const metric of ['host_restart', 'host_shutdown']) {
  const life = W.ruleToState({ ...seeded, metric, clear_duration: 1800 })
  assert.equal(S.serverRulePayload(life).clear_duration, 1800, `${metric} keeps its auto-clear time`)
  assert.equal(S.serverRulePayload({ ...life, clear_duration: null }).clear_duration, null)
}
assert.equal(S.serverRulePayload(W.ruleToState({ ...seeded, metric: 'host_service_down', target: 'x', clear_duration: 600 })).clear_duration, null)
const zero = { ...W.ruleToState({ ...seeded, metric: 'host_cpu_pct', threshold: 0, operator: 'eq', min_duration: 0 }) }
const memory = S.serverWatchChange(zero, 'host_memory_pct')
assert.equal(memory.conditions[0].threshold, 0, 'changing percent metrics preserves a valid zero threshold')
assert.equal(memory.conditions[0].operator, '==', 'changing percent metrics preserves equality')
assert.equal(memory.min_duration, 0, 'changing percent metrics preserves an immediate hold')
const shutdown = S.serverWatchChange(zero, 'host_shutdown')
assert.equal(shutdown.reset_mode, 'none', 'new lifecycle notices default to silent closing')
assert.equal(S.serverWatchChange({ ...zero, ...shutdown, reset_mode: 'auto' }, 'host_restart').reset_mode, 'auto')

// Duplicate copies a server rule through the server API, disabled.
const copy = S.serverRuleCopy({ ...seeded, conditions: null })
assert.equal(copy.name, 'Agent offline (copy)'); assert.equal(copy.enabled, false); assert.equal(copy.metric, 'host_agent_offline')

// Device Down no longer covers agent servers: a silent agent is Agent offline (server_availability).
assert.equal(S.downRuleCoversServers, undefined)

// Combined rules (migrate-211): a saved tree opens as a tree, saves as condition_tree, lists in words.
const tree = { logic: 'OR', items: [
  { logic: 'AND', items: [{ id: 'c1', metric: 'host_cpu_pct', operator: '>', threshold: 90 }, { id: 'c2', metric: 'host_memory_pct', operator: '>', threshold: 90 }] },
  { id: 'c3', metric: 'host_service_down', operator: '>', threshold: 0, target: 'nginx' },
] }
const combined = { ...seeded, id: 'r9', name: 'Server under pressure', metric: 'host_cpu_pct', operator: '>', threshold: 90,
  min_duration: 300, condition_tree: tree }
const cst = W.ruleToState(combined)
assert.equal(cst.source, 'server')
assert.deepEqual(cst.condition_tree, tree, 'a combined rule opens with its tree')
const cbody = S.serverRulePayload({ ...cst, name: 'Server under pressure' })
assert.equal(cbody.condition_tree.logic, 'OR')
assert.equal(cbody.condition_tree.items[1].target, 'nginx')
assert(!('metric' in cbody) && !('reset_threshold' in cbody), 'a combined rule sends its conditions only in the tree')
assert.equal(cbody.min_duration, 300)
assert.equal(S.serverRuleCondition({ metric: 'host_cpu_pct', condition_tree: tree }),
  '(CPU usage > 90% and Memory usage > 90%) or Service nginx stopped')
assert.deepEqual(S.serverRuleCopy({ ...combined, recovery_alert: true }).condition_tree, tree, 'Duplicate keeps the tree')
// A single rule always sends condition_tree: null, so an edit back to one condition turns a combined rule single.
assert.equal(S.serverRulePayload({ ...S_DRAFT(), conditions: [{ metric: 'host_cpu_pct', operator: '>', threshold: 90 }] }).condition_tree, null)
// Add condition: the current condition plus a second one; Use one condition: back to the first.
const grown = S.treeFromDraft({ conditions: [{ metric: 'host_service_down', operator: '>', threshold: 0 }], target: 'sshd' })
assert.equal(grown.items.length, 2)
assert.equal(grown.items[0].target, 'sshd')
assert.deepEqual(S.singleFromTree(grown), { conditions: [{ metric: 'host_service_down', operator: '>', threshold: 0, reset_threshold: null }], target: 'sshd' })
// What stops a save (rule_conditions.validate_tree).
assert.match(S.serverTreeProblem({ logic: 'AND', items: [tree.items[1]] }), /at least two/)
assert.match(S.serverTreeProblem({ logic: 'AND', items: [tree.items[0], { metric: 'host_service_down', operator: '>', threshold: 0, target: ' ' }] }), /service name/)
assert.match(S.serverTreeProblem({ logic: 'AND', items: [tree.items[1], { logic: 'OR', items: [tree.items[1]] }] }), /group holds at least two/)
assert.match(S.serverTreeProblem({ logic: 'AND', items: [tree.items[1], { metric: 'host_cpu_pct', operator: '>', threshold: 120 }] }), /0 to 100/)
assert.match(S.serverTreeProblem({ logic: 'AND', items: [tree.items[1], { metric: 'host_cpu_pct', operator: '>', threshold: 90, reset_threshold: 95 }] }), /healthy side/)
assert.match(S.serverTreeProblem({ logic: 'AND', items: Array(11).fill(tree.items[1]) }), /at most 10/)
assert.equal(S.serverTreeProblem(tree), null)
assert(!S.COMBINABLE_SERVER_METRICS.some((m) => ['host_restart', 'host_shutdown', 'host_agent_offline'].includes(m.value)),
  'events and agent offline stand alone')
assert.equal(S.serverDraftProblem({ ...S_DRAFT(), condition_tree: { logic: 'AND', items: [tree.items[1]] } }).step, 'trigger')

// Phase 2: device and service-check combined rules, linked assets, per-condition holds.
const T = await load(`export * from './src/components/forms/conditionTree'`)
const C = await load(`export * from './src/components/forms/alertRuleCatalog'`)
const checkTree = { logic: 'AND', items: [
  { metric: 'service_response_ms', operator: '>', threshold: 2000, for_s: 300 },
  { on: 'server', metric: 'host_cpu_pct', operator: '>', threshold: 90 },
] }
assert.equal(T.treeLabel('service_check', checkTree), 'Response time > 2000 ms for 5 min and Linked server: CPU usage > 90%')
assert.equal(T.treeLabel('device', { logic: 'OR', items: [{ metric: 'device_down', operator: '>', threshold: 0 },
  { on: 'server', metric: 'host_service_down', operator: '>', threshold: 0, target: 'sshd' }] }),
  'Device is down or Linked server: Service sshd stopped')
assert.equal(T.treeLabel('server', { logic: 'AND', items: [{ metric: 'host_cpu_pct', operator: '>', threshold: 90 },
  { on: 'device', metric: 'device_down', operator: '>', threshold: 0 }] }), 'CPU usage > 90% and Linked device is down')
assert.equal(T.treeProblem('service_check', checkTree), null)
assert.match(T.treeProblem('device', { logic: 'AND', items: [{ metric: 'cpu', operator: '>', threshold: 9 },
  { metric: 'service_down', operator: '>', threshold: 0 }] }), /cannot be combined here/)
assert.match(T.treeProblem('server', { logic: 'AND', items: [{ on: 'device', metric: 'device_down', operator: '>', threshold: 0 },
  { on: 'device', metric: 'cpu', operator: '>', threshold: 9 }] }), /on the server itself/)
assert.match(T.treeProblem('service_check', { logic: 'AND', items: [checkTree.items[1], { metric: 'service_tls_days', operator: '>', threshold: 7 }] }), /use < or <=/)
assert.match(T.treeProblem('service_check', { logic: 'AND', items: [checkTree.items[1], { ...checkTree.items[0], for_s: 90000 }] }), /0 to 86400/)
assert.deepEqual(T.conditionTreePayload('service_check', checkTree).items, [
  { metric: 'service_response_ms', operator: '>', threshold: 2000, for_s: 300 },
  { on: 'server', metric: 'host_cpu_pct', operator: '>', threshold: 90 },
])
assert.deepEqual(T.conditionTreePayload('device', { logic: 'AND', items: [{ metric: 'device_down', operator: '==', threshold: 5, target: '' },
  { metric: 'rtt', operator: '>', threshold: 200 }] }).items[0], { metric: 'device_down', operator: '>', threshold: 0 })
assert.deepEqual(T.conditionsFor('service_check', 'device').map((m) => m.value), T.DEVICE_CONDITIONS.map((m) => m.value))
assert.equal(T.readSubject('device', 'device'), null, 'a device has no linked device')
// A stored combined device / service rule opens on its family with its tree and lists in words.
const dev = { ...seeded, id: 'r10', name: 'Firewall overloaded', metric: 'combined', subject_type: 'device', operator: '>', threshold: 0,
  condition_tree: { logic: 'AND', items: [{ id: 'c1', metric: 'cpu', operator: '>', threshold: 85 }, { id: 'c2', metric: 'memory', operator: '>', threshold: 85 }] } }
const dst = W.ruleToState(dev)
assert.equal(dst.source, 'device')
assert.equal(dst.condition_tree.items.length, 2)
assert.equal(W.ruleToState({ ...dev, subject_type: 'service_check' }).source, 'service')
assert.equal(C.ruleSource({ metric: 'combined', subject_type: 'service_check' }), 'service')
assert.equal(C.ruleSource({ metric: 'combined', subject_type: 'device' }), 'device')
assert.deepEqual(C.triggerSummary(dev), { title: 'Combined conditions', detail: 'CPU usage > 85% and Memory usage > 85%' })
assert(wiz.includes("metric: 'combined', operator: '>', threshold: 0, conditions: null"), 'a combined device/service rule saves as metric combined with its tree')

// Phase 3: APM services, virtualisation sources, the appliance, events in a window, replay.
const ev = { logic: 'AND', items: [
  { metric: 'trap_count', operator: '>=', threshold: 1, target: '1.3.6.1.6.3.1.1.5.3' },
  { metric: 'device_down', operator: '>', threshold: 0 },
] }
assert.equal(T.treeLabel('device', ev), 'Traps received >= 1 in 5 min (1.3.6.1.6.3.1.1.5.3) and Device is down')
assert.deepEqual(T.conditionTreePayload('device', ev).items[0],
  { metric: 'trap_count', operator: '>=', threshold: 1, target: '1.3.6.1.6.3.1.1.5.3', window_s: 300 })
assert.match(T.treeProblem('device', { logic: 'AND', items: [{ ...ev.items[0], window_s: 30 }, ev.items[1]] }), /1 minute to 24 hours/)
assert.equal(T.treeProblem('apm_service', T.starterTree('apm_service')), null)
assert.equal(T.treeProblem('virtualization', T.starterTree('virtualization')), null)
assert.equal(T.treeProblem('appliance', T.starterTree('appliance')), null)
assert.equal(T.treeLabel('appliance', T.starterTree('appliance')), 'Data disk used > 85% or Scheduled backup failed or overdue')
assert.deepEqual(T.TREE_LINKS.virtualization.map((l) => l.on), ['device'])
assert.equal(T.TREE_LINKS.appliance.length, 0)
for (const [subject, source] of [['apm_service', 'apm'], ['virtualization', 'virtualization'], ['appliance', 'appliance']]) {
  assert.equal(C.ruleSource({ metric: 'combined', subject_type: subject }), source)
  assert.equal(W.ruleToState({ ...dev, subject_type: subject, condition_tree: T.starterTree(subject) }).source, source)
}
assert(wiz.includes("subject === 'apm_service' || subject === 'virtualization' ? st.target.trim() || null : null"),
  'APM and virtualisation combined rules keep their service / source scope')
assert(wiz.includes('<CombinedReplay'), 'the builder offers a replay over stored history')

// Windows event rules (host_windows_event, migrate-222): channel + event IDs, saved as an event alert.
{
  assert.deepEqual(S.parseEventIds('4698, 4697 4697;1102'), [1102, 4697, 4698])
  assert.equal(S.parseEventIds(''), 'Name at least one event ID.')
  assert.match(S.parseEventIds('12a'), /not a number/)
  assert.match(S.parseEventIds(Array.from({ length: 21 }, (_, i) => i).join(',')), /at most 20/)
  const ev = { ...S.EMPTY_EVENT_MATCH, event_ids: '1102' }
  assert.equal(S.eventMatchProblem(ev), null)
  assert.match(S.eventMatchProblem({ ...ev, field_name: 'ServiceName' }), /both a name and a value/)
  assert.match(S.eventMatchProblem({ ...ev, channel: ' ' }), /channel/)
  assert.deepEqual(S.eventMatchPayload({ ...ev, provider: ' P ', field_name: 'A', field_value: 'b' }),
    { channel: 'Security', event_ids: [1102], provider: 'P', field: { name: 'A', value: 'b' } })
  assert.equal(S.eventMatchLabel({ channel: 'Security', event_ids: [4697, 4698], provider: 'X' }), 'Security events 4697, 4698 from X')
  assert.equal(S.serverRuleCondition({ metric: 'host_windows_event', event_match: { channel: 'Security', event_ids: [1102] } }), 'Security event 1102')

  const draft = { ...S_DRAFT(), ...S.serverWatchChange(S_DRAFT(), 'host_windows_event'), event_match: ev }
  assert.equal(draft.reset_mode, 'none', 'a Windows event never recovers')
  assert.equal(S.serverDraftProblem(draft), null)
  assert.equal(S.serverDraftProblem({ ...draft, event_match: { ...ev, event_ids: '' } }).message, 'Name at least one event ID.')
  const body = S.serverRulePayload({ ...draft, reset_mode: 'auto' })
  assert.deepEqual([body.metric, body.operator, body.threshold, body.recovery_alert, body.clear_duration, body.min_duration],
    ['host_windows_event', 'gte', 1, false, null, 0])
  assert.deepEqual(body.event_match, { channel: 'Security', event_ids: [1102] })
  assert.equal(S.serverRulePayload(S_DRAFT()).event_match, null, 'other server rules send no event match')
  const saved = { id: 'r1', name: 'Audit log cleared', metric: 'host_windows_event', operator: 'gte', threshold: 1, severity: 'critical',
    cooldown: 900, event_match: { channel: 'Security', event_ids: [1102], field: { name: 'A', value: 'b' } }, subject_type: 'server' }
  assert.deepEqual(S.serverRuleCopy(saved).event_match, saved.event_match, 'Duplicate keeps what the rule matches')
  const st = W.ruleToState(saved)
  assert.equal(st.source, 'server')
  assert.deepEqual(st.event_match, { channel: 'Security', event_ids: '1102', provider: '', field_name: 'A', field_value: 'b' })
  assert(wiz.includes('<WindowsEventFields'), 'the wizard edits the channel and event IDs')
  assert(wiz.includes("(isServer && (serverKind === 'winevent' || serverKind === 'filechange' || serverKind === 'procexec'))"), 'a Windows event rule closes like other event alerts')
  const fields = fs.readFileSync('src/components/forms/WindowsEventFields.tsx', 'utf8')
  assert(fields.includes("api.post('/host-alert-rules/windows-event-coverage'"), 'the editor checks which servers collect the events')
}

// File change rules (host_file_change, migrate-234): kinds of change and filters, saved as an event alert.
{
  const fm = { ...S.EMPTY_FILE_MATCH, folder: ' c:\\inetpub\\ ', extensions: '.ASPX, exe, aspx', trusted_publishers: 'Microsoft Corporation' }
  assert.equal(S.fileMatchProblem(fm), null)
  assert.deepEqual(S.fileMatchPayload(fm), { actions: ['created', 'modified', 'renamed'], folder: 'c:\\inetpub',
    extensions: ['aspx', 'exe'], trusted_publishers: ['Microsoft Corporation'] })
  assert.equal(S.fileMatchPayload({ ...fm, folder: 'D:' }).folder, 'D:\\')
  assert.match(S.fileMatchProblem({ ...fm, actions: [] }), /at least one kind/)
  for (const bad of ['\\\\srv\\share', 'C:\\a\\..\\b', 'C:\\web*', 'inetpub']) {
    assert.match(S.fileMatchProblem({ ...fm, folder: bad }), /drive-letter/, bad)
  }
  assert.match(S.fileMatchProblem({ ...fm, extensions: 'a.b' }), /letters and digits/)
  assert.match(S.fileMatchProblem({ ...fm, names: 'site\\web.config' }), /name only/)
  assert.match(S.fileMatchProblem({ ...fm, extensions: Array.from({ length: 31 }, (_, i) => `e${i}`).join(',') }), /at most 30/)
  assert.equal(S.fileMatchLabel(S.fileMatchPayload(fm)),
    'Files added, changed or renamed under c:\\inetpub (.aspx, .exe), except programs signed by Microsoft Corporation')
  assert.equal(S.fileMatchLabel({ actions: ['modified'], names: ['web.config'] }), 'web.config changed')
  assert.equal(S.serverRuleCondition({ metric: 'host_file_change', file_match: { actions: ['created'], extensions: ['aspx'] } }),
    'Files added (.aspx)')

  const draft = { ...S_DRAFT(), ...S.serverWatchChange(S_DRAFT(), 'host_file_change'), file_match: fm }
  assert.equal(draft.reset_mode, 'none', 'a file change never recovers')
  assert.equal(S.serverDraftProblem(draft), null)
  assert.equal(S.serverDraftProblem({ ...draft, file_match: { ...fm, actions: [] } }).message, 'Choose at least one kind of change.')
  const body = S.serverRulePayload({ ...draft, reset_mode: 'auto' })
  assert.deepEqual([body.metric, body.operator, body.threshold, body.recovery_alert, body.clear_duration, body.min_duration, body.event_match],
    ['host_file_change', 'gte', 1, false, null, 0, null])
  assert.deepEqual(body.file_match.actions, ['created', 'modified', 'renamed'])
  assert.equal(S.serverRulePayload(S_DRAFT()).file_match, null, 'other server rules send no file match')
  const saved = { id: 'r2', name: 'Web shell', metric: 'host_file_change', operator: 'gte', threshold: 1, severity: 'critical',
    cooldown: 900, file_match: { actions: ['created'], folder: 'C:\\inetpub', extensions: ['aspx'] }, subject_type: 'server' }
  assert.deepEqual(S.serverRuleCopy(saved).file_match, saved.file_match, 'Duplicate keeps what the rule matches')
  const st = W.ruleToState(saved)
  assert.equal(st.source, 'server')
  assert.deepEqual(st.file_match, { actions: ['created'], folder: 'C:\\inetpub', extensions: 'aspx', names: '', trusted_publishers: '' })
  assert(wiz.includes('<FileChangeFields'), 'the wizard edits what a file change rule matches')
  assert(wiz.includes("label=\"Matches\" value={fileMatchLabel(fileMatchPayload(s.file_match))}"), 'the Review step names the match')
}

// Process execution rules (host_process_exec, migrate-237): programs, parents, path fragments; an event alert.
{
  const em = { ...S.EMPTY_EXEC_MATCH, image_names: ' cmd.exe, powershell.exe, CMD.EXE ', parent_names: 'w3wp.exe' }
  assert.equal(S.execMatchProblem(em), null)
  assert.deepEqual(S.execMatchPayload(em), { image_names: ['cmd.exe', 'powershell.exe'], parent_names: ['w3wp.exe'] })
  assert.equal(S.execMatchLabel(S.execMatchPayload(em)), 'cmd.exe or powershell.exe started by w3wp.exe')
  assert.match(S.execMatchProblem(S.EMPTY_EXEC_MATCH), /at least one program/)
  assert.match(S.execMatchProblem({ ...S.EMPTY_EXEC_MATCH, unsigned_only: true, trusted_publishers: 'X' }), /at least one program/)
  assert.match(S.execMatchProblem({ ...em, image_names: 'C:\\Windows\\cmd.exe' }), /file name only/)
  assert.match(S.execMatchProblem({ ...em, parent_names: 'w3wp*.exe' }), /file name only/)
  assert.match(S.execMatchProblem({ ...em, path_contains: '\\' }), /2 to 128/)
  assert.match(S.execMatchProblem({ ...em, path_contains: '\\te?p\\' }), /without wildcards/)
  assert.match(S.execMatchProblem({ ...em, path_contains: Array.from({ length: 11 }, (_, i) => `\\d${i}\\`).join(',') }), /at most 10/)
  assert.match(S.execMatchProblem({ ...em, image_names: Array.from({ length: 21 }, (_, i) => `p${i}.exe`).join(',') }), /at most 20/)
  const folders = { ...S.EMPTY_EXEC_MATCH, path_contains: '\\temp\\, \\inetpub\\', trusted_publishers: 'Microsoft Corporation', unsigned_only: true }
  assert.deepEqual(S.execMatchPayload(folders), { path_contains: ['\\temp\\', '\\inetpub\\'],
    trusted_publishers: ['Microsoft Corporation'], unsigned_only: true })
  assert.equal(S.execMatchLabel(S.execMatchPayload(folders)),
    'Program started from a path containing \\temp\\ or \\inetpub\\, not signed, except programs signed by Microsoft Corporation')
  assert.equal(S.serverRuleCondition({ metric: 'host_process_exec', exec_match: { parent_names: ['w3wp.exe'] } }),
    'Program started by w3wp.exe')

  const draft = { ...S_DRAFT(), ...S.serverWatchChange(S_DRAFT(), 'host_process_exec'), exec_match: em }
  assert.equal(draft.reset_mode, 'none', 'a process start never recovers')
  assert.equal(S.serverDraftProblem(draft), null)
  assert.equal(S.serverDraftProblem({ ...draft, exec_match: S.EMPTY_EXEC_MATCH }).message,
    'Name at least one program, parent program or path fragment.')
  const body = S.serverRulePayload({ ...draft, reset_mode: 'auto' })
  assert.deepEqual([body.metric, body.operator, body.threshold, body.recovery_alert, body.clear_duration, body.min_duration,
    body.event_match, body.file_match], ['host_process_exec', 'gte', 1, false, null, 0, null, null])
  assert.deepEqual(body.exec_match, { image_names: ['cmd.exe', 'powershell.exe'], parent_names: ['w3wp.exe'] })
  assert.equal(S.serverRulePayload(S_DRAFT()).exec_match, null, 'other server rules send no process match')
  assert(!JSON.stringify(body).includes('command_line'), 'a process rule never names a command line')
  const saved = { id: 'r3', name: 'IIS child', metric: 'host_process_exec', operator: 'gte', threshold: 1, severity: 'critical',
    cooldown: 900, exec_match: { parent_names: ['w3wp.exe'], unsigned_only: true }, subject_type: 'server' }
  assert.deepEqual(S.serverRuleCopy(saved).exec_match, saved.exec_match, 'Duplicate keeps what the rule matches')
  const st = W.ruleToState(saved)
  assert.equal(st.source, 'server')
  assert.deepEqual(st.exec_match, { image_names: '', parent_names: 'w3wp.exe', path_contains: '', trusted_publishers: '', unsigned_only: true })
  assert(wiz.includes('<ProcessExecFields'), 'the wizard edits what a process execution rule matches')
  assert(wiz.includes("label=\"Matches\" value={execMatchLabel(execMatchPayload(s.exec_match))}"), 'the Review step names the match')
  const fields = fs.readFileSync('src/components/forms/ProcessExecFields.tsx', 'utf8')
  assert(/process execution record turned on in the server's agent\s+policy/.test(fields), 'the editor says the record must be on')
  assert(/never makes it\s+collect more/.test(fields), 'the editor says the rule never makes the agent collect more')
}

// Wording: no third-party product names in the wizard.
assert(!/solarwinds/i.test(wiz), 'the wizard names no other product')
assert(wiz.includes("disabled={isEdit && (src === 'server') !== editingServerRule}"), 'a saved rule cannot switch between server and device families')

const page = fs.readFileSync('src/pages/AlertRulesPage.tsx', 'utf8')
assert(page.includes("api.post('/host-alert-rules', serverRuleCopy(rule))"), 'Duplicate sends a server rule to the server API')
assert(page.includes('serverScopeLabel(r, {'), 'the Alert Rules list names a server rule\'s tag / group scope')

console.log('Server alert rules: wizard opens host_* rules on the Server tab, saves through /host-alert-rules (scope, schedule, reset, policy), validates names and scope, lists them in words; combined server, device and service-check rules open, save and list as condition trees (linked assets, per-condition holds); Device Down is a device rule only (a silent agent is Agent offline).')
