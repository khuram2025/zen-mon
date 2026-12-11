"""The Services list reads raw samples merged into runs (read_fleet_confirmed_runs)
instead of one row per probe. Its totals and calendar bars must equal those of
the per-sample reader (read_fleet_segments) for the same history: gaps, probe
failures, duplicate samples, state changes, maintenance, creation inside the
window and rollups beyond raw retention.

The fake below answers the run query the way _RAW_RUNS_SQL is written; the
real query is checked against ClickHouse by
scripts/dev/clickhouse-upgrade/fleet_runs_test.py (CI).
"""
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services.service_availability import (
    _RAW_RUNS_SQL, daily_summaries, read_fleet_confirmed_runs, read_fleet_segments, summarize,
)

NOW = datetime.now(timezone.utc).replace(microsecond=0)
STATES = ["up", "down", "warning", "degraded", "unknown", "paused"]


def _when(value):
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


class History:
    """Answers the four fleet queries from in-memory samples and state changes."""

    def __init__(self, samples, events):
        self.samples, self.events = samples, events  # cid -> [(ts, is_up)], cid -> [(ts, status)]
        self.calls, self.rows_returned = [], 0

    def query(self, sql, parameters):
        self.calls.append(sql)
        ids, lo, hi = parameters["ids"], _when(parameters["f"]), _when(parameters["t"])
        rows = []
        for cid in ids:
            if sql == _RAW_RUNS_SQL:
                rows += self._runs(cid, lo, hi, timedelta(milliseconds=parameters["grace_ms"]))
            elif "service_metrics_5m" in sql:
                rows += self._rollups(cid, lo, hi)
            elif "service_metrics" in sql:
                rows += [(cid, ts, up, n) for ts, up, n in self._grouped(cid, lo, hi)]
            elif "timestamp < %(f)s" in sql:
                rows += [(cid, ts, s) for ts, s in [e for e in self.events.get(cid, []) if e[0] < lo][-1:]]
            else:
                rows += [(cid, ts, s) for ts, s in self.events.get(cid, []) if lo <= ts < hi]
        self.rows_returned += len(rows)
        return SimpleNamespace(result_rows=rows)

    def _grouped(self, cid, lo, hi):
        by_ts = {}
        for ts, up in self.samples.get(cid, []):
            if lo <= ts < hi:
                by_ts.setdefault(ts, []).append(up)
        return [(ts, min(ups), len(ups)) for ts, ups in sorted(by_ts.items())]

    def _runs(self, cid, lo, hi, grace):
        runs = []
        prev = None
        for ts, up, _n in self._grouped(cid, lo, hi):
            if prev is None or ts > prev[0] + grace or up != prev[1]:
                runs.append([cid, ts, ts, up])
            runs[-1][2] = ts
            prev = (ts, up)
        return [tuple(r) for r in runs]

    def _rollups(self, cid, lo, hi):
        buckets = {}
        for ts, up in self.samples.get(cid, []):
            bucket = ts.replace(minute=ts.minute - ts.minute % 5, second=0, microsecond=0)
            if lo <= bucket < hi:
                buckets.setdefault(bucket, []).append(up)
        return [(cid, b, sum(v) / len(v), len(v)) for b, v in sorted(buckets.items())]


def _history(rng, checks, start, end):
    samples, events = {}, {}
    for cid, (_created, interval) in checks.items():
        rows, ts = [], start - timedelta(seconds=interval * rng.randint(0, 3))
        while ts < end:
            roll = rng.random()
            if roll < 0.01:  # an ingestion gap of up to a few hours
                ts += timedelta(seconds=rng.randint(3, 400) * interval)
                continue
            up = 0 if rng.random() < (0.3 if roll > 0.97 else 0.03) else 1
            jitter = timedelta(milliseconds=rng.randint(0, 2500))
            rows.append((ts + jitter, up))
            if rng.random() < 0.02:  # a second sample at the same instant (another poller)
                rows.append((ts + jitter, rng.randint(0, 1)))
            ts += timedelta(seconds=interval)
        samples[cid] = rows
        changes = []
        if rng.random() < 0.7:
            changes.append((start - timedelta(hours=rng.randint(1, 48)), rng.choice(["up", "down"])))
        t = start
        while True:
            t += timedelta(minutes=rng.randint(30, 60 * 72))
            if t >= end:
                break
            changes.append((t, rng.choice(STATES)))
        events[cid] = changes
    return samples, events


def _checks(rng, start, end):
    checks = {}
    for i in range(rng.randint(3, 8)):
        interval = rng.choice([30, 60, 60, 120, 300])
        created = None
        if rng.random() < 0.3:
            created = start + (end - start) * rng.random()
        checks[f"check-{i}"] = (created, interval)
    return checks


def _maintenance(rng, checks, start, end):
    out = {}
    for cid in checks:
        if rng.random() < 0.4:
            lo = start + (end - start) * rng.random()
            out[cid] = [(lo, lo + timedelta(minutes=rng.randint(10, 600)))]
    return out


