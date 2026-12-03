# ZenPlus 1.25.45

Repairs the 5-minute service rollups on appliances installed between April
and August 2026 (oly and DJSPR among them).

- On those appliances the rollup view `service_metrics_5m_mv` wrote the
  5-minute bucket as `ts`, a column the rollup table does not have. Rollup rows
  lost their time, so service availability beyond 30 days, reports, rule
  replay and charts over 6 hours had no 5-minute data, and reading the view
  failed (ClickHouse NOT_FOUND_COLUMN_IN_BLOCK, seen in the 1.25.44 upgrade
  rehearsal warnings). The earlier fix, migrate-099, never ran there because
  the view existed.
- ClickHouse migration 216 recreates the view with the right columns. The
  schema sync now checks what columns a view writes, so the migration runs only
  where the view is wrong; everywhere else it is recorded without running.
- Right after it runs, the 5-minute rollups are rebuilt from the raw samples
  still kept (30 days), only for closed buckets without a rollup row. This is
  best effort: a failure is a schema-sync warning, never a failed update.
  Older gaps cannot be rebuilt (raw samples are gone).
- Proved on real ClickHouse 24.10 and 25.3 in CI
  (`scripts/dev/clickhouse-upgrade/view_repair_test.py`): sample counts and
  weighted uptime per check equal the raw data, and a second run changes
  nothing.

No ClickHouse version change and no image in the package. Requires 1.25.44
(the required checkpoint). No PostgreSQL migration. Appliance-only package;
signed Windows agent catalog preserved. Details: PR #249.
