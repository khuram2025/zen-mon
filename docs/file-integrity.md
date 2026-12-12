# File integrity monitoring

NemesIIS response plan, Phase 4. Windows agent 1.19.0 (capability `file_integrity_v1`), migrations 231 (ClickHouse) and 232.

The agent watches folders an agent policy names and reports what changed in them, with the SHA-256 before and after. Typical folders are IIS site folders, `web.config` locations and application binaries. It never sends file content.

## Turning it on

File integrity is **off by default**. A policy manager turns it on per agent policy under Servers › Agent policies › *File integrity*. The setting is stored as `cardinality_limits.file_integrity` and validated whole by `file_integrity.validated_policy`.

| Setting | Default | Notes |
|---|---|---|
| `enabled` | false | needs at least one folder |
| `paths` | none | up to 20 `{path, recursive}`; `recursive` defaults to true |
| `exclude` | none | up to 50 names or relative paths with `*` and `?` (`*.log`, `App_Data\cache`), ignoring case |
| `max_files` | 20,000 | items per folder, 100–100,000 |
| `hash_bytes_per_minute` | 256 MiB | 1 MiB–2 GiB |
| `max_file_bytes` | 64 MiB | 64 KiB–1 GiB; a larger file is compared by size, time and file ID only |

A folder must be an exact local drive-letter folder, such as `C:\inetpub\wwwroot`. The appliance, the policy editor and the agent all refuse a whole drive, UNC, device (`\\?\`) and relative paths, wildcards, and `.`/`..` parts. On the server, the agent also keeps every folder inside its local `file_check.allow`/`deny` lists (`docs/file-check.md`). A controller config can never change those lists, so an appliance cannot make an agent watch a folder its administrator did not allow. Such a folder is reported as refused.

Permissions are the existing ones:
- A policy change needs `servers.manage`.
- Every change of the block is audit-logged as `agent_policy.file_integrity` (required). The change is refused when the audit entry cannot be stored.
- `/agents/config` sends `file_integrity` only to Windows agents announcing `file_integrity_v1`, and only while it is on. The capability is part of the config ETag. The block never travels as a limit, because older agents decode limits as integers.

## What the agent does

- **Watching.** Each folder has its own ReadDirectoryChangesW request (overlapped, 64 KiB buffer). The folder is opened through the guarded handle first, and the watch handle must be the same folder (volume and file ID). `Watch` returns only once every first request is armed. From then on Windows records every change to the folder, also between two requests, so nothing after a start or a policy change is missed. A buffer overflow asks for a rescan of the folder. A watch that fails (the folder was removed, the volume went away) closes its handle and is armed again once the folder can be opened, with a rescan. A folder that cannot be watched is rescanned every 5 minutes.
- **Comparing.** Every 15 seconds the agent compares each changed path with its baseline. A start, a policy change or an overflow compares the whole folder. Files are hashed (SHA-256) through the guarded handle. The file's identity is checked before and after reading, so a file swapped while it is read is not hashed. A per-minute byte budget bounds hashing. A file it cannot hash yet stays waiting and is hashed later, never skipped (Collection Coverage counts these as "not hashed yet").
- **Baseline.** The first scan of a folder (or the first one after its settings changed) is recorded silently. Only changes after it are reported. The baseline lives in the agent's file integrity queue (`fim-spool.db`). It is written in the same transaction as the batch that reports its change, so each change is reported once across restarts. A full queue refuses both, and the change is found again later. Turning file integrity off clears the baseline, so turning it on again records a new one instead of reporting what changed meanwhile.
- **Changes reported** (`file_event` samples, at most 1,000 per batch):
  - `created`
  - `modified`: old and new SHA-256 and size.
  - `renamed`: old path. A rename is paired by file ID, size and modification time; a folder rename is one record, not one per file inside it.
  - `deleted`: the last known SHA-256.
  - `permissions_changed`: owner SID before and after; the access list changed.
  - Files with program extensions (`exe`, `dll`, `sys`, …) carry the embedded Authenticode state and the signer's publisher name. Catalog signatures are not looked up.
  - **Transient**: a path the folder's notifications said was added (and not renamed away), which is gone when it is compared, existed only briefly. It is reported as a `created` + `deleted` pair marked `transient`. The pair has kind `unknown`, because the notification does not say file or folder, and no hash (`hash_state` `not_found`: gone before it was hashed). Exclusions, the folder's silent first baseline and the batch limit apply as for any change. A pair that does not fit in the batch, or whose batch the queue refuses, is reported in the next cycle.
- **Status.** The `file_integrity` block (every folder's state: `ok`, `baselining`, `limit`, `refused`, `error`; items watched; changes waiting; files not hashed yet; overflows) goes with each batch and at least every 5 minutes while on. It is stored in `agents.file_integrity_status`.

### Limitations

A cycle compares each changed path's final state with the baseline, every 15 seconds:
- A file created and deleted within one cycle is a transient pair without a hash: its content is not known. A notification lost in a buffer overflow, or a path renamed away before it is compared, leaves no transient record; a transient path seen while the agent restarts or while its folder records its first baseline is not reported.
- Several modifications within one cycle are one `modified` record: the baseline's hash, then the last.
- A file renamed and modified within one cycle is a deletion plus a creation, because a rename needs the same file ID, size and modification time.

Programs started from such a file are still in the execution record (`docs/process-execution-record.md`) when it is on. Changes on network shares are not watched.

## Appliance

- Results ingest stores `file_event` samples in `host_file_events` (`file_integrity.normalize`). Each sample must have a 64-hex event ID, a known action, a drive-letter path and SHA-256 values in hex. Unknown kinds, owners that are not SIDs and unknown signature states are not stored. File events do not count as host telemetry (they have their own queue on the agent).
- Servers › a server › Compliance › *File changes* (`GET /servers/{id}/file-events`, `servers.view`, the caller's scope, 404 outside it) lists the changes of the last day, week or 14 days. It filters by action, part of a path (old paths included) or a SHA-256 (old hashes included), and shows the agent's folder status.
- Servers › Collection Coverage has a *File integrity* module:
  - **Off** or **Unsupported**: file integrity is not on in the policy, or the agent is older than 1.19.0.
  - **Unknown**: before the first status, or while a folder of the policy is not reported yet.
  - **Late**: no status for 15 minutes.
  - **Error**: a folder was refused or failed.
  - **Attention**: a folder is at its file limit, files are not hashed yet, or more than 1,000 changes are waiting.
  - **OK**: otherwise, also while a folder records its first baseline.
- Retention: category *File changes* (`file_events`), 14 days by default, 1–90, changed on Settings › System status. The table's own TTL is the 14-day default, and the storage watchdog purges the category under disk pressure after flows and process executions.

## IIS sites and the IIS preset

**IIS sites** (`file_integrity.iis_sites`, off by default). The agent also watches:
- the folder of every site in IIS's own configuration;
- the configuration folder `%windir%\System32\inetsrv\config`, without subfolders. Application pools, sites, handlers and authentication live in `applicationHost.config` there.

Sites added in IIS are picked up within 5 minutes.

How the agent reads `applicationHost.config`:
- It opens the file through the guarded handle (local fixed volume, no link or junction on the path) and reads at most 8 MiB. A larger file, or one that is not well-formed XML, is an IIS error and adds no folder. The policy's own folders keep working.
- It uses only the `physicalPath` of virtual directories. Only the system path variables `%SystemDrive%`, `%SystemRoot%`, `%windir%`, `%ProgramFiles%`, `%ProgramFiles(x86)%`, `%ProgramW6432%` and `%ProgramData%` are expanded.
- A path with any other variable, or one that is not a local drive-letter folder, is counted as skipped and never reported, because its value could be anything.

Which folders it adds:
- Each folder passes the same checks as a policy folder, including the host's local file check allow and deny lists.
- A folder inside a watched folder adds nothing.
- All folders count towards the 20. The configuration folder comes first, then the sites. Sites beyond the limit, or beyond 100 site folders, are counted, not listed.

The agent reports its IIS state (`ok`, `not_installed`, `error`), the number of site folders and the skipped counts by reason:
- folders read from IIS carry `source: "iis"`;
- Collection Coverage shows an IIS error as an Error, and IIS not installed or skipped sites as Attention;
- the server's *File changes* panel marks IIS folders.

**The IIS preset** (Agent policies › a policy › *Apply IIS preset*). It fills the policy form; nothing changes until the policy is saved, with the usual permission and audit checks. It only adds, and turns nothing off:
- the IIS web server event role;
- the low-volume security event templates: 1102, 7045, 4697, 4698, 4720. Collection Coverage names a missing audit policy;
- W3SVC and WAS in the service watchlist;
- the process execution record, with command lines at their shape;
- file integrity with IIS sites on and `*.log`, `*.tmp` left out.

Outbound connections are visible only through Sysmon (network events are a fleet search source); the preset collects none itself.

The alert rules that go with it are on Alert rules › Recommended, off until accepted:
- *Web page or script added or changed*;
- *Web server configuration changed*;
- *Program added or changed in a watched folder*;
- *Program started by the IIS worker process*;
- *Program started from a temporary or web folder*.

## Alert rules on file changes

Server rule *File changed in a watched folder* (metric `host_file_change`, migrate-234, `app.services.file_change_alerts`). A rule matches changes the agents already report, and never makes an agent watch more folders. It has the same lifecycle as Windows event rules (`docs/windows-event-alerts.md`).

- **What it matches** (`alert_rules.file_match`): the kinds of change (added, changed, renamed, deleted, permissions changed; at least one), and optionally:
  - a folder (a drive-letter path; the change must be in it or below),
  - up to 30 extensions,
  - up to 20 exact file names,
  - up to 20 trusted publishers.

  Comparisons ignore case. A rename matches on its new or its old path. A transient pair (created and deleted before it was compared) matches like any change.
- **Trusted publishers**: a file whose embedded signature is valid (`signed`) and whose signer is one of them never matches, so updates of signed programs from named vendors stay quiet. A catalog signature, an untrusted or invalid signature, a missing publisher name or an unhashed file never counts as trusted.
- **Ingest** records matches in `server_file_matches`: at most 10 rows per rule, kind of change and batch, with the rest counted. Matching never fails ingest; a batch replay adds nothing.
- **The host evaluator** applies scope (server, tag, group), exclusions and maintenance. A change on a server in a maintenance window stays in the file change record, but its match is `not_judged` and nothing pages. A match first seen more than an hour after it arrived is `stale` and raises nothing. Otherwise there is one event alert per rule, server and kind of change (`metadata.file_change`; dedupe `rule:<id>:file:<action>`). Repeats are counted on the open alert and page again only after the rule's cooldown. A file change never recovers: `alert_expiry` closes the alert silently after the event-alert window without a new change. Matches are kept 7 days.
- **Recommended rules** (Alert rules › Recommended, off until accepted):
  - *Program added or changed in a watched folder*: exe, dll, sys, msi, PowerShell, batch, VBScript and similar; programs with a valid Microsoft signature are left out.
  - *Web page or script added or changed*: aspx, ashx, asmx, asp, cshtml, php, jsp and similar; critical, P2.
  - *Web server configuration changed*: web.config, applicationHost.config, administration.config, redirection.config.
  - *File permissions changed in a watched folder*.
- A file change rule is a rule of its own: it never combines with other conditions.

Not in this phase: file changes in fleet search.
