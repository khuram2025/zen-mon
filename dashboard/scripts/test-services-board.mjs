// Service checks board wording and counts (1.25.62 canary findings on .221):
// the fleet sentence never says "none is down" next to a Down monitor, the
// flapping banner formats long recoveries, and detail incident counts come
// from the paired incident list so gap-split outages are one incident.
import assert from 'node:assert/strict'
import path from 'node:path'
import { build } from 'esbuild'
process.env.TZ = 'UTC'

const code = `
export { fleetUptimeStory } from '@/components/services/list/FleetSummary'
export { flappingStory } from '@/components/services/detail/Board'
export { incidentWindowCounts } from '@/components/services/detail/incidents'
export { windowInsights } from '@/components/services/detail/UptimeBoard'
`
const compiled = await build({
  stdin: { contents: code, loader: 'ts', resolveDir: process.cwd() },
  bundle: true, write: false, format: 'esm', platform: 'browser', jsx: 'automatic',
  alias: { '@': path.resolve('src') },
  define: { 'process.env.NODE_ENV': '"production"', 'import.meta.env': '{}' },
  loader: { '.svg': 'empty', '.png': 'empty', '.css': 'empty' },
  logLevel: 'silent',
})
const m = await import(`data:text/javascript;base64,${Buffer.from(compiled.outputFiles[0].text).toString('base64')}`)

// Fleet sentence: a Down monitor with no 24 h figure is named, never "none is down".
const uptime = { a: 99.99, b: 100, c: 56.66, d: null }
let s = m.fleetUptimeStory(uptime, ['d']).sentence
assert.doesNotMatch(s, /none is down/i, s)
assert.match(s, /1 down monitor has no confirmed 24 h data yet/, s)
assert.match(s, /^1 of 3 monitors with data is below 99\.95%\./, s)
s = m.fleetUptimeStory(uptime, []).sentence
assert.match(s, /None is down now\.$/, s)
s = m.fleetUptimeStory({ a: 100, b: 100 }, ['x', 'y']).sentence
assert.match(s, /^All 2 monitors with data are at 99\.95% or better\. 2 down monitors have no confirmed 24 h data yet\.$/, s)
s = m.fleetUptimeStory({ a: 100 }, ['a']).sentence
assert.match(s, /1 is down now\.$/, s)

// Flapping banner: durations are formatted, never thousands of minutes.
const now = Date.UTC(2026, 11, 13, 3, 30)
const min = 60_000, day = 86_400_000
const outages = [
  { id: '1', start: now - 10 * 60 * min, end: now - 10 * 60 * min + 32_000, kind: 'down', reason: 'HTTP 503, expected 200', clippedStart: false, endKind: 'recovered' },
  { id: '2', start: now - 41 * day, end: now - 11 * 60 * min, kind: 'down', reason: 'Timeout', clippedStart: false, endKind: 'recovered' },
  { id: '3', start: now - 42 * day, end: now - 41 * day - 5 * min, kind: 'down', reason: 'Timeout', clippedStart: false, endKind: 'recovered' },
]
const story = m.flappingStory(3, outages, now, 'up', 120)
assert.doesNotMatch(story.body, /\d{4,} minutes/, story.body)
assert.match(story.body, /within 32s to 40d 1\dh/, story.body)

// Paired counts: overlap per window; null when the list is cut or unsupported.
const listed = { supported: true, outages: outages.slice(0, 2), total: 2, response: {} }
const paired = m.incidentWindowCounts(listed, now)
assert.deepEqual({ ...paired, mtbfSec: Math.round(paired.mtbfSec) }, { h1: 0, d1: 2, d7: 2, d30: 2, mtbfSec: 3600 })
assert.equal(m.incidentWindowCounts({ ...listed, total: 150 }, now), null)
assert.equal(m.incidentWindowCounts({ supported: false }, now), null)
assert.equal(m.incidentWindowCounts(undefined, now), null)
const old = { supported: true, outages: [{ ...outages[0], start: now - 9 * day, end: now - 8 * day }], total: 1, response: {} }
assert.deepEqual(m.incidentWindowCounts(old, now), { h1: 0, d1: 0, d7: 0, d30: 1, mtbfSec: null })
const open = { supported: true, outages: [{ ...outages[0], start: now - 9 * day, end: null, endKind: 'ongoing' }], total: 1, response: {} }
assert.deepEqual(m.incidentWindowCounts(open, now), { h1: 1, d1: 1, d7: 1, d30: 1, mtbfSec: null })

// Uptime tab insights follow the paired list: one gap-split outage is not "more frequent",
// and time between incidents is not the seconds between gap-split pieces.
const sla = (incident_count, total_downtime_sec, mtbf_sec) => ({ incident_count, total_downtime_sec, mtbf_sec, covered_sec: 86400 })
const insights = m.windowInsights(sla(63, 56520, 50), sla(86, 533040, 13), { sinceMs: now - 3600_000, down: false }, now, paired)
assert.equal(insights[0].title, 'All outages fell in the last 7 days', JSON.stringify(insights[0]))
assert.match(insights[0].text, /^2 incidents/)
assert.equal(insights[1].value, '1h 0m')
const legacy = m.windowInsights(sla(63, 56520, 50), sla(86, 533040, 13), { sinceMs: null, down: false }, now, null)
assert.match(legacy[0].text, /^63 of the 86 incidents/)
assert.equal(legacy[1].value, '13s')

console.log('Service checks board regressions passed: fleet down wording, flapping durations, paired incident counts.')
