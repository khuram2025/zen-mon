"""Alert rules on the process execution record (migrate-237, app.services.process_exec_alerts)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import alert_expiry
from app.services import host_alert_service as host
from app.services import notification_grouping
from app.services import process_exec_alerts as pea
from app.services import process_executions as px
from app.services import recommended_rules as rec
from app.services import rule_conditions as rc
from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)
from test_server_availability_alerts import CHANNEL, add_server, incidents, run, session

CMD = r"C:\Windows\System32\cmd.exe"
PS = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
W3WP = r"C:\Windows\System32\inetsrv\w3wp.exe"
# A masked command line the appliance stores (command_line_allowed); it must
# never reach a match row, the alert or the page.
MASKED = "powershell.exe -ExecutionPolicy Bypass -EncodedCommand [REDACTED]"
MARKERS = ("Bypass", "EncodedCommand", "[REDACTED]", "[ARG]", "[OPTION]", "command_line")


def start(n=1, **kw):
    base = {"event_uid": f"{n:064x}", "source": "security_4688", "action": "start", "record_id": n,
            "pid": 6700 + n, "parent_pid": 4, "image": PS, "parent_image": W3WP,
            "command_line": MASKED, "command_line_mode": "masked",
            "user": r"IIS APPPOOL\DefaultAppPool", "user_sid": "S-1-5-82-1", "hash_status": "ok",
            "sha256": "b" * 64, "hash_source": "agent", "signature": "signed_catalog",
            "event_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    base.update(kw)
    return base


def facts(**kw):
    return pea.start_of(start(**kw))


# ── What a rule matches ─────────────────────────────────────────────────────

def test_a_match_is_stored_in_one_shape():
    m = pea.validate_match({"image_names": " cmd.exe, powershell.exe, CMD.EXE ", "parent_names": ["w3wp.exe"],
                            "path_contains": [], "trusted_publishers": None, "unsigned_only": False})
    assert m == {"image_names": ["cmd.exe", "powershell.exe"], "parent_names": ["w3wp.exe"]}
    assert pea.describe(m) == "cmd.exe or powershell.exe started by w3wp.exe"
    m = pea.validate_match({"path_contains": ["\\temp\\", "\\inetpub\\"], "unsigned_only": True,
                            "trusted_publishers": ["Microsoft Corporation"]})
    assert pea.describe(m) == ("Program started from a path containing \\temp\\ or \\inetpub\\, not signed, "
                               "except programs signed by Microsoft Corporation")


@pytest.mark.parametrize("raw, words", [
    (None, "programs, parents or folders"),
    ({}, "at least one program"),
    ({"trusted_publishers": ["X"], "unsigned_only": True}, "at least one program"),
    ({"image_names": ["C:\\Windows\\cmd.exe"]}, "file name only"),
    ({"parent_names": ["w3wp*.exe"]}, "file name only"),
    ({"image_names": [f"p{i}.exe" for i in range(21)]}, "at most 20"),
    ({"path_contains": ["\\"]}, "2 to 128"),
    ({"path_contains": ["x" * 129]}, "2 to 128"),
    ({"path_contains": ["\\te?p\\"]}, "without wildcards"),
    ({"path_contains": [f"\\d{i}\\" for i in range(11)]}, "at most 10"),
    ({"image_names": ["cmd.exe"], "trusted_publishers": [f"P{i}" for i in range(21)]}, "at most 20"),
    ({"image_names": ["cmd.exe"], "unsigned_only": "yes"}, "true or false"),
    ({"image_names": ["cmd.exe"], "command_line": "Bypass"}, "Unknown process match keys: command_line"),
])
def test_a_match_that_cannot_work_is_refused(raw, words):
    with pytest.raises(pea.MatchError, match=words):
        pea.validate_match(raw)


def test_every_condition_given_must_hold_ignoring_case():
    m = pea.validate_match({"image_names": ["PowerShell.exe"], "parent_names": ["W3WP.EXE"]})
    assert pea.matches(m, facts())
    assert not pea.matches(m, facts(parent_image=r"C:\Windows\explorer.exe"))
    assert not pea.matches(m, facts(image=CMD))
    assert not pea.matches(m, facts(parent_image=""))
    paths = pea.validate_match({"path_contains": ["\\TEMP\\", "\\inetpub\\"]})
    assert pea.matches(paths, facts(image=r"C:\Windows\Temp\x.exe"))
    assert pea.matches(paths, facts(image=r"D:\inetpub\wwwroot\bin\tool.exe"))
    assert not pea.matches(paths, facts(image=r"C:\Windows\Temporary\x.exe"))
    assert not pea.matches(paths, facts(image=""))
    # Only starts: an exit never matches.
    assert pea.start_of(start(action="exit")) is None
    assert pea.start_of({"event_uid": "x"}) is None


def test_unsigned_only_and_trusted_publishers():
    unsigned = pea.validate_match({"parent_names": ["w3wp.exe"], "unsigned_only": True})
    assert not pea.matches(unsigned, facts(signature="signed"))
    assert not pea.matches(unsigned, facts(signature="signed_catalog"))
    for sig in ("unsigned", "invalid", "untrusted", "error", "unavailable", "disabled", "budget"):
        assert pea.matches(unsigned, facts(signature=sig)), sig
    trusting = pea.validate_match({"parent_names": ["w3wp.exe"], "trusted_publishers": ["microsoft corporation"]})
    signed = dict(signature="signed", publisher="Microsoft Corporation")
    assert not pea.matches(trusting, facts(**signed))
    # Only a valid embedded signature counts, from that exact publisher.
    assert pea.matches(trusting, facts(**{**signed, "signature": "signed_catalog"}))
    assert pea.matches(trusting, facts(**{**signed, "signature": "untrusted"}))
    assert pea.matches(trusting, facts(**{**signed, "publisher": "Microsoft Corporation Evil"}))
    assert pea.matches(trusting, facts(**{**signed, "publisher": ""}))
    assert pea.matches(trusting, facts(signature="signed"))     # a record without a publisher


def test_the_command_line_is_never_part_of_a_start():
    stored = px.normalize(start())
    assert stored["command_line"] == MASKED and stored["command_line_mode"] == "masked"
    s = facts()
    assert set(s) == set(pea.MATCH_FIELDS)
    assert not any(m in json.dumps(s, default=str) for m in MARKERS)
    assert s["image_name"] == "powershell.exe" and s["parent_name"] == "w3wp.exe"
    assert s["account"] == r"IIS APPPOOL\DefaultAppPool"
    assert facts(user="-")["account"] == "S-1-5-82-1"


def test_a_process_start_never_combines_and_has_its_own_family():
    with pytest.raises(rc.TreeError, match="process start"):
        rc.validate_tree({"logic": "AND", "items": [
            {"metric": "host_process_exec", "operator": ">=", "threshold": 1},
            {"metric": "host_cpu_pct", "operator": ">", "threshold": 90}]}, "server")
    assert notification_grouping.event_family("host_process_exec", server=True) == "process_exec"
    assert "process_exec" in notification_grouping.FAMILY_LABELS
    assert "'process_exec'" in alert_expiry.event_kind_sql()


def test_recommendations_and_what_covers_them():
    worker, folders = rec.find("exec_iis_worker_child"), rec.find("exec_temp_or_web_folder")
    assert worker["exec_match"] == {"parent_names": ["w3wp.exe"]}
    assert (worker["severity"], worker["priority"], worker["cooldown"]) == ("critical", "P2", 900)
    assert folders["exec_match"]["path_contains"] == ["\\temp\\", "\\inetpub\\", "\\appdata\\local\\temp\\",
                                                      "\\programdata\\"]
    assert (folders["severity"], folders["priority"]) == ("warning", "P3")
    for item in (worker, folders):
        assert pea.validate_match(item["exec_match"]) == item["exec_match"]
        assert item["metric"] == "host_process_exec"
    rule = {"enabled": True, "metric": "host_process_exec",
            "exec_match": json.dumps({"parent_names": ["W3WP.exe", "php-cgi.exe"]})}
    assert rec.covers(rule, worker)
    assert not rec.covers({**rule, "exec_match": {"parent_names": ["w3wp.exe"], "image_names": ["cmd.exe"]}}, worker)
    assert not rec.covers({**rule, "exec_match": {"parent_names": ["w3wp.exe"], "unsigned_only": True}}, worker)
    assert not rec.covers({**rule, "exec_match": {"parent_names": ["w3wp.exe"],
                                                  "trusted_publishers": ["Contoso"]}}, worker)
    assert not rec.covers({**rule, "exec_match": {"path_contains": ["\\temp\\"]}}, folders)
    assert rec.covers({**rule, "exec_match": {**folders["exec_match"], "trusted_publishers": ["microsoft windows"]}},
                      folders)
    assert "exec_match" in json.loads(rec.accepted_record(worker))


# ── Ingest → evaluator → page ───────────────────────────────────────────────

@pytest.fixture
def world(pg_db, monkeypatch):
    pg_db.execute("DELETE FROM server_exec_matches; DELETE FROM alerts; DELETE FROM alert_rules;"
                  " DELETE FROM alert_silences; DELETE FROM device_maintenance")
    sent = []

    async def dispatch(db, channels, ctx):
        sent.append(ctx)
        return len(channels)
    monkeypatch.setattr(host, "dispatch_to_channels", dispatch)
    return SimpleNamespace(db=pg_db, sent=sent)


def add_rule(w, match, *, cooldown=900, name="IIS child", **scope):
    cols = "".join(f", {c}" for c in scope)
    vals = "".join(f", ${i + 5}" for i in range(len(scope)))
    return str(w.db.scalar(
        "INSERT INTO alert_rules (name, metric, operator, threshold, severity, notify_channels, cooldown,"
        f" exec_match, subject_type{cols})"
        f" VALUES ($1, 'host_process_exec', 'gte', 1, 'critical', $2::jsonb, $3, $4::jsonb, 'server'{vals})"
        " RETURNING id", name, [CHANNEL], cooldown, match, *scope.values()))


async def ingest(w, sid, rows):
    async with session(w.db) as db:
        await pea.record_matches(db, sid, rows)
        await db.commit()


def now():
    return datetime.now(timezone.utc).timestamp()


WORKER = {"parent_names": ["w3wp.exe"]}


@pytest.mark.asyncio
async def test_a_matching_start_raises_one_alert_and_repeats_count(world):
    sid = add_server(world, "web-01", heartbeat=now(), ip="10.0.0.5")
    rid = add_rule(world, WORKER)
    batch = [start(1), start(2, parent_image=r"C:\Windows\explorer.exe"), start(3, action="exit")]
    await ingest(world, sid, batch)
    await ingest(world, sid, batch)            # a replayed batch adds nothing
    assert world.db.scalar("SELECT count(*) FROM server_exec_matches") == 1

    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.rule_id == rid and alert.severity == "critical" and alert.status == "active"
    assert alert.message == f"web-01 (10.0.0.5): program {PS} started by w3wp.exe."
    meta = alert.metadata
    assert meta["process_exec"] == "powershell.exe" and meta["dedupe"] == f"rule:{rid}:exec:powershell.exe"
    assert meta["occurrences"] == 1 and meta["notified"] is True and meta["source"] == "process_execution"
    assert meta["exec_sha256"] == "b" * 64 and meta["exec_account"] == r"IIS APPPOOL\DefaultAppPool"
    [page] = world.sent
    assert page["delivery_event"] == "trigger" and page["alert_id"]
    assert ("Program", PS) in page["details"] and ("Started by", "w3wp.exe") in page["details"]
    assert world.db.scalar("SELECT outcome FROM server_exec_matches") == "alerted"

    # Inside the cooldown a repeat is counted on the open row, not paged.
    await ingest(world, sid, [start(4, image=PS.upper())])
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 2 and len(world.sent) == 1

    # Each image name is its own condition.
    await ingest(world, sid, [start(5, image=CMD)])
    await run(world, now())
    assert sorted(a.metadata["process_exec"] for a in incidents(world, sid)) == ["cmd.exe", "powershell.exe"]


@pytest.mark.asyncio
async def test_no_command_line_reaches_the_matches_the_alert_or_the_page(world):
    sid = add_server(world, "web-02", heartbeat=now())
    add_rule(world, {"image_names": ["powershell.exe"]})
    await ingest(world, sid, [start(1), start(2, command_line="powershell.exe -WindowStyle Hidden [ARG]")])
    cols = {r[0] for r in world.db.query(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'server_exec_matches'")}
    assert not any("command" in c or c in ("cmd", "args", "arguments") for c in cols)
    rows = world.db.query("SELECT row_to_json(m)::text FROM server_exec_matches m")
    assert len(rows) == 2 and not any(m in r[0] for r in rows for m in MARKERS + ("Hidden",))

    await run(world, now())
    [alert] = incidents(world, sid)
    text = json.dumps({"message": alert.message, "metadata": alert.metadata}, default=str)
    assert not any(m in text for m in MARKERS + ("Hidden",)), text
    [page] = world.sent
    sent = json.dumps(page, default=str)
    assert PS.replace("\\", "\\\\") in sent
    assert not any(m in sent for m in MARKERS + ("Hidden",)), sent


@pytest.mark.asyncio
async def test_a_burst_keeps_a_few_rows_and_counts_the_rest(world):
    sid = add_server(world, "web-03", heartbeat=now())
    add_rule(world, WORKER)
    await ingest(world, sid, [start(i) for i in range(1, 26)])
    assert world.db.scalar("SELECT count(*) FROM server_exec_matches") == pea.ROWS_PER_CONDITION
    assert world.db.scalar("SELECT sum(extra_count) FROM server_exec_matches") == 25 - pea.ROWS_PER_CONDITION
    await run(world, now())
    [alert] = incidents(world, sid)
    assert alert.metadata["occurrences"] == 25 and len(world.sent) == 1
    assert "(25 starts)" in world.sent[0]["event_sentence"]


@pytest.mark.asyncio
async def test_maintenance_and_scope_record_starts_but_raise_nothing(world):
    inside = add_server(world, "iis-01", heartbeat=now(), tags=("iis",))
    outside = add_server(world, "file-01", heartbeat=now())
    held = add_server(world, "iis-02", heartbeat=now(), tags=("iis",))
    world.db.execute("INSERT INTO device_maintenance (scope_type, scope_server_id, starts_at, ends_at)"
                     " VALUES ('server', $1, NOW() - interval '1 hour', NOW() + interval '1 hour')", held)
    add_rule(world, WORKER, scope_tag="iis")
    for sid in (inside, outside, held):
        await ingest(world, sid, [start(1)])
    await run(world, now())
    assert len(incidents(world, inside)) == 1 and incidents(world, outside) == [] and incidents(world, held) == []
    outcomes = dict(world.db.query("SELECT server_id::text, outcome FROM server_exec_matches"))
    assert outcomes == {inside: "alerted", outside: "not_judged", held: "not_judged"}
    assert len(world.sent) == 1


@pytest.mark.asyncio
async def test_late_silenced_disabled_and_old_matches(world):
    sid = add_server(world, "sql-01", heartbeat=now())
    rid = add_rule(world, WORKER)
    await ingest(world, sid, [start(1)])
    world.db.execute("UPDATE server_exec_matches SET received_at = NOW() - interval '2 hours'")
    await run(world, now())
    assert incidents(world, sid) == [] and world.sent == []
    assert world.db.scalar("SELECT outcome FROM server_exec_matches") == "stale"

    world.db.execute("INSERT INTO alert_silences (server_id, dedupe) VALUES ($1, $2)", sid,
                     pea.dedupe(rid, "PowerShell.exe"))
    await ingest(world, sid, [start(2)])
    await run(world, now())
    assert incidents(world, sid) == [] and world.sent == []
    assert world.db.scalar("SELECT outcome FROM server_exec_matches WHERE outcome <> 'stale'") == "silenced"

    world.db.execute("UPDATE alert_rules SET enabled = FALSE WHERE id = $1", rid)
    await ingest(world, sid, [start(3)])
    assert world.db.scalar("SELECT count(*) FROM server_exec_matches") == 2
    world.db.execute("UPDATE alert_rules SET enabled = TRUE WHERE id = $1", rid)
    world.db.execute("UPDATE server_exec_matches SET received_at = NOW() - interval '8 days'")
    await run(world, now())
    assert world.db.scalar("SELECT count(*) FROM server_exec_matches") == 0


@pytest.mark.asyncio
async def test_matching_never_fails_ingest_and_bad_rows_are_skipped(world, monkeypatch):
    sid = add_server(world, "broken-01", heartbeat=now())
    add_rule(world, WORKER)
    await ingest(world, sid, [{"event_uid": "x"}, start(1)])
    assert world.db.scalar("SELECT count(*) FROM server_exec_matches") == 1

    def boom(match, s):
        raise RuntimeError("matcher bug")
    monkeypatch.setattr(pea, "matches", boom)
    async with session(world.db) as db:
        assert await pea.record_matches(db, sid, [start(2)]) == 0


@pytest.mark.asyncio
async def test_a_quiet_process_alert_expires_like_other_event_alerts(world):
    sid = add_server(world, "exp-01", heartbeat=now())
    add_rule(world, WORKER)
    await ingest(world, sid, [start(1)])
    await run(world, now())
    world.db.execute("UPDATE alerts SET metadata = metadata || jsonb_build_object('last_seen', $1::text)",
                     (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat())
    async with session(world.db) as db:
        assert await alert_expiry.sweep(db, settings={"enabled": True, "hours": 168}) == {"expired": 1}
    [alert] = incidents(world, sid)
    assert alert.status == "resolved" and alert.metadata["resolved_by"] == "expired"
    assert len(world.sent) == 1


# ── API ─────────────────────────────────────────────────────────────────────

def test_rule_api_requires_and_validates_the_exec_match(world):
    body = {"name": "IIS child", "metric": "host_process_exec", "severity": "critical"}
    with api_client(world.db, role="admin", persist_user=True) as c:
        assert c.post("/api/v1/host-alert-rules", json=body).status_code == 422
        r = c.post("/api/v1/host-alert-rules", json={**body, "exec_match": {"parent_names": ["W3WP.exe"]}})
        assert r.status_code == 200, r.text
        rule = r.json()
        assert (rule["operator"], rule["threshold"]) == ("gte", 1.0)
        assert rule["exec_match"] == {"parent_names": ["W3WP.exe"]}
        assert rule["exec_label"] == "Program started by W3WP.exe"
        assert rule["file_match"] is None and rule["event_match"] is None

        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}",
                  json={"exec_match": {"parent_names": ["w3wp.exe"], "unsigned_only": True}})
        assert r.status_code == 200 and r.json()["exec_match"]["unsigned_only"] is True
        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}", json={"exec_match": {"unsigned_only": True}})
        assert r.status_code == 422 and "at least one program" in r.json()["detail"]
        r = c.put(f"/api/v1/host-alert-rules/{rule['id']}", json={"metric": "host_cpu_pct", "threshold": 90})
        assert r.status_code == 200 and r.json()["exec_match"] is None

        r = c.post("/api/v1/host-alert-rules", json={"name": "cpu", "metric": "host_cpu_pct", "threshold": 90,
                                                      "exec_match": {"image_names": ["cmd.exe"]}})
        assert r.status_code == 422 and "Only a process execution rule" in r.json()["detail"]
        r = c.post("/api/v1/host-alert-rules", json={**body, "exec_match": {"image_names": ["cmd.exe"]},
                                                      "condition_tree": {"logic": "AND", "items": []}})
        assert r.status_code == 422


def test_accepting_a_recommendation_creates_the_exec_rule(world):
    with api_client(world.db, role="admin", persist_user=True) as c:
        r = c.post("/api/v1/alert-rules/recommended/exec_iis_worker_child/accept",
                   json={"enabled": False, "notify_channels": []})
        assert r.status_code == 201, r.text
        row = world.db.query("SELECT metric, exec_match, severity, priority, enabled, pack_key FROM alert_rules"
                             " WHERE id = $1", r.json()["id"])[0]
        assert row[0] == "host_process_exec" and row[1] == {"parent_names": ["w3wp.exe"]}
        assert (row[2], row[3], row[4], row[5]) == ("critical", "P2", False, "default:exec_iis_worker_child")
        listed = c.get("/api/v1/alert-rules/recommended").json()
        items = listed.get("items", listed) if isinstance(listed, dict) else listed
        status = {i["key"]: i["status"] for i in items}
        assert status["exec_iis_worker_child"] == "accepted" and status["exec_temp_or_web_folder"] == "available"
