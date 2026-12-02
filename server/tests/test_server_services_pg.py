"""Server services: the Inventory > Services catalog, the rule editor's service picker, and "Service stopped"
rules that name several services (one incident per server and service).

The real catalog and host evaluator against a disposable PostgreSQL; notifications are captured.
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException

from app.services import host_alert_service as has
from app.services import host_depth_metrics as hdm
from app.services import server_service_catalog as ssc

from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)
from test_host_alert_rules_depth import CHANNEL, History, T0, incidents, run, session  # noqa: F401


@pytest.fixture
def world(pg_db, monkeypatch):
    pg_db.execute("DELETE FROM alerts; DELETE FROM alert_rules; DELETE FROM server_service_inventory;"
                  " DELETE FROM servers")
    server = str(pg_db.scalar(
        "INSERT INTO servers (display_name, hostname, collection_mode, status, os_type, tags)"
        " VALUES ('sql-01', 'sql-01', 'agent', 'healthy', 'windows', '[\"dba\"]'::jsonb) RETURNING id"))
    sent: list[dict] = []

    async def dispatch(db, channel_ids, ctx):
        sent.append(ctx)
        return len(channel_ids)

    monkeypatch.setattr(has, "fetch_host_history", History().fetch)
    monkeypatch.setattr(has, "dispatch_to_channels", dispatch)
    ssc.clear_cache()
    yield NS(db=pg_db, server=server, sent=sent)
    ssc.clear_cache()


def add_server(w, name, os_type="linux", tags=("web",)):
    return str(w.db.scalar(
        "INSERT INTO servers (display_name, hostname, collection_mode, status, os_type, tags)"
        " VALUES ($1, $1, 'agent', 'healthy', $2, $3::jsonb) RETURNING id", name, os_type, list(tags)))


def services(w, sid, rows, at="now()"):
    """Replace one server's snapshot: rows of (name, display, start_mode, state), all stamped ``at``."""
    w.db.execute("DELETE FROM server_service_inventory WHERE server_id = $1", sid)
    for name, display, mode, state in rows:
        w.db.execute("INSERT INTO server_service_inventory (server_id, service_name, display_name, start_mode, state,"
                     f" updated_at) VALUES ($1, $2, $3, $4, $5, {at})", sid, name, display, mode, state)


def add_rule(w, target, *, recovery_alert=True):
    return str(w.db.scalar(
        "INSERT INTO alert_rules (name, metric, operator, threshold, severity, min_duration, recovery_alert,"
        " notify_channels, cooldown, target, subject_type)"
        " VALUES ('SQL services', 'host_service_down', 'gt', 0, 'critical', 0, $1, $2::jsonb, 0, $3, 'server')"
        " RETURNING id", recovery_alert, [CHANNEL], target))


def open_rows(w):
    return [(m["dedupe"], m.get("service")) for _, s, m in incidents(w) if s == "active"]


# ── Catalog ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_catalog_groups_servers_classifies_and_counts_states(world):
    w = world
    web = add_server(w, "web-01")
    services(w, w.server, [("MSSQLSERVER", "SQL Server (MSSQLSERVER)", "Auto", "Stopped"),
                           ("Spooler", "Print Spooler", "Auto", "Running"),
                           ("Schedule", "Task Scheduler", "Auto", "Running"),
                           ("CDPUserSvc", "Connected Devices Platform User Service", "Auto", "Stopped"),
                           ("CDPUserSvc_4f3a1", "Connected Devices Platform User Service_4f3a1", "Auto", "Running")])
    services(w, web, [("nginx", "A high performance web server", "enabled", "running"),
                      ("mssqlserver", None, "manual", "running")])
    async with session(w.db) as s:
        out = await ssc.catalog(s, scope=None, sort="name", order="asc")
    rows = {r["key"]: r for r in out["items"]}
    # The operating system's own services are left out unless asked, and counted.
    assert set(rows) == {"mssqlserver", "nginx", "spooler"} and out["hidden_os"] == 2
    sql = rows["mssqlserver"]
    assert sql["name"] in ("MSSQLSERVER", "mssqlserver") and sql["category"] == "database"
    assert (sql["servers"], sql["running"], sql["stopped"], sql["auto_stopped"]) == (2, 1, 1, 1)
    assert sql["platforms"] == ["linux", "windows"]
    assert rows["nginx"]["category"] == "web-server" and rows["spooler"]["category"] == "file-print"
    assert out["servers_reporting"] == 2
    facet = {c["key"]: c["count"] for c in out["categories"]}
    assert facet["os-component"] == 2 and facet["database"] == 1
    async with session(w.db) as s:
        everything = await ssc.catalog(s, scope=None, include_os=True, sort="name", order="asc")
    family = next(r for r in everything["items"] if r["key"] == "cdpusersvc")
    # The per-user family is one row; the stopped template row does not make it a stopped automatic service.
    assert family["per_user"] and family["auto_stopped"] == 0 and family["running"] == 1


