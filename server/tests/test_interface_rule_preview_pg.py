"""Interface rule targeting on a disposable PostgreSQL (docs/interface-alert-targets.md):
the discovered switchport mode filter (migrate-219) in the evaluator and the scope preview,
the preview's counts and monitoring gaps, and its visibility scope."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401

T0 = 1_800_000_000.0
MANAGER = ["alerts.view", "alerts.manage", "devices.view", "devices.manage", "servers.view"]


@contextlib.asynccontextmanager
async def session(db):
    engine = create_async_engine(db.url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            yield s
    finally:
        await engine.dispose()


def add_device(db, name, ip, *, group=None, status="up", tags="[]"):
    return str(db.scalar(
        "INSERT INTO devices (hostname, ip_address, status, snmp_enabled, snmp_poll_interval, group_id, tags)"
        " VALUES ($1, $2::inet, $3, TRUE, 60, $4, $5::jsonb) RETURNING id", name, ip, status, group, tags))


def add_port(db, did, idx, *, mode=None, seen_ago=60, admin="up", ever_up=True):
    db.execute(
        "INSERT INTO device_interfaces (device_id, if_index, if_name, admin_status, oper_status, monitored,"
        " last_seen, last_up_at) VALUES ($1, $2, $3, $4, 'up', true, now() - make_interval(secs => $5),"
        " CASE WHEN $6 THEN now() END)", did, idx, f"Gi1/0/{idx}", admin, seen_ago, ever_up)
    if mode is not None:
        db.execute("INSERT INTO udt_port_state (device_id, if_index, port_mode, port_mode_source)"
                   " VALUES ($1, $2, $3, 'qbridge')", did, idx, mode)


def manager(db, **kw):
    kw.setdefault("permissions", MANAGER)
    return api_client(db, role=kw.pop("role", "rule-manager"), persist_user=True,
                      username=kw.pop("username", "noc-lead"), **kw)


@pytest.fixture
def world(pg_db):
    db = pg_db
    db.execute("DELETE FROM alerts; DELETE FROM alert_rules; DELETE FROM udt_port_state; "
               "DELETE FROM device_interfaces; DELETE FROM device_snmp_poll_state; DELETE FROM devices")
    group = str(db.scalar("INSERT INTO device_groups (name) VALUES ('Core') RETURNING id"))
    core = add_device(db, "core-1", "192.0.2.10", group=group)
    for idx, mode in ((1, "trunk"), (2, "trunk"), (3, "access"), (4, None)):
        add_port(db, core, idx, mode=mode)
    # A WAF peer that answers ping but whose interface data stopped an hour ago.
    waf = add_device(db, "waf-a", "192.0.2.20", group=group)
    add_port(db, waf, 1, mode="trunk", seen_ago=3600)
    # A switch whose SNMP polls are failing.
    edge = add_device(db, "edge-1", "192.0.2.30", group=group)
    add_port(db, edge, 1, mode="access")
    db.execute("INSERT INTO device_snmp_poll_state (device_id, last_attempt_at, failing_since, consecutive_failures)"
               " VALUES ($1, now(), now() - interval '20 minutes', 9)", edge)
    outside = add_device(db, "other-site", "192.0.2.40", tags='["team-b"]')
    add_port(db, outside, 1, mode="trunk")
    return NS(db=db, group=group, core=core, waf=waf, edge=edge, outside=outside)


def preview(client, **body):
    body.setdefault("metrics", ["if_oper_status"])
    r = client.post("/api/v1/alert-rules/interface-preview", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_preview_counts_port_modes_and_gaps(world):
    db = world.db
    with manager(db) as c:
        everything = preview(c)
        assert (everything["devices"], everything["interfaces"]) == (4, 7)
        assert everything["port_modes"] == {"trunk": 4, "access": 2, "unknown": 1}

        trunks = preview(c, group_id=world.group, interface_scope={"port_mode": "trunk"})
        assert (trunks["devices"], trunks["interfaces"]) == (2, 3)
        assert trunks["filtered_by_port_mode"] == 3        # core 3 and 4, edge 1
        rows = {r["hostname"]: r for r in trunks["rows"]}
        assert set(rows) == {"core-1", "waf-a"}
        assert [g["code"] for g in rows["waf-a"]["gaps"]] == ["snmp_no_data"]
        assert rows["core-1"]["gaps"] == []
        assert rows["waf-a"]["data_since"]
        assert trunks["gap_devices"] == 1 and trunks["gap_interfaces"] == 1
        assert trunks["rows"][0]["hostname"] == "waf-a"     # gaps first

        # Unknown ports are never treated as access ports.
        not_access = preview(c, group_id=world.group, interface_scope={"port_mode": "not_access"})
        assert not_access["interfaces"] == 4
        failing = {r["hostname"]: [g["code"] for g in r["gaps"]]
                   for r in preview(c, group_id=world.group)["rows"]}
        assert failing["edge-1"] == ["snmp_failing"]

        # An explicitly chosen device that matches nothing is still listed, with the reason.
        explicit = preview(c, interface_scope={"device_ids": [world.edge], "port_mode": "trunk"})
        assert explicit["interfaces"] == 0 and explicit["devices"] == 0
        assert [g["code"] for g in explicit["rows"][0]["gaps"]] == ["snmp_failing", "no_match"]

        # Not an interface rule: nothing to preview.
        assert preview(c, metrics=["cpu"]) == {"applies": False}


def test_preview_flags_maintenance_and_down(world):
    db = world.db
    db.execute("UPDATE devices SET status = 'maintenance' WHERE id = $1", world.core)
    db.execute("UPDATE devices SET status = 'down' WHERE id = $1", world.waf)
    with manager(db) as c:
        rows = {r["hostname"]: [g["code"] for g in r["gaps"]] for r in preview(c, group_id=world.group)["rows"]}
    assert rows["core-1"] == ["maintenance"]
    assert rows["waf-a"] == ["down"]


def test_preview_respects_visibility_scope(world):
    db = world.db
    db.execute("UPDATE devices SET tags = '[\"team-a\"]'::jsonb WHERE id = $1", world.core)
    with manager(db, role="scoped-manager", role_scope_tags=("team-a",), username="scoped") as c:
        data = preview(c)
    assert [r["hostname"] for r in data["rows"]] == ["core-1"]
    assert data["interfaces"] == 4


@pytest.mark.asyncio
async def test_trunk_filter_in_the_evaluator(world, monkeypatch):
    from app.services import network_alert_service as worker, network_history

    db = world.db
    with manager(db) as c:
        saved = c.post("/api/v1/alert-rules", json={
            "name": "Trunk down", "metric": "if_oper_status", "operator": "==", "threshold": 2,
            "severity": "critical", "min_duration": 0, "group_id": world.group,
            "interface_scope": {"port_mode": "trunk"}})
        assert saved.status_code == 201, saved.text
        assert saved.json()["interface_scope"] == {"port_mode": "trunk"}
        rule = saved.json()["id"]
        listed = c.get(f"/api/v1/alert-rules/{rule}/impact").json()
        assert "trunk ports" in listed["scope"]["label"]
        assert c.post("/api/v1/alert-rules", json={
            "name": "Bad", "metric": "if_oper_status", "operator": "==", "threshold": 2, "severity": "critical",
            "interface_scope": {"port_mode": "hybrid"}}).status_code == 422

    def fetch_history(metrics, since, until):
        series = [(T0 + i * 60, 2.0) for i in range(5)]
        ports = db.query("SELECT device_id::text, if_index FROM device_interfaces")
        return {}, {(d, i): {"if_oper_status": series} for d, i in ports}

    monkeypatch.setattr(network_history, "fetch_history", fetch_history)

    async def no_dispatch(*a, **k):
        return 0
    monkeypatch.setattr(worker, "dispatch_to_channels", no_dispatch)
    async with session(db) as s:
        await worker.evaluate_network_rules(s, now=T0 + 245)
    hit = sorted((r[0], r[1]) for r in db.query(
        "SELECT device_id::text, metadata->>'if_index' FROM alerts WHERE rule_id = $1", rule))
    assert hit == sorted([(world.core, "1"), (world.core, "2"), (world.waf, "1")])


def test_port_mode_column_guard(world):
    from pg_fixture import PsqlError
    with pytest.raises(PsqlError):
        world.db.psql(f"UPDATE udt_port_state SET port_mode = 'hybrid' WHERE device_id = '{world.core}'")
