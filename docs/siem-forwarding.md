# SIEM forwarding

NemesIIS response plan, Phase 4. Migration 235, `app.services.siem_forwarding`, `/api/v1/system/siem-forwarding`.

ZenPlus sends alerts and chosen event streams to a SIEM by syslog or to a Splunk HTTP Event Collector (HEC). It is **outbound only**: ZenPlus never reads anything back from the SIEM or an EDR.

## Turning it on

SIEM forwarding is **off by default**. No destination exists until an administrator adds one under Settings › General › Security & TLS › *SIEM forwarding*, and a new destination is off until it is turned on.

- **Who.** Only administrators (`system.admin`) can read or change the settings, or send a test.
- **Audit.** Every change is audit-logged as `siem_forwarding.update`, and every test send as `siem_forwarding.test`. Both are required: a change or test whose audit entry cannot be stored is refused (503).
- **Destinations.** At most 4. Each destination has:

| Setting | Syslog | Splunk HEC |
|---|---|---|
| Where | `host` (a name or address only: no URL, no port) and `port` (1–65535; default 514 for UDP/TCP, 6514 for TLS) | `url`: `https://` only; no user name, password, query or fragment. Without a path, `/services/collector/event` is used. |
| How | `transport` `udp`, `tcp` or `tls` (default `tls`); `facility` local0–local7 (default local0) | `token` (required to turn it on); `index` optional |
| TLS | always verified (system roots plus the optional `ca_pem`), host name checked, TLS 1.2 or newer | the same |
| Streams | any of the four below | the same |

- **Token.** The HEC token is stored encrypted (`app.core.crypto`, the appliance key) and is never returned. The API shows only `token_set: true`. Saving a destination without a token keeps the stored one.
- **CA certificate.** `ca_pem` is an optional PEM CA certificate for receivers whose certificate an internal CA signed. It is added to the system roots and never turns verification off. A private key is refused.

## Streams

Every record is JSON built from a fixed list of fields. Nothing else in the source row is copied. As a last guard, any key that names a command line or script text (`CommandLine`, `command_line`, `ScriptBlockText`, `Payload`, `ContextInfo`) is removed at any depth.

- **`alerts`**: an alert's trigger, each repeat (`trigger:repeat:<n>`), and its end. The end is one record per incident: `recovery` (recovered or all clear) or `resolution` (closed by an operator), whichever comes first.
  - **Where it is queued.** `host_alert_service.dispatch_to_channels` queues the record (`enqueue_alert`) when it is called with `alert_id` and `delivery_event`. It does this beside the channels, before the storm and grouping gates, whether or not the rule has channels. There is no second evaluator.
  - **Not forwarded.** Escalations, reminders, digests and storm summaries re-announce an incident that was already forwarded, so they are not sent. An alert that is never dispatched is not forwarded either: one recorded silently in maintenance or behind a dependency, and an event alert that expires.
  - **Fields.** A subset of the webhook fields (`notification_payload.WEBHOOK_FIELDS`): title, subject, message, severity, priority, status, rule, alert id and reference, link, asset, site, group, value, times, lifecycle and details. Never recipients, the HTML mail or the mail body.
  - **Duplicates.** Each alert event is queued once (`siem_alert_events`, kept 7 days), however often it is dispatched.
- **`file_changes`**: each change stored in `host_file_events` (`docs/file-integrity.md`): action, kind, path, old path, SHA-256 before and after, sizes, owners, signature, publisher and `transient`. It is queued when results ingest stores the change. Never file content.
- **`process_executions`**: each start or exit of the execution record (`docs/process-execution-record.md`): image, parent image, PIDs and GUIDs, account and SID, logon ID, elevation, integrity, SHA-256, hash status, signature and exit status. **The command line is never forwarded**, whether shaped or masked.
- **`windows_event_matches`**: each new row of `server_event_matches` (an event that matched a Windows event rule, `docs/windows-event-alerts.md`): rule, channel, provider, event ID, level, time, `extra_count`, message (at most 2,000 characters) and event fields (at most 30, without command-line or script fields).
  - **Withheld text.** Some events carry command lines, script text, service image paths or task definitions in their text:
    - process creation and exit (Security 4688/4689, Sysmon 1);
    - service installation (Security 4697, System 7045);
    - scheduled task creation and change (Security 4698, 4702);
    - PowerShell module and script block events (4103/4104) and Windows PowerShell engine and pipeline events (400, 403, 600, 800).

    They go **without message and fields** (`text_withheld: true`). Their channel, event ID, provider, level, times and rule are kept. The channel is compared ignoring case, because ingest stores channels that are not in the canonical list in lower case. The list is the one in `app.services.event_text_policy`, which fleet search and the server timeline also use.
  - **Alerts on these events.** A Windows event rule's page on such an event quotes its message. It is marked `text_excluded` by `windows_event_alerts`, and its `alerts` record keeps only the structured fields, with a generic title.

