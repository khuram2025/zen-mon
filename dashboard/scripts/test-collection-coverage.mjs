// Collection coverage page (GET /agent-fleet/coverage): filters, CSV export, the sidebar entry, and the
// agent_data_lost rule in the wizard catalogue. NemesIIS response plan, Phase 1 part 2.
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

const C = await load(`export * from './src/pages/servers/collectionCoverage'`)
const K = await load(`export * from './src/components/forms/alertRuleCatalog'`)

const cell = (state, detail = null) => ({ state, at: null, detail })
const MODULES = ['heartbeat', 'enrolment', 'version', 'policy', 'metrics', 'processes', 'events', 'services',
  'inventory', 'clock', 'prerequisites', 'data_loss']
const row = (name, overrides = {}, extra = {}) => ({
  server_id: name, server_name: name, ip: '10.0.0.1', agent_id: `a-${name}`, platform: 'windows', version: '1.15.0',
  policy: 'Windows Baseline', status_reported_at: null, time_source: null, prerequisites: [], overall: 'ok',
  cells: Object.fromEntries(MODULES.map((m) => [m, overrides[m] || cell('ok')])), ...extra,
})
const rows = [
  row('web-01', { events: cell('error', 'System: The RPC server is unavailable') }, { overall: 'problem' }),
  row('db-01', { prerequisites: cell('warning', 'missing: Sysmon') }, { overall: 'attention' }),
  row('app-01', { clock: cell('unknown', 'not measured yet') }, { overall: 'attention' }),
  row('lin-01', { events: cell('na'), prerequisites: cell('na') }, { platform: 'linux' }),
]

const f = (patch) => C.filterRows(rows, { ...C.EMPTY_FILTER, ...patch }).map((r) => r.server_name)
assert.deepEqual(f({}), ['web-01', 'db-01', 'app-01', 'lin-01'])
assert.deepEqual(f({ state: 'problem' }), ['web-01'], 'error or late in any module')
assert.deepEqual(f({ state: 'attention' }), ['db-01', 'app-01'], 'attention or unknown')
assert.deepEqual(f({ module: 'events', state: 'error' }), ['web-01'])
assert.deepEqual(f({ module: 'clock', state: 'error' }), [], 'a module filter looks only at that module')
assert.deepEqual(f({ module: 'events', state: 'na' }), ['lin-01'])
assert.deepEqual(f({ platform: 'linux' }), ['lin-01'])
assert.deepEqual(f({ q: 'DB-' }), ['db-01'])
assert.equal(C.STATE_TONE.unknown === 'success', false, 'unknown is never shown as OK')

const modules = MODULES.map((key) => ({ key, label: key }))
const csv = C.coverageCsv([row('=cmd|calc', { events: cell('error', 'a, "quoted" error') })], modules)
const [header, line] = csv.trim().split('\r\n')
assert(header.startsWith('Server,IP address,Platform,Agent version,Policy,Overall,heartbeat,heartbeat detail,heartbeat time'))
assert(line.startsWith("'=cmd|calc,"), 'a formula-like value is neutralised')
assert(line.includes('Error,"a, ""quoted"" error"'), 'commas and quotes are escaped')

// Sidebar, route, API.
const nav = fs.readFileSync('src/components/layout/navigation.ts', 'utf8')
assert(nav.includes("to: '/collection-coverage', label: 'Collection Coverage'") && /collection-coverage'[^\n]*permission: 'servers\.view'/.test(nav),
  'the sidebar entry declares servers.view')
const app = fs.readFileSync('src/App.tsx', 'utf8')
assert(app.includes('path="collection-coverage" element={<CollectionCoveragePage />}'))
const page = fs.readFileSync('src/pages/servers/CollectionCoveragePage.tsx', 'utf8')
assert(page.includes("api.get('/agent-fleet/coverage')"))
assert(!/text-\[\d+px\]/.test(page), 'rem type scale only')
const catalog = JSON.parse(fs.readFileSync('../server/app/core/page_catalog.json', 'utf8'))
assert(JSON.stringify(catalog).includes('/collection-coverage'), 'page catalog regenerated')

