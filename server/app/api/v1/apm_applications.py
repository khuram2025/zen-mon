"""Explicit application ownership and per-environment operational evidence."""
from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.apm import supporting_runtime
from app.core import scoping
from app.core.database import get_ch_client, get_db
from app.core.security import get_current_user, require_permission
from app.models.user import User
from app.services.audit_service import write_audit_log

router = APIRouter(prefix="/apm", tags=["APM applications"])


class Links(BaseModel):
    rum_app: str | None = Field(default=None, max_length=128)
    checks: list[uuid.UUID] = Field(max_length=100)
    servers: list[uuid.UUID] = Field(max_length=100)


class Mapping(BaseModel):
    service: str | None = Field(default=None, min_length=1, max_length=255)
    env: str | None = Field(default=None, min_length=1, max_length=64)


async def _registry(db, user, service_id=None):
    scope = await scoping.visible_tags(db, user)
    entries = (await db.execute(text("""
        SELECT s.id, s.name, e.name AS env, s.rum_application_id AS rum_app,
               s.tags, s.team, s.owner, s.health, s.registry_refreshed_at,
               CASE WHEN s.registry_refreshed_at IS NOT NULL THEN s.last_seen_at END AS last_seen_at,
               (SELECT count(*) FROM apm_slos sl WHERE sl.service_id=s.id) AS slos
        FROM apm_services s JOIN apm_environments e ON e.id=s.env_id
        WHERE (CAST(:id AS uuid) IS NULL OR s.id=CAST(:id AS uuid))
        ORDER BY lower(s.name), e.name
    """), {"id": service_id})).mappings().all()
    return [{**row, "supporting": supporting_runtime({"configured_service_name": row["name"]})}
            for row in entries if scoping.entity_visible(row["tags"], scope)]


@router.get("/applications")
async def applications(include_supporting: bool = False, db: AsyncSession = Depends(get_db),
                       user: User = Depends(get_current_user)):
    catalog = await _registry(db, user)
    return {"applications": [s for s in catalog if include_supporting or not s["supporting"]],
            "restricted": await scoping.visible_tags(db, user) is not None}


@router.get("/application-options")
async def options(db: AsyncSession = Depends(get_db), user: User = Depends(require_permission("apm.manage"))):
    checks = (await db.execute(text("""
        SELECT id, name FROM service_checks WHERE check_type='http' ORDER BY name
    """))).mappings().all()
    servers = (await db.execute(text("""
        SELECT DISTINCT s.id, COALESCE(NULLIF(s.display_name,''),a.hostname) AS name
        FROM servers s JOIN agents a ON a.server_id=s.id WHERE a.status <> 'disabled'
        ORDER BY name
    """))).mappings().all()
    apps = (await db.execute(text("""
        SELECT DISTINCT k.application_id AS name, e.name AS env FROM apm_ingest_keys k
        JOIN apm_environments e ON e.id=k.env_id
        WHERE k.kind='rum' AND k.enabled AND k.revoked_at IS NULL AND k.application_id IS NOT NULL
        ORDER BY name
    """))).mappings().all()
    return {"checks": checks, "servers": servers, "browser": apps}


@router.put("/applications/{service_id}/links")
async def save_links(service_id: uuid.UUID, links: Links, db: AsyncSession = Depends(get_db),
                     user: User = Depends(require_permission("apm.manage"))):
    try:
        env = (await db.execute(text("SELECT env_id FROM apm_services WHERE id=:id FOR UPDATE"),
                                {"id": service_id})).scalar()
        if not env:
            raise HTTPException(404, "Application not found")
        if links.rum_app and not (await db.execute(text("""
            SELECT 1 FROM apm_ingest_keys WHERE kind='rum' AND enabled AND revoked_at IS NULL
              AND application_id=:app AND env_id=:env LIMIT 1
        """), {"app": links.rum_app, "env": env})).first():
            raise HTTPException(422, "Choose a browser application in this environment")
        await db.execute(text("UPDATE apm_services SET rum_application_id=:app, updated_at=now() WHERE id=:id"),
                         {"app": links.rum_app or None, "id": service_id})
        for table, col, ids, source in (
            ("apm_application_checks", "check_id", set(links.checks),
             "SELECT id FROM service_checks WHERE check_type='http'"),
            ("apm_application_servers", "server_id", set(links.servers),
             "SELECT DISTINCT server_id AS id FROM agents WHERE status <> 'disabled'"),
        ):
            await db.execute(text(f"DELETE FROM {table} WHERE service_id=:id"), {"id": service_id})
            if ids:
                inserted = (await db.execute(text(f"""
                    INSERT INTO {table}(service_id,{col})
                    SELECT :id, id FROM ({source}) eligible WHERE id=ANY(CAST(:ids AS uuid[]))
                    RETURNING {col}
                """), {"id": service_id, "ids": list(ids)})).all()
                if len(inserted) != len(ids):
                    raise HTTPException(422, "A selected relationship is unavailable")
        await write_audit_log(db, actor=user, action="apm.application.links", resource_type="apm_service",
                              resource_id=str(service_id), metadata=links.model_dump(mode="json"))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, "This browser application is already linked or a target changed") from exc
    return {"saved": True}


