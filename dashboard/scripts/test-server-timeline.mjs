// Server timeline (docs/server-timeline.md; NemesIIS Phase 4c): the clock cell never calls an unmeasured offset
// "in step", the row text uses only what the appliance sends, fleet search links open the Timeline tab over the
// search window, and the tab is wired into the server page.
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
  stdin: { contents: `export * from './src/pages/servers/serverTimeline'`, resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022', plugins: [aliasPlugin], logLevel: 'silent',
})
const T = await import(`data:text/javascript;base64,${Buffer.from(out.outputFiles[0].text).toString('base64')}`)

// Clock cell: null is "not measured", never in step; appliance and date rows have no agent clock.
assert.deepEqual(T.clockText({ time_basis: 'agent', clock_offset_s: null, clock_flag: null }), { text: 'offset not measured', warn: false })
assert.deepEqual(T.clockText({ time_basis: 'agent', clock_offset_s: 0, clock_flag: false }), { text: 'in step', warn: false })
assert.deepEqual(T.clockText({ time_basis: 'agent', clock_offset_s: 400, clock_flag: true }), { text: '6 min 40 s ahead', warn: true })
assert.deepEqual(T.clockText({ time_basis: 'agent', clock_offset_s: -3, clock_flag: false }), { text: '3 s behind', warn: false })
assert.deepEqual(T.clockText({ time_basis: 'appliance', clock_offset_s: null, clock_flag: null }), { text: 'appliance time', warn: false })
assert.deepEqual(T.clockText({ time_basis: 'date', clock_offset_s: null, clock_flag: null }), { text: 'date only', warn: false })
assert.equal(T.offsetText(7260), '2 h 1 min ahead')

// Row text.
const row = (source, detail) => ({ source, time: null, time_basis: 'agent', received_at: null, clock_offset_s: null,
  clock_flag: null, title: '', detail, ref: 'x' })
assert.equal(T.detailText(row('executions', { image: 'C:\\Windows\\System32\\cmd.exe', parent_image: 'C:\\Windows\\explorer.exe',
  account: 'CORP\\bob', sha256: 'b'.repeat(64), signature: 'signed_catalog' })),
  'C:\\Windows\\System32\\cmd.exe · parent C:\\Windows\\explorer.exe · as CORP\\bob · SHA-256 bbbbbbbbbbbb… · signed catalog')
assert.equal(T.detailText(row('files', { path: 'C:\\inetpub\\a.aspx', old_sha256: 'c'.repeat(64) })), 'C:\\inetpub\\a.aspx · was cccccccccccc…')
assert.equal(T.detailText(row('services', { event_id: 7045, account: 'LocalSystem' })), 'event 7045 · runs as LocalSystem')
assert.equal(T.detailText(row('events', { level: 'error', component: '', excerpt: 'Faulting application' })), 'error · Faulting application')
// Only known fields are shown: anything else the row might carry is ignored.
assert.equal(T.detailText(row('executions', { image: 'x.exe', command_line: 'x.exe --secret' })), 'x.exe')

// Fleet search hand-off: the search window, narrowed to an hour around what was found.
const search = { created_at: '2026-12-12T12:00:00.000Z', hours: 168 }
const parse = (href) => new URL(href, 'https://appliance.example')
let u = parse(T.searchTimelineHref('s1', search))
assert.equal(u.pathname, '/servers/s1')
assert.equal(u.searchParams.get('tab'), 'timeline')
assert.equal(u.searchParams.get('since'), '2026-12-05T12:00:00.000Z')
assert.equal(u.searchParams.get('until'), '2026-12-12T12:00:00.000Z')
u = parse(T.searchTimelineHref('s1', search, [{ first_seen: '2026-12-10T08:00:00Z', last_seen: '2026-12-10T09:30:00Z' },
  { first_seen: null, last_seen: null }]))
assert.equal(u.searchParams.get('since'), '2026-12-10T07:00:00.000Z')
assert.equal(u.searchParams.get('until'), '2026-12-10T10:30:00.000Z')
u = parse(T.searchTimelineHref('s1', search, [{ first_seen: '2026-12-12T11:50:00Z', last_seen: '2026-12-12T11:55:00Z' }]))
assert.equal(u.searchParams.get('until'), '2026-12-12T12:00:00.000Z', 'never past the search time')
u = parse(T.timelineHref('s2', '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', ['executions', 'files']))
assert.equal(u.searchParams.get('sources'), 'executions,files')

// Wiring: the tab, its API and the fleet search link.
const data = fs.readFileSync(path.join(src, 'pages/servers/detail/data.ts'), 'utf8')
assert.match(data, /\{ key: 'timeline', label: 'Timeline', icon: History \}/)
const page = fs.readFileSync(path.join(src, 'pages/servers/detail/ServerDetailPage.tsx'), 'utf8')
assert.match(page, /tab === 'timeline' && <TimelineTab server=\{server\} \/>/)
const tab = fs.readFileSync(path.join(src, 'pages/servers/detail/tabs/TimelineTab.tsx'), 'utf8')
assert.match(tab, /\/servers\/\$\{server\.id\}\/timeline/)
assert.match(tab, /params\.get\('since'\)/)
assert.doesNotMatch(tab, /command_line/)
assert.doesNotMatch(tab, /text-\[\d+px\]/, 'rem type scale only')
const fleet = fs.readFileSync(path.join(src, 'pages/servers/FleetSearchPage.tsx'), 'utf8')
assert.match(fleet, /searchTimelineHref\(s\.server_id, search,/)

console.log('Server timeline UI: clock cell, row text, fleet search hand-off, Timeline tab wiring.')
