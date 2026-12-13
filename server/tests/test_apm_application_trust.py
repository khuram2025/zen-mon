"""Application trust boundaries, with disposable Postgres and a fake telemetry store."""
import json
import time
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1 import apm_agents as agents, apm_services as services, apm_applications as apps
from app.api.v1 import apm_jvm, apm, rum
from pg_fixture import pg_cluster, pg_db  # noqa: F401
from inventory_fleet import api_client

API = "/api/v1/apm/"


def registry(db):
    return dict(db.query("""
        INSERT INTO apm_services(name,env_id,tags)
        SELECT 'orders', id, jsonb_build_array(name) FROM apm_environments WHERE name IN ('prod','staging')
        RETURNING tags->>0,id
    """))


def runtime(db):
    server = db.scalar("INSERT INTO servers(display_name) VALUES('host') RETURNING id")
    agent = db.scalar("""INSERT INTO agents(server_id,agent_uid,hostname,status,last_heartbeat_at,apm_status)
        VALUES($1,'test','host','online',now(),'{"enabled": true, "gateway": {"healthy": true}}') RETURNING id""", server)
    process = db.scalar("""INSERT INTO apm_agent_processes(agent_id,server_id,process_key,runtime,service_name_guess,pid)
        VALUES($1,$2,'pool-test','java','java',1001) RETURNING id""", agent, server)
    return agent, server, process


def test_environment_tag_boundary_and_shared_views(pg_db, monkeypatch):
    ids = registry(pg_db)
    rows = [("orders", env, count, 0, 1, 2, 3, count, 0) for env, count in (("prod", 901), ("staging", 12))]

    def query(sql, parameters):
        assert "GROUP BY service_name, env" in sql
        return SimpleNamespace(result_rows=[r for r in rows if parameters.get("env", r[1]) == r[1]])

    monkeypatch.setattr(services, "_ch", lambda: SimpleNamespace(query=query))
    monkeypatch.setattr(apps, "_evidence", lambda name, env, browser: {"transactions": []})
    monkeypatch.setattr(apm_jvm, "jvm_snapshot", AsyncMock(return_value=None))
    with api_client(pg_db, role="scoped_apm", permissions=["apm.view"], role_scope_tags=("staging",)) as c:
        data = c.get(API+"services").json()
        assert data["facets"]["env"] == {"staging": 1}
        assert [r["request_count"] for r in data["services"]] == [12]
        assert c.get(API+"services/orders").json()["env"] == "staging"
        for suffix in ("", "/red", "/operations", "/heatmap", "/deployments"):
            assert c.get(API+"services/orders"+suffix+"?env=prod").status_code == 404
        for route in ("data-quality", "traces", "agent-processes", "ingest-keys", "errors", "rum/overview"):
            assert c.get(API+route).status_code == 403, route
        for env, status in (("prod", 404), ("staging", 200)):
            assert c.get(API+"applications/"+str(ids[env])).status_code == status
    with api_client(pg_db, role="admin") as c:
        assert c.get(API+"services/orders").status_code == 409
        assert c.get(API+"services/orders?env=prod").json()["request_count"] == 901
        assert c.patch(API+"services/orders/meta?env=staging", json={"owner":"Test"}).is_success
        assert pg_db.scalar("SELECT owner FROM apm_services WHERE id=$1", ids["prod"]) is None


def test_manual_mapping_and_reversible_links(pg_db, monkeypatch):
    ids = registry(pg_db)
    agent, server, pid = runtime(pg_db)
    check = pg_db.scalar("""INSERT INTO service_checks(name,check_type,target_host,target_url)
        VALUES('ready','http','example.test','https://example.test') RETURNING id""")
    monkeypatch.setattr(apps, "_evidence", lambda *args: {})
    monkeypatch.setattr(apm_jvm, "jvm_snapshot", AsyncMock(return_value=None))

    def query(sql):
        assert "uniqExactIf(trace_id" in sql and "span_kind_str" in sql
        return SimpleNamespace(result_rows=[(str(agent), str(server), "orders", "staging", None, 1, 20, 0, 1001)])

    monkeypatch.setattr(agents, "get_ch_client", lambda: SimpleNamespace(query=query))
    with api_client(pg_db, role="admin", persist_user=True) as c:
        assert c.get(API+"application-options").is_success
        assert c.get(API+"instrumentation-history").is_success
        link = API+"applications/"+str(ids["staging"])
        body = {"checks": [str(check)], "servers": [str(server)]}
        assert c.put(link+"/links", json=body).is_success
        assert c.put(link+"/links", json={**body, "rum_app":"unbound"}).status_code == 422
        data = c.get(link).json()
        assert data["checks"][0]["name"] == "ready" and data["servers"][0]["name"] == "host"
        path = API+"agent-processes/"+str(pid)+"/mapping"
        assert c.get(API+"agent-processes").json()[0]["telemetry_status"] == "unmapped"
        assert c.put(path, json={"service":"orders", "env":"typo"}).status_code == 422
        assert c.put(path, json={"service":"orders", "env":"staging"}).is_success
        row = c.get(API+"agent-processes").json()[0]
        assert row["mapping"] == "manual" and row["configured_environment"] == "staging"
        assert (row["traces_15m"], row["spans_15m"], row["transactions_15m"]) == (1,20,0)
        assert row["telemetry_status"] == "credential_missing"
        assert c.put(path, json={}).is_success
        assert c.get(API+"agent-processes").json()[0]["telemetry_status"] == "unmapped"
        assert c.put(link+"/links", json={"checks": [], "servers":[]}).is_success
        assert c.get(link).json()["checks"] == []


