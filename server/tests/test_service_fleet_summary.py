"""Service checks list headline figures: fleet response and probe intervals in /summary,
and where each latest probe ran. No database or ClickHouse: small fakes only."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.service_check import ServiceCheck
from app.services import service_check_service
from app.services.service_check_service import fleet_response_summary

UTC = timezone.utc
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def check(name, **kw):
    base = dict(id=uuid4(), name=name, check_type="http", target_host="h", target_url="https://h/",
                enabled=True, tags=[], check_interval=60, timeout=10, status="up",
                down_check_interval=30, last_check_at=NOW - timedelta(seconds=20), last_response_ms=40.0)
    base.update(kw)
    return ServiceCheck(**base)


def test_median_and_slowest_use_current_working_monitors_only():
    rows = [
        check("a", last_response_ms=31.0),
        check("b", last_response_ms=44.0),
        check("c", last_response_ms=320.0),
        check("d", last_response_ms=218.0),
        # Down: its last response is not a working service's response time.
        check("down", status="down", last_response_ms=5.0),
        # Stale evidence (3 * 60 + 10 + 60 = 250 s): not a current reading.
        check("stale", last_check_at=NOW - timedelta(seconds=600), last_response_ms=999.0),
        # Paused monitors are left out entirely, intervals included.
        check("paused", enabled=False, last_response_ms=1.0, check_interval=300),
        check("never", last_response_ms=None, check_interval=30),
    ]
    out = fleet_response_summary(rows, NOW)
    assert out["response_sample_count"] == 4
    assert out["response_median_ms"] == pytest.approx((44.0 + 218.0) / 2)
    assert [(s["name"], s["response_ms"]) for s in out["response_slowest"]] == [("c", 320.0), ("d", 218.0)]
    assert out["check_intervals"] == [{"interval_sec": 60, "count": 6}, {"interval_sec": 30, "count": 1}]


def test_no_reading_is_none_not_zero():
    out = fleet_response_summary([check("x", status="down"), check("y", last_response_ms=None)], NOW)
    assert out["response_median_ms"] is None
    assert out["response_sample_count"] == 0
    assert out["response_slowest"] == []


def test_summary_carries_fleet_figures(monkeypatch):
    rows = [check("a", last_response_ms=10.0), check("b", last_response_ms=30.0)]

    class Res:
        def __init__(self, data):
            self.data = data

        def all(self):
            return self.data

        def scalar(self):
            return 0

        def scalars(self):
            return SimpleNamespace(all=lambda: self.data)

    class DB:
        def __init__(self):
            self.calls = 0

        async def execute(self, stmt, params=None):
            self.calls += 1
            if self.calls == 1:
                return Res([(True, "up", 2)])
            sql = str(stmt)
            if "count(" in sql.lower():
                return Res([])
            return Res(rows)

    async def no_maintenance(db):
        return set()
    monkeypatch.setattr(service_check_service, "active_maintenance_check_ids", no_maintenance)
    monkeypatch.setattr(service_check_service, "_utcnow", lambda: NOW)
    out = asyncio.run(service_check_service.get_service_check_summary(DB(), visible_tags=None))
    assert (out.up, out.active) == (2, 2)
    assert out.response_median_ms == pytest.approx(20.0)
    assert [s.name for s in out.response_slowest] == ["b", "a"]
    assert [(i.interval_sec, i.count) for i in out.check_intervals] == [(60, 2)]


def test_summary_survives_a_failing_fleet_query(monkeypatch):
    class DB:
        def __init__(self):
            self.calls = 0

        async def execute(self, stmt, params=None):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(all=lambda: [(True, "up", 1)])
            if "count(" in str(stmt).lower():
                return SimpleNamespace(scalar=lambda: 0)
            raise RuntimeError("boom")

    async def no_maintenance(db):
        return set()
    monkeypatch.setattr(service_check_service, "active_maintenance_check_ids", no_maintenance)
    out = asyncio.run(service_check_service.get_service_check_summary(DB(), visible_tags=None))
    assert out.up == 1
    assert out.response_median_ms is None and out.response_slowest == [] and out.check_intervals == []


def test_latest_probes_report_where_they_ran(monkeypatch):
    from app.services import service_metric_service

    class CH:
        def query(self, sql, parameters=None):
            return SimpleNamespace(result_rows=[
                (NOW, 12.0, 1, 200, None, None, None, "api-test"),
                (NOW - timedelta(minutes=1), 11.0, 1, 200, None, None, None, "poller-07"),
                (NOW - timedelta(minutes=2), 10.0, 1, 200, None, None, None, "sensor-abc"),
            ])

    monkeypatch.setenv("POLLER_ID", "poller-07")
    out = service_metric_service.get_latest_probes(uuid4(), 6, client=CH())
    assert [p.source for p in out] == ["api-test", "central", "sensor-abc"]
    assert [p.manual for p in out] == [True, False, False]
