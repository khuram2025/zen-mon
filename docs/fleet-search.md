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
- **Not found**: the source was demonstrably collecting for that server and
  holds none.
- **Unavailable**, with the reason, whenever absence cannot be shown: no agent,
  not Windows, agent too old, the source off in the server's policy (execution
  record, Windows events, update and task lists), nothing reported, a list older
  than its limit (software and services 24 h, running processes 1 h, updates and
  tasks 24 h), a list cut at its limit (software, updates, tasks) when the
  indicator is not in it, or the store could not be read. For the execution
  record and Windows events also: the agent is offline (heartbeat silent
  180 s; what it saw since has not arrived), the agent does not send event
  details, event collection reports an error, is late (Collection Coverage's
  rule) or delivered nothing in the search window, the execution record has
  no current source status, a failing source or only one of its two sources
  (Collection Coverage's *Process executions* state), an event ID asked with
  its channel that the server's effective filters do not collect (or collect
  only for some levels or conditions), and no Sysmon or connection-audit
  events collected in the window for addresses and domains.
- A find stays a find: what the appliance already holds is shown as Found
  even when the source can no longer answer (collection turned off since, an
  offline agent, a stale list), with the current reason beside it.

A server's result for an indicator is Found when any source found it, Not found
only when every source answered Not found, otherwise Unavailable (Waiting while
a live check is pending). Nothing is inferred from a source that could not
answer.

## Not searched (pilot limits)

- **NetFlow** is not a source for IP indicators: flows belong to exporters and
  NetFlow's own permission (`netflow.view`), not to servers. Look an address up
  in NetFlow › Forensics separately.
- **Stored file check answers** (hashes and paths an administrator's earlier
  file check returned) are not searched: they are administrator-only, and fleet
  search is `servers.view`. Run a live check with the search instead.

## Never searched

Command-line text (owner decision for the execution record: its filters match
image name, account or SHA-256 only). Event text search therefore skips every
event whose text carries a command line, a script or a task definition. The one
list, shared with the server timeline, is `app.services.event_text_policy`:
- Security 4688/4689 (process creation and exit);
- Security 4697 and System 7045 (service installed);
- Security 4698/4702 (scheduled task created or updated);
- Sysmon 1;
- PowerShell Operational 4103/4104;
- Windows PowerShell 400/403/600/800.

Event ID indicators still find these events by their metadata. Results never
hold event message text. Channel conditions
compare `lower(log_name)`: the appliance stores every channel other than the few
canonical ones (System, Security, ...) in lower case, so an exact comparison with
`Microsoft-Windows-Sysmon/Operational` would match nothing.

## Live check

An administrator may add a live check: an on-demand file check
(`docs/file-check.md`) of the search's full paths (wildcards allowed) and
registry keys on up to 500 servers, matching the search's SHA-256/SHA-1/MD5
indicators in those files. Its answers appear as the *Live check* source.

## Keeping

Searches and their results are kept for the `process_executions` retention days
(14 by default, 1-90) and purged by the file check sweeper. CSV export (one line
per server, indicator and source) is made in the browser from the result.
