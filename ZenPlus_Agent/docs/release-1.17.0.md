# ZenPlus Agent 1.17.0

Process execution record and on-demand file check (NemesIIS response plan,
Phase 2; `docs/process-execution-record.md`, `docs/file-check.md`). Windows;
Linux carries the version only.

- `process_exec_v1`: process starts (and optionally exits) from Security
  4688/4689 or Sysmon 1/5, read only while the controller's policy turns the
  record on. Command lines are reduced on the agent before spooling: shape
  (option names only, the default) or masked (administrator opt-in), never
  raw. Image hashes and offline Authenticode are read only through the
  guarded handle (local fixed volume, no reparse point on the path,
  identity-checked cache). The record has its own bounded queue and status
  block.
- `file_check_v1`: up to 10 exact drive-letter paths per command, opened
  through the guarded walk with the cache off; found / not_found /
  could_not_check, kind, size, created/modified, owner, SHA-256, signature,
  SHA-1/MD5 only when asked. Local `file_check.allow`/`deny` in the agent's
  own configuration, which a controller configuration can never change. One
  check runs at a time; it stops at the command's expiry or 10 minutes.
