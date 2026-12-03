-- ─── service_metrics_5m_mv: write the bucket into `timestamp`, not `ts` ───
--
-- Appliances installed from the April–August 2026 bootstrap SQL created the view
-- with the bucket aliased `ts`:
--   toStartOfFiveMinutes(timestamp) AS ts ... GROUP BY service_check_id, ts
-- A materialized view writes its SELECT columns into its TO table by name, and
-- zenplus.service_metrics_5m has no `ts` column. Writes to zenplus.service_metrics
-- kept working, but the rollup rows got no usable bucket time, so 5-minute
-- history (availability beyond the raw 30 days, reports, combined-rule replay)
-- stayed empty, and reading the view fails with
--   NOT_FOUND_COLUMN_IN_BLOCK: Column `ts` not found in table zenplus.service_metrics_5m
-- migrate-099 already carries the correct definition, but on those appliances the
-- ClickHouse sync baselined it because the view existed, so it never ran.
--
-- This migration recreates the canonical view (as migrate-099). scripts/ch_migrate.py
-- runs it only where the view writes a column its target lacks
-- (VIEW_COLUMN_INVARIANTS); healthy appliances and fresh installs record it
-- without running it. After it applies, ch_migrate rebuilds the missing 5-minute
-- rows from the raw samples still kept (30 days) for buckets that have none
-- (POST_APPLY_REPAIRS); that backfill is best effort and never fails the update.

DROP VIEW IF EXISTS zenplus.service_metrics_5m_mv;

CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.service_metrics_5m_mv
TO zenplus.service_metrics_5m
AS SELECT
    service_check_id,
    any(device_id)                    AS device_id,
    toStartOfFiveMinutes(timestamp)   AS timestamp,
    any(check_type)                   AS check_type,
    avg(response_ms)                  AS avg_response_ms,
    min(response_ms)                  AS min_response_ms,
    max(response_ms)                  AS max_response_ms,
    avg(is_up)                        AS uptime_pct,
    count()                           AS sample_count
FROM zenplus.service_metrics
GROUP BY service_check_id, timestamp;
