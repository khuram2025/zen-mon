# Fleet search

NemesIIS response plan, Phase 3. Appliance 1.25.56, migration 230
(`fleet_searches`, `fleet_search_results`). Code: `app.services.fleet_search`,
Servers › Fleet Search (`servers.view`), `POST/GET /api/v1/agent-fleet/searches`.

## What it does

Up to 10 indicators are looked up across up to 2,000 servers in the caller's
scope (all of them, or chosen by server, tag or group), in what the appliance
already keeps, over a window bounded by the `process_executions` retention.
Every search is audit-logged (`fleet_search.run`, refused when the entry cannot
be stored).

| Indicator | Sources |
|---|---|
| File path or name (`*`/`?` allowed in the name) | execution record (image), scheduled tasks (programs), live check (full paths) |
| SHA-256 | execution record, live check |
| SHA-1, MD5 | live check only (matched in the live check's paths) |
| Process name | execution record (image or parent), running processes |
| Account | execution record, scheduled tasks (run-as) |
| Service, Software | services, software inventory |
| Installed update (KB) | installed updates (`docs/patch-inventory.md`) |
| Event ID (`4625`, `Security:4625`), event text | Windows event details |
| IP address | Sysmon 3 and Security 5156 event details |
| Domain, URL (its host) | Sysmon 22 event details |
| Scheduled task | scheduled tasks |
| Registry key | live check only |

## Answers

Each server, indicator and source answers on its own:

- **Found**: hits, first and last seen, one short sample (image path, package,
  service, task path, KB, event channel and ID).
- **Not found**: the source was searchable for that server and holds none.
- **Unavailable**, with the reason: no agent, not Windows, agent too old, the
  source off in the server's policy (execution record, update and task lists),
  nothing reported, a list older than its limit (software and services 24 h,
  running processes 1 h, updates and tasks 24 h), a list cut at its limit
  (software, updates, tasks) when the indicator is not in it, no Sysmon or
  connection-audit events collected in the window, or the store could not be
  read.

A server's result for an indicator is Found when any source found it, Not found
only when every source answered Not found, otherwise Unavailable (Waiting while
a live check is pending). Nothing is inferred from a source that could not
answer.

## Never searched

Command-line text (owner decision for the execution record: its filters match
image name, account or SHA-256 only). Event text search therefore skips process
creation (Security 4688/4689, Sysmon 1) and PowerShell module and script block
events (4103/4104). Results never hold event message text.

## Live check

An administrator may add a live check: an on-demand file check
(`docs/file-check.md`) of the search's full paths (wildcards allowed) and
registry keys on up to 500 servers, matching the search's SHA-256/SHA-1/MD5
indicators in those files. Its answers appear as the *Live check* source.

## Keeping

Searches and their results are kept for the `process_executions` retention days
(14 by default, 1-90) and purged by the file check sweeper. CSV export (one line
per server, indicator and source) is made in the browser from the result.
