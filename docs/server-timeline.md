# Server timeline

NemesIIS response plan, Phase 4c. `app.services.server_timeline`, `GET /api/v1/servers/{id}/timeline`, the server page's **Timeline** tab. No migration, no agent change: the timeline only reads what the appliance already keeps.

One time-ordered view per server: process executions, file changes, Windows events, service changes, software and update changes, restarts and alerts. Each row names its source and carries:
- the original time;
- the time the appliance received it;
- the agent's clock offset when it arrived, and a flag when that offset was too large.

A fleet search result opens the same view for each of its servers, over the search window.

## API

`GET /servers/{id}/timeline` needs `servers.view`. A server outside the caller's scope answers 404, the same as an unknown id.

| Parameter | Default | Notes |
|---|---|---|
| `hours` | 24 | used when `since` is not given |
| `since`, `until` | `until` = now | ISO times; `since` wins over `hours` |
| `sources` | all | comma-separated subset of `executions,files,events,services,software,updates,restarts,alerts`; an unknown name is 422 |
| `limit` | 500 | 1–1,000 rows in total; each source reads at most `limit` rows |

The window may be at most as long as the `process_executions` retention (14 days by default, `fleet_search.max_hours`). A longer window, `since` not before `until`, or `until` more than a day ahead answers 422.

The response:

```json
{
  "server_id": "…", "since": "…Z", "until": "…Z", "hours": 24.0, "limit": 500,
  "clock_flag_s": 120,
  "server_clock": {"measured_at": "…Z", "clock_offset_s": 3, "clock_flag": false},
  "sources": {"executions": {"label": "Process executions", "state": "available", "reason": null,
                             "note": null, "requested": true, "shown": 12, "more": false}, "…": {}},
  "items": [{"source": "executions", "time": "…Z", "time_basis": "agent", "received_at": "…Z",
             "clock_offset_s": 400, "clock_flag": true, "title": "Started cmd.exe",
             "detail": {"image": "C:\\Windows\\System32\\cmd.exe", "parent_image": "…", "account": "CORP\\bob",
                        "sha256": "…", "signature": "signed"},
             "ref": "execution:<event_uid>"}],
  "truncated": false
}
```

Items are newest first. `truncated` means the newest `limit` rows of all sources together are shown and older ones exist. A source's `more` means it had more rows than were shown.

## Times and the clock flag

`time_basis` says whose clock the `time` is.

| Basis | Sources | Meaning |
|---|---|---|
| `agent` | executions, files, events, services, restarts | The server's own clock, as it recorded the event. Never corrected: it is evidence. |
| `appliance` | software, alerts | The appliance noticed it. The inventory sees a software change when it compares two lists, so there is no original time on the server. |
| `date` | updates | Windows reports only the day an update was installed. The row sorts at 00:00 UTC of that day. |

`received_at` is when the appliance stored the row: the store's `received_at`, the lifecycle event's `observed_at`, an update's `first_seen`. For appliance rows it is the same as `time`.

`clock_offset_s` is the agent clock minus the appliance clock, measured on the upload that carried the row. `clock_flag` is true when the offset was more than 120 s (`CLOCK_FLAG_S`, the limit the Events tab and Collection Coverage use).
- **Windows and service events** carry the offset stored with each event detail (`host_event_details.clock_skew_s`, migrate-221). Rows stored before that migration also hold 0, so a stored 0 counts only when the upload ledger (below) confirms it; otherwise the offset is not measured.
- **Executions, file changes and restarts** take it from the upload ledger (`agent_host_result_batches`): the newest upload of that server opened at most 60 s before the row was stored and not after it. The ledger is kept 7 days, so older rows have no offset.
- No measurement: `clock_offset_s` and `clock_flag` are `null` and the tab says "offset not measured". It is never shown as in step.
- **Appliance and date rows** always have `null`: no agent clock is involved.

`server_clock` is the agent's latest measurement (`agents.clock_skew_s`/`clock_skew_at`), shown above the rows.

