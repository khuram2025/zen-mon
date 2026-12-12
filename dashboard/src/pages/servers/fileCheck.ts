/** On-demand file check (docs/file-check.md): types, path and hash parsing and CSV for FileCheckPanel. */

import { csvField } from './collectionCoverage'

/** Per path: the agent's answer, or the server's own state when it did not answer. */
export type PathState = 'pending' | 'found' | 'not_found' | 'could_not_check' | 'unavailable'
export type ServerState = 'pending' | 'answered' | 'could_not_check' | 'unavailable'

export interface FileAnswer {
  path: string
  state: 'found' | 'not_found' | 'could_not_check'
  reason: string | null
  kind: 'file' | 'directory' | null
  size: number | null
  created: string | null
  modified: string | null
  owner: string | null
  checked_at: string | null
  sha256: string | null
  sha1: string | null
  md5: string | null
  signature: string | null
  matched: boolean | null
  /** A wildcard path's matches (agent 1.18.0+, at most 100), each a file answer. */
  matches?: FileAnswer[]
}

/** A registry key check (agent 1.18.0+): never value data. */
export interface RegistryAnswer {
  key: string
  value: string | null
  state: 'found' | 'not_found' | 'could_not_check' | 'unavailable'
  reason: string | null
  last_write: string | null
  subkeys: number | null
  values: number | null
  value_type: string | null
  value_size: number | null
  checked_at: string | null
}

export interface FileCheckTarget {
  server_id: string
  server_name: string
  state: ServerState
  reason: string | null
  files: FileAnswer[]
  registry?: RegistryAnswer[]
  completed_at: string | null
}

export interface FileCheck {
  id: string
  requested_by: string | null
  paths: string[]
  registry?: { key: string; value?: string }[]
  hash_algorithms: string[]
  match_hashes: string[]
  selection: { servers?: number; tags?: string[]; group_ids?: string[] }
  reason: string | null
  server_count: number
  created_at: string
  expires_at: string
  targets: FileCheckTarget[]
  summary: {
    servers: Record<ServerState, number>
    paths: ({ path: string; matched: number } & Record<PathState, number>)[]
    registry?: ({ key: string; value: string | null } & Record<PathState, number>)[]
  }
}

export interface FileCheckList {
  items: { id: string; requested_by: string | null; paths: string[]; registry?: string[]; server_count: number; created_at: string; running: boolean }[]
  limits: { paths: number; servers: number; running: number; match_hashes: number; selectors: number; expires_minutes: number; retention_days: number; registry?: number; matches?: number }
}

export const PATH_STATES: PathState[] = ['found', 'not_found', 'could_not_check', 'unavailable', 'pending']
export const PATH_STATE_LABEL: Record<PathState, string> = {
  found: 'Found', not_found: 'Not found', could_not_check: 'Could not check', unavailable: 'Unavailable', pending: 'Waiting',
}
export const PATH_STATE_TONE: Record<PathState, 'danger' | 'success' | 'warning' | 'default' | 'info'> = {
  found: 'danger', not_found: 'success', could_not_check: 'warning', unavailable: 'default', pending: 'info',
}

const DRIVE_PATH = /^[A-Za-z]:\\[^:/*?"<>|\u0000-\u001f]+$/

/** True when the last part of a path holds * or ? (agent 1.18.0+). */
export function isPattern(path: string): boolean {
  return /[*?]/.test(path.split('\\').pop() || '')
}

/** One path per line; blank lines dropped, duplicates (ignoring case) merged. Returns the paths and the
 *  lines the server would refuse: * and ? only in the last part (agent 1.18.0+), no streams or relative parts. */
export function parsePaths(text: string): { paths: string[]; invalid: string[] } {
  const paths: string[] = []
  const invalid: string[] = []
  for (const raw of text.split(/\r?\n/)) {
    const p = raw.trim()
    if (!p) continue
    const parts = p.slice(3).split('\\')
    const head = parts.slice(0, -1)
    const last = parts[parts.length - 1] || ''
    const ok = DRIVE_PATH.test(p.replace(/[*?]/g, 'x')) && p.length <= 1024
      && head.every((x) => x && x !== '.' && x !== '..' && !/[. ]$/.test(x) && !/[*?]/.test(x))
      && !!last && !['.', '..'].includes(last.replace(/[*?]/g, '')) && !/[[\]]/.test(last) && !last.endsWith(' ')
      && (isPattern(p) || !last.endsWith('.'))
    if (!ok) invalid.push(p)
    else if (!paths.some((q) => q.toLowerCase() === p.toLowerCase())) paths.push(p)
  }
  return { paths, invalid }
}

/** Indicator hashes, whitespace or comma separated: SHA-256 (64), SHA-1 (40) or MD5 (32) hex. */
export function parseHashes(text: string): { hashes: string[]; invalid: string[] } {
  const hashes: string[] = []
  const invalid: string[] = []
  for (const raw of text.split(/[\s,;]+/)) {
    const h = raw.trim().toLowerCase()
    if (!h) continue
    if (![32, 40, 64].includes(h.length) || !/^[0-9a-f]+$/.test(h)) invalid.push(raw.trim())
    else if (!hashes.includes(h)) hashes.push(h)
  }
  return { hashes, invalid }
}

const REG_KEY = /^(HKLM|HKU|HKEY_LOCAL_MACHINE|HKEY_USERS)\\[^*?\u0000-\u001f]+$/i

/** Registry checks, one per line: "HKLM\\SOFTWARE\\Vendor" or "HKLM\\...\\Run | ValueName". */
export function parseRegistry(text: string): { items: { key: string; value?: string }[]; invalid: string[] } {
  const items: { key: string; value?: string }[] = []
  const invalid: string[] = []
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim()
    if (!line) continue
    const [k, ...rest] = line.split('|')
    const key = k.trim().replace(/\\+$/, '')
    const value = rest.join('|').trim()
    if (!REG_KEY.test(key) || key.includes('\\\\') || key.length > 512 || value.length > 256) invalid.push(line)
    else if (!items.some((x) => x.key.toLowerCase() === key.toLowerCase() && (x.value || '') === value)) items.push(value ? { key, value } : { key })
  }
  return { items, invalid }
}

