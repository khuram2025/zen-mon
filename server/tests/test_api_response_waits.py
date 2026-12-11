"""Shared waits that made unrelated API requests slow (December 2026 field test).

* ThreadedClickHouse runs each call in a worker thread with that thread's own
  client, so the event loop keeps serving other requests meanwhile;
* the 30-day service bars share one history scan among concurrent requests;
* NetFlow queries use NetFlow's own pools (page vs background), never the
  default executor every other blocking call shares;
* the loop watchdog reports a stall with the blocking stack, and a backlog.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.core import database
from app.core import loop_watchdog as lw


# ── ThreadedClickHouse ───────────────────────────────────────────────────────

def test_threaded_clickhouse_runs_off_the_loop_with_a_thread_client():
    loop_thread = threading.get_ident()
    seen = []

    class Client:
        def query(self, sql, parameters=None):
            seen.append((threading.get_ident(), sql, parameters))
            time.sleep(0.2)
            return "rows"

    def getter():
        # The getter is called in the worker thread, so a thread-local
        # factory hands out that thread's own session.
        seen.append(("getter", threading.get_ident()))
        return Client()

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        t = asyncio.create_task(ticker())
        out = await database.ThreadedClickHouse(getter).query("SELECT 1", parameters={"a": 1})
        t.cancel()
        return out, ticks

    out, ticks = asyncio.run(main())
    assert out == "rows"
    assert ticks >= 5, "the event loop must keep running while ClickHouse answers"
    getter_thread = seen[0][1]
    assert getter_thread != loop_thread and seen[1][0] == getter_thread
    assert seen[1][1:] == ("SELECT 1", {"a": 1})


def test_threaded_clickhouse_insert_and_command_and_errors():
    calls = []

    class Client:
        def insert(self, table, rows, column_names=None):
            calls.append(("insert", table, rows, column_names))

        def command(self, sql):
            raise RuntimeError("boom")

    ch = database.ThreadedClickHouse(lambda: Client())
    asyncio.run(ch.insert("t", [[1]], column_names=["a"]))
    assert calls == [("insert", "t", [[1]], ["a"])]
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(ch.command("SYSTEM FLUSH LOGS"))


# ── 30-day bars: one scan for concurrent requests ────────────────────────────

def test_closed_days_concurrent_requests_share_one_scan(monkeypatch):
    from app.services import service_check_service as svc

    scans = []
    gate = threading.Event()

    def slow_collect(checks, maintenance, start, end, zone):
        scans.append(threading.get_ident())
        gate.wait(5)
        return {"c1": [{"day": "2026-12-10"}]}

    monkeypatch.setattr(svc, "_collect_confirmed", slow_collect)
    monkeypatch.setattr(svc, "_closed_days_cache", {})
    monkeypatch.setattr(svc, "_closed_days_inflight", {})
    maint_reads = []

    async def maintenance_for():
        maint_reads.append(1)
        return {}

    end = datetime(2026, 12, 11, tzinfo=timezone.utc)
    start = end - timedelta(days=29)
    key = ("k",)

    async def main():
        reqs = [asyncio.create_task(svc._closed_days(key, {"c1": (None, 60)}, maintenance_for,
                                                     start, end, timezone.utc)) for _ in range(5)]
        await asyncio.sleep(0.1)
        gate.set()
        return await asyncio.gather(*reqs)

    results = asyncio.run(main())
    assert len(scans) == 1, "concurrent requests must share one history scan"
    assert all(r == {"c1": [{"day": "2026-12-10"}]} for r in results)
    assert key in svc._closed_days_cache and not svc._closed_days_inflight
    assert len(maint_reads) == 1


def test_closed_days_failed_scan_is_not_cached_and_is_retried(monkeypatch):
    from app.services import service_check_service as svc

    attempts = []

    def flaky(checks, maintenance, start, end, zone):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("clickhouse down")
        return {"c1": []}

    monkeypatch.setattr(svc, "_collect_confirmed", flaky)
    monkeypatch.setattr(svc, "_closed_days_cache", {})
    monkeypatch.setattr(svc, "_closed_days_inflight", {})

    async def maintenance_for():
        return {}

    end = datetime(2026, 12, 11, tzinfo=timezone.utc)
    args = (("k2",), {"c1": (None, 60)}, maintenance_for, end - timedelta(days=2), end, timezone.utc)
    with pytest.raises(RuntimeError):
        asyncio.run(svc._closed_days(*args))
    assert not svc._closed_days_cache and not svc._closed_days_inflight
    assert asyncio.run(svc._closed_days(*args)) == {"c1": []}
    assert len(attempts) == 2


# ── NetFlow pools ────────────────────────────────────────────────────────────

def test_netflow_queries_use_netflow_pools_and_keep_request_context(monkeypatch):
    from app.api.v1.netflow import common as C

    var = contextvars.ContextVar("probe", default=None)
    seen = []

    def fake_run_sync(sql, params, budget_s, query_id, label):
        seen.append((threading.current_thread().name, var.get(), budget_s))
        return "ok"

    monkeypatch.setattr(C, "_run_sync", fake_run_sync)

    async def main():
        var.set("request-ctx")
        page = await C.run_query("SELECT 1", label="t-page")
        background = await C.run_query("SELECT 1", label="t-bg", budget_s=C.BUDGET_BACKGROUND)
        return page, background

    assert asyncio.run(main()) == ("ok", "ok")
    (page_thread, page_ctx, _), (bg_thread, bg_ctx, _) = seen
    assert page_thread.startswith("netflow-interactive") and page_ctx == "request-ctx"
    assert bg_thread.startswith("netflow-background") and bg_ctx == "request-ctx"
    assert C._nf_pool(C.BUDGET_INTERACTIVE)._max_workers == C.NF_INTERACTIVE_THREADS
    assert C._nf_pool(C.BUDGET_EXPORT)._max_workers == C.NF_BACKGROUND_THREADS


def test_netflow_query_waiting_past_its_budget_times_out(monkeypatch):
    from app.api.v1.netflow import common as C

    monkeypatch.setattr(C, "_BUDGET_GRACE_S", 0.0)
    monkeypatch.setattr(C, "_run_sync", lambda *a: time.sleep(0.5))
    monkeypatch.setattr(C, "_kill_query", lambda qid: None)

    async def main():
        token = C._META.set(C.QueryMeta(route="/t"))
        try:
            await C.run_query("SELECT sleep(1)", budget_s=0.05, label="t-timeout")
        finally:
            C._META.reset(token)

    with pytest.raises(C.NetflowError) as err:
        asyncio.run(main())
    assert err.value.status_code == 504


# ── Loop watchdog ────────────────────────────────────────────────────────────

def test_watchdog_logs_a_stall_once_with_the_stack_and_the_resume(caplog):
    loop = asyncio.new_event_loop()
    try:
        dog = lw.LoopWatchdog(loop, stall_s=1.0)
        dog._last_beat = 100.0
        with caplog.at_level(logging.WARNING, logger="zenplus.loop_watchdog"):
            dog.check(now=100.5)            # within the limit: quiet
            dog.check(now=101.5)            # stalled: one warning with a stack
            dog.check(now=103.0)            # still the same stall: no repeat
            dog._last_beat = 104.0
            dog.check(now=104.1)            # resumed
        msgs = [r.getMessage() for r in caplog.records]
        assert len(msgs) == 2, msgs
        assert "blocked for 1.5 s" in msgs[0] and "Loop thread is running" in msgs[0]
        assert "resumed after a 4.0 s stall" in msgs[1]
    finally:
        loop.close()


def test_watchdog_reports_a_lasting_thread_pool_backlog(caplog, monkeypatch):
    loop = asyncio.new_event_loop()
    try:
        dog = lw.LoopWatchdog(loop)
        backlog = {"v": (20, 8)}
        monkeypatch.setattr(lw, "default_pool_backlog", lambda _loop: backlog["v"])
        with caplog.at_level(logging.WARNING, logger="zenplus.loop_watchdog"):
            for now in (1000.1, 1003.0, 1005.2, 1010.0):   # held 0, 2.9, 5.1 (reported), 9.9 s (rate limited)
                dog._last_beat = now                       # the loop itself is fine
                dog.check(now=now)
        msgs = [r.getMessage() for r in caplog.records]
        assert len(msgs) == 1 and "20 jobs queued for 8 threads" in msgs[0]
    finally:
        loop.close()


def test_watchdog_heartbeat_runs_on_a_live_loop():
    async def main():
        dog = lw.LoopWatchdog(asyncio.get_running_loop(), beat_s=0.01)
        dog.start()
        try:
            before = dog._last_beat
            await asyncio.sleep(0.05)
            assert dog._last_beat > before
        finally:
            dog.stop()

    asyncio.run(main())
