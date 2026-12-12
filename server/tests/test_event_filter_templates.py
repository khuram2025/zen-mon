"""Event filter conditions and templates (NemesIIS response plan, Phase 1 part 3).

Unit tests for ``event_log_policy`` conditions (validation, merging, sending
them only to agents with ``event_filter_v2``), the template catalogue and the
prerequisites it implies, and the Windows event rule coverage check; then
disposable-PostgreSQL tests (pg_fixture, never the appliance database) for the
policy API, /agents/config and the coverage page.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import collection_coverage as cc
from app.services import event_log_policy as elp
from app.services import event_templates as et
from app.services import windows_event_alerts as wea

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

WU = {"channel": "System", "levels": ["information", "error"], "ids": [19, 20],
      "provider": "Microsoft-Windows-WindowsUpdateClient"}
LOGON = {"channel": "Security", "levels": ["audit"], "ids": [4625], "field": {"name": "TargetUserName", "value": "admin"}}


# ── Validation ───────────────────────────────────────────────────────────────

def test_conditions_are_validated_and_stored():
    stored = elp.validated_filters([
        {**WU, "provider": "  Microsoft-Windows-WindowsUpdateClient  "},
        {"channel": "Application", "levels": ["error"], "exclude_ids": [1000, "1001", 1000], "message": " denied "},
        {**LOGON, "provider": "", "field": {}},
    ])
    assert stored == [
        WU,
        {"channel": "Application", "levels": ["error"], "exclude_ids": [1000, 1001], "message": "denied"},
        {"channel": "Security", "levels": ["audit"], "ids": [4625]},
    ]
    bad = [
        ({"channel": "System", "levels": ["error"], "provider": "x' or '1'='1"}, "quotes"),
        ({"channel": "System", "levels": ["error"], "ids": [1], "exclude_ids": [2]}, "not both"),
        ({"channel": "System", "levels": ["error"], "exclude_ids": list(range(1, 22))}, "20 excluded"),
        ({"channel": "System", "levels": ["error"], "field": {"name": "a b", "value": "x"}}, "Field name"),
        ({"channel": "System", "levels": ["error"], "field": {"name": "User", "value": ""}}, "empty"),
        ({"channel": "System", "levels": ["error"], "field": "User=x"}, "name and a value"),
        ({"channel": "System", "levels": ["error"], "message": "ab"}, "3 to 128"),
    ]
    for f, words in bad:
        with pytest.raises(ValueError, match=words):
            elp.validated_filters([f])


def test_conditioned_filters_are_kept_apart_and_dropped_only_when_covered():
    plain = [{"channel": "System", "levels": ["critical", "error"]}, {"channel": "Application", "levels": ["error"]}]
    assert elp.normalized(plain) == plain, "a plain list is sent as it was (bookmarks stay valid)"
    out = elp.normalized(elp.validated_filters(plain + [
        WU,                                                  # error is taken whole: only information is left
        {**WU, "levels": ["information"]},                   # the same condition: merged
        {"channel": "System", "levels": ["error"], "provider": "Disk"},   # fully covered by System: error
        LOGON,
    ]))
    assert out == plain + [{**WU, "levels": ["information"]}, LOGON]


def test_conditions_reach_only_agents_that_support_them():
    limits = {"event_filter_mode": "add", "event_profile": 0}
    full = elp.config_filters([WU, LOGON], limits, detailed=True, conditions=True)
    # The preset takes System errors whole, so Windows Update keeps only its information level.
    assert full[-2:] == [{**WU, "levels": ["information"]}, LOGON]
    legacy = elp.config_filters([WU, LOGON], limits, detailed=True)
    assert not any(elp.has_conditions(f) for f in legacy) and legacy == elp.role_filters(0), \
        "an older agent would ignore the conditions and collect more"
    # Replace mode with only conditioned lines: an older agent gets the preset, never an empty list.
    replace = elp.config_filters([LOGON], {"event_filter_mode": "replace"}, detailed=True)
    assert replace == elp.role_filters(0)
    assert elp.config_filters([LOGON], {"event_filter_mode": "replace"}, detailed=False, conditions=True) \
        == elp.DEFAULT_FILTERS, "agents without detailed events never get conditions"


# ── Templates ────────────────────────────────────────────────────────────────

def test_every_template_is_a_valid_filter_and_busy_ones_are_not_offered():
    cat = et.catalogue()
    assert len({t["key"] for t in cat}) == len(cat)
    for t in cat:
        assert elp.validated_filters([t["filter"]]) == [t["filter"]], t["key"]
        assert set(t["requires"]) <= set(cc.PREREQUISITES), t["key"]
    offered = {t["key"] for t in cat if t["offered"]}
    assert {"process_created", "sysmon_process_created", "sysmon_network", "sysmon_dns"}.isdisjoint(offered)
    assert {"audit_log_cleared", "logon_failed", "service_installed_security", "scheduled_task_created",
            "user_created", "powershell_script_block", "sysmon_file_created", "sysmon_registry_value",
            "windows_update_install"} <= offered
    # All offered templates added to every role preset stay inside the agent's limits.
    own = [t["filter"] for t in cat if t["offered"]]
    for profile in range(4):
        elp.check_policy(own, {"event_filter_mode": "add", "event_profile": profile})


def test_security_log_cleared_level_and_coverage():
    match = {"channel": "security", "event_ids": [1102]}
    template = next(t["filter"] for t in et.TEMPLATES if t["key"] == "audit_log_cleared")
    assert template == {"channel": "Security", "levels": ["information"], "ids": [1102]}
    assert wea.collects([template], match) == "yes"
    assert wea.collects(elp.config_filters([], {"event_profile": 1}, detailed=True), match) == "yes"
    audit_only = dict(template, levels=["audit"])
    assert wea.collects([audit_only], match) == "no"
    assert wea.collects([dict(audit_only, ids=[1102, 4625])], dict(match, event_ids=[1102, 4625])) == "partly"
    assert wea.collects([dict(template, ids=[])], match) == "level"
    assert wea.collects([dict(template, channel="System", levels=["error"])], dict(match, channel="System")) == "yes"


def test_needed_prerequisites():
    by_key = {t["key"]: t["filter"] for t in et.TEMPLATES}
    assert et.needed_prerequisites(elp.role_filters(1)) == []
    assert et.needed_prerequisites([by_key["sysmon_file_created"], by_key["powershell_script_block"]]) == [
        "sysmon", "powershell_script_block_logging"]
    assert et.needed_prerequisites([by_key["process_created"]]) == ["process_creation_audit", "process_command_line"]
    # A whole Security audit level includes 4688; excluding it removes the need.
    assert et.needed_prerequisites([{"channel": "security", "levels": ["audit"]}])[0] == "process_creation_audit"
    assert et.needed_prerequisites([{"channel": "Security", "levels": ["audit"], "exclude_ids": [4688]}]) == []
    assert et.needed_prerequisites([{"channel": "Microsoft-Windows-PowerShell/Operational", "levels": ["warning"],
                                     "ids": [4103]}]) == []


# ── Windows event rule coverage ──────────────────────────────────────────────

def test_rule_coverage_knows_the_conditions():
    match = {"channel": "Security", "event_ids": [4625, 4740]}
    assert wea.collects([{"channel": "Security", "levels": ["audit"], "ids": [4625, 4740]}], match) == "yes"
    assert wea.collects([LOGON, {"channel": "Security", "levels": ["audit"], "ids": [4740]}], match) == "narrower"
    assert wea.collects([{**LOGON, "ids": [4625, 4740]}], {**match, "field": LOGON["field"]}) == "yes", \
        "the rule requires the same field"
    assert wea.collects([{"channel": "Security", "levels": ["audit"], "exclude_ids": [4740]}], match) == "partly"
    assert wea.collects([{"channel": "Security", "levels": ["audit"], "exclude_ids": [4740, 4625]}], match) == "no"
    assert wea.collects([{"channel": "Security", "levels": ["audit"], "message": "admin"}], match) == "narrower"
    system = {"channel": "System", "event_ids": [19]}
    assert wea.collects([WU], {**system, "provider": "microsoft-windows-windowsupdateclient"}) == "yes"
    assert wea.collects([WU], system) == "narrower"


def test_a_missing_prerequisite_the_policy_needs_is_an_error():
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    status = cc.validate_status({"prerequisites": [{"key": "sysmon", "state": "missing"},
                                                   {"key": "process_creation_audit", "state": "missing"}],
                                 "checked_at": (now - timedelta(minutes=5)).isoformat()})
    row = {"platform": "windows", "capabilities": ["event_details_v1", cc.CAPABILITY, elp.CONDITIONS_CAPABILITY],
           "feature_flags": {}, "cardinality_limits": {"event_filter_mode": "add"},
           "event_log_filters": [{"channel": "Microsoft-Windows-Sysmon/Operational", "levels": ["information"],
                                  "ids": [11]}]}
    needed = cc.needed_prerequisites(row)
    assert needed == ["sysmon"]
    c = cc.prerequisites_cell(row, status, now, needed)
    assert c["state"] == "error"
    assert c["detail"] == ("the policy collects events that need: Sysmon (missing; also missing: "
                           "Process creation auditing)")
    assert cc.prerequisites_cell(row, status, now, [])["state"] == "warning"
    assert cc.needed_prerequisites({**row, "feature_flags": {"event_log": False}}) == [], "collection off"


# ── PostgreSQL ───────────────────────────────────────────────────────────────

@pytest.fixture
def as_agent(monkeypatch):
    from sqlalchemy import text
    from app.api.v1 import agents

    async def _auth(agent_id, token, db):
        return dict((await db.execute(text("SELECT * FROM agents WHERE id = :id"), {"id": agent_id})).mappings().first())

    monkeypatch.setattr(agents, "_authenticate", _auth)
    monkeypatch.setattr(agents, "_client_ip", lambda request: "192.0.2.99")


def add_agent(db, name, caps):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode) "
                        "VALUES ($1, $1, '192.0.2.30', 'agent') RETURNING id", name))
    return sid, str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, api_key_hash, "
        "last_heartbeat_at, capabilities, policy_id) VALUES ($1, $2, $1, 'windows', '1.16.0', 'online', now(), "
        "repeat('a', 64), now(), $3::jsonb, (SELECT id FROM agent_policies WHERE name = 'Windows Baseline')) "
        "RETURNING id", name, sid, list(caps)))


def test_policy_api_templates_preview_and_config(pg_db, as_agent):
    db = pg_db
    db.execute("UPDATE agent_policies SET event_log_filters = $1::jsonb, "
               "cardinality_limits = cardinality_limits || '{\"event_filter_mode\": \"add\"}'::jsonb "
               "WHERE name = 'Windows Baseline'", [WU, LOGON])
    _, new = add_agent(db, "new-01", ["event_details_v1", elp.CONDITIONS_CAPABILITY])
    _, old = add_agent(db, "old-01", ["event_details_v1"])
    with api_client(db, role="admin") as c:
        cat = c.get("/api/v1/agent-policies/event-templates").json()
        assert [t["key"] for t in cat["templates"]] == [t["key"] for t in et.TEMPLATES]

        prev = c.post("/api/v1/agent-policies/event-log-preview",
                      json={"event_log_filters": [LOGON], "cardinality_limits": {"event_filter_mode": "add"}}).json()
        assert prev["conditions"][-1] == LOGON and LOGON not in prev["detailed"]
        bad = c.post("/api/v1/agent-policies/event-log-preview",
                     json={"event_log_filters": [{**LOGON, "field": {"name": "x", "value": "a'b"}}]})
        assert bad.status_code == 422 and "quotes" in bad.text

        sent = {}
        for aid in (new, old):
            r = c.get("/api/v1/agents/config", headers={"X-Agent-Id": aid, "Authorization": "Bearer t"})
            assert r.status_code == 200, r.text
            sent[aid] = r.json()
    assert LOGON in sent[new]["event_log_filters"] and {**WU, "levels": ["information"]} in sent[new]["event_log_filters"]
    assert not any(elp.has_conditions(f) for f in sent[old]["event_log_filters"])
    assert sent[new]["etag"] != sent[old]["etag"], "an upgraded agent fetches again"


def test_coverage_page_reports_a_needed_missing_prerequisite(pg_db, as_agent):
    db = pg_db
    db.execute("UPDATE agent_policies SET event_log_filters = $1::jsonb WHERE name = 'Windows Baseline'",
               [{"channel": "Microsoft-Windows-Sysmon/Operational", "levels": ["information"], "ids": [11]}])
    sid, aid = add_agent(db, "iis-01", ["event_details_v1", cc.CAPABILITY, elp.CONDITIONS_CAPABILITY])
    with api_client(db, role="admin") as c:
        r = c.post("/api/v1/agents/heartbeat", headers={"X-Agent-Id": aid, "Authorization": "Bearer t"}, json={
            "version": "1.16.0", "capabilities": ["event_details_v1", cc.CAPABILITY, elp.CONDITIONS_CAPABILITY],
            "collection": {"prerequisites": [{"key": "sysmon", "state": "missing"}],
                           "checked_at": datetime.now(timezone.utc).isoformat()}})
        assert r.status_code == 200, r.text
        row = next(i for i in c.get("/api/v1/agent-fleet/coverage").json()["items"] if i["server_id"] == sid)
    assert row["cells"]["prerequisites"]["state"] == "error"
    assert row["cells"]["prerequisites"]["detail"] == "the policy collects events that need: Sysmon (missing)"
    assert row["overall"] == "problem"
