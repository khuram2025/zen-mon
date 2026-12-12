# ZenPlus Agent 1.19.0

File integrity monitoring (NemesIIS response plan, Phase 4;
`docs/file-integrity.md`). Windows; Linux carries the version only.

- `file_integrity_v1`: watches up to 20 folders named by the controller's
  `file_integrity` block (off without it). Each folder must also be inside the
  local `file_check.allow`/`deny` lists and the drive-letter guard, which a
  controller config can never change.
- ReadDirectoryChangesW per folder (overlapped). Every first request is armed
  before the start rescan, so nothing after a start is missed. Overflows
  rescan the folder; failed watches are re-armed with a rescan.
- Created, modified (old and new SHA-256), renamed, deleted and permissions
  changed (owner and DACL digest) records, `file_event` samples. Programs
  carry the embedded Authenticode state and publisher. Never file content.
- The first baseline of a folder is silent. The baseline lives in its own
  queue (`fim-spool.db`) and is committed with the batch that reports its
  change. Hashing has a per-minute budget, and files waiting for it stay
  dirty. The status block `file_integrity` goes out at least every 5 minutes.

## Process execution record

- A process start now carries `publisher`: the signer of a valid embedded
  Authenticode signature (status `signed`), read from the same guarded image
  handle as the hash and signature and cached with them for the same file
  identity. Catalog-signed, unsigned and unchecked images carry none. Process
  execution alert rules compare it with their trusted publishers. Never the
  command line.