// The data loss rule.
const spec = K.METRIC_SPECS ? K.METRIC_SPECS.find((m) => m.key === 'agent_data_lost') : null
const catalogSrc = fs.readFileSync('src/components/forms/alertRuleCatalog.ts', 'utf8')
assert(spec || catalogSrc.includes("key: 'agent_data_lost'"), 'agent_data_lost is in the wizard catalogue')
assert(K.AGENT_GAP_METRICS.has('agent_data_lost'))
const wiz = fs.readFileSync('src/components/forms/AlertRuleWizardDialog.tsx', 'utf8')
assert(wiz.includes("'agent_collector_failing', 'agent_data_lost'].includes(rule.metric)"), 'a saved data loss rule opens as a gap rule')

// Hosts without an agent (Phase 1 part 4): filters, review keys, links, CSV, and the tab.
const H = await load(`export * from './src/pages/servers/hostsWithoutAgent'`)
const sighting = (kind, label, ref = null) => ({ kind, label, name: null, ips: [], seen_at: null, origin: null, os: null, detail: null, ref })
const gap = (name, verdict, extra = {}) => ({
  key: `name:${name}`, name, names: [name], ips: ['10.0.0.9'], os: null, verdict, verdict_label: verdict,
  agent_server: null, inventory: null, sources: ['vm'], sightings: [sighting('vm', 'Virtual machine')], last_seen: null,
  review: null, ...extra,
})
const gapRows = [
  gap('hq-crmfe01', 'not_in_inventory', { os: 'Windows Server 2019' }),
  gap('imposter', 'conflict', { agent_server: { id: 's1', name: 'web-01' }, sources: ['discovery'] }),
  gap('esx-07', 'no_agent', { review: { key: 'name:esx-07', reason: 'agent_not_possible', reason_label: 'Appliance', note: null, reviewed_by: 'a', reviewed_at: null } }),
]
const g = (patch) => H.filterGaps(gapRows, { ...H.EMPTY_GAP_FILTER, ...patch }).map((i) => i.name)
assert.deepEqual(g({}), ['hq-crmfe01', 'imposter'], 'reviewed hosts are hidden unless asked for')
assert.deepEqual(g({ reviewed: true }), ['hq-crmfe01', 'imposter', 'esx-07'])
assert.deepEqual(g({ verdict: 'conflict' }), ['imposter'])
assert.deepEqual(g({ source: 'discovery' }), ['imposter'])
assert.deepEqual(g({ q: 'web-01' }), ['imposter'], 'search covers the agent server named in a conflict')
assert.deepEqual(g({ q: '2019' }), ['hq-crmfe01'])
assert.deepEqual(H.reviewKeys(gap('x', 'no_agent', { names: ['x', 'y'], ips: ['10.0.0.1'] })).map((k) => k.key),
  ['name:x', 'name:y', 'ip:10.0.0.1'])
assert.equal(H.refLink({ kind: 'server', id: 's1' }), '/servers/s1')
assert.equal(H.refLink({ kind: 'udt_endpoint', id: 'e1' }), '/udt/endpoints/e1')
assert.equal(H.refLink({ kind: 'discovery_run', id: null }), null)
assert.equal(H.VERDICT_TONE.not_in_inventory === 'success', false)
const [gh, gl] = H.gapsCsv([gap('=evil', 'not_in_inventory')]).trim().split('\r\n')
assert(gh.startsWith('Host,Names,Addresses,Verdict'))
assert(gl.startsWith("'=evil,"), 'a formula-like value is neutralised')
assert(page.includes("tabParam === 'hosts'") && page.includes('<HostsWithoutAgentPanel />'), 'the second tab')
const panel = fs.readFileSync('src/pages/servers/HostsWithoutAgentPanel.tsx', 'utf8')
assert(panel.includes("api.get('/agent-fleet/hosts-without-agent')") && panel.includes('enabled: !scoped'),
  'scoped users never fetch the list')
assert(panel.includes("useCan()('servers.manage')"), 'reviews need servers.manage')
assert(!/text-\[\d+px\]/.test(panel), 'rem type scale only')

