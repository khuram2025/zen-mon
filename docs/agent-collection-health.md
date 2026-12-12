# Agent collection health

NemesIIS response plan, Phase 0 (customer report, 10 December 2026). A server
looked healthy while parts of its agent's collection had stopped: Windows
event collection failed for days with an Event Log RPC error that was shown
only on the Events tab, a collector could go silent while the heartbeat kept
the agent *Online*, an authorized agent stuck in *Enrolling* was never aged or
alerted, outdated agents appeared only in a report, the clock read "In sync"
before it was ever measured, and one custom event filter silently replaced the
whole role preset. This page describes what replaced each of those.

Code: `server/app/services/agent_collection.py` (collectors, enrolment,
versions), `monitoring_gap_alert_service.py` (rules),
`event_log_policy.py` (event filters). Schema: `migrate-220` (PostgreSQL),
`migrate-221` (ClickHouse). Phase 1 part 2 adds the agent's own view of
each collector, data loss, missing channels, event prerequisites and the time
source, and the Servers › Collection Coverage page: `docs/collection-coverage.md`.

## Collectors

Each results upload is read for five collectors, in product words:

| Collector | Its data in a batch | The agent's error keys (`health.collector_errors`) |
|---|---|---|
| Performance metrics | `cpu` or `memory` samples | `cpu`, `load_average`, `memory`, `filesystem`, `disk_io`, `network`, `network_interface_details` |
| Processes | `process` samples | `process` |
| Services | `service_state` samples or `inventory.services` | `service_state` |
| Windows events | `event_log` / `event_detail` samples or `inventory.event_collection` | `event_log`, `event_log:<channel>[:<level>]`, and the per-channel `error` of `event_collection.queries` |
| Software and hardware inventory | `inventory` with software, applications, OS or hardware | `software_inventory`, `cpu_inventory*`, `memory_inventory*`, `physical_disk_inventory*` |

`agent_collector_state` keeps, per server and collector, when data last
arrived and the error the agent reports. Data without an error clears the
error; an error keeps the time it started (`error_since`) for as long as it is
reported; a batch with neither changes nothing (the collector was not due).
Recording never fails an upload.

Each collector is then judged:

* **Error**: the agent reports an error for it.
* **No data** (late): turned on in the policy, delivered before, and nothing
  arrived for three collection-plus-upload cycles (at least 10 minutes;
  services 30 minutes, events 15 minutes or three event intervals, inventory
  25 hours), judged only while the heartbeat is current. A silent agent is the
  availability rules' business.
* **Off in policy**: the policy's feature flag (`collect_*` wins over the
  plain flag, as on the agent).
* **Nothing received**: never delivered (an agent version or platform without
  it). Shown, never judged late.
* **Delivering**.

An error or late collector is a *warning* reason in the server's health
("Windows events: collection error (System: The RPC server is unavailable)"),
never critical and never an alert row by itself. The agent tab shows every
collector in a **Collection** panel; Agent Fleet counts agents with a problem
(**Collection problems** tile and the *Coverage* filter, API
`/agent-fleet?collection=problem`) and marks the row.

## Enrolment stalled

`agents.enrolling_since` is kept by a trigger: set when the status becomes
`enrolling`, and again when the agent is authorized or its key is issued while
enrolling; cleared in every other status. An agent that is authorized (or has
a key), not revoked and still enrolling 15 minutes after its last step is
*enrolment stalled*: the Agent Fleet tile, the status filter *Enrolment
stalled* (`/agent-fleet?status=stalled`) and a row badge. An agent awaiting
authorization is not stalled; it waits for an administrator and keeps its own
tile.

## Outdated agents

An agent is outdated when its version is older than the newest **stable**
package published on the appliance for its platform
(`baseline_service.compare_versions`, a leading `v` ignored). Without a
reported version or a published package it is unknown, never outdated. Agent
Fleet shows the count, the newest version per platform, a row badge and the
*Outdated agents* filter (`/agent-fleet?version=outdated`).

## Clock offset

`agents.clock_skew_at` records when `clock_skew_s` was last measured (every
results upload). Until the first one the agent tab shows **Not measured**
instead of reading the default 0 as "In sync", and no warning is raised.

Metric times are corrected beyond 300 s as before. Windows event times are the
server's own clock and are never corrected (they are evidence). Every stored
event detail now carries the offset of the batch that brought it
(`host_event_details.clock_skew_s`, agent minus appliance); the Events tab
marks a group with *Server clock was off* and each occurrence with the offset
("Server clock 3 h behind: time unreliable") above 120 s. Events stored before
the upgrade read 0.

## Alert rules

Two monitoring gap metrics (`docs/monitoring-gap-alerts.md`):
`agent_enrolment_stalled` and `agent_collector_failing`, both offered as
recommended rules (≥ 30 minutes, warning, P3; nothing is created until an
operator accepts one). `agent_data_lost` (Phase 1 part 2,
`docs/collection-coverage.md`) counts collections the agent dropped.

## Event filters and the role preset

A policy's own event filters now **add to** the role preset by default
(`cardinality_limits.event_filter_mode = "add"`); *Replace the role preset*
keeps only the own lines. A policy stored before this release has no mode and
keeps replacing until it is edited, so no agent's collection changes at
upgrade. The same channel may be listed more than once (one condition per
line). What each agent receives is normalised (`event_log_policy.normalized`):
per channel and level either all events or the union of event IDs, split at
the agent's limits, in first-seen order, so overlapping lines never collect an
event twice and a list without overlap is sent unchanged (its bookmarks stay).
A combination over the agent's limits is refused when the policy is saved.
`/agents/config` sends agents only integer `cardinality_limits` and boolean
`feature_flags` (`agents.agent_int_limits`/`agent_bool_flags`): agents decode
those maps strictly up to 1.16.0, and the stored `"event_filter_mode": "add"`
made them drop the whole response and keep their old policy. From 1.16.0 the
agent skips values it cannot read (nulls included) instead.
A policy saved before a release grew the preset can exceed the limits
afterwards: the agent then gets the preset as it was before it grew
(`event_log_policy.previous_preset`; for 1.25.54 the domain controller's
Security line without `information`, so 1102 is not collected) plus the own
lines, never the own lines alone, until the policy is edited to fit.
The policy editor previews what detailed agents (1.14.4+) and older agents
receive (`POST /agent-policies/event-log-preview`, `servers.view`).