@pytest.mark.asyncio
async def test_catalog_reads_only_the_newest_snapshot_and_filters(world):
    w = world
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Running")])
    # A row the agent stopped reporting (older than the server's newest snapshot).
    w.db.execute("INSERT INTO server_service_inventory (server_id, service_name, state, updated_at)"
                 " VALUES ($1, 'OldApp', 'Stopped', now() - interval '2 hours')", w.server)
    async with session(w.db) as s:
        out = await ssc.catalog(s, scope=None)
        assert [r["key"] for r in out["items"]] == ["mssqlserver"]
        ssc.clear_cache()
        assert (await ssc.catalog(s, scope=None, state="stopped"))["total"] == 0
        assert (await ssc.catalog(s, scope=None, q="sql"))["total"] == 1
        assert (await ssc.catalog(s, scope=None, category=["web-server"]))["total"] == 0
        assert (await ssc.catalog(s, scope=None, platform="linux"))["total"] == 0
        with pytest.raises(Exception):
            await ssc.catalog(s, scope=None, category=["nope"])


@pytest.mark.asyncio
async def test_scope_hides_other_servers_everywhere(world):
    w = world
    web = add_server(w, "web-01", tags=("web",))
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Running")])
    services(w, web, [("nginx", None, "enabled", "running")])
    async with session(w.db) as s:
        out = await ssc.catalog(s, scope=["web"])
        assert [r["key"] for r in out["items"]] == ["nginx"] and out["scope"]["restricted"]
        assert await ssc.servers_of(s, "MSSQLSERVER", scope=["web"]) is None
        picked = await ssc.picker(s, scope=["web"], q="sql")
        assert picked["items"] == []
        only = await ssc.picker(s, scope=None, server_id=web)
        assert [i["name"] for i in only["items"]] == ["nginx"]


@pytest.mark.asyncio
async def test_servers_of_lists_each_server_and_state(world):
    w = world
    web = add_server(w, "web-01", os_type="windows")
    services(w, w.server, [("MSSQLSERVER", "SQL Server", "Auto", "Stopped")])
    services(w, web, [("MSSQLServer", "SQL Server", "Manual", "Running")])
    async with session(w.db) as s:
        out = await ssc.servers_of(s, "mssqlserver", scope=None)
        assert out["total"] == 2 and out["category"] == "database"
        assert {(i["server_name"], i["state_class"]) for i in out["items"]} == {("sql-01", "stopped"), ("web-01", "running")}
        stopped = await ssc.servers_of(s, "MSSQLSERVER", scope=None, state="auto_stopped")
        assert [i["server_name"] for i in stopped["items"]] == ["sql-01"]


@pytest.mark.asyncio
async def test_picker_leaves_per_user_instances_out_and_ranks_exact_first(world):
    w = world
    services(w, w.server, [("SQLAgent$PROD", "SQL Server Agent (PROD)", "Auto", "Running"),
                           ("MSSQL$PROD", "SQL Server (PROD)", "Auto", "Running"),
                           ("CDPUserSvc_4f3a1", "Connected Devices Platform User Service_4f3a1", "Auto", "Running")])
    async with session(w.db) as s:
        out = await ssc.picker(s, scope=None, q="mssql$prod")
        assert out["items"][0]["name"] == "MSSQL$PROD"
        everything = await ssc.picker(s, scope=None)
        assert "CDPUserSvc" not in [i["name"] for i in everything["items"]]


@pytest.mark.asyncio
async def test_catalog_counts_the_rules_that_watch_a_service(world):
    w = world
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Running"), ("SQLSERVERAGENT", None, "Auto", "Running")])
    add_rule(w, "MSSQLSERVER, SQLSERVERAGENT")
    add_rule(w, "mssqlserver")
    async with session(w.db) as s:
        out = await ssc.catalog(s, scope=None)
    assert {r["key"]: r["rules"] for r in out["items"]} == {"mssqlserver": 2, "sqlserveragent": 1}
    assert out["totals"]["watched"] == 2


# ── "Service stopped" naming several services ───────────────────────────────

@pytest.mark.asyncio
async def test_linux_jobs_that_ended_or_were_skipped_are_not_stopped_automatic_services(world):
    """Linux agents 1.14.5+ report an enabled oneshot job that ended as "exited" and a unit whose start conditions
    were not met as "skipped": not running, but never an automatic service that stopped."""
    w = world
    web = add_server(w, "web-01")
    services(w, web, [("grub-common", "Record successful boot for GRUB", "auto", "exited"),
                      ("thermald", "Thermal Daemon Service", "auto", "skipped"),
                      ("nginx", "A high performance web server", "auto", "stopped")])
    async with session(w.db) as s:
        out = await ssc.catalog(s, scope=None, include_os=True, sort="name", order="asc")
    rows = {r["key"]: r for r in out["items"]}
    for key in ("grub-common", "thermald"):
        assert (rows[key]["running"], rows[key]["stopped"], rows[key]["auto_stopped"]) == (0, 0, 0), key
    assert rows["nginx"]["auto_stopped"] == 1