@router.put("/agent-processes/{process_id}/mapping")
async def map_process(process_id: uuid.UUID, body: Mapping, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_permission("apm.manage"))):
    proc = (await db.execute(text("""
        SELECT agent_id, server_id, process_key FROM apm_agent_processes
        WHERE id=:id AND last_seen_at >= NOW()-INTERVAL '24 hours' FOR UPDATE
    """), {"id": process_id})).mappings().first()
    if not proc:
        raise HTTPException(404, "Refresh runtime discovery before mapping this process")
    params = dict(proc)
    if body.service is None and body.env is None:
        await db.execute(text("""
            DELETE FROM apm_runtime_mappings
            WHERE agent_id=:agent_id AND server_id=:server_id AND process_key=:process_key
        """), params)
    else:
        service = (body.service or "").strip()
        if not service or not body.env:
            raise HTTPException(422, "Service and environment are both required")
        svc = (await db.execute(text("""
            INSERT INTO apm_services(name,env_id) SELECT :service,id FROM apm_environments WHERE name=:env
            ON CONFLICT(name,env_id) DO UPDATE SET updated_at=now() RETURNING id
        """), {"service": service, "env": body.env})).scalar()
        if not svc:
            raise HTTPException(422, "Select a registered environment")
        await db.execute(text("""
            INSERT INTO apm_runtime_mappings(agent_id,server_id,process_key,service_id)
            VALUES (:agent_id,:server_id,:process_key,:service)
            ON CONFLICT(agent_id,server_id,process_key) DO UPDATE SET
                service_id=EXCLUDED.service_id, updated_at=now()
        """), {**params, "service": svc})
    await write_audit_log(db, actor=user, action="apm.runtime.mapping", resource_type="apm_agent_process",
                          resource_id=str(process_id), metadata=body.model_dump())
    await db.commit()
    return {"saved": True}


def compare_versions(versions):
    if len(versions) < 2 or min(v["requests"] for v in versions[:2]) < 20:
        return "Need two versions with at least 20 incoming transactions each"
    current, previous = versions[:2]
    changes = []
    if current["p95"] > max(previous["p95"] * 1.25, previous["p95"] + 50):
        changes.append("p95 rose by over 25% and 50 ms")
    if current["error_pct"] - previous["error_pct"] >= 1:
        changes.append("error rate rose by at least one percentage point")
    return " · ".join(changes) or "No regression threshold crossed"


def _evidence(name, env, browser):
    client = get_ch_client()
    params = {"svc": name, "env": env}
    condition = """
        FROM zenplus.apm_spans WHERE service_name={svc:String} AND env={env:String}
        AND timestamp >= now()-INTERVAL 24 HOUR AND timestamp <= now64(9)
    """
    totals = client.query("""
        SELECT countIf(timestamp >= now()-INTERVAL 15 MINUTE),
               uniqExactIf(trace_id, timestamp >= now()-INTERVAL 15 MINUTE),
               countIf(timestamp >= now()-INTERVAL 15 MINUTE AND span_kind_str IN ('SERVER','CONSUMER')),
               maxOrNull(timestamp)
    """ + condition, parameters=params).result_rows[0]

    def breakdown(column, order, extra=""):
        rows = client.query(f"""
            SELECT {column}, count() AS requests, round(quantileTDigest(0.95)(duration_nano)/1e6, 1),
                   round(100 * countIf(has_error=1)/count(), 2), min(timestamp) AS first_seen
            {condition} AND span_kind_str IN ('SERVER','CONSUMER') {extra}
            GROUP BY {column} ORDER BY {order} DESC LIMIT 20
        """, parameters=params).result_rows
        return [dict(label=r[0], requests=r[1], p95=r[2], error_pct=r[3], first_seen=r[4]) for r in rows]

    versions = breakdown("service_version", "first_seen", "AND service_version != ''")
    rum = None
    if browser:
        result = client.query("""
            SELECT count(), uniqExact(session_id), countIf(event_type='error')
            FROM zenplus.apm_rum_events WHERE application_id={app:String} AND env={env:String}
              AND timestamp >= now()-INTERVAL 24 HOUR AND timestamp <= now64(9)
        """, parameters={"app": browser, "env": env}).result_rows[0]
        rum = dict(events=result[0], sessions=result[1], errors=result[2])
    return dict(spans=totals[0], traces=totals[1], incoming=totals[2], last_span=totals[3],
                transactions=breakdown("name", "requests"), versions=versions,
                analysis=compare_versions(versions), rum=rum)


