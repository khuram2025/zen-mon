# ZenPlus 1.25.44

ClickHouse moves from 24.x to 25.3 LTS: the first of four steps to 26.8 LTS
(docs/clickhouse-upgrade-plan.md). Replaces the retired 1.25.41, 1.25.42 and
1.25.43.

- New since 1.25.43: the step rehearses before it changes anything. The new
  ClickHouse version starts in a throw-away container without network,
  recreates this appliance's own tables and views and reads copies of its real
  data (the oldest and newest part of every table, at most 2 GB). If it cannot,
  the update stops with the tables named and nothing changed.
- Tables that already cannot be read on the running version are reported
  (check-in `components.clickhouse.upgrade.warnings`) instead of failing the
  upgrade or the undo. Database changes stuck for over an hour stop the step.
- If a check fails after the switch, the previous version is put back and kept
  whenever it starts; the new version is never restarted while the old one
  runs.
- As before: damaged data is refused, a full backup (up to 20 GiB) or a FREEZE
  snapshot (above) is taken first, only the ClickHouse container restarts, and
  the image (`sha256:1fbe965f1c24…`) is inside the signed package.
- Appliances already on 25.3 (net, oly-scan-app-ub) change nothing in
  ClickHouse and report any unreadable tables.

**Required checkpoint.** Every appliance must install 1.25.44 before any newer
release (minimum upgrade base 1.25.44 for releases built after this one).
1.25.41, 1.25.42 and 1.25.43 are retired and can never be prerequisites. Keep
1.25.44 published at 100 % while any supported appliance is below it.

Requires appliances on 1.24.36 or later. About 220 MB, published with the
chunked upload. Includes everything in 1.25.40. No PostgreSQL migration.
Appliance-only package; signed Windows agent catalog preserved. Details: PR
#237, #240, #243, #245, #247.
