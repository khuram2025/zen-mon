"""Alert rules on file integrity changes (migrate-234, app.services.file_change_alerts)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import alert_expiry
from app.services import file_change_alerts as fca
from app.services import file_integrity as fi
from app.services import host_alert_service as host
from app.services import notification_grouping
from app.services import recommended_rules as rec
from app.services import rule_conditions as rc
from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)
from test_server_availability_alerts import CHANNEL, add_server, incidents, run, session

ROOT = r"C:\inetpub\wwwroot"


def change(n=1, **kw):
    base = {"event_uid": f"{n:064x}", "action": "created", "kind": "file", "root": ROOT,
            "path": ROOT + r"\shell.aspx", "sha256": "a" * 64, "size": 120,
            "detected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    base.update(kw)
    return base


def norm(**kw):
    return fi.normalize(change(**kw))


# ── What a rule matches ─────────────────────────────────────────────────────

def test_a_match_is_stored_in_one_shape():
    m = fca.validate_match({"actions": ["renamed", "created", "created"], "folder": " c:\\inetpub\\ ",
                            "extensions": [".ASPX", "exe", "aspx"], "names": [],
                            "trusted_publishers": "Microsoft Corporation, Contoso Ltd"})
    assert m == {"actions": ["created", "renamed"], "folder": "c:\\inetpub", "extensions": ["aspx", "exe"],
                 "trusted_publishers": ["Microsoft Corporation", "Contoso Ltd"]}
    assert fca.describe(m) == ("Files added or renamed under c:\\inetpub (.aspx, .exe), "
                               "except programs signed by Microsoft Corporation, Contoso Ltd")
    assert fca.validate_match({"actions": ["deleted"], "folder": "D:"})["folder"] == "D:\\"
    assert fca.describe(fca.validate_match({"actions": ["modified"], "names": ["web.config"]})) == \
        "web.config changed"


@pytest.mark.parametrize("raw, words", [
    (None, "kinds of change"),
    ({"actions": []}, "at least one kind"),
    ({"actions": ["opened"]}, "Unknown change: opened"),
    ({"actions": ["created"], "folder": "\\\\server\\share"}, "drive-letter"),
    ({"actions": ["created"], "folder": "C:\\a\\..\\b"}, "drive-letter"),
    ({"actions": ["created"], "folder": "C:\\web*"}, "drive-letter"),
    ({"actions": ["created"], "extensions": ["a.b"]}, "letters and digits"),
    ({"actions": ["created"], "extensions": [f"e{i}" for i in range(31)]}, "at most 30"),
    ({"actions": ["created"], "names": ["dir\\web.config"]}, "name only"),
    ({"actions": ["created"], "names": ["*.config"]}, "name only"),
    ({"actions": ["created"], "trusted_publishers": [f"P{i}" for i in range(21)]}, "at most 20"),
    ({"actions": ["created"], "content": "x"}, "Unknown file match keys: content"),
])
def test_a_match_that_cannot_work_is_refused(raw, words):
    with pytest.raises(fca.MatchError, match=words):
        fca.validate_match(raw)


def test_matching_folder_extension_name_and_rename():
    m = fca.validate_match({"actions": ["created", "renamed"], "folder": "C:\\INETPUB", "extensions": ["aspx"]})
    assert fca.matches(m, norm())
    assert not fca.matches(m, norm(action="modified", old_sha256="b" * 64))
    assert not fca.matches(m, norm(path=r"C:\inetpubX\shell.aspx"))      # a sibling folder is not under it
    assert not fca.matches(m, norm(path=r"C:\inetpub\wwwroot\readme.txt"))
    assert not fca.matches(m, norm(path=r"C:\inetpub\wwwroot\aspx"))     # no extension
    # A rename matches on its new or its old path.
    assert fca.matches(m, norm(action="renamed", path=r"C:\inetpub\wwwroot\x.txt",
                               old_path=r"C:\inetpub\wwwroot\shell.aspx"))
    named = fca.validate_match({"actions": ["modified"], "names": ["Web.Config"]})
    assert fca.matches(named, norm(action="modified", path=r"D:\sites\a\web.config", old_sha256="b" * 64))
    assert not fca.matches(named, norm(action="modified", path=r"D:\sites\a\web.config.bak"))


def test_a_trusted_publisher_keeps_its_signed_programs_quiet():
    m = fca.validate_match({"actions": ["created", "modified"], "extensions": ["exe", "dll"],
                            "trusted_publishers": ["microsoft corporation"]})
    signed = dict(path=r"C:\inetpub\wwwroot\bin\a.dll", signature="signed", publisher="Microsoft Corporation")
    assert not fca.matches(m, norm(**signed))
    # Only a valid embedded signature counts, from that publisher.
    assert fca.matches(m, norm(**{**signed, "signature": "untrusted"}))
    assert fca.matches(m, norm(**{**signed, "signature": "signed_catalog"}))
    assert fca.matches(m, norm(**{**signed, "publisher": "Microsoft Corporation Evil"}))
    assert fca.matches(m, norm(**{**signed, "publisher": ""}))


def test_a_transient_file_matches_like_any_other():
    m = fca.validate_match({"actions": ["created"], "extensions": ["aspx"], "trusted_publishers": ["X"]})
    c = norm(kind="unknown", sha256="", hash_state="not_found", transient=True)
    assert c["transient"] == 1 and fca.matches(m, c)


def test_a_file_change_never_combines_and_has_its_own_family():
    with pytest.raises(rc.TreeError, match="file change"):
        rc.validate_tree({"logic": "AND", "items": [
            {"metric": "host_file_change", "operator": ">=", "threshold": 1},
            {"metric": "host_cpu_pct", "operator": ">", "threshold": 90}]}, "server")
    assert notification_grouping.event_family("host_file_change", server=True) == "file_change"
    assert "file_change" in alert_expiry.event_kind_sql()


def test_recommendations_and_what_covers_them():
    items = {k: rec.find(k) for k in ("file_program_added", "file_web_script_added", "file_web_config_changed",
                                      "file_permissions_changed")}
    for item in items.values():
        assert fca.validate_match(item["file_match"]) and item["metric"] == "host_file_change"
    program = items["file_program_added"]
    wide = {"enabled": True, "metric": "host_file_change",
            "file_match": json.dumps({"actions": ["created", "modified", "renamed", "deleted"]})}
    assert rec.covers(wide, program)
    assert not rec.covers({**wide, "file_match": {"actions": ["created"]}}, program)
    assert not rec.covers({**wide, "file_match": {"actions": ["created", "modified", "renamed"],
                                                  "folder": "C:\\inetpub"}}, program)
    assert not rec.covers({**wide, "file_match": {"actions": ["created", "modified", "renamed"],
                                                  "extensions": ["exe"]}}, program)
    # Trusting a publisher the recommendation does not trust is narrower.
    assert not rec.covers({**wide, "file_match": {"actions": ["created", "modified", "renamed"],
                                                  "trusted_publishers": ["Contoso"]}}, program)
    assert rec.covers({**wide, "file_match": {"actions": ["created", "modified", "renamed"],
                                              "trusted_publishers": ["microsoft corporation"]}}, program)
    assert "file_match" in json.loads(rec.accepted_record(program))


# ── Ingest → evaluator → page ───────────────────────────────────────────────

@pytest.fixture
def world(pg_db, monkeypatch):
    pg_db.execute("DELETE FROM server_file_matches; DELETE FROM alerts; DELETE FROM alert_rules;"
                  " DELETE FROM alert_silences; DELETE FROM device_maintenance")
    sent = []

    async def dispatch(db, channels, ctx):
        sent.append(ctx)
        return len(channels)
    monkeypatch.setattr(host, "dispatch_to_channels", dispatch)
    return SimpleNamespace(db=pg_db, sent=sent)


def add_rule(w, match, *, cooldown=900, name="Web shell", **scope):
    cols = "".join(f", {c}" for c in scope)
    vals = "".join(f", ${i + 5}" for i in range(len(scope)))
    return str(w.db.scalar(
        "INSERT INTO alert_rules (name, metric, operator, threshold, severity, notify_channels, cooldown,"
        f" file_match, subject_type{cols})"
        f" VALUES ($1, 'host_file_change', 'gte', 1, 'critical', $2::jsonb, $3, $4::jsonb, 'server'{vals})"
        " RETURNING id", name, [CHANNEL], cooldown, match, *scope.values()))


async def ingest(w, sid, rows):
    async with session(w.db) as db:
        await fca.record_matches(db, sid, rows)
        await db.commit()


def now():
    return datetime.now(timezone.utc).timestamp()


WEB = {"actions": ["created", "modified"], "extensions": ["aspx"]}


@pytest.mark.asyncio
async def test_a_matching_change_raises_one_alert_and_repeats_count(world):
    sid = add_server(world, "web-01", heartbeat=now(), ip="10.0.0.5")
    rid = add_rule(world, WEB)
    batch = [change(1), change(2, path=ROOT + r"\readme.txt")]
    await ingest(world, sid, batch)
    await ingest(world, sid, batch)            # a replayed batch adds nothing
    assert world.db.scalar("SELECT count(*) FROM server_file_matches") == 1

    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.rule_id == rid and alert.severity == "critical" and alert.status == "active"
    assert alert.message == "web-01 (10.0.0.5): file added C:\\inetpub\\wwwroot\\shell.aspx."
    meta = alert.metadata
    assert meta["file_change"] == "created" and meta["dedupe"] == f"rule:{rid}:file:created"
    assert meta["occurrences"] == 1 and meta["notified"] is True and meta["source"] == "file_integrity"
    assert meta["file_sha256"] == "a" * 64
    [page] = world.sent
    assert page["delivery_event"] == "trigger" and page["alert_id"]
    assert ("Path", ROOT + r"\shell.aspx") in page["details"]
    assert world.db.scalar("SELECT outcome FROM server_file_matches") == "alerted"

    # Inside the cooldown a repeat is counted on the open row, not paged.
    await ingest(world, sid, [change(3, path=ROOT + r"\two.aspx")])
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 2 and len(world.sent) == 1

    # Each kind of change is its own condition.
    await ingest(world, sid, [change(4, action="modified", old_sha256="b" * 64)])
    await run(world, now())
    assert sorted(a.metadata["file_change"] for a in incidents(world, sid)) == ["created", "modified"]


@pytest.mark.asyncio
async def test_a_transient_file_pages_as_briefly_present(world):
    sid = add_server(world, "web-02", heartbeat=now())
    add_rule(world, {"actions": ["created", "deleted"], "extensions": ["aspx"]})
    await ingest(world, sid, [change(1, kind="unknown", sha256="", hash_state="not_found", transient=True),
                              change(2, action="deleted", kind="unknown", sha256="", transient=True)])
    await run(world, now())
    alerts = {a.metadata["file_change"]: a for a in incidents(world, sid)}
    assert set(alerts) == {"created", "deleted"}
    assert "briefly present" in alerts["created"].message and alerts["created"].metadata["file_transient"] is True
    assert alerts["created"].metadata["file_sha256"] is None


@pytest.mark.asyncio
async def test_a_burst_keeps_a_few_rows_and_counts_the_rest(world):
    sid = add_server(world, "web-03", heartbeat=now())
    add_rule(world, WEB)
    await ingest(world, sid, [change(i, path=ROOT + rf"\f{i}.aspx") for i in range(1, 26)])
    assert world.db.scalar("SELECT count(*) FROM server_file_matches") == fca.ROWS_PER_CONDITION
    assert world.db.scalar("SELECT sum(extra_count) FROM server_file_matches") == 25 - fca.ROWS_PER_CONDITION
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 25 and len(world.sent) == 1
    assert "(25 changes)" in world.sent[0]["event_sentence"]


@pytest.mark.asyncio
async def test_maintenance_and_scope_record_changes_but_raise_nothing(world):
    inside = add_server(world, "iis-01", heartbeat=now(), tags=("iis",))
    outside = add_server(world, "file-01", heartbeat=now())
    held = add_server(world, "iis-02", heartbeat=now(), tags=("iis",))
    world.db.execute("INSERT INTO device_maintenance (scope_type, scope_server_id, starts_at, ends_at)"
                     " VALUES ('server', $1, NOW() - interval '1 hour', NOW() + interval '1 hour')", held)
    add_rule(world, WEB, scope_tag="iis")
    for sid in (inside, outside, held):
        await ingest(world, sid, [change(1)])
    await run(world, now())
    assert len(incidents(world, inside)) == 1 and incidents(world, outside) == [] and incidents(world, held) == []
    outcomes = dict(world.db.query("SELECT server_id::text, outcome FROM server_file_matches"))
    assert outcomes == {inside: "alerted", outside: "not_judged", held: "not_judged"}
    assert len(world.sent) == 1


@pytest.mark.asyncio
async def test_late_silenced_disabled_and_old_matches(world):
    sid = add_server(world, "sql-01", heartbeat=now())
    rid = add_rule(world, WEB)
    await ingest(world, sid, [change(1)])
    world.db.execute("UPDATE server_file_matches SET received_at = NOW() - interval '2 hours'")
    await run(world, now())
    assert incidents(world, sid) == [] and world.sent == []
    assert world.db.scalar("SELECT outcome FROM server_file_matches") == "stale"

    world.db.execute("INSERT INTO alert_silences (server_id, dedupe) VALUES ($1, $2)", sid, fca.dedupe(rid, "created"))
    await ingest(world, sid, [change(2)])
    await run(world, now())
    assert incidents(world, sid) == [] and world.sent == []
    assert world.db.scalar("SELECT outcome FROM server_file_matches WHERE outcome <> 'stale'") == "silenced"

    world.db.execute("UPDATE alert_rules SET enabled = FALSE WHERE id = $1", rid)
    await ingest(world, sid, [change(3)])
    assert world.db.scalar("SELECT count(*) FROM server_file_matches") == 2
    world.db.execute("UPDATE alert_rules SET enabled = TRUE WHERE id = $1", rid)
    world.db.execute("UPDATE server_file_matches SET received_at = NOW() - interval '8 days'")
    await run(world, now())
    assert world.db.scalar("SELECT count(*) FROM server_file_matches") == 0


@pytest.mark.asyncio
async def test_matching_never_fails_ingest_and_bad_rows_are_skipped(world, monkeypatch):
    sid = add_server(world, "broken-01", heartbeat=now())
    add_rule(world, WEB)
    await ingest(world, sid, [{"event_uid": "x"}, change(1)])
    assert world.db.scalar("SELECT count(*) FROM server_file_matches") == 1

    def boom(match, c):
        raise RuntimeError("matcher bug")
    monkeypatch.setattr(fca, "matches", boom)
    async with session(world.db) as db:
        assert await fca.record_matches(db, sid, [change(2)]) == 0


@pytest.mark.asyncio
async def test_a_quiet_file_change_alert_expires_like_other_event_alerts(world):
    sid = add_server(world, "exp-01", heartbeat=now())
    add_rule(world, WEB)
    await ingest(world, sid, [change(1)])
    await run(world, now())
    world.db.execute("UPDATE alerts SET metadata = metadata || jsonb_build_object('last_seen', $1::text)",
                     (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat())
    async with session(world.db) as db:
        assert await alert_expiry.sweep(db, settings={"enabled": True, "hours": 168}) == {"expired": 1}
    [alert] = incidents(world, sid)
    assert alert.status == "resolved" and alert.metadata["resolved_by"] == "expired"
    assert len(world.sent) == 1


# ── API ─────────────────────────────────────────────────────────────────────

def test_rule_api_requires_and_validates_the_file_match(world):
    body = {"name": "Web shell", "metric": "host_file_change", "severity": "critical"}
    with api_client(world.db, role="admin", persist_user=True) as c:
        assert c.post("/api/v1/host-alert-rules", json=body).status_code == 422
        r = c.post("/api/v1/host-alert-rules", json={**body, "file_match": {"actions": ["created"],
                                                                             "extensions": ["ASPX"]}})
        assert r.status_code == 200, r.text
        rule = r.json()
        assert (rule["operator"], rule["threshold"]) == ("gte", 1.0)
        assert rule["file_match"] == {"actions": ["created"], "extensions": ["aspx"]}
        assert rule["file_label"] == "Files added (.aspx)" and rule["event_match"] is None

        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}",
                  json={"file_match": {"actions": ["created", "modified"], "folder": "C:\\inetpub"}})
        assert r.status_code == 200 and r.json()["file_match"]["folder"] == "C:\\inetpub"
        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}", json={"file_match": {"actions": []}})
        assert r.status_code == 422 and "kind of change" in r.json()["detail"]
        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}", json={"metric": "host_cpu_pct", "threshold": 90})
        assert r.status_code == 200 and r.json()["file_match"] is None

        r = c.post("/api/v1/host-alert-rules", json={"name": "cpu", "metric": "host_cpu_pct", "threshold": 90,
                                                      "file_match": {"actions": ["created"]}})
        assert r.status_code == 422 and "Only a file change rule" in r.json()["detail"]
        r = c.post("/api/v1/host-alert-rules", json={**body, "file_match": {"actions": ["created"]},
                                                      "condition_tree": {"logic": "AND", "items": []}})
        assert r.status_code == 422


def test_accepting_a_recommendation_creates_the_file_rule(world):
    with api_client(world.db, role="admin", persist_user=True) as c:
        r = c.post("/api/v1/alert-rules/recommended/file_web_script_added/accept",
                   json={"enabled": False, "notify_channels": []})
        assert r.status_code == 201, r.text
        row = world.db.query("SELECT metric, file_match, severity, enabled, pack_key FROM alert_rules"
                             " WHERE id = $1", r.json()["id"])[0]
        assert row[0] == "host_file_change" and "aspx" in row[1]["extensions"]
        assert (row[2], row[3], row[4]) == ("critical", False, "default:file_web_script_added")
        listed = c.get("/api/v1/alert-rules/recommended").json()
        items = listed.get("items", listed) if isinstance(listed, dict) else listed
        status = {i["key"]: i["status"] for i in items}
        assert status["file_web_script_added"] == "accepted" and status["file_program_added"] == "available"
