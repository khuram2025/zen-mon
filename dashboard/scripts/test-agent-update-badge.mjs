import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import { renderToStaticMarkup } from 'react-dom/server'
import { transformWithEsbuild } from 'vite'

const page = fs.readFileSync('src/pages/servers/AgentFleetPage.tsx', 'utf8')
const source = page.slice(page.indexOf('const UPDATE_SUCCESS_VISIBLE_MS'), page.indexOf("/** The agent's monitoring profile"))
const { code } = await transformWithEsbuild(source, 'badge.tsx', {loader:'tsx', jsx:'automatic', format:'cjs'})
const render = new Function('require','MONITORING_PROFILES','relativeTime','Badge','CheckCircle2','AlertTriangle','RefreshCw',
  code + ';return AgentUpdateBadge')(createRequire(import.meta.url), [], () => 'now', 'span','i','i','i')
function display(agent = {}, status = {}) {
  const update_status = { state:'succeeded', target_version:'1.19.0', updated_at:new Date().toISOString(), ...status }
  const row = {version:'1.19.0', update_status, version_state:'latest', desired_version:null, ...agent}
  return renderToStaticMarkup(render({agent:row})).replace(/<[^>]*>/g,'').trim()
}
const outdated = {version_state:'outdated'}
const pending = {desired_version:'1.19.1'}
assert.equal(display(outdated),'')
assert.equal(display(pending),'')
assert.equal(display({...outdated,...pending}),'')
assert.equal(display(),'Updated')
assert.equal(display({desired_version:'1.19.0'}),'Updated')
assert.equal(display({}, {updated_at:new Date(Date.now()-86400001).toISOString()}),'')
assert.equal(display({version:'1.18.0'}),'')
assert.equal(display(outdated,{kind:'profile',target_profile:'infrastructure'}),'APM removed')
assert.equal(display(outdated,{state:'failed'}),'Update to 1.19.0 failed')
assert.equal(display(outdated,{state:'installing'}),'Installing 1.19.0')
assert.equal(display(outdated,{state:'downloading'}),'Downloading 1.19.0')
console.log('Passed 11 agent badge checks')