@router.get("/applications/{service_id}")
async def application(service_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                      user: User = Depends(get_current_user)):
    rows = await _registry(db, user, service_id)
    if not rows:
        raise HTTPException(404, "Application not found")
    app = rows[0]
    scope = await scoping.visible_tags(db, user)
    checks = (await db.execute(text("""
        SELECT c.id,c.name,c.status,c.tags FROM apm_application_checks m
        JOIN service_checks c ON c.id=m.check_id WHERE m.service_id=:id
    """), {"id": service_id})).mappings().all()
    servers = (await db.execute(text("""
        SELECT s.id,s.display_name AS name,s.status,s.tags FROM apm_application_servers m
        JOIN servers s ON s.id=m.server_id WHERE m.service_id=:id
    """), {"id": service_id})).mappings().all()
    permissions = await scoping.get_role_permissions(db, user.role)
    for key, items in (("checks", checks), ("servers", servers)):
        needed = "service_checks.view" if key == "checks" else "servers.view"
        if scope is not None and needed not in permissions:
            app[key] = []
            continue
        app[key] = [dict(id=r["id"], name=r["name"], status=r["status"]) for r in items
                    if scoping.entity_visible(r["tags"], scope)]
    from app.api.v1.apm_jvm import jvm_snapshot
    app["jvm"] = await jvm_snapshot(service_id)
    app.update(await asyncio.to_thread(_evidence, app["name"], app["env"], app["rum_app"]))
    return app


@router.get("/instrumentation-history")
async def history(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    changes = (await db.execute(text("""
        SELECT c.id, a.hostname, c.created_at, c.params->>'service_name' AS service,
               c.params->>'environment' AS env, c.command,
               CASE WHEN c.status IN ('queued','sent','running') AND c.expires_at<=now()
                    THEN 'expired' ELSE c.status END AS status
        FROM agent_commands c JOIN agents a ON a.id=c.agent_id
        WHERE c.command IN ('apm_instrument','apm_uninstrument','apm_restart_target')
        ORDER BY c.created_at DESC LIMIT 100
    """))).mappings().all()
    review = (await db.execute(text("""
        WITH recent AS (
            SELECT * FROM apm_deployments WHERE metadata->>'detected_by'='zenplus_agent'
            ORDER BY created_at DESC LIMIT 500
        )
        SELECT d.id, d.deployed_at, s.name AS service, e.name AS env,
               cmd.params->>'service_name' AS requested, cmd.params->>'environment' AS requested_env
        FROM recent d JOIN apm_services s ON d.service_id=s.id
        LEFT JOIN apm_environments e ON e.id=d.env_id
        JOIN agents a ON a.id::text=d.metadata->>'agent_id'
        JOIN LATERAL (
            SELECT c.command,c.params FROM agent_commands c
            WHERE c.agent_id=a.id AND c.status='succeeded' AND c.completed_at<=d.created_at
              AND c.command IN ('apm_instrument','apm_uninstrument')
              AND (c.params->>'process_key'=d.metadata->>'process_key'
                OR (c.params->>'target_kind'='windows_service'
                    AND c.params->>'target_name'=NULLIF(d.metadata->>'windows_service','')))
            ORDER BY c.completed_at DESC LIMIT 1
        ) cmd ON TRUE
        WHERE cmd.command='apm_instrument'
          AND (s.name IS DISTINCT FROM cmd.params->>'service_name'
            OR e.name IS DISTINCT FROM cmd.params->>'environment')
        ORDER BY d.created_at DESC
    """))).mappings().all()
    return {"changes": changes, "review": review}