Every record carries `stream`, `id` (stable: the event UID, or `<alert id>:<event>`), `time` (UTC ISO 8601) and, for event streams, `server_id` and `hostname`. A record is at most 8,000 bytes: long texts are cut first, and the record is then marked `truncated`.

## Wire formats

- **Syslog.** RFC 5424: `<PRI>1 TIMESTAMP HOSTNAME zenplus - MSGID - {json}`.
  - **No structured data.** The body is the JSON record.
  - **`MSGID`** is `alert`, `file_change`, `process_exec`, `win_event` or `test`.
  - **Severity.** Alerts use their severity (critical 2, warning 4, info 6); recoveries and resolutions are notice (5). File changes are notice. Event matches use the event level. Process executions are info.
  - **Framing.** TCP and TLS use octet counting (RFC 6587 / RFC 5425). UDP sends one record per datagram.
- **Splunk HEC.** One POST per batch to the collector URL, with `Authorization: Splunk <token>`. The body is one event object per line: `{"time", "host", "source": "zenplus", "sourcetype": "zenplus:<stream>", "index"?, "event": record}`. Anything other than HTTP 200 is a failure. Redirects are not followed.

## Delivery

- **Outbox.** Records wait in `siem_outbox`, a durable table with one row per record and destination. They are queued in the same transaction as the alert or the results batch, in a savepoint. Queueing never fails an alert or a batch: an error is logged and the record is lost.
- **Bound.** Each destination keeps at most 50,000 rows for at most 24 hours. Every sender pass drops the oldest rows beyond that and adds them to the destination's `dropped_count`.
- **What waits is deleted.** Turning a destination off or removing it deletes what waits for it. So does removing a stream, for that stream's records.
- **Sender.** One sender runs at a time across workers: a background loop every 5 seconds under the `zenplus:siem_forward_pass` lock (`alert_worker_lock`).
  - **Batches.** It sends each enabled destination's queue in order, in batches of up to 500 records or 1 MiB, and at most 10 batches per pass.
  - **Off the event loop.** Sockets and HTTPS run in `asyncio.to_thread`, with a 10-second timeout.
  - **Success.** A sent batch is deleted. Delivery is at least once: a batch sent again after an appliance restart carries the same record IDs.
  - **Failure.** The batch stays queued, and the destination waits 10 s, 20 s, 40 s … up to 10 minutes before the next try. A changed destination is tried again at once.
- **Status.** Per destination: records waiting (and since when), sent, dropped, the last success, the last error and failures.
  - **Scrubbed errors.** Errors are stored scrubbed: the destination's host, URL and token, any other address, URL or credential-looking text are removed (`appliance_alert_service.scrub`), and connection errors are named plainly ("connection refused", "timed out", "certificate verification failed").
  - **Cache.** Each API worker caches which destinations take which stream for up to 10 seconds, so a change reaches every worker within that time.

## API

All routes need `system.admin`.

- **`GET /api/v1/system/siem-forwarding`** returns `{destinations: [{id, name, type, enabled, streams, host, port, transport, facility, url, index, ca_pem, token_set, status}], queue: {queued, dropped}, streams, limits}`.
- **`PUT /api/v1/system/siem-forwarding`** with `{destinations: [...]}` replaces the whole list in the given order.
  - **Ids.** Keep the `id` of a destination you keep. A destination left out is deleted.
  - **Token.** `token` is write-only: leave it out to keep the stored token.
  - **Refusals.** A refused setting returns 422 `{message, field}`.
- **`POST /api/v1/system/siem-forwarding/{id}/test`** sends one test record now, also to a disabled destination. It returns `{ok: true, error: null}` or `{ok: false, error}`, with the error scrubbed as above.

## Tests

- **Server.** `server/tests/test_siem_forwarding.py`: validation, admin-only and audit-required routes on a disposable PostgreSQL, the token never returned, no command line in any record, the message-text exclusions, the outbox bound and drop count, the dispatcher hook. It also runs the senders against localhost listeners only: UDP, TCP, TLS with a throwaway certificate, and an HTTPS collector.
- **Dashboard.** `dashboard/scripts/test-siem-forwarding.mjs`.

## Not in this phase

- Forwarding other streams: syslog and trap messages, NetFlow, Device Tracker.
- Per-stream filters, for example only critical alerts.
- Mutual TLS client certificates.
- RFC 5424 structured data.
