# Collection coverage

NemesIIS response plan, Phase 1 part 2. A compromised server had a working,
online agent and still no usable evidence: event collection had failed for
days, a channel the policy named did not exist, and nothing said so in one
place. **Servers › Collection Coverage** (`/collection-coverage`, permission
`servers.view`) answers, for every agent server, whether each part of its data
is arriving.

Code: `server/app/services/collection_coverage.py` (heartbeat block, losses,
the page), `agent_collection.py` (Phase 0 collector judging,
`docs/agent-collection-health.md`), `ZenPlus_Agent/internal/collectors/status.go`
and `hostchecks*.go`, `ZenPlus_Agent/internal/agent/collection_status.go`.
Schema: `migrate-223`. API: `GET /agent-fleet/coverage`.

## The page

One row per server with a (not revoked) agent, the user's visibility scope
applied; one column per module; one state per cell. Rows with a problem come
first. Counts at the top, filters by module, state and platform, and CSV
export of the rows shown (formula-like values are neutralised). Select a server
for every cell's detail, its Windows event prerequisites and its time source.

| State | Meaning |
|---|---|
| OK | Delivering, applied, in sync |
| Attention | Works, but something needs a look (outdated agent, missing prerequisite, data lost in 24 hours, clock not synchronized, a missing event channel) |
| Late | Expected and not arriving (heartbeat silent, collector past its horizon, policy revision not fetched) |
| Error | The agent reports an error (collection, policy apply), enrolment stalled, clock offset over 120 s |
| Off in policy | Turned off in the agent policy |
| Not supported | This agent version cannot report it (1.15.0+ reports prerequisites and data loss) |
| Never received | Enabled, nothing has arrived yet |
| Unknown | Cannot be established; **never shown as OK** |
| — | Does not apply to the platform |

A row is *fully covered* only when no cell is Error, Late, Attention or
Unknown.

| Module | Source |
|---|---|
| Heartbeat | `agents.last_heartbeat_at` (late after 180 s) |
| Enrolment | Phase 0 enrolment stalled; awaiting authorization is Attention |
| Agent version | Newest stable package of the platform (Phase 0) |
| Policy applied | `config_apply_error`; else the policy revision the agent last fetched (`agents.config_fetched_policy_id/_at`, written by `GET /agents/config`, a 304 counts) against the effective policy (the agent's policy, else the platform baseline). A change has 15 minutes to be fetched before it is Late. Unknown until the agent fetches once after the upgrade |
| Performance metrics, Processes, Windows events, Services, Software inventory | Phase 0 `agent_collector_state`, refined by the agent's own status: an error the agent reports for a collector makes it Error even before a batch arrives; event channels that do not exist make Windows events Attention |
| Updates and tasks | `server_update_status` (Windows agents 1.18.0+, `docs/patch-inventory.md`): Off unless the policy turns installed updates or scheduled tasks on; Not supported before 1.18.0; Unknown before a first list; Late when a list turned on is older than 24 hours; Attention when a list was cut at 2,000 entries |
| Clock offset | `agents.clock_skew_s/_at` (Unknown until measured, Error beyond 120 s); a time source that is not synchronized is Attention |
| Event prerequisites | Windows agents 1.15.0+. A missing prerequisite that the agent's effective event filters need is Error (those filters can never return an event, e.g. Sysmon events without Sysmon; `event_templates.needed_prerequisites`, `docs/event-filter-templates.md`); any other missing one is Attention |
| Data loss | Agents 1.15.0+: collections lost in the last 24 hours |

The page's second tab, **Hosts without an agent** (`?tab=hosts`), lists hosts
that virtualisation, discovery, Device Tracker or the inventory see and that
match no server with an agent: a review list for unscoped users, see
`docs/hosts-without-agent.md`.

## What the agent reports (1.15.0, `collection_status_v1`)

Every heartbeat carries a `collection` block. The appliance bounds it (32 KiB,
24 collectors, 32 channels, 300-character errors, known prerequisite keys
only) and stores it in `agents.collection_status`; an unusable block is
dropped and never fails the heartbeat.

* **Collectors**: per collector (`cpu`, `memory`, `filesystem`, `disk_io`,
  `network`, `process`, `service_state`, `event_log`, `inventory`) the last
  run, last success, last error and when it started, the duration and the run
  and failure counts since the agent started.
* **Missing channels (D8)**: an event channel the policy names that does not
  exist on the host. Before 1.15.0 summary mode read it as zero events; it is
  now a collection error (`event_log:<channel>: … event channel not found on
  this server`) and no zero reading.
* **Data loss (D9)**: collections the agent never delivered, counted since it
  started: over the payload limit, refused by a full spool, deleted unsent by
  the spool's age or size limit, and refused by the appliance for good
  (quarantined). Windows event details refused by a full spool stay behind
  their checkpoint and are read again, but the collection that carried them
  is counted. The appliance records one `agent_data_losses` row per heartbeat
  and kind whose count grew (a restarted agent counts from zero again), kept
  30 days.
* **Prerequisites** (Windows, read only, every 15 minutes in the background;
  the agent never changes them): Process Creation success auditing
  (`AuditQuerySystemPolicy`, else `auditpol /r`), the command line in 4688
  (`ProcessCreationIncludeCmdLine_Enabled`), Sysmon installed (`Sysmon64` or
  `Sysmon` service), PowerShell script block logging
  (`EnableScriptBlockLogging`). A value that cannot be read is Unknown.
* **Time source**: Windows: W32Time `Type`/`NtpServer` and `w32tm /query
  /status` (source, leap indicator, last successful sync; a localised Windows
  leaves them Unknown). Linux: `timedatectl` (NTP on, synchronized, the
  timesyncd server).

## Agent health fields (D10)

The results batch's `health` now carries what it always declared:
`last_successful_upload`, `last_config_time`, `upload_error`, `config_error`.
`POST /agents/events`, a logging stub no agent called, is removed.

## Alert rule

`agent_data_lost` (monitoring gap family, `docs/monitoring-gap-alerts.md`):
collections lost in the last hour, threshold in collections (recommended:
`>= 1`, warning, P3, off until accepted). One incident per server
(`gap:server:<id>:data_loss`); it resolves after an hour without a loss. Agents
before 1.15.0 have no reading.