const F = await load(`export * from './src/pages/servers/fileCheck'`)
const parsed = F.parsePaths('C:\\inetpub\\x.aspx\n c:\\INETPUB\\x.aspx \n\n\\\\srv\\share\\x\nC:\\a\\..\\b\nC:\\x*.aspx\nC:\\d*r\\x.dll\nC:\\w\\[a]*\nD:\\a b\\c.dll')
assert.deepEqual(parsed.paths, ['C:\\inetpub\\x.aspx', 'C:\\x*.aspx', 'D:\\a b\\c.dll'], 'paths deduplicated ignoring case; a wildcard name allowed')
assert.deepEqual(parsed.invalid, ['\\\\srv\\share\\x', 'C:\\a\\..\\b', 'C:\\d*r\\x.dll', 'C:\\w\\[a]*'], 'UNC, relative parts, wildcard folders and classes refused')
const reg = F.parseRegistry('HKLM\\SOFTWARE\\Vendor\\\nhklm\\software\\vendor\nHKU\\S-1-5-18\\Run | Updater\nHKCU\\Software\nHKLM\\*')
assert.deepEqual(reg.items, [{ key: 'HKLM\\SOFTWARE\\Vendor' }, { key: 'HKU\\S-1-5-18\\Run', value: 'Updater' }])
assert.deepEqual(reg.invalid, ['HKCU\\Software', 'HKLM\\*'], 'HKLM and HKU exact keys only')
const hp = F.parseHashes(`${'A'.repeat(64)}, ${'b'.repeat(40)} ${'b'.repeat(40)}\nxyz ${'c'.repeat(33)}`)
assert.deepEqual(hp.hashes, ['a'.repeat(64), 'b'.repeat(40)])
assert.deepEqual(hp.invalid, ['xyz', 'c'.repeat(33)])
const ans = (path, state, extra = {}) => ({ path, state, reason: null, kind: null, size: null, created: null, modified: null,
  owner: null, checked_at: 'c', sha256: null, sha1: null, md5: null, signature: null, matched: null, ...extra })
const fcheck = {
  id: 'c1', requested_by: 'admin', paths: ['C:\\x.exe', 'C:\\e.txt'], hash_algorithms: ['md5'], match_hashes: ['d'.repeat(32)],
  selection: {}, reason: null, server_count: 4, created_at: '2026-12-12T08:00:00Z', expires_at: '',
  targets: [
    { server_id: 'a', server_name: '=web', state: 'answered', reason: null, completed_at: 't', files: [
      ans('C:\\x.exe', 'found', { kind: 'file', size: 3, owner: 'BUILTIN\\Administrators', sha256: 'ab', md5: 'd'.repeat(32), matched: true }),
      ans('C:\\e.txt', 'found', { kind: 'file', size: 0 })] },
    { server_id: 'b', server_name: 'db', state: 'unavailable', reason: 'the agent is older than 1.17.0', files: [], completed_at: 't' },
    { server_id: 'c', server_name: 'app', state: 'pending', reason: null, files: [], completed_at: null },
    { server_id: 'd', server_name: 'iis', state: 'answered', reason: null, completed_at: 't', files: [
      ans('C:\\x.exe', 'could_not_check', { reason: 'access denied' })] },
  ],
  summary: { servers: {}, paths: [] },
}
assert.equal(F.answerFor(fcheck.targets[1], 'C:\\x.exe').state, 'unavailable', 'a server that did not answer is never not found')
assert.equal(F.answerFor(fcheck.targets[2], 'C:\\x.exe').state, 'pending')
assert.equal(F.answerFor(fcheck.targets[3], 'C:\\e.txt').state, 'could_not_check', 'a path the agent skipped could not be checked')
const fl = F.fileCheckCsv(fcheck).trim().split('\r\n')
assert(fl[0].startsWith('Server,Path,State,Reason,Kind,Size (bytes),Created,Modified,Owner,Checked at,SHA-256,SHA-1 (matching only),MD5 (matching only)'))
assert(fl[1].startsWith("'=web,C:\\x.exe,Found,,file,3,"), 'formula-like server names neutralised')
assert(fl[1].endsWith(',yes'), 'indicator matches exported')
assert(fl[2].includes(',Found,,file,0,'), 'a zero-byte file keeps its size')
assert(fl[3].includes(',Unavailable,the agent is older than 1.17.0,'))
assert(fl[5].includes(',Waiting,'))
assert(fl[7].includes(',Could not check,access denied,'))
const wild = { ...fcheck, paths: ['C:\\w\\*.aspx'], registry: [{ key: 'HKLM\\SOFTWARE\\Evil', value: 'Run' }],
  targets: [{ server_id: 'a', server_name: 'web', state: 'answered', reason: null, completed_at: 't',
    files: [ans('C:\\w\\*.aspx', 'found', { matches: [ans('C:\\w\\a.aspx', 'found', { kind: 'file', size: 1 })] })],
    registry: [{ key: 'HKLM\\SOFTWARE\\Evil', value: 'Run', state: 'found', reason: null, last_write: 'w', subkeys: 0, values: 2,
      value_type: 'string', value_size: 20, checked_at: 'c' }] }] }
