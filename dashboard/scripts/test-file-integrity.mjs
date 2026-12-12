// File integrity (docs/file-integrity.md; NemesIIS Phase 4): the policy editor's folder check refuses what the
// appliance refuses, the hash text says what a file held, and the server page shows the panel.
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
  stdin: { contents: `export * from './src/pages/servers/fileIntegrity'; export * from './src/pages/servers/policyPresets'`, resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022', plugins: [aliasPlugin], logLevel: 'silent',
})
const F = await import(`data:text/javascript;base64,${Buffer.from(out.outputFiles[0].text).toString('base64')}`)

// Folders: the same cases server/tests/test_file_integrity.py refuses.
for (const ok of ['C:\\inetpub\\wwwroot', 'C:\\inetpub\\wwwroot\\', 'd:\\Sites\\api v2']) {
  assert.equal(F.fileIntegrityFolderError(ok), null, ok)
}
const refused = {
  'C:\\': 'whole drive', 'C:': 'whole drive', '\\\\fileserver\\share': 'drive letter', 'inetpub\\wwwroot': 'drive letter',
  '\\\\?\\C:\\inetpub': 'drive letter', 'C:\\inetpub\\*': 'wildcards', 'C:\\inetpub\\..\\Windows': '".."',
  'C:\\inetpub\\x\u0000': 'wildcards', '': 'Name a folder',
}
for (const [p, words] of Object.entries(refused)) {
  const err = F.fileIntegrityFolderError(p)
  assert(err && err.includes(words), `${JSON.stringify(p)} → ${err}`)
}

// Hash text.
const c = (kw) => ({ action: 'modified', kind: 'file', sha256: 'a'.repeat(64), old_sha256: 'b'.repeat(64), hash_state: '', ...kw })
assert.equal(F.hashText(c()), 'bbbbbbbbbbbb… → aaaaaaaaaaaa…')
assert.equal(F.hashText(c({ sha256: '', hash_state: 'too_large' })), 'bbbbbbbbbbbb… → too large to hash')
assert.equal(F.hashText(c({ action: 'deleted', sha256: '' })), 'was bbbbbbbbbbbb…')
assert.equal(F.hashText(c({ action: 'created', old_sha256: '' })), 'aaaaaaaaaaaa…')
assert.equal(F.hashText(c({ action: 'created', kind: 'directory', sha256: '' })), '')
assert.equal(F.hashText(c({ action: 'created', kind: 'unknown', sha256: '', transient: true })), 'gone before hashed')
assert.equal(F.hashText(c({ action: 'deleted', kind: 'unknown', sha256: '', old_sha256: '', transient: true })), '')

// Wiring: the panel is on the server page's Compliance tab, and the policy editor uses the shared folder check.
const page = fs.readFileSync(path.join(src, 'pages/servers/detail/ServerDetailPage.tsx'), 'utf8')
assert.match(page, /<FileChangesPanel server=\{server\} \/>/)
const policies = fs.readFileSync(path.join(src, 'pages/servers/AgentPoliciesPage.tsx'), 'utf8')
assert.match(policies, /file_integrity: \{ \.\.\.s\.file_integrity/)
assert.match(policies, /fileIntegrityFolderError\(p\.path\)/)
const panel = fs.readFileSync(path.join(src, 'pages/servers/detail/tabs/FileChangesPanel.tsx'), 'utf8')
assert.match(panel, /\/servers\/\$\{server\.id\}\/file-events/)

// The IIS preset only adds to the form: never removes lines, services or exclusions, never masks command lines.
{
  const form = {
    platform: 'any', service_watchlist: 'Spooler\nw3svc', event_log_enabled: false,
    event_log_text: 'Security: audit | 4625\nSecurity: information | 1102', event_profile: 0, event_filter_mode: 'add',
    process_execution: { enabled: false, command_line: 'shape', sources: ['sysmon_1'] },
    file_integrity: { enabled: false, iis_sites: false, exclude: ['*.bak'], paths: [{ path: 'D:\\data', recursive: true }] },
    name: 'Web',
  }
  const out = F.applyIISPreset(form)
  assert.equal(out.name, 'Web')
  assert.equal(out.event_profile, 2)
  assert.equal(out.event_log_enabled, true)
  assert.equal(out.event_filter_mode, 'add')
  assert.deepEqual(out.service_watchlist.split('\n'), ['Spooler', 'w3svc', 'WAS'], 'services are added once, ignoring case')
  const lines = out.event_log_text.split('\n')
  assert.equal(lines[0], 'Security: audit | 4625')
  assert.equal(lines.filter((l) => l.toLowerCase() === 'security: information | 1102').length, 1, 'a line already there is not added again')
  assert(lines.length === 2 + F.IIS_EVENT_LINES.length - 1, lines.join(' | '))
  assert.deepEqual(out.process_execution, { enabled: true, command_line: 'shape', sources: ['sysmon_1'] })
  assert.equal(F.applyIISPreset({ ...form, process_execution: { enabled: false, command_line: 'masked' } }).process_execution.command_line, 'masked',
    'the preset never changes the command line setting')
  assert.deepEqual(out.file_integrity, { enabled: true, iis_sites: true, exclude: ['*.bak', '*.log', '*.tmp'],
    paths: [{ path: 'D:\\data', recursive: true }] })
  assert.deepEqual(F.applyIISPreset(out), out, 'applying twice changes nothing')
  assert.equal(F.applyIISPreset({ ...form, platform: 'linux' }).platform, 'windows')
  assert.match(policies, /setS\(applyIISPreset\(s\)\)/)
  assert.match(policies, /aria-label="IIS sites"/)
}

console.log('File integrity UI: folder check matches the appliance, hash text, panel on the Compliance tab, policy editor wiring, IIS preset.')
