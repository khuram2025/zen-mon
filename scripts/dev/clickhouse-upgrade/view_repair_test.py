#!/usr/bin/env python3
"""migrate-216 on real ClickHouse: the legacy `ts` rollup view is recreated and
the 5-minute rollups are rebuilt from raw samples, exactly once.

CI only (needs Docker). For the `from` image and the 25.3 step image it builds
the field state of oly and DJSPR: the bootstrap schema with
service_metrics_5m_mv aliasing the bucket `ts` (April–August 2026 installs) and
two days of raw service samples written through that view. Then one
scripts/ch_migrate.py run (migrate-099 is baselined, as it was in the field)
must:

  * apply migrate-216 and make the view writable and readable;
  * backfill every closed bucket so sum(sample_count) and the weighted uptime
    per check equal the raw samples;
  * roll up new samples into the right bucket;
  * change nothing on a second run (no duplicate backfill).

  python scripts/dev/clickhouse-upgrade/view_repair_test.py
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = "migrate-216-service-metrics-5m-mv-columns-clickhouse.sql"
CHECKS = ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222",
          "33333333-3333-4333-8333-333333333333")
DEVICE = "44444444-4444-4444-8444-444444444444"

# The view as the April–August 2026 bootstrap SQL created it.
LEGACY_VIEW = """
DROP VIEW IF EXISTS zenplus.service_metrics_5m_mv;
CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.service_metrics_5m_mv TO zenplus.service_metrics_5m AS
SELECT service_check_id, any(device_id) AS device_id, toStartOfFiveMinutes(timestamp) AS ts,
       any(check_type) AS check_type, avg(response_ms) AS avg_response_ms, min(response_ms) AS min_response_ms,
       max(response_ms) AS max_response_ms, avg(is_up) AS uptime_pct, count() AS sample_count
FROM zenplus.service_metrics GROUP BY service_check_id, ts;
"""

REAL = "timestamp >= toDateTime64('1971-01-01 00:00:00', 3, 'UTC')"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = load("harness", Path(__file__).with_name("run.py"))
q = harness.query


def raw_samples(minutes_from: int, minutes_to: int) -> None:
    """One sample a minute per check, `minutes_from`..`minutes_to` minutes ago."""
    checks = ", ".join(f"toUUID('{c}')" for c in CHECKS)
    q(f"""
        INSERT INTO zenplus.service_metrics (service_check_id, device_id, timestamp, check_type, is_up, response_ms, poller_id)
        SELECT arrayJoin([{checks}]) AS id, toUUID('{DEVICE}'),
               toDateTime64(toStartOfMinute(now()) - INTERVAL number MINUTE, 3, 'UTC'),
               'http', if((number + cityHash64(id)) % 7 = 0, 0, 1), 10 + (number % 50), 'controller'
        FROM numbers({minutes_to}, {minutes_from - minutes_to + 1})
    """)


def per_check(table: str, closed_only: bool = True) -> dict:
    bound = "AND timestamp < toStartOfFiveMinutes(now())" if closed_only else ""
    if table == "raw":
        sql = (f"SELECT toString(service_check_id), count(), round(avg(is_up), 4) FROM zenplus.service_metrics "
               f"WHERE 1 {bound} GROUP BY service_check_id ORDER BY 1")
    else:
        sql = (f"SELECT toString(service_check_id), sum(sample_count), "
               f"round(sum(uptime_pct * sample_count) / sum(sample_count), 4) FROM zenplus.service_metrics_5m "
               f"WHERE {REAL} {bound} GROUP BY service_check_id ORDER BY 1")
    return {row.split("\t")[0]: (int(row.split("\t")[1]), float(row.split("\t")[2]))
            for row in q(sql).splitlines() if row}


def scenario(image: str, label: str) -> None:
    work = Path(tempfile.mkdtemp(prefix="ch-view-"))
    data, backups, config = work / "data", work / "backups", work / "config"
    for d in (data, backups, config):
        d.mkdir()
        d.chmod(0o777)
    for name in ("zenplus_logging.xml", "zenplus_profile.xml"):
        shutil.copy(ROOT / "docker" / "clickhouse" / name, config / name)
    try:
        harness.start(image, data, backups, config)
        version = q("SELECT version()").strip()
        q((ROOT / "scripts" / "init-clickhouse.sql").read_text())
        q(LEGACY_VIEW)
        # Two days of samples, ending 10 minutes ago, written through the legacy view.
        raw_samples(2 * 24 * 60, 10)
        lost = q(f"SELECT count() FROM zenplus.service_metrics_5m WHERE {REAL}").strip()
        junk = q(f"SELECT count() FROM zenplus.service_metrics_5m WHERE NOT ({REAL})").strip()
        unreadable = harness.sh(["docker", "exec", "-i", harness.CONTAINER, "clickhouse-client", "--password",
                                 harness.PASSWORD, "-q", "SELECT * FROM zenplus.service_metrics_5m_mv LIMIT 0"],
                                check=False)
        print(f"[{label}] legacy view on {version}: {lost} usable rollup rows, {junk} without a bucket time, "
              f"view read {'fails' if unreadable.returncode else 'works'}", flush=True)
        assert lost == "0", "the legacy view should not have produced usable rollups"

        summary = harness.ch_migrate()
        assert MIGRATION in summary["applied"], summary
        assert "migrate-099-fix-service-metrics-5m-mv-clickhouse.sql" in summary["baselined"], summary
        repairs = [r for r in summary["repairs"] if r["filename"] == MIGRATION]
        assert repairs and repairs[0]["status"] == "done" and repairs[0]["rows_added"] > 0, summary
        cols = q("SELECT name FROM system.columns WHERE database = 'zenplus' AND table = 'service_metrics_5m_mv'")
        assert "ts" not in cols.split() and "timestamp" in cols.split(), cols
        q("SELECT * FROM zenplus.service_metrics_5m_mv LIMIT 0")

        raw, rollup = per_check("raw"), per_check("5m")
        assert raw == rollup, f"backfill does not match raw samples: raw={raw} rollup={rollup}"
        print(f"[{label}] migrate-216 applied; backfilled {repairs[0]['rows_added']} rollup rows; "
              f"samples per check {[v[0] for v in raw.values()]} match raw", flush=True)

        # New samples go through the fixed view into the right bucket.
        raw_samples(4, 0)
        current = q(f"SELECT count() FROM zenplus.service_metrics_5m WHERE timestamp >= toStartOfFiveMinutes(now()) "
                    f"- INTERVAL 5 MINUTE").strip()
        assert int(current) > 0, "the fixed view wrote no rollup for new samples"

        before = per_check("5m", closed_only=False)
        again = harness.ch_migrate()
        changed = {k: v for k, v in again.items() if k != "baselined" and v}
        assert not changed, f"second run changed something: {changed}"
        assert per_check("5m", closed_only=False) == before, "second run altered the rollups"
        print(f"OK {label}: {version}: legacy view repaired, rollups rebuilt from raw, re-run is a no-op", flush=True)
    finally:
        harness.stop()
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    path = json.loads((ROOT / "scripts" / "clickhouse-upgrade-path.json").read_text())
    image = path["image"]
    step = next(s for s in path["steps"] if s["series"] == "25.3")
    scenario(f"{image}:{path['from']['tag']}", path["from"]["series"])
    scenario(f"{image}@{step['digest']}", step["series"])
    print("PASSED: migrate-216 view repair on " + ", ".join([path["from"]["series"], step["series"]]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
