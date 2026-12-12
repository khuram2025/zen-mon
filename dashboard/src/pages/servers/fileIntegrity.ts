/** File integrity monitoring helpers (docs/file-integrity.md): the policy editor's folder check, which mirrors the
 *  appliance's (app.services.file_integrity._folder_ok) and the agent's drive-letter guard, and the hash text of a
 *  change. */

export type FileChange = {
  event_uid: string
  event_time: string
  received_at: string
  action: 'created' | 'modified' | 'renamed' | 'deleted' | 'permissions_changed'
  /** unknown: a transient path, gone before the agent could compare it */
  kind: 'file' | 'directory' | 'unknown'
  root: string
  path: string
  old_path: string
  sha256: string
  old_sha256: string
  size: number
  old_size: number
  hash_state: string
  modified_at: string | null
  owner: string
  old_owner: string
  signature: string
  publisher: string
  /** Created and deleted before it could be compared (a created + deleted pair, no hash). */
  transient: boolean
}

/** Why a folder cannot be watched (the appliance refuses the same), or null. */
export function fileIntegrityFolderError(path: string): string | null {
  const p = path.trim().replace(/\\+$/, '')
  if (!p) return 'Name a folder'
  if (/^[A-Za-z]:$/.test(p)) return 'A folder, not a whole drive'
  if (!/^[A-Za-z]:\\/.test(p)) return 'Start with a drive letter, such as C:\\inetpub\\wwwroot'
  if (/[:/*?"<>|]/.test(p.slice(2)) || /[\x00-\x1f\x7f]/.test(p)) return 'No wildcards or : / * ? " < > |'
  if (p.slice(3).split('\\').some((part) => part === '' || part === '.' || part === '..' || /[. ]$/.test(part)))
    return 'No empty, "." or ".." parts'
  return null
}

/** The hash cell: what the file held before and after, or why it is not known. */
export function hashText(c: FileChange): string {
  const short = (h: string) => `${h.slice(0, 12)}…`
  const why: Record<string, string> = { too_large: 'too large to hash', unreadable: 'could not be read',
    not_hashed: 'not hashed yet', changed: 'changed while hashed', not_found: 'gone before hashed' }
  if (c.transient) return c.action === 'created' ? 'gone before hashed' : ''
  const now = c.sha256 ? short(c.sha256) : c.kind === 'directory' || c.action === 'deleted' ? '' : why[c.hash_state] || 'hash unavailable'
  if (c.action === 'modified') return `${c.old_sha256 ? short(c.old_sha256) : 'unknown'} → ${now}`
  if (c.action === 'deleted') return c.old_sha256 ? `was ${short(c.old_sha256)}` : ''
  return now
}