@pytest.mark.asyncio
async def test_successful_deployment_only(pg_db):
    agent, server, pid = runtime(pg_db)
    process = agents.DiscoveredProcess(process_key="pool-test", service_name_guess="java",
                                       artifact_fingerprint="a"*64, runtime="java")
    engine = create_async_engine(pg_db.url)
    async with AsyncSession(engine) as db:
        async def record():
            result = await agents._record_agent_deployment(db, agent={"id":agent,"server_id":server}, process=process)
            await db.commit()
            return result

        assert not await record()
        for cmd in ("apm_instrument", "apm_uninstrument"):
            pg_db.execute("""INSERT INTO agent_commands(agent_id,command,params,status,completed_at)
                VALUES($1,$2,$3,'succeeded',NOW())""", agent, cmd,
                {"process_key":"pool-test","environment":"staging","service_name":"orders"})
            assert await record() == (cmd == "apm_instrument")
    await engine.dispose()
    assert pg_db.query("""SELECT s.name,e.name FROM apm_deployments d
        JOIN apm_services s ON s.id=d.service_id JOIN apm_environments e ON d.env_id=e.id""") == [("orders","staging")]


def test_supporting_process_timeout_and_versions():
    now = datetime.now(timezone.utc)
    row = {"instrumentation_state":"pending", "last_command_status":"succeeded",
           "last_command_completed_at":now - timedelta(days=30)}
    agents._reconcile_pending(row, now)
    assert row["instrumentation_state"] == "failed" and row["last_command_error"]
    assert apm.supporting_runtime({"windows_service":"VSTSAgent.team"})
    assert apm.supporting_runtime({"windows_service":"MSIServer"})
    assert agents.java_platform({"runtime":"java"}, {"windows_service":"WebSphere 9"}) == "WebSphere"
    assert "p95 rose" in apps.compare_versions([dict(requests=100,p95=200,error_pct=1),
                                                dict(requests=100,p95=70,error_pct=0)])


def test_jvm_metric_scope():
    def attr(k,v):
        return {"key":k, "value":{"stringValue":v}}
    point = {"timeUnixNano":str(time.time_ns()), "asInt":"1024", "attributes":[attr("jvm.memory.type","heap")]}
    raw = json.dumps({"resourceMetrics":[{"resource":{"attributes":[attr("service.name","orders"),
                     attr("deployment.environment.name","staging")]},
                     "scopeMetrics":[{"metrics":[{"name":"jvm.memory.used","gauge":{"dataPoints":[point]}}]}]}]}).encode()
    assert apm_jvm._decode(raw, None, False, "staging")["orders"]["heap_bytes"] == 1024
    with pytest.raises(ValueError):
        apm_jvm._decode(raw, None, False, "prod")


@pytest.mark.asyncio
async def test_rum_authentication_or_rejection_never_marks_storage(monkeypatch):
    evidence = AsyncMock()
    monkeypatch.setattr(rum, "_collection_stamp", evidence)
    monkeypatch.setattr(rum, "authenticate_ingest_key", AsyncMock(return_value={
        "id":"key", "application_id":"orders", "origin_allowlist":["https://example.test"]}))
    request = SimpleNamespace(headers={"origin":"https://example.test"}, query_params={})
    assert (await rum.rum_preflight(request, None)).status_code == 204
    evidence.assert_not_called()
    monkeypatch.setattr(rum, "_parse_payload", AsyncMock(return_value=[
        SimpleNamespace(client_token="test", application_id="another")]))
    with pytest.raises(rum.HTTPException):
        await rum.ingest_rum(request, None)
    assert set(evidence.await_args.kwargs) == {"rejected_at", "reason"}
