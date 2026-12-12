"""Server timeline (NemesIIS Phase 4c; docs/server-timeline.md).

Unit tests for the window, the sources, the rows and the clock flag, plus
disposable-PostgreSQL route tests (pg_fixture, never the appliance database)
with ClickHouse faked: scope 404, no command line anywhere, the message-text
exclusions, a store that cannot be read and the clock offset of each row.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import file_integrity as fi
from app.services import process_executions as px
from app.services import server_timeline as tl

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
SECRET = "SECRET-ARGUMENT-0xC0FFEE"


# ── Parameters ──────────────────────────────────────────────────────

def test_window_defaults_to_24_hours_and_is_bounded_by_the_retention():
    since, until = tl.window(hours=None, since=None, until=None, max_hours=336, now=NOW)
    assert (since, until) == (NOW - timedelta(hours=24), NOW)
    since, until = tl.window(hours=48, since=None, until=NOW - timedelta(hours=1), max_hours=336, now=NOW)
    assert until - since == timedelta(hours=48)
    s = datetime(2026, 12, 10, 8, 30)  # naive = UTC
    since, until = tl.window(hours=None, since=s, until=datetime(2026, 12, 11, 8, 30), max_hours=336, now=NOW)
    assert since == s.replace(tzinfo=timezone.utc) and until - since == timedelta(days=1)
    for kw, words in (({"hours": 337}, "at most 336"), ({"since": NOW, "until": NOW}, "before"),
                      ({"until": NOW + timedelta(days=2)}, "future"), ({"hours": 0}, "at least")):
        with pytest.raises(tl.TimelineError, match=words):
            tl.window(**{"hours": None, "since": None, "until": None, **kw}, max_hours=336, now=NOW)


def test_sources_are_validated_and_kept_in_display_order():
    assert tl.parse_sources(None) == list(tl.SOURCES)
    assert tl.parse_sources(" alerts, executions ,") == ["executions", "alerts"]
    with pytest.raises(tl.TimelineError, match="unknown source command_lines"):
        tl.parse_sources("executions,command_lines")


# ── Clock ───────────────────────────────────────────────────────────

def test_clock_flag_is_null_when_not_measured_never_in_sync():
    assert tl.clock_fields(None) == {"clock_offset_s": None, "clock_flag": None}
    assert tl.clock_fields(0) == {"clock_offset_s": 0, "clock_flag": False}
    assert tl.clock_fields(tl.CLOCK_FLAG_S) == {"clock_offset_s": 120, "clock_flag": False}
    assert tl.clock_fields(-121) == {"clock_offset_s": -121, "clock_flag": True}
    assert tl.clock_fields("x") == {"clock_offset_s": None, "clock_flag": None}


def test_batch_offset_is_the_upload_that_carried_the_row():
    t = NOW
    batches = [(t - timedelta(minutes=5), 3), (t - timedelta(seconds=10), 400), (t + timedelta(minutes=1), -7)]
    assert tl.batch_offset(t, batches) == 400
    assert tl.batch_offset(t - timedelta(minutes=4, seconds=30), batches) == 3
    assert tl.batch_offset(t - timedelta(minutes=3), batches) is None, "no upload opened within 60 s before"
    assert tl.batch_offset(t - timedelta(minutes=10), batches) is None
    assert tl.batch_offset(None, batches) is None
    assert tl.batch_offset(t, []) is None


# ── Rows ────────────────────────────────────────────────────────────

def test_execution_rows_never_carry_command_line_text():
    sql = tl.executions_sql()
    assert "command_line" not in sql, "the text must never leave ClickHouse"
    assert set(tl.EXECUTION_COLUMNS) < set(px.COLUMNS)
    r = {"event_time": NOW, "received_at": NOW, "event_uid": "a" * 64, "source": "security_4688", "action": "start",
         "pid": 42, "image": r"C:\Windows\System32\cmd.exe", "image_name": "cmd.exe",
         "parent_image": r"C:\Windows\explorer.exe", "user": r"CORP\alice", "user_sid": "S-1-5-21-1",
         "sha256": "b" * 64, "signature": "signed", "command_line": f"cmd.exe /c {SECRET}",
         "command_line_mode": "masked"}
    row = tl.execution_row(r, 0)
    assert row["title"] == "Started cmd.exe" and row["detail"]["account"] == r"CORP\alice"
    assert row["detail"]["sha256"] == "b" * 64 and row["detail"]["signature"] == "signed"
    assert SECRET not in json.dumps(row) and "command_line" not in json.dumps(row)
    assert row["clock_flag"] is False and row["time"] == "2026-12-12T12:00:00.000Z"


def test_file_rows_are_complete_and_have_no_content():
    assert set(tl.FILE_COLUMNS) <= set(fi.COLUMNS)
    r = {"event_time": NOW, "received_at": NOW, "event_uid": "c" * 64, "action": "renamed", "kind": "file",
         "path": r"C:\inetpub\wwwroot\new.aspx", "old_path": r"C:\inetpub\wwwroot\old.aspx", "file_name": "new.aspx",
         "sha256": "d" * 64, "transient": 0}
    row = tl.file_row(r, None)
    assert row["title"] == "Renamed new.aspx" and row["detail"]["old_path"].endswith("old.aspx")
    assert "transient" not in row["detail"] and row["clock_offset_s"] is None and row["clock_flag"] is None


@pytest.mark.parametrize("channel,eid", [
    ("Security", 4688), ("Security", 4689), ("microsoft-windows-sysmon/operational", 1),
    ("Microsoft-Windows-Sysmon/Operational", 1), ("microsoft-windows-powershell/operational", 4104),
    ("microsoft-windows-powershell/operational", 4103), ("windows powershell", 800), ("System", 7045),
    ("Security", 4697), ("Security", 4698),
])
def test_message_text_of_command_line_events_is_never_returned(channel, eid):
    assert tl.text_excluded(channel, eid)
    row = tl.event_row({"timestamp": NOW, "received_at": NOW, "event_uid": "e" * 64, "log_name": channel,
                        "provider": "p", "event_id": eid, "level": "information", "excerpt": SECRET,
                        "clock_skew_s": 0})
    assert SECRET not in json.dumps(row)
    # ...and the query keeps the text in ClickHouse (compared ignoring case: channels are stored lower case).
    assert f"(lower(log_name) = '{channel.lower()}' AND event_id IN (" in tl.events_sql("events")


def test_other_events_keep_a_short_excerpt_and_their_clock_offset():
    row = tl.event_row({"timestamp": NOW, "received_at": NOW + timedelta(seconds=30), "event_uid": "f" * 64,
                        "log_name": "Application", "provider": "Application Error", "event_id": 1000,
                        "level": "error", "excerpt": "Faulting application name: w3wp.exe" + "x" * 300,
                        "clock_skew_s": -600})
    assert row["title"] == "Application 1000 · Application Error"
    assert row["detail"]["excerpt"].startswith("Faulting") and len(row["detail"]["excerpt"]) == tl.EXCERPT_MAX
    assert row["clock_offset_s"] == -600 and row["clock_flag"] is True
    assert "splitByChar('\\n', message), 1)" in tl.events_sql("events"), "only the first line"


def test_a_stored_zero_offset_counts_only_when_the_upload_confirms_it():
    assert tl.event_offset({"clock_skew_s": -300}, None) == -300
    assert tl.event_offset({"clock_skew_s": 0}, None) is None, "rows before migrate-221 also hold 0"
    assert tl.event_offset({"clock_skew_s": 0}, 0) == 0
    assert tl.event_offset({"clock_skew_s": 0}, 500) == 500
    row = tl.event_row({"timestamp": NOW, "received_at": NOW, "event_uid": "9" * 64, "log_name": "System",
                        "provider": "x", "event_id": 1, "excerpt": "", "clock_skew_s": 0})
    assert row["clock_offset_s"] is None and row["clock_flag"] is None


def test_service_rows_never_show_the_service_command():
    sql = tl.events_sql("services")
    assert "'' AS excerpt" in sql and "message" not in sql.split("FROM")[0]
    assert "NOT (lower(log_name) = 'system' AND lower(provider) = 'service control manager'" in tl.events_sql("events")
    base = {"timestamp": NOW, "received_at": NOW, "event_uid": "1" * 64, "log_name": "System",
            "provider": "Service Control Manager", "level": "information", "clock_skew_s": 5}
    row = tl.service_row({**base, "event_id": 7045, "fields": json.dumps(
        {"ServiceName": "evilsvc", "ImagePath": f"cmd.exe /c {SECRET}", "StartType": "auto start",
         "AccountName": "LocalSystem"})})
    assert row["title"] == "evilsvc was installed" and row["detail"]["account"] == "LocalSystem"
    assert SECRET not in json.dumps(row)
    row = tl.service_row({**base, "event_id": 7036, "fields": {"param1": "Print Spooler", "param2": "stopped"}})
    assert row["title"] == "Print Spooler entered the stopped state" and row["clock_flag"] is False
    row = tl.service_row({**base, "event_id": 7040, "fields": {"param1": "BITS", "param2": "auto start",
                                                               "param3": "disabled"}})
    assert row["title"] == "BITS start type changed from auto start to disabled"


def test_appliance_and_date_rows_have_no_clock_offset():
    sw = tl.software_row({"id": 7, "observed_at": NOW, "category": "software", "action": "changed",
                          "subject": "7-Zip", "old_value": "23.01", "new_value": "24.08", "detail": {"vendor": "Igor"}})
    assert sw["title"] == "Updated 7-Zip 23.01 → 24.08" and sw["time_basis"] == "appliance"
    assert sw["clock_offset_s"] is None and sw["clock_flag"] is None and sw["ref"] == "software:7"
    up = tl.update_row({"kb": "KB5034441", "title": "Security Update", "description": "Security Update",
                        "installed_on": date(2026, 12, 10), "installed_by": "NT AUTHORITY\\SYSTEM", "first_seen": NOW})
    assert up["time"] == "2026-12-10T00:00:00.000Z" and up["time_basis"] == "date" and up["clock_flag"] is None
    al = tl.alert_rows({"id": "a1", "status": "resolved", "severity": "warning", "message": "CPU high",
                        "triggered_at": NOW - timedelta(hours=30), "resolved_at": NOW - timedelta(hours=1),
                        "rule_name": "CPU"}, NOW - timedelta(hours=24), NOW)
    assert [a["title"] for a in al] == ["Alert resolved: CPU"], "a raise before the window is not a row"


def test_merge_is_newest_first_and_says_when_cut():
    mk = lambda s, h: tl._row(s, time=NOW - timedelta(hours=h), received_at=None, title=s, detail={}, ref=f"{s}:{h}")
    items, cut = tl.merge({"events": [mk("events", 1), mk("events", 5)], "alerts": [mk("alerts", 3)]}, 2)
    assert [(r["source"], r["ref"]) for r in items] == [("events", "events:1"), ("alerts", "alerts:3")] and cut


# ── Availability ────────────────────────────────────────────────────

def _agent(**kw):
    base = {"platform": "windows", "capabilities": [px.CAPABILITY, fi.CAPABILITY, "event_details_v1"],
            "agent_status": "online", "last_heartbeat_at": NOW, "cardinality_limits": {},
            "feature_flags": {}, "event_log_filters": [{"channel": "System", "levels": ["error", "warning"]}]}
    base.update(kw)
    return base


def test_source_states():
    st = tl.source_states(None, {}, can_view_alerts=True, now=NOW)
    assert all(st[k]["state"] == "unsupported" for k in ("executions", "files", "events", "services", "software",
                                                         "updates", "restarts"))
    assert st["alerts"]["state"] == "available"

    linux = tl.source_states(_agent(platform="linux"), {}, can_view_alerts=False, now=NOW)
    assert linux["executions"] == {"state": "unsupported", "reason": "Process executions are recorded only by "
                                   "Windows agents", "note": None}
    assert linux["restarts"]["state"] == "available" and linux["alerts"]["state"] == "unavailable"

    st = tl.source_states(_agent(), {"inventory_baselined_at": None}, can_view_alerts=True, now=NOW)
    assert st["executions"]["state"] == "off" and st["files"]["state"] == "off"
    assert st["events"]["state"] == "available"
    assert st["services"]["state"] == "off" and "7036" in st["services"]["reason"]
    assert st["software"]["state"] == "unavailable"
    assert st["updates"] == {"state": "unsupported", "reason": "the agent is older than 1.18.0", "note": None}

    on = {"process_execution": {"enabled": True},
          "file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"]}}
    st = tl.source_states(_agent(cardinality_limits=on, last_heartbeat_at=NOW - timedelta(hours=2),
                                 event_log_filters=[{"channel": "System", "levels": ["information"],
                                                     "ids": [7036, 7040, 7045]}]),
                          {"inventory_baselined_at": NOW, "updates_reported_at": NOW - timedelta(days=2)},
                          can_view_alerts=True, now=NOW)
    assert st["executions"]["state"] == st["files"]["state"] == st["services"]["state"] == "available"
    assert "offline" in st["executions"]["note"]
    assert st["updates"]["state"] == "available" and "older than 24 h" in st["updates"]["note"]
    old = tl.source_states(_agent(capabilities=[]), {}, can_view_alerts=True, now=NOW)
    assert old["executions"]["reason"] == "the agent is older than 1.17.0"
    assert old["events"]["state"] == "unsupported"
    off = tl.source_states(_agent(feature_flags={"event_log": False}), {}, can_view_alerts=True, now=NOW)
    assert off["events"]["state"] == off["services"]["state"] == "off"


# ── Disposable PostgreSQL ───────────────────────────────────────────

def _server(db, name, tags=()):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags, "
                        "inventory_baselined_at) VALUES ($1, $1, '192.0.2.30', 'agent', $2::jsonb, now()) "
                        "RETURNING id", name, list(tags)))
    aid = str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
        "api_key_hash, last_heartbeat_at, capabilities, clock_skew_s, clock_skew_at) "
        "VALUES ($1, $2, $1, 'windows', '1.19.0', 'online', now(), repeat('a', 64), now(), $3::jsonb, 400, now()) "
        "RETURNING id", f"uid-{name}", sid, [px.CAPABILITY, fi.CAPABILITY, "event_details_v1"]))
    return sid, aid


def _ch_rows(now: datetime) -> dict[str, list[dict]]:
    t = now.replace(tzinfo=None)
    return {
        "host_process_executions": [{
            "event_time": t - timedelta(hours=1), "received_at": t - timedelta(minutes=59), "event_uid": "a" * 64,
            "source": "sysmon_1", "action": "start", "pid": 7, "image": r"C:\Windows\System32\cmd.exe",
            "image_name": "cmd.exe", "parent_image": r"C:\Windows\explorer.exe", "user": r"CORP\bob",
            "user_sid": "", "integrity": "High", "elevation": "", "sha256": "b" * 64, "hash_status": "ok",
            "signature": "signed", "exit_status": "", "command_line": f"cmd.exe /c {SECRET}"}],
        "host_event_details": [
            {"timestamp": t - timedelta(hours=2), "received_at": t - timedelta(hours=2), "event_uid": "c" * 64,
             "log_name": "Security", "provider": "Microsoft-Windows-Security-Auditing", "event_id": 4688,
             "level": "audit", "component": "", "excerpt": SECRET, "fields": "{}", "clock_skew_s": 0},
            {"timestamp": t - timedelta(hours=3), "received_at": t - timedelta(hours=3), "event_uid": "d" * 64,
             "log_name": "Application", "provider": "Application Error", "event_id": 1000, "level": "error",
             "component": "w3wp.exe", "excerpt": "Faulting application name: w3wp.exe", "fields": "{}",
             "clock_skew_s": -900}],
        "services": [
            {"timestamp": t - timedelta(hours=4), "received_at": t - timedelta(hours=4), "event_uid": "e" * 64,
             "log_name": "System", "provider": "Service Control Manager", "event_id": 7045, "level": "information",
             "component": "evilsvc", "excerpt": "",
             "fields": json.dumps({"ServiceName": "evilsvc", "ImagePath": f"cmd /c {SECRET}"}), "clock_skew_s": 2}],
    }


def test_timeline_route(pg_db, monkeypatch):
    import app.core.database as database

    db = pg_db
    now = datetime.now(timezone.utc).replace(microsecond=0)
    db.execute("UPDATE agent_policies SET cardinality_limits = $2::jsonb, event_log_filters = $3::jsonb "
               "WHERE name = $1", "Windows Baseline", {"process_execution": {"enabled": True}},
               [{"channel": "System", "levels": ["information", "warning", "error", "critical"]}])
    sid, aid = _server(db, "tl-web", tags=("web",))
    bare = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags) "
                         "VALUES ('tl-bare', 'tl-bare', '192.0.2.31', 'agent', '[]'::jsonb) RETURNING id"))
    # The upload that carried the execution: the agent clock was 400 s ahead.
    db.execute("INSERT INTO agent_host_result_batches (agent_id, batch_id, server_id, payload_sha256, "
               "sequence_start, sequence_end, clock_skew_s, created_at, completed_at) "
               "VALUES ($1, 'b1', $2, repeat('0', 64), 1, 1, 400, $3, $3)",
               aid, sid, now - timedelta(minutes=59, seconds=5))
    db.execute("INSERT INTO agent_host_result_batches (agent_id, batch_id, server_id, payload_sha256, "
               "sequence_start, sequence_end, clock_skew_s, created_at, completed_at) "
               "VALUES ($1, 'b2', $2, repeat('0', 64), 2, 2, 1, $3, $3)", aid, sid, now - timedelta(hours=5))
    db.execute("INSERT INTO server_lifecycle_events (server_id, event_uid, kind, event_time, observed_at, detail) "
               "VALUES ($1, 'lc1', 'unexpected_restart', $2, $3, $4::jsonb)", sid, now - timedelta(hours=5, minutes=1),
               now - timedelta(hours=5), {"provider": "Microsoft-Windows-Kernel-Power", "event_id": 41,
                                          "message": SECRET})
    db.execute("INSERT INTO inventory_change_events (observed_at, asset_kind, asset_id, asset_name, category, action, "
               "subject, old_value, new_value) VALUES ($1, 'server', $2, 'tl-web', 'software', 'added', 'PuTTY', "
               "NULL, '0.81')", now - timedelta(hours=6), sid)
    db.execute("INSERT INTO server_installed_updates (server_id, kb, title, installed_on) "
               "VALUES ($1, 'KB5034441', 'Security Update', $2)", sid, now.date())
    db.execute("INSERT INTO server_update_status (server_id, updates_complete, updates_reported_at) "
               "VALUES ($1, true, now())", sid)
    db.execute("INSERT INTO alerts (server_id, severity, message, status, triggered_at, metadata) "
               "VALUES ($1, 'warning', 'tl-web logged System event 7045', 'active', $2, '{}'::jsonb)",
               sid, now - timedelta(minutes=30))

    rows = _ch_rows(now)
    seen = []

    class FakeCH:
        def query(self, sql, parameters=None):
            seen.append((sql, parameters))
            if "host_file_events" in sql:
                raise ConnectionError("ClickHouse is down")
            key = "services" if "'' AS excerpt" in sql else next(k for k in rows if k in sql)
            data = rows[key]
            cols = list(data[0])
            return SimpleNamespace(column_names=cols, result_rows=[[r[c] for c in cols] for r in data])

    monkeypatch.setattr(database, "get_ch_client", lambda: FakeCH())
    with api_client(db, role="viewer", username="tl-reader") as c:
        r = c.get(f"/api/v1/servers/{sid}/timeline")
        assert r.status_code == 200, r.text
        body = r.json()
        assert SECRET not in r.text and "command_line" not in r.text
        assert not any("command_line" in s for s, _ in seen), "the query never selects command-line text"
        assert seen[0][1]["server_id"] == sid and seen[0][1]["limit"] == 500

        src = body["sources"]
        assert src["files"]["state"] == "unavailable" and src["files"]["reason"] == "the store could not be read"
        assert src["executions"]["state"] == "available" and src["events"]["state"] == "available"
        assert src["services"]["state"] == "available" and src["updates"]["state"] == "available"
        assert src["alerts"]["state"] == "available" and src["software"]["state"] == "available"
        assert body["server_clock"]["clock_offset_s"] == 400 and body["server_clock"]["clock_flag"] is True

        by = {i["ref"]: i for i in body["items"]}
        ex = by["execution:" + "a" * 64]
        assert ex["title"] == "Started cmd.exe" and ex["clock_offset_s"] == 400 and ex["clock_flag"] is True
        assert ex["received_at"] and ex["time"] < ex["received_at"]
        sec = by["event:" + "c" * 64]
        assert "excerpt" not in sec["detail"]
        assert sec["clock_offset_s"] is None and sec["clock_flag"] is None, "a stored 0 no upload confirms is not measured"
        app_err = by["event:" + "d" * 64]
        assert app_err["detail"]["excerpt"].startswith("Faulting") and app_err["clock_flag"] is True
        svc = by["event:" + "e" * 64]
        assert svc["source"] == "services" and svc["title"] == "evilsvc was installed"
        assert svc["clock_offset_s"] == 2 and svc["clock_flag"] is False
        lc = by["lifecycle:lc1"]
        assert lc["title"] == "Unexpected shutdown or restart" and lc["clock_offset_s"] == 1
        assert lc["detail"] == {"kind": "unexpected_restart", "provider": "Microsoft-Windows-Kernel-Power",
                                "event_id": 41}
        assert by["update:KB5034441"]["time_basis"] == "date"
        sw = next(i for i in body["items"] if i["source"] == "software")
        assert sw["title"] == "Installed PuTTY 0.81" and sw["clock_flag"] is None
        assert any(i["source"] == "alerts" and i["title"].startswith("Alert raised") for i in body["items"])
        times = [i["time"] for i in body["items"]]
        assert times == sorted(times, reverse=True)

        part = c.get(f"/api/v1/servers/{sid}/timeline", params={"sources": "executions,restarts", "limit": 1}).json()
        assert [i["source"] for i in part["items"]] == ["executions"] and part["truncated"] is True
        assert part["sources"]["restarts"]["more"] is True and part["sources"]["files"]["requested"] is False

        since = (now - timedelta(hours=2, minutes=30)).isoformat()
        until = (now - timedelta(minutes=45)).isoformat()
        win = c.get(f"/api/v1/servers/{sid}/timeline", params={"since": since, "until": until,
                                                                "sources": "restarts,alerts,executions"}).json()
        assert [i["source"] for i in win["items"]] == ["executions"], "restarts and alerts outside the range"
        assert seen[-1][1]["since"] == (now - timedelta(hours=2, minutes=30)).replace(tzinfo=None)
        assert seen[-1][1]["until"] == (now - timedelta(minutes=45)).replace(tzinfo=None)
        assert win["hours"] == 1.75

        assert c.get(f"/api/v1/servers/{sid}/timeline", params={"hours": 2160}).status_code == 422
        assert c.get(f"/api/v1/servers/{sid}/timeline", params={"sources": "argv"}).status_code == 422
        unknown = c.get(f"/api/v1/servers/{bare}/timeline").json()
        assert unknown["sources"]["executions"]["reason"] == "no agent on this server"

    with api_client(db, role="viewer", scope_tags=("db",), username="tl-db-team") as c:
        assert c.get(f"/api/v1/servers/{sid}/timeline").status_code == 404
        assert c.get("/api/v1/servers/00000000-0000-0000-0000-000000000000/timeline").status_code == 404

    with api_client(db, role="tl-servers-only", permissions=["servers.view"], username="tl-sysadmin") as c:
        body = c.get(f"/api/v1/servers/{sid}/timeline").json()
        assert body["sources"]["alerts"]["state"] == "unavailable"
        assert not any(i["source"] == "alerts" for i in body["items"])

    with api_client(db, role="tl-no-servers", permissions=["alerts.view"], username="tl-noc") as c:
        assert c.get(f"/api/v1/servers/{sid}/timeline").status_code == 403
