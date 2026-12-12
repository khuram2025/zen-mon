"""File integrity monitoring (NemesIIS Phase 4; docs/file-integrity.md).

Unit tests for the policy, the stored changes, the status block and the
coverage cell, plus disposable-PostgreSQL tests (pg_fixture, never the
appliance database) for the policy audit, the agent configuration and the
read API. ClickHouse is faked: the table itself is created by migrate-231.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import file_integrity as fi

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

UID = "e" * 64
ROOT = __import__("pathlib").Path(__file__).resolve().parents[2]


def change(**kw):
    base = {"event_uid": UID, "action": "modified", "kind": "file", "root": r"C:\inetpub\wwwroot",
            "path": r"C:\inetpub\wwwroot\default.aspx", "sha256": "A" * 64, "old_sha256": "b" * 64,
            "size": 120, "old_size": 100, "modified": "2026-12-12T10:00:00Z", "owner": "S-1-5-32-544",
            "detected_at": "2026-12-12T10:00:05.123456789Z"}
    base.update(kw)
    return base


# ── Policy ──────────────────────────────────────────────────────────

def test_off_by_default_with_bounded_defaults():
    p = fi.validated_policy(None)
    assert p == {"enabled": False, "paths": [], "exclude": [], "max_files": 20000,
                 "hash_bytes_per_minute": 256 << 20, "max_file_bytes": 64 << 20, "iis_sites": False}
    assert fi.policy_of({}) == p
    assert fi.policy_of({"file_integrity": {"enabled": "yes"}}) == p, "an unusable stored block counts as off"


def test_folders_are_normalised_and_deduplicated():
    p = fi.validated_policy({"enabled": True, "paths": [r"C:\inetpub\wwwroot\\", {"path": r"c:\INETPUB\wwwroot"},
                                                        {"path": r"D:\Sites\api", "recursive": False}],
                             "exclude": ["*.log", "*.log", r"App_Data\cache"]})
    assert p["paths"] == [{"path": r"C:\inetpub\wwwroot", "recursive": True},
                          {"path": r"D:\Sites\api", "recursive": False}]
    assert p["exclude"] == ["*.log", r"App_Data\cache"]


@pytest.mark.parametrize("raw,words", [
    ({"enabled": True}, "at least one folder"),
    ({"enabled": True, "paths": ["C:\\"]}, "whole drive"),
    ({"enabled": True, "paths": ["C:"]}, "whole drive"),
    ({"paths": [r"\\fileserver\share"]}, "drive letter"),
    ({"paths": [r"inetpub\wwwroot"]}, "drive letter"),
    ({"paths": [r"\\?\C:\inetpub"]}, "drive letter"),
    ({"paths": [r"C:\inetpub\*"]}, "wildcards"),
    ({"paths": [r"C:\inetpub\..\Windows"]}, '".."'),
    ({"paths": [r"C:\inetpub" + "\x00"]}, "wildcards"),
    ({"paths": [{"path": r"C:\a", "recursive": "yes"}]}, "recursive"),
    ({"paths": [{"path": r"C:\a", "follow_links": True}]}, "{path, recursive}"),
    ({"paths": [rf"C:\site{i}" for i in range(21)]}, "at most 20"),
    ({"exclude": ["a|b"]}, "exclude"),
    ({"exclude": ["x"] * 51}, "at most 50"),
    ({"max_files": 10}, "max_files"),
    ({"hash_bytes_per_minute": 3 << 30}, "hash_bytes_per_minute"),
    ({"max_file_bytes": True}, "max_file_bytes"),
    ({"content": True}, "unknown setting"),
    ({"iis_sites": "yes"}, "iis_sites must be true or false"),
])
def test_policy_validation_refuses(raw, words):
    with pytest.raises(ValueError, match=None) as exc:
        fi.validated_policy(raw)
    assert words in str(exc.value)


def test_config_goes_only_to_capable_windows_agents_while_on():
    on = {"file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"]}}
    assert fi.config_for_agent(on, [fi.CAPABILITY], "windows")["paths"][0]["path"] == r"C:\inetpub\wwwroot"
    assert fi.config_for_agent(on, [], "windows") is None, "older agents never receive it"
    assert fi.config_for_agent(on, [fi.CAPABILITY], "linux") is None
    assert fi.config_for_agent({"file_integrity": {"enabled": False, "paths": [r"C:\a"]}},
                               [fi.CAPABILITY], "windows") is None


def test_policy_limits_validation_stores_the_complete_block_and_keeps_it_out_of_int_limits():
    from app.services import event_log_policy
    from app.api.v1.agents import agent_int_limits
    raw = event_log_policy.validated_limits({"file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"]}})
    assert raw["file_integrity"]["max_files"] == 20000 and raw["file_integrity"]["paths"][0]["recursive"] is True
    assert "file_integrity" not in agent_int_limits(raw)
    with pytest.raises(ValueError):
        event_log_policy.validated_limits({"file_integrity": {"paths": ["\\\\server\\share"]}})


# ── Changes ─────────────────────────────────────────────────────────

def test_normalize_keeps_a_valid_change():
    e = fi.normalize(change())
    assert e["sha256"] == "a" * 64 and e["old_sha256"] == "b" * 64 and e["file_name"] == "default.aspx"
    assert e["event_time"] == datetime(2026, 12, 12, 10, 0, 5, 123456, tzinfo=timezone.utc)
    assert e["modified_at"] == datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    assert e["owner"] == "S-1-5-32-544" and e["old_path"] == ""


@pytest.mark.parametrize("kw", [
    {"event_uid": "x"}, {"action": "read"}, {"path": r"\\server\share\a.txt"}, {"path": ""},
    {"sha256": "zz"}, {"old_sha256": "1" * 63}, {"detected_at": "yesterday"},
])
def test_normalize_refuses(kw):
    with pytest.raises(ValueError):
        fi.normalize(change(**kw))


def test_unknown_values_are_not_stored():
    e = fi.normalize(change(action="renamed", old_path=r"C:\inetpub\wwwroot\old.aspx", kind="symlink",
                            owner="BUILTIN\\Administrators", signature="trust me", modified="not a time"))
    assert e["old_path"].endswith("old.aspx") and e["kind"] == "file"
    assert e["owner"] == "" and e["signature"] == "" and e["modified_at"] is None
    assert fi.normalize(change(action="deleted", old_path=r"C:\x"))["old_path"] == "", "only renames carry one"


def test_transient_create_and_delete_are_kept_without_a_hash():
    made = fi.normalize(change(action="created", kind="unknown", sha256="", old_sha256="", hash_state="not_found",
                               transient=True, modified=None))
    gone = fi.normalize(change(action="deleted", kind="unknown", sha256="", old_sha256="", transient=True))
    assert made["transient"] == gone["transient"] == 1 and made["kind"] == "unknown" and made["sha256"] == ""
    assert made["hash_state"] == "not_found"
    assert fi.normalize(change(transient=True))["transient"] == 0, "only a create or delete is transient"
    assert fi.normalize(change(action="created", transient="yes"))["transient"] == 0
    assert fi.present([{"transient": 1}])[0]["transient"] is True


def test_metric_sample_validates_file_events():
    from pydantic import ValidationError
    from app.schemas.agent import MetricSample
    MetricSample(kind="file_event", timestamp=datetime.now(timezone.utc), data=change())
    with pytest.raises(ValidationError):
        MetricSample(kind="file_event", timestamp=datetime.now(timezone.utc), data=change(action="read"))


def test_file_events_do_not_count_as_host_telemetry():
    from app.services import host_metric_service as hm
    assert hm.KIND_INSERTERS["file_event"] is fi.insert
    assert "file_event" not in hm.HOST_TELEMETRY_KINDS


def test_insert_collapses_duplicates_and_caps_the_envelope():
    sent = []
    client = SimpleNamespace(insert=lambda table, data, column_names: sent.append((table, data, column_names)))
    assert fi.insert(client, "agent", "server", [change(), change()]) == 2
    table, data, cols = sent[0]
    assert table == fi.TABLE and len(data) == 1 and cols == fi.COLUMNS and len(data[0]) == len(cols)
    with pytest.raises(ValueError):
        fi.insert(client, "agent", "server", [change()] * 2001)


def test_agent_actions_match():
    src = (ROOT / "ZenPlus_Agent/internal/collectors/fim.go").read_text()
    for action in fi.ACTIONS:
        assert f'"action": "{action}"' in src, action
    assert f'FileIntegrityCapability = "{fi.CAPABILITY}"' in src


def test_query_binds_every_value_and_also_matches_old_paths_and_hashes():
    sql, params = fi.query_sql(action="renamed", path="default.aspx", sha256="A" * 64)
    assert "old_path" in sql and "old_sha256" in sql and "default.aspx" not in sql
    assert params == {"action": "renamed", "path": "default.aspx", "sha256": "a" * 64}
    sql, params = fi.query_sql(action="read", path=None, sha256=None)
    assert params == {} and "action =" not in sql
    with pytest.raises(ValueError):
        fi.query_sql(action=None, path=None, sha256="nothex")


def test_present_times_are_utc_and_a_missing_time_is_null():
    t = datetime(2026, 12, 12, 10)
    out = fi.present([{"event_time": t, "received_at": t, "modified_at": datetime(1970, 1, 1)}])[0]
    assert out["event_time"] == "2026-12-12T10:00:00Z" and out["modified_at"] is None


# ── Status and coverage ─────────────────────────────────────────────

def status_block(*roots, **kw):
    base = {"roots": list(roots), "events": 0, "pending": 0, "not_hashed": 0, "overflows": 0, "max_files": 20000,
            "hash_bytes_per_minute": 256 << 20, "cut": False}
    base.update(kw)
    return base


def root(path=r"C:\inetpub\wwwroot", state="ok", files=120, error=None, source=None):
    r = {"path": path, "recursive": True, "state": state, "files": files}
    if error:
        r["error"] = error
    if source:
        r["source"] = source
    return r


def test_iis_sites_alone_turns_the_policy_on():
    p = fi.validated_policy({"enabled": True, "iis_sites": True})
    assert p["enabled"] and p["iis_sites"] and p["paths"] == []
    assert fi.config_for_agent({"file_integrity": p}, [fi.CAPABILITY], "windows")["iis_sites"] is True


def test_iis_status_is_bounded_and_never_carries_paths():
    got = fi.validate_status(status_block(root(source="iis"), root(path=r"D:\x", source="evil"),
                                          iis={"state": "ok", "sites": 3, "error": "e" * 999, "paths": ["C:\\x"],
                                               "skipped": {"variable": 2, "limit": -1, "other": 5}}))
    assert [r["source"] for r in got["roots"]] == ["iis", None]
    assert got["iis"] == {"state": "ok", "sites": 3, "skipped": {"variable": 2, "not_local": 0, "limit": 0},
                          "error": "e" * 256}
    assert "iis" not in fi.validate_status(status_block(root(), iis={"state": "weird"}))


def test_validate_status_bounds():
    got = fi.validate_status(status_block(root(error="x" * 999), {"state": "bogus"}, "nope", pending=-3))
    assert len(got["roots"]) == 1 and len(got["roots"][0]["error"]) == 256 and got["pending"] == 0
    assert fi.validate_status({"events": 1}) is None and fi.validate_status("x") is None


NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
ON = {"file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"]}}
IIS = {"file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"], "iis_sites": True}}


def _row(status=None, at=NOW - timedelta(minutes=2), limits=ON, caps=(fi.CAPABILITY,)):
    return {"platform": "windows", "capabilities": list(caps), "cardinality_limits": limits,
            "file_integrity_status": status, "file_integrity_status_at": at if status else None}


@pytest.mark.parametrize("row,state,words", [
    (_row(limits={}), "off", "not turned on"),
    (_row(caps=()), "unsupported", "1.19.0"),
    (_row(), "unknown", "no folder status"),
    (_row(status_block(root()), at=NOW - timedelta(hours=1)), "late", "no folder status for"),
    (_row(status_block(root(state="refused", error="outside this host's file check allow list"))), "error",
     "allow list"),
    (_row(status_block(root(path=r"C:\other"))), "unknown", r"not reported yet: C:\inetpub\wwwroot"),
    (_row(status_block(root(state="limit", error="more than 20000 files: the rest are not watched"))), "warning",
     "more than 20000"),
    (_row(status_block(root(), not_hashed=4)), "warning", "4 files not hashed yet"),
    (_row(status_block(root(state="baselining"))), "ok", "first baseline"),
    (_row(status_block(root(path=r"c:\INETPUB\wwwroot"))), "ok", "1 folder, 120 items"),
    (_row(status_block(root()), limits=IIS), "unknown", "IIS sites not reported yet"),
    (_row(status_block(root(), iis={"state": "error", "error": "the IIS configuration is not well-formed XML"}),
          limits=IIS), "error", "not well-formed XML"),
    (_row(status_block(root(), iis={"state": "not_installed", "sites": 0}), limits=IIS), "warning",
     "IIS is not installed"),
    (_row(status_block(root(), iis={"state": "ok", "sites": 30, "skipped": {"limit": 12, "variable": 1}}),
          limits=IIS), "warning", "12 not watched (more than 20 folders or 100 sites); IIS sites: 1 folders"),
    (_row(status_block(root(), iis={"state": "ok", "sites": 2}), limits=IIS), "ok", "1 folder"),
])
def test_coverage_cell(row, state, words):
    from app.services import collection_coverage as cc
    got = cc.file_integrity_cell(row, NOW)
    assert got["state"] == state and words in (got.get("detail") or ""), got


def test_coverage_lists_the_module_and_linux_is_not_applicable():
    from app.services import collection_coverage as cc
    assert "file_integrity" in cc.MODULES and cc.MODULE_LABELS["file_integrity"] == "File integrity"
    assert cc.file_integrity_cell({"platform": "linux"})["state"] == "na"


# ── Retention ───────────────────────────────────────────────────────

def test_retention_category_is_bounded_with_a_14_day_default():
    from app.services.storage_service import CATEGORIES, classify_table
    from app.services.storage_policy import CATEGORY_PURGE_PRIORITY
    assert classify_table("host_file_events") == "file_events"
    cat = CATEGORIES["file_events"]
    assert (cat["default_days"], cat["min_days"], cat["max_days"]) == (14, 1, 90)
    assert "file_events" in CATEGORY_PURGE_PRIORITY


def test_migration_default_ttl_and_columns_match():
    sql = (ROOT / "scripts" / "migrate-231-file-integrity-clickhouse.sql").read_text()
    assert "toIntervalDay(14)" in sql
    cols = sql.split("zenplus.host_file_events\n(", 1)[1].split("INDEX", 1)[0]
    added = (ROOT / "scripts" / "migrate-233-file-events-transient-clickhouse.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS transient UInt8 DEFAULT 0" in added
    assert [line.split()[0] for line in cols.strip().splitlines() if line.strip()] + ["transient"] == fi.COLUMNS


# ── Disposable PostgreSQL ───────────────────────────────────────────

def _server(db, name, tags=(), caps=(fi.CAPABILITY,)):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags) "
                        "VALUES ($1, $1, '192.0.2.20', 'agent', $2::jsonb) RETURNING id", name, list(tags)))
    aid = str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
        "api_key_hash, last_heartbeat_at, capabilities) "
        "VALUES ($1, $2, $1, 'windows', '1.19.0', 'online', now(), repeat('a', 64), now(), $3::jsonb) RETURNING id",
        f"uid-{name}", sid, list(caps)))
    return sid, aid


def _baseline(db):
    return str(db.scalar("SELECT id FROM agent_policies WHERE name = 'Windows Baseline'"))


def test_policy_changes_need_servers_manage_and_are_audited(pg_db):
    db = pg_db
    pid = _baseline(db)
    on = {"cardinality_limits": {"file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"]}}}
    with api_client(db, role="viewer", username="fim-viewer") as c:
        assert c.patch(f"/api/v1/agent-policies/{pid}", json=on).status_code == 403
    manager = dict(role="fim-manager", permissions=["servers.view", "servers.manage"], username="fim-manager",
                   persist_user=True)
    with api_client(db, **manager) as c:
        r = c.patch(f"/api/v1/agent-policies/{pid}", json=on)
        assert r.status_code == 200, r.text
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={
            "cardinality_limits": {"file_integrity": {"enabled": True, "paths": ["\\\\nas\\web"]}}})
        assert r.status_code == 422
        r = c.patch(f"/api/v1/agent-policies/{pid}", json=on)  # unchanged: no second entry
        assert r.status_code == 200
    stored = db.scalar("SELECT cardinality_limits->'file_integrity'->>'max_files' FROM agent_policies WHERE id = $1",
                       pid)
    assert stored == "20000"
    audits = db.query("SELECT actor_username FROM audit_logs WHERE action = 'agent_policy.file_integrity'")
    assert [a[0] for a in audits] == ["fim-manager"]


def test_config_and_read_api(pg_db, monkeypatch):
    from sqlalchemy import text
    from app.api.v1 import agents
    import app.core.database as database

    db = pg_db
    pid = _baseline(db)
    db.execute("UPDATE agent_policies SET cardinality_limits = $2::jsonb WHERE id = $1", pid,
               {"file_integrity": {"enabled": True, "paths": [r"C:\inetpub\wwwroot"]}})
    sid, aid = _server(db, "fim-web", tags=("web",))
    old_sid, old_aid = _server(db, "fim-old", caps=())
    db.execute("UPDATE agents SET file_integrity_status = $2::jsonb, file_integrity_status_at = now() WHERE id = $1",
               aid, fi.validate_status(status_block(root())))

    async def _auth(agent_id, token, s):
        return dict((await s.execute(text("SELECT * FROM agents WHERE id = :id"), {"id": agent_id})).mappings().first())

    monkeypatch.setattr(agents, "_authenticate", _auth)
    monkeypatch.setattr(agents, "_client_ip", lambda request: "192.0.2.99")
    with api_client(db, role="admin", username="fim-cfg") as c:
        sent = c.get("/api/v1/agents/config", headers={"X-Agent-Id": aid, "Authorization": "Bearer t"}).json()
        assert sent["file_integrity"]["enabled"] is True
        assert sent["file_integrity"]["paths"] == [{"path": r"C:\inetpub\wwwroot", "recursive": True}]
        assert "file_integrity" not in sent["cardinality_limits"]
        old = c.get("/api/v1/agents/config", headers={"X-Agent-Id": old_aid, "Authorization": "Bearer t"}).json()
        assert old.get("file_integrity") is None and old["etag"] != sent["etag"]

    t = datetime(2026, 12, 12, 10)
    rows = [dict(fi.normalize(change()), received_at=t, event_time=t)]
    cols = [c_ for c_ in fi.COLUMNS if c_ not in ("server_id", "agent_id")]
    seen = []

    class FakeCH:
        def query(self, sql, parameters=None):
            seen.append((sql, parameters))
            return SimpleNamespace(column_names=cols, result_rows=[[r[c_] for c_ in cols] for r in rows])

    monkeypatch.setattr(database, "get_ch_client", lambda: FakeCH())
    with api_client(db, role="viewer", username="fim-reader") as c:
        body = c.get(f"/api/v1/servers/{sid}/file-events?path=default&action=modified").json()
        assert body["monitoring"] == "on" and body["items"][0]["path"].endswith("default.aspx")
        assert body["status"]["roots"][0]["files"] == 120 and body["status_at"]
        assert seen[-1][1]["server_id"] == sid and seen[-1][1]["path"] == "default"
        assert c.get(f"/api/v1/servers/{old_sid}/file-events").json()["monitoring"] == "unsupported"
    with api_client(db, role="viewer", scope_tags=("db",), username="fim-db-team") as c:
        assert c.get(f"/api/v1/servers/{sid}/file-events").status_code == 404


def test_status_is_stored_from_a_batch(pg_db):
    import asyncio
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    db = pg_db
    sid, aid = _server(db, "fim-health")

    async def run():
        engine = create_async_engine(db.url, poolclass=NullPool)
        try:
            async with AsyncSession(engine) as s:
                await fi.record_status(s, aid, {"file_integrity": status_block(root(state="baselining"))})
                await fi.record_status(s, aid, {"software": []})  # no block: unchanged
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(run())
    assert db.scalar("SELECT file_integrity_status->'roots'->0->>'state' FROM agents WHERE id = $1", aid) == "baselining"
