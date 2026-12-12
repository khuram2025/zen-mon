"""Patch and scheduled-task inventory, required-update baseline rules and
fleet search (NemesIIS Phase 3; docs/patch-inventory.md, docs/fleet-search.md).

Unit tests for the policy gate, normalisation and indicator validation, plus
disposable-PostgreSQL tests (pg_fixture, never the appliance database) with a
fake ClickHouse: storing lists, required_kb outcomes (never "missing" on an
unknown, stale or cut list), the Patches API with scope, and fleet search
answering every server, indicator and source separately.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import collection_coverage as cc
from app.services import event_log_policy
from app.services import fleet_search as fs
from app.services import patch_inventory as pi

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

NOW = datetime.now(timezone.utc)
SHA256 = "d" * 64


# ── Policy gate ─────────────────────────────────────────────────────

def test_policy_is_off_by_default_and_for_old_policies():
    assert pi.policy_of({}) == {"updates": False, "scheduled_tasks": False}
    assert pi.policy_of({"max_processes": 50}) == pi.DEFAULT_POLICY, "a policy saved before 1.25.56"
    assert pi.policy_of({"patch_inventory": "yes"}) == pi.DEFAULT_POLICY, "unusable counts as off"
    caps = [pi.CAPABILITY]
    assert pi.config_for_agent({}, caps, "windows") is None
    on = {"patch_inventory": {"updates": True}}
    assert pi.config_for_agent(on, caps, "windows") == {"updates": True, "scheduled_tasks": False}
    assert pi.config_for_agent(on, [], "windows") is None, "older agents never get the block"
    assert pi.config_for_agent(on, caps, "linux") is None
    assert event_log_policy.validated_limits({"patch_inventory": {"scheduled_tasks": True}})["patch_inventory"] == {
        "updates": False, "scheduled_tasks": True}
    for bad in ({"updates": "true"}, {"kb": True}, ["updates"]):
        with pytest.raises(ValueError):
            event_log_policy.validated_limits({"patch_inventory": bad})


def test_coverage_cell():
    base = {"platform": "windows", "capabilities": [pi.CAPABILITY],
            "cardinality_limits": {"patch_inventory": {"updates": True, "scheduled_tasks": True}}}
    assert cc.patches_cell({**base, "cardinality_limits": {}}, NOW)["state"] == "off"
    assert cc.patches_cell({**base, "capabilities": []}, NOW)["state"] == "unsupported"
    assert cc.patches_cell({**base, "platform": "linux"}, NOW)["state"] == "na"
    assert cc.patches_cell(base, NOW)["state"] == "unknown"
    fresh = {**base, "updates_reported_at": NOW, "update_count": 3, "tasks_reported_at": NOW, "task_count": 201}
    ok = cc.patches_cell(fresh, NOW)
    assert ok["state"] == "ok" and "3 updates" in ok["detail"] and "201 scheduled tasks" in ok["detail"]
    assert cc.patches_cell({**fresh, "tasks_complete": False}, NOW)["state"] == "warning"
    assert cc.patches_cell({**fresh, "updates_reported_at": NOW - timedelta(hours=30)}, NOW)["state"] == "late"
    only_updates = {**base, "cardinality_limits": {"patch_inventory": {"updates": True}},
                    "updates_reported_at": NOW, "update_count": 1}
    assert cc.patches_cell(only_updates, NOW)["state"] == "ok", "a list that is off is not waited for"
    assert "patches" in cc.MODULES


def test_normalisation():
    u = pi.normalize_updates({"items": [
        {"kb": "KB5034441", "description": "Security Update", "installed_on": "2026-11-12", "installed_by": "NT AUTHORITY\\SYSTEM"},
        {"kb": "kb5034441"}, {"kb": "Update for X"}, {"kb": ""}, "junk",
        {"kb": "KB123", "installed_on": "12/11/2026"}],
        "complete": True, "pending_restart": True, "pending_reasons": ["windows_update", "bogus"],
        "last_search_success": "2026-12-12T07:00:00Z", "last_install_success": "nonsense"})
    assert [i["kb"] for i in u["items"]] == ["KB5034441", "Update for X", "KB123"]
    assert u["items"][0]["title"] is None, "a title the agent did not report stays unknown"
    assert u["items"][2]["installed_on"] is None
    assert u["pending_reasons"] == ["windows_update"] and u["last_install_success"] is None
    assert pi.normalize_updates({"items": "x"}) is None
    t = pi.normalize_tasks({"items": [{"path": "\\Evil", "images": ["C:\\x.exe", 5], "arguments": "-enc AAA",
                                       "state": "ready", "hidden": True}], "complete": True})
    assert t["items"][0]["images"] == ["C:\\x.exe"] and "arguments" not in t["items"][0]
    assert pi.parse_kbs("KB5034441, 5035845 kb5034441") == ["KB5034441", "KB5035845"]
    for bad in ("", "KB12", "hello", "KB5034441x"):
        with pytest.raises(pi.PatchError):
            pi.parse_kbs(bad)


def test_required_kb_outcomes():
    rule = {"package_match": "KB1111111, KB2222222"}
    assert pi.evaluate_required_kb(rule, None) is None, "no current list: not evaluated, never missing"
    assert pi.evaluate_required_kb(rule, {"kbs": {"KB2222222"}, "complete": True})["status"] == "compliant"
    assert pi.evaluate_required_kb(rule, {"kbs": set(), "complete": True})["status"] == "missing"
    assert pi.evaluate_required_kb(rule, {"kbs": set(), "complete": False}) is None, "a cut list may hold it"


def test_indicators():
    got = fs.validated_indicators([
        {"type": "kb", "value": "5034441"}, {"type": "sha256", "value": SHA256.upper()},
        {"type": "file", "value": "C:\\inetpub\\*.aspx"}, {"type": "file", "value": "evil.exe"},
        {"type": "url", "value": "https://Bad.Example.com/x?y"}, {"type": "domain", "value": "Bad.Example.com."},
        {"type": "ip", "value": "2001:db8::1"}, {"type": "event_id", "value": "Security:4625"},
        {"type": "registry", "value": "HKLM\\SOFTWARE\\Evil"}])
    assert got[0]["value"] == "KB5034441" and got[1]["value"] == SHA256 and got[5]["value"] == "bad.example.com"
    assert fs.url_host(got[4]["value"]) == "bad.example.com"
    for bad in ([], [{"type": "command_line", "value": "-enc"}], [{"type": "file", "value": "dir\\x.exe"}],
                [{"type": "sha1", "value": "x"}], [{"type": "event_id", "value": "99999"}],
                [{"type": "event_text", "value": "ab"}], [{"type": "ip", "value": "1.2.3"}],
                [{"type": "kb", "value": f"KB{i:07d}"} for i in range(11)]):
        with pytest.raises(fs.SearchError):
            fs.validated_indicators(bad)
    # Text search never reaches events carrying command lines or scripts.
    _, cond, _ = fs._ch_query("events", {"type": "event_text", "value": "mimikatz"})
    for fragment in ("4688", "4104", "event_id IN (1)"):
        assert fragment in cond
    # Channels other than the canonical few are stored in lower case (server_event_service.normalize):
    # the exclusions and the Sysmon network/DNS conditions must match that spelling.
    from app.services.server_event_service import normalize
    stored = normalize({"event_time": "2026-12-12T10:00:00Z", "record_id": 1, "event_id": 1, "provider": "Sysmon",
                        "log_name": "Microsoft-Windows-Sysmon/Operational"})["log_name"]
    assert stored == "microsoft-windows-sysmon/operational"
    assert f"lower(log_name) = '{stored}' AND event_id IN (1)" in cond
    assert "lower(log_name) = 'microsoft-windows-powershell/operational' AND event_id IN (4103, 4104)" in cond
    for kind, value in (("ip", "10.0.0.1"), ("domain", "bad.example.com")):
        _, net, _ = fs._ch_query("network_events", {"type": kind, "value": value})
        assert f"lower(log_name) = '{stored}'" in net and f"lower(log_name) = '{stored}'" in fs.present_sql(kind)
    assert fs.overall(["found", "unavailable"]) == "found"
    assert fs.overall(["not_found", "unavailable"]) == "unavailable", "never inferred from a source that could not answer"
    assert fs.overall(["not_found", "not_found"]) == "not_found"


# ── Disposable PostgreSQL ───────────────────────────────────────────

def _server(db, name, *, caps=(pi.CAPABILITY,), tags=(), agent=True, platform="windows", limits=None,
            filters=None, heartbeat="now()", events_at=None, events_error=None, exec_status=None):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags, os_type) "
                        "VALUES ($1, $1, '192.0.2.30', 'agent', $2::jsonb, $3) RETURNING id",
                        name, list(tags), platform))
    if agent:
        policy = None
        if limits is not None or filters is not None:
            policy = db.scalar("INSERT INTO agent_policies (name, platform, cardinality_limits, event_log_filters) "
                               "VALUES ($1, 'windows', $2::jsonb, COALESCE($3::jsonb, '[]'::jsonb)) RETURNING id",
                               f"pol-{name}", limits or {}, filters)
        db.execute("INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
                   "api_key_hash, last_heartbeat_at, capabilities, policy_id, process_execution_status, "
                   f"process_execution_status_at) VALUES ($1, $2, $1, $3, '1.18.0', 'online', now(), repeat('a', 64), "
                   f"{heartbeat}, $4::jsonb, $5, $6::jsonb, CASE WHEN $6::jsonb IS NULL THEN NULL ELSE now() END)",
                   f"uid-{name}", sid, platform, list(caps), policy, exec_status)
        if events_at is not None or events_error:
            db.execute("INSERT INTO agent_collector_state (server_id, collector, last_received_at, error, error_since) "
                       f"VALUES ($1, 'events', {events_at or 'NULL'}, $2, CASE WHEN $2::text IS NULL THEN NULL "
                       "ELSE now() END)", sid, events_error)
    return sid


EVENTS = "event_details_v1"
EXEC_OK = {"sources": [{"source": "security_4688", "state": "ok"}, {"source": "sysmon_1", "state": "ok"}]}


async def _with_session(db, fn):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(db.url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            out = await fn(session)
            await session.commit()
            return out
    finally:
        await engine.dispose()


def _store(db, sid, inventory):
    return asyncio.run(_with_session(db, lambda s: pi.store(s, sid, inventory)))


UPDATES = {"items": [{"kb": "KB5034441", "description": "Security Update", "installed_on": "2026-11-12"},
                     {"kb": "KB5035845", "description": "Update"}],
           "complete": True, "pending_restart": False, "pending_reasons": []}


def test_store_replace_and_required_kb_baseline(pg_db):
    from app.services import baseline_service
    db = pg_db
    has = _server(db, "pi-has")
    lacks = _server(db, "pi-lacks")
    never = _server(db, "pi-never")
    cut = _server(db, "pi-cut")
    stale = _server(db, "pi-stale")
    assert _store(db, has, {"updates": UPDATES, "scheduled_tasks": {"items": [
        {"path": "\\Microsoft\\Windows\\Defrag\\ScheduledDefrag", "images": ["%windir%\\system32\\defrag.exe"]}],
        "complete": True}}) is True
    assert _store(db, lacks, {"updates": {"items": [{"kb": "KB1000001"}], "complete": True}})
    assert _store(db, cut, {"updates": {"items": [{"kb": "KB1000001"}], "complete": False}})
    assert _store(db, stale, {"updates": UPDATES})
    db.execute("UPDATE server_update_status SET updates_reported_at = now() - interval '2 days' WHERE server_id = $1", stale)
    assert _store(db, has, {"scheduled_tasks": {"items": [], "complete": True}}) is False, "tasks only: no re-evaluation"
    assert db.scalar("SELECT count(*) FROM server_scheduled_tasks WHERE server_id = $1", has) == 0, "replaced"
    assert db.scalar("SELECT count(*) FROM server_installed_updates WHERE server_id = $1", has) == 2, "kept"
    _store(db, has, {"updates": {**UPDATES, "items": UPDATES["items"][:1]}})
    assert db.scalar("SELECT count(*) FROM server_installed_updates WHERE server_id = $1", has) == 1

    bid = db.scalar("INSERT INTO software_baselines (name, os_type) VALUES ('pi-base', 'windows') RETURNING id")
    db.execute("INSERT INTO software_baseline_rules (baseline_id, rule_type, package_match, match_type) "
               "VALUES ($1, 'required_kb', 'KB5034441, KB9999999', 'exact')", bid)
    for sid in (has, lacks, never, cut, stale):
        asyncio.run(_with_session(db, lambda s, sid=sid: baseline_service.evaluate_server(s, sid, commit=False)))
    rows = dict(db.query("SELECT server_id::text, status FROM server_baseline_results"))
    assert rows == {has: "compliant", lacks: "missing"}, "unknown, cut and stale lists are not evaluated"
    alert = db.scalar("SELECT message FROM alerts WHERE server_id = $1", lacks)
    assert alert and "required update" in alert


def test_patches_api_and_scope(pg_db):
    db = pg_db
    a = _server(db, "pi-a", tags=["iis"])
    b = _server(db, "pi-b", tags=["db"])
    unknown = _server(db, "pi-u", tags=["iis"])
    _store(db, a, {"updates": UPDATES})
    _store(db, b, {"updates": {"items": [{"kb": "KB5099999", "title": "Hidden"}], "complete": True}})
    with api_client(db, role="pi-iis", permissions=["inventory.view", "servers.view"], scope_tags=("iis",)) as c:
        cat = c.get("/api/v1/inventory/patches").json()
        assert {i["kb"] for i in cat["items"]} == {"KB5034441", "KB5035845"}, "out-of-scope KBs never show"
        assert cat["summary"]["reporting"] == 1
        got = c.get("/api/v1/inventory/patches/servers", params={"kb": "KB5034441"}).json()
        states = {i["server_id"]: i["state"] for i in got["items"]}
        assert states == {a: "has", unknown: "unknown"} and got["counts"] == {"has": 1, "lacks": 0, "unknown": 1}
        assert c.get("/api/v1/inventory/patches/servers", params={"kb": "nope"}).status_code == 422
        assert c.get(f"/api/v1/servers/{b}/patches").status_code == 404
        detail = c.get(f"/api/v1/servers/{a}/patches").json()
        assert detail["status"]["pending_restart"] is False and detail["updates"][0]["title"] is None


class FakeCH:
    """Answers by table and indicator; records every statement."""

    def __init__(self, hits: dict, present: set, fail: str = ""):
        self.hits, self.present, self.fail, self.sql = hits, present, fail, []

    async def query(self, sql, parameters=None):
        self.sql.append(sql)
        if self.fail and self.fail in sql:
            raise RuntimeError("down")
        if "count() AS n" in sql:
            return SimpleNamespace(result_rows=[(s, 5) for s in self.present])
        for key, rows in self.hits.items():
            if key in sql:
                return SimpleNamespace(result_rows=rows)
        return SimpleNamespace(result_rows=[])


def test_fleet_search_answers_every_source(pg_db, monkeypatch):
    from app.core import database

    db = pg_db
    exec_on = {"process_execution": {"enabled": True}}
    w1 = _server(db, "fs-w1", caps=(pi.CAPABILITY, "process_exec_v1", EVENTS), limits=exec_on, tags=["iis"],
                 events_at="now()", exec_status=EXEC_OK)
    w2 = _server(db, "fs-w2", caps=(pi.CAPABILITY, "process_exec_v1", EVENTS), tags=["iis"],  # record off
                 events_at="now()")
    old = _server(db, "fs-old", caps=(), tags=["iis"])
    lin = _server(db, "fs-lin", platform="linux", caps=(), tags=["iis"])
    bare = _server(db, "fs-bare", agent=False, tags=["iis"])
    hidden = _server(db, "fs-hidden", tags=["db"])
    _store(db, w1, {"updates": UPDATES})
    _store(db, w2, {"updates": {"items": [{"kb": "KB1000001"}], "complete": False}})
    db.execute("INSERT INTO server_software_inventory (server_id, package_name, version) VALUES "
               "($1, 'Evil RAT', '1.0'), ($2, 'Other', '2')", w1, w2)
    db.execute("UPDATE server_software_inventory SET updated_at = now() - interval '3 days' WHERE server_id = $1", w2)
    ts = NOW.replace(tzinfo=None)
    fake = FakeCH({"sha256 = {v:String}": [(w1, 3, ts, ts, "C:\\Temp\\evil.exe"), (w2, 1, ts, ts, "C:\\x.exe")],
                   "event_id = {id:UInt32}": [(w2, 2, ts, ts, "Security 4625 Microsoft-Windows-Security-Auditing")]},
                  present={w1})
    monkeypatch.setattr(database, "ThreadedClickHouse", lambda: fake)
    body = {"indicators": [{"type": "kb", "value": "KB5034441"}, {"type": "software", "value": "evil"},
                           {"type": "sha256", "value": SHA256}, {"type": "event_id", "value": "4625"},
                           {"type": "ip", "value": "198.51.100.7"}, {"type": "sha1", "value": "e" * 40}],
            "hours": 48, "reason": "IOC sweep"}
    with api_client(db, role="fs-iis", permissions=["servers.view"], scope_tags=("iis",), username="fs-viewer",
                    persist_user=True) as c:
        assert c.post("/api/v1/agent-fleet/searches", json={**body, "live": True}).status_code == 403
        assert c.post("/api/v1/agent-fleet/searches", json={**body, "hours": 24 * 30}).status_code == 422, \
            "the window is bounded by the retention"
        r = c.post("/api/v1/agent-fleet/searches", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["servers"] == 5, "every server in scope, agents or not; never the hidden one"
        got = c.get(f"/api/v1/agent-fleet/searches/{r.json()['id']}").json()
    by = {s["server_id"]: s["indicators"] for s in got["servers"]}
    assert hidden not in by

    def src(sid, i, source):
        a = by[sid][i]["sources"][source]
        return a["state"], a["reason"]

    # KB: found / unknown lists are unavailable, each with its reason.
    assert src(w1, 0, "updates") == ("found", None)
    assert src(w2, 0, "updates")[0] == "unavailable" and "cut at 2,000" in src(w2, 0, "updates")[1]
    assert "older than 1.18.0" in src(old, 0, "updates")[1]
    assert src(lin, 0, "updates") == ("unavailable", "not a Windows agent")
    # Software: found / stale list unavailable / never reported.
    assert src(w1, 1, "software")[0] == "found" and by[w1][1]["sources"]["software"]["sample"] == "Evil RAT 1.0"
    assert "older than 24 h" in src(w2, 1, "software")[1]
    assert src(bare, 1, "software") == ("unavailable", "no software inventory reported")
    # Execution record: found / off in policy / too old / no agent.
    assert src(w1, 2, "executions")[0] == "found" and by[w1][2]["sources"]["executions"]["hits"] == 3
    assert src(w2, 2, "executions") == ("found", "recorded earlier; now the execution record is off in this "
                                                  "server's policy"), "a past find stays visible"
    assert "older than 1.17.0" in src(old, 2, "executions")[1]
    assert src(bare, 2, "executions") == ("unavailable", "no agent")
    assert src(w1, 2, "live") == ("unavailable", "no live check was run with this search")
    assert by[w1][2]["state"] == "found" and by[w2][2]["state"] == "found"
    assert src(old, 2, "executions")[0] == "unavailable" and by[old][2]["state"] == "unavailable"
    # Events: found on w2, not found on w1 (searchable), Linux unavailable.
    assert src(w2, 3, "events")[0] == "found" and src(w1, 3, "events") == ("not_found", None)
    assert src(lin, 3, "events") == ("unavailable", "not a Windows agent")
    assert by[w1][3]["state"] == "not_found"
    # Network: searchable only where such events are collected.
    assert src(w1, 4, "network_events") == ("not_found", None)
    assert "no Sysmon network" in src(w2, 4, "network_events")[1]
    # SHA-1: only a live check answers.
    assert by[w1][5]["state"] == "unavailable"
    audit = json.loads(db.scalar("SELECT metadata::text FROM audit_logs WHERE action = 'fleet_search.run'"))
    assert audit["servers"] == 5 and audit["indicators"][0] == {"type": "kb", "value": "KB5034441"}
    assert not any("message" in s.split("WHERE")[0] for s in fake.sql), "event text is never selected"

    # A store that cannot be read is unavailable for that source only; the
    # live check answers per server (pending, or unavailable on an old agent).
    w3 = _server(db, "fs-w3", caps=(pi.CAPABILITY, "file_check_v1", "file_check_v2", EVENTS), events_at="now()")
    _store(db, w3, {"updates": UPDATES})
    fake2 = FakeCH({}, present=set(), fail="host_process_executions")
    monkeypatch.setattr(database, "ThreadedClickHouse", lambda: fake2)
    with api_client(db, role="admin", username="fs-admin", persist_user=True) as c:
        r = c.post("/api/v1/agent-fleet/searches", json={
            "indicators": [{"type": "sha256", "value": SHA256}, {"type": "kb", "value": "KB5034441"},
                           {"type": "file", "value": "C:\\inetpub\\*.aspx"}],
            "server_ids": [w1, w3], "live": True})
        assert r.status_code == 200, r.text
        assert r.json()["file_check_id"]
        got = c.get(f"/api/v1/agent-fleet/searches/{r.json()['id']}").json()
        params = json.loads(db.scalar("SELECT params::text FROM agent_commands WHERE command = 'file_check'"))
    by = {s["server_id"]: s["indicators"] for s in got["servers"]}
    e = by[w1][0]["sources"]["executions"]
    assert e["state"] == "unavailable" and "try again" in e["reason"]
    assert by[w1][0]["sources"]["live"] == {**by[w1][0]["sources"]["live"], "state": "unavailable",
                                            "reason": "the agent is older than 1.17.0"}
    assert by[w3][0]["sources"]["live"]["state"] == "pending" and by[w3][1]["state"] == "found"
    assert by[w3][2]["state"] == "pending"
    assert params["paths"] == ["C:\\inetpub\\*.aspx"], "a live check asks the paths; hashes are matched in them"


def test_sources_without_evidence_never_answer_not_found(pg_db, monkeypatch):
    """Windows validator, Phase 3: an offline agent, a collector that sent
    nothing, reports an error or is late, an execution record with no source
    status or failing sources, and a policy that does not collect the event
    are unavailable with the reason; only a collecting source is not_found."""
    from app.core import database

    db = pg_db
    on = {"process_execution": {"enabled": True}}
    caps = (pi.CAPABILITY, "process_exec_v1", EVENTS)
    system_only = [{"channel": "System", "levels": ["critical", "error", "warning"]}]
    ok = _server(db, "nx-ok", caps=caps, limits=on, events_at="now()", exec_status=EXEC_OK)
    offline = _server(db, "nx-offline", caps=caps, limits=on, heartbeat="now() - interval '2 hours'",
                      events_at="now() - interval '2 hours'", exec_status=EXEC_OK)
    quiet = _server(db, "nx-quiet", caps=caps, limits=on)  # nothing ever received
    broken = _server(db, "nx-broken", caps=caps, limits=on, events_at="now()", events_error="Security: access denied",
                     exec_status={"sources": [{"source": "security_4688", "state": "error", "error": "audit off"}]})
    late = _server(db, "nx-late", caps=caps, limits=on, events_at="now() - interval '3 days'",
                   exec_status={"sources": [{"source": "security_4688", "state": "ok"},
                                            {"source": "sysmon_1", "state": "absent"}]})
    narrow = _server(db, "nx-narrow", caps=caps, limits=on, filters=system_only, events_at="now()",
                     exec_status=EXEC_OK)
    nodetail = _server(db, "nx-nodetail", caps=(pi.CAPABILITY,), limits=on)
    monkeypatch.setattr(database, "ThreadedClickHouse", lambda: FakeCH({}, present=set()))
    with api_client(db, role="admin", username="nx-admin", persist_user=True) as c:
        r = c.post("/api/v1/agent-fleet/searches", json={
            "indicators": [{"type": "sha256", "value": SHA256}, {"type": "event_id", "value": "Security:4625"},
                           {"type": "event_text", "value": "mimikatz"}],
            "server_ids": [ok, offline, quiet, broken, late, narrow, nodetail], "hours": 24})
        assert r.status_code == 200, r.text
        got = c.get(f"/api/v1/agent-fleet/searches/{r.json()['id']}").json()
    by = {s["server_id"]: s["indicators"] for s in got["servers"]}

    def src(sid, i, source):
        a = by[sid][i]["sources"][source]
        return a["state"], a["reason"] or ""

    assert src(ok, 0, "executions") == ("not_found", "") and src(ok, 2, "events") == ("not_found", "")
    assert by[ok][0]["state"] == "unavailable", "the live source did not answer"
    for i, source in ((0, "executions"), (1, "events"), (2, "events")):
        state, why = src(offline, i, source)
        assert state == "unavailable" and "offline" in why, (source, why)
    assert src(quiet, 0, "executions")[0] == "unavailable" and "no source status" in src(quiet, 0, "executions")[1]
    assert src(quiet, 2, "events") == ("unavailable", "no Windows events received from this server")
    assert "audit off" in src(broken, 0, "executions")[1]
    assert src(broken, 2, "events")[0] == "unavailable" and "access denied" in src(broken, 2, "events")[1]
    assert src(late, 2, "events")[0] == "unavailable" and "no data for" in src(late, 2, "events")[1]
    state, why = src(late, 0, "executions")
    assert state == "unavailable" and "incomplete" in why and "Sysmon not present" in why, \
        "one source of two missing cannot prove absence"
    assert src(narrow, 1, "events") == ("unavailable", "this server's policy does not collect Security 4625")
    assert src(narrow, 2, "events") == ("not_found", ""), "text over what is collected"
    assert src(nodetail, 2, "events") == ("unavailable", "the agent does not send event details")
    for sid in (offline, quiet, broken, late, nodetail):
        assert all(x["state"] != "not_found" for x in by[sid]), sid


def test_searches_purged_with_the_retention(pg_db):
    from app.services import file_checks as fc
    db = pg_db
    old = db.scalar("INSERT INTO fleet_searches (indicators, hours, created_at) "
                    "VALUES ('[]'::jsonb, 24, now() - interval '20 days') RETURNING id")
    db.scalar("INSERT INTO fleet_searches (indicators, hours) VALUES ('[]'::jsonb, 24) RETURNING id")
    out = asyncio.run(_with_session(db, lambda s: fc.purge(s, 14)))
    assert out["searches"] == 1
    assert db.scalar("SELECT count(*) FROM fleet_searches WHERE id = $1", old) == 0
    assert db.scalar("SELECT count(*) FROM fleet_searches") == 1


def test_required_kb_rules_are_normalised_on_save(pg_db):
    db = pg_db
    with api_client(db, role="admin", username="pi-base-admin", persist_user=True) as c:
        bad = c.post("/api/v1/server-baselines", json={"name": "pi-bad", "rules": [
            {"rule_type": "required_kb", "package_match": "Chrome"}]})
        assert bad.status_code == 422
        r = c.post("/api/v1/server-baselines", json={"name": "pi-kb", "os_type": "windows", "rules": [
            {"rule_type": "required_kb", "package_match": "kb5034441 5035845", "match_type": "regex", "min_version": "1"}]})
        assert r.status_code == 200, r.text
    row = db.query("SELECT package_match, match_type, min_version FROM software_baseline_rules r "
                   "JOIN software_baselines b ON b.id = r.baseline_id WHERE b.name = 'pi-kb'")
    assert [tuple(x) for x in row] == [("KB5034441, KB5035845", "exact", None)]


def test_clickhouse_queries_never_alias_over_server_id():
    # Windows validator, Phase 3: in ClickHouse a SELECT alias is visible in WHERE, so
    # "toString(server_id) AS server_id" turned "server_id IN {ids:Array(UUID)}" into a string
    # comparison and every positive control came back empty. Real-ClickHouse coverage:
    # scripts/dev/clickhouse-upgrade/fleet_search_test.py (CI clickhouse-upgrade job).
    import re
    sqls = [fs.present_sql("ip"), fs.present_sql("domain")]
    for source, kind, value in [("executions", "file", "a.exe"), ("executions", "sha256", "a" * 64),
                                ("events", "event_id", "42"), ("events", "event_text", "x"),
                                ("network_events", "ip", "192.0.2.1"), ("network_events", "url", "https://a.invalid/")]:
        table, cond, _ = fs._ch_query(source, {"type": kind, "value": value})
        sqls.append(fs.ch_sql(table, cond))
    for sql in sqls:
        select = sql.split(" FROM ", 1)[0]
        aliases = set(re.findall(r"\bAS (\w+)", select))
        assert not aliases & set(re.findall(r"\b(\w+)\b", sql.split(" FROM ", 1)[1])), sql
        assert "AS server_key" in select