@pytest.mark.asyncio
async def test_a_rule_that_names_a_skipped_unit_still_fires(world):
    w = world
    rule = add_rule(w, "nginx, thermald")
    services(w, w.server, [("nginx", None, "auto", "running"), ("thermald", None, "auto", "skipped")])
    await run(w, T0)
    assert open_rows(w) == [(f"rule:{rule}:service:thermald", "thermald")]


@pytest.mark.asyncio
async def test_several_services_open_one_incident_each(world):
    w = world
    rule = add_rule(w, "MSSQLSERVER, SQLSERVERAGENT")
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Running"), ("SQLSERVERAGENT", None, "Auto", "Running")])
    await run(w, T0)
    assert incidents(w) == []
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Running"), ("SQLSERVERAGENT", None, "Auto", "Stopped")])
    await run(w, T0 + 60)
    assert open_rows(w) == [(f"rule:{rule}:service:SQLSERVERAGENT", "SQLSERVERAGENT")]
    assert "service SQLSERVERAGENT has stopped" in w.sent[0]["event_sentence"]
    # The other service stops too: its own incident, its own page.
    services(w, w.server, [("mssqlserver", None, "Auto", "Stopped"), ("SQLSERVERAGENT", None, "Auto", "Stopped")])
    await run(w, T0 + 120)
    assert sorted(d for d, _ in open_rows(w)) == [f"rule:{rule}:service:MSSQLSERVER",
                                                   f"rule:{rule}:service:SQLSERVERAGENT"]
    assert len(w.sent) == 2
    # The agent comes back: only its incident resolves, with a recovery notice.
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Stopped"), ("SQLSERVERAGENT", None, "Auto", "Running")])
    await run(w, T0 + 180)
    assert open_rows(w) == [(f"rule:{rule}:service:MSSQLSERVER", "MSSQLSERVER")]
    assert w.sent[-1]["is_recovery"] and "SQLSERVERAGENT" in w.sent[-1]["event_sentence"]


@pytest.mark.asyncio
async def test_one_service_rule_keeps_its_incident_when_a_second_service_is_added(world):
    w = world
    rule = add_rule(w, "MSSQLSERVER")
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Stopped"), ("SQLSERVERAGENT", None, "Auto", "Running")])
    await run(w, T0)
    assert open_rows(w) == [(f"rule:{rule}", None)] and len(w.sent) == 1
    w.db.execute("UPDATE alert_rules SET target = 'MSSQLSERVER, SQLSERVERAGENT' WHERE id = $1", rule)
    await run(w, T0 + 60)
    # Continued as the still-stopped service: no second page for the same outage.
    assert open_rows(w) == [(f"rule:{rule}:service:MSSQLSERVER", "MSSQLSERVER")] and len(w.sent) == 1
    # Back to one service: the per-service incident closes without a recovery notice.
    w.db.execute("UPDATE alert_rules SET target = 'SQLSERVERAGENT' WHERE id = $1", rule)
    await run(w, T0 + 120)
    assert open_rows(w) == [] and len(w.sent) == 1


@pytest.mark.asyncio
async def test_removing_a_service_closes_its_incident_quietly(world):
    w = world
    rule = add_rule(w, "MSSQLSERVER, SQLSERVERAGENT, SQLBrowser")
    services(w, w.server, [("MSSQLSERVER", None, "Auto", "Running"), ("SQLBrowser", None, "Auto", "Stopped")])
    await run(w, T0)
    assert open_rows(w) == [(f"rule:{rule}:service:SQLBrowser", "SQLBrowser")]
    w.db.execute("UPDATE alert_rules SET target = 'MSSQLSERVER, SQLSERVERAGENT' WHERE id = $1", rule)
    await run(w, T0 + 60)
    assert open_rows(w) == [] and len(w.sent) == 1
    [(_, _, meta)] = incidents(w)
    assert meta["resolved_by"] == "not_watched"


# ── API ──────────────────────────────────────────────────────────────────────

def test_service_targets_are_trimmed_and_deduplicated():
    assert hdm.service_targets(" MSSQLSERVER, sqlserveragent ,,MSSQLServer\nSQLBrowser ") == [
        "MSSQLSERVER", "sqlserveragent", "SQLBrowser"]
    assert hdm.service_targets(None) == [] and hdm.service_targets(" , ") == []


def test_api_stores_the_services_as_a_clean_list_and_refuses_too_many():
    from app.api.v1.host_alert_rules import _service_target
    assert _service_target("host_service_down", "a ,b,, A") == "a, b"
    assert _service_target("host_process_down", "nginx ") == "nginx "
    with pytest.raises(HTTPException) as e:
        _service_target("host_service_down", ", ".join(f"Service{i:03d}" for i in range(40)))
    assert e.value.status_code == 422 and "two rules" in e.value.detail
    with pytest.raises(HTTPException):
        _service_target("host_service_down", " , ")


def test_combined_rule_service_condition_names_one_service():
    from app.services import rule_conditions as rc
    with pytest.raises(rc.TreeError):
        rc.validate_tree({"logic": "OR", "items": [{"metric": "host_service_down", "target": "a, b"},
                                                   {"metric": "host_cpu_pct", "operator": ">", "threshold": 90}]},
                         "server")
