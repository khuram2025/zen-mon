#!/usr/bin/env python3
"""The Services list's run query (_RAW_RUNS_SQL) on real ClickHouse.

CI only (needs Docker). The list reads raw service samples merged into runs
(service_availability.read_fleet_confirmed_runs) so its first 30-day read does
not move every probe into Python. On the fleet's oldest image and the first
upgrade step this seeds 30 days of samples with gaps, failed probes, duplicate
samples and state changes, then requires the run reader to give exactly the
per-sample reader's (read_fleet_segments) 30-day calendar bars and 24-hour
headlines, while returning far fewer rows.

  python scripts/dev/clickhouse-upgrade/fleet_runs_test.py
"""

from __future__ import annotations

import importlib.util
import json
import random
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
STATES = ["up", "down", "warning", "degraded", "unknown", "paused"]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = load("harness", Path(__file__).with_name("run.py"))
availability = load("service_availability", ROOT / "server" / "app" / "services" / "service_availability.py")


class Counting:
    """Passes queries to the client and counts the rows that come back."""

    def __init__(self, client):
        self.client, self.rows = client, 0

    def query(self, sql, parameters=None):
        result = self.client.query(sql, parameters=parameters)
        self.rows += len(result.result_rows)
        return result


def seed(client, rng, now):
    """Checks, as the list passes them: id -> (created_at, interval)."""
    checks, samples, changes = {}, [], []
    start = now - timedelta(days=30) + timedelta(hours=1)  # inside raw retention
    for i in range(8):
        cid = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        interval = [30, 60, 60, 120, 300, 60, 30, 300][i]
        created = start + (now - start) * rng.random() if i in (2, 6) else None
        checks[cid] = (created, interval)
        ts = start
        while ts < now:
            roll = rng.random()
            if roll < 0.002:  # an ingestion gap of up to a few hours
                ts += timedelta(seconds=rng.randint(3, 300) * interval)
                continue
            up = 0 if rng.random() < (0.3 if roll > 0.995 else 0.02) else 1
            at = ts + timedelta(milliseconds=rng.randint(0, 2500))
            samples.append([uuid.UUID(cid), at, "http", up, 12.5, "controller"])
            if rng.random() < 0.01:  # a second sample at the same instant
                samples.append([uuid.UUID(cid), at, "http", rng.randint(0, 1), 12.5, "sensor"])
            ts += timedelta(seconds=interval)
        if i % 4:
            changes.append([uuid.UUID(cid), start - timedelta(hours=6), "http", "", rng.choice(["up", "down"]), "", 0])
        t = start
        while (t := t + timedelta(minutes=rng.randint(30, 60 * 48))) < now:
            changes.append([uuid.UUID(cid), t, "http", "", rng.choice(STATES), "", 0])
    client.insert("zenplus.service_metrics", samples,
                  column_names=["service_check_id", "timestamp", "check_type", "is_up", "response_ms", "poller_id"])
    client.insert("zenplus.service_status_log", changes,
                  column_names=["service_check_id", "timestamp", "check_type", "old_status", "new_status",
                                "reason", "duration_sec"])
    return checks, len(samples)


def close(a, b):
    if a is None or b is None:
        return a is b
    return abs(a - b) <= max(1e-6, 1e-9 * abs(a))


def compare(client, checks, start, end, zone) -> tuple[int, int, float, float]:
    exact_ch, runs_ch = Counting(client), Counting(client)
    t0 = time.monotonic()
    exact = {cid: (seg, obs) for cid, seg, _n, obs in availability.read_fleet_segments(exact_ch, checks, start, end)}
    t1 = time.monotonic()
    runs = {cid: (seg, obs) for cid, seg, _n, obs
            in availability.read_fleet_confirmed_runs(runs_ch, checks, start, end)}
    t2 = time.monotonic()
    assert exact.keys() == runs.keys() == checks.keys()
    for cid, (segments, observed) in exact.items():
        run_segments, run_observed = runs[cid]
        assert observed == run_observed, cid
        if zone is None:
            a = availability.summarize(segments, observed, end)
            b = availability.summarize(run_segments, observed, end)
            for key in ("uptime_pct", "covered_sec", "total_downtime_sec"):
                assert close(a[key], b[key]), (cid, key, a[key], b[key])
            continue
        days = availability.daily_summaries(segments, observed, end, zone)
        run_days = availability.daily_summaries(run_segments, observed, end, zone)
        assert [d["date"] for d in days] == [d["date"] for d in run_days], cid
        for a, b in zip(days, run_days):
            for key in ("uptime_pct", "covered_sec", "downtime_sec"):
                assert close(a[key], b[key]), (cid, a["date"], key, a[key], b[key])
    return exact_ch.rows, runs_ch.rows, t1 - t0, t2 - t1


def scenario(image: str, label: str) -> None:
    import clickhouse_connect
    work = Path(tempfile.mkdtemp(prefix="ch-runs-"))
    data, backups, config = work / "data", work / "backups", work / "config"
    for d in (data, backups, config):
        d.mkdir()
        d.chmod(0o777)
    for name in ("zenplus_logging.xml", "zenplus_profile.xml"):
        shutil.copy(ROOT / "docker" / "clickhouse" / name, config / name)
    try:
        harness.start(image, data, backups, config)
        harness.query((ROOT / "scripts" / "init-clickhouse.sql").read_text())
        client = clickhouse_connect.get_client(host="127.0.0.1", port=8123, username="default",
                                               password=harness.PASSWORD)
        version = client.query("SELECT version()").result_rows[0][0]
        now = datetime.now(timezone.utc).replace(microsecond=0)
        checks, inserted = seed(client, random.Random(label), now)
        for zone_name in ("Asia/Riyadh", "America/New_York"):
            zone = ZoneInfo(zone_name)
            start = (now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
                     - timedelta(days=29)).astimezone(timezone.utc)
            exact_rows, run_rows, exact_s, run_s = compare(client, checks, start, now, zone)
            assert run_rows * 10 < exact_rows, (run_rows, exact_rows)
            print(f"[{label}] 30-day bars ({zone_name}) match: {exact_rows} sample rows in {exact_s:.2f} s "
                  f"-> {run_rows} run rows in {run_s:.2f} s", flush=True)
        compare(client, checks, now - timedelta(hours=24), now, None)
        client.close()
        print(f"OK {label}: {version}: run reader equals the per-sample reader over {inserted} samples", flush=True)
    finally:
        harness.stop()
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    path = json.loads((ROOT / "scripts" / "clickhouse-upgrade-path.json").read_text())
    image = path["image"]
    step = next(s for s in path["steps"] if s["series"] == "25.3")
    scenario(f"{image}:{path['from']['tag']}", path["from"]["series"])
    scenario(f"{image}@{step['digest']}", step["series"])
    print("PASSED: Services list run query on " + ", ".join([path["from"]["series"], step["series"]]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
