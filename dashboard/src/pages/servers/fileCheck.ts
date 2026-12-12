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
}

export interface FileCheckTarget {
  server_id: string
  server_name: string
  state: ServerState
  reason: string | null
  files: FileAnswer[]
  completed_at: string | null
}

export interface FileCheck {
  id: string
  requested_by: string | null
  paths: string[]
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
  }
}

export interface FileCheckList {
  items: { id: string; requested_by: string | null; paths: string[]; server_count: number; created_at: string; running: boolean }[]
  limits: { paths: number; servers: number; running: number; match_hashes: number; selectors: number; expires_minutes: number; retention_days: number }
}

export const PATH_STATES: PathState[] = ['found', 'not_found', 'could_not_check', 'unavailable', 'pending']
export const PATH_STATE_LABEL: Record<PathState, string> = {
  found: 'Found', not_found: 'Not found', could_not_check: 'Could not check', unavailable: 'Unavailable', pending: 'Waiting',
}
export const PATH_STATE_TONE: Record<PathState, 'danger' | 'success' | 'warning' | 'default' | 'info'> = {
  found: 'danger', not_found: 'success', could_not_check: 'warning', unavailable: 'default', pending: 'info',
}

const DRIVE_PATH = /^[A-Za-z]:\\[^:/*?"<>|\u0000-\u001f]+$/

/** One path per line; blank lines dropped, duplicates (ignoring case) merged. Returns the paths and the
 *  lines that are not exact local paths (the server refuses the same ones; wildcards come in Phase 3). */
export function parsePaths(text: string): { paths: string[]; invalid: string[] } {
  const paths: string[] = []
  const invalid: string[] = []
  for (const raw of text.split(/\r?\n/)) {
    const p = raw.trim()
    if (!p) continue
    const parts = p.slice(3).split('\\')
    const ok = DRIVE_PATH.test(p) && p.length <= 1024 && parts.every((x) => x && x !== '.' && x !== '..' && !/[. ]$/.test(x))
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
  for (const t of check.targets) {
    for (const p of check.paths) {
      const { state, answer: a, reason } = answerFor(t, p)
      lines.push([t.server_name, p, PATH_STATE_LABEL[state], reason || '', a?.kind || '', a?.size ?? '', a?.created || '',
        a?.modified || '', a?.owner || '', a?.checked_at || t.completed_at || '', a?.sha256 || '', a?.sha1 || '', a?.md5 || '',
        a?.signature || '', a?.matched == null ? '' : a.matched ? 'yes' : 'no'].map(csvField).join(','))
    }
  }
  return lines.join('\r\n') + '\r\n'
}
