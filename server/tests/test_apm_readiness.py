"""Regression cases from the 1.25.67 APM verification."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1 import apm, apm_agents as agents, apm_applications as apps, apm_jvm
from app.api.v1 import apm_services as services
from pg_fixture import pg_cluster, pg_db  # noqa: F401
from inventory_fleet import api_client
from test_apm_application_trust import API, registry


def test_warning_isolation():
    good = dict(enabled=True, agent_status="online", fresh=True, hostname="web",
                gateway_healthy=True, spans_forwarded_1m=3, receiving_apps=1)
    assert apm._forwarder_issues([good]) == []
    for change, expected in [
        (dict(failed=3), "Application instrumentation failure"),
        (dict(export_errors_1m=1), "Telemetry export failure"),
        (dict(gateway_healthy=False), "Gateway unhealthy"),
        (dict(receiving_apps=0), "No verified incoming application transactions"),
        (dict(fresh=False, gateway_healthy=None, failed=2), "Agent heartbeat stale"),
    ]:
        warnings = apm._forwarder_issues([{**good, **change}])
        assert len(warnings) == 1 and warnings[0].startswith(expected)
    assert not apm._forwarder_issues([{**good, "failed":3, "agent_status":"disabled"}])


def worker(pid, **kw):
    return dict(agent_id="a", server_id="s", configured_service_name="orders",
                configured_environment="staging", pid=pid, mapping="manual",
                apm_credential_bound=True, gateway_healthy=True, apm_enabled=True,
                discovery_fresh=True, heartbeat_fresh=True, **kw)


def test_attribution_requires_an_unambiguous_process():
    a, b = worker(123), worker(456)
    base = ("a","s","orders","staging",datetime.now(timezone.utc),1,20,1)
    agents._attribute([a,b], [(*base,0)], True)
    assert all(p["telemetry_status"] == "shared" and not p["traces_15m"] and not p["last_trace_at"]
               for p in (a,b))
    agents._attribute([a,b], [(*base,123)], True)
    assert a["traces_15m"] == 1 and a["readiness"] == "Ready"
    assert b["traces_15m"] == 0 and b["readiness"] == "Waiting for first trace" and b["diagnosis"]
    agents._attribute([a,b], [(*base,123), (*base,456)], True)
    assert all(p["readiness"] == "Ready" for p in (a,b))
    agents._attribute([a, worker(123)], [(*base,123)], True)
    assert a["readiness"] == "Shared service telemetry"
    agents._attribute([a], [(*base[:3],"prod",*base[4:],123)], True)
    assert not a["spans_15m"]
    agents._attribute([a], [], False)
    assert a["readiness"] == "Storage unknown"
    assert not agents.InstrumentationRequest(enabled=True, environment="dev").restart


@pytest.mark.asyncio
async def test_registry_preserves_real_transaction_time_and_expires(pg_db, monkeypatch):
    ids = registry(pg_db)
    fixed = datetime.now(timezone.utc).replace(microsecond=120000)
    metrics = [dict(name="orders",env=env,health="healthy",rps=1,error_rate=0,p95_ms=15,apdex=1)
               for env in ("prod","staging")]
    event = fixed - timedelta(minutes=8)
    def query(sql, parameters):
        assert "max(timestamp)" in sql and "GROUP BY service_name, env" in sql
        assert "span_kind_str IN ('SERVER', 'CONSUMER')" in sql
        return SimpleNamespace(result_rows=[("orders","staging",int(event.timestamp()*1e6))])
    monkeypatch.setattr(services,"_query_services",lambda *args:metrics)
    monkeypatch.setattr(services,"_ch",lambda:SimpleNamespace(query=query))
    engine = create_async_engine(pg_db.url)
    try:
        async with AsyncSession(engine) as db:
            for lag in (0, 60):
                rows = services._registry_rows(int(fixed.timestamp()+lag)*1000)
                assert len(rows)==1
                await services._refresh_registry(db, rows)
                await db.commit()
                seen, refresh = pg_db.query("SELECT last_seen_at,registry_refreshed_at FROM apm_services WHERE id=$1",
                                             ids["staging"])[0]
                assert seen == event and refresh > seen
                assert pg_db.scalar("SELECT last_seen_at FROM apm_services WHERE id=$1", ids["prod"]) is None
            pg_db.execute("UPDATE apm_services SET last_seen_at=NOW()-INTERVAL '601 seconds' WHERE id=$1", ids["staging"])
            assert await services._refresh_registry(db, []) == 1
            await db.commit()
            assert pg_db.scalar("SELECT health FROM apm_services WHERE id=$1",ids["staging"]) == "no_data"
    finally:
        await engine.dispose()


def test_role_and_asset_boundaries(pg_db, monkeypatch):
    ids = registry(pg_db)
    pg_db.execute("""INSERT INTO apm_services(name,env_id,tags)
        SELECT 'VSTSAgent.team',id,'["staging"]' FROM apm_environments WHERE name='staging'""")
    pg_db.execute("UPDATE apm_services SET rum_application_id='browser' WHERE id=$1",ids["staging"])
    assets = {}
    for tag in ("staging","prod"):
        server = pg_db.scalar("INSERT INTO servers(display_name,tags) VALUES($1,$2) RETURNING id",tag,[tag])
        check = pg_db.scalar("""INSERT INTO service_checks(name,check_type,target_host,target_url,tags)
            VALUES($1,'http','example.test','https://example.test',$2) RETURNING id""",tag,[tag])
        pg_db.execute("INSERT INTO apm_application_servers VALUES($1,$2)",ids["staging"],server)
        pg_db.execute("INSERT INTO apm_application_checks VALUES($1,$2)",ids["staging"],check)
        assets[tag]=(server,check)
    def evidence(name,env,browser):
        assert (name,env,browser)==("orders","staging","browser")
        return {"rum":{"events":5}}
    monkeypatch.setattr(apps,"_evidence",evidence)
    monkeypatch.setattr(apm_jvm,"jvm_snapshot",AsyncMock(return_value=None))
    for extra in ([],["servers.view","service_checks.view"]):
        with api_client(pg_db,role="team_apm"+str(len(extra)),permissions=["apm.view",*extra],
                        role_scope_tags=("staging",)) as c:
            assert len(c.get(API+"applications").json()["applications"])==1
            assert len(c.get(API+"applications?include_supporting=true").json()["applications"])==2
            assert c.get(API+"applications/"+str(ids["prod"])).status_code==404
            assert c.get(API+"rum/overview").status_code==403
            app=c.get(API+"applications/"+str(ids["staging"])).json()
            assert app["rum"]["events"]==5
            for k in ("servers","checks"):
                assert [item["name"] for item in app[k]]==(["staging"] if extra else [])
            if extra:
                for tag,(server,check) in assets.items():
                    for path in ("servers/"+str(server),"service-checks/"+str(check)):
                        assert c.get("/api/v1/"+path).status_code==(200 if tag=="staging" else 404)
