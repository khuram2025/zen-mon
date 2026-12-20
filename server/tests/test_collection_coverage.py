"""Collection coverage (NemesIIS response plan, Phase 1 part 2; app.services.collection_coverage).

Unit tests for the heartbeat's collection block, loss counting and each coverage
cell, plus disposable-PostgreSQL tests (pg_fixture, never the appliance
database) for migrate-223: the heartbeat and config endpoints, the coverage API
with its scope, and agent_data_lost rules.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.services import collection_coverage as cc

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
SINCE = "2026-12-10T08:00:00Z"


def block(**kw):
    base = {
        "collectors": {"cpu": {"last_run": "2026-12-10T11:59:30Z", "last_success": "2026-12-10T11:59:30Z",
                               "duration_ms": 12, "runs": 400, "failures": 0}},
        "losses": {"since": SINCE, "payload_too_large": 0, "spool_full": 0, "pruned": 0, "quarantined": 0},
        "missing_channels": [],
        "prerequisites": [{"key": "process_creation_audit", "state": "ok"},
                          {"key": "process_command_line", "state": "missing", "detail": "4688 leaves out the command line"},
                          {"key": "sysmon", "state": "missing"},
                          {"key": "powershell_script_block_logging", "state": "ok"}],
        "time_source": {"source": "dc01.corp.example", "type": "NT5DS", "synchronized": True,
                        "last_sync": "2026-12-10T11:45:00Z"},
        "checked_at": "2026-12-10T11:50:00Z",
    }
    base.update(kw)
    return base


# ── The heartbeat block ──────────────────────────────────────────────────────

def test_validate_status_bounds_and_normalises():
    raw = block(collectors={"cpu": {"last_run": "0001-01-01T00:00:00Z", "duration_ms": -5, "last_error": "x" * 900},
                            "Bad Name": {}, "event_log": "not a dict"},
                prerequisites=[{"key": "sysmon", "state": "missing"}, {"key": "rootkit", "state": "ok"},
                               {"key": "sysmon", "state": "maybe"}],
                missing_channels=["Microsoft-Windows-Sysmon/Operational", "", None],
                time_source={"source": "dc01", "synchronized": "yes"})
    st = cc.validate_status(raw)
    assert set(st["collectors"]) == {"cpu"}
    cpu = st["collectors"]["cpu"]
    assert cpu["last_run"] is None, "Go's zero time is no time"
    assert cpu["duration_ms"] == 0 and len(cpu["last_error"]) == cc.TEXT_MAX
    assert st["prerequisites"] == [{"key": "sysmon", "state": "missing", "detail": None}]
    assert st["missing_channels"] == ["Microsoft-Windows-Sysmon/Operational"]
    assert st["time_source"]["synchronized"] is None, "only a real boolean says synchronized"
    assert st["losses"]["since"] == "2026-12-10T08:00:00+00:00"
    assert cc.validate_status({"collectors": {"x": "y" * (cc.STATUS_MAX_BYTES + 1)}}) is None
    assert cc.validate_status("nope") is None


def test_loss_deltas_count_growth_and_restarts():
    prev = cc.validate_status(block(losses={"since": SINCE, "spool_full": 2, "pruned": 1}))
    cur = cc.validate_status(block(losses={"since": SINCE, "spool_full": 5, "pruned": 1, "quarantined": 1}))
    assert cc.loss_deltas(prev, cur) == {"spool_full": 3, "quarantined": 1}
    assert cc.loss_deltas(cur, cur) == {}
    restarted = cc.validate_status(block(losses={"since": "2026-12-10T11:00:00Z", "payload_too_large": 1}))
    assert cc.loss_deltas(cur, restarted) == {"payload_too_large": 1}, "a restarted agent counts from zero"
    assert cc.loss_deltas(None, cur) == {"spool_full": 5, "pruned": 1, "quarantined": 1}


# ── Cells ────────────────────────────────────────────────────────────────────

def agent_row(**kw):
    base = {"server_id": "s1", "server_name": "web-01", "ip": "192.0.2.5", "agent_id": "a1", "platform": "windows",
            "version": "1.15.0", "status": "online", "authorized_at": NOW - timedelta(days=3), "revoked_at": None,
            "api_key_hash": True, "enrolling_since": None, "last_heartbeat_at": NOW - timedelta(seconds=20),
            "capabilities": ["event_details_v1", cc.CAPABILITY], "config_apply_error": None,
            "config_fetched_at": NOW - timedelta(minutes=2), "config_fetched_policy_id": "p1",
            "config_fetched_policy_at": NOW - timedelta(days=1), "clock_skew_s": 1.0,
            "clock_skew_at": NOW - timedelta(minutes=1), "collection_status": cc.validate_status(block()),
            "collection_status_at": NOW - timedelta(seconds=20), "policy_id_effective": "p1",
            "policy_name": "Windows Baseline", "policy_updated_at": NOW - timedelta(days=1),
            "metric_interval_s": 30, "upload_interval_s": 60, "feature_flags": {}, "cardinality_limits": {}}
    base.update(kw)
    return base


def test_heartbeat_enrolment_and_policy_cells():
    assert cc.heartbeat_cell(agent_row(), NOW)["state"] == "ok"
    late = cc.heartbeat_cell(agent_row(last_heartbeat_at=NOW - timedelta(minutes=10)), NOW)
    assert late["state"] == "late" and late["detail"] == "silent for 10 minutes"
    assert cc.heartbeat_cell(agent_row(last_heartbeat_at=None), NOW)["state"] == "never"
    stalled = agent_row(status="enrolling", enrolling_since=NOW - timedelta(hours=1))
    assert cc.enrolment_cell(stalled, NOW)["state"] == "error"
    assert cc.enrolment_cell(agent_row(authorized_at=None, api_key_hash=False), NOW)["state"] == "warning"

    assert cc.policy_cell(agent_row(), NOW)["state"] == "ok"
    assert cc.policy_cell(agent_row(config_apply_error="bad filter"), NOW)["state"] == "error"
    assert cc.policy_cell(agent_row(config_fetched_at=None), NOW)["state"] == "unknown"
    # Edited five minutes ago: on its way. Edited an hour ago and still not fetched: late.
    assert cc.policy_cell(agent_row(policy_updated_at=NOW - timedelta(minutes=5)), NOW)["state"] == "ok"
    assert cc.policy_cell(agent_row(policy_updated_at=NOW - timedelta(hours=1)), NOW)["state"] == "late"
    assert cc.policy_cell(agent_row(policy_id_effective="p2"), NOW)["state"] == "late"


def test_clock_prerequisites_and_data_loss_cells():
    assert cc.clock_cell(agent_row(clock_skew_at=None), None)["state"] == "unknown", "never in sync before measured"
    behind = cc.clock_cell(agent_row(clock_skew_s=-10801), None)
    assert behind["state"] == "error" and behind["detail"].startswith("3 hours behind")
    status = cc.validate_status(block(time_source={"source": "Local CMOS Clock", "synchronized": False,
                                                   "detail": "the clock is not synchronized from a time source"}))
    assert cc.clock_cell(agent_row(), status)["state"] == "warning"
    assert cc.clock_cell(agent_row(), cc.validate_status(block()))["detail"] == "time source dc01.corp.example"

    status = cc.validate_status(block())
    pre = cc.prerequisites_cell(agent_row(), status, NOW)
    assert pre["state"] == "warning"
    assert pre["detail"] == "missing: Command line in process creation events (4688), Sysmon"
    assert cc.prerequisites_cell(agent_row(platform="linux"), status, NOW)["state"] == "na"
    assert cc.prerequisites_cell(agent_row(capabilities=["event_details_v1"]), None, NOW)["state"] == "unsupported"
    assert cc.prerequisites_cell(agent_row(), status, NOW + timedelta(hours=5))["state"] == "unknown"

    assert cc.data_loss_cell(agent_row(capabilities=[]), None, None)["state"] == "unsupported"
    assert cc.data_loss_cell(agent_row(), status, None)["state"] == "ok"
    lost = cc.data_loss_cell(agent_row(), status, {"batches": 3, "last_at": NOW, "kinds": {"spool_full": 2, "pruned": 1}})
    assert lost["state"] == "warning"
    assert lost["detail"] == "3 collections lost in 24 hours: 1 deleted unsent (spool limit), 2 spool full"


def test_collector_cells_combine_arrivals_and_the_agents_view():
    from app.services import agent_collection as ac
    states = {"metrics": {"last_received_at": NOW - timedelta(seconds=40)},
              "events": {"last_received_at": NOW - timedelta(seconds=40)}}
    assessed = ac.assess(states, {}, NOW - timedelta(seconds=20), NOW)
    status = cc.validate_status(block(missing_channels=["Microsoft-Windows-Sysmon/Operational"],
                                      collectors={"cpu": {"duration_ms": 30}, "process": {"last_error": "process: access denied",
                                                                                          "error_since": "2026-12-10T11:00:00Z"}}))
    cells = cc.collector_cells(agent_row(), assessed, status)
    assert cells["metrics"] == {"state": "ok", "at": (NOW - timedelta(seconds=40)).isoformat(), "detail": "last run took 30 ms"}
    assert cells["events"]["state"] == "warning"
    assert "channel not found: Microsoft-Windows-Sysmon/Operational" in cells["events"]["detail"]
    assert cells["processes"]["state"] == "error" and cells["processes"]["detail"] == "process: access denied"
    assert cells["services"]["state"] == "never"
    linux = cc.collector_cells(agent_row(platform="linux", capabilities=[]), ac.assess({}, {}, NOW, NOW), None)
    assert linux["events"]["state"] == "na" and linux["services"]["state"] == "unsupported"


def test_a_row_with_an_unknown_is_never_fully_covered():
    row = cc.build_row(agent_row(clock_skew_at=None), {}, {"windows": "1.15.0"}, None, NOW)
    assert row["overall"] == "attention" and row["cells"]["clock"]["state"] == "unknown"
    disabled = cc.build_row(agent_row(status="disabled"), {}, {}, None, NOW)
    assert disabled["cells"]["metrics"]["state"] == "off" and disabled["cells"]["heartbeat"]["state"] == "off"


# ── PostgreSQL ───────────────────────────────────────────────────────────────

@contextlib.asynccontextmanager
async def session(db):
    engine = create_async_engine(db.url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            yield s
    finally:
        await engine.dispose()


def add_agent_server(db, name="web-01", ip="192.0.2.21", platform="windows", tags=(), caps=None):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags) "
                        "VALUES ($1, $1, $2, 'agent', $3::jsonb) RETURNING id", name, ip, list(tags)))
    aid = str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
        "api_key_hash, last_heartbeat_at, capabilities) "
        "VALUES ($1, $2, $3, $4, '1.15.0', 'online', now(), repeat('a', 64), now(), $5::jsonb) RETURNING id",
        f"uid-{name}", sid, name, platform, list(caps or [cc.CAPABILITY])))
    return sid, aid


@pytest.fixture
def as_agent(monkeypatch):
    """Agent endpoints authenticate as the agent row named by X-Agent-Id (authentication itself is not under test)."""
    from sqlalchemy import text
    from app.api.v1 import agents

    async def _auth(agent_id, token, db):
        return dict((await db.execute(text("SELECT * FROM agents WHERE id = :id"), {"id": agent_id})).mappings().first())

    monkeypatch.setattr(agents, "_authenticate", _auth)
    monkeypatch.setattr(agents, "_client_ip", lambda request: "192.0.2.99")   # TestClient's host is "testclient"


def heartbeat(c, aid, collection=None):
    body = {"version": "1.15.0", "capabilities": [cc.CAPABILITY]}
    if collection is not None:
        body["collection"] = collection
    r = c.post("/api/v1/agents/heartbeat", json=body, headers={"X-Agent-Id": aid, "Authorization": "Bearer t"})
    assert r.status_code == 200, r.text


def test_heartbeat_stores_the_block_and_counts_losses(pg_db, as_agent):
    db = pg_db
    sid, aid = add_agent_server(db)
    with api_client(db, role="admin") as c:
        heartbeat(c, aid, block())
        assert db.scalar("SELECT collection_status->'time_source'->>'source' FROM agents WHERE id = $1", aid) == "dc01.corp.example"
        assert db.scalar("SELECT count(*) FROM agent_data_losses") == 0
        heartbeat(c, aid, block(losses={"since": SINCE, "spool_full": 2}))
        heartbeat(c, aid, block(losses={"since": SINCE, "spool_full": 3, "quarantined": 1}))
        heartbeat(c, aid, block(losses={"since": SINCE, "spool_full": 3, "quarantined": 1}))
        heartbeat(c, aid)                                   # an older agent: nothing changes
        heartbeat(c, aid, {"collectors": "garbage", "losses": []})   # unusable parts are dropped, not stored raw
    rows = db.query("SELECT kind, batches, server_id::text FROM agent_data_losses ORDER BY id")
    assert rows == [("spool_full", 2, sid), ("spool_full", 1, sid), ("quarantined", 1, sid)]


def test_config_fetch_records_the_policy_revision(pg_db, as_agent):
    db = pg_db
    sid, aid = add_agent_server(db)
    with api_client(db, role="admin") as c:
        r = c.get("/api/v1/agents/config", headers={"X-Agent-Id": aid, "Authorization": "Bearer t"})
        assert r.status_code == 200, r.text
        etag = r.json()["etag"]
        db.execute("UPDATE agents SET config_fetched_at = NULL WHERE id = $1", aid)
        assert c.get("/api/v1/agents/config", headers={"X-Agent-Id": aid, "Authorization": "Bearer t",
                                                       "If-None-Match": f'"{etag}"'}).status_code == 304
    fetched, pid, pat = db.query("SELECT config_fetched_at, config_fetched_policy_id::text, config_fetched_policy_at "
                                 "FROM agents WHERE id = $1", aid)[0]
    baseline = db.query("SELECT id::text, updated_at FROM agent_policies WHERE name = 'Windows Baseline'")[0]
    assert fetched is not None and (pid, pat) == baseline, "a 304 is a fetch too"


def test_the_dead_events_endpoint_is_gone(pg_db, as_agent):
    db = pg_db
    _, aid = add_agent_server(db)
    with api_client(db, role="admin") as c:
        r = c.post("/api/v1/agents/events", json={"agent_id": aid, "events": []},
                   headers={"X-Agent-Id": aid, "Authorization": "Bearer t"})
        assert r.status_code in (404, 405)


def test_coverage_api_rows_counts_and_scope(pg_db, as_agent):
    db = pg_db
    web, web_agent = add_agent_server(db, "web-01", "192.0.2.21", tags=("web",))
    old, _ = add_agent_server(db, "old-01", "192.0.2.22", tags=("db",), caps=("event_details_v1",))
    lin, _ = add_agent_server(db, "lin-01", "192.0.2.23", platform="linux", tags=("web",))
    db.execute("INSERT INTO agent_collector_state (server_id, collector, last_received_at, error, error_since) "
               "VALUES ($1, 'events', now(), 'System: The RPC server is unavailable.', now() - interval '1 hour')", web)
    with api_client(db, role="admin") as c:
        # Checked just now: the page reads a check older than HOST_CHECK_STALE_S as unknown.
        heartbeat(c, web_agent, block(losses={"since": SINCE, "pruned": 4},
                                      checked_at=datetime.now(timezone.utc).isoformat()))
        body = c.get("/api/v1/agent-fleet/coverage").json()
    assert body["total"] == 3 and [m["key"] for m in body["modules"]] == list(cc.MODULES)
    rows = {r["server_id"]: r for r in body["items"]}
    assert body["items"][0]["server_id"] == web, "problems first"
    assert rows[web]["overall"] == "problem"
    assert rows[web]["cells"]["events"]["state"] == "error"
    assert rows[web]["cells"]["data_loss"]["state"] == "warning"
    assert rows[web]["cells"]["prerequisites"]["state"] == "warning"
    assert rows[web]["time_source"]["source"] == "dc01.corp.example"
    assert rows[old]["cells"]["prerequisites"]["state"] == "unsupported"
    assert rows[old]["cells"]["clock"]["state"] == "unknown"
    assert rows[lin]["cells"]["prerequisites"]["state"] == "na"
    assert body["counts"]["events"]["error"] == 1 and body["counts"]["prerequisites"]["na"] == 1
    assert sum(body["overall"].values()) == 3

    with api_client(db, role="viewer", scope_tags=("db",), username="db-team") as c:
        scoped = c.get("/api/v1/agent-fleet/coverage").json()
    assert [r["server_id"] for r in scoped["items"]] == [old], "only servers the caller can see"


@pytest.mark.asyncio
async def test_agent_data_lost_rule_lifecycle(pg_db, monkeypatch):
    from app.services import host_alert_service
    from app.services import monitoring_gap_alert_service as gap
    from test_monitoring_gap_alerts import add_rule, alerts
    sent = []

    async def dispatch(db, channel_ids, ctx):
        sent.append(ctx)
        return len(channel_ids)

    monkeypatch.setattr(host_alert_service, "dispatch_to_channels", dispatch)
    db = pg_db
    t0 = datetime.now(timezone.utc)
    sid, aid = add_agent_server(db, "iis-01", "192.0.2.41")
    rule = add_rule(db, "agent_data_lost", 1, clear_duration=0)

    async def run(now):
        async with session(db) as s:
            return await gap.evaluate_monitoring_gap_rules(s, now=now)

    # An agent that does not report its collection status has no reading.
    assert (await run(t0))["raised"] == 0
    db.execute("UPDATE agents SET collection_status = jsonb_build_object(), collection_status_at = now() WHERE id = $1", aid)
    assert (await run(t0))["raised"] == 0, "nothing lost"
    db.execute("INSERT INTO agent_data_losses (agent_id, server_id, recorded_at, kind, batches) VALUES "
               "($1, $2, $3, 'spool_full', 3), ($1, $2, $3, 'quarantined', 1)", aid, sid, t0 - timedelta(minutes=5))
    assert (await run(t0))["raised"] == 1
    [(status, message, meta, _, alert_sid)] = alerts(db, rule)
    assert alert_sid == sid and meta["gap_key"] == f"gap:server:{sid}:data_loss"
    assert message == ("The agent on Server iis-01 (192.0.2.41) lost 4 collections in the last hour "
                       "(1 refused by the appliance, 3 spool full): check the agent's spool, its upload and its log.")
    assert ("Lost in the last hour", "1 refused by the appliance, 3 spool full") in sent[0]["details"]
    assert sent[0]["headline_metric"]["value"] == "4 collections"

    # An hour later without a new loss the reading is 0 and the incident resolves.
    later = t0 + timedelta(minutes=61)
    db.execute("UPDATE agents SET last_heartbeat_at = $1", later)
    assert (await run(later))["resolved"] == 1
    assert sent[-1]["body"].startswith("The agent on Server iis-01 (192.0.2.41) has lost no data for an hour.")


def test_rule_api_accepts_agent_data_lost(pg_db):
    db = pg_db
    with api_client(db, role="admin", persist_user=True, username="admin-dl") as c:
        body = {"name": "lost", "metric": "agent_data_lost", "operator": ">=", "threshold": 1,
                "severity": "warning", "notify_channels": []}
        assert c.post("/api/v1/alert-rules", json=body).status_code == 201
        bad = c.post("/api/v1/alert-rules", json={**body, "threshold": 0})
        assert bad.status_code == 422 and "collections" in bad.json()["detail"]


@pytest.mark.parametrize("version", ["1.14.3", "1.14.4", "1.19.0"])
def test_fleet_upgrade_is_offered_once_per_heartbeat(pg_db, as_agent, version):
    db = pg_db
    _, aid = add_agent_server(db)
    target = "1.19.1"
    db.execute("INSERT INTO agent_packages (platform, arch, version, channel, file_name, file_size, "
               "sha256, download_path) VALUES ('windows','amd64',$1,'stable','setup.exe',1,repeat('a',64),'/setup.exe')",
               target)
    headers = {"X-Agent-Id": aid}
    with api_client(db, role="admin", persist_user=True, username="fleet-upgrade") as c:
        def beat(current=version):
            r = c.post("/api/v1/agents/heartbeat", json={"version": current}, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()

        assert beat()["desired_version"] is None
        r = c.post("/api/v1/agent-fleet/bulk", json={
            "agent_ids": [aid], "action": "trigger_upgrade", "target_version": target,
        })
        assert r.status_code == 200 and r.json()["affected"] == 1, r.text
        # The old agent starts desired_version before it polls commands.
        queued = beat()
        assert queued["has_commands"] and queued["desired_version"] is None
        poll = c.post("/api/v1/agents/commands/poll", headers=headers)
        assert poll.status_code == 200, poll.text
        commands = poll.json()["commands"]
        assert len(commands) == 1 and commands[0]["command"] == "upgrade_agent"
        assert commands[0]["params"]["version"] == target
        sent = beat()
        assert sent["has_commands"] and sent["desired_version"] is None
        assert db.scalar("SELECT desired_version FROM agents WHERE id=$1", aid) == target
        # If the command fails, the agent's ordinary retry cooldown still applies.
        db.execute("UPDATE agent_commands SET status='failed' WHERE agent_id=$1", aid)
        failed = beat()
        assert not failed["has_commands"] and failed["desired_version"] == target
        db.execute("INSERT INTO agent_commands(agent_id,command) VALUES ($1,'status')", aid)
        unrelated = beat()
        assert unrelated["has_commands"] and unrelated["desired_version"] == target
        db.execute("UPDATE agent_commands SET status='queued', expires_at=now()-interval '1 second' "
                   "WHERE agent_id=$1 AND command='upgrade_agent'", aid)
        assert beat()["desired_version"] == target
        assert beat(target)["desired_version"] is None
        assert db.scalar("SELECT desired_version FROM agents WHERE id=$1", aid) is None


def test_linux_automatic_offer_and_operator_pin(pg_db, as_agent):
    db = pg_db
    _, aid = add_agent_server(db, platform="linux")
    target = "1.19.6"
    db.execute("INSERT INTO agent_packages (platform, arch, version, channel, file_name, file_size, "
               "sha256, download_path, is_latest) VALUES ('linux','amd64',$1,'stable','a.tar.gz',1,"
               "repeat('a',64),'/agent',true)", target)
    with api_client(db, role="admin", persist_user=True, username="linux-upgrade") as c:
        def beat(current="1.19.5", capable=True):
            response = c.post("/api/v1/agents/heartbeat", headers={"X-Agent-Id": aid}, json={
                "version": current, "capabilities": ["linux_self_update_v1"] if capable else []})
            assert response.status_code == 200, response.text
            return response.json()["desired_version"]

        assert beat() is None  # no signature
        db.execute("UPDATE agent_packages SET signature='fixture' WHERE platform='linux'")
        assert beat(capable=False) is None
        assert beat() == target
        assert beat(target) is None
        assert beat("1.20.0") is None
        db.execute("UPDATE agents SET update_ring='pinned' WHERE id=$1", aid)
        assert beat() is None
        result = c.post("/api/v1/agent-fleet/bulk", json={
            "agent_ids": [aid], "action": "trigger_upgrade", "target_version": target})
        assert result.status_code == 200 and result.json()["affected"] == 1, result.text
        assert beat() is None  # explicit command gets first delivery
        assert db.scalar("SELECT desired_version FROM agents WHERE id=$1", aid) == target
        assert beat(target) is None
        assert db.scalar("SELECT desired_version FROM agents WHERE id=$1", aid) is None
