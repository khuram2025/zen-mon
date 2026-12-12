# Alert rules on Windows events

A server rule can now fire on a Windows event the agents already collect, for
example a cleared Security log (event 1102) or a newly installed service
(4697). Before this, only restarts and shutdowns could page anyone; a
collected "audit log cleared" sat in the Events tab and nobody was told
(NemesIIS report, plan Phase 1).

Code: `server/app/services/windows_event_alerts.py`. Migration:
`scripts/migrate-222-windows-event-alerts.sql`.

## What a rule matches

Metric `host_windows_event`, created in the alert wizard (Server → *Windows
event logged*) or through `/host-alert-rules`. What it matches is stored in
`alert_rules.event_match`:

| Key | Required | Matching |
| --- | --- | --- |
| `channel` | yes | The event log (Security, System, Application, or any channel the agent reads), ignoring case |
| `event_ids` | yes | One to 20 event IDs; each ID is its own alert per server |
| `provider` | no | Only events from this source, ignoring case |
| `field` | no | `{name, value}`: one event data field equal to the value, ignoring case |

The API requires `event_match` for this metric and refuses it for every
other metric. The rule is stored as `>= 1`; it has no hold, clear level or
recovery. A Windows event cannot be combined with other conditions in one
rule.

## It only sees what the agent collects

The rule matches events the agent sends; it never changes what the agent
collects. An event the server's agent policy does not collect never fires the
rule. Security audit events also need the matching audit policy on the
Windows server (for example "Security System Extension" for 4697).

The editor checks this as you type (`POST
/host-alert-rules/windows-event-coverage`, permission `servers.view`): for
every server in the rule's scope that the user can see, it works out the
agent's effective event filters (`event_log_policy.config_filters`, the same
list `/agents/config` sends) and says whether the events are collected:

| State | Meaning |
| --- | --- |
| Collected | Every event ID is named on the channel |
| Collected if the event's level is collected | The channel is collected for whole levels; it depends on the event's level |
| Collected only when the event also meets the policy filter's provider, field or message condition | The ID is collected only through a filter with a condition the rule does not share (`docs/event-filter-templates.md`); excluded IDs count as not collected |
| Only some of the event IDs are collected | At least one ID is not collected |
| Not collected by the agent policy | None is, or the policy turns event collection off |
| Agent too old to send single events | The agent lacks `event_details_v1` |
| Not a Windows agent / No agent | Nothing to match |

Security 1102 (log cleared) is written by Microsoft-Windows-Eventlog at Level 4
(Information), not as an audit event (Level 0): a Security filter that names
1102 counts only when it takes the `information` level
(`windows_event_alerts.collects`). An `audit`-only line would never receive it.

## From event to alert

1. **Results ingest.** `server_event_service.ingest_state` passes the batch's
   events to `windows_event_alerts.record_matches`, which compares them with
   the enabled rules (all servers, or the rule's own server) and writes each
   match to `server_event_matches`. Per rule, channel and event ID a batch
   keeps at most ten rows and counts the rest (`extra_count`), so an event
   storm cannot flood the table. A replayed batch adds nothing (unique on rule,
   server and event identity). Matching runs in a savepoint and never fails
   ingest.
2. **Host rule evaluator.** `host_alert_service.evaluate_host_rules` hands each
   rule's unprocessed matches to `windows_event_alerts.evaluate_rule`. Matches
   on servers the rule does not judge (outside its tag or group scope,
   excluded, in maintenance) are recorded `not_judged`; matches it first sees
   more than one hour after they arrived (the evaluator was down, the rule was
   off) are recorded `stale`. Neither raises anything.
3. **Event alert.** The rest become event alerts (`app.services.event_alerts`):
   one open row per rule, server, channel and event ID (`metadata.win_event`,
   dedupe `rule:<id>:event:<channel>:<event id>`). A repeat while the row is
   open adds to `occurrences`, `last_seen`, `last_message` and the ten newest
   occurrences, and pages again only once the rule's cooldown has passed since
   the condition's last page (delivery event `trigger:repeat:<n>`). A new row
   within the cooldown of the condition's last page is recorded, not sent. A
   silence on the condition (`alert_silences`) records the match `silenced`.
4. **Closing.** An event never recovers. The row closes by itself after the
   event-alert expiry window without a new event (`alert_expiry`, kind
   `windows_event`, silent), or when someone resolves it.

Times: an occurrence is dated when the appliance received it; the event's own
time comes from the server's clock and is shown in the notification as
"Event time (server clock)", never corrected.

Matches are kept seven days, then deleted by the evaluator.

## Notifications

The page goes through `dispatch_to_channels` with the alert id and delivery
event, in the built-in server wording:

* subject `[CRITICAL] ALERT: <rule> — <server> (<address>)`;
* sentence `<server> logged Security event 1102 (Microsoft-Windows-Eventlog):
  <first line of the event message>`, with the count for a repeat;
* details: the rule, what it matches, the event, its level, the account
  (`SubjectDomainName\SubjectUserName` when present), the event time on the
  server's clock and the number of occurrences.

Notification grouping counts them as the "Windows events" family.

## Recommended rules

Offered on the recommended rules page, off until accepted (each creates an
ordinary rule):

| Key | Event | Severity |
| --- | --- | --- |
| `windows_audit_log_cleared` | Security 1102, audit log cleared | Critical, P2 |
| `windows_service_installed` | Security 4697, service installed | Warning, P3 |
| `windows_scheduled_task_created` | Security 4698, scheduled task created | Warning, P3 |
| `windows_user_created` | Security 4720, user account created | Warning, P3 |

A recommendation is shown as covered when an enabled, unscoped rule already
matches every one of its IDs on the same channel without a provider or field
restriction. The domain controller event preset collects 4720 and, since
1.25.54, 1102 (its Security line takes `audit` and `information`; before, it
asked for 1102 at the audit level and never received it); 4697 and 4698 must
be added to the policy.
