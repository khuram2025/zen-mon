"""Alert rules on collected Windows events (migrate-222, app.services.windows_event_alerts)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import alert_expiry
from app.services import host_alert_service as host
from app.services import recommended_rules as rec
from app.services import rule_conditions as rc
from app.services import server_event_service as events
from app.services import windows_event_alerts as wea
from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)
from test_server_availability_alerts import CHANNEL, add_server, incidents, run, session


def event(record_id=1, **changes):
    return {"event_time": datetime.now(timezone.utc).isoformat(), "record_id": record_id,
            "log_name": "Security", "provider": "Microsoft-Windows-Eventlog", "event_id": 1102,
            "level": "audit", "message": "The audit log was cleared.\r\nSubject: ...",
            "fields": {"SubjectUserName": "mallory", "SubjectDomainName": "CORP"}, **changes}


# ── What a rule matches ─────────────────────────────────────────────────────

def test_a_match_is_stored_in_one_shape():
    m = wea.validate_match({"channel": " security ", "event_ids": ["4698, 4697", 4697],
                            "provider": "  ", "field": {"name": "TaskName", "value": " \\Evil "}})
    assert m == {"channel": "Security", "event_ids": [4697, 4698],
                 "field": {"name": "TaskName", "value": "\\Evil"}}
    assert wea.describe(m) == "Security events 4697, 4698 where TaskName is \\Evil"
    # Other channels are stored the way ingest stores them (case-folded).
    assert wea.validate_match({"channel": "Microsoft-Windows-PowerShell/Operational", "event_ids": [4104]})[
        "channel"] == "microsoft-windows-powershell/operational"


@pytest.mark.parametrize("raw, words", [
    (None, "channel and event IDs"),
    ({"event_ids": [1]}, "Name the event log channel"),
    ({"channel": "System"}, "at least one event ID"),
    ({"channel": "System", "event_ids": ["x"]}, "not a number"),
    ({"channel": "System", "event_ids": [-1]}, "out of range"),
    ({"channel": "System", "event_ids": list(range(21))}, "at most 20"),
    ({"channel": "System", "event_ids": [1], "field": {"name": "A"}}, "both a name and a value"),
    ({"channel": "System", "event_ids": [1], "level": "error"}, "Unknown event match keys: level"),
])
def test_a_match_that_cannot_work_is_refused(raw, words):
    with pytest.raises(wea.MatchError, match=words):
        wea.validate_match(raw)


def test_matching_ignores_case_except_nothing():
    m = wea.validate_match({"channel": "Security", "event_ids": [4697], "provider": "microsoft-windows-security-auditing",
                            "field": {"name": "servicename", "value": "psexesvc"}})
    e = events.normalize(event(event_id=4697, provider="Microsoft-Windows-Security-Auditing",
                               fields={"ServiceName": "PSEXESVC"}))
    assert wea.matches(m, e)
    assert not wea.matches(m, {**e, "event_id": 4698})
    assert not wea.matches(m, {**e, "log_name": "System"})
    assert not wea.matches(m, {**e, "provider": "Other"})
    assert not wea.matches(m, {**e, "fields": {"ServiceName": "PSEXESVC2"}})
    assert not wea.matches(m, {**e, "fields": {}})


def test_a_windows_event_never_combines_with_other_conditions():
    with pytest.raises(rc.TreeError, match="Windows event"):
        rc.validate_tree({"logic": "AND", "items": [
            {"metric": "host_windows_event", "operator": ">=", "threshold": 1},
            {"metric": "host_cpu_pct", "operator": ">", "threshold": 90}]}, "server")


def test_collection_coverage_of_an_agent_policy():
    m = wea.validate_match({"channel": "Security", "event_ids": [4697, 4698]})
    named = [{"channel": "Security", "levels": ["audit"], "ids": [4697, 4698]}]
    assert wea.collects(named, m) == "yes"
    assert wea.collects([{"channel": "Security", "levels": ["audit"], "ids": [4697]}], m) == "partly"
    assert wea.collects([{"channel": "security", "levels": ["audit"]}], m) == "level"
    assert wea.collects([{"channel": "System", "levels": ["error"]}], m) == "no"


def test_a_recommendation_is_covered_by_a_wider_rule_on_the_channel():
    item = rec.find("windows_audit_log_cleared")
    rule = {"enabled": True, "metric": "host_windows_event",
            "event_match": json.dumps({"channel": "security", "event_ids": [1102, 4719]})}
    assert rec.covers(rule, item)
    assert not rec.covers({**rule, "event_match": {"channel": "Security", "event_ids": [4719]}}, item)
    narrowed = {"channel": "Security", "event_ids": [1102], "provider": "X"}
    assert not rec.covers({**rule, "event_match": narrowed}, item)


# ── Ingest → evaluator → page ───────────────────────────────────────────────

@pytest.fixture
def world(pg_db, monkeypatch):
    pg_db.execute("DELETE FROM server_event_matches; DELETE FROM alerts; DELETE FROM alert_rules;"
                  " DELETE FROM alert_silences")
    sent = []

    async def dispatch(db, channels, ctx):
        sent.append(ctx)
        return len(channels)
    monkeypatch.setattr(host, "dispatch_to_channels", dispatch)
    return SimpleNamespace(db=pg_db, sent=sent)


def add_event_rule(w, match, *, cooldown=900, name="Audit log cleared", **scope):
    cols = "".join(f", {c}" for c in scope)
    vals = "".join(f", ${i + 5}" for i in range(len(scope)))
    return str(w.db.scalar(
        "INSERT INTO alert_rules (name, metric, operator, threshold, severity, notify_channels, cooldown,"
        f" event_match, subject_type{cols})"
        f" VALUES ($1, 'host_windows_event', 'gte', 1, 'critical', $2::jsonb, $3, $4::jsonb, 'server'{vals})"
        " RETURNING id", name, [CHANNEL], cooldown, match, *scope.values()))


async def ingest(w, sid, rows):
    aid = str(w.db.scalar("SELECT id FROM agents WHERE server_id = $1", sid))
    async with session(w.db) as db:
        await events.ingest_state(db, sid, aid, rows, None)
        await db.commit()


def now():
    return datetime.now(timezone.utc).timestamp()


@pytest.mark.asyncio
async def test_a_matching_event_raises_one_alert_and_repeats_count(world):
    sid = add_server(world, "web-01", heartbeat=now(), ip="10.0.0.5")
    rid = add_event_rule(world, {"channel": "Security", "event_ids": [1102]})
    batch = [event(1), event(2, event_id=4624, message="logon")]
    await ingest(world, sid, batch)
    await ingest(world, sid, batch)            # a replayed batch adds nothing
    assert world.db.scalar("SELECT count(*) FROM server_event_matches") == 1

    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.rule_id == rid and alert.severity == "critical" and alert.status == "active"
    assert alert.message.startswith("web-01 (10.0.0.5) logged Security event 1102 (Microsoft-Windows-Eventlog): "
                                    "The audit log was cleared.")
    meta = alert.metadata
    assert meta["win_event"] == "Security:1102" and meta["dedupe"] == f"rule:{rid}:event:Security:1102"
    assert meta["occurrences"] == 1 and meta["notified"] is True and meta["source"] == "windows_event"
    [page] = world.sent
    assert page["delivery_event"] == "trigger" and page["alert_id"]
    assert ("Account", "CORP\\mallory") in page["details"]
    assert page["subject"] == "[CRITICAL] ALERT: Audit log cleared — web-01 (10.0.0.5)"
    assert world.db.scalar("SELECT outcome FROM server_event_matches") == "alerted"

    # Inside the cooldown a repeat is counted on the open row, not paged.
    await ingest(world, sid, [event(3)])
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 2 and len(world.sent) == 1

    # Once the cooldown has passed, the next repeat pages again on the same row.
    world.db.execute("UPDATE alert_rules SET cooldown = 0 WHERE id = $1", rid)
    await ingest(world, sid, [event(4)])
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 3 and len(alert.metadata["recent_occurrences"]) == 3
    assert [p["delivery_event"] for p in world.sent] == ["trigger", "trigger:repeat:3"]
    assert "3 times" in world.sent[-1]["event_sentence"]


@pytest.mark.asyncio
async def test_an_event_storm_keeps_a_few_rows_and_counts_the_rest(world):
    sid = add_server(world, "dc-01", heartbeat=now())
    add_event_rule(world, {"channel": "Security", "event_ids": [4625]}, name="Failed logons")
    await ingest(world, sid, [event(i, event_id=4625, message=f"failed {i}") for i in range(1, 26)])
    assert world.db.scalar("SELECT count(*) FROM server_event_matches") == wea.ROWS_PER_CONDITION
    assert world.db.scalar("SELECT sum(extra_count) FROM server_event_matches") == 25 - wea.ROWS_PER_CONDITION
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 25 and len(world.sent) == 1


@pytest.mark.asyncio
async def test_each_event_id_is_its_own_condition(world):
    sid = add_server(world, "app-01", heartbeat=now())
    add_event_rule(world, {"channel": "Security", "event_ids": [4697, 4698]}, name="Persistence")
    await ingest(world, sid, [event(1, event_id=4697), event(2, event_id=4698)])
    await run(world, now())
    assert sorted(a.metadata["win_event"] for a in incidents(world, sid)) == ["Security:4697", "Security:4698"]
    assert len(world.sent) == 2


@pytest.mark.asyncio
async def test_servers_the_rule_does_not_judge_raise_nothing(world):
    inside = add_server(world, "iis-01", heartbeat=now(), tags=("iis",))
    outside = add_server(world, "file-01", heartbeat=now())
    add_event_rule(world, {"channel": "Security", "event_ids": [1102]}, scope_tag="iis")
    await ingest(world, inside, [event(1)])
    await ingest(world, outside, [event(1)])
    await run(world, now())
    assert len(incidents(world, inside)) == 1 and incidents(world, outside) == []
    outcomes = dict(world.db.query("SELECT server_id::text, outcome FROM server_event_matches"))
    assert outcomes == {inside: "alerted", outside: "not_judged"}


@pytest.mark.asyncio
async def test_a_late_or_silenced_match_raises_nothing(world):
    sid = add_server(world, "sql-01", heartbeat=now())
    rid = add_event_rule(world, {"channel": "Security", "event_ids": [1102]})
    await ingest(world, sid, [event(1)])
    world.db.execute("UPDATE server_event_matches SET received_at = NOW() - interval '2 hours'")
    await run(world, now())
    assert incidents(world, sid) == [] and world.sent == []
    assert world.db.scalar("SELECT outcome FROM server_event_matches") == "stale"

    world.db.execute("INSERT INTO alert_silences (server_id, dedupe) VALUES ($1, $2)",
                     sid, wea.dedupe(rid, "Security", 1102))
    await ingest(world, sid, [event(2)])
    await run(world, now())
    assert incidents(world, sid) == [] and world.sent == []
    assert world.db.scalar("SELECT outcome FROM server_event_matches WHERE outcome <> 'stale'") == "silenced"


@pytest.mark.asyncio
async def test_a_disabled_rule_records_nothing_and_old_matches_are_pruned(world):
    sid = add_server(world, "old-01", heartbeat=now())
    rid = add_event_rule(world, {"channel": "Security", "event_ids": [1102]})
    world.db.execute("UPDATE alert_rules SET enabled = FALSE WHERE id = $1", rid)
    await ingest(world, sid, [event(1)])
    assert world.db.scalar("SELECT count(*) FROM server_event_matches") == 0
    world.db.execute("UPDATE alert_rules SET enabled = TRUE WHERE id = $1", rid)
    await ingest(world, sid, [event(2)])
    world.db.execute("UPDATE server_event_matches SET received_at = NOW() - interval '8 days'")
    await run(world, now())
    assert world.db.scalar("SELECT count(*) FROM server_event_matches") == 0
    assert incidents(world, sid) == []


@pytest.mark.asyncio
async def test_matching_never_fails_ingest(world, monkeypatch):
    sid = add_server(world, "broken-01", heartbeat=now())
    add_event_rule(world, {"channel": "Security", "event_ids": [1102]})

    def boom(match, e):
        raise RuntimeError("matcher bug")
    monkeypatch.setattr(wea, "matches", boom)
    await ingest(world, sid, [event(1, log_name="System", provider="Microsoft-Windows-Kernel-Power", event_id=41)])
    # The batch's other PostgreSQL work (lifecycle evidence) is kept.
    assert world.db.scalar("SELECT count(*) FROM server_lifecycle_events WHERE server_id = $1", sid) == 1


@pytest.mark.asyncio
async def test_a_quiet_windows_event_alert_expires_like_other_event_alerts(world):
    sid = add_server(world, "exp-01", heartbeat=now())
    add_event_rule(world, {"channel": "Security", "event_ids": [1102]})
    await ingest(world, sid, [event(1)])
    await run(world, now())
    [alert] = incidents(world, sid)
    world.db.execute("UPDATE alerts SET metadata = metadata || jsonb_build_object('last_seen', $1::text)",
                     (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat())
    async with session(world.db) as db:
        assert await alert_expiry.sweep(db, settings={"enabled": True, "hours": 168}) == {"expired": 1}
    [alert] = incidents(world, sid)
    assert alert.status == "resolved" and alert.metadata["resolved_by"] == "expired"
    assert len(world.sent) == 1       # expiry sends nothing


# ── API ─────────────────────────────────────────────────────────────────────

def test_rule_api_requires_and_validates_the_event_match(world):
    body = {"name": "Audit log cleared", "metric": "host_windows_event", "severity": "critical"}
    with api_client(world.db, role="admin", persist_user=True) as c:
        assert c.post("/api/v1/host-alert-rules", json=body).status_code == 422
        r = c.post("/api/v1/host-alert-rules", json={**body, "event_match": {"channel": "security", "event_ids": [1102]}})
        assert r.status_code == 200, r.text
        rule = r.json()
        assert (rule["operator"], rule["threshold"]) == ("gte", 1.0)
        assert rule["event_match"] == {"channel": "Security", "event_ids": [1102]}
        assert rule["event_label"] == "Security event 1102"

        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}",
                  json={"event_match": {"channel": "Security", "event_ids": [1102, 4719]}})
        assert r.status_code == 200 and r.json()["event_match"]["event_ids"] == [1102, 4719]
        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}", json={"event_match": {"channel": "Security"}})
        assert r.status_code == 422 and "event ID" in r.json()["detail"]
        # Moving the rule to another metric drops what it matched.
        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}", json={"metric": "host_cpu_pct", "threshold": 90})
        assert r.status_code == 200 and r.json()["event_match"] is None

        r = c.post("/api/v1/host-alert-rules", json={"name": "cpu", "metric": "host_cpu_pct", "threshold": 90,
                                                      "event_match": {"channel": "System", "event_ids": [1]}})
        assert r.status_code == 422 and "Only a Windows event rule" in r.json()["detail"]


def test_coverage_says_which_servers_collect_the_events(world):
    def agent(sid, platform, caps, policy=None):
        world.db.execute("UPDATE agents SET platform = $2, capabilities = $3::jsonb, policy_id = $4::uuid"
                         " WHERE server_id = $1", sid, platform, caps, policy)
    t = now()
    dc = add_server(world, "cov-dc", heartbeat=t)
    web = add_server(world, "cov-web", heartbeat=t)
    old = add_server(world, "cov-old", heartbeat=t)
    lin = add_server(world, "cov-lin", heartbeat=t)
    own = str(world.db.scalar(
        "INSERT INTO agent_policies (name, platform, event_log_filters, cardinality_limits)"
        " VALUES ('Audit 1102', 'windows', $1::jsonb, $2::jsonb) RETURNING id",
        [{"channel": "Security", "levels": ["information"], "ids": [1102]}], {"event_filter_mode": "add"}))
    plain = str(world.db.scalar("INSERT INTO agent_policies (name, platform) VALUES ('Plain', 'windows') RETURNING id"))
    agent(dc, "windows", ["event_details_v1"], own)
    agent(web, "windows", ["event_details_v1"], plain)
    agent(old, "windows", [], plain)
    agent(lin, "linux", ["event_details_v1"], None)
    with api_client(world.db, role="admin", persist_user=True) as c:
        r = c.post("/api/v1/host-alert-rules/windows-event-coverage",
                   json={"event_match": {"channel": "Security", "event_ids": [1102]}})
        assert r.status_code == 200, r.text
        body = r.json()
        states = {i["name"]: i["state"] for i in body["items"] if i["name"].startswith("cov-")}
        assert states == {"cov-dc": "yes", "cov-web": "no", "cov-old": "unsupported", "cov-lin": "not_windows"}
        assert body["label"] == "Security event 1102"
        r = c.post("/api/v1/host-alert-rules/windows-event-coverage",
                   json={"event_match": {"channel": "Security", "event_ids": [1102]}, "server_id": dc})
        assert [i["state"] for i in r.json()["items"]] == ["yes"]
        assert c.post("/api/v1/host-alert-rules/windows-event-coverage",
                      json={"event_match": {"channel": ""}}).status_code == 422


def test_accepting_a_recommendation_creates_the_event_rule(world):
    with api_client(world.db, role="admin", persist_user=True) as c:
        r = c.post("/api/v1/alert-rules/recommended/windows_audit_log_cleared/accept",
                   json={"enabled": False, "notify_channels": []})
        assert r.status_code == 201, r.text
        row = world.db.query("SELECT metric, event_match, severity, cooldown, pack_key FROM alert_rules"
                             " WHERE id = $1", r.json()["id"])[0]
        assert row[0] == "host_windows_event" and row[1] == {"channel": "Security", "event_ids": [1102]}
        assert (row[2], row[3], row[4]) == ("critical", 900, "default:windows_audit_log_cleared")
        listed = c.get("/api/v1/alert-rules/recommended").json()
        items = listed.get("items", listed) if isinstance(listed, dict) else listed
        status = {i["key"]: i["status"] for i in items}
        assert status["windows_audit_log_cleared"] == "accepted"
        assert status["windows_service_installed"] == "available"
