import assert from 'node:assert/strict'
import fs from 'node:fs'
import { transformWithEsbuild } from 'vite'

const source = fs.readFileSync('src/components/dashboardEntry.ts', 'utf8')
const { code } = await transformWithEsbuild(source, 'dashboardEntry.ts', { loader: 'ts', format: 'esm' })
const mod = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'))
const old = '<script type="module" crossorigin src="/assets/index-old_123.js"></script>'
const next = '<script src="/assets/index-new-456.js" type="module"></script>'
const loaded = mod.dashboardEntry(old)
assert.equal(loaded, '/assets/index-old_123.js')
assert.equal(mod.dashboardEntry(next), '/assets/index-new-456.js')
assert.equal(mod.dashboardEntry('<script type="module" src="/src/main.tsx">'), null)
assert.equal(mod.dashboardEntry('<script src="/assets/index-old_123.js">'), null)
assert.equal(mod.dashboardEntry('<script type="module" src="https://example.org/assets/index-test.js">'), null)
assert.equal(mod.dashboardEntry('<html>Maintenance</html>'), null)
const built = fs.readFileSync('dist/index.html', 'utf8')
const live = mod.dashboardEntry(built)
assert.ok(live && fs.existsSync('dist' + live), 'Vite output must contain an identifiable entry')
const controller = new AbortController()
const check = async (html, status = 200, type = 'text/html') => {
  globalThis.fetch = async (path, options) => {
    assert.equal(path, '/index.html')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.redirect, 'error')
    assert.equal(options.signal, controller.signal)
    return new Response(html, { status, headers: { 'content-type': type } })
  }
  return mod.latestDashboardEntry(controller.signal)
}
const original = globalThis.fetch
try {
  assert.equal(await check(old), loaded)
  assert.notEqual(await check(next), loaded)
  assert.equal(await check(built), live)
  await assert.rejects(check(next, 503), /unavailable/)
  await assert.rejects(check(next, 200, 'text/plain'), /unavailable/)
  await assert.rejects(check(''), /unavailable/)
} finally {
  globalThis.fetch = original
}
console.log('Dashboard release detection passed')