const wl = F.fileCheckCsv(wild).trim().split('\r\n')
assert(wl[2].startsWith('web,C:\\w\\a.aspx,Found,matches C:\\w\\*.aspx,file,1,'), 'one CSV line per wildcard match')
assert(wl[3].startsWith('web,HKLM\\SOFTWARE\\Evil [Run],Found,') && wl[3].includes('value string, 20 bytes'), 'registry facts, never data')
const fsearch = fs.readFileSync('src/pages/servers/FleetSearchPage.tsx', 'utf8')
assert(fsearch.includes("useCan()('system.admin')") && fsearch.includes('live: admin && live && canLive'), 'live checks are an administrator\'s')
assert(nav.includes("to: '/fleet-search', label: 'Fleet Search'") && /fleet-search'[^\n]*permission: 'servers\.view'/.test(nav))
assert(app.includes('path="fleet-search" element={<FleetSearchPage />}'))
assert(JSON.stringify(catalog).includes('/fleet-search') && JSON.stringify(catalog).includes('/inventory/patches'), 'page catalog regenerated')
const S = await load(`export * from './src/pages/servers/fleetSearch'`)
const search = { indicators: [{ type: 'kb', value: 'KB5034441' }], sources: { updates: 'Installed updates' },
  servers: [{ server_id: 'a', server_name: '+db', indicators: [{ state: 'unavailable', sources: {
    updates: { state: 'unavailable', reason: 'the installed updates list was cut at 2,000 entries', hits: null, first_seen: null, last_seen: null, sample: null } } }] }] }
const sl = S.fleetSearchCsv(search).trim().split('\r\n')
assert(sl[1].startsWith("'+db,kb,KB5034441,Unavailable,Installed updates,Unavailable,\"the installed updates list was cut at 2,000 entries\""), 'each source and its reason exported')
assert.equal(S.indicatorProblem({ type: 'sha256', value: 'xyz' }), 'Not a SHA256')
assert.equal(S.indicatorProblem({ type: 'file', value: 'evil.exe' }), null)
const P = await load(`export * from './src/pages/inventory/patches'`)
assert.deepEqual(P.patchName({ title: null, description: 'Security Update' }), { text: 'Security Update', note: 'Title not reported by the server' })
assert(page.includes('<FileCheckPanel />') && page.includes("tabParam === 'files'"), 'the third tab')
const fpanel = fs.readFileSync('src/pages/servers/FileCheckPanel.tsx', 'utf8')
assert(fpanel.includes("useCan()('system.admin')") && fpanel.includes('enabled: admin'), 'administrators only')
assert(fpanel.includes('tags: tagNames') && fpanel.includes('group_ids: [...groups]'), 'tag and group selection')
assert(!/text-\[\d+px\]/.test(fpanel), 'rem type scale only')

console.log('File check: paths and hashes parsed like the server, unanswered servers unavailable (never not found), could-not-check kept apart, zero bytes, CSV escapes formulas, tag/group selection, admin-only tab.')
console.log('Collection coverage: filters by module and state (unknown never OK), CSV export escapes formulas and quotes, sidebar entry with servers.view and page catalog, agent_data_lost in the wizard; hosts without an agent: filters, review keys, links, CSV and the tab.')
