"""Process execution record (NemesIIS Phase 2, part 1; docs/process-execution-record.md).

Unit tests for the policy, the stored record, the read path and the coverage
cell, plus disposable-PostgreSQL tests (pg_fixture, never the appliance
database) for the policy guard, the agent configuration and the read API.
ClickHouse is faked: the table itself is created by migrate-226.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import process_executions as px

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

UID = "a" * 64


def record(**kw):
    base = {"event_uid": UID, "event_time": "2026-12-12T10:00:00.1234567Z", "source": "security_4688",
            "action": "start", "record_id": 9001, "pid": 6700, "parent_pid": 4, "image": r"C:\Windows\System32\cmd.exe",
            "parent_image": r"C:\Windows\explorer.exe", "command_line": "cmd.exe [OPTION]", "command_line_mode": "shape",
            "user": r"CORP\alice", "user_sid": "S-1-5-21-1-2-3-1001", "hash_status": "ok", "sha256": "B" * 64,
            "hash_source": "agent", "signature": "signed_catalog"}
    base.update(kw)
    return base


# ── Policy ──────────────────────────────────────────────────────────

def test_the_record_is_off_by_default_and_shape_only():
    p = px.validated_policy(None)
    assert p["enabled"] is False and p["command_line"] == "shape" and p["exits"] is False
    assert px.policy_of({}) == p
    assert px.policy_of({"process_execution": {"enabled": "yes"}}) == p, "an unusable stored block counts as off"


@pytest.mark.parametrize("raw, words", [
    ({"enabled": 1}, "true or false"),
    ({"command_line": "raw"}, "shape or masked"),
    ({"sources": []}, "one or more"),
    ({"sources": ["etw"]}, "one or more"),
    ({"max_events": 10}, "between"),
    ({"max_bytes": True}, "between"),
    ({"arguments": True}, "unknown setting"),
    ("on", "object"),
])
def test_policy_validation_refuses(raw, words):
    with pytest.raises(ValueError, match=words):
        px.validated_policy(raw)


def test_sources_keep_one_order():
    assert px.validated_policy({"sources": ["sysmon_1", "security_4688"]})["sources"] == ["security_4688", "sysmon_1"]


def test_masked_command_lines_need_an_administrator():
    on = {"process_execution": {"enabled": True}}
    masked = {"process_execution": {"enabled": True, "command_line": "masked"}}
    assert not px.needs_admin({}, on)
    assert px.needs_admin(on, masked)
    assert not px.needs_admin(masked, masked), "unchanged"
    assert px.needs_admin(masked, {"process_execution": {"enabled": True, "command_line": "masked", "exits": True}})
    assert not px.needs_admin(masked, on), "turning detail off never needs an administrator"
    assert not px.needs_admin({}, {"process_execution": {"enabled": False, "command_line": "masked"}})


def test_config_goes_only_to_capable_windows_agents_while_on():
    on = {"process_execution": {"enabled": True}}
    assert px.config_for_agent(on, [px.CAPABILITY], "windows")["enabled"] is True
    assert px.config_for_agent(on, [], "windows") is None
    assert px.config_for_agent(on, [px.CAPABILITY], "linux") is None
    assert px.config_for_agent({}, [px.CAPABILITY], "windows") is None


def test_the_policy_block_never_reaches_older_agents_as_a_limit():
    from app.api.v1 import agents
    assert agents.agent_int_limits({"process_execution": {"enabled": True}, "event_profile": 1}) == {"event_profile": 1}


def test_policy_limits_validation_stores_the_complete_block():
    from app.services import event_log_policy
    out = event_log_policy.validated_limits({"process_execution": {"enabled": True}})
    assert out["process_execution"] == dict(px.DEFAULT_POLICY, enabled=True)
    with pytest.raises(ValueError):
        event_log_policy.validated_limits({"process_execution": {"command_line": "raw"}})


# ── The stored record ───────────────────────────────────────────────

def test_normalize_keeps_a_valid_start():
    e = px.normalize(record())
    assert e["image_name"] == "cmd.exe" and e["sha256"] == "b" * 64 and e["signature"] == "signed_catalog"
    assert e["event_time"] == datetime(2026, 12, 12, 10, 0, 0, 123456, tzinfo=timezone.utc)


@pytest.mark.parametrize("kw", [
    {"event_uid": "x"}, {"source": "etw"}, {"action": "run"}, {"command_line_mode": "raw"},
    {"sha256": "z" * 64}, {"event_time": "yesterday"},
])
def test_normalize_refuses(kw):
    with pytest.raises(ValueError):
        px.normalize(record(**kw))


def test_an_exit_carries_no_command_line_and_unknown_states_are_not_stored():
    e = px.normalize(record(action="exit", command_line="cmd.exe /c secret", hash_status="ok"))
    assert (e["command_line"], e["command_line_mode"], e["hash_status"], e["signature"]) == ("", "absent", "", "")
    e = px.normalize(record(hash_status="weird", signature="trusted-ish"))
    assert (e["hash_status"], e["signature"]) == ("unavailable", "")


def test_metric_sample_validates_process_exec():
    from pydantic import ValidationError
    from app.schemas.agent import MetricSample
    MetricSample(kind="process_exec", timestamp=datetime.now(timezone.utc), data=record())
    with pytest.raises(ValidationError):
        MetricSample(kind="process_exec", timestamp=datetime.now(timezone.utc), data=record(command_line_mode="raw"))


def test_executions_do_not_count_as_host_telemetry():
    from app.services import host_metric_service as hm
    assert hm.KIND_INSERTERS["process_exec"] is px.insert
    assert "process_exec" not in hm.HOST_TELEMETRY_KINDS


def test_insert_collapses_duplicates_and_caps_the_envelope():
    sent = []
    client = SimpleNamespace(insert=lambda table, data, column_names: sent.append((table, data, column_names)))
    assert px.insert(client, "agent", "server", [record(), record()]) == 2
    table, data, cols = sent[0]
    assert table == px.TABLE and len(data) == 1 and cols == px.COLUMNS and len(data[0]) == len(cols)
    with pytest.raises(ValueError):
        px.insert(client, "agent", "server", [record()] * 2001)


# ── Command-line contract with the agent ────────────────────────────

ROOT = __import__("pathlib").Path(__file__).resolve().parents[2]


def _vectors():
    import json
    return json.loads((ROOT / "scripts/dev/process-exec-contract/vectors.json").read_text())


def test_every_agent_output_is_stored():
    for v in _vectors():
        e = px.normalize(record(image=v["image"], command_line=v["output"], command_line_mode=v["mode"]))
        assert (e["command_line_mode"], e["command_line"]) == (v["mode"], v["output"]), v


@pytest.mark.parametrize("mode, line", [
    ("shape", "cmd.exe /c C:\\secret\\run.bat"),
    ("shape", "cmd.exe --password=hunter2"),
    ("shape", "cmd.exe --zpmark"),
    ("shape", "cmd.exe -NoProfile"),            # a masked-only name is not a shape token
    ("masked", "cmd.exe -pSECRET"),
    ("masked", "cmd.exe --token=abc"),
    ("masked", "cmd.exe /c https://host/x"),
    ("masked", "cmd.exe ZPMARK"),
    ("masked", "cmd.exe --config=C:\\cfg.yml"),
    ("masked", "other.exe /c [ARG]"),            # not this record's image
    ("masked", "cmd.exe  [ARG]"),               # not the agent's spacing
    ("shape", "free text the agent never writes"),
])
def test_text_the_agent_never_produces_is_not_stored(mode, line):
    e = px.normalize(record(command_line=line, command_line_mode=mode))
    assert (e["command_line_mode"], e["command_line"]) == ("refused", "")


def test_a_line_cut_at_the_limit_keeps_its_complete_tokens():
    line = "cmd.exe " + " ".join(["[ARG]"] * 400)
    line = line.encode()[:2048].decode()
    assert not line.endswith("[ARG]")
    assert px.command_line_allowed(line, r"C:\Windows\cmd.exe", "masked")


def _go_strings(path, var):
    import re
    src = (ROOT / "ZenPlus_Agent/internal/collectors" / path).read_text()
    block = src.split(var, 1)[1].split("\n}", 1)[0]
    return {m for m in re.findall(r'"([^"]+)"', block)}


def test_appliance_lists_match_the_agent():
    assert px.SHAPE_SAFE_OPTIONS == _go_strings("process_enrichment.go", "var safeProcessOptions")
    assert px.SHAPE_SENSITIVE_OPTIONS == _go_strings("process_enrichment.go", "var sensitiveProcessOptions")
    assert px.MASKED_KNOWN_VALUES == _go_strings("process_exec.go", "var execKnownValues")
    assert px.MASKED_KNOWN_OPTIONS == _go_strings("process_exec.go", "for _, o := range []string{") | px.SHAPE_SAFE_OPTIONS


# ── Reading ─────────────────────────────────────────────────────────

def test_query_never_searches_command_lines_and_binds_every_value():
    sql, params = px.query_sql(action="start", image="CMD.exe", user="alice", sha256="B" * 64)
    where = sql.split(" WHERE ", 1)[1]
    assert "command_line" not in where
    assert "CMD" not in sql and "alice" not in sql and params == {
        "action": "start", "image": "cmd.exe", "user": "alice", "sha256": "b" * 64}
    with pytest.raises(ValueError):
        px.query_sql(action=None, image=None, user=None, sha256="nothex")


def test_account_filter_also_matches_the_sid():
    sql, params = px.query_sql(action=None, image=None, user="S-1-5-21", sha256=None)
    assert "user_sid" in sql.split(" WHERE ", 1)[1]


def test_parents_link_by_guid_else_the_latest_earlier_start_with_the_pid():
    t = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    rows = [
        {"event_uid": "old", "event_time": t, "action": "start", "pid": 10, "parent_pid": 1},
        {"event_uid": "new", "event_time": t + timedelta(minutes=5), "action": "start", "pid": 10, "parent_pid": 1},
        {"event_uid": "child", "event_time": t + timedelta(minutes=6), "action": "start", "pid": 20, "parent_pid": 10},
        {"event_uid": "s1", "event_time": t, "action": "start", "pid": 30, "parent_pid": 0, "process_guid": "{G1}"},
        {"event_uid": "s2", "event_time": t + timedelta(seconds=1), "action": "start", "pid": 31, "parent_pid": 10,
         "parent_process_guid": "{G1}"},
    ]
    linked = {r["event_uid"]: r["parent_uid"] for r in px.link_parents(rows)}
    assert linked["child"] == "new", "PIDs are reused: the latest earlier start wins"
    assert linked["s2"] == "s1", "a Sysmon GUID wins over the PID"
    assert linked["old"] is None


def test_masked_lines_are_shown_only_to_administrators_and_times_are_utc():
    naive = datetime(2026, 12, 12, 10, 0, 0)
    rows = [{"event_time": naive, "command_line": "tool.exe [ARG]", "command_line_mode": "masked",
             "user": "", "user_sid": "S-1-5-18"}]
    viewer = px.present(rows, admin=False)[0]
    assert viewer["command_line"] is None and viewer["command_line_hidden"] is True
    assert viewer["event_time"] == "2026-12-12T10:00:00Z"
    assert px.present(rows, admin=True)[0]["command_line"] == "tool.exe [ARG]"
    assert viewer["account"] == "S-1-5-18", "4688 with only a SID shows the SID"


# ── Source health and coverage ──────────────────────────────────────

def status_block(*sources, **kw):
    return dict({"sources": list(sources), "command_line": "shape", "hash": True, "exits": False}, **kw)


def src(source="security_4688", state="ok", **kw):
    return dict({"source": source, "state": state, "channel": "Security"}, **kw)


def test_validate_status_bounds():
    assert px.validate_status(None) is None
    assert px.validate_status({"sources": [{"source": "etw", "state": "ok"}]}) is None
    got = px.validate_status(status_block(src(error="x" * 999, collected=-1), src("sysmon_1", "sideways")))
    assert len(got["sources"]) == 1 and len(got["sources"][0]["error"]) == 256 and got["sources"][0]["collected"] == 0


def coverage_row(enabled=True, caps=(px.CAPABILITY,), block=None, at=None, sources=None):
    pe = {"enabled": enabled}
    if sources:
        pe["sources"] = sources
    return {"platform": "windows", "capabilities": list(caps), "cardinality_limits": {"process_execution": pe},
            "process_execution_status": block, "process_execution_status_at": at}


@pytest.mark.parametrize("row, state, words", [
    (coverage_row(enabled=False), "off", "not turned on"),
    (coverage_row(caps=()), "unsupported", "1.17.0"),
    (coverage_row(), "unknown", "no source status"),
    (coverage_row(block=status_block(src()), at="LATE"), "late", "no source status for"),
    (coverage_row(block=status_block(src(), src("sysmon_1", "absent")), at="NOW"), "warning", "Sysmon not present"),
    (coverage_row(block=status_block(src(state="absent"), src("sysmon_1", "absent")), at="NOW"), "error", "no configured source"),
    (coverage_row(block=status_block(src(state="error", error="access denied")), at="NOW"), "error", "access denied"),
    (coverage_row(block=status_block(src(gap=True)), at="NOW", sources=["security_4688"]), "warning", "wrapped"),
    (coverage_row(block=status_block(src(), src("sysmon_1", "absent")), at="NOW", sources=["security_4688"]), "ok", "Security 4688"),
])
def test_coverage_cell(row, state, words):
    from app.services import collection_coverage as cc
    now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
    if row["process_execution_status_at"] == "NOW":
        row["process_execution_status_at"] = now - timedelta(minutes=2)
    elif row["process_execution_status_at"] == "LATE":
        row["process_execution_status_at"] = now - timedelta(minutes=40)
    got = cc.executions_cell(row, None, now)
    assert got["state"] == state and words in (got.get("detail") or ""), got


def test_coverage_cell_is_not_applicable_on_linux():
    from app.services import collection_coverage as cc
    assert cc.executions_cell({"platform": "linux"}, None)["state"] == "na"


# ── Retention ───────────────────────────────────────────────────────

def test_retention_category_is_bounded_with_a_14_day_default():
    from app.services.storage_service import CATEGORIES, classify_table
    assert classify_table("host_process_executions") == "process_executions"
    cat = CATEGORIES["process_executions"]
    assert (cat["default_days"], cat["min_days"], cat["max_days"]) == (14, 1, 90)


def test_migration_default_ttl_matches_the_category():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[2] / "scripts" / "migrate-226-process-executions-clickhouse.sql").read_text()
    assert "toIntervalDay(14)" in sql
    cols = sql.split("zenplus.host_process_executions\n(", 1)[1].split("INDEX", 1)[0]
    assert [line.split()[0] for line in cols.strip().splitlines() if line.strip()] == px.COLUMNS


# ── Disposable PostgreSQL ───────────────────────────────────────────

def _server(db, name, tags=(), caps=(px.CAPABILITY,)):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags) "
                        "VALUES ($1, $1, '192.0.2.10', 'agent', $2::jsonb) RETURNING id", name, list(tags)))
    aid = str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
        "api_key_hash, last_heartbeat_at, capabilities) "
        "VALUES ($1, $2, $1, 'windows', '1.17.0', 'online', now(), repeat('a', 64), now(), $3::jsonb) RETURNING id",
        f"uid-{name}", sid, list(caps)))
    return sid, aid


def _baseline(db):
    return str(db.scalar("SELECT id FROM agent_policies WHERE name = 'Windows Baseline'"))


def test_policy_guard_permissions_and_audit(pg_db):
    db = pg_db
    pid = _baseline(db)
    manager = dict(role="exec-manager", permissions=["servers.view", "servers.manage"], username="exec-manager",
                   persist_user=True)
    with api_client(db, **manager) as c:
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={"cardinality_limits": {"process_execution": {"enabled": True}}})
        assert r.status_code == 200, r.text
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={
            "cardinality_limits": {"process_execution": {"enabled": True, "command_line": "masked"}}})
        assert r.status_code == 403 and "administrator" in r.text
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={"cardinality_limits": {"process_execution": {"command_line": "raw"}}})
        assert r.status_code == 422
    with api_client(db, role="viewer", username="exec-viewer") as c:
        assert c.patch(f"/api/v1/agent-policies/{pid}", json={
            "cardinality_limits": {"process_execution": {"enabled": False}}}).status_code == 403
    with api_client(db, role="admin", username="exec-admin", persist_user=True) as c:
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={
            "cardinality_limits": {"process_execution": {"enabled": True, "command_line": "masked"}}})
        assert r.status_code == 200, r.text
    stored = db.scalar("SELECT cardinality_limits->'process_execution'->>'command_line' FROM agent_policies WHERE id = $1", pid)
    assert stored == "masked"
    audits = db.query("SELECT actor_username FROM audit_logs WHERE action = 'agent_policy.process_execution' "
                      "ORDER BY created_at")
    assert [a[0] for a in audits] == ["exec-manager", "exec-admin"]


def test_config_and_read_api(pg_db, monkeypatch):
    from sqlalchemy import text
    from app.api.v1 import agents
    import app.core.database as database

    db = pg_db
    pid = _baseline(db)
    db.execute("UPDATE agent_policies SET cardinality_limits = $2::jsonb WHERE id = $1", pid,
               {"process_execution": {"enabled": True, "command_line": "masked"}})
    sid, aid = _server(db, "exec-web", tags=("web",))
    old_sid, old_aid = _server(db, "exec-old", caps=())

    async def _auth(agent_id, token, s):
        return dict((await s.execute(text("SELECT * FROM agents WHERE id = :id"), {"id": agent_id})).mappings().first())

    monkeypatch.setattr(agents, "_authenticate", _auth)
    monkeypatch.setattr(agents, "_client_ip", lambda request: "192.0.2.99")
    with api_client(db, role="admin", username="exec-cfg") as c:
        sent = c.get("/api/v1/agents/config", headers={"X-Agent-Id": aid, "Authorization": "Bearer t"}).json()
        assert sent["process_execution"]["enabled"] is True and sent["process_execution"]["command_line"] == "masked"
        assert "process_execution" not in sent["cardinality_limits"]
        old = c.get("/api/v1/agents/config", headers={"X-Agent-Id": old_aid, "Authorization": "Bearer t"}).json()
        assert old.get("process_execution") is None
        assert old["etag"] != sent["etag"]

    t = datetime(2026, 12, 12, 10)
    rows = [dict(px.normalize(record()), received_at=t, event_time=t),
            dict(px.normalize(record(event_uid="c" * 64, command_line="cmd.exe /c [ARG]", command_line_mode="masked",
                                     user="", user_sid="S-1-5-18")), received_at=t, event_time=t)]
    cols = [c_ for c_ in px.COLUMNS if c_ not in ("server_id", "agent_id")]
    seen = []

    class FakeCH:
        def query(self, sql, parameters=None):
            seen.append((sql, parameters))
            return SimpleNamespace(column_names=cols, result_rows=[[r[c_] for c_ in cols] for r in rows])

    monkeypatch.setattr(database, "get_ch_client", lambda: FakeCH())
    with api_client(db, role="viewer", username="exec-reader") as c:
        body = c.get(f"/api/v1/servers/{sid}/process-executions?image=cmd").json()
        assert body["record"] == "on" and body["command_lines_visible"] is False
        masked = [i for i in body["items"] if i["command_line_mode"] == "masked"][0]
        assert masked["command_line"] is None and masked["command_line_hidden"] and masked["account"] == "S-1-5-18"
        assert seen[-1][1]["server_id"] == sid and seen[-1][1]["image"] == "cmd"
    with api_client(db, role="viewer", scope_tags=("db",), username="exec-db-team") as c:
        assert c.get(f"/api/v1/servers/{sid}/process-executions").status_code == 404
    with api_client(db, role="admin", username="exec-admin-reader") as c:
        body = c.get(f"/api/v1/servers/{sid}/process-executions").json()
        assert body["command_lines_visible"] is True
        assert "cmd.exe /c [ARG]" in [i["command_line"] for i in body["items"]]


def test_source_health_is_stored_and_read_by_coverage(pg_db):
    import asyncio
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    db = pg_db
    sid, aid = _server(db, "exec-health")

    async def run():
        engine = create_async_engine(db.url, poolclass=NullPool)
        try:
            async with AsyncSession(engine) as s:
                await px.record_status(s, aid, {"process_execution": status_block(src(), src("sysmon_1", "absent"))})
                await px.record_status(s, aid, {"software": []})  # no block: unchanged
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(run())
    assert db.scalar("SELECT process_execution_status_at IS NOT NULL FROM agents WHERE id = $1", aid) is True
    states = db.scalar("SELECT string_agg(s->>'state', ',') FROM agents, "
                       "jsonb_array_elements(process_execution_status->'sources') s WHERE id = $1", aid)
    assert states == "ok,absent"
