// Servers > All Servers > "Download agent" in a browser (jsdom): Windows keeps its two packages; the Linux
// tab shows the one-line install from this appliance (controller address only, no token), the optional
// private-CA form of it, the package link, and a plain notice while the appliance has no Linux package.
import assert from 'node:assert/strict'
import { build } from 'esbuild'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { mkdir, mkdtemp, writeFile, rm } from 'node:fs/promises'
import { JSDOM } from 'jsdom'
import React, { act } from 'react'

const dom = new JSDOM('<div id="root"></div>', { url: 'https://zenplus.example.com/servers/inventory', pretendToBeVisual: true })
for (const name of ['window', 'document', 'HTMLElement', 'HTMLInputElement', 'DocumentFragment', 'Node', 'NodeFilter', 'CustomEvent', 'MutationObserver', 'Element', 'Event', 'KeyboardEvent', 'MouseEvent', 'PointerEvent', 'FocusEvent']) globalThis[name] = dom.window[name]
Object.assign(globalThis, {
  getComputedStyle: dom.window.getComputedStyle.bind(dom.window),
  requestAnimationFrame: dom.window.requestAnimationFrame.bind(dom.window),
  cancelAnimationFrame: dom.window.cancelAnimationFrame.bind(dom.window),
  IS_REACT_ACT_ENVIRONMENT: true,
})
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator })
dom.window.HTMLElement.prototype.scrollIntoView = () => {}
dom.window.HTMLElement.prototype.hasPointerCapture = () => false
dom.window.HTMLElement.prototype.releasePointerCapture = () => {}
globalThis.ResizeObserver = dom.window.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
const { createRoot } = await import('react-dom/client')
const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')

let packages = []
globalThis.__agentFixture = {
  get: async (url) => {
    if (url === '/agent-fleet/packages') return { data: { items: packages } }
    throw new Error(`unexpected GET ${url}`)
  },
}
const plugins = [{ name: 'fixtures', setup(b) {
  b.onResolve({ filter: /^(react(?:\/.*)?|react-dom(?:\/.*)?|@tanstack\/react-query)$/ }, (arg) => ({ path: import.meta.resolve(arg.path), external: true }))
  b.onResolve({ filter: /^@\/lib\/api$/ }, () => ({ path: 'api', namespace: 'fixture' }))
  b.onResolve({ filter: /^@\/components\/ui\/Toast$/ }, () => ({ path: 'toast', namespace: 'fixture' }))
  b.onLoad({ filter: /.*/, namespace: 'fixture' }, (arg) => ({
    contents: arg.path === 'api'
      ? 'export const api=globalThis.__agentFixture;export function setApiToken(){};export function getApiToken(){return null}'
      : 'export const toast={success(){},error(){}};export function Toaster(){return null}',
    loader: 'js',
  }))
  b.onResolve({ filter: /^@\// }, (arg) => b.resolve(`./${arg.path.slice(2)}`, { resolveDir: path.resolve('src'), kind: arg.kind }))
} }]
const cache = path.resolve('node_modules/.cache')
await mkdir(cache, { recursive: true })
const temporary = await mkdtemp(path.join(cache, 'download-agent-dialog-'))
const out = await build({
  stdin: { contents: "export { DownloadAgentDialog, linuxInstallCommand } from '@/components/servers/DownloadAgentDialog'", resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, write: false, format: 'esm', platform: 'browser', jsx: 'automatic', logLevel: 'silent', plugins,
  loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty', '.woff2': 'empty' },
  define: { 'process.env.NODE_ENV': '"production"' },
})
const file = path.join(temporary, 'ui.mjs')
await writeFile(file, out.outputFiles[0].text)
const { DownloadAgentDialog, linuxInstallCommand } = await import(pathToFileURL(file).href)

// The command itself: controller address only; a CA path is quoted and used by curl and the agent.
assert.equal(
  linuxInstallCommand('https://zenplus.example.com/'),
  "curl -fsSL 'https://zenplus.example.com/api/v1/agents/install.sh' | sudo env ZENPLUS_CONTROLLER_URL='https://zenplus.example.com' bash",
)
const withCa = linuxInstallCommand('https://10.0.0.5', "/root/it's ca.pem")
assert.ok(withCa.startsWith(`curl -fsSL --cacert '/root/it'"'"'s ca.pem' 'https://10.0.0.5/api/v1/agents/install.sh'`), withCa)
assert.ok(withCa.endsWith(`ZENPLUS_CONTROLLER_CA_FILE='/root/it'"'"'s ca.pem' bash`), withCa)
assert.ok(!/TOKEN/.test(linuxInstallCommand('https://a')), 'no enrollment token in the command')

const root = createRoot(document.getElementById('root'))
let client
async function mount() {
  await act(async () => root.render(null))
  client?.clear()
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  await act(async () => root.render(React.createElement(QueryClientProvider, { client },
    React.createElement(DownloadAgentDialog, { open: true, onOpenChange: () => {} }))))
  await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
}
const text = () => document.body.textContent
const tab = (name) => [...document.querySelectorAll('[role="tab"]')].find((el) => el.textContent.trim() === name)
async function choose(name) {
  const el = tab(name)
  assert.ok(el, `${name} tab exists`)
  await act(async () => {
    el.dispatchEvent(new dom.window.MouseEvent('mousedown', { bubbles: true, button: 0 }))
  })
}

try {
  packages = [
    { platform: 'windows', version: '1.14.4', flavor: 'core', is_latest: true },
    { platform: 'windows', version: '1.14.4', flavor: 'full', is_latest: true },
    { platform: 'linux', version: '1.14.4', flavor: 'full', is_latest: true },
  ]
  await mount()
  assert.equal(tab('Windows').getAttribute('aria-selected'), 'true', 'Windows stays the default')
  assert.ok(text().includes('Server monitoring + APM'), 'Windows packages unchanged')

  await choose('Linux')
  assert.equal(tab('Linux').getAttribute('aria-selected'), 'true')
  const code = document.getElementById('linux-agent-command')
  assert.ok(code, 'install command shown')
  assert.equal(code.textContent, linuxInstallCommand('https://zenplus.example.com'))
  assert.ok(text().includes('v1.14.4'))
  assert.ok(text().includes('Pending'), 'explains the authorization step')
  assert.ok(text().includes('stable ring updates automatically'))
  assert.ok(text().includes('Choose pinned'))
  const link = [...document.querySelectorAll('a')].find((a) => a.textContent.includes('.tar.gz'))
  assert.equal(link.getAttribute('href'), '/api/v1/agents/packages/linux/latest')

  const ca = document.getElementById('linux-agent-private-ca')
  await act(async () => { ca.click() })
  const codeWithCa = document.getElementById('linux-agent-command').textContent
  assert.equal(codeWithCa, linuxInstallCommand('https://zenplus.example.com', '/root/zenplus-ca.pem'))

  // No Linux package yet (appliance not updated): say so, offer no command.
  packages = packages.filter((p) => p.platform !== 'linux')
  await mount()
  await choose('Linux')
  assert.equal(document.getElementById('linux-agent-command'), null)
  assert.ok(text().includes('no Linux agent package yet'))
  console.log('download agent dialog: ok')
} finally {
  await act(async () => root.render(null))
  client?.clear(); dom.window.close(); await rm(temporary, { recursive: true, force: true })
}
