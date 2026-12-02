# Server services: Inventory › Services and the rule picker

## Inventory › Services (`/inventory/services`)

Every service the servers report through the agent (Windows services, and systemd units from Linux agents
that collect them), one row per service name across servers. Source: `server_service_inventory`, read by
`app.services.server_service_catalog`.

- **Newest snapshot only.** A server's rows share one `updated_at` per report; a row older than that server's
  newest by more than 5 s is a service the agent no longer reports and is not counted (same rule as
  `host_depth_metrics.load_service_snapshots`).
- **Grouping.** By name, ignoring case; the row shows the most common spelling and display name. Windows
  per-user instances (`CDPUserSvc_4f3a1`) are one row under the template name, marked per-user; the template
  row itself (which Windows lists as stopped) is not counted in that family. Per-user rows cannot be alerted on.
- **Classification.** `classify(name, display_name)`: an ordered list of name patterns, first match wins,
  otherwise `other`. Categories: database, web/application server, directory & identity, security & endpoint
  protection, backup, monitoring & management agents, virtualisation & containers, mail & messaging, remote
  access, network services, file & print, updates, operating system, other. It only labels rows. Operating
  system services are hidden unless `include_os=true` (or the category is chosen), and counted as `hidden_os`.
  Windows built-ins are exact service names, so a new Windows release adds names that show as `other` until
  they are listed; add them to the operating-system list with a case in `tests/test_server_service_catalog.py`,
  and never guess an in-house application's category.
- **Counts.** `servers`, `running`, `stopped` (`stopped`, `stop_pending`, `dead`, `failed`),
  `auto_stopped` (automatic start and stopped now), `rules` (enabled single-condition "Service stopped"
  rules naming it). Linux agents (1.14.5+) report an enabled oneshot job that ended as `exited` and a unit
  whose start conditions were not met as `skipped`: counted in neither `stopped` nor `auto_stopped`, never
  "auto-start stopped" on the server page, and left out of the Service health report unless watched. A
  "Service stopped" rule that names such a unit still fires on it (the evaluator reads `stopped`,
  `stop_pending`, `dead`, `failed`, `skipped` and `exited` as not running).
- **Scope.** A tag-scoped caller sees only its servers in the list, the facet, the per-service server list and
  the picker. The grouped table is cached for 60 s per scope.

API (`inventory.view`): `GET /inventory/services` (`q`, `category`, `platform`, `state`, `include_os`, `sort`,
`order`, `page`, `page_size`) and `GET /inventory/services/servers?name=` (404 when no visible server reports it).

## The service picker in alert rules

`GET /host-alert-rules/service-names?q=&server_id=&limit=` lists the names the visible servers report
(per-user instances left out; with `server_id`, only that server's), exact match first, then most widespread.
The rule wizard, the server's own Alerts tab and a combined rule's service condition pick from it; a name no
server reports yet can still be typed.

## "Service stopped" rules naming several services

`host_service_down` keeps its `target` column: one service, or several comma separated, stored as `"a, b"`
(`host_depth_metrics.service_targets`; at most 255 characters, else 422 "split them over two rules").

- **One service**: unchanged — one incident per rule + server (`rule:<id>`), exact-name match.
- **Several**: one incident per rule + server + service (`rule:<id>:service:<name>`, metadata `service`),
  names matched ignoring case; a service the server does not report reads as not stopped.
- **Editing the list**: going from one service to several continues the open one-per-server incident as the
  first named service that is still stopped (no second page), otherwise closes it quietly; a service removed
  from the list, or going back to one service, closes the per-service incidents without a recovery notice
  (`resolved_by: not_watched`).
- A combined rule's service condition names exactly one service (`rule_conditions.validate_tree` refuses a
  comma), since tree conditions are judged per server.
