# On-demand file check

NemesIIS response plan, Phase 2 part 2. Windows agent 1.17.0 (`file_check_v1`),
appliance 1.25.55, migrations 228 (command allowlist) and 229 (`file_checks`,
`file_check_targets`). Code: `app.services.file_checks`, agent
`internal/collectors/file_check.go` and `internal/agent/file_check_command.go`.

## What it answers

An administrator asks up to 500 Windows servers whether up to 10 **local
paths** exist (drive-letter paths only). It never returns file content. For
each server and path:

| State | Meaning |
|---|---|
| Found | The path was read. Kind (file or directory), size (a zero-byte file reports 0), created and modified times, owner, and for a file SHA-256 and offline Authenticode status. |
| Not found | The volume answered that the path, or a folder on it, does not exist (ERROR_FILE_NOT_FOUND / PATH_NOT_FOUND). Only a definite answer. |
| Could not check | The server answered, but access (denied, sharing violation), a limit (256 MiB per file and 1 GiB per check for hashing, the deadline, another check running, this host's allow/deny list, the path guard) or a read failure (I/O error, changed while read) stopped it. A file too large to hash is still Found, without digests. |
| Unavailable | The server did not answer: no agent, not Windows, agent older than 1.17.0 or disabled, offline or disconnected until the check expired (30 minutes). Never "not found". |

Every answered path carries the time it was checked. SHA-1 and MD5 are computed
only when asked for (the request's "also compute" boxes, or an indicator hash
of that length) and only to match indicators: when indicator hashes are given,
each hashed file is marked as matching or not.

## Wildcards and registry keys (agent 1.18.0, `file_check_v2`, migrate-230)

- A path may end in a wildcard name: `*` and `?` in the **last part only**
  (`C:\inetpub\wwwroot\*.aspx`; no wildcard folders, classes or streams).
  The agent opens the folder through the guarded walk and lists it through that
  handle (`FILE_ID_BOTH_DIR_INFO`, never by name), skips reparse points, and
  checks each match like an exact path, at most 100 per pattern (then a
  "limit" entry). The pattern's own answer is Found when any name matched (the
  matches are listed, one CSV line each), Not found when the folder does not
  exist or no name matches.
- Up to 10 **registry keys** under HKLM or HKU, each optionally with one value
  name: exists (Found / Not found), last write time, sub-key and value counts,
  and the named value's type and size. Never value data. The agent's own
  `file_check.registry_allow` / `registry_deny` apply, which a controller
  configuration can never change.
- An agent without `file_check_v2` is sent the exact paths only; its wildcard
  paths and registry keys are Unavailable ("older than 1.18.0"), and a server
  asked nothing it can answer is Unavailable as a whole. Fleet search starts a
  check like this for its live answers (`docs/fleet-search.md`).

## Choosing servers

By server, by server tag (any of up to 20, ignoring case) and by group (any of
up to 20, subgroups included, `device_group_member_closure`), within the
caller's scope. A server named directly that is outside the scope refuses the
whole request. Servers picked by tag or group are all listed, including those
without an agent (unavailable), so coverage counts are complete. At most 500
servers per check and 3 checks running at once.

## Safety

- Administrators only (`system.admin`); every check is audit-logged with
  `required=True` (paths, selection, reason; no results), refused with 503
  when the entry cannot be stored.
- The agent opens paths only through the execution record's guarded walk
  (local fixed volume, every folder opened without following a reparse point
  and held, final path verified) with the hash cache off; directories are
  opened with backup semantics but the backup privilege is never enabled, so
  ACLs apply. The owner name lookup is bounded to 3 s (else the SID).
- `file_check.allow` / `file_check.deny` in the agent's local configuration
  (path prefixes at a folder boundary, deny wins) limit what the appliance may
  ask; a controller configuration can never change them.
- The check runs outside the heartbeat loop, one at a time, until the
  command's expiry.

## Storage and retention

The agent's answer is stored once, normalised and bounded, in
`file_check_targets.files`: `agent_command_results` keeps only a marker
(`{"stored_in": "file_check_targets"}`), and `agent_commands.params` keeps the
paths only while the command is open (afterwards only the check id). The
server command history never shows file check paths.

An answer is accepted only while its check has not expired: the target row is
locked and the deadline read in the same transaction, so a reply that arrives
after expiry is Unavailable even before the sweeper runs, and a late reply
never changes a finished result.

The file check sweeper (`file_checks.sweeper_loop`, every API worker, one pass
at a time by advisory lock) runs every minute: it expires unanswered servers
and drops paths from closed commands. Hourly it deletes checks older than the
`process_executions` retention category (Settings › System status ›
retention; 14 days by default, 1-90) together with their targets and every
`file_check` command and result row of that age.

## UI

Servers › Collection Coverage › File check (`?tab=files`): paths, indicator
hashes, extra digests, reason; servers by tag, group or name. Results show
counts per path and state (click to filter), per-server rows with details, and
a CSV with every field.
