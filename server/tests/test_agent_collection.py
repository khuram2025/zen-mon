"""Agent collection coverage (NemesIIS response plan, Phase 0; app.services.agent_collection).

Unit tests for what one results batch says about each collector and how each
collector is judged, plus disposable-PostgreSQL tests (pg_fixture, never the
appliance database) for migrate-220's enrolment trigger, the collector state
writer, server health reasons and the Agent Fleet API.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.services import agent_collection as ac

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


# ── What a batch says ────────────────────────────────────────────────────────

def test_a_batch_names_the_collectors_whose_data_it_carries():
    seen = ac.observe({"cpu": [{}], "process": [{}], "event_detail": [{}], "filesystem": []},
                      {"software": [], "services": []}, None)
    assert {c: o.received for c, o in seen.items()} == {
        "metrics": True, "processes": True, "services": True, "events": True, "inventory": True}
    # A batch with none of a collector's data and no error for it leaves it out (it was not due).
    assert ac.observe({"agent_health": [{}]}, None, None) == {}
    assert set(ac.observe({"service_state": [{}]}, None, None)) == {"services"}


def test_agent_errors_map_to_their_collector():
    seen = ac.observe({}, None, {"collector_errors": {
        "event_log:System:error": "The RPC server is unavailable.",
        "event_log": "Access is denied.",
        "disk_io": "PDH failure",
        "cpu_inventory_wmi": "WMI timeout",
        "something_new": "ignored: no collector we know",
    }})
    assert set(seen) == {"events", "metrics", "inventory"}
    assert seen["events"].errors == ("System (error): The RPC server is unavailable.", "Access is denied.")
    assert not seen["events"].received
    assert seen["metrics"].errors == ("PDH failure",)


def test_event_collection_query_errors_are_one_line_per_channel():
    inventory = {"event_collection": {"queries": [
        {"channel": "System", "error": "RPC server unavailable"},
        {"channel": "Security", "error": "Access is denied."},
        {"channel": "Application"},
    ]}}
    # The agent also reported the System read error itself: no second line for that channel.
    seen = ac.observe({}, inventory, {"collector_errors": {"event_log:System": "RPC server unavailable"}})
    assert seen["events"].received
    assert seen["events"].errors == ("System: RPC server unavailable", "Security: Access is denied.")


# ── Judging ──────────────────────────────────────────────────────────────────

def _state(**kw):
    return {"last_received_at": None, "error": None, "error_since": None, **kw}


def test_each_collector_is_judged():
    states = {
        "metrics": _state(last_received_at=NOW - timedelta(seconds=40)),
        "processes": _state(last_received_at=NOW - timedelta(hours=2)),
        "events": _state(last_received_at=NOW - timedelta(minutes=1), error="System: RPC server unavailable",
                         error_since=NOW - timedelta(hours=3)),
        "inventory": _state(last_received_at=NOW - timedelta(hours=3)),
    }
    out = {e["collector"]: e for e in ac.assess(states, {"feature_flags": {"service_state": False}},
                                                 NOW - timedelta(seconds=20), NOW)}
    assert {c: e["state"] for c, e in out.items()} == {
        "metrics": "ok", "processes": "late", "services": "off", "events": "error", "inventory": "ok"}
    assert ac.minutes_failing(out["events"], NOW) == 180
    assert ac.minutes_failing(out["processes"], NOW) == 120
    assert ac.minutes_failing(out["metrics"], NOW) == 0
    assert [e["collector"] for e in ac.problems(out.values())] == ["processes", "events"]
    assert ac.reason(out["events"], NOW) == "Windows events: collection error (System: RPC server unavailable)"
    assert ac.reason(out["processes"], NOW) == "Processes: no data for 120 minutes while the agent is online"


def test_never_delivered_and_silent_agents_are_not_late():
    states = {"processes": _state(last_received_at=NOW - timedelta(hours=2))}
    # Heartbeat silent: availability rules own it, nothing is late.
    out = {e["collector"]: e["state"] for e in ac.assess(states, None, NOW - timedelta(minutes=10), NOW)}
    assert out["processes"] == "ok" and out["events"] == "none"
    # The collect_* alias wins over the plain flag, as on the agent.
    flags = {"feature_flags": {"event_log": True, "collect_event_log": False}}
    out = {e["collector"]: e["state"] for e in ac.assess({}, flags, NOW, NOW)}
    assert out["events"] == "off"


def test_horizons_follow_the_policy():
    assert ac.late_after_s("metrics", None) == 600                     # floor
    assert ac.late_after_s("metrics", {"metric_interval_s": 300, "upload_interval_s": 300}) == 1800
    assert ac.late_after_s("services", None) == 1800
    assert ac.late_after_s("events", {"cardinality_limits": '{"event_interval_s": 600}'}) == 3 * 660
    assert ac.late_after_s("inventory", None) == 25 * 3600 + 60


def test_enrolment_and_versions():
    base = {"status": "enrolling", "revoked_at": None, "authorized_at": NOW - timedelta(hours=1),
            "enrolling_since": NOW - timedelta(minutes=20)}
    assert ac.is_enrolment_stalled(base, NOW)
    assert not ac.is_enrolment_stalled({**base, "enrolling_since": NOW - timedelta(minutes=5)}, NOW)
    assert not ac.is_enrolment_stalled({**base, "authorized_at": None}, NOW)          # awaiting authorization
    assert ac.is_enrolment_stalled({**base, "authorized_at": None, "api_key_hash": "h"}, NOW)
    assert not ac.is_enrolment_stalled({**base, "revoked_at": NOW}, NOW)
    assert not ac.is_enrolment_stalled({**base, "status": "online"}, NOW)
    latest = {"windows": "1.14.4", "linux": "1.15.0"}
    assert ac.version_state("windows", "1.14.3", latest) == "outdated"
    assert ac.version_state("windows", "v1.14.4", latest) == "latest"
    assert ac.version_state("windows", "1.14.10", latest) == "latest"
    assert ac.version_state("macos", "1.0.0", latest) == "unknown"
    assert ac.version_state("linux", None, latest) == "unknown"


# ── PostgreSQL ───────────────────────────────────────────────────────────────

@contextlib.asynccontextmanager
async def session(db):
    engine = create_async_engine(db.url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            yield s
    finally:
        await engine.dispose()


def add_agent_server(db, name="web-01", ip="192.0.2.21", status="online", version="1.14.4", platform="windows"):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode) "
                        "VALUES ($1, $1, $2, 'agent') RETURNING id", name, ip))
    aid = str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
        "last_heartbeat_at) VALUES ($1, $2, $3, $4, $5, $6, now(), now()) RETURNING id",
        f"uid-{name}", sid, name, platform, version, status))
    return sid, aid


def test_enrolling_since_follows_every_enrolment_step(pg_db):
    db = pg_db
    aid = str(db.scalar("INSERT INTO agents (agent_uid, status) VALUES ('uid-new', 'enrolling') RETURNING id"))
    first = db.scalar("SELECT enrolling_since FROM agents WHERE id = $1", aid)
    assert first is not None
    db.execute("UPDATE agents SET enrolling_since = now() - interval '1 hour' WHERE id = $1", aid)
    # A heartbeat-style update leaves it alone; authorization is a new step.
    db.execute("UPDATE agents SET hostname = 'h' WHERE id = $1", aid)
    assert db.scalar("SELECT enrolling_since < now() - interval '50 minutes' FROM agents WHERE id = $1", aid)
    db.execute("UPDATE agents SET authorized_at = now() WHERE id = $1", aid)
    assert db.scalar("SELECT enrolling_since > now() - interval '1 minute' FROM agents WHERE id = $1", aid)
    db.execute("UPDATE agents SET status = 'online' WHERE id = $1", aid)
    assert db.scalar("SELECT enrolling_since FROM agents WHERE id = $1", aid) is None
    db.execute("UPDATE agents SET status = 'enrolling' WHERE id = $1", aid)
    assert db.scalar("SELECT enrolling_since FROM agents WHERE id = $1", aid) is not None


@pytest.mark.asyncio
async def test_recorded_state_reaches_health_reasons(pg_db):
    db = pg_db
    sid, _ = add_agent_server(db)
    async with session(db) as s:
        await ac.record(s, sid, ac.observe({"cpu": [{}], "event_detail": [{}]}, None,
                                           {"collector_errors": {"event_log:System": "RPC server unavailable"}}))
        await s.commit()
    rows = {r[0]: r[1:] for r in db.query(
        "SELECT collector, last_received_at IS NOT NULL, error, error_since IS NOT NULL "
        "FROM agent_collector_state WHERE server_id = $1", sid)}
    assert rows == {"metrics": (True, None, False), "events": (True, "System: RPC server unavailable", True)}
    since = db.scalar("SELECT error_since FROM agent_collector_state WHERE collector = 'events'")

    # The error persists across batches with the same start; a batch without the
    # collector's data changes nothing; data without an error clears it.
    async with session(db) as s:
        await ac.record(s, sid, ac.observe({}, None, {"collector_errors": {"event_log:System": "RPC server unavailable"}}))
        await ac.record(s, sid, ac.observe({"cpu": [{}]}, None, None))
        await s.commit()
    assert db.scalar("SELECT error_since FROM agent_collector_state WHERE collector = 'events'") == since

    from app.services.server_health_service import compute_server_health
    async with session(db) as s:
        _, reasons, issues = await compute_server_health(s, sid, {})
    assert "Windows events: collection error (System: RPC server unavailable)" in reasons
    assert {"level": "warning", "reason": "Windows events: collection error (System: RPC server unavailable)",
            "dedupe": "collection:events"} in issues

    async with session(db) as s:
        await ac.record(s, sid, ac.observe({"event_detail": [{}]}, None, None))
        await s.commit()
    assert db.scalar("SELECT error FROM agent_collector_state WHERE collector = 'events'") is None
    async with session(db) as s:
        _, reasons, _ = await compute_server_health(s, sid, {})
    assert not any(r.startswith("Windows events") for r in reasons)


def test_fleet_counts_and_filters_coverage(pg_db):
    db = pg_db
    for version in ("1.14.4", "1.14.10-rc1", "1.9.9"):
        db.execute("INSERT INTO agent_packages (platform, arch, version, channel, file_name, file_size, sha256, "
                   "download_path) VALUES ('windows', 'amd64', $1, $2, 'a.msi', 1, repeat('0', 64), '/x')",
                   version, "beta" if "rc" in version else "stable")
    ok_sid, ok = add_agent_server(db, "web-01", "192.0.2.21")
    old_sid, old = add_agent_server(db, "web-02", "192.0.2.22", version="1.14.3")
    stuck = str(db.scalar("INSERT INTO agents (agent_uid, hostname, platform, status, authorized_at) "
                          "VALUES ('uid-stuck', 'stuck', 'windows', 'enrolling', now()) RETURNING id"))
    pending = str(db.scalar("INSERT INTO agents (agent_uid, hostname, platform, status) "
                            "VALUES ('uid-pending', 'pending', 'windows', 'enrolling') RETURNING id"))
    db.execute("UPDATE agents SET enrolling_since = now() - interval '2 hours' WHERE id IN ($1, $2)", stuck, pending)
    db.execute("INSERT INTO agent_collector_state (server_id, collector, last_received_at, error, error_since) "
               "VALUES ($1, 'events', now(), 'Security: Access is denied.', now() - interval '1 hour')", old_sid)
    db.execute("INSERT INTO agent_collector_state (server_id, collector, last_received_at) "
               "VALUES ($1, 'metrics', now())", ok_sid)

    with api_client(db, role="admin") as c:
        body = c.get("/api/v1/agent-fleet").json()
        summary = body["summary"]
        assert (summary["enrolment_stalled"], summary["outdated"], summary["collection_problems"]) == (1, 1, 1)
        assert summary["latest_versions"] == {"windows": "1.14.4"}
        rows = {r["id"]: r for r in body["items"]}
        assert rows[stuck]["enrolment_stalled"] and not rows[pending]["enrolment_stalled"]
        assert rows[old]["version_state"] == "outdated" and rows[old]["latest_version"] == "1.14.4"
        assert rows[ok]["version_state"] == "latest"
        events = next(e for e in rows[old]["collectors"] if e["collector"] == "events")
        assert events["state"] == "error" and events["error"] == "Security: Access is denied."

        ids = lambda **p: {r["id"] for r in c.get("/api/v1/agent-fleet", params=p).json()["items"]}  # noqa: E731
        assert ids(status="stalled") == {stuck}
        assert ids(version="outdated") == {old}
        assert ids(collection="problem") == {old}

        detail = c.get(f"/api/v1/agent-fleet/{old}").json()
        assert detail["version_state"] == "outdated" and detail["clock_skew_at"] is None
        assert any(e["state"] == "error" for e in detail["collectors"])
