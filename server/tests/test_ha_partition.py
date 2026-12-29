"""Quorum boundaries, pinned cache backends and transient writer failure."""
import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException


def test_agent_lease_retry_waits_for_ha_cache_recovery(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from app.services import collector_origin, sensor_rate_limit as quota

    clock = SimpleNamespace(now=10.0)
    monkeypatch.setenv("ZENPLUS_HA_NODE", "a")
    monkeypatch.setattr(quota, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(quota, "_redis_disabled_until", 0)
    monkeypatch.setattr(quota, "_buckets", quota.defaultdict(quota.deque))
    cache = SimpleNamespace(incrby=AsyncMock(side_effect=TimeoutError()), set=AsyncMock())
    monkeypatch.setattr(quota, "_redis", cache)

    async def scenario():
        sid = uuid4()
        await quota.enforce_sensor_quota("collector-control", str(sid), amount=1, limit=180)
        with pytest.raises(HTTPException) as refused:
            await collector_origin.register(sid, 1, "fixture")
        assert refused.value.status_code == 503
        cache.set.assert_not_awaited()
        delay = int((refused.value.headers or {}).get("Retry-After", "0"))
        assert quota._redis_disabled_until - clock.now <= delay < 7
        clock.now += delay
        await collector_origin.register(sid, 1, "fixture")
        cache.set.assert_awaited_once()
        cache.set.side_effect = TimeoutError()
        with pytest.raises(HTTPException) as failed:
            await collector_origin.register(sid, 1, "fixture")
        assert failed.value.status_code == 503
        assert failed.value.headers["Retry-After"] == str(delay)
        monkeypatch.delenv("ZENPLUS_HA_NODE")
        with pytest.raises(HTTPException) as standalone:
            await collector_origin.register(sid, 1, "fixture")
        assert standalone.value.status_code == 503 and not standalone.value.headers

    asyncio.run(scenario())


def test_cache_route_needs_matching_election_and_quorum(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "appliance/ha"))
    import cache_proxy
    peers = ("192.0.2.1", "192.0.2.2")
    r = {"ip": peers[0], "port": "6379", "flags":"master", "quorum":"2",
         "runid":"1"*40, "last-ok-ping-reply":"12", "config-epoch":"5"}
    report = {"voters":2, "quorum":True, "seen":100}
    good = {"a":r, "b":r, "c":None}
    assert cache_proxy.election(good, peers, report, 101) == (peers[0], 5, "1"*40)
    for patch in [{"flags":"master,s_down"}, {"config-epoch":"6"}, {"ip":peers[1]},
                  {"runid":"2"*40}, {"last-ok-ping-reply":"3000"}]:
        with pytest.raises(RuntimeError):
            cache_proxy.election(good | {"b":r | patch}, peers, report, 101)
    for patch in [{"quorum":False}, {"voters":1}, {"seen":87}, {"seen":102}]:
        with pytest.raises(RuntimeError):
            cache_proxy.election(good, peers, report | patch, 101)
    template = "listen cache\n  server a 192.0.2.1:6379 check\n  server b 192.0.2.2:6379 check\n"
    assert cache_proxy.pinned(template, peers[0]) == template.split("  server b")[0]
    with pytest.raises(RuntimeError):
        cache_proxy.pinned(template, "192.0.2.3")


def test_return_fence_rejects_active_clients_or_unknown_databases(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "appliance/ha"))
    import stage_migration as stage
    namespace = "zstage_" + "b"*32
    calls = []
    def inspect(database, sql):
        calls.append(sql)
        return "f"
    monkeypatch.setattr(stage, "pg", inspect)
    for name in ["zenplus", "postgres", "zstage_", namespace+";"]:
        with pytest.raises(ValueError, match="rehearsal namespaces"):
            stage.check_fence(name)
    assert not calls
    with pytest.raises(ValueError, match="drained clients"):
        stage.check_fence(namespace)
    assert "pg_prepared_xacts" in calls[0] and "datconnlimit=0" in calls[0]
    monkeypatch.setattr(stage, "pg", lambda *a: "t")
    stage.check_fence(namespace)


def test_ha_writer_response_is_retryable_without_replaying_mutations(monkeypatch):
    from app.core import database as db
    from app.services import sensor_rate_limit as quota
    monkeypatch.setenv("ZENPLUS_HA_NODE","a")
    monkeypatch.setenv("ZENPLUS_HA_DATABASE_HOSTS","a,b,c")
    monkeypatch.setattr(quota.time,"monotonic",lambda:10)
    assert quota._retry_at() == 11

    async def error(exc):
        gen = db.get_db()
        await anext(gen)
        await gen.athrow(exc)

    with pytest.raises(HTTPException) as result:
        asyncio.run(error(db.WriterUnavailable()))
    assert result.value.status_code == 503
    assert result.value.headers["Retry-After"] == "3"
    with pytest.raises(ValueError):
        asyncio.run(error(ValueError()))
    monkeypatch.delenv("ZENPLUS_HA_NODE")
    assert quota._retry_at() == 40
    with pytest.raises(db.WriterUnavailable):
        asyncio.run(error(db.WriterUnavailable()))
