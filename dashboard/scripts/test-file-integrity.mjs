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
  stdin: { contents: `export * from './src/pages/servers/fileIntegrity'`, resolveDir: process.cwd(), loader: 'ts' },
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

console.log('File integrity UI: folder check matches the appliance, hash text, panel on the Compliance tab, policy editor wiring.')
