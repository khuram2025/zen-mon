// Service states: a Linux oneshot job that ended ("exited") or a unit
// skipped for unmet start conditions ("skipped") is not a stopped service.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'
import { build } from 'esbuild'

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'service-state-'))
try {
  const outfile = path.join(dir, 'state.cjs')
  await build({ entryPoints: ['src/lib/serviceState.ts'], outfile, bundle: true, platform: 'node', format: 'cjs' })
  const { isIdleServiceState, serviceStateLabel, serviceStateHint } = createRequire(import.meta.url)(outfile)

  for (const s of ['exited', 'skipped', 'Exited', ' skipped ']) assert.equal(isIdleServiceState(s), true, s)
  for (const s of ['stopped', 'failed', 'running', 'stop_pending', '', null, undefined]) {
    assert.equal(isIdleServiceState(s), false, String(s))
  }
  assert.equal(serviceStateLabel('exited'), 'Not running (one-time job)')
  assert.equal(serviceStateLabel('skipped'), 'Skipped (condition not met)')
  assert.equal(serviceStateLabel('not_found'), 'Not installed')
  assert.equal(serviceStateLabel('stop_pending'), 'Stop pending')
  assert.equal(serviceStateLabel('Stopped'), 'Stopped')
  assert.equal(serviceStateLabel(''), 'Unknown')
  assert.match(serviceStateHint('skipped'), /start conditions/)
  assert.equal(serviceStateHint('stopped'), undefined)

  // Every page that counts "auto-start stopped" leaves the idle states out.
  for (const file of ['src/pages/servers/detail/ServerHeader.tsx', 'src/pages/servers/detail/tabs/ServicesTab.tsx']) {
    assert.match(fs.readFileSync(file, 'utf8'), /isIdleServiceState/, file)
  }
  console.log('service state: ok')
} finally {
  fs.rmSync(dir, { recursive: true, force: true })
}
