// SIEM forwarding (docs/siem-forwarding.md; NemesIIS Phase 4): the form refuses what the appliance refuses, a stored
// token is never re-sent or shown, the status never reads as working without a success, and the card sits on the
// administrator-only Security & TLS tab.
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
  stdin: { contents: `export * from './src/components/settings/siemForwarding'`, resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022', plugins: [aliasPlugin], logLevel: 'silent',
})
const S = await import(`data:text/javascript;base64,${Buffer.from(out.outputFiles[0].text).toString('base64')}`)

// Hosts: the cases server/tests/test_siem_forwarding.py accepts and refuses.
for (const ok of ['siem.example.test', 'siem', '10.0.0.5', '2001:db8::1', 'siem-01.corp.local.']) {
  assert.equal(S.siemHostError(ok), null, ok)
}
const refusedHosts = {
  '': 'Enter the host', 'https://siem.example.test': 'not a URL', 'siem.example.test:514': 'not a URL', 'user@siem': 'not a URL',
  'siem/path': 'not a URL', '-siem': 'valid host', 'si_em': 'valid host', ['a'.repeat(254)]: 'too long',
}
for (const [h, words] of Object.entries(refusedHosts)) {
  const err = S.siemHostError(h)
  assert(err && err.includes(words), `${JSON.stringify(h)} → ${err}`)
}

// Splunk URLs: https only, no credentials, query or fragment.
assert.equal(S.hecUrlError('https://splunk.example.test:8088'), null)
assert.equal(S.hecUrlError('https://10.0.0.9/services/collector/event'), null)
for (const [u, words] of Object.entries({
  'http://splunk:8088': 'https://', 'https://admin:pw@splunk:8088': 'token field',
  'https://splunk:8088/services/collector?token=abc': 'query', 'https://spl unk': 'spaces', '': 'Enter the HTTP',
})) {
  const err = S.hecUrlError(u)
  assert(err && err.includes(words), `${JSON.stringify(u)} → ${err}`)
}

// The form: off by default; enabling needs a stream (and a token for Splunk unless one is stored).
assert.equal(S.EMPTY_SIEM_FORM.enabled, false)
const syslog = { ...S.EMPTY_SIEM_FORM, name: 'SOC', host: 'siem.example.test' }
assert.deepEqual(S.validateSiemForm(syslog), {})
assert.match(S.validateSiemForm({ ...syslog, enabled: true, streams: [] }).streams, /at least one stream/)
assert.match(S.validateSiemForm({ ...syslog, port: '70000' }).port, /1 to 65535/)
assert.match(S.validateSiemForm(syslog, [{ ...syslog, id: 'other', name: 'soc' }]).name, /Another destination/)
const splunk = { ...S.EMPTY_SIEM_FORM, name: 'Splunk', type: 'splunk_hec', url: 'https://splunk:8088', enabled: true }
assert.match(S.validateSiemForm(splunk).token, /Enter the HTTP Event Collector token/)
assert.deepEqual(S.validateSiemForm({ ...splunk, token_set: true }), {})
assert.match(S.validateSiemForm({ ...splunk, token: 'x', index: 'Main' }).index, /lower-case/)
assert.match(S.validateSiemForm({ ...syslog, ca_pem: '-----BEGIN PRIVATE KEY-----' }).ca_pem, /never a private key/)

// The payload: a stored token is never re-sent; a typed one is; syslog gets its default port.
const stored = {
  id: 'd1', name: 'Splunk', type: 'splunk_hec', enabled: true, streams: ['file_changes', 'alerts'], host: null, port: null,
  transport: null, facility: 16, url: 'https://splunk:8088', index: null, ca_pem: null, token_set: true,
}
const [p] = S.payloadFromDestinations([stored])
assert.equal('token' in p, false, 'the stored token stays on the appliance')
assert.deepEqual(p.streams, ['alerts', 'file_changes'])
assert.equal(S.payloadFromForm({ ...S.formFromDestination(stored), token: ' new-token ' }).token, 'new-token')
assert.equal(S.formFromDestination(stored).token, '', 'the form never holds the stored token')
assert.deepEqual(S.payloadFromForm({ ...syslog, transport: 'udp' }).port, 514)
assert.deepEqual(S.payloadFromForm(syslog).port, 6514)

// Status wording.
const st = (enabled, status) => S.statusText({ ...stored, enabled, status })
const base = { queued: 0, oldest_queued_at: null, sent: 0, dropped: 0, last_success_at: null, last_error: null,
  last_error_at: null, failures: 0, next_attempt_at: null }
assert.deepEqual(st(false, base), { tone: 'muted', text: 'Off' })
assert.equal(st(true, base).text, 'Nothing sent yet')
assert.equal(st(true, { ...base, last_success_at: '2026-12-12T10:00:00Z' }).tone, 'success')
assert.deepEqual(st(true, { ...base, last_success_at: '2026-12-12T10:00:00Z', last_error_at: '2026-12-12T10:05:00Z',
  last_error: 'connection refused' }), { tone: 'danger', text: 'Failing: connection refused' })
assert.equal(st(true, { ...base, queued: 5, dropped: 3 }).tone, 'warning')

// Streams: the four the appliance knows, and the process stream promises no command lines.
assert.deepEqual(S.SIEM_STREAMS.map((s) => s.key), ['alerts', 'file_changes', 'process_executions', 'windows_event_matches'])
assert.match(S.SIEM_STREAMS.find((s) => s.key === 'process_executions').hint, /Never the command line/)

// Wiring: the card is on Security & TLS (administrator only) and talks to the admin API.
const tab = fs.readFileSync(path.join(src, 'components/SecurityTabContent.tsx'), 'utf8')
assert.match(tab, /<SiemForwardingCard \/>/)
const settings = fs.readFileSync(path.join(src, 'pages/GeneralSettingsPage.tsx'), 'utf8')
assert.match(settings, /value: 'security', label: 'Security & TLS', icon: ShieldCheck, permission: 'system\.admin'/)
const card = fs.readFileSync(path.join(src, 'components/settings/SiemForwardingCard.tsx'), 'utf8')
assert.match(card, /SIEM_BASE = '\/system\/siem-forwarding'/)
assert.match(card, /useCan\(\)\('system\.admin'\)/)
assert.doesNotMatch(card, /text-\[\d+px\]/, 'rem type scale only')

console.log('SIEM forwarding UI: host/URL checks match the appliance, tokens never re-sent, status wording, card on Security & TLS.')