## Sources and availability

Every requested source is read, also while it is off: rows recorded before it was turned off are still shown. Each source also reports a state.
- `available`, with an optional `note`: the agent is offline, a list is stale or cut, or service events are only partly collected.
- `off`: the agent policy does not collect it.
- `unsupported`: no agent, not a Windows agent, or an agent too old.
- `unavailable`: nothing was ever reported, or the store could not be read.

A store that cannot be read makes its source unavailable with "the store could not be read". It never yields an empty list as if nothing had happened, and the other sources still answer.

| Source | Store | Off / unsupported |
|---|---|---|
| Process executions | ClickHouse `host_process_executions` | `process_executions.policy_of` off; Windows agent 1.17.0 `process_exec_v1` |
| File changes | ClickHouse `host_file_events` | `file_integrity.policy_of` off; Windows agent 1.19.0 `file_integrity_v1` |
| Windows events | ClickHouse `host_event_details`, without Service Control Manager events | events off in the policy (`event_log`, `event_details`); `event_details_v1` |
| Service changes | `host_event_details`: System, Service Control Manager, 7000–7045 (state changes, failures, start type changes, installs) | as events. Off when the effective filters (`event_log_policy.config_filters`) cannot collect System 7036, 7040 or 7045 at the Information level (`windows_event_alerts.collects`). |
| Software changes | PostgreSQL `inventory_change_events` (category software and os) | inventory off in the policy; unavailable until the first inventory baseline |
| Installed updates | `server_installed_updates` by install day | not Windows; agent older than 1.18.0 `patch_inventory_v1`; updates off in the policy; unavailable until a list is reported. The update list keeps current KBs only, so a removed update is not a row. |
| Restarts and shutdowns | `server_lifecycle_events` (`record_lifecycle` / `record_boot`, 90 days) | no agent |
| Alerts | `alerts` with the server's id: raised and resolved within the window | unavailable without `alerts.view` |

The service changes source has no agent-side service history: it shows only what the Service Control Manager logged and the policy collected. The Services inventory shows the current state.

## What is never returned

- **Command lines.** The execution query does not select `command_line` or its mode, masked or not, for administrators either. Execution rows carry the image, parent, account, SHA-256 and signature only. The Executions panel stays the only place an administrator sees a masked command line.
- **Message text of events that carry commands, scripts or task definitions.** These events keep their row and metadata (channel, ID, provider, level, times) but have no excerpt. The list is `app.services.event_text_policy`, shared with fleet search: Security 4688/4689/4697/4698/4702, System 7045, Sysmon 1, PowerShell Operational 4103/4104 and Windows PowerShell 400/403/600/800. The condition is in the ClickHouse query, so their text never leaves the store, and the row builder drops it again. Channels are compared ignoring case: the appliance stores channels other than the few canonical ones in lower case.
- **Service programs.** Service rows read only the service name, state, start type and account fields, never `ImagePath` or the message.

Other events carry the first line of their message, at most 160 characters. The Events tab already shows these messages to everyone who can see the server. File rows never carry file content.

## The Timeline tab

The server page's Timeline tab (`dashboard/src/pages/servers/detail/tabs/TimelineTab.tsx`, helpers in `pages/servers/serverTimeline.ts`) has:
- Source chips to choose the sources.
- A range: 1 h, 24 h, 7 days or 14 days. With `?since=&until=` in the address, it shows that range instead, with a button back to 24 h.
- The sources that are not plainly available, each with its state and reason, and the agent's current clock offset.
- Rows with:
  - a source pill;
  - the original time (date only for updates);
  - the receipt time;
  - a clock cell: the offset, "offset not measured", "appliance time" or "date only". It is highlighted with a warning when flagged.

An alert row links to the alert.

Fleet search results (`FleetSearchPage.tsx`) link each server to `?tab=timeline&since=&until=`. The range is the search window, narrowed to an hour either side of the first and last hit when something was found, and never past the time of the search. There is no cross-server endpoint: open each server's timeline from its result.
