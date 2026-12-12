# Process execution record

NemesIIS response plan, Phase 2 part 1. Windows agent 1.17.0 (capability `process_exec_v1`), migrations 226 (ClickHouse) and 227.

The top-N process sample misses a process that starts and exits between samples. The execution record keeps every process start that Windows logged. Sources are Security 4688 (process creation auditing) and Sysmon event 1 when Sysmon is installed. Exits (4689, Sysmon 5) are recorded only when the policy asks for them.

## Turning it on

The record is **off by default**. It is turned on per agent policy under Servers › Agent policies › *Process execution record*. The setting is stored as `cardinality_limits.process_execution`, validated whole by `process_executions.validated_policy`.

| Setting | Default | Notes |
|---|---|---|
| `enabled` | false | |
| `sources` | `security_4688`, `sysmon_1` | at least one |
| `exits` | false | |
| `command_line` | `shape` | `masked` is for administrators only (below) |
| `hash` | true | SHA-256 and Authenticode status of the image |
| `max_events` | 500 | per collection, 50–2000 |
| `max_bytes` | 512 KiB | per batch including its envelope, 64 KiB–2 MiB |

Permissions are the existing ones (owner decision, 12 December 2026):
- Turning the record on or changing it needs `servers.manage`.
- Choosing or changing a `masked` record needs an administrator (`system.admin`). Anyone else gets 403, and the editor shows such a policy read-only.
- Every change is audit-logged as `agent_policy.process_execution` (required). The change is refused when the audit entry cannot be stored.
- `/agents/config` sends `process_execution` only to Windows agents announcing `process_exec_v1`, and only while the record is on. The capability is part of the config ETag. The block is never sent as a limit, because older agents decode limits as integers.

## Command lines

Raw command lines never leave the agent. `safeExecCommandLine` rewrites each line before it is spooled:

- **shape** (the default): the executable name, the known option names, and placeholders (`[ARG]`, `[OPTION]`, `name=[VALUE]`, `name=[REDACTED]`).
- **masked** (administrator opt-in): adds allowlisted switch names and fixed keyword values (Bypass, Hidden, daily, …). Every positional argument (paths, URLs, numbers, text), every unknown option and every secret is still replaced.
- Input the agent cannot parse (over 8 KiB, invalid UTF-8, control characters, an unterminated quote) becomes `<image> [UNPARSEABLE]`. It is never sent raw.
- `absent`: the event carried no command line (the *Include command line in process creation events* policy is off).

The appliance stores a command line only when it matches the agent's grammar: the record's own image name, then tokens the agent can produce (`process_executions.command_line_allowed`). Any other text sent under `shape` or `masked` is dropped, and the record is stored with mode `refused`. Both sides are tested against `scripts/dev/process-exec-contract/vectors.json`; regenerate it with `ZP_WRITE_VECTORS=1 go test -run TestExecCommandLineContract ./internal/collectors`. A Python test also reads the agent's Go allowlists, so the two lists cannot drift.

Command-line text is not searchable. List filters match the image name, the account or SID, and the SHA-256 only. Command-line text is never written to logs, exports or forwarding. A masked line is returned only to administrators; other users see that a detailed line exists.

## Image facts

When `hash` is on, the agent reads the image's SHA-256 and its offline Authenticode status: the embedded signature, else the system catalogs. Revocation and network retrieval are off.

The path comes from an event, so it is checked before anything touches the file system:
- Only a drive-letter path on a local fixed volume.
- Refused: UNC and device paths, `\\?\` / `\\.\` / `\??\`, alternate data streams, `.`/`..`, trailing dots or spaces, and wildcards.
- Every parent folder is opened from the volume root down without following reparse points. A folder that is a reparse point is refused. Each folder is held without `FILE_SHARE_DELETE` until the image is open, so nothing on the path can be swapped while it is walked.
- The image itself must not be a reparse point or a device, and its final path must equal the requested path (8.3 names expanded).
- Hash and signature read only that handle.

The cache is tied to the file's identity: volume serial, file ID, size, last-write and change time, and the USN where the volume keeps a change journal. The identity is checked again after reading, and a file written meanwhile gets `unavailable`. On-demand assessments bypass the cache.

| Hash state | Meaning |
|---|---|
| `ok` | hashed |
| `unavailable` | gone, unreadable or changed while read; shown as "hash unavailable", never blank |
| `not_local` | refused by the path guard |
| `not_a_file` | a folder, device or other non-file |
| `too_large` | over 256 MiB |
| `budget` | the per-collection hash budget is spent; hashed at a later sighting |
| `skipped` | Sysmon supplied the hash |
| `disabled` | hashing is off in the policy |

Signature states are `signed`, `signed_catalog`, `unsigned`, `invalid` (the file changed after signing), `untrusted` (expired, revoked, untrusted root), `error`, or the hash state that prevented the check.

## Delivery

- The record has its own durable queue (`exec-spool.db`, 64 MiB) and upload worker. Its bookmarks are saved atomically with its batches, so a restart resumes where it stopped. A full record queue never blocks metrics or events; it counts as a `spool_full` loss.
- A batch is bounded to the smaller of the policy's `max_bytes` and the agent's payload limit, with the envelope, separators and status block included. If a batch is still over the limit, it is cut back to a record boundary and each bookmark moves back to the last record kept, so a batch is never refused and retried unchanged.
- **Deviation from the plan.** The plan proposed a push subscription. The record instead reads by bookmark every 10 seconds (EvtQuery + EvtSeek). Windows keeps every event in the log, so completeness does not depend on the read rate. A log that wraps between reads is reported as a gap.
- Source health is sent even when no process starts. A status-only batch goes out when a source changes state, and at least every 5 minutes otherwise. It is stored in `agents.process_execution_status` (migrate-227).
- Collection Coverage shows a *Process executions* column for it:

| State | When |
|---|---|
| Off | not turned on in the policy |
| Not supported | an agent older than 1.17.0 |
| Unknown | no status reported yet |
| Late | no status for 15 minutes |
| Error | no configured source answers, or a read error |
| Attention | one source is missing, or the log wrapped before it was read |
| OK | otherwise |

## Storage and reading

- Records are stored in `zenplus.host_process_executions` (ReplacingMergeTree by `event_uid`, daily partitions).
- Retention is the System status category *Process executions*: 14 days by default, adjustable from 1 to 90.
- Process executions never count as host telemetry. An execution-only batch does not hide metrics that have stopped.
- Server › Processes › *Executions* (`GET /servers/{id}/process-executions`) needs `servers.view` and applies the caller's server scope (404 outside it). It offers a list or a tree. Parents are linked by Sysmon process GUID, otherwise by the latest earlier start with the parent PID (PIDs are reused).
- When 4688 names no account (`-`), the SID is shown in its place.