def _close(a, b):
    if a is None or b is None:
        return a is b
    return a == pytest.approx(b, rel=1e-9, abs=1e-6)


def _same_days(exact, runs):
    assert [d["date"] for d in exact] == [d["date"] for d in runs]
    for e, r in zip(exact, runs):
        for key in ("uptime_pct", "covered_sec", "maintenance_sec", "downtime_sec"):
            assert _close(e[key], r[key]), (e["date"], key, e[key], r[key])


@pytest.mark.parametrize("seed", range(12))
def test_thirty_day_bars_match_per_sample_reader(seed):
    rng = random.Random(seed)
    zone = ZoneInfo(rng.choice(["UTC", "Asia/Riyadh", "America/New_York", "Asia/Kolkata"]))
    end = NOW
    start = (end.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
             - timedelta(days=29)).astimezone(timezone.utc)
    checks = _checks(rng, start, end)
    samples, events = _history(rng, checks, start - timedelta(hours=2), end)
    maintenance = _maintenance(rng, checks, start, end)

    exact_ch, runs_ch = History(samples, events), History(samples, events)
    exact = {cid: (segments, observed) for cid, segments, _n, observed
             in read_fleet_segments(exact_ch, checks, start, end)}
    runs = {cid: (segments, observed) for cid, segments, _n, observed
            in read_fleet_confirmed_runs(runs_ch, checks, start, end)}

    assert exact.keys() == runs.keys() == checks.keys()
    for cid, (segments, observed) in exact.items():
        run_segments, run_observed = runs[cid]
        assert observed == run_observed
        excluded = maintenance.get(cid)
        _same_days(daily_summaries(segments, observed, end, zone, excluded),
                   daily_summaries(run_segments, observed, end, zone, excluded))
        a, b = summarize(segments, observed, end, excluded), summarize(run_segments, observed, end, excluded)
        for key in ("uptime_pct", "covered_sec", "total_downtime_sec", "unknown_sec"):
            assert _close(a[key], b[key]), (cid, key, a[key], b[key])
    # The point of the run reader: a handful of rows instead of every probe.
    assert runs_ch.rows_returned * 5 < exact_ch.rows_returned


@pytest.mark.parametrize("seed", range(6))
def test_day_headline_matches_per_sample_reader(seed):
    rng = random.Random(100 + seed)
    end, start = NOW, NOW - timedelta(hours=24)
    checks = _checks(rng, start, end)
    samples, events = _history(rng, checks, start - timedelta(hours=1), end)
    exact = list(read_fleet_segments(History(samples, events), checks, start, end))
    runs = list(read_fleet_confirmed_runs(History(samples, events), checks, start, end))
    for (cid, segments, _n, observed), (rcid, run_segments, count, _o) in zip(exact, runs):
        assert cid == rcid and count is None
        assert _close(summarize(segments, observed, end)["uptime_pct"],
                      summarize(run_segments, observed, end)["uptime_pct"])


@pytest.mark.parametrize("seed", range(3))
def test_rollups_beyond_raw_retention_are_unchanged(seed):
    rng = random.Random(200 + seed)
    zone = ZoneInfo("Asia/Riyadh")
    end = NOW
    start = (end.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
             - timedelta(days=44)).astimezone(timezone.utc)
    checks = {f"c{i}": (None, 300) for i in range(3)}
    samples, events = _history(rng, checks, start, end)
    exact = list(read_fleet_segments(History(samples, events), checks, start, end))
    runs = list(read_fleet_confirmed_runs(History(samples, events), checks, start, end))
    for (cid, segments, _n, observed), (_c, run_segments, _r, _o) in zip(exact, runs):
        _same_days(daily_summaries(segments, observed, end, zone),
                   daily_summaries(run_segments, observed, end, zone))


def test_first_success_starts_up_only_where_it_happened():
    """With no recorded state, a run of failures stays unknown and Up starts
    at the first successful probe, in the middle of a contiguous stretch."""
    start = NOW - timedelta(hours=2)
    samples = {"a": [(start + timedelta(minutes=i), 0 if i < 10 else 1) for i in range(60)]}
    checks = {"a": (None, 60)}
    [(_cid, segments, _n, _o)] = list(read_fleet_confirmed_runs(History(samples, {}), checks, start, NOW))
    assert segments[0][0] == start + timedelta(minutes=10)
    exact = list(read_fleet_segments(History(samples, {}), checks, start, NOW))[0][1]
    assert summarize(segments, start, NOW) == pytest.approx(summarize(exact, start, NOW))


def test_one_raw_query_per_interval_in_a_group():
    start = NOW - timedelta(hours=1)
    checks = {"a": (None, 60), "b": (None, 60), "c": (None, 300)}
    ch = History({}, {})
    list(read_fleet_confirmed_runs(ch, checks, start, NOW))
    assert sum(sql == _RAW_RUNS_SQL for sql in ch.calls) == 2
    assert not any("min(is_up), count()" in sql for sql in ch.calls)
    exact = History({}, {})
    list(read_fleet_segments(exact, checks, start, NOW))
    assert _RAW_RUNS_SQL not in exact.calls