export function registryLabel(r: { key: string; value?: string | null }): string {
  return r.value ? `${r.key} [${r.value}]` : r.key
}

/** What one server says about one registry item. */
export function registryAnswerFor(t: FileCheckTarget, item: { key: string; value?: string | null }): { state: PathState; answer: RegistryAnswer | null; reason: string | null } {
  if (t.state === 'answered') {
    const a = (t.registry || []).find((r) => r.key === item.key && (r.value || '') === (item.value || '')) || null
    return { state: a?.state || 'could_not_check', answer: a, reason: a ? a.reason : 'not answered by the agent' }
  }
  return { state: t.state, answer: null, reason: t.reason }
}

/** What one server says about one path: its answer, or its whole-server state when it did not answer. */
export function answerFor(t: FileCheckTarget, path: string): { state: PathState; answer: FileAnswer | null; reason: string | null } {
  if (t.state === 'answered') {
    const a = t.files.find((f) => f.path === path) || null
    return { state: a?.state || 'could_not_check', answer: a, reason: a ? a.reason : 'not answered by the agent' }
  }
  return { state: t.state, answer: null, reason: t.reason }
}

/** One CSV line per server and path. SHA-1 and MD5 are for matching indicators only. */
export function fileCheckCsv(check: FileCheck): string {
  const header = ['Server', 'Path', 'State', 'Reason', 'Kind', 'Size (bytes)', 'Created', 'Modified', 'Owner', 'Checked at',
    'SHA-256', 'SHA-1 (matching only)', 'MD5 (matching only)', 'Signature', 'Matches an indicator']
  const lines = [header.map(csvField).join(',')]
  const line = (server: string, path: string, state: string, reason: string, a: FileAnswer | null, at: string) =>
    lines.push([server, path, state, reason, a?.kind || '', a?.size ?? '', a?.created || '', a?.modified || '', a?.owner || '',
      a?.checked_at || at, a?.sha256 || '', a?.sha1 || '', a?.md5 || '', a?.signature || '',
      a?.matched == null ? '' : a.matched ? 'yes' : 'no'].map(csvField).join(','))
  for (const t of check.targets) {
    for (const p of check.paths) {
      const { state, answer: a, reason } = answerFor(t, p)
      line(t.server_name, p, PATH_STATE_LABEL[state], reason || '', a, t.completed_at || '')
      // A wildcard path: one more line per matching file.
      for (const m of a?.matches || []) line(t.server_name, m.path, PATH_STATE_LABEL[m.state], m.reason || `matches ${p}`, m, t.completed_at || '')
    }
    for (const r of check.registry || []) {
      const { state, answer: a, reason } = registryAnswerFor(t, r)
      const facts = a && a.state === 'found' ? [a.last_write && `last write ${a.last_write}`,
        a.subkeys != null && `${a.subkeys} subkeys`, a.values != null && `${a.values} values`,
        a.value_type && `value ${a.value_type}, ${a.value_size ?? '?'} bytes`].filter(Boolean).join('; ') : ''
      lines.push([t.server_name, registryLabel(r), PATH_STATE_LABEL[state], [reason, facts].filter(Boolean).join('; '),
        'registry', '', '', a?.last_write || '', '', a?.checked_at || t.completed_at || '', '', '', '', '', ''].map(csvField).join(','))
    }
  }
  return lines.join('\r\n') + '\r\n'
}
