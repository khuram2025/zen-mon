"""On-demand file check (NemesIIS Phase 2, part 2; docs/file-check.md).

Unit tests for path/hash validation and answer normalisation, plus
disposable-PostgreSQL tests (pg_fixture, never the appliance database) for
the admin-only API, tag/group selection, the agent answer path (stored once,
normalised; no raw output in agent_command_results, no paths left in closed
commands), expiry, the scheduled sweeper's retention purge, and a simulated
120-server assessment (acceptance test 13): every server and path ends in a
state and a server that did not answer is never "not found".
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.services import file_checks as fc

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

SHA256 = "a" * 64
SHA1 = "b" * 40
MD5 = "c" * 32
T = "2026-12-12T08:00:00Z"


@pytest.mark.parametrize("paths", [
    [], ["relative.exe"], [r"\\srv\share\x.exe"], [r"C:\x.exe:ads"], [r"C:\dir\..\x.exe"], [r"C:\*\x.exe"],
    [r"C:\d?r\x.exe"], [r"C:\x[ab].exe"], [r"C:\dir\*:ads"], [r"C:\dir\.."], [r"C:/x.exe"], [r"C:\dir.\x.exe"], [r"C:\a\\b.exe"], [f"C:\\f{i}.exe" for i in range(11)], [42],
])
def test_paths_refused(paths):
    with pytest.raises(fc.FileCheckError):
        fc.validated_paths(paths)


def test_paths_deduplicated_ignoring_case():
    assert fc.validated_paths([r" C:\inetpub\x.aspx ", r"c:\INETPUB\x.aspx", r"D:\a b\c.dll"]) == [
        r"C:\inetpub\x.aspx", r"D:\a b\c.dll"]


def test_wildcards_only_in_the_last_part():
    assert fc.validated_paths([r"C:\inetpub\wwwroot\*.aspx", r"C:\Windows\Temp\x?.dll"]) == [
        r"C:\inetpub\wwwroot\*.aspx", r"C:\Windows\Temp\x?.dll"]
    assert fc.is_pattern(r"C:\a\*.dll") and not fc.is_pattern(r"C:\a*b\x.dll".replace("*", ""))


def test_registry_items():
    assert fc.validated_registry(["HKLM\\SOFTWARE\\Vendor\\", {"key": r"hkey_users\S-1-5-18\Run", "value": "x"}]) == [
        {"key": r"HKLM\SOFTWARE\Vendor"}, {"key": r"hkey_users\S-1-5-18\Run", "value": "x"}]
    for bad in ([r"HKCU\Software"], [r"HKLM\a\\b"], [r"HKLM\*"], ["HKLM"], [{"key": r"HKLM\x", "value": "a\x01"}],
                [f"HKLM\\k{i}" for i in range(11)]):
        with pytest.raises(fc.FileCheckError):
            fc.validated_registry(bad)


def test_pattern_and_registry_answers():
    pat = r"C:\inetpub\*.aspx"
    out = fc.normalize_files({"files": [
        dict(_found(r"C:\inetpub\a.aspx", sha1=SHA1), pattern=pat),
        dict(_found(r"C:\inetpub\b.aspx"), pattern=pat),
        {"path": pat, "pattern": pat, "state": "could_not_check",
         "reason": "limit: more than 100 matches; the first 100 are listed"},
        {"path": r"C:\x\*.php", "pattern": r"C:\x\*.php", "state": "not_found", "reason": "no name in the folder matches"},
    ]}, [pat, r"C:\x\*.php", r"C:\y\*.js"], [SHA1])
    assert out[0]["state"] == "found" and len(out[0]["matches"]) == 2 and out[0]["matched"] is True
    assert "first 100" in out[0]["reason"]
    assert out[1]["state"] == "not_found" and out[1]["matches"] == []
    assert out[2]["state"] == "could_not_check", "a pattern the agent did not answer was not checked"
    old = fc.normalize_files({"files": []}, [pat], v2=False)[0]
    assert old["state"] == "unavailable" and old["reason"] == fc.OLD_AGENT_REASON
    reg = fc.normalize_registry({"registry": [
        {"key": r"HKLM\SOFTWARE\X", "state": "found", "subkeys": 2, "values": 3, "last_write": T, "data": "never"},
        {"key": r"HKLM\SOFTWARE\X", "value": "Run", "state": "found", "value_type": "string", "value_size": 40}]},
        [{"key": r"HKLM\SOFTWARE\X"}, {"key": r"HKLM\SOFTWARE\X", "value": "Run"}, {"key": r"HKU\.DEFAULT"}])
    assert reg[0]["subkeys"] == 2 and "data" not in reg[0] and reg[1]["value_size"] == 40
    assert reg[2]["state"] == "could_not_check"
    assert fc.normalize_registry({}, [{"key": "HKLM\\X"}], v2=False)[0]["state"] == "unavailable"


def test_hashes():
    assert fc.validated_hashes([], []) == ([], [])
    assert fc.validated_hashes(["md5"], [SHA256.upper(), f" {SHA1} ", SHA1]) == (["sha1", "md5"], [SHA256, SHA1])
    for extra, match in ((["sha512"], []), ([], ["xyz"]), ([], ["a" * 33]), ([], [SHA256[:-1] + "g"]),
                         ([], [f"{i:064x}" for i in range(51)])):
        with pytest.raises(fc.FileCheckError):
            fc.validated_hashes(extra, match)


def test_answers_are_normalised_per_requested_path():
    paths = [r"C:\a.exe", r"C:\b.exe", r"C:\c.exe", r"C:\d", r"C:\e.txt", r"C:\f.exe"]
    out = fc.normalize_files({"files": [
        {"path": r"c:\A.EXE", "state": "found", "kind": "file", "size": 10, "sha256": SHA256.upper(), "sha1": SHA1,
         "signature": "signed", "created": T, "modified": T, "owner": "BUILTIN\\Administrators", "checked_at": T,
         "content": "never kept"},
        {"path": r"C:\b.exe", "state": "not_found", "sha256": SHA256, "size": 5, "owner": "x", "checked_at": T},
        {"path": r"C:\never-asked.exe", "state": "found"},
        {"path": r"C:\c.exe", "state": "unavailable"},
        {"path": r"C:\d", "state": "found", "kind": "directory", "size": 4096, "sha256": SHA256, "owner": "o"},
        {"path": r"C:\e.txt", "state": "found", "kind": "file", "size": 0, "sha256": SHA256, "modified": "yesterday"},
    ]}, paths, [SHA1])
    by = {f["path"]: f for f in out}
    assert [f["path"] for f in out] == paths
    a = by[r"C:\a.exe"]
    assert (a["state"], a["kind"], a["size"], a["sha256"], a["sha1"], a["owner"], a["created"], a["matched"]) == (
        "found", "file", 10, SHA256, SHA1, "BUILTIN\\Administrators", T, True)
    assert "content" not in a, "nothing outside the known fields is kept"
    b = by[r"C:\b.exe"]
    assert b["state"] == "not_found" and b["size"] is None and b["sha256"] is None and b["owner"] is None
    assert b["checked_at"] == T, "only a found path carries facts; every path keeps when it was checked"
    assert by[r"C:\c.exe"]["state"] == "could_not_check", "the agent never answers unavailable"
    d = by[r"C:\d"]
    assert d["kind"] == "directory" and d["size"] is None and d["sha256"] is None and d["owner"] == "o"
    e = by[r"C:\e.txt"]
    assert e["size"] == 0 and e["modified"] is None and e["matched"] is False, "zero bytes kept, bad times dropped"
    assert by[r"C:\f.exe"]["state"] == "could_not_check" and by[r"C:\f.exe"]["reason"] == "not answered by the agent"
    assert fc.normalize_files({}, paths[:1])[0]["state"] == "could_not_check"


def test_summary_counts_unanswered_servers_for_every_path():
    paths = ["P1", "P2"]
    targets = [
        {"state": "answered", "files": [{"path": "P1", "state": "found", "matched": True},
                                        {"path": "P2", "state": "not_found"}]},
        {"state": "unavailable", "files": []},
        {"state": "could_not_check", "files": []},
        {"state": "pending", "files": []},
    ]
    s = fc.summarize(targets, paths)
    assert s["servers"] == {"pending": 1, "answered": 1, "could_not_check": 1, "unavailable": 1}
    assert s["paths"][0] == {"path": "P1", "pending": 1, "found": 1, "not_found": 0, "could_not_check": 1,
                             "unavailable": 1, "matched": 1}


def test_v1_agents_get_exact_paths_only(pg_db, as_agent):
    db = pg_db
    v1, v1_aid = _server(db, "fc-v1")
    v2, v2_aid = _server(db, "fc-v2", caps=(fc.CAPABILITY, fc.CAPABILITY_V2))
    pat_only, _ = _server(db, "fc-v1-pat")
    exact, pat = r"C:\Windows\cmd.exe", r"C:\inetpub\*.aspx"
    with api_client(db, role="admin", username="fc-v2", persist_user=True) as c:
        r = c.post("/api/v1/agent-fleet/file-checks", json={
            "server_ids": [v1, v2], "paths": [exact, pat], "registry": [r"HKLM\SOFTWARE\Evil"]})
        assert r.status_code == 200, r.text
        cid = r.json()["id"]
        p1 = json.loads(db.scalar("SELECT params::text FROM agent_commands WHERE id = $1::uuid", _command(db, v1, cid)))
        p2 = json.loads(db.scalar("SELECT params::text FROM agent_commands WHERE id = $1::uuid", _command(db, v2, cid)))
        assert p1["paths"] == [exact] and "registry" not in p1
        assert p2["paths"] == [exact, pat] and p2["registry"] == [{"key": r"HKLM\SOFTWARE\Evil"}]
        _answer(c, v1_aid, _command(db, v1, cid), {"success": True, "output": {"files": [_found(exact)]}})
        _answer(c, v2_aid, _command(db, v2, cid), {"success": True, "output": {
            "files": [_found(exact), dict(_found(r"C:\inetpub\s.aspx"), pattern=pat)],
            "registry": [{"key": r"HKLM\SOFTWARE\Evil", "state": "not_found", "checked_at": T}]}})
        got = c.get(f"/api/v1/agent-fleet/file-checks/{cid}").json()
        assert db.scalar("SELECT count(*) FROM agent_commands WHERE params ? 'registry' OR params ? 'paths'") == 0
        only = c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": [pat_only], "paths": [pat]}).json()
        t = c.get(f"/api/v1/agent-fleet/file-checks/{only['id']}").json()["targets"][0]
        assert (t["state"], t["reason"]) == ("unavailable", fc.OLD_AGENT_REASON), "nothing to ask an old agent"
    by = {t["server_id"]: t for t in got["targets"]}
    assert [f["state"] for f in by[v1]["files"]] == ["found", "unavailable"]
    assert by[v1]["registry"][0]["state"] == "unavailable"
    assert by[v2]["files"][1]["matches"][0]["path"] == r"C:\inetpub\s.aspx"
    assert got["summary"]["registry"][0]["not_found"] == 1 and got["summary"]["registry"][0]["unavailable"] == 1


def test_sweeper_is_scheduled():
    main = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "file_check_sweeper_loop()" in main and '"file_check_sweeper"' in main


# ── Disposable PostgreSQL ───────────────────────────────────────────

def _server(db, name, *, platform="windows", caps=(fc.CAPABILITY,), agent=True, tags=()):
    sid = str(db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode, tags) "
                        "VALUES ($1, $1, '192.0.2.20', 'agent', $2::jsonb) RETURNING id", name, list(tags)))
    if not agent:
        return sid, None
    aid = str(db.scalar(
        "INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
        "api_key_hash, last_heartbeat_at, capabilities) "
        "VALUES ($1, $2, $1, $3, '1.17.0', 'online', now(), repeat('a', 64), now(), $4::jsonb) RETURNING id",
        f"uid-{name}", sid, platform, list(caps)))
    return sid, aid


@pytest.fixture
def as_agent(monkeypatch):
    from sqlalchemy import text
    from app.api.v1 import agents

    async def _auth(agent_id, token, db):
        return dict((await db.execute(text("SELECT * FROM agents WHERE id = :id"), {"id": agent_id})).mappings().first())

    monkeypatch.setattr(agents, "_authenticate", _auth)
    monkeypatch.setattr(agents, "_client_ip", lambda request: "192.0.2.99")


def _answer(c, aid, command_id, body):
    r = c.post(f"/api/v1/agents/commands/{command_id}/result", json=body,
               headers={"X-Agent-Id": aid, "Authorization": "Bearer t"})
    assert r.status_code == 200, r.text


def _command(db, sid, check_id):
    return str(db.scalar("SELECT command_id FROM file_check_targets WHERE check_id = $1 AND server_id = $2", check_id, sid))


def _found(path, **extra):
    return {"path": path, "state": "found", "kind": "file", "size": 10, "sha256": SHA256, "checked_at": T, **extra}


def test_admin_only_audited_answered_and_stored_once(pg_db, as_agent):
    db = pg_db
    win, win_aid = _server(db, "fc-win")
    lin, _ = _server(db, "fc-lin", platform="linux", caps=())
    old, _ = _server(db, "fc-old", caps=("process_exec_v1",))
    bare, _ = _server(db, "fc-bare", agent=False)
    paths = [r"C:\inetpub\x.aspx", r"C:\Windows\cmd.exe"]
    body = {"server_ids": [win, lin, old, bare], "paths": paths, "match_hashes": [MD5], "reason": "IOC sweep"}
    with api_client(db, role="exec-manager", permissions=["servers.view", "servers.manage"], username="fc-manager") as c:
        assert c.post("/api/v1/agent-fleet/file-checks", json=body).status_code == 403
        assert c.get("/api/v1/agent-fleet/file-checks").status_code == 403
    with api_client(db, role="admin", username="fc-admin", persist_user=True) as c:
        assert c.post("/api/v1/agent-fleet/file-checks", json=dict(body, paths=["*.aspx"])).status_code == 422
        r = c.post("/api/v1/agent-fleet/file-checks", json=body)
        assert r.status_code == 200, r.text
        check_id = r.json()["id"]
        cmd = _command(db, win, check_id)
        params = json.loads(db.scalar("SELECT params::text FROM agent_commands WHERE id = $1::uuid", cmd))
        assert params["paths"] == paths and params["hashes"] == ["md5"], "an MD5 indicator asks for MD5"
        assert db.scalar("SELECT count(*) FROM agent_commands WHERE command = 'file_check'") == 1, \
            "only the capable agent is asked"
        history = c.get(f"/api/v1/servers/{win}/commands").json()["items"]
        assert history[0]["params"] == {"file_check_id": check_id}, "the command history never shows paths"
        _answer(c, win_aid, cmd, {"success": True, "output": {"files": [
            {"path": paths[0], "state": "not_found", "checked_at": T},
            _found(paths[1], md5=MD5, signature="signed_catalog", owner="NT SERVICE\\TrustedInstaller")]}})
        got = c.get(f"/api/v1/agent-fleet/file-checks/{check_id}").json()
    states = {t["server_id"]: (t["state"], t["reason"]) for t in got["targets"]}
    assert states == {win: ("answered", None), lin: ("unavailable", "not a Windows agent"),
                      old: ("unavailable", "the agent is older than 1.17.0"), bare: ("unavailable", "no agent")}
    assert got["summary"]["paths"][0] == {"path": paths[0], "pending": 0, "found": 0, "not_found": 1,
                                          "could_not_check": 0, "unavailable": 3, "matched": 0}
    assert got["summary"]["paths"][1]["matched"] == 1
    # Stored once: the result table keeps a marker, the closed command no paths.
    assert json.loads(db.scalar("SELECT output::text FROM agent_command_results WHERE command_id = $1::uuid", cmd)) \
        == fc.RESULT_MARKER
    assert json.loads(db.scalar("SELECT params::text FROM agent_commands WHERE id = $1::uuid", cmd)) \
        == {"file_check_id": check_id}
    audit = db.scalar("SELECT metadata::text FROM audit_logs WHERE action = 'file_check.started'")
    assert "IOC sweep" in audit and paths[0].replace("\\", "\\\\") in audit and "TrustedInstaller" not in audit


def test_tag_and_group_selection_and_scope(pg_db):
    db = pg_db
    web1, _ = _server(db, "fc-web1", tags=["IIS", "dmz"])
    web2, _ = _server(db, "fc-web2", tags=["iis"])
    grp, _ = _server(db, "fc-grp")
    sub, _ = _server(db, "fc-sub")
    _server(db, "fc-other", tags=["db"])
    noagent, _ = _server(db, "fc-noagent", tags=["iis"], agent=False)
    parent = str(db.scalar("INSERT INTO device_groups (name) VALUES ('fc-parent') RETURNING id"))
    child = str(db.scalar("INSERT INTO device_groups (name, parent_id) VALUES ('fc-child', $1) RETURNING id", parent))
    db.execute("INSERT INTO device_group_members (group_id, asset_kind, asset_id, source) VALUES "
               "($1, 'server', $2, 'static'), ($3, 'server', $4, 'static')", parent, grp, child, sub)
    with api_client(db, role="admin", username="fc-sel", persist_user=True) as c:
        r = c.post("/api/v1/agent-fleet/file-checks", json={"tags": ["iis"], "group_ids": [parent], "paths": [r"C:\x.exe"]})
        assert r.status_code == 200, r.text
        got = c.get(f"/api/v1/agent-fleet/file-checks/{r.json()['id']}").json()
        assert {t["server_name"] for t in got["targets"]} == {"fc-web1", "fc-web2", "fc-grp", "fc-sub", "fc-noagent"}, \
            "tags ignore case, groups include subgroups"
        assert {t["server_id"]: (t["state"], t["reason"]) for t in got["targets"]}[noagent] == ("unavailable", "no agent"), \
            "a tagged server without an agent is counted as unavailable, never dropped"
        assert got["selection"]["tags"] == ["iis"]
        assert c.post("/api/v1/agent-fleet/file-checks", json={"tags": ["nothing"], "paths": [r"C:\x.exe"]}).status_code == 422
        assert c.post("/api/v1/agent-fleet/file-checks", json={"paths": [r"C:\x.exe"]}).status_code == 422


def test_expired_failed_and_busy_states_and_the_running_limit(pg_db, as_agent):
    db = pg_db
    a, a_aid = _server(db, "fc-a")
    b, b_aid = _server(db, "fc-b")
    d, d_aid = _server(db, "fc-d")
    with api_client(db, role="admin", username="fc-admin2", persist_user=True) as c:
        ids = []
        for _ in range(fc.MAX_RUNNING):
            r = c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": [a, b, d], "paths": [r"C:\x.exe"]})
            assert r.status_code == 200, r.text
            ids.append(r.json()["id"])
        r = c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": [a], "paths": [r"C:\x.exe"]})
        assert r.status_code == 422 and "already running" in r.text
        _answer(c, a_aid, _command(db, a, ids[0]), {"success": False, "error_message": "command expired before execution"})
        _answer(c, d_aid, _command(db, d, ids[0]), {"success": True, "output": {"files": [
            {"path": r"C:\x.exe", "state": "could_not_check", "reason": "limit: another file check is running on this server"}]}})
        db.execute("UPDATE file_checks SET expires_at = now() - interval '1 minute' WHERE id = $1", ids[0])
        asyncio.run(_sweep(db))
        got = c.get(f"/api/v1/agent-fleet/file-checks/{ids[0]}").json()
        states = {t["server_id"]: (t["state"], t["reason"]) for t in got["targets"]}
        assert states[a] == ("unavailable", "command expired before execution")
        assert states[b][0] == "unavailable" and "expired" in states[b][1]
        assert states[d][0] == "answered"
        p = got["summary"]["paths"][0]
        assert (p["not_found"], p["unavailable"], p["could_not_check"]) == (0, 2, 1)
        # One finished: a new check may start.
        assert c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": [a], "paths": [r"C:\x.exe"]}).status_code == 200
        # A late answer after expiry changes nothing, and stores nothing raw.
        late = _command(db, b, ids[0])
        _answer(c, b_aid, late, {"success": True, "output": {"files": [{"path": r"C:\x.exe", "state": "not_found"}]}})
        assert c.get(f"/api/v1/agent-fleet/file-checks/{ids[0]}").json()["summary"]["paths"][0]["not_found"] == 0
        assert json.loads(db.scalar("SELECT output::text FROM agent_command_results WHERE command_id = $1::uuid", late)) \
            == fc.RESULT_MARKER
    # The sweeper also drops paths from commands closed by expiry.
    db.execute("UPDATE agent_commands SET status = 'expired' WHERE command = 'file_check' AND status IN ('queued', 'sent')")
    asyncio.run(_sweep(db))
    assert db.scalar("SELECT count(*) FROM agent_commands WHERE command = 'file_check' AND params ? 'paths' "
                     "AND status NOT IN ('queued', 'sent')") == 0


async def _sweep(db, *, do_purge=False, now=None):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(db.url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            return await fc.sweep(session, do_purge=do_purge, now=now)
    finally:
        await engine.dispose()


def test_retention_purge_covers_checks_commands_and_results(pg_db, as_agent):
    db = pg_db
    a, a_aid = _server(db, "fc-ret")
    with api_client(db, role="admin", username="fc-ret", persist_user=True) as c:
        old_id = c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": [a], "paths": [r"C:\x.exe"]}).json()["id"]
        old_cmd = _command(db, a, old_id)
        _answer(c, a_aid, old_cmd, {"success": True, "output": {"files": [_found(r"C:\x.exe")]}})
        new_id = c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": [a], "paths": [r"C:\y.exe"]}).json()["id"]
    db.execute("UPDATE file_checks SET created_at = now() - interval '6 days' WHERE id = $1", old_id)
    db.execute("UPDATE agent_commands SET created_at = now() - interval '6 days' WHERE id = $1::uuid", old_cmd)
    db.execute("INSERT INTO system_settings (key, value) VALUES ('storage.retention', $1::jsonb) "
               "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
               {"categories": {"process_executions": 5}})
    done = asyncio.run(_sweep(db, do_purge=True))
    assert done["checks"] == 1 and done["commands"] == 1
    assert db.scalar("SELECT count(*) FROM file_checks WHERE id = $1", old_id) == 0
    assert db.scalar("SELECT count(*) FROM agent_commands WHERE id = $1::uuid", old_cmd) == 0
    assert db.scalar("SELECT count(*) FROM agent_command_results WHERE command_id = $1::uuid", old_cmd) == 0
    assert db.scalar("SELECT count(*) FROM file_checks WHERE id = $1", new_id) == 1, "newer checks stay"
    db.execute("UPDATE system_settings SET value = '{}'::jsonb WHERE key = 'storage.retention'")
    db.execute("UPDATE file_checks SET created_at = now() - interval '13 days' WHERE id = $1", new_id)
    assert asyncio.run(_sweep(db, do_purge=True))["checks"] == 0, "the default is 14 days"


def test_simulated_assessment_over_120_servers(pg_db, as_agent):
    """Acceptance test 13 (simulated agents): every server and path ends in a
    state, limits hold, a server that did not answer is never not_found."""
    db = pg_db
    servers = [_server(db, f"fc-sim-{i:03d}", tags=["web"]) for i in range(110)]
    servers += [_server(db, f"fc-sim-old-{i}", caps=(), tags=["web"]) for i in range(10)]
    paths = [r"C:\inetpub\wwwroot\shell.aspx", r"C:\Windows\Temp\x.exe"]
    with api_client(db, role="admin", username="fc-sim", persist_user=True) as c:
        too_many = [f"00000000-0000-0000-0000-{i:012d}" for i in range(501)]
        assert c.post("/api/v1/agent-fleet/file-checks", json={"server_ids": too_many, "paths": paths}).status_code == 422
        r = c.post("/api/v1/agent-fleet/file-checks", json={"tags": ["web"], "paths": paths, "match_hashes": [SHA256]})
        assert r.status_code == 200 and r.json()["servers"] == 120, r.text
        check_id = r.json()["id"]
        for i, (sid, aid) in enumerate(servers[:110]):
            if i < 60:      # answered: one host holds the web shell
                first = _found(paths[0]) if i == 7 else {"path": paths[0], "state": "not_found", "checked_at": T}
                _answer(c, aid, _command(db, sid, check_id), {"success": True, "output": {"files": [
                    first, {"path": paths[1], "state": "could_not_check", "reason": "access denied", "checked_at": T}]}})
            elif i < 70:    # the agent could not run it
                _answer(c, aid, _command(db, sid, check_id), {"success": False, "error_message": "bad params"})
            elif i < 80:    # the agent saw it only after it expired
                _answer(c, aid, _command(db, sid, check_id), {"success": False, "error_message": "command expired before execution"})
            # the other 30 never answer (offline, disconnected)
        db.execute("UPDATE file_checks SET expires_at = now() - interval '1 second' WHERE id = $1", check_id)
        asyncio.run(_sweep(db))
        got = c.get(f"/api/v1/agent-fleet/file-checks/{check_id}").json()
    assert len(got["targets"]) == 120
    assert got["summary"]["servers"] == {"pending": 0, "answered": 60, "could_not_check": 10, "unavailable": 50}
    shell = got["summary"]["paths"][0]
    assert shell == {"path": paths[0], "pending": 0, "found": 1, "not_found": 59, "could_not_check": 10,
                     "unavailable": 50, "matched": 1}
    assert sum(v for k, v in shell.items() if k not in ("path", "matched")) == 120
    assert got["summary"]["paths"][1]["could_not_check"] == 70


# ── Codex lab cases (2026-12-12, lab-wip2b1/server/tests/test_lab_assess.py) ─

LAB_PATH = r"C:\Lab\flag.txt"
BASE = "/api/v1/agent-fleet/file-checks"


def test_lab_128_server_overlap(pg_db, as_agent):
    """Tag + overlapping explicit servers: 120 capable, 5 older agents, 3
    without an agent; a late answer after the sweep changes nothing."""
    db = pg_db
    fleet = [_server(db, f"local-only-{i}", tags=["lab"], agent=i < 125, caps=(fc.CAPABILITY,) if i < 120 else ())
             for i in range(128)]
    with api_client(db, role="admin", username="lab-only", persist_user=True) as c:
        q = c.post(BASE, json={"tags": ["lab"], "server_ids": [s[0] for s in fleet[:10] + fleet[-3:]],
                               "paths": [LAB_PATH], "match_hashes": [SHA256]})
        assert q.status_code == 200 and q.json()["servers"] == 128
        x = q.json()["id"]
        assert db.scalar("SELECT count(distinct command_id) FROM file_check_targets WHERE check_id = $1", x) == 120
        for i, (sid, aid) in enumerate(fleet[:96]):
            datum = _found(LAB_PATH, size=0) if i < 8 else {
                "path": LAB_PATH, "state": "not_found" if i < 72 else "could_not_check", "checked_at": T}
            _answer(c, aid, _command(db, sid, x), {"success": True, "output": {"files": [datum]}})
        db.execute("UPDATE file_checks SET expires_at = now() - interval '1 second' WHERE id = $1", x)
        asyncio.run(_sweep(db))
        result = c.get(f"{BASE}/{x}").json()
        assert len(result["targets"]) == 128
        counts = result["summary"]["paths"][0]
        assert [counts[k] for k in ("found", "not_found", "could_not_check", "unavailable", "matched", "pending")] == \
            [8, 64, 24, 32, 8, 0], counts
        sid, aid = fleet[100]
        _answer(c, aid, _command(db, sid, x), {"success": True, "output": {"files": [
            {"path": LAB_PATH, "state": "not_found", "checked_at": T}]}})
        assert c.get(f"{BASE}/{x}").json()["summary"] == result["summary"]


def test_lab_answer_after_expiry_before_the_sweep_is_unavailable(pg_db, as_agent):
    db = pg_db
    sid, aid = _server(db, "expiry-lab")
    with api_client(db, role="admin", username="lab-expiry", persist_user=True) as c:
        x = c.post(BASE, json={"server_ids": [sid], "paths": [LAB_PATH]}).json()["id"]
        cmd = _command(db, sid, x)
        db.execute("UPDATE file_checks SET expires_at = now() - interval '1 second' WHERE id = $1", x)
        db.execute("UPDATE agent_commands SET expires_at = now() - interval '1 second' WHERE id = $1", cmd)
        _answer(c, aid, cmd, {"success": True, "output": {"files": [
            {"path": LAB_PATH, "state": "not_found", "checked_at": T}]}})
        got = c.get(f"{BASE}/{x}").json()
        assert got["targets"][0]["reason"] == fc.EXPIRED_REASON, "decided when the answer arrived, not by the sweep"
        asyncio.run(_sweep(db))
        counts = c.get(f"{BASE}/{x}").json()["summary"]["paths"][0]
        assert counts["unavailable"] == 1 and counts["not_found"] == 0, counts
