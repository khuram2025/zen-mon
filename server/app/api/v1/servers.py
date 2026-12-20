"""Admin servers / agent-fleet / agent-policies API.

Dashboard-facing CRUD for monitored servers, the agents installed on them,
the policies that drive collection, and the install-token flow.

All routes require an authenticated dashboard user (JWT bearer).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional, Union
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pydantic import BaseModel, Field

from app.api.v1.apm import invalidate_ingest_key_cache
from app.core import scoping
from app.core.config import get_settings
from app.core.database import get_db
from app.services import agent_collection, event_log_policy, license_capacity, package_digest
from app.services import linux_upgrades
from app.services.baseline_report import VALID_RESULTS_SQL, scope_params
from app.services.agent_package_names import (
    FLAVOR_FULL,
    FLAVOR_PATTERN,
    download_path as package_download_path,
    parse_package_name,
    version_key,
)
from app.services.tag_service import canonicalize_tags
from app.core.security import get_current_user, require_admin_user, require_permission
from app.services.filesystem_monitoring import pg_capacity_filter
from app.models.user import User
from app.schemas.agent import (
    AgentBulkAction,
    AgentPackageDownloadRequest,
    AgentPolicyCreate,
    AgentPolicyResponse,
    AgentPolicyUpdate,
    AgentCloneDecision,
    AgentRegistrationConflictResolve,
    AgentResponse,
    BaselineCreate,
    BaselineResponse,
    BaselineRuleResponse,
    BaselineUpdate,
    InstallTokenCreate,
    InstallTokenResponse,
    MetricPoint,
    MetricSeries,
    ServerBulkAction,
    ServerCreate,
    ServerMetricsResponse,
    ServerResponse,
    ServerUpdate,
)
from app.services.host_metric_detail import query_server_metric_detail
from app.services.host_metric_service import (
    get_clickhouse_client,
    query_fleet_latest_metrics,
    query_latest_process_snapshot,
    query_process_history,
    query_server_memory_total,
    query_server_metrics,
    query_top_pressure,
    telemetry_freshness_seconds,
)
from app.services.audit_service import write_audit_log
from app.services.network_capture_service import (
    ACTIVE_CAPTURE_STATUSES,
    CAPTURE_COMMAND_TTL_S,
    CAPTURE_RETENTION_MAX_S,
    CAPTURE_RETENTION_MIN_S,
    CAPTURE_RETENTION_S,
    CAPTURE_STOP_COMMAND_TTL_S,
    TERMINAL_CAPTURE_STATUSES,
    delete_capture_clickhouse_data,
)

router = APIRouter(prefix="/servers", tags=["Servers"])
policies_router = APIRouter(prefix="/agent-policies", tags=["Agent Policies"])
fleet_router = APIRouter(prefix="/agent-fleet", tags=["Agent Fleet"])
overview_router = APIRouter(prefix="/server-monitoring", tags=["Server Monitoring"])
baselines_router = APIRouter(prefix="/server-baselines", tags=["Software Baselines"])

logger = logging.getLogger("zenplus.servers")

TOKEN_PREFIX = "zpa_enr_"
DEFAULT_TOKEN_TTL_HOURS = 24


# ── Helpers ─────────────────────────────────────────────────────────

def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _new_enrollment_token() -> tuple[str, str, str]:
    raw = TOKEN_PREFIX + secrets.token_urlsafe(24)
    return raw, _sha256(raw), raw[:12]


async def _server_url(request: Request, db: AsyncSession) -> str:
    """Base URL that *target servers* must be able to reach.

    Resolution order: APP_BASE_URL from .env, then the company system-setting
    ``base_url``, then the request's Host header. The header fallback is wrong
    behind dev proxies (it yields localhost), so deployments should set one of
    the first two.
    """
    base = (get_settings().APP_BASE_URL or "").strip()
    if not base:
        row = (await db.execute(
            text("SELECT value->>'base_url' FROM system_settings WHERE key = 'company'"),
        )).first()
        base = (row[0] or "").strip() if row and row[0] else ""
    if base:
        return base.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def _json_list(v: Any) -> list:
    if isinstance(v, (list, tuple)):
        return list(v)
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            return list(parsed) if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _json_object(v: Any) -> dict:
    if isinstance(v, dict):
        return dict(v)
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _apm_status_with_binding(row: dict) -> dict:
    """Merge controller-owned credential readiness into agent self-status."""
    status = _json_object(row.get("apm_status"))
    bound = bool(row.get("apm_credential_bound"))
    status["credential_bound"] = bound
    if status.get("enabled") is True:
        gateway = status.get("gateway") if isinstance(status.get("gateway"), dict) else {}
        status["ready"] = bool(bound and gateway.get("healthy"))
        status["readiness"] = "ready" if status["ready"] else (
            "gateway_unhealthy" if bound else "missing_credential"
        )
        if not bound and not status.get("last_error"):
            status["last_error"] = (
                "Agent-scoped APM ingest credential is missing; "
                "the agent must re-enroll its APM forwarder"
            )
    elif status.get("enabled") is False:
        status["ready"] = False
        status["readiness"] = "disabled"
    else:
        status["ready"] = False
        status["readiness"] = "not_reported"
    return status


def _host_telemetry_readiness(
    latest: dict[str, dict], freshness: dict[str, int],
) -> dict[str, dict]:
    """Describe CPU/memory availability separately from agent connectivity."""
    output = {}
    for server_id, freshness_s in freshness.items():
        present = latest.get(server_id, {})
        missing = [
            signal for signal, field in (("cpu", "cpu_pct"), ("memory", "memory_pct"))
            if field not in present
        ]
        output[server_id] = {
            "state": (
                "ready" if not missing
                else "missing" if len(missing) == 2
                else "partial"
            ),
            "available": not missing,
            "required_signals": ["cpu", "memory"],
            "missing_signals": missing,
            "freshness_seconds": freshness_s,
        }
    return output


async def _server_agent_freshness_seconds(
    server_id: UUID,
    db: AsyncSession,
    *,
    minimum_seconds: int = 300,
) -> int:
    row = (await db.execute(
        text("""SELECT p.metric_interval_s, p.upload_interval_s
                FROM agents a
                LEFT JOIN agent_policies p ON p.id = a.policy_id
                WHERE a.server_id = :sid
                ORDER BY a.last_heartbeat_at DESC NULLS LAST, a.created_at DESC
                LIMIT 1"""),
        {"sid": server_id},
    )).first()
    return telemetry_freshness_seconds(
        row[0] if row else 30,
        row[1] if row else 60,
        minimum_seconds=minimum_seconds,
    )


async def _fleet_agent_freshness_seconds(
    db: AsyncSession,
    *,
    minimum_seconds: int,
) -> dict[str, int]:
    rows = (await db.execute(text(
        """SELECT s.id, p.metric_interval_s, p.upload_interval_s
           FROM servers s
           LEFT JOIN LATERAL (
               SELECT policy_id
               FROM agents
               WHERE server_id = s.id
               ORDER BY last_heartbeat_at DESC NULLS LAST, created_at DESC
               LIMIT 1
           ) a ON TRUE
           LEFT JOIN agent_policies p ON p.id = a.policy_id"""
    ))).all()
    return {
        str(row[0]): telemetry_freshness_seconds(
            row[1], row[2], minimum_seconds=minimum_seconds,
        )
        for row in rows
    }


def _server_row_to_response(row: dict, recovery=None) -> ServerResponse:
    if (recovery and row.get("collection_mode") == "agent"
            and row.get("status") != "disabled" and row.get("agent_status") != "disabled"
            and recovery.hold_missing(row.get("agent_last_heartbeat_at"),
                                      datetime.now(timezone.utc).timestamp(), 180)):
        row = dict(row)
        row["status"] = "monitoring_interrupted"
        row["status_reasons"] = ["Monitoring interrupted — awaiting fresh agent data after ZenPlus restart.",
                                 *_json_list(row.get("status_reasons"))]
    tags = _json_list(row.get("tags"))
    return ServerResponse(
        id=str(row["id"]),
        display_name=row["display_name"],
        boot_time=row.get("boot_time"),
        hostname=row.get("hostname"),
        fqdn=row.get("fqdn"),
        primary_ip=str(row["primary_ip"]) if row.get("primary_ip") else None,
        site_id=str(row["site_id"]) if row.get("site_id") else None,
        site_name=row.get("site_name"),
        device_id=str(row["device_id"]) if row.get("device_id") else None,
        os_type=row.get("os_type") or "unknown",
        os_name=row.get("os_name"),
        os_version=row.get("os_version"),
        kernel_or_build=row.get("kernel_or_build"),
        architecture=row.get("architecture"),
        cpu_model=row.get("cpu_model"),
        cpu_cores=row.get("cpu_cores"),
        cpu_physical_cores=row.get("cpu_physical_cores"),
        memory_total_bytes=row.get("memory_total_bytes"),
        physical_disks=[
            dict(d) for d in _json_list(row.get("physical_disks"))
            if isinstance(d, dict)
        ],
        collection_mode=row.get("collection_mode") or "agent",
        status=row.get("status") or "unknown",
        environment=row.get("environment"),
        owner=row.get("owner"),
        tags=list(tags) if isinstance(tags, (list, tuple)) else [],
        windows_credential_id=str(row["windows_credential_id"]) if row.get("windows_credential_id") else None,
        snmp_credential_id=str(row["snmp_credential_id"]) if row.get("snmp_credential_id") else None,
        ncm_credential_id=str(row["ncm_credential_id"]) if row.get("ncm_credential_id") else None,
        last_seen=row.get("last_seen"),
        description=row.get("description"),
        status_reasons=[str(r) for r in _json_list(row.get("status_reasons"))],
        agent_id=str(row["agent_id"]) if row.get("agent_id") else None,
        agent_status=row.get("agent_status"),
        agent_version=row.get("agent_version"),
        agent_last_heartbeat_at=row.get("agent_last_heartbeat_at"),
        agent_last_metric_at=row.get("agent_last_metric_at"),
        agent_clock_skew_s=row.get("agent_clock_skew_s") or 0,
        agent_clock_skew_at=row.get("agent_clock_skew_at"),
        agent_capabilities=[str(v) for v in _json_list(row.get("agent_capabilities"))],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _policy_row(row: dict) -> AgentPolicyResponse:
    def _arr(field: str) -> list:
        v = row.get(field)
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            try:
                return list(json.loads(v))
            except Exception:
                return []
        return []

    def _obj(field: str) -> dict:
        v = row.get(field)
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            try:
                return dict(json.loads(v))
            except Exception:
                return {}
        return {}

    return AgentPolicyResponse(
        id=str(row["id"]),
        name=row["name"],
        description=row.get("description"),
        platform=row["platform"],
        metric_interval_s=row["metric_interval_s"],
        upload_interval_s=row["upload_interval_s"],
        process_top_n=row["process_top_n"],
        service_watchlist=_arr("service_watchlist"),
        process_watchlist=_arr("process_watchlist"),
        event_log_filters=_arr("event_log_filters"),
        disk_ignore=_arr("disk_ignore"),
        network_ignore=_arr("network_ignore"),
        cardinality_limits=_obj("cardinality_limits"),
        update_ring=row["update_ring"],
        feature_flags=_obj("feature_flags"),
        config_version=row["config_version"],
        is_builtin=bool(row["is_builtin"]),
        agent_count=row.get("agent_count") or 0,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ── Servers CRUD ────────────────────────────────────────────────────

@router.get("")
async def list_servers(
    site_id: Optional[UUID] = None,
    os_type: Optional[str] = None,
    collection_mode: Optional[str] = None,
    status: Optional[str] = None,
    environment: Optional[str] = None,
    tag: Optional[str] = None,
    q: Optional[str] = None,
    sort: str = "match",
    order: str = "asc",
    page: int = 1,
    page_size: int = 50,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    page = max(1, page)
    page_size = max(1, min(200, page_size))
    offset = (page - 1) * page_size

    from app.services.list_ordering import contains_sql, ip_query, natural_sql, patterns, rank_sql
    sort_map = {
        "display_name": natural_sql("s.display_name"),
        "hostname": natural_sql("s.hostname"),
        "primary_ip": "s.primary_ip",
        "status": "s.status",
        "os_type": "s.os_type",
        "environment": "s.environment",
        "last_seen": "s.last_seen",
        "created_at": "s.created_at",
    }
    q = (q or "").strip()
    automatic = sort not in sort_map
    sort_col = sort_map.get(sort, "s.primary_ip" if q and ip_query(q) else natural_sql("s.display_name"))
    sort_dir = "DESC" if order.lower() == "desc" else "ASC"
    if automatic:
        sort_dir = "ASC"

    where = ["1=1"]
    params: dict[str, Any] = {"limit": page_size, "offset": offset}
    scope = await scoping.visible_tags(db, user)
    if scope is not None:
        where.append(scoping.jsonb_tags_visible("s.tags"))
        params[scoping.SCOPE_PARAM] = scope
    if site_id:
        where.append("s.site_id = :site"); params["site"] = site_id
    if os_type:
        where.append("s.os_type = :os"); params["os"] = os_type
    if collection_mode:
        where.append("s.collection_mode = :cm"); params["cm"] = collection_mode
    if status:
        where.append("s.status = :st"); params["st"] = status
    if environment:
        where.append("s.environment = :env"); params["env"] = environment
    if tag:
        # Repeatable filter: ?tag=prod (servers whose tags contain "prod")
        where.append("s.tags @> CAST(:tag_json AS jsonb)")
        params["tag_json"] = json.dumps([tag])
    if q:
        where.append(contains_sql(("s.display_name", "s.hostname", "s.fqdn", "host(s.primary_ip)", "s.owner", "s.tags")))
        params.update(patterns(q))

    where_sql = " AND ".join(where)
    sql_total = f"SELECT COUNT(*) FROM servers s WHERE {where_sql}"
    total_row = (await db.execute(text(sql_total), params)).first()
    total = total_row[0] if total_row else 0
    relevance = rank_sql(("s.display_name", "s.hostname", "s.fqdn", "host(s.primary_ip)")) + ", " if q and automatic else ""

    sql = f"""
        SELECT s.*, st.name AS site_name,
               a.id AS agent_id, a.status AS agent_status, a.version AS agent_version,
               a.last_heartbeat_at AS agent_last_heartbeat_at,
               a.last_metric_at AS agent_last_metric_at,
               a.clock_skew_s AS agent_clock_skew_s,
               a.clock_skew_at AS agent_clock_skew_at,
               a.capabilities AS agent_capabilities
        FROM servers s
        LEFT JOIN sites st ON st.id = s.site_id
        LEFT JOIN LATERAL (
            SELECT id, status, version, last_heartbeat_at, last_metric_at,
                   clock_skew_s, clock_skew_at, capabilities FROM agents
            WHERE server_id = s.id
            ORDER BY last_heartbeat_at DESC NULLS LAST LIMIT 1
        ) a ON TRUE
        WHERE {where_sql}
        ORDER BY {relevance}{sort_col} {sort_dir} NULLS LAST, {natural_sql('s.display_name')} ASC NULLS LAST, s.primary_ip ASC NULLS LAST, s.id ASC
        LIMIT :limit OFFSET :offset
    """
    rows = (await db.execute(text(sql), params)).mappings().all()

    from app.services import controller_recovery
    recovery = await controller_recovery.load(db)
    return {
        "items": [_server_row_to_response(dict(r), recovery) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/facets")
async def server_facets(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Distinct filter values + counts for the inventory list sidebar."""
    scope = await scoping.visible_tags(db, user)
    scope_sql = f" AND {scoping.jsonb_tags_visible('s.tags')}" if scope is not None else ""
    scope_params = {scoping.SCOPE_PARAM: scope} if scope is not None else {}

    async def _group(col: str) -> list[dict]:
        rows = (await db.execute(text(
            f"""SELECT {col} AS value, COUNT(*) AS count FROM servers s
                WHERE {col} IS NOT NULL AND {col}::text != ''{scope_sql}
                GROUP BY {col} ORDER BY count DESC, value"""
        ), scope_params)).all()
        return [{"value": r[0], "count": int(r[1])} for r in rows]

    tags = (await db.execute(text(
        f"""SELECT t.tag AS value, COUNT(*) AS count
           FROM servers s, jsonb_array_elements_text(s.tags) AS t(tag)
           WHERE TRUE{scope_sql}
           GROUP BY t.tag ORDER BY count DESC, value LIMIT 100"""
    ), scope_params)).all()

    sites = (await db.execute(text(
        f"""SELECT st.id, st.name, COUNT(*) AS count
           FROM servers s JOIN sites st ON st.id = s.site_id
           WHERE TRUE{scope_sql}
           GROUP BY st.id, st.name ORDER BY count DESC"""
    ), scope_params)).all()

    return {
        "status": await _group("status"),
        "os_type": await _group("os_type"),
        "collection_mode": await _group("collection_mode"),
        "environment": await _group("environment"),
        "tags": [{"value": r[0], "count": int(r[1])} for r in tags],
        "sites": [{"id": str(r[0]), "name": r[1], "count": int(r[2])} for r in sites],
    }


@router.get("/latest-metrics")
async def servers_latest_metrics(
    window_minutes: int = Query(10, ge=1, le=120),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Current cpu/mem/disk/net per server (keyed by server id) for the list view."""
    freshness = await _fleet_agent_freshness_seconds(
        db, minimum_seconds=window_minutes * 60,
    )
    latest = await asyncio.to_thread(
        query_fleet_latest_metrics,
        window_minutes,
        freshness_seconds_by_server=freshness,
    )
    scope = await scoping.visible_tags(db, user)
    if scope is not None:
        # The metric map is keyed by server id; drop out-of-scope servers so
        # a scoped list view cannot receive metrics for hidden hosts.
        allowed = await scoping.visible_server_ids(db, scope)
        latest = {sid: m for sid, m in latest.items() if sid in allowed} \
            if isinstance(latest, dict) else latest
    return {
        "servers": latest,
        "telemetry": _host_telemetry_readiness(latest, freshness),
    }


@router.post("/bulk")
async def bulk_server_action(
    data: ServerBulkAction,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    if not data.server_ids:
        raise HTTPException(400, "server_ids required")
    ids = [str(s) for s in data.server_ids]
    affected = 0
    apm_keys_changed = False

    if data.action in ("add_tags", "remove_tags"):
        if not data.tags:
            raise HTTPException(400, "tags required for tag actions")
        rows = (await db.execute(
            text("SELECT id, tags FROM servers WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )).all()
        # Canonicalize on add so a server only ever carries registry spellings
        # and new labels auto-register — same contract as devices and links.
        # Both sides compare case-insensitively; "Prod" and "prod" are one tag.
        add_names = await canonicalize_tags(db, data.tags, "servers") if data.action == "add_tags" else []
        drop = {t.strip().lower() for t in data.tags}
        for sid, tags in rows:
            current = _json_list(tags)
            have = {str(t).lower() for t in current}
            if data.action == "add_tags":
                merged = current + [t for t in add_names if t.lower() not in have]
            else:
                merged = [t for t in current if str(t).lower() not in drop]
            if merged != current:
                await db.execute(
                    text("UPDATE servers SET tags = CAST(:tags AS jsonb), updated_at = NOW() WHERE id = :id"),
                    {"tags": json.dumps(merged), "id": sid},
                )
                affected += 1
    elif data.action == "set_environment":
        res = await db.execute(
            text("UPDATE servers SET environment = :env, updated_at = NOW() WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"env": data.environment, "ids": ids},
        )
        affected = res.rowcount or 0
    elif data.action == "decommission":
        res = await db.execute(
            text("UPDATE servers SET status = 'disabled', updated_at = NOW() WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        await db.execute(
            text("UPDATE agents SET status = 'disabled', updated_at = NOW() WHERE server_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        affected = res.rowcount or 0
    elif data.action == "delete":
        agent_rows = (await db.execute(
            text("SELECT id FROM agents WHERE server_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )).all()
        agent_ids = [row[0] for row in agent_rows]
        if agent_ids:
            await _revoke_agents(agent_ids, user.id, db)
            apm_keys_changed = True
        await db.execute(
            text("DELETE FROM agents WHERE server_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        res = await db.execute(
            text("DELETE FROM servers WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        affected = res.rowcount or 0

    await db.commit()
    if apm_keys_changed:
        invalidate_ingest_key_cache()

    # Tag changes can move servers in/out of tag-scoped baselines.
    if data.action in ("add_tags", "remove_tags"):
        from app.services.baseline_service import evaluate_server
        for sid in data.server_ids:
            try:
                await evaluate_server(db, str(sid), commit=False)
            except Exception:
                logger.exception("baseline re-eval failed for %s", sid)
        await db.commit()

    return {"ok": True, "affected": affected}


@router.post("", response_model=ServerResponse)
async def create_server(
    data: ServerCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    # One license node, unless linked to a device that already holds one.
    if await license_capacity.server_needs_node(db, data.device_id):
        await license_capacity.ensure_can_add(db)
    row = (await db.execute(
        text("""INSERT INTO servers (display_name, hostname, fqdn, primary_ip, site_id, device_id,
                                      os_type, collection_mode, environment, owner, description,
                                      tags, windows_credential_id, snmp_credential_id, ncm_credential_id, created_by)
                VALUES (:dn, :hn, :fqdn, :ip, :site, :dev,
                        :os, :cm, :env, :own, :desc,
                        COALESCE(:tags, '[]'::jsonb), :wcred, :scred, :ncred, :cb)
                RETURNING *"""),
        {
            "dn": data.display_name, "hn": data.hostname, "fqdn": data.fqdn,
            "ip": data.primary_ip, "site": data.site_id, "dev": data.device_id,
            "os": data.os_type, "cm": data.collection_mode,
            "env": data.environment, "own": data.owner, "desc": data.description,
            "tags": json.dumps(data.tags or []),
            "wcred": data.windows_credential_id,
            "scred": data.snmp_credential_id,
            "ncred": data.ncm_credential_id,
            "cb": user.id,
        },
    )).mappings().first()
    await db.commit()
    return _server_row_to_response(dict(row))


@router.get("/{server_id}", response_model=ServerResponse)
async def get_server(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    row = (await db.execute(
        text("""SELECT s.*, st.name AS site_name,
                       a.id AS agent_id, a.status AS agent_status, a.version AS agent_version,
                       a.last_heartbeat_at AS agent_last_heartbeat_at,
                       a.last_metric_at AS agent_last_metric_at,
                       a.clock_skew_s AS agent_clock_skew_s,
                       a.clock_skew_at AS agent_clock_skew_at,
                       a.capabilities AS agent_capabilities
                FROM servers s
                LEFT JOIN sites st ON st.id = s.site_id
                LEFT JOIN LATERAL (
                    SELECT id, status, version, last_heartbeat_at, last_metric_at,
                           clock_skew_s, clock_skew_at, capabilities
                    FROM agents
                    WHERE server_id = s.id
                    ORDER BY last_heartbeat_at DESC NULLS LAST LIMIT 1
                ) a ON TRUE
                WHERE s.id = :id"""),
        {"id": server_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Server not found")
    if not scoping.entity_visible(row["tags"], await scoping.visible_tags(db, user)):
        # 404, not 403: out-of-scope ids must not be confirmable.
        raise HTTPException(404, "Server not found")
    from app.services import controller_recovery
    return _server_row_to_response(dict(row), await controller_recovery.load(db))


@router.patch("/{server_id}", response_model=ServerResponse)
async def update_server(
    server_id: UUID,
    data: ServerUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    sets = []
    params: dict[str, Any] = {"id": server_id}
    for field in ["display_name", "hostname", "fqdn", "primary_ip", "site_id", "device_id",
                  "os_type", "collection_mode", "status", "environment", "owner", "description",
                  "windows_credential_id", "snmp_credential_id", "ncm_credential_id"]:
        v = getattr(data, field)
        if v is not None:
            sets.append(f"{field} = :{field}")
            params[field] = v
    if data.tags is not None:
        sets.append("tags = CAST(:tags AS jsonb)")
        # Same contract as the bulk path: registry spellings only, unknown
        # labels auto-register. This PATCH used to bypass canonicalization.
        params["tags"] = json.dumps(await canonicalize_tags(db, data.tags, "servers"))
    if not sets:
        return await get_server(server_id, db, user)
    sql = f"UPDATE servers SET {', '.join(sets)}, updated_at = NOW() WHERE id = :id RETURNING *"
    row = (await db.execute(text(sql), params)).mappings().first()
    if not row:
        raise HTTPException(404, "Server not found")
    await db.commit()
    # Scope fields decide which baselines apply; refresh results so stale
    # compliance rows don't linger (and re-enabling a server re-evaluates it).
    if any(getattr(data, f) is not None for f in ("os_type", "site_id", "tags", "status")):
        from app.services.baseline_service import evaluate_server
        try:
            await evaluate_server(db, str(server_id))
        except Exception:
            logger.exception("baseline re-eval failed for %s", server_id)
            await db.rollback()
    return await get_server(server_id, db, user)


@router.delete("/{server_id}")
async def delete_server(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    # Revoke every host/APM credential while the agent-to-key provenance still
    # exists. The server FK is ON DELETE SET NULL, so relying on the server
    # delete itself would otherwise leave host keys authenticating forever and
    # APM keys enabled without their mapping row.
    agent_rows = (await db.execute(
        text("SELECT id FROM agents WHERE server_id = :id"), {"id": server_id},
    )).all()
    agent_ids = [row[0] for row in agent_rows]
    if agent_ids:
        await _revoke_agents(agent_ids, user.id, db)
    await db.execute(text("DELETE FROM agents WHERE server_id = :id"), {"id": server_id})
    res = await db.execute(text("DELETE FROM servers WHERE id = :id"), {"id": server_id})
    await db.commit()
    if res.rowcount == 0:
        raise HTTPException(404, "Server not found")
    if agent_ids:
        invalidate_ingest_key_cache()
    return {"ok": True}


@router.post("/{server_id}/decommission", response_model=ServerResponse)
async def decommission_server(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    await db.execute(
        text("UPDATE servers SET status = 'disabled', updated_at = NOW() WHERE id = :id"),
        {"id": server_id},
    )
    await db.execute(
        text("UPDATE agents SET status = 'disabled', updated_at = NOW() WHERE server_id = :id"),
        {"id": server_id},
    )
    await db.commit()
    return await get_server(server_id, db, user)


# ── Server detail companions ────────────────────────────────────────

@router.get("/{server_id}/metrics", response_model=ServerMetricsResponse)
async def server_metrics(
    server_id: UUID,
    metrics: str = Query("cpu_total_pct,memory_used_pct,network_rx_bps,network_tx_bps"),
    from_: Optional[datetime] = Query(None, alias="from"),
    to: Optional[datetime] = None,
    interval_s: int = 60,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not to:
        to = datetime.now(timezone.utc)
    if not from_:
        from_ = to - timedelta(hours=6)
    metric_list = [m.strip() for m in metrics.split(",") if m.strip()]
    series = await asyncio.to_thread(
        query_server_metrics, str(server_id), from_, to, metric_list,
    )
    return ServerMetricsResponse(
        server_id=str(server_id),
        **{"from": from_},
        to=to,
        interval_s=interval_s,
        series=series,
    )


@router.get("/{server_id}/metrics/detail")
async def server_metric_detail(
    server_id: UUID,
    from_: Optional[datetime] = Query(None, alias="from"),
    to: Optional[datetime] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """CPU, memory, disk, filesystem and network breakdowns for the detail page."""
    row = (await db.execute(
        text("SELECT tags FROM servers WHERE id = :id"), {"id": server_id},
    )).mappings().first()
    # 404, not 403: out-of-scope ids must not be confirmable.
    if not row or not scoping.entity_visible(row["tags"], await scoping.visible_tags(db, user)):
        raise HTTPException(404, "Server not found")
    to = to or datetime.now(timezone.utc)
    from_ = from_ or to - timedelta(hours=1)
    if from_ >= to:
        raise HTTPException(400, "from must be before to")
    try:
        return await asyncio.to_thread(
            query_server_metric_detail, get_clickhouse_client(), str(server_id), from_, to,
        )
    except Exception as exc:
        logger.warning("server metric detail query failed: %s", exc)
        # A store outage must not render as an idle host.
        raise HTTPException(503, "Metric store unavailable")


@router.get("/{server_id}/processes")
async def server_processes(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    freshness_s = await _server_agent_freshness_seconds(server_id, db)
    # Only return processes refreshed recently so exited processes don't show
    # as live. The floor is five minutes, while slow but valid collection and
    # upload policies get one complete collection+upload cycle of headroom.
    rows = (await db.execute(
        text("""SELECT pid, name, cmdline, user_name, cpu_pct, memory_bytes,
                       started_at, state, running, watchlisted, updated_at
                FROM server_process_inventory
                WHERE server_id = :id
                  AND updated_at >= NOW() - make_interval(secs => :ttl)
                ORDER BY cpu_pct DESC NULLS LAST LIMIT 200"""),
        {"id": server_id, "ttl": freshness_s},
    )).mappings().all()
    items = [dict(r) for r in rows]
    missing_watchlist = (await db.execute(
        text("""SELECT 0 AS pid, name, cmdline, user_name, cpu_pct, memory_bytes,
                       started_at, state, running, watchlisted, updated_at
                FROM server_process_watchlist_inventory
                WHERE server_id = :id
                  AND updated_at >= NOW() - make_interval(secs => :ttl)
                ORDER BY name"""),
        {"id": server_id, "ttl": freshness_s},
    )).mappings().all()
    window_minutes = max(1, (freshness_s + 59) // 60)
    if not items:
        items = await asyncio.to_thread(
            query_latest_process_snapshot,
            str(server_id),
            window_minutes=window_minutes,
        )
    # PostgreSQL's explicit missing-watchlist snapshot is authoritative over a
    # still-in-window ClickHouse running sample for the same process name.
    for missing in missing_watchlist:
        missing_item = dict(missing)
        name = str(missing_item.get("name") or "").casefold()
        items = [
            item for item in items
            if str(item.get("name") or "").casefold() != name
        ]
        items.append(missing_item)
    memory_total = await asyncio.to_thread(
        query_server_memory_total,
        str(server_id),
        window_minutes=window_minutes,
    )
    if not memory_total:
        memory_row = (await db.execute(
            text("SELECT memory_total_bytes FROM servers WHERE id = :id"),
            {"id": server_id},
        )).first()
        memory_total = int(memory_row[0] or 0) if memory_row else 0
    return {
        "items": items,
        "mem_total_bytes": memory_total,
    }


@router.get("/{server_id}/processes/history", response_model=ServerMetricsResponse)
async def server_process_history(
    server_id: UUID,
    name: str = Query(..., min_length=1, max_length=255),
    from_: Optional[datetime] = Query(None, alias="from"),
    to: Optional[datetime] = None,
    interval_s: int = 60,
    user: User = Depends(get_current_user),
):
    """CPU/memory trend for all processes sharing a name (aggregated, PID-agnostic)."""
    if not to:
        to = datetime.now(timezone.utc)
    if not from_:
        from_ = to - timedelta(hours=6)
    series = await asyncio.to_thread(
        query_process_history, str(server_id), name, from_, to,
    )
    return ServerMetricsResponse(
        server_id=str(server_id),
        **{"from": from_},
        to=to,
        interval_s=interval_s,
        series=series,
    )


@router.get("/{server_id}/services")
async def server_services(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    freshness_s = await _server_agent_freshness_seconds(
        server_id, db, minimum_seconds=900,
    )
    rows = (await db.execute(
        text("""SELECT service_name, display_name, start_mode, state, pid, description,
                       updated_at,
                       updated_at < NOW() - make_interval(secs => :ttl) AS is_stale
                FROM server_service_inventory
                WHERE server_id = :id
                ORDER BY service_name"""),
        {"id": server_id, "ttl": freshness_s},
    )).mappings().all()
    return {"items": [dict(r) for r in rows]}


@router.get("/{server_id}/filesystems")
async def server_filesystems(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    freshness_s = await _server_agent_freshness_seconds(
        server_id, db, minimum_seconds=900,
    )
    rows = (await db.execute(
        text(f"""SELECT mount, fs_type, device, total_bytes, used_bytes, free_bytes,
                        used_pct, updated_at,
                        updated_at < NOW() - make_interval(secs => :ttl) AS is_stale
                 FROM server_filesystem_inventory
                 WHERE server_id = :id
                   AND {pg_capacity_filter()}
                 ORDER BY mount"""),
        {"id": server_id, "ttl": freshness_s},
    )).mappings().all()
    return {"items": [dict(r) for r in rows]}


@router.get("/{server_id}/network")
async def server_network(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    rows = (await db.execute(
        text("""SELECT if_name, mac_address, ip_addresses, speed_mbps, is_up, mtu, updated_at
                FROM server_network_interface_inventory
                WHERE server_id = :id
                ORDER BY if_name"""),
        {"id": server_id},
    )).mappings().all()
    return {"items": [dict(r) for r in rows]}


async def _require_event_server(db, server_id, user):
    head = (await db.execute(text("SELECT tags FROM servers WHERE id=:sid"), {"sid":server_id})).mappings().first()
    if not head or not scoping.entity_visible(head["tags"], await scoping.visible_tags(db,user)):
        raise HTTPException(404,"Server not found")


def _event_window(hours, from_, to):
    if (from_ is None) != (to is None):
        raise HTTPException(422,"Provide both from and to")
    end = (to.replace(tzinfo=timezone.utc) if to and to.tzinfo is None else to) or datetime.now(timezone.utc)
    start = (from_.replace(tzinfo=timezone.utc) if from_ and from_.tzinfo is None else from_) or end-timedelta(hours=hours)
    if start>=end or end-start>timedelta(days=31):
        raise HTTPException(422,"Event window must be positive and at most 31 days")
    return start,end


@router.get("/{server_id}/event-groups")
async def server_event_groups(server_id: UUID, hours: int=Query(24,ge=1,le=744),
    from_: Optional[datetime]=Query(None,alias="from"),to: Optional[datetime]=None,
    level: Optional[str]=Query(None,pattern="^(critical|error|warning|information|verbose|audit)$"),
    channel: Optional[str]=Query(None,max_length=128),search: str=Query("",max_length=256),
    limit: int=Query(50,ge=1,le=100),offset: int=Query(0,ge=0,le=100000),
    db: AsyncSession=Depends(get_db),user: User=Depends(get_current_user)):
    await _require_event_server(db,server_id,user)
    start,end=_event_window(hours,from_,to)
    from app.core.database import get_ch_client
    from app.services.server_event_service import query_groups
    try:
        result=await asyncio.to_thread(lambda:query_groups(get_ch_client(),str(server_id),start,end,
            level=level,channel=channel,search=search,limit=limit,offset=offset))
    except Exception as exc:
        logger.warning("grouped event query failed: %s",type(exc).__name__)
        raise HTTPException(503,"Event detail store unavailable") from exc
    state=(await db.execute(text("SELECT checked_at,received_at,gap_at,status FROM server_event_collection WHERE server_id=:sid"),
                            {"sid":server_id})).mappings().first()
    agent=(await db.execute(text("SELECT version,platform,capabilities FROM agents WHERE server_id=:sid AND status<>'disabled' ORDER BY last_heartbeat_at DESC NULLS LAST LIMIT 1"),
                            {"sid":server_id})).mappings().first()
    result.update({"collection":dict(state) if state else None,"agent_version":agent["version"] if agent else None,
                   "details_capable":bool(agent and agent["platform"]=="windows" and "event_details_v1" in (agent["capabilities"] or [])),
                   "from":start,"to":end})
    return result


@router.get("/{server_id}/event-groups/{group_key}")
async def server_event_occurrences(server_id: UUID,group_key: str,hours: int=Query(24,ge=1,le=744),
    from_: Optional[datetime]=Query(None,alias="from"),to: Optional[datetime]=None,
    limit: int=Query(25,ge=1,le=100),offset: int=Query(0,ge=0,le=100000),
    db: AsyncSession=Depends(get_db),user: User=Depends(get_current_user)):
    await _require_event_server(db,server_id,user)
    if not re.fullmatch(r"[a-f0-9]{64}",group_key):raise HTTPException(422,"Invalid event group")
    start,end=_event_window(hours,from_,to)
    from app.core.database import get_ch_client
    from app.services.server_event_service import query_occurrences
    try:
        return await asyncio.to_thread(lambda:query_occurrences(get_ch_client(),str(server_id),group_key,start,end,limit,offset))
    except Exception as exc:
        raise HTTPException(503,"Event detail store unavailable") from exc


@router.get("/{server_id}/events")
async def server_events(
    server_id: UUID,
    limit: int = Query(200, ge=1, le=1000),
    hours: int = Query(24, ge=1, le=720),
    from_: Optional[datetime] = Query(None, alias="from"),
    to: Optional[datetime] = None,
    level: Optional[str] = Query(None, regex="^(critical|error|warning|information|verbose)$"),
    include_empty: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return Event Log summary aggregated from ClickHouse.

    The window is ``from``/``to`` when both are given (the page's time range,
    custom ranges included), else the last ``hours``."""
    from app.core.database import get_ch_client
    if from_ is not None and to is not None:
        start = from_ if from_.tzinfo else from_.replace(tzinfo=timezone.utc)
        end = to if to.tzinfo else to.replace(tzinfo=timezone.utc)
        if start >= end:
            raise HTTPException(422, "from must be before to")
        if end - start > timedelta(days=31):
            raise HTTPException(422, "The event log window is at most 31 days")
        window = "timestamp >= %(t0)s AND timestamp < %(t1)s"
        params: dict[str, Any] = {
            "t0": start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "t1": end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }
        hours = max(1, round((end - start).total_seconds() / 3600))
    else:
        window = "timestamp >= now() - INTERVAL %(hrs)s HOUR"
        params = {"hrs": hours}
    conditions = ["server_id = %(sid)s", window]
    params.update({"sid": str(server_id), "lim": limit})
    if not include_empty:
        conditions.append("event_count > 0")
    if level:
        conditions.append("level = %(lvl)s")
        params["lvl"] = level

    def _query_events():
        client = get_ch_client()
        res = client.query(
            f"""SELECT timestamp, log_name, level, event_count
                FROM zenplus.host_event_log_summary
                WHERE {' AND '.join(conditions)}
                ORDER BY timestamp DESC LIMIT %(lim)s""",
            parameters=params,
        ).result_rows
        checked = client.query(
            f"""SELECT DISTINCT log_name FROM zenplus.host_event_log_summary
               WHERE server_id = %(sid)s AND {window}""",
            parameters=params,
        ).result_rows
        return res, checked

    try:
        res, checked = await asyncio.to_thread(_query_events)
        items = [{"timestamp": r[0], "log_name": r[1], "level": r[2], "count": int(r[3])} for r in res]
    except Exception as exc:
        logger.warning("event log query failed: %s", exc)
        # A store outage must not render as a clean host.
        raise HTTPException(503, f"Event log store unavailable: {exc}")
    return {"items": items, "channels": sorted(r[0] for r in checked),
            "hours": hours, "truncated": len(items) >= limit}


_EXEC_AGENT_SQL = """
SELECT a.platform, a.capabilities, COALESCE(p.cardinality_limits, fb.cardinality_limits) AS cardinality_limits,
       a.file_integrity_status, a.file_integrity_status_at
FROM agents a
LEFT JOIN agent_policies p ON p.id = a.policy_id
LEFT JOIN agent_policies fb ON p.id IS NULL
     AND fb.name = CASE WHEN a.platform = 'windows' THEN 'Windows Baseline' ELSE 'Linux Baseline' END
WHERE a.server_id = :id AND a.revoked_at IS NULL
ORDER BY (a.status = 'disabled'), a.last_heartbeat_at DESC NULLS LAST
LIMIT 1
"""


@router.get("/{server_id}/process-executions")
async def server_process_executions(
    server_id: UUID,
    hours: int = Query(24, ge=1, le=720),
    action: Optional[str] = Query(None, pattern="^(start|exit)$"),
    image: Optional[str] = Query(None, max_length=256),
    account: Optional[str] = Query(None, max_length=256),
    sha256: Optional[str] = Query(None, pattern="^[0-9a-fA-F]{64}$"),
    limit: int = Query(500, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """The server's process execution record (docs/process-execution-record.md).
    Filters match the image name, account or SHA-256, never command-line
    text. A masked command line is returned only to administrators."""
    from app.core.database import get_ch_client
    from app.core.security import user_is_full_admin
    from app.services import process_executions as px

    head = (await db.execute(text("SELECT tags FROM servers WHERE id = :id"), {"id": server_id})).mappings().first()
    if not head or not scoping.entity_visible(head["tags"], await scoping.visible_tags(db, user)):
        raise HTTPException(404, "Server not found")
    agent = (await db.execute(text(_EXEC_AGENT_SQL), {"id": server_id})).mappings().first()
    caps = agent["capabilities"] if agent else []
    if isinstance(caps, str):
        caps = json.loads(caps or "[]")
    limits = agent["cardinality_limits"] if agent else {}
    if isinstance(limits, str):
        limits = json.loads(limits or "{}")
    policy = px.policy_of(limits)
    if not agent or agent["platform"] != "windows":
        record = "not_windows"
    elif px.CAPABILITY not in (caps or []):
        record = "unsupported"
    else:
        record = "on" if policy["enabled"] else "off"
    since, until = px.window(hours)
    sql, params = px.query_sql(action=action, image=image, user=account, sha256=sha256)
    params.update({"server_id": str(server_id), "since": since.replace(tzinfo=None),
                   "until": until.replace(tzinfo=None), "limit": limit})

    def _query():
        client = get_ch_client()
        res = client.query(sql, parameters=params)
        return [dict(zip(res.column_names, row)) for row in res.result_rows]

    try:
        rows = await asyncio.to_thread(_query)
    except Exception as exc:
        logger.warning("process execution query failed: %s", exc)
        raise HTTPException(503, "Process execution store unavailable") from exc
    admin = await user_is_full_admin(db, user)
    return {"items": px.present(px.link_parents(rows), admin=admin), "hours": hours,
            "truncated": len(rows) >= limit, "record": record,
            "policy": {k: policy[k] for k in ("enabled", "sources", "exits", "command_line", "hash")},
            "command_lines_visible": admin}


@router.get("/{server_id}/file-events")
async def server_file_events(
    server_id: UUID,
    hours: int = Query(24, ge=1, le=2160),
    action: Optional[str] = Query(None, pattern="^(created|modified|renamed|deleted|permissions_changed)$"),
    path: Optional[str] = Query(None, max_length=256),
    sha256: Optional[str] = Query(None, pattern="^[0-9a-fA-F]{64}$"),
    limit: int = Query(500, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """Changes in the server's watched folders (docs/file-integrity.md), with
    the agent's last folder status. Never file content."""
    from app.core.database import get_ch_client
    from app.services import file_integrity as fi

    head = (await db.execute(text("SELECT tags FROM servers WHERE id = :id"), {"id": server_id})).mappings().first()
    if not head or not scoping.entity_visible(head["tags"], await scoping.visible_tags(db, user)):
        raise HTTPException(404, "Server not found")
    agent = (await db.execute(text(_EXEC_AGENT_SQL), {"id": server_id})).mappings().first()
    caps = agent["capabilities"] if agent else []
    if isinstance(caps, str):
        caps = json.loads(caps or "[]")
    limits = agent["cardinality_limits"] if agent else {}
    if isinstance(limits, str):
        limits = json.loads(limits or "{}")
    policy = fi.policy_of(limits)
    if not agent or agent["platform"] != "windows":
        state = "not_windows"
    elif fi.CAPABILITY not in (caps or []):
        state = "unsupported"
    else:
        state = "on" if policy["enabled"] else "off"
    status = agent["file_integrity_status"] if agent else None
    if isinstance(status, str):
        status = json.loads(status or "null")
    status_at = agent["file_integrity_status_at"] if agent else None
    since, until = fi.window(hours)
    sql, params = fi.query_sql(action=action, path=path, sha256=sha256)
    params.update({"server_id": str(server_id), "since": since.replace(tzinfo=None),
                   "until": until.replace(tzinfo=None), "limit": limit})

    def _query():
        client = get_ch_client()
        res = client.query(sql, parameters=params)
        return [dict(zip(res.column_names, row)) for row in res.result_rows]

    try:
        rows = await asyncio.to_thread(_query)
    except Exception as exc:
        logger.warning("file event query failed: %s", exc)
        raise HTTPException(503, "File change store unavailable") from exc
    return {"items": fi.present(rows), "hours": hours, "truncated": len(rows) >= limit, "monitoring": state,
            "policy": {"paths": policy["paths"], "exclude": policy["exclude"]},
            "status": status, "status_at": status_at.isoformat() if status_at else None}


@router.get("/{server_id}/timeline")
async def server_timeline(
    server_id: UUID,
    hours: Optional[int] = Query(None, ge=1, le=2160),
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    sources: Optional[str] = Query(None, max_length=200),
    limit: int = Query(500, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """One time-ordered view of the server (docs/server-timeline.md):
    executions, file changes, Windows events, service, software and update
    changes, restarts and alerts, each with its original and receipt time and
    the agent's clock offset. Never command-line text."""
    from app.core.security import user_has_permission
    from app.services import fleet_search
    from app.services import server_timeline as tl

    head = (await db.execute(text("SELECT tags FROM servers WHERE id = :id"), {"id": server_id})).mappings().first()
    if not head or not scoping.entity_visible(head["tags"], await scoping.visible_tags(db, user)):
        raise HTTPException(404, "Server not found")
    try:
        wanted = tl.parse_sources(sources)
        start, end = tl.window(hours=hours, since=since, until=until, max_hours=await fleet_search.max_hours(db))
    except tl.TimelineError as exc:
        raise HTTPException(422, str(exc)) from exc
    return await tl.build(db, str(server_id), since=start, until=end, sources=wanted, limit=limit,
                          can_view_alerts=await user_has_permission(db, user, "alerts.view"))


@router.get("/{server_id}/software")
async def server_software(
    server_id: UUID,
    limit: int = Query(5000, ge=1, le=20000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # The server must exist and be visible to the caller, exactly as GET /servers/{id} decides: an unknown id and a server
    # outside the caller's tag scope answer the same 404 (RG-05 / F6: a scoped user could read the package list of any
    # server whose id they knew, and an unknown id answered 200 with an empty list).
    head = (await db.execute(
        text("SELECT tags, software_truncated FROM servers WHERE id = :id"), {"id": server_id},
    )).mappings().first()
    if not head or not scoping.entity_visible(head["tags"], await scoping.visible_tags(db, user)):
        raise HTTPException(404, "Server not found")
    # product_key is the stored name_key (the Inventory catalog's product address, null while a row is
    # not yet normalised) and category the normaliser's category; both let the Software tab link a
    # package to /inventory/software/<product_key>.
    rows = (await db.execute(
        text("""SELECT package_name, version, vendor, install_date, updated_at,
                       name_key AS product_key, category
                FROM server_software_inventory
                WHERE server_id = :id
                ORDER BY lower(package_name)
                LIMIT :lim"""),
        {"id": server_id, "lim": limit},
    )).mappings().all()
    total = (await db.execute(
        text("SELECT COUNT(*) FROM server_software_inventory WHERE server_id = :id"),
        {"id": server_id},
    )).scalar_one()
    # `truncated`: this response is cut at `limit`. `agent_truncated`: the agent itself stopped listing at
    # its cap (servers.software_truncated), so the stored list is incomplete however large `limit` is.
    return {"items": [dict(r) for r in rows], "total": int(total),
            "truncated": int(total) > len(rows), "agent_truncated": bool(head["software_truncated"])}


@router.get("/{server_id}/compliance")
async def server_compliance(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Baseline evaluation results for one server, violations first."""
    # Only baselines that currently apply to this server: results can outlive
    # a rescope/disable/tag edit until the next evaluation, and showing them
    # contradicts the Baselines page.
    rows = (await db.execute(
        text("""SELECT res.rule_id, res.baseline_id, res.status, res.found_package,
                       res.found_version, res.expected, res.severity,
                       res.first_failed_at, res.evaluated_at,
                       b.name AS baseline_name,
                       br.rule_type, br.package_match, br.match_type, br.min_version, br.notes,
                       b.enabled AS _b_enabled, b.os_type AS _b_os_type,
                       b.site_id AS _b_site_id, b.match_tags AS _b_match_tags,
                       s.os_type AS _s_os_type, s.site_id AS _s_site_id,
                       s.tags AS _s_tags, s.status AS _s_status
                FROM server_baseline_results res
                JOIN software_baselines b ON b.id = res.baseline_id
                JOIN software_baseline_rules br ON br.id = res.rule_id
                JOIN servers s ON s.id = res.server_id
                WHERE res.server_id = :sid
                ORDER BY (res.status = 'compliant'), b.name, br.package_match"""),
        {"sid": server_id},
    )).mappings().all()
    from app.services.baseline_service import baseline_in_scope
    items = []
    for r in rows:
        r = dict(r)
        baseline = {"enabled": r.pop("_b_enabled"), "os_type": r.pop("_b_os_type"),
                    "site_id": r.pop("_b_site_id"), "match_tags": r.pop("_b_match_tags")}
        server = {"os_type": r.pop("_s_os_type"), "site_id": r.pop("_s_site_id"),
                  "tags": r.pop("_s_tags"), "status": r.pop("_s_status")}
        if baseline_in_scope(baseline, server):
            items.append(r)
    summary = {"total": len(items), "compliant": 0, "missing": 0, "outdated": 0, "prohibited": 0}
    for it in items:
        summary[it["status"]] = summary.get(it["status"], 0) + 1
    return {"items": items, "summary": summary}


@router.post("/{server_id}/evaluate-baselines")
async def server_evaluate_baselines(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    from app.services.baseline_service import evaluate_server
    summary = await evaluate_server(db, str(server_id))
    return {"ok": True, **summary}


@router.get("/{server_id}/commands")
async def server_commands(
    server_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Command history across this server's agents (for the Agent tab)."""
    rows = (await db.execute(
        text("""SELECT c.id, c.command, c.params, c.status, c.created_at, c.sent_at,
                       c.completed_at, c.expires_at,
                       r.success, r.error_message,
                       u.username AS requested_by_name
                FROM agent_commands c
                JOIN agents a ON a.id = c.agent_id
                LEFT JOIN agent_command_results r ON r.command_id = c.id
                LEFT JOIN users u ON u.id = c.requested_by
                WHERE a.server_id = :sid
                ORDER BY c.created_at DESC
                LIMIT :lim"""),
        {"sid": server_id, "lim": limit},
    )).mappings().all()
    items = [dict(r) for r in rows]
    for item in items:
        if item["command"] == "file_check" and isinstance(item.get("params"), dict):
            # Paths and indicators are shown only in the administrators' File
            # check tab, never in the command history.
            item["params"] = {"file_check_id": item["params"].get("file_check_id")}
    return {"items": items}


@router.get("/{server_id}/agent")
async def server_agent(
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    row = (await db.execute(
        text("""SELECT a.*, p.name AS policy_name, st.name AS site_name,
                       EXISTS (
                           SELECT 1 FROM agent_apm_credentials credential
                           JOIN apm_ingest_keys ingest_key
                             ON ingest_key.id = credential.key_id
                           WHERE credential.agent_id = a.id
                             AND ingest_key.enabled = TRUE
                             AND ingest_key.revoked_at IS NULL
                       ) AS apm_credential_bound
                FROM agents a
                LEFT JOIN agent_policies p ON p.id = a.policy_id
                LEFT JOIN sites st ON st.id = a.site_id
                WHERE a.server_id = :sid
                ORDER BY a.last_heartbeat_at DESC NULLS LAST LIMIT 1"""),
        {"sid": server_id},
    )).mappings().first()
    if not row:
        return None
    return await _agent_response_detail(db, dict(row))


async def _agent_response_detail(db: AsyncSession, row: dict) -> AgentResponse:
    """One agent with its version state and its server's collection health."""
    latest = await agent_collection.latest_versions(db)
    collectors: list[dict] = []
    if row.get("server_id"):
        sid = str(row["server_id"])
        collectors = (await agent_collection.assess_servers(db, [sid])).get(sid, [])
    return _agent_response(row, latest=latest, collectors=collectors)


def _agent_response(row: dict, *, latest: Optional[dict[str, str]] = None,
                    collectors: Optional[list[dict]] = None) -> AgentResponse:
    """One agent. ``latest`` ({platform: newest stable package}) fills the
    version state, ``collectors`` the collection health of its server."""
    tags = row.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except Exception:
            tags = []
    return AgentResponse(
        id=str(row["id"]),
        server_id=str(row["server_id"]) if row.get("server_id") else None,
        server_name=row.get("server_name"),
        site_id=str(row["site_id"]) if row.get("site_id") else None,
        site_name=row.get("site_name"),
        agent_uid=row["agent_uid"],
        hostname=row.get("hostname"),
        platform=row["platform"],
        version=row.get("version"),
        status=row["status"],
        api_key_prefix=row.get("api_key_prefix"),
        authorization_state=(
            "revoked" if row.get("revoked_at") is not None
            else "authorized" if row.get("authorized_at") is not None or row.get("api_key_hash")
            else "pending"
        ),
        authorization_source=row.get("authorization_source"),
        enrollment_token_prefix=row.get("enrollment_token_prefix"),
        authorized_at=row.get("authorized_at"),
        revoked_at=row.get("revoked_at"),
        registration_conflict=row.get("pending_conflict_secret_hash") is not None,
        registration_conflict_revision=(
            str(row["registration_conflict_revision"])
            if row.get("registration_conflict_revision") else None
        ),
        registration_conflict_at=row.get("registration_conflict_at"),
        registration_conflict_ip=(
            str(row["registration_conflict_ip"])
            if row.get("registration_conflict_ip") else None
        ),
        registration_conflict_attempts=row.get("registration_conflict_attempts") or 0,
        registration_conflict_install_id=row.get("registration_conflict_install_id"),
        registration_conflict_hostname=row.get("registration_conflict_hostname"),
        registration_conflict_version=row.get("registration_conflict_version"),
        clone_of_agent_id=str(row["clone_of_agent_id"]) if row.get("clone_of_agent_id") else None,
        clone_of_hostname=row.get("clone_of_hostname"),
        last_heartbeat_at=row.get("last_heartbeat_at"),
        last_metric_at=row.get("last_metric_at"),
        last_config_hash=row.get("last_config_hash"),
        queue_depth=row.get("queue_depth") or 0,
        spool_bytes=row.get("spool_bytes") or 0,
        clock_skew_s=row.get("clock_skew_s") or 0,
        update_ring=row["update_ring"],
        desired_version=row.get("desired_version"),
        current_version=row.get("current_version"),
        certificate_expires_at=row.get("certificate_expires_at"),
        last_ip=str(row["last_ip"]) if row.get("last_ip") else None,
        policy_id=str(row["policy_id"]) if row.get("policy_id") else None,
        policy_name=row.get("policy_name"),
        config_apply_error=row.get("config_apply_error"),
        capabilities=[str(v) for v in _json_list(row.get("capabilities"))],
        apm_status=_apm_status_with_binding(row),
        update_status=_json_object(row.get("update_status")),
        package_flavor=row.get("package_flavor"),
        monitoring_profile=row.get("monitoring_profile"),
        tags=list(tags) if isinstance(tags, (list, tuple)) else [],
        clock_skew_at=row.get("clock_skew_at"),
        enrolling_since=row.get("enrolling_since"),
        enrolment_stalled=agent_collection.is_enrolment_stalled(row),
        version_state=agent_collection.version_state(row.get("platform"), row.get("version"), latest or {}),
        latest_version=(latest or {}).get(row.get("platform") or ""),
        collectors=collectors or [],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ── Install token flow ──────────────────────────────────────────────

# ── On-demand network flow capture ──────────────────────────────────
#
# Connection-level flow accounting, not packet capture: the agent samples the
# OS connection table for a bounded window and streams what it saw. No
# payloads are ever collected. Flows go to ClickHouse; this table holds the
# control record so the UI can follow a run in progress.

CAPTURE_MAX_DURATION_S = 3600
CAPTURE_AGENT_HEARTBEAT_MAX_AGE_S = 120
CAPABILITY_MIN_AGENT_VERSION = {
    "network_capture_v1": (1, 2, 0),
    "capture_stop_v1": (1, 3, 0),
    "interface_traffic_v1": (1, 3, 0),
}


def _semver_tuple(value: Any) -> tuple[int, int, int]:
    match = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)", str(value or ""))
    if not match:
        return (0, 0, 0)
    return tuple(int(part) for part in match.groups())


def _agent_supports(agent: dict, capability: str) -> bool:
    """Prefer explicit capability advertisement, with legacy semver fallback."""
    capabilities = {str(v).strip().lower() for v in _json_list(agent.get("capabilities"))}
    if capabilities:
        return capability in capabilities
    minimum = CAPABILITY_MIN_AGENT_VERSION.get(capability)
    return bool(minimum and _semver_tuple(agent.get("version")) >= minimum)


class NetworkCaptureStart(BaseModel):
    duration_s: int = Field(300, ge=30, le=CAPTURE_MAX_DURATION_S)
    interface: Optional[str] = Field(None, max_length=255)
    sample_interval_s: int = Field(2, ge=1, le=30)
    max_flows: int = Field(5000, ge=100, le=10000)
    retention_s: int = Field(
        CAPTURE_RETENTION_S,
        ge=CAPTURE_RETENTION_MIN_S,
        le=CAPTURE_RETENTION_MAX_S,
    )


async def _authorize_agents(ids: list[UUID], user_id: UUID, db: AsyncSession) -> int:
    # An approved agent without a server row creates one on its next poll
    # (agents._ensure_pending_server), unless an unowned row has its hostname.
    # Refuse the approval here, where the admin sees why, rather than leaving
    # an approved agent whose enrollment is refused.
    new_servers = (await db.execute(
        text("""SELECT COUNT(*) FROM agents a
                WHERE a.id = ANY(:ids)
                  AND a.server_id IS NULL
                  AND a.authorized_at IS NULL
                  AND a.pending_conflict_secret_hash IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM servers s
                      WHERE s.hostname = a.hostname
                        AND NOT EXISTS (SELECT 1 FROM agents o
                                         WHERE o.server_id = s.id AND o.id <> a.id))"""),
        {"ids": ids},
    )).scalar() or 0
    if new_servers:
        await license_capacity.ensure_can_add(db, int(new_servers))
    result = await db.execute(
        text("""UPDATE agents SET
                  authorized_at = NOW(), authorized_by = :user,
                  revoked_at = NULL, revoked_by = NULL,
                  authorization_source = 'admin',
                  status = 'enrolling', updated_at = NOW()
                WHERE id = ANY(:ids)
                  AND pending_conflict_secret_hash IS NULL
                RETURNING id"""),
        {"ids": ids, "user": user_id},
    )
    return len(result.fetchall())


async def _revoke_agents(ids: list[UUID], user_id: UUID, db: AsyncSession) -> int:
    # Revoke the APM key first while its provenance mapping is still present.
    await db.execute(
        text("""UPDATE apm_ingest_keys AS key SET
                  enabled = FALSE, revoked_at = NOW(), rotated_at = NOW()
                FROM agent_apm_credentials AS credential
                WHERE credential.key_id = key.id
                  AND credential.agent_id = ANY(:ids)
                  AND key.revoked_at IS NULL"""),
        {"ids": ids},
    )
    await db.execute(
        text("DELETE FROM agent_apm_credentials WHERE agent_id = ANY(:ids)"),
        {"ids": ids},
    )
    result = await db.execute(
        text("""UPDATE agents SET
                  api_key_hash = NULL, api_key_prefix = NULL,
                  revoked_at = NOW(), revoked_by = :user,
                  status = 'disabled', updated_at = NOW()
                WHERE id = ANY(:ids)
                RETURNING id"""),
        {"ids": ids, "user": user_id},
    )
    return len(result.fetchall())


@router.post("/{server_id}/network-capture")
async def start_network_capture(
    server_id: UUID,
    data: NetworkCaptureStart,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Queue a capture on this server's agent."""
    interface = data.interface.strip() if data.interface else None
    if interface == "":
        interface = None
    agent = (await db.execute(
        text("""SELECT id, status, version, capabilities, last_heartbeat_at
                FROM agents WHERE server_id = :sid
                ORDER BY last_heartbeat_at DESC NULLS LAST LIMIT 1"""),
        {"sid": server_id},
    )).mappings().first()
    if not agent:
        raise HTTPException(404, "No agent is enrolled on this server")
    if agent["status"] != "online":
        raise HTTPException(
            409,
            f"Agent is {agent['status']}; it cannot start a capture until it checks in again",
        )
    heartbeat_at = agent.get("last_heartbeat_at")
    if heartbeat_at is None:
        raise HTTPException(409, "Agent has not sent a heartbeat yet")
    if heartbeat_at.tzinfo is None:
        heartbeat_at = heartbeat_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - heartbeat_at > timedelta(
        seconds=CAPTURE_AGENT_HEARTBEAT_MAX_AGE_S
    ):
        raise HTTPException(409, "Agent heartbeat is too old to start a capture safely")
    if not _agent_supports(dict(agent), "network_capture_v1"):
        raise HTTPException(
            409,
            "Agent does not advertise network_capture_v1; upgrade the host agent first",
        )

    # One at a time per server: the agent refuses a second concurrent run, and
    # a queued-but-unstarted capture would otherwise pile up behind it.
    active = (await db.execute(
        text("""SELECT id FROM network_captures
                WHERE server_id = :sid AND status IN ('queued','running','stopping') LIMIT 1"""),
        {"sid": server_id},
    )).first()
    if active:
        raise HTTPException(409, "A capture is already running on this server")

    try:
        row = (await db.execute(
            text("""INSERT INTO network_captures
                      (server_id, agent_id, status, interface, duration_s,
                       sample_interval_s, retention_s, requested_by)
                    VALUES (:sid, :aid, 'queued', :iface, :dur, :si, :ret, :uid)
                    RETURNING id, requested_at"""),
            {"sid": server_id, "aid": agent["id"], "iface": interface,
             "dur": data.duration_s, "si": data.sample_interval_s,
             "ret": data.retention_s, "uid": user.id},
        )).first()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "A capture is already active on this server")
    capture_id = str(row[0])

    await db.execute(
        text("""INSERT INTO agent_commands
                  (agent_id, command, params, expires_at, requested_by)
                VALUES (:aid, 'start_network_capture', :p,
                        NOW() + make_interval(secs => :ttl), :uid)"""),
        {"aid": agent["id"], "uid": user.id, "ttl": CAPTURE_COMMAND_TTL_S,
         "p": json.dumps({
            "capture_id": capture_id,
            "duration_s": data.duration_s,
            "sample_interval_s": data.sample_interval_s,
            "interface": interface or "",
            "max_flows": data.max_flows,
        })},
    )
    await db.commit()
    logger.info("network capture %s queued for server=%s by user=%s",
                capture_id, server_id, user.id)
    return {"id": capture_id, "status": "queued", "duration_s": data.duration_s,
            "retention_s": data.retention_s, "purge_after": None,
            "requested_at": row[1],
            "detail": "The agent starts the capture on its next command poll (within ~30s)."}


@router.get("/{server_id}/network-captures")
async def list_network_captures(
    server_id: UUID,
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    rows = (await db.execute(
        text("""SELECT c.*, u.username AS requested_by_name
                FROM network_captures c
                LEFT JOIN users u ON u.id = c.requested_by
                WHERE c.server_id = :sid
                ORDER BY c.requested_at DESC LIMIT :lim"""),
        {"sid": server_id, "lim": limit},
    )).mappings().all()
    return {"items": [dict(r) | {"id": str(r["id"]),
                                 "server_id": str(r["server_id"]),
                                 "agent_id": str(r["agent_id"]) if r["agent_id"] else None,
                                 "requested_by": None,
                                 "archived": r.get("archived_at") is not None}
                      for r in rows]}


@router.post("/network-captures/{capture_id}/archive")
async def archive_network_capture(
    capture_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Retain a capture until an operator unarchives or purges it."""
    row = (await db.execute(
        text("""SELECT id, status, retention_s, archived_at, purge_after
                FROM network_captures WHERE id = :id FOR UPDATE"""),
        {"id": capture_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Capture not found")

    archived = (await db.execute(
        text("""UPDATE network_captures SET
                  archived_at = COALESCE(archived_at, NOW()),
                  archived_by = COALESCE(archived_by, :uid),
                  purge_after = NULL,
                  updated_at = NOW()
                WHERE id = :id
                RETURNING status, retention_s, archived_at, purge_after"""),
        {"id": capture_id, "uid": user.id},
    )).mappings().first()
    await db.commit()
    return {
        "ok": True,
        "id": str(capture_id),
        "status": archived["status"],
        "retention_s": archived["retention_s"],
        "archived": True,
        "archived_at": archived["archived_at"],
        "purge_after": None,
    }


@router.post("/network-captures/{capture_id}/unarchive")
async def unarchive_network_capture(
    capture_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Resume normal retention, granting a fresh window if already terminal."""
    row = (await db.execute(
        text("""SELECT id, status, retention_s, archived_at, purge_after
                FROM network_captures WHERE id = :id FOR UPDATE"""),
        {"id": capture_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Capture not found")

    if row["archived_at"] is None:
        await db.commit()
        return {
            "ok": True,
            "id": str(capture_id),
            "status": row["status"],
            "retention_s": row["retention_s"],
            "archived": False,
            "archived_at": None,
            "purge_after": row["purge_after"],
        }

    unarchived = (await db.execute(
        text("""UPDATE network_captures SET
                  archived_at = NULL,
                  archived_by = NULL,
                  purge_after = CASE
                    WHEN status IN ('completed','failed','expired','cancelled')
                    THEN NOW() + make_interval(secs => retention_s)
                    ELSE NULL
                  END,
                  updated_at = NOW()
                WHERE id = :id
                RETURNING status, retention_s, archived_at, purge_after"""),
        {"id": capture_id},
    )).mappings().first()
    await db.commit()
    return {
        "ok": True,
        "id": str(capture_id),
        "status": unarchived["status"],
        "retention_s": unarchived["retention_s"],
        "archived": False,
        "archived_at": None,
        "purge_after": unarchived["purge_after"],
    }


@router.delete("/network-captures/{capture_id}/purge")
async def purge_network_capture(
    capture_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Permanently remove one terminal capture and all of its flow data."""
    row = (await db.execute(
        text("""SELECT id, status, archived_at
                FROM network_captures WHERE id = :id FOR UPDATE"""),
        {"id": capture_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Capture not found")
    if row["status"] in ACTIVE_CAPTURE_STATUSES:
        raise HTTPException(409, "Stop the active capture before purging it")
    if row["status"] not in TERMINAL_CAPTURE_STATUSES:
        raise HTTPException(409, f"Capture status {row['status']} cannot be purged")

    try:
        await asyncio.to_thread(delete_capture_clickhouse_data, capture_id)
    except Exception as exc:
        await db.rollback()
        logger.exception("explicit capture purge failed in ClickHouse: id=%s", capture_id)
        raise HTTPException(
            503,
            "Capture data store cleanup failed; metadata was retained for a safe retry.",
        ) from exc

    deleted = await db.execute(
        text("""DELETE FROM network_captures
                WHERE id = :id
                  AND status IN ('completed','failed','expired','cancelled')
                RETURNING id"""),
        {"id": capture_id},
    )
    if not deleted.first():
        await db.rollback()
        raise HTTPException(409, "Capture changed while it was being purged")
    await db.commit()
    return {
        "ok": True,
        "id": str(capture_id),
        "status": "purged",
        "was_archived": row["archived_at"] is not None,
    }


@router.delete("/network-captures/{capture_id}")
@router.post("/network-captures/{capture_id}/stop")
async def cancel_network_capture(
    capture_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Idempotently stop an active capture on the host agent."""
    capture = (await db.execute(
        text("""SELECT c.id, c.agent_id, c.status,
                       a.version AS agent_version,
                       a.capabilities AS agent_capabilities
                FROM network_captures c
                LEFT JOIN agents a ON a.id = c.agent_id
                WHERE c.id = :id FOR UPDATE OF c"""),
        {"id": capture_id},
    )).mappings().first()
    if not capture:
        raise HTTPException(404, "Capture not found")

    terminal = {"completed", "failed", "expired", "cancelled"}
    if capture["status"] in terminal or capture["status"] == "stopping":
        # Repeated clicks and client retries return the current state without
        # creating duplicate stop commands.
        return {"ok": True, "status": capture["status"]}

    # If start is still queued, cancelling it is sufficient and avoids sending
    # a stop for a run that never began. A sent command may already be active,
    # so it must be followed by an explicit stop command below.
    cancelled_start = (await db.execute(
        text("""UPDATE agent_commands SET
                  status = 'cancelled', completed_at = NOW()
                WHERE agent_id = :aid AND command = 'start_network_capture'
                  AND status = 'queued' AND params->>'capture_id' = :cid
                RETURNING id"""),
        {"aid": capture["agent_id"], "cid": str(capture_id)},
    )).first()
    if cancelled_start:
        await db.execute(
            text("""UPDATE network_captures SET
                      status = 'cancelled', completed_at = NOW(),
                      note = COALESCE(NULLIF(note, ''),
                                      'Capture cancelled before the agent started it.'),
                      updated_at = NOW()
                    WHERE id = :id"""),
            {"id": capture_id},
        )
        await db.commit()
        return {"ok": True, "status": "cancelled"}

    if not capture.get("agent_id"):
        await db.execute(
            text("""UPDATE network_captures SET
                      status = 'cancelled', completed_at = NOW(),
                      note = COALESCE(NULLIF(note, ''),
                                      'Capture cancelled after its agent was removed.'),
                      updated_at = NOW() WHERE id = :id"""),
            {"id": capture_id},
        )
        await db.commit()
        return {"ok": True, "status": "cancelled"}

    if not _agent_supports(
        {"version": capture.get("agent_version"),
         "capabilities": capture.get("agent_capabilities")},
        "capture_stop_v1",
    ):
        raise HTTPException(
            409,
            "This agent cannot stop a running capture on demand. The capture "
            "will end at its bounded end time; upgrade the agent for capture_stop_v1.",
        )

    await db.execute(
        text("""UPDATE network_captures SET status = 'stopping', updated_at = NOW()
                WHERE id = :id"""),
        {"id": capture_id},
    )
    await db.execute(
        text("""INSERT INTO agent_commands
                  (agent_id, command, params, expires_at, requested_by)
                VALUES (:aid, 'stop_network_capture', :params,
                        NOW() + make_interval(secs => :ttl), :uid)"""),
        {"aid": capture["agent_id"], "params": json.dumps({"capture_id": str(capture_id)}),
         "ttl": CAPTURE_STOP_COMMAND_TTL_S, "uid": user.id},
    )
    await db.commit()
    return {"ok": True, "status": "stopping"}


def _run_clickhouse_query(sql: str, parameters: dict[str, Any]) -> list:
    """Run a synchronous ClickHouse query in a worker thread."""
    from app.core.database import get_ch_client
    return get_ch_client().query(sql, parameters=parameters).result_rows


_NETWORK_FLOW_LATEST_SQL = """SELECT protocol, local_ip, local_port,
                                      remote_ip, remote_port, pid,
                                      ifNull(nullIf(argMax(direction, observed_at), ''),
                                             'unknown') AS direction,
                                      ifNull(nullIf(argMax(kind, observed_at), ''),
                                             'connection') AS kind,
                                      argMax(process_name, observed_at) AS process_name,
                                      argMax(service_name, observed_at) AS service_name,
                                      argMax(state, observed_at) AS state,
                                      argMax(bytes_sent, observed_at) AS bytes_sent,
                                      argMax(bytes_received, observed_at) AS bytes_received,
                                      argMax(bytes_known, observed_at) AS bytes_known,
                                      argMax(first_seen, observed_at) AS first_seen,
                                      argMax(last_seen, observed_at) AS last_seen,
                                      argMax(samples, observed_at) AS samples
                               FROM zenplus.host_network_flows
                               WHERE capture_id = %(cid)s
                               GROUP BY protocol, local_ip, local_port,
                                        remote_ip, remote_port, pid"""


@router.get("/network-captures/{capture_id}/flows")
async def network_capture_flows(
    capture_id: UUID,
    q: Optional[str] = Query(None, max_length=200),
    protocol: str = Query("all", pattern="^(tcp|udp|all)$"),
    direction: str = Query(
        "all", pattern="^(inbound|outbound|local|unknown|all)$"
    ),
    kind: str = Query(
        "all", pattern="^(connection|listener|endpoint|unknown|all)$"
    ),
    scope: str = Query("applications", pattern="^(applications|system|all)$"),
    bytes_known: Optional[bool] = Query(None),
    sort: str = Query("bytes_total", regex="^(bytes_total|bytes_sent|bytes_received|process_name|remote_ip|last_seen)$"),
    order: str = Query("desc", regex="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Flows for one capture, searchable by IP, port, process or service."""
    meta = (await db.execute(
        text("""SELECT id, server_id, status, flow_count, bytes_available,
                       archived_at, purge_after
                FROM network_captures WHERE id = :id"""),
        {"id": capture_id},
    )).mappings().first()
    if not meta:
        raise HTTPException(404, "Capture not found")

    # First collapse the cumulative snapshots for every connection identity.
    # Filters are deliberately applied outside that subquery: searching an
    # old process/service value must not resurrect an obsolete snapshot.
    conditions = ["1"]
    params: dict[str, Any] = {"cid": str(capture_id),
                              "lim": page_size, "off": (page - 1) * page_size}
    if protocol != "all":
        conditions.append("protocol = %(proto)s")
        params["proto"] = protocol
    if direction != "all":
        conditions.append("direction = %(direction)s")
        params["direction"] = direction
    if kind != "all":
        conditions.append("kind = %(kind)s")
        params["kind"] = kind
    if bytes_known is not None:
        conditions.append("bytes_known = %(bytes_known)s")
        params["bytes_known"] = 1 if bytes_known else 0
    # PID 0/4 and unattributed rows are OS/kernel traffic. Everything with a
    # concrete user-mode process is application traffic. This definition is
    # stable across old agents that do not yet send direction/kind.
    system_scope = "(pid <= 4 OR empty(trimBoth(process_name)))"
    if scope == "system":
        conditions.append(system_scope)
    elif scope == "applications":
        conditions.append(f"NOT {system_scope}")
    if q:
        needle = q.strip()
        # One box for the four things an operator actually searches by. Port
        # matching is exact so "443" does not also match 4430 or 14431.
        clauses = [
            "positionCaseInsensitive(local_ip, %(q)s) > 0",
            "positionCaseInsensitive(remote_ip, %(q)s) > 0",
            "positionCaseInsensitive(process_name, %(q)s) > 0",
            "positionCaseInsensitive(service_name, %(q)s) > 0",
        ]
        params["q"] = needle
        if needle.isdigit() and int(needle) <= 65535:
            clauses += ["local_port = %(qport)s", "remote_port = %(qport)s"]
            params["qport"] = int(needle)
        conditions.append("(" + " OR ".join(clauses) + ")")

    where = " AND ".join(conditions)
    sort_expr = {
        "bytes_total": "(bytes_sent + bytes_received)",
        "bytes_sent": "bytes_sent",
        "bytes_received": "bytes_received",
        "process_name": "process_name",
        "last_seen": "last_seen",
        "remote_ip": "remote_ip",
    }[sort]
    sort_direction = "DESC" if order == "desc" else "ASC"

    count_sql = f"SELECT count() FROM ({_NETWORK_FLOW_LATEST_SQL}) AS latest WHERE {where}"
    rows_sql = f"""SELECT protocol, direction, kind, local_ip, local_port,
                           remote_ip, remote_port, pid, process_name, service_name,
                           state, bytes_sent, bytes_received,
                           bytes_known, first_seen, last_seen, samples
                    FROM ({_NETWORK_FLOW_LATEST_SQL}) AS latest
                    WHERE {where}
                    ORDER BY {sort_expr} {sort_direction}
                    LIMIT %(lim)s OFFSET %(off)s"""
    try:
        count_rows, rows = await asyncio.gather(
            asyncio.to_thread(_run_clickhouse_query, count_sql, params),
            asyncio.to_thread(_run_clickhouse_query, rows_sql, params),
        )
        total = count_rows[0][0]
    except Exception as exc:
        logger.warning("network flow query failed: %s", exc)
        raise HTTPException(503, f"Flow store unavailable: {exc}")

    items = [{
        "protocol": r[0], "direction": r[1], "kind": r[2],
        "local_ip": r[3], "local_port": int(r[4]),
        "remote_ip": r[5], "remote_port": int(r[6]), "pid": int(r[7]),
        "process_name": r[8], "service_name": r[9], "state": r[10],
        "bytes_sent": int(r[11]), "bytes_received": int(r[12]),
        "bytes_known": bool(r[13]),
        "first_seen": r[14], "last_seen": r[15], "samples": int(r[16]),
        "scope": (
            "system" if int(r[7]) <= 4 or not str(r[8] or "").strip()
            else "applications"
        ),
    } for r in rows]

    return {"items": items, "total": int(total), "page": page, "page_size": page_size,
            "capture_status": meta["status"], "bytes_available": meta["bytes_available"],
            "capture": {
                "id": str(meta["id"]),
                "status": meta["status"],
                "flow_count": int(meta["flow_count"] or 0),
                "bytes_available": bool(meta["bytes_available"]),
                "archived": meta["archived_at"] is not None,
                "purge_after": meta["purge_after"],
            }}


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _interface_utilization(
    rx_bps: float,
    tx_bps: float,
    receive_speed_bps: int,
    transmit_speed_bps: int,
    fallback_rx: Optional[float] = None,
    fallback_tx: Optional[float] = None,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Compute full-duplex utilization from bit rates.

    The agent converts byte deltas to bits/sec (delta * 8 / elapsed) before
    upload. For a full-duplex link, receive and transmit share neither
    direction's capacity, so overall utilization is max(rx%, tx%), never the
    sum of both directions.
    """
    rx_util = (
        float(rx_bps) * 100.0 / receive_speed_bps
        if receive_speed_bps > 0 else fallback_rx
    )
    tx_util = (
        float(tx_bps) * 100.0 / transmit_speed_bps
        if transmit_speed_bps > 0 else fallback_tx
    )
    rx_util = min(100.0, max(0.0, float(rx_util))) if rx_util is not None else None
    tx_util = min(100.0, max(0.0, float(tx_util))) if tx_util is not None else None
    known = [float(value) for value in (rx_util, tx_util) if value is not None]
    total = max(known) if known else None
    return rx_util, tx_util, total


def _traffic_stats(samples: list[dict]) -> dict:
    if not samples:
        empty = {"rx_bps": 0.0, "tx_bps": 0.0,
                 "rx_utilization_pct": None, "tx_utilization_pct": None,
                 "utilization_pct": None}
        return {"current": dict(empty), "avg": dict(empty),
                "peak": dict(empty), "p95": dict(empty)}

    fields = ("rx_bps", "tx_bps", "rx_utilization_pct",
              "tx_utilization_pct", "utilization_pct")

    def aggregate(kind: str) -> dict:
        result: dict[str, Optional[float]] = {}
        for field in fields:
            values = [float(s[field]) for s in samples if s.get(field) is not None]
            if not values:
                result[field] = None if "utilization" in field else 0.0
            elif kind == "avg":
                result[field] = sum(values) / len(values)
            elif kind == "p95":
                result[field] = _percentile(values, 0.95)
            else:
                result[field] = max(values)
        if kind == "peak":
            result["rx_bps"] = max(
                max(float(s.get("rx_bps") or 0) for s in samples),
                max(float(s.get("peak_rx_bps") or 0) for s in samples),
            )
            result["tx_bps"] = max(
                max(float(s.get("tx_bps") or 0) for s in samples),
                max(float(s.get("peak_tx_bps") or 0) for s in samples),
            )
        return {key: round(value, 4) if value is not None else None
                for key, value in result.items()}

    current = {key: samples[-1].get(key) for key in fields}
    current.update({
        "timestamp": samples[-1]["timestamp"],
        "rx_bytes": samples[-1]["rx_bytes"],
        "tx_bytes": samples[-1]["tx_bytes"],
    })
    return {
        "current": current,
        "avg": aggregate("avg"),
        "peak": aggregate("peak"),
        "p95": aggregate("p95"),
    }


def _query_capture_traffic(capture_id: str) -> list:
    from app.core.database import get_ch_client

    return get_ch_client().query(
        """SELECT interface, argMax(interface_index, ingested_at), observed_at,
                  argMax(rx_bytes, ingested_at), argMax(tx_bytes, ingested_at),
                  argMax(rx_bps, ingested_at), argMax(tx_bps, ingested_at),
                  argMax(peak_rx_bps, ingested_at), argMax(peak_tx_bps, ingested_at),
                  argMax(link_speed_bps, ingested_at),
                  argMax(receive_link_speed_bps, ingested_at),
                  argMax(transmit_link_speed_bps, ingested_at),
                  argMax(rx_utilization_pct, ingested_at),
                  argMax(tx_utilization_pct, ingested_at)
           FROM zenplus.host_network_traffic_samples
           WHERE capture_id = %(cid)s
           GROUP BY interface, observed_at
           ORDER BY interface, observed_at
           LIMIT 250000""",
        parameters={"cid": capture_id},
    ).result_rows


@router.get("/network-captures/{capture_id}/traffic")
async def network_capture_traffic(
    capture_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Interface traffic series and current/avg/peak/p95 utilization."""
    meta = (await db.execute(
        text("""SELECT id, server_id, status, started_at, ends_at, completed_at
                FROM network_captures WHERE id = :id"""),
        {"id": capture_id},
    )).mappings().first()
    if not meta:
        raise HTTPException(404, "Capture not found")

    try:
        rows = await asyncio.to_thread(_query_capture_traffic, str(capture_id))
    except Exception as exc:
        logger.warning("network capture traffic query failed: %s", exc)
        raise HTTPException(503, f"Traffic sample store unavailable: {exc}")

    grouped: dict[str, dict] = {}
    aggregate_by_time: dict[Any, dict] = {}
    for row in rows:
        interface = str(row[0])
        link_speed = int(row[9] or 0)
        receive_speed = int(row[10] or link_speed)
        transmit_speed = int(row[11] or link_speed)
        rx_bps, tx_bps = float(row[5] or 0), float(row[6] or 0)
        rx_util, tx_util, utilization = _interface_utilization(
            rx_bps, tx_bps, receive_speed, transmit_speed,
            float(row[12]) if row[12] is not None else None,
            float(row[13]) if row[13] is not None else None,
        )
        sample = {
            "timestamp": row[2],
            "rx_bytes": int(row[3] or 0),
            "tx_bytes": int(row[4] or 0),
            "rx_bps": rx_bps,
            "tx_bps": tx_bps,
            "peak_rx_bps": float(row[7] or 0),
            "peak_tx_bps": float(row[8] or 0),
            "rx_utilization_pct": rx_util,
            "tx_utilization_pct": tx_util,
            "utilization_pct": utilization,
        }
        entry = grouped.setdefault(interface, {
            "interface": interface,
            "interface_index": int(row[1] or 0),
            "link_speed_bps": link_speed,
            "receive_link_speed_bps": receive_speed,
            "transmit_link_speed_bps": transmit_speed,
            "samples": [],
        })
        entry["interface_index"] = int(row[1] or entry["interface_index"])
        entry["link_speed_bps"] = link_speed or entry["link_speed_bps"]
        entry["receive_link_speed_bps"] = receive_speed or entry["receive_link_speed_bps"]
        entry["transmit_link_speed_bps"] = transmit_speed or entry["transmit_link_speed_bps"]
        entry["samples"].append(sample)

        aggregate = aggregate_by_time.setdefault(row[2], {
            "timestamp": row[2], "rx_bytes": 0, "tx_bytes": 0,
            "rx_bps": 0.0, "tx_bps": 0.0, "peak_rx_bps": 0.0,
            "peak_tx_bps": 0.0, "receive_speed_bps": 0,
            "transmit_speed_bps": 0,
        })
        for field in ("rx_bytes", "tx_bytes", "rx_bps", "tx_bps",
                      "peak_rx_bps", "peak_tx_bps"):
            aggregate[field] += sample[field]
        aggregate["receive_speed_bps"] += receive_speed
        aggregate["transmit_speed_bps"] += transmit_speed

    interfaces = []
    for entry in grouped.values():
        entry.update(_traffic_stats(entry["samples"]))
        interfaces.append(entry)

    aggregate_samples = []
    for sample in sorted(aggregate_by_time.values(), key=lambda value: value["timestamp"]):
        rx_util, tx_util, utilization = _interface_utilization(
            sample["rx_bps"], sample["tx_bps"],
            sample["receive_speed_bps"], sample["transmit_speed_bps"],
        )
        sample.update({"rx_utilization_pct": rx_util,
                       "tx_utilization_pct": tx_util,
                       "utilization_pct": utilization})
        aggregate_samples.append(sample)
    aggregate = {
        "interface": "all",
        "link_speed_bps": max(
            aggregate_samples[-1]["receive_speed_bps"],
            aggregate_samples[-1]["transmit_speed_bps"],
        ) if aggregate_samples else 0,
        "receive_link_speed_bps": aggregate_samples[-1]["receive_speed_bps"]
            if aggregate_samples else 0,
        "transmit_link_speed_bps": aggregate_samples[-1]["transmit_speed_bps"]
            if aggregate_samples else 0,
        "samples": aggregate_samples,
    }
    aggregate.update(_traffic_stats(aggregate_samples))

    return {
        "capture_id": str(meta["id"]),
        "server_id": str(meta["server_id"]),
        "status": meta["status"],
        "started_at": meta["started_at"],
        "ends_at": meta["ends_at"],
        "completed_at": meta["completed_at"],
        "interfaces": interfaces,
        "aggregate": aggregate,
    }


@router.get("/network-captures/{capture_id}/summary")
async def network_capture_summary(
    capture_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Top talkers and per-process totals for a capture."""
    meta = (await db.execute(
        text("""SELECT c.*, u.username AS requested_by_name
                FROM network_captures c
                LEFT JOIN users u ON u.id = c.requested_by
                WHERE c.id = :id"""),
        {"id": capture_id},
    )).mappings().first()
    if not meta:
        raise HTTPException(404, "Capture not found")

    params = {"cid": str(capture_id)}
    process_sql = f"""SELECT process_name, service_name,
                            sum(bytes_sent) AS sent, sum(bytes_received) AS recv,
                            count() AS flows
                     FROM ({_NETWORK_FLOW_LATEST_SQL}) AS latest
                     GROUP BY process_name, service_name
                     ORDER BY (sent + recv) DESC LIMIT 15"""
    peer_sql = f"""SELECT remote_ip, sum(bytes_sent) AS sent,
                         sum(bytes_received) AS recv, count() AS flows
                  FROM ({_NETWORK_FLOW_LATEST_SQL}) AS latest
                  GROUP BY remote_ip ORDER BY (sent + recv) DESC LIMIT 15"""
    try:
        by_process, by_peer = await asyncio.gather(
            asyncio.to_thread(_run_clickhouse_query, process_sql, params),
            asyncio.to_thread(_run_clickhouse_query, peer_sql, params),
        )
    except Exception as exc:
        logger.warning("network capture summary failed: %s", exc)
        raise HTTPException(503, f"Flow store unavailable: {exc}")

    capture = dict(meta) | {
        "id": str(meta["id"]),
        "server_id": str(meta["server_id"]),
        "agent_id": str(meta["agent_id"]) if meta["agent_id"] else None,
        "requested_by": None,
        "archived": meta.get("archived_at") is not None,
    }
    return {
        "capture": capture,
        "top_processes": [{"process_name": r[0], "service_name": r[1],
                           "bytes_sent": int(r[2]), "bytes_received": int(r[3]),
                           "flows": int(r[4])} for r in by_process],
        "top_peers": [{"remote_ip": r[0], "bytes_sent": int(r[1]),
                       "bytes_received": int(r[2]), "flows": int(r[3])} for r in by_peer],
    }


@router.post("/{server_id}/install-token", response_model=InstallTokenResponse)
async def server_install_token(
    server_id: UUID,
    request: Request,
    data: Optional[InstallTokenCreate] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    server_row = (await db.execute(
        text("SELECT site_id, hostname FROM servers WHERE id = :id"),
        {"id": server_id},
    )).first()
    if not server_row:
        raise HTTPException(404, "Server not found")

    raw, hashed, prefix = _new_enrollment_token()
    ttl_hours = (data.ttl_hours if data else DEFAULT_TOKEN_TTL_HOURS)
    expires = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)

    site_id = (data.site_id if data else None) or server_row[0]
    policy_id = (data.policy_id if data else None)
    platform = (data.platform if data else "windows")
    max_uses = (data.max_uses if data else 1)
    tags_json = json.dumps((data.tags if data else []) or [])

    row = (await db.execute(
        text("""INSERT INTO agent_enrollment_tokens
                  (token_hash, token_prefix, platform, site_id, policy_id, server_id,
                   hostname_hint, tags, expires_at, max_uses, created_by)
                VALUES (:h, :p, :pl, :site, :pol, :sid, :hint, :tags, :exp, :mu, :cb)
                RETURNING id, expires_at"""),
        {
            "h": hashed, "p": prefix, "pl": platform,
            "site": site_id, "pol": policy_id, "sid": server_id,
            "hint": (data.hostname_hint if data else server_row[1]),
            "tags": tags_json, "exp": expires, "mu": max_uses, "cb": user.id,
        },
    )).first()
    await db.commit()

    server_url = await _server_url(request, db)
    msi_url = await _msi_download_url(platform, db, server_url)
    install_cmd = _msi_install_command(server_url, raw, platform)

    return InstallTokenResponse(
        token_id=str(row[0]),
        enrollment_token=raw,
        token_prefix=prefix,
        expires_at=row[1],
        max_uses=max_uses,
        server_url=server_url,
        platform=platform,
        site_id=str(site_id) if site_id else None,
        policy_id=str(policy_id) if policy_id else None,
        install_command=install_cmd,
        msi_download_url=msi_url,
    )


@router.post("/install-token", response_model=InstallTokenResponse)
async def standalone_install_token(
    request: Request,
    data: InstallTokenCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Generate an install token not bound to an existing server.

    The enrolling agent's hostname becomes the new server's display name.
    """
    raw, hashed, prefix = _new_enrollment_token()
    expires = datetime.now(timezone.utc) + timedelta(hours=data.ttl_hours)
    tags_json = json.dumps(data.tags or [])

    row = (await db.execute(
        text("""INSERT INTO agent_enrollment_tokens
                  (token_hash, token_prefix, platform, site_id, policy_id,
                   hostname_hint, tags, expires_at, max_uses, created_by)
                VALUES (:h, :p, :pl, :site, :pol, :hint, :tags, :exp, :mu, :cb)
                RETURNING id, expires_at"""),
        {
            "h": hashed, "p": prefix, "pl": data.platform,
            "site": data.site_id, "pol": data.policy_id,
            "hint": data.hostname_hint, "tags": tags_json,
            "exp": expires, "mu": data.max_uses, "cb": user.id,
        },
    )).first()
    await db.commit()

    server_url = await _server_url(request, db)
    msi_url = await _msi_download_url(data.platform, db, server_url)
    install_cmd = _msi_install_command(server_url, raw, data.platform)

    return InstallTokenResponse(
        token_id=str(row[0]),
        enrollment_token=raw,
        token_prefix=prefix,
        expires_at=row[1],
        max_uses=data.max_uses,
        server_url=server_url,
        platform=data.platform,
        site_id=str(data.site_id) if data.site_id else None,
        policy_id=str(data.policy_id) if data.policy_id else None,
        install_command=install_cmd,
        msi_download_url=msi_url,
    )


async def _msi_download_url(
    platform: str, db: AsyncSession, server_url: str, flavor: str = FLAVOR_FULL,
) -> Optional[str]:
    row = (await db.execute(
        text("""SELECT download_path FROM agent_packages
                WHERE platform = :p AND flavor = :fl AND is_latest = TRUE
                ORDER BY released_at DESC LIMIT 1"""),
        {"p": platform, "fl": flavor},
    )).first()
    if not row:
        return None
    path = row[0]
    if path.startswith("http"):
        return path
    return f"{server_url}{path}"


def _msi_install_command(server_url: str, token: str, platform: str) -> str:
    if platform == "windows":
        # Elevated PowerShell one-liner: fetch the installer script, which
        # downloads the MSI, verifies its SHA-256 against the manifest, and
        # installs silently with enrollment properties.
        ps = (
            f"$s=Join-Path $env:TEMP 'zenplus-agent-install.ps1'; "
            f"Invoke-WebRequest -UseBasicParsing '{server_url}/api/v1/agents/install.ps1' -OutFile $s; "
            f"& $s -ControllerUrl '{server_url}' -EnrollmentToken '{token}'"
        )
        return f"powershell -NoProfile -ExecutionPolicy Bypass -Command \"{ps}\""
    elif platform == "linux":
        install_url = shlex.quote(f"{server_url}/api/v1/agents/install.sh")
        return (
            f"curl -fsSL {install_url} | sudo env "
            f"ZENPLUS_CONTROLLER_URL={shlex.quote(server_url)} "
            f"ZENPLUS_ENROLLMENT_TOKEN={shlex.quote(token)} "
            "bash"
        )
    return (f"# No installer is published for platform={platform} yet — "
            "register the server and install the agent manually")


# ── Enrollment token lifecycle ──────────────────────────────────────

@router.get("/enrollment-tokens/list")
async def list_enrollment_tokens(
    include_expired: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Recent enrollment tokens (prefix only — raw tokens are never stored)."""
    where = (
        "1=1" if include_expired else
        "(t.expires_at > NOW() AND t.revoked_at IS NULL "
        "AND (t.max_uses = 0 OR t.uses < t.max_uses))"
    )
    rows = (await db.execute(
        text(f"""SELECT t.id, t.token_prefix, t.platform, t.hostname_hint, t.tags,
                        t.expires_at, t.max_uses, t.uses, t.consumed_at, t.consumed_ip,
                        t.revoked_at, t.created_at, t.server_id, t.policy_id,
                        u.username AS created_by_name, p.name AS policy_name,
                        s.display_name AS server_name
                 FROM agent_enrollment_tokens t
                 LEFT JOIN users u ON u.id = t.created_by
                 LEFT JOIN agent_policies p ON p.id = t.policy_id
                 LEFT JOIN servers s ON s.id = t.server_id
                 WHERE {where}
                 ORDER BY t.created_at DESC LIMIT :lim"""),
        {"lim": limit},
    )).mappings().all()
    return {"items": [{
        "id": str(r["id"]),
        "token_prefix": r["token_prefix"],
        "platform": r["platform"],
        "hostname_hint": r["hostname_hint"],
        "tags": _json_list(r["tags"]),
        "expires_at": r["expires_at"],
        "max_uses": r["max_uses"],
        "uses": r["uses"],
        "unlimited": r["max_uses"] == 0,
        "remaining_uses": None if r["max_uses"] == 0
                          else max(0, r["max_uses"] - r["uses"]),
        "consumed_at": r["consumed_at"],
        "consumed_ip": str(r["consumed_ip"]) if r["consumed_ip"] else None,
        "revoked_at": r["revoked_at"],
        "created_at": r["created_at"],
        "created_by_name": r["created_by_name"],
        "policy_id": str(r["policy_id"]) if r["policy_id"] else None,
        "policy_name": r["policy_name"],
        "server_id": str(r["server_id"]) if r["server_id"] else None,
        "server_name": r["server_name"],
    } for r in rows]}


@router.post("/enrollment-tokens/{token_id}/revoke")
async def revoke_enrollment_token(
    token_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    res = await db.execute(
        text("""UPDATE agent_enrollment_tokens SET revoked_at = NOW()
                WHERE id = :id AND revoked_at IS NULL"""),
        {"id": token_id},
    )
    await db.commit()
    if res.rowcount == 0:
        raise HTTPException(404, "Token not found or already revoked")
    return {"ok": True}


# ── Agent policies CRUD ─────────────────────────────────────────────

def _event_log_filters_or_422(raw, limits=None) -> list:
    """A policy's event-log filters as stored; [] = the role preset. The agent drops the whole list when one
    entry is invalid, so an invalid list is refused here, and so is one that breaks the agent's limits once
    added to the role preset (``event_filter_mode`` ``add``)."""
    try:
        event_log_policy.validated_limits(limits or {})
        return event_log_policy.check_policy(raw, limits or {})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class EventLogPreviewRequest(BaseModel):
    event_log_filters: list[dict[str, Any]] = Field(default_factory=list)
    cardinality_limits: dict[str, Any] = Field(default_factory=dict)


async def _guard_process_execution(db: AsyncSession, user: User, before: Any, after: Any, policy_name: str,
                                   policy_id: Optional[str] = None) -> None:
    """The process execution record's settings: turning it on follows the
    policy permission (servers.manage); masked command lines are an
    administrator's opt-in. Every change is audit-logged (refused when the
    entry cannot be stored)."""
    from app.core.permissions import SUPERUSER_PERMISSION
    from app.core.security import get_role_permissions
    from app.services import process_executions as px

    from app.services import patch_inventory as pi

    pold, pnew = pi.policy_of(before), pi.policy_of(after)
    if pold != pnew:
        try:
            await write_audit_log(db, actor=user, action="agent_policy.patch_inventory", resource_type="agent_policy",
                                  resource_id=policy_id, metadata={"policy": policy_name, "before": pold,
                                                                   "after": pnew}, required=True)
        except Exception as exc:
            raise HTTPException(503, "The change could not be audit-logged; nothing was saved") from exc
    from app.services import file_integrity as fi

    fold, fnew = fi.policy_of(before), fi.policy_of(after)
    if fold != fnew:
        try:
            await write_audit_log(db, actor=user, action="agent_policy.file_integrity", resource_type="agent_policy",
                                  resource_id=policy_id, metadata={"policy": policy_name, "before": fold,
                                                                   "after": fnew}, required=True)
        except Exception as exc:
            raise HTTPException(503, "The change could not be audit-logged; nothing was saved") from exc
    old, new = px.policy_of(before), px.policy_of(after)
    if old == new:
        return
    if px.needs_admin(before, after) and SUPERUSER_PERMISSION not in await get_role_permissions(db, user.role):
        raise HTTPException(403, "Only an administrator can turn on masked command lines")
    try:
        await write_audit_log(db, actor=user, action="agent_policy.process_execution", resource_type="agent_policy",
                              resource_id=policy_id, metadata={"policy": policy_name, "before": old, "after": new},
                              required=True)
    except Exception as exc:
        raise HTTPException(503, "The change could not be audit-logged; nothing was saved") from exc


@policies_router.get("")
async def list_policies(
    platform: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    params: dict[str, Any] = {}
    where = "1=1"
    if platform:
        where = "p.platform = :p"
        params["p"] = platform
    rows = (await db.execute(
        text(f"""SELECT p.*, COALESCE(a.cnt, 0) AS agent_count
                 FROM agent_policies p
                 LEFT JOIN (
                     SELECT policy_id, COUNT(*) AS cnt FROM agents
                     WHERE policy_id IS NOT NULL GROUP BY policy_id
                 ) a ON a.policy_id = p.id
                 WHERE {where}
                 ORDER BY p.is_builtin DESC, p.name"""),
        params,
    )).mappings().all()
    return {"items": [_policy_row(dict(r)) for r in rows]}


@policies_router.post("", response_model=AgentPolicyResponse)
async def create_policy(
    data: AgentPolicyCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    event_log_filters = _event_log_filters_or_422(data.event_log_filters, data.cardinality_limits)
    await _guard_process_execution(db, user, {}, data.cardinality_limits, data.name)
    row = (await db.execute(
        text("""INSERT INTO agent_policies
                  (name, description, platform, metric_interval_s, upload_interval_s, process_top_n,
                   service_watchlist, process_watchlist, event_log_filters,
                   disk_ignore, network_ignore, cardinality_limits,
                   update_ring, feature_flags, created_by)
                VALUES (:n, :d, :pl, :mi, :ui, :ptn,
                        :sw, :pw, :elf,
                        :di, :ni, :cl,
                        :ur, :ff, :cb)
                RETURNING *"""),
        {
            "n": data.name, "d": data.description, "pl": data.platform,
            "mi": data.metric_interval_s, "ui": data.upload_interval_s,
            "ptn": data.process_top_n,
            "sw": json.dumps(data.service_watchlist),
            "pw": json.dumps(data.process_watchlist),
            "elf": json.dumps(event_log_filters),
            "di": json.dumps(data.disk_ignore),
            "ni": json.dumps(data.network_ignore),
            "cl": json.dumps(data.cardinality_limits),
            "ur": data.update_ring, "ff": json.dumps(data.feature_flags),
            "cb": user.id,
        },
    )).mappings().first()
    await db.commit()
    return _policy_row(dict(row))


@policies_router.post("/event-log-preview")
async def preview_event_log_filters(
    data: EventLogPreviewRequest,
    user: User = Depends(require_permission("servers.view")),
):
    """What /agents/config would send for these filters and limits: to agents
    with filter conditions (Windows agent 1.16.0 or later), to agents with
    detailed events (1.14.4 or later; lines with conditions left out) and to
    older agents. Read-only; the policy editor shows it before saving."""
    try:
        event_log_policy.validated_limits(data.cardinality_limits)
        event_log_policy.check_policy(data.event_log_filters, data.cardinality_limits)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "mode": event_log_policy.filter_mode(data.cardinality_limits),
        "conditions": event_log_policy.config_filters(data.event_log_filters, data.cardinality_limits,
                                                      detailed=True, conditions=True),
        "detailed": event_log_policy.config_filters(data.event_log_filters, data.cardinality_limits, detailed=True),
        "summary": event_log_policy.config_filters(data.event_log_filters, data.cardinality_limits, detailed=False),
    }


@policies_router.get("/event-templates")
async def event_filter_templates(user: User = Depends(require_permission("servers.view"))):
    """Event filter templates the policy editor adds with one click
    (``app.services.event_templates``); high-volume ones are listed, not offered."""
    from app.services import event_templates
    return {"templates": event_templates.catalogue(), "volumes": list(event_templates.VOLUMES)}


@policies_router.get("/{policy_id}", response_model=AgentPolicyResponse)
async def get_policy(
    policy_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    row = (await db.execute(
        text("""SELECT p.*, COALESCE(a.cnt, 0) AS agent_count
                FROM agent_policies p
                LEFT JOIN (
                    SELECT policy_id, COUNT(*) AS cnt FROM agents
                    WHERE policy_id IS NOT NULL GROUP BY policy_id
                ) a ON a.policy_id = p.id
                WHERE p.id = :id"""),
        {"id": policy_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Policy not found")
    return _policy_row(dict(row))


@policies_router.patch("/{policy_id}", response_model=AgentPolicyResponse)
async def update_policy(
    policy_id: UUID,
    data: AgentPolicyUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    sets = []
    params: dict[str, Any] = {"id": policy_id}
    plain_fields = ["name", "description", "platform", "metric_interval_s",
                    "upload_interval_s", "process_top_n", "update_ring"]
    json_fields = ["service_watchlist", "process_watchlist", "event_log_filters",
                   "disk_ignore", "network_ignore", "cardinality_limits", "feature_flags"]
    for field in plain_fields:
        v = getattr(data, field)
        if v is not None:
            sets.append(f"{field} = :{field}")
            params[field] = v
    if data.event_log_filters is not None or data.cardinality_limits is not None:
        # Filters and limits are judged together: the mode and role live in the limits.
        current = (await db.execute(
            text("SELECT event_log_filters, cardinality_limits FROM agent_policies WHERE id = :id"),
            {"id": policy_id})).first()
        if not current:
            raise HTTPException(404, "Policy not found")

        def _stored(v, empty):
            if isinstance(v, str):
                try:
                    return json.loads(v)
                except ValueError:
                    return empty
            return v if v is not None else empty

        filters = data.event_log_filters if data.event_log_filters is not None else _stored(current[0], [])
        limits = data.cardinality_limits if data.cardinality_limits is not None else _stored(current[1], {})
        checked = _event_log_filters_or_422(filters, limits if isinstance(limits, dict) else {})
        if data.cardinality_limits is not None:
            await _guard_process_execution(db, user, _stored(current[1], {}), data.cardinality_limits,
                                           data.name or "", str(policy_id))
        if data.event_log_filters is not None:
            data.event_log_filters = checked
    for field in json_fields:
        v = getattr(data, field)
        if v is not None:
            sets.append(f"{field} = :{field}")
            params[field] = json.dumps(v)
    if not sets:
        return await get_policy(policy_id, db, user)
    sets.append("config_version = config_version + 1")
    sql = f"UPDATE agent_policies SET {', '.join(sets)}, updated_at = NOW() WHERE id = :id RETURNING *"
    row = (await db.execute(text(sql), params)).mappings().first()
    if not row:
        raise HTTPException(404, "Policy not found")
    await db.commit()
    return await get_policy(policy_id, db, user)


@policies_router.delete("/{policy_id}")
async def delete_policy(
    policy_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    row = (await db.execute(
        text("SELECT is_builtin FROM agent_policies WHERE id = :id"),
        {"id": policy_id},
    )).first()
    if not row:
        raise HTTPException(404, "Policy not found")
    if row[0]:
        raise HTTPException(400, "Cannot delete a built-in policy")
    await db.execute(
        text("UPDATE agents SET policy_id = NULL WHERE policy_id = :id"),
        {"id": policy_id},
    )
    await db.execute(text("DELETE FROM agent_policies WHERE id = :id"), {"id": policy_id})
    await db.commit()
    return {"ok": True}


# ── Agent fleet ─────────────────────────────────────────────────────

@fleet_router.get("")
async def list_fleet(
    status: Optional[str] = None,
    platform: Optional[str] = None,
    site_id: Optional[UUID] = None,
    policy_id: Optional[UUID] = None,
    update_ring: Optional[str] = None,
    authorization: Optional[str] = None,
    version: Optional[str] = None,
    collection: Optional[str] = None,
    q: Optional[str] = None,
    sort: str = "match",
    order: str = "asc",
    page: int = 1,
    page_size: int = 50,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    page = max(1, page); page_size = max(1, min(500, page_size))
    offset = (page - 1) * page_size

    from app.services.list_ordering import contains_sql, ip_query, natural_sql, patterns, rank_sql
    sort_map = {
        "hostname": natural_sql("a.hostname"),
        "status": "a.status",
        "version": natural_sql("a.version"),
        "last_heartbeat_at": "a.last_heartbeat_at",
        "queue_depth": "a.queue_depth",
        "spool_bytes": "a.spool_bytes",
        "update_ring": "a.update_ring",
        "platform": "a.platform",
        "last_ip": "a.last_ip",
        "policy": natural_sql("p.name"),
        "monitoring": "a.monitoring_profile",
        "authorization": "CASE WHEN a.revoked_at IS NOT NULL THEN 'revoked' WHEN a.authorized_at IS NOT NULL OR a.api_key_hash IS NOT NULL THEN 'authorized' ELSE 'pending' END",
    }
    q = (q or "").strip()
    automatic = sort not in sort_map
    sort_col = sort_map.get(sort, "a.last_ip" if q and ip_query(q) else natural_sql("a.hostname"))
    sort_dir = "DESC" if order.lower() == "desc" else "ASC"
    if automatic:
        sort_dir = "ASC"

    where = ["1=1"]
    params: dict[str, Any] = {"limit": page_size, "offset": offset}
    # Collection coverage (app.services.agent_collection): versions against the
    # newest stable package, and the collection health of every agent server.
    latest = await agent_collection.latest_versions(db)
    assessed = await agent_collection.assess_servers(db)
    problem_servers = sorted(sid for sid, entries in assessed.items() if agent_collection.problems(entries))
    versions = (await db.execute(text(
        "SELECT id::text, platform, version FROM agents WHERE revoked_at IS NULL"))).all()
    outdated_ids = [aid for aid, pl, ver in versions
                    if agent_collection.version_state(pl, ver, latest) == "outdated"]
    if status == "stalled":
        where.append(agent_collection.enrolment_stalled_sql("a"))
    elif status:
        where.append("a.status = :st"); params["st"] = status
    if version == "outdated":
        where.append("a.id = ANY(CAST(:outdated AS uuid[]))"); params["outdated"] = outdated_ids
    if collection == "problem":
        where.append("a.server_id = ANY(CAST(:problem AS uuid[])) AND a.status <> 'disabled' AND a.revoked_at IS NULL")
        params["problem"] = problem_servers
    if platform:
        where.append("a.platform = :pl"); params["pl"] = platform
    if site_id:
        where.append("a.site_id = :site"); params["site"] = site_id
    if policy_id:
        where.append("a.policy_id = :pol"); params["pol"] = policy_id
    if update_ring:
        where.append("a.update_ring = :ur"); params["ur"] = update_ring
    if authorization == "pending":
        where.append("a.authorized_at IS NULL AND a.revoked_at IS NULL")
    elif authorization == "authorized":
        where.append("a.authorized_at IS NOT NULL AND a.revoked_at IS NULL")
    elif authorization == "revoked":
        where.append("a.revoked_at IS NOT NULL")
    elif authorization == "conflict":
        where.append("a.pending_conflict_secret_hash IS NOT NULL")
    if q:
        where.append(contains_sql(("a.hostname", "a.agent_uid", "a.version", "s.display_name", "s.hostname", "host(a.last_ip)", "host(s.primary_ip)")))
        params.update(patterns(q))

    where_sql = " AND ".join(where)
    total = (await db.execute(text(f"SELECT COUNT(*) FROM agents a LEFT JOIN servers s ON s.id = a.server_id WHERE {where_sql}"), params)).first()[0]
    relevance = rank_sql(("a.hostname", "s.display_name", "s.hostname", "host(a.last_ip)", "host(s.primary_ip)")) + ", " if q and automatic else ""

    rows = (await db.execute(
        text(f"""SELECT a.*, p.name AS policy_name, st.name AS site_name,
                        s.display_name AS server_name,
                        clone_src.id AS clone_of_agent_id,
                        clone_src.hostname AS clone_of_hostname,
                        EXISTS (
                            SELECT 1 FROM agent_apm_credentials credential
                            JOIN apm_ingest_keys ingest_key
                              ON ingest_key.id = credential.key_id
                            WHERE credential.agent_id = a.id
                              AND ingest_key.enabled = TRUE
                              AND ingest_key.revoked_at IS NULL
                        ) AS apm_credential_bound
                 FROM agents a
                 LEFT JOIN agent_policies p ON p.id = a.policy_id
                 LEFT JOIN sites st ON st.id = a.site_id
                 LEFT JOIN servers s ON s.id = a.server_id
                 LEFT JOIN LATERAL (
                     SELECT src.id, src.hostname
                       FROM agent_registration_resolutions r
                       JOIN agents src ON src.id = r.source_agent_id
                      WHERE r.assigned_agent_id = a.id
                      ORDER BY r.approved_at DESC LIMIT 1
                 ) clone_src ON TRUE
                 WHERE {where_sql}
                 ORDER BY {relevance}{sort_col} {sort_dir} NULLS LAST, {natural_sql('a.hostname')} ASC NULLS LAST, a.last_ip ASC NULLS LAST, a.id ASC
                 LIMIT :limit OFFSET :offset"""),
        params,
    )).mappings().all()
    summary_row = (await db.execute(text(
        """SELECT COUNT(*) FILTER (WHERE status = 'online')   AS online,
                  COUNT(*) FILTER (WHERE status = 'stale')    AS stale,
                  COUNT(*) FILTER (WHERE status = 'offline')  AS offline,
                  COUNT(*) FILTER (WHERE status = 'disabled') AS disabled,
                  COUNT(*) FILTER (WHERE authorized_at IS NULL
                                     AND revoked_at IS NULL)   AS pending_authorization,
                  COUNT(*) FILTER (WHERE pending_conflict_secret_hash IS NOT NULL)
                                                               AS registration_conflicts,
                  COUNT(*) FILTER (WHERE {stalled})           AS enrolment_stalled,
                  COUNT(*) FILTER (WHERE a.server_id = ANY(CAST(:problem AS uuid[]))
                                     AND a.status <> 'disabled' AND a.revoked_at IS NULL)
                                                               AS collection_problems,
                  COUNT(*)                                    AS total,
                  COALESCE(SUM(queue_depth), 0)               AS queue_depth,
                  COALESCE(SUM(spool_bytes), 0)               AS spool_bytes
           FROM agents a""".format(stalled=agent_collection.enrolment_stalled_sql("a"))
    ), {"problem": problem_servers})).mappings().first()
    summary = dict(summary_row) if summary_row else {}
    summary["outdated"] = len(outdated_ids)
    summary["latest_versions"] = latest

    return {
        "items": [_agent_response(dict(r), latest=latest,
                                  collectors=assessed.get(str(r["server_id"]), []) if r.get("server_id") else [])
                  for r in rows],
        "total": total, "page": page, "page_size": page_size,
        "summary": summary,
    }


class FileCheckRequest(BaseModel):
    server_ids: list[UUID] = Field(default_factory=list, max_length=500)
    tags: list[str] = Field(default_factory=list, max_length=20)
    group_ids: list[UUID] = Field(default_factory=list, max_length=20)
    paths: list[str] = Field(default_factory=list, max_length=10)
    # Registry keys (agent 1.18.0): "HKLM\\..." or {"key": ..., "value": ...}.
    registry: list[Union[str, dict]] = Field(default_factory=list, max_length=10)
    extra_hashes: list[str] = Field(default_factory=list, max_length=2)
    match_hashes: list[str] = Field(default_factory=list, max_length=50)
    reason: Optional[str] = Field(None, max_length=500)


@fleet_router.post("/file-checks")
async def start_file_check(
    body: FileCheckRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin_user),
):
    """On-demand file check (docs/file-check.md): asks up to 500 servers
    (by server, tag or group) whether up to 10 exact local paths exist
    (presence, kind, size, times, owner, SHA-256, signature, optional
    SHA-1/MD5 to match indicators; never content). Administrators only,
    audit-logged (refused when the entry cannot be stored)."""
    from app.services import file_checks
    try:
        paths = file_checks.validated_paths(body.paths, allow_empty=bool(body.registry))
        registry = file_checks.validated_registry(body.registry)
        algos, match = file_checks.validated_hashes(body.extra_hashes, body.match_hashes)
        check_id, servers = await file_checks.start(
            db, user=user, server_ids=[str(s) for s in body.server_ids], tags=body.tags,
            group_ids=[str(g) for g in body.group_ids], paths=paths, hash_algorithms=algos, match_hashes=match,
            reason=body.reason, visible=await scoping.visible_tags(db, user), registry=registry)
    except file_checks.FileCheckError as exc:
        await db.rollback()
        raise HTTPException(422, str(exc)) from exc
    try:
        await write_audit_log(db, actor=user, action="file_check.started", resource_type="file_check",
                              resource_id=check_id, metadata={
                                  "paths": paths, "registry": [file_checks.registry_label(r) for r in registry],
                                  "servers": servers, "tags": body.tags,
                                  "group_ids": [str(g) for g in body.group_ids], "hashes": algos,
                                  "indicators": len(match), "reason": body.reason}, required=True)
    except Exception as exc:
        await db.rollback()
        raise HTTPException(503, "The file check could not be audit-logged; nothing was sent") from exc
    await db.commit()
    return {"id": check_id, "servers": servers}


@fleet_router.get("/file-checks")
async def list_file_checks(db: AsyncSession = Depends(get_db), user: User = Depends(require_admin_user)):
    from app.services import file_checks
    return {"items": await file_checks.recent(db), "limits": {
        "paths": file_checks.MAX_PATHS, "servers": file_checks.MAX_SERVERS, "running": file_checks.MAX_RUNNING,
        "match_hashes": file_checks.MAX_MATCH_HASHES, "selectors": file_checks.MAX_SELECTORS,
        "registry": file_checks.MAX_REGISTRY, "matches": file_checks.MAX_MATCHES,
        "expires_minutes": int(file_checks.EXPIRES_AFTER.total_seconds() // 60),
        "retention_days": await file_checks.retention_days(db)}}


@fleet_router.get("/file-checks/{check_id}")
async def get_file_check(check_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require_admin_user)):
    from app.services import file_checks
    found = await file_checks.load(db, str(check_id), visible=await scoping.visible_tags(db, user))
    if not found:
        raise HTTPException(404, "File check not found")
    return found


class FleetSearchRequest(BaseModel):
    indicators: list[dict] = Field(..., min_length=1, max_length=10)
    server_ids: list[UUID] = Field(default_factory=list, max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    group_ids: list[UUID] = Field(default_factory=list, max_length=20)
    hours: int = Field(168, ge=1, le=2160)
    name: Optional[str] = Field(None, max_length=120)
    reason: Optional[str] = Field(None, max_length=500)
    # Also check file paths, registry keys and hashes on the servers now
    # (an administrator's file check; at most 500 servers).
    live: bool = False


@fleet_router.post("/searches")
async def start_fleet_search(
    body: FleetSearchRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """Fleet search (docs/fleet-search.md): up to 10 indicators across the
    servers in the caller's scope (all, or by server, tag or group), each
    server, indicator and source answering found / not_found / unavailable
    with the reason. Never command-line text. A live check is an
    administrator's file check. Audit-logged (refused when the entry cannot
    be stored)."""
    from app.core.security import user_is_full_admin
    from app.services import file_checks, fleet_search

    visible = await scoping.visible_tags(db, user)
    try:
        indicators = fleet_search.validated_indicators(body.indicators)
        servers = await fleet_search.resolve_servers(
            db, server_ids=[str(x) for x in body.server_ids], tags=body.tags,
            group_ids=[str(g) for g in body.group_ids], visible=visible)
        if body.hours > await fleet_search.max_hours(db):
            raise fleet_search.SearchError(
                f"The window is limited to the {await file_checks.retention_days(db)} days the record is kept")
        file_check_id = None
        if body.live:
            if not await user_is_full_admin(db, user):
                raise HTTPException(403, "Only an administrator can run a live check")
            plan = fleet_search.live_plan(indicators)
            if not plan["paths"] and not plan["registry"]:
                raise fleet_search.SearchError("A live check needs a full file path or a registry key")
            if len(servers) > file_checks.MAX_SERVERS:
                raise fleet_search.SearchError(f"A live check covers at most {file_checks.MAX_SERVERS} servers")
            algos, match = file_checks.validated_hashes([], plan["match_hashes"])
            file_check_id, _ = await file_checks.start(
                db, user=user, server_ids=[s["server_id"] for s in servers], tags=[], group_ids=[],
                paths=plan["paths"], hash_algorithms=algos, match_hashes=match,
                reason=body.reason or "fleet search", visible=visible, registry=plan["registry"])
        rows = await fleet_search.run(db, servers=servers, indicators=indicators, hours=body.hours)
        selection = {"servers": len(body.server_ids), "tags": body.tags,
                     "group_ids": [str(g) for g in body.group_ids], "all": not (body.server_ids or body.tags or body.group_ids)}
        search_id = await fleet_search.store(
            db, user=user, name=body.name, indicators=indicators, selection=selection, hours=body.hours,
            reason=body.reason, servers=servers, rows=rows, file_check_id=file_check_id)
    except (fleet_search.SearchError, file_checks.FileCheckError) as exc:
        await db.rollback()
        raise HTTPException(422, str(exc)) from exc
    try:
        await write_audit_log(db, actor=user, action="fleet_search.run", resource_type="fleet_search",
                              resource_id=search_id, metadata={
                                  "indicators": [{"type": i["type"], "value": i["value"][:200]} for i in indicators],
                                  "servers": len(servers), "hours": body.hours, "live_file_check": file_check_id,
                                  "selection": selection, "reason": body.reason}, required=True)
    except Exception as exc:
        await db.rollback()
        raise HTTPException(503, "The search could not be audit-logged; nothing was searched or sent") from exc
    await db.commit()
    return {"id": search_id, "servers": len(servers), "file_check_id": file_check_id}


@fleet_router.get("/searches")
async def list_fleet_searches(db: AsyncSession = Depends(get_db),
                              user: User = Depends(require_permission("servers.view"))):
    from app.services import file_checks, fleet_search
    return {"items": await fleet_search.recent(db), "types": fleet_search.TYPES, "sources": fleet_search.SOURCES,
            "type_sources": fleet_search.TYPE_SOURCES, "limits": {
                "indicators": fleet_search.MAX_INDICATORS, "servers": fleet_search.MAX_SERVERS,
                "live_servers": file_checks.MAX_SERVERS, "max_hours": await fleet_search.max_hours(db),
                "retention_days": await file_checks.retention_days(db)}}


@fleet_router.get("/searches/{search_id}")
async def get_fleet_search(search_id: UUID, db: AsyncSession = Depends(get_db),
                           user: User = Depends(require_permission("servers.view"))):
    """One search; servers outside the caller's scope are left out."""
    from app.services import fleet_search
    found = await fleet_search.load(db, str(search_id), visible=await scoping.visible_tags(db, user))
    if not found:
        raise HTTPException(404, "Search not found")
    return found


@router.get("/{server_id}/patches")
async def server_patches(server_id: UUID, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require_permission("servers.view"))):
    """Installed updates, restart state and scheduled tasks
    (docs/patch-inventory.md); status null when never reported."""
    from app.services import patch_inventory
    head = (await db.execute(text("SELECT tags FROM servers WHERE id = :id"), {"id": server_id})).mappings().first()
    if not head or not scoping.entity_visible(head["tags"], await scoping.visible_tags(db, user)):
        raise HTTPException(404, "Server not found")
    return await patch_inventory.server_detail(db, str(server_id))


@fleet_router.get("/coverage")
async def collection_coverage_page(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """Collection coverage: one row per agent server the caller can see, one
    cell per module (heartbeat, enrolment, version, policy, the five
    collectors, clock, Windows event prerequisites, data loss), each with one
    state. A state that cannot be established is unknown, never OK
    (app.services.collection_coverage, docs/collection-coverage.md)."""
    from app.services import collection_coverage
    scope = await scoping.visible_tags(db, user)
    return await collection_coverage.coverage(db, visible=scope)


# ── Hosts without an agent (app.services.hosts_without_agent) ──────────────

_GAPS_SCOPED = ("Hosts without an agent compares every virtualisation, discovery and Device Tracker source; "
                "a user limited to some servers cannot see it")


async def _unscoped(db: AsyncSession, user: User) -> None:
    if await scoping.visible_tags(db, user) is not None:
        raise HTTPException(status_code=403, detail=_GAPS_SCOPED)


class AgentGapReview(BaseModel):
    key: str = Field(max_length=64)
    reason: str = Field(max_length=40)
    note: Optional[str] = Field(default=None, max_length=1000)


@fleet_router.get("/hosts-without-agent")
async def hosts_without_agent(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """Hosts other sources see (virtual machines, discovery scans, Device
    Tracker, the inventory) that match no server with an agent. A review list:
    nothing is created and no licence node is consumed
    (docs/hosts-without-agent.md). Unscoped users only."""
    from app.services import hosts_without_agent as gaps
    await _unscoped(db, user)
    return await gaps.report(db)


@fleet_router.put("/hosts-without-agent/reviews")
async def review_host_without_agent(
    body: AgentGapReview,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Record that a listed host needs no agent (by name or address key)."""
    from app.services import hosts_without_agent as gaps
    from app.services.audit_service import AuditUnavailable
    await _unscoped(db, user)
    try:
        key, reason, note = gaps.validate_review(body.key, body.reason, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await gaps.save_review(db, key, reason, note, user.id)
    try:
        await write_audit_log(db, actor=user, action="agent_gap.reviewed", resource_type="agent_gap_review",
                              resource_id=key, metadata={"reason": reason, "note": note}, required=True)
    except AuditUnavailable:
        await db.rollback()
        raise HTTPException(status_code=503, detail="The audit log is unavailable; the review was not saved") from None
    await db.commit()
    return {"key": key, "reason": reason, "note": note}


@fleet_router.delete("/hosts-without-agent/reviews")
async def unreview_host_without_agent(
    key: str = Query(max_length=64),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Put a reviewed host back on the list."""
    from app.services import hosts_without_agent as gaps
    from app.services.audit_service import AuditUnavailable
    await _unscoped(db, user)
    key = key.strip().lower()
    if not await gaps.delete_review(db, key):
        raise HTTPException(status_code=404, detail="No review for this host")
    try:
        await write_audit_log(db, actor=user, action="agent_gap.review_removed", resource_type="agent_gap_review",
                              resource_id=key, required=True)
    except AuditUnavailable:
        await db.rollback()
        raise HTTPException(status_code=503, detail="The audit log is unavailable; the review was kept") from None
    await db.commit()
    return {"key": key}


# ── Agent packages (register before /{agent_id} so the literal path wins) ──

# ── Package auto-registration ───────────────────────────────────────
#
# Publishing used to be a manual POST after copying a build into the artifact
# store, so every release started life with "no package published" until
# someone remembered to run it. The store on disk is the source of truth now:
# this reconciles the agent_packages table against it, and the read paths call
# it so dropping a file in is all that is required.

# Several files may carry the same platform/version/flavour (a release ships
# both setup .exe and .msi). One row represents each, so prefer the setup
# program: it is the canonical self-update package and owns in-place upgrades.
_PKG_EXT_PREFERENCE = {"exe": 0, "msi": 1, "tar.gz": 2, "pkg": 3}


def _sha256_file(path) -> str:
    return package_digest.sha256_file(path)


async def sync_agent_packages(db: AsyncSession) -> dict:
    """Reconcile agent_packages with the files in the artifact store.

    Content is hashed even when name and size match. Published
    platform/version/flavour bytes are immutable: hash drift quarantines the
    row by clearing ``is_latest`` and is never accepted as a replacement
    checksum. ``is_latest`` is tracked per platform and flavour.
    """
    from app.api.v1.agents import AGENT_PKG_DIR

    registered = {
        (r["platform"], r["arch"], r["version"], r["channel"], r["flavor"]): r
        for r in (await db.execute(
            text("""SELECT platform, arch, version, channel, flavor, file_name,
                           file_size, sha256, signature
                    FROM agent_packages""")
        )).mappings().all()
    }

    seen: set[tuple] = set()
    added, updated, removed, quarantined, repaired = [], [], [], [], []

    for platform in ("windows", "linux", "macos"):
        pdir = AGENT_PKG_DIR / platform
        if not pdir.is_dir():
            continue
        chosen: dict[tuple[str, str], tuple[int, Path]] = {}
        for f in sorted(pdir.iterdir()):
            if not f.is_file():
                continue
            parsed = parse_package_name(f.name)
            if not parsed:
                continue
            rank = _PKG_EXT_PREFERENCE.get(parsed.ext, 9)
            slot = (parsed.flavor, parsed.version)
            if slot not in chosen or rank < chosen[slot][0]:
                chosen[slot] = (rank, f)

        found: list[tuple[str, str, str, int, str]] = []
        for (flavor, version), (_, f) in sorted(chosen.items()):
            digest = await asyncio.to_thread(_sha256_file, f)
            found.append((flavor, version, f.name, f.stat().st_size, digest))
        if not found:
            continue
        latest_by_flavor = {
            flavor: max((v for fl, v, _, _, _ in found if fl == flavor), key=version_key)
            for flavor in {fl for fl, _, _, _, _ in found}
        }

        for flavor, version, fname, fsize, digest in found:
            key = (platform, "amd64", version, "stable", flavor)
            seen.add(key)
            existing = registered.get(key)
            is_latest = version == latest_by_flavor[flavor]
            params = {"pl": platform, "v": version, "fl": flavor}
            if existing and existing["sha256"].lower() != digest:
                await db.execute(
                    text("""UPDATE agent_packages SET is_latest = FALSE
                            WHERE platform = :pl AND arch = 'amd64'
                              AND version = :v AND channel = 'stable' AND flavor = :fl"""),
                    params,
                )
                quarantined.append(f"{platform}/{fname}")
                logger.error(
                    "agent package hash drift quarantined: platform=%s flavor=%s version=%s "
                    "file=%s expected_sha=%s actual_sha=%s",
                    platform, flavor, version, fname, existing["sha256"], digest,
                )
                continue
            signature = None
            if platform == "linux":
                signature = await asyncio.to_thread(
                    linux_upgrades.read_signature, pdir / fname, version, fsize, digest)
                if existing and existing.get("signature") != signature:
                    repaired.append(f"{platform}/{fname}.sig")
                    await db.execute(
                        text("""UPDATE agent_packages SET signature = :sig
                                WHERE platform = :pl AND arch = 'amd64' AND version = :v
                                  AND channel = 'stable' AND flavor = :fl AND sha256 = :sha"""),
                        params | {"sig": signature, "sha": digest},
                    )
            if (existing and existing["file_size"] == fsize
                    and existing["file_name"] == fname
                    and existing["sha256"] == digest):
                # Content unchanged; only the latest flag may need moving.
                repair = await db.execute(
                    text("""UPDATE agent_packages SET is_latest = :latest
                            WHERE platform = :pl AND arch = 'amd64'
                              AND version = :v AND channel = 'stable' AND flavor = :fl
                              AND is_latest IS DISTINCT FROM :latest"""),
                    params | {"latest": is_latest},
                )
                if repair.rowcount:
                    repaired.append(f"{platform}/{fname}")
                continue

            accepted = (await db.execute(
                text("""INSERT INTO agent_packages
                          (platform, arch, version, channel, flavor, file_name, file_size,
                           sha256, download_path, is_latest, signature)
                        VALUES (:pl, 'amd64', :v, 'stable', :fl, :fn, :fs, :sha, :dp, :latest, :sig)
                        ON CONFLICT (platform, arch, version, channel, flavor) DO UPDATE SET
                          file_name = EXCLUDED.file_name,
                          file_size = EXCLUDED.file_size,
                          download_path = EXCLUDED.download_path,
                          is_latest = EXCLUDED.is_latest
                        WHERE agent_packages.sha256 = EXCLUDED.sha256
                        RETURNING id"""),
                params | {"sig": signature, "fn": fname, "fs": fsize, "sha": digest,
                          "dp": package_download_path(platform, flavor), "latest": is_latest},
            )).first()
            if accepted:
                (updated if existing else added).append(f"{platform}/{fname}")
            else:
                await db.execute(
                    text("""UPDATE agent_packages SET is_latest = FALSE
                            WHERE platform = :pl AND arch = 'amd64'
                              AND version = :v AND channel = 'stable' AND flavor = :fl"""),
                    params,
                )
                quarantined.append(f"{platform}/{fname}")

    # Rows whose file is gone would otherwise be offered for download and then
    # 410 at the last moment.
    for key, row in registered.items():
        if key in seen:
            continue
        await db.execute(
            text("""DELETE FROM agent_packages
                    WHERE platform = :pl AND arch = :a AND version = :v
                      AND channel = :c AND flavor = :fl"""),
            {"pl": key[0], "a": key[1], "v": key[2], "c": key[3], "fl": key[4]},
        )
        removed.append(f"{key[0]}/{row['file_name']}")

    if added or updated or removed or quarantined or repaired:
        await db.commit()
        logger.info(
            "agent package store synced: added=%s updated=%s removed=%s "
            "quarantined=%s repaired=%s",
            added, updated, removed, quarantined, repaired,
        )
    return {"added": added, "updated": updated, "removed": removed,
            "quarantined": quarantined, "repaired": repaired}



@fleet_router.get("/packages")
async def list_agent_packages(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Pick up anything a release dropped into the artifact store since the
    # last call, so a new build needs no manual publish step.
    await sync_agent_packages(db)
    rows = (await db.execute(
        text("""SELECT id, platform, arch, version, channel, flavor, file_name, file_size,
                       sha256, is_latest, released_at, signature IS NOT NULL AS signed
                FROM agent_packages ORDER BY platform, flavor, released_at DESC"""),
    )).mappings().all()
    return {"items": [dict(r) | {"id": str(r["id"])} for r in rows]}


@fleet_router.post("/packages/publish")
async def publish_agent_packages(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Force a re-scan of the on-disk package store.

    Registration also happens automatically whenever packages are listed or
    downloaded; this endpoint is for reconciling immediately after a release.

    Layout: /opt/zenplus/artifacts/agents/<platform>/zenplus-agent[-core]-<version>.<ext>
    (.exe/.msi for Windows, .tar.gz for Linux, .pkg/.tar.gz for macOS). The
    newest version per platform and flavour is flagged is_latest and served by
    the download endpoint.
    """
    from app.api.v1.agents import AGENT_PKG_DIR

    result = await sync_agent_packages(db)
    skipped: list[str] = []
    for platform in ("windows", "linux", "macos"):
        pdir = AGENT_PKG_DIR / platform
        if pdir.is_dir():
            skipped.extend(
                f"{platform}/{f.name}" for f in sorted(pdir.iterdir())
                if f.is_file() and not parse_package_name(f.name)
            )
    rows = (await db.execute(
        text("""SELECT platform, flavor, version, file_name, is_latest
                FROM agent_packages ORDER BY platform, flavor, released_at DESC"""),
    )).mappings().all()
    return {
        "published": [dict(r) for r in rows],
        "quarantined": result["quarantined"],
        "skipped": skipped,
        "package_dir": str(AGENT_PKG_DIR),
    }


# ── Agent package download ───────────────────────────────────────────
#
# The artifact is never rewritten after publication: doing so invalidates an
# MSI's Authenticode signature and its manifest SHA. New agents register as
# pending and receive their credential only after appliance approval.

@fleet_router.post("/packages/download")
async def download_preconfigured_package(
    data: AgentPackageDownloadRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Stream the immutable package without creating an enrollment secret."""
    from app.api.v1.agents import (
        AGENT_PKG_DIR,
        _package_media_type,
        _verified_package_path,
    )

    await sync_agent_packages(db)
    pkg = await _latest_package_for_download(data.platform, db, data.flavor)
    if not pkg:
        raise HTTPException(
            404,
            f"No {data.platform} {data.flavor} agent package is published yet. Drop the package into "
            f"{AGENT_PKG_DIR}/{data.platform}/ and publish it from this page.",
        )
    file_path = await asyncio.to_thread(_verified_package_path, data.platform, pkg)
    package_sha256 = str(pkg["sha256"]).lower()

    controller_url = await _server_url(request, db)

    logger.info("agent %s package downloaded by user=%s", data.platform, user.id)

    filename = pkg["file_name"]
    media = _package_media_type(filename)
    return FileResponse(
        path=file_path,
        filename=filename,
        media_type=media,
        headers={
            "X-Controller-URL": controller_url,
            "X-Package-Version": pkg["version"],
            "X-Package-Sha256": package_sha256,
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Access-Control-Expose-Headers": (
                "Content-Disposition,X-Controller-URL,"
                "X-Package-Version,X-Package-Sha256"
            ),
        },
    )


async def _latest_package_for_download(
    platform: str, db: AsyncSession, flavor: str = FLAVOR_FULL,
) -> Optional[dict]:
    row = (await db.execute(
        text("""SELECT * FROM agent_packages
                WHERE platform = :p AND channel = 'stable' AND flavor = :fl AND is_latest = TRUE
                ORDER BY released_at DESC LIMIT 1"""),
        {"p": platform, "fl": flavor},
    )).mappings().first()
    return dict(row) if row else None


@fleet_router.get("/{agent_id}", response_model=AgentResponse)
async def get_agent(
    agent_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    row = (await db.execute(
        text("""SELECT a.*, p.name AS policy_name, st.name AS site_name,
                       s.display_name AS server_name,
                        clone_src.id AS clone_of_agent_id,
                        clone_src.hostname AS clone_of_hostname,
                       EXISTS (
                           SELECT 1 FROM agent_apm_credentials credential
                           JOIN apm_ingest_keys ingest_key
                             ON ingest_key.id = credential.key_id
                           WHERE credential.agent_id = a.id
                             AND ingest_key.enabled = TRUE
                             AND ingest_key.revoked_at IS NULL
                       ) AS apm_credential_bound
                FROM agents a
                LEFT JOIN agent_policies p ON p.id = a.policy_id
                LEFT JOIN sites st ON st.id = a.site_id
                LEFT JOIN servers s ON s.id = a.server_id
                 LEFT JOIN LATERAL (
                     SELECT src.id, src.hostname
                       FROM agent_registration_resolutions r
                       JOIN agents src ON src.id = r.source_agent_id
                      WHERE r.assigned_agent_id = a.id
                      ORDER BY r.approved_at DESC LIMIT 1
                 ) clone_src ON TRUE
                WHERE a.id = :id"""),
        {"id": agent_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Agent not found")
    return await _agent_response_detail(db, dict(row))


@fleet_router.post("/{agent_id}/authorize")
async def authorize_agent(
    agent_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    conflict = (await db.execute(
        text("SELECT pending_conflict_secret_hash FROM agents WHERE id = :id"),
        {"id": agent_id},
    )).first()
    if conflict and conflict[0]:
        raise HTTPException(
            409,
            "Agent has a registration conflict; accept or remove the replacement installation first",
        )
    affected = await _authorize_agents([agent_id], user.id, db)
    await db.commit()
    if not affected:
        raise HTTPException(404, "Agent not found")
    return {"ok": True, "authorization_state": "authorized"}


@fleet_router.post("/{agent_id}/clone-decision")
async def decide_pending_clone(
    agent_id: UUID,
    data: AgentCloneDecision,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Reinstall-or-block outcome for a pending cloned installation.

    ``replace_original`` hands the original agent identity to this
    installation (its protected pending-secret hash replaces the original's)
    and removes the clone entry; ``block`` refuses this installation for good.
    Either way the original agent is only changed by an explicit replace.
    """
    clone = (await db.execute(
        text("""SELECT a.id, a.hostname, a.version, a.install_id, a.last_ip,
                       a.pending_secret_hash, a.authorized_at,
                       r.id AS resolution_id, r.source_agent_id
                  FROM agents a
                  JOIN agent_registration_resolutions r
                    ON r.assigned_agent_id = a.id AND r.action = 'register_clone'
                 WHERE a.id = :id
                 FOR UPDATE OF a, r"""),
        {"id": agent_id},
    )).mappings().first()
    if not clone:
        raise HTTPException(404, "Not a cloned installation")
    if clone["authorized_at"] is not None:
        raise HTTPException(409, "This clone is already approved as a separate machine; revoke or delete it instead")

    if data.action == "replace_original":
        source_id = clone["source_agent_id"]
        if not source_id:
            raise HTTPException(409, "The original agent no longer exists; approve this installation instead")
        await db.execute(
            text("""UPDATE apm_ingest_keys AS key SET
                      enabled = FALSE, revoked_at = NOW(), rotated_at = NOW()
                    FROM agent_apm_credentials AS credential
                    WHERE credential.key_id = key.id
                      AND credential.agent_id = :id
                      AND key.revoked_at IS NULL"""),
            {"id": source_id},
        )
        await db.execute(text("DELETE FROM agent_apm_credentials WHERE agent_id = :id"), {"id": source_id})
        await db.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
        await db.execute(
            text("""UPDATE agents SET
                      pending_secret_hash = :pending,
                      hostname = COALESCE(:hostname, hostname),
                      version = COALESCE(:version, version),
                      current_version = COALESCE(:version, current_version),
                      install_id = COALESCE(:install_id, install_id),
                      last_ip = COALESCE(:ip, last_ip),
                      api_key_hash = NULL, api_key_prefix = NULL, api_key_rotated_at = NULL,
                      authorized_at = NOW(), authorized_by = :user,
                      revoked_at = NULL, revoked_by = NULL,
                      authorization_source = 'admin_replacement',
                      status = 'enrolling', updated_at = NOW()
                    WHERE id = :source"""),
            {
                "pending": clone["pending_secret_hash"], "hostname": clone["hostname"],
                "version": clone["version"], "install_id": clone["install_id"],
                "ip": clone["last_ip"], "user": user.id, "source": source_id,
            },
        )
        result = {"ok": True, "action": "replace_original", "agent_id": str(source_id),
                  "detail": "This installation takes over the original agent on its next poll"}
    else:
        await db.execute(
            text("""UPDATE agent_registration_resolutions SET
                      action = 'block', assigned_agent_id = NULL, assigned_agent_uid = NULL,
                      approved_by = :user, approved_at = NOW()
                    WHERE id = :rid"""),
            {"rid": clone["resolution_id"], "user": user.id},
        )
        await db.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
        result = {"ok": True, "action": "block",
                  "detail": "This installation is blocked; the original agent is unchanged"}

    await write_audit_log(
        db, actor=user, action=f"agent.clone.{data.action}",
        resource_type="agent", resource_id=str(agent_id),
        metadata={"source_agent_id": str(clone["source_agent_id"]) if clone["source_agent_id"] else None,
                  "candidate_hostname": clone["hostname"],
                  "candidate_ip": str(clone["last_ip"]) if clone["last_ip"] else None},
    )
    await db.commit()
    if data.action == "replace_original":
        invalidate_ingest_key_cache()
    return result


@fleet_router.post("/{agent_id}/resolve-registration-conflict")
async def resolve_registration_conflict(
    agent_id: UUID,
    data: AgentRegistrationConflictResolve,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Apply an administrator-reviewed outcome to a conflicting installation.

    Every decision is bound to the candidate pending-secret hash and optimistic
    conflict revision. IP address and hostname are display metadata only.
    """
    candidate = (await db.execute(
        text("""SELECT pending_conflict_secret_hash, registration_conflict_revision,
                       registration_conflict_ip,
                       registration_conflict_at, registration_conflict_attempts,
                       registration_conflict_install_id, registration_conflict_hostname,
                       registration_conflict_version, agent_uid, hostname, platform,
                       site_id, policy_id, update_ring, server_id
                FROM agents WHERE id = :id FOR UPDATE"""),
        {"id": agent_id},
    )).mappings().first()
    if not candidate:
        raise HTTPException(404, "Agent not found")
    if not candidate.get("pending_conflict_secret_hash"):
        raise HTTPException(409, "Agent no longer has a registration conflict")
    if str(candidate.get("registration_conflict_revision") or "") != str(data.conflict_revision):
        await db.rollback()
        raise HTTPException(
            409,
            "Registration candidate changed; refresh Agent Fleet and review it again",
        )

    candidate_hash = str(candidate["pending_conflict_secret_hash"])
    candidate_hostname = (
        str(candidate.get("registration_conflict_hostname") or candidate.get("hostname") or "Cloned server")
    )
    candidate_ip = candidate.get("registration_conflict_ip")
    candidate_version = candidate.get("registration_conflict_version")
    audit_metadata = {
        "decision": data.action,
        "candidate_ip": str(candidate_ip) if candidate_ip else None,
        "candidate_seen_at": candidate.get("registration_conflict_at"),
        "attempts": candidate.get("registration_conflict_attempts") or 0,
        "candidate_install_id": candidate.get("registration_conflict_install_id"),
        "candidate_hostname": candidate_hostname,
        "candidate_version": candidate_version,
    }

    clear_conflict = text("""UPDATE agents SET
              pending_conflict_secret_hash = NULL,
              registration_conflict_revision = NULL,
              registration_conflict_at = NULL,
              registration_conflict_ip = NULL,
              registration_conflict_attempts = 0,
              registration_conflict_install_id = NULL,
              registration_conflict_hostname = NULL,
              registration_conflict_version = NULL,
              updated_at = NOW()
            WHERE id = :id""")

    if data.action == "replace":
        # Revoke APM credentials while their provenance mapping still exists,
        # then invalidate the old host key before trusting the replacement.
        await db.execute(
            text("""UPDATE apm_ingest_keys AS key SET
                      enabled = FALSE, revoked_at = NOW(), rotated_at = NOW()
                    FROM agent_apm_credentials AS credential
                    WHERE credential.key_id = key.id
                      AND credential.agent_id = :id
                      AND key.revoked_at IS NULL"""),
            {"id": agent_id},
        )
        await db.execute(
            text("DELETE FROM agent_apm_credentials WHERE agent_id = :id"),
            {"id": agent_id},
        )
        await db.execute(
            text("""UPDATE agents SET
                      pending_secret_hash = pending_conflict_secret_hash,
                      pending_conflict_secret_hash = NULL,
                      registration_conflict_revision = NULL,
                      hostname = COALESCE(registration_conflict_hostname, hostname),
                      version = COALESCE(registration_conflict_version, version),
                      current_version = COALESCE(registration_conflict_version, current_version),
                      install_id = COALESCE(registration_conflict_install_id, install_id),
                      last_ip = COALESCE(registration_conflict_ip, last_ip),
                      api_key_hash = NULL,
                      api_key_prefix = NULL,
                      api_key_rotated_at = NULL,
                      authorized_at = NOW(),
                      authorized_by = :user,
                      revoked_at = NULL,
                      revoked_by = NULL,
                      authorization_source = 'admin_replacement',
                      status = 'enrolling',
                      registration_conflict_at = NULL,
                      registration_conflict_ip = NULL,
                      registration_conflict_attempts = 0,
                      registration_conflict_install_id = NULL,
                      registration_conflict_hostname = NULL,
                      registration_conflict_version = NULL,
                      updated_at = NOW()
                    WHERE id = :id"""),
            {"id": agent_id, "user": user.id},
        )
        result = {
            "ok": True,
            "action": "replace",
            "authorization_state": "authorized",
            "detail": "Replacement accepted; waiting for the agent to retry enrollment",
        }
    elif data.action == "block":
        await db.execute(
            text("""INSERT INTO agent_registration_resolutions
                      (reported_agent_uid, pending_secret_hash, action,
                       source_agent_id, conflict_revision, candidate_ip,
                       candidate_hostname, candidate_version, candidate_install_id,
                       approved_by)
                    VALUES (:uid, :pending, 'block', :source, :revision, :ip,
                            :hostname, :version, :install_id, :user)
                    ON CONFLICT (reported_agent_uid, pending_secret_hash) DO UPDATE SET
                      action = 'block', source_agent_id = EXCLUDED.source_agent_id,
                      assigned_agent_id = NULL, assigned_agent_uid = NULL,
                      conflict_revision = EXCLUDED.conflict_revision,
                      candidate_ip = EXCLUDED.candidate_ip,
                      candidate_hostname = EXCLUDED.candidate_hostname,
                      candidate_version = EXCLUDED.candidate_version,
                      candidate_install_id = EXCLUDED.candidate_install_id,
                      approved_by = EXCLUDED.approved_by, approved_at = NOW()"""),
            {
                "uid": candidate["agent_uid"], "pending": candidate_hash,
                "source": agent_id, "revision": data.conflict_revision,
                "ip": candidate_ip, "hostname": candidate_hostname,
                "version": candidate_version,
                "install_id": candidate.get("registration_conflict_install_id"),
                "user": user.id,
            },
        )
        await db.execute(clear_conflict, {"id": agent_id})
        result = {
            "ok": True,
            "action": "block",
            "authorization_state": "blocked",
            "detail": "This specific installation is blocked; the current agent remains unchanged",
        }
    else:
        assigned_uid = f"{str(candidate.get('platform') or 'agent')[:12]}-clone-{uuid4()}"
        display_name = (data.display_name or "").strip()
        if not display_name:
            display_name = f"{candidate_hostname} (clone{f' {candidate_ip}' if candidate_ip else ''})"
        display_name = display_name[:255]

        # The clone becomes a server of its own: one more license node.
        await license_capacity.ensure_can_add(db)
        server_row = (await db.execute(
            text("""INSERT INTO servers
                      (display_name, hostname, primary_ip, site_id, os_type,
                       collection_mode, status, tags)
                    VALUES (:display, :hostname, :ip, :site, :platform,
                            'agent', 'unknown', CAST(:tags AS jsonb))
                    RETURNING id"""),
            {
                "display": display_name, "hostname": candidate_hostname,
                "ip": candidate_ip, "site": candidate.get("site_id"),
                "platform": candidate.get("platform") or "other",
                "tags": json.dumps(["cloned-agent"]),
            },
        )).first()
        if not server_row:
            raise HTTPException(500, "Could not create a server record for the cloned installation")
        clone_server_id = server_row[0]

        auth_columns = ", authorized_at, authorized_by" if data.authorize else ""
        auth_values = ", NOW(), :user" if data.authorize else ""
        clone_source = "admin_clone" if data.authorize else "pending_clone"
        clone_row = (await db.execute(
            text(f"""INSERT INTO agents
                      (server_id, site_id, agent_uid, hostname, platform, version,
                       install_id, policy_id, pending_secret_hash,
                       authorization_source, status, current_version, last_ip,
                       update_ring{auth_columns})
                    VALUES (:server, :site, :uid, :hostname, :platform, :version,
                            :install_id, :policy, :pending,
                            :source, 'enrolling', :version, :ip, :ring{auth_values})
                    RETURNING id"""),
            {
                "server": clone_server_id, "site": candidate.get("site_id"),
                "uid": assigned_uid, "hostname": candidate_hostname,
                "platform": candidate.get("platform") or "other",
                "version": candidate_version,
                "install_id": candidate.get("registration_conflict_install_id"),
                "policy": candidate.get("policy_id"), "pending": candidate_hash,
                "source": clone_source, "ip": candidate_ip,
                "ring": candidate.get("update_ring") or "stable", "user": user.id,
            },
        )).first()
        if not clone_row:
            raise HTTPException(500, "Could not create an agent identity for the cloned installation")
        clone_agent_id = clone_row[0]

        await db.execute(
            text("""INSERT INTO agent_registration_resolutions
                      (reported_agent_uid, pending_secret_hash, action,
                       source_agent_id, assigned_agent_id, assigned_agent_uid,
                       conflict_revision, candidate_ip, candidate_hostname,
                       candidate_version, candidate_install_id, approved_by)
                    VALUES (:reported, :pending, 'register_clone', :source,
                            :assigned_agent, :assigned_uid, :revision, :ip,
                            :hostname, :version, :install_id, :user)"""),
            {
                "reported": candidate["agent_uid"], "pending": candidate_hash,
                "source": agent_id, "assigned_agent": clone_agent_id,
                "assigned_uid": assigned_uid, "revision": data.conflict_revision,
                "ip": candidate_ip, "hostname": candidate_hostname,
                "version": candidate_version,
                "install_id": candidate.get("registration_conflict_install_id"),
                "user": user.id,
            },
        )
        await db.execute(clear_conflict, {"id": agent_id})
        audit_metadata.update({
            "assigned_agent_id": str(clone_agent_id),
            "assigned_server_id": str(clone_server_id),
            "assigned_agent_uid": assigned_uid,
            "authorize_immediately": data.authorize,
            "display_name": display_name,
        })
        result = {
            "ok": True,
            "action": "register_clone",
            "agent_id": str(clone_agent_id),
            "server_id": str(clone_server_id),
            "assigned_agent_uid": assigned_uid,
            "authorization_state": "authorized" if data.authorize else "pending",
            "detail": "A separate identity was assigned; waiting for the clone to retry enrollment",
        }

    await write_audit_log(
        db,
        actor=user,
        action=f"agent.registration_conflict.{data.action}",
        resource_type="agent",
        resource_id=str(agent_id),
        metadata=audit_metadata,
    )
    await db.commit()
    if data.action == "replace":
        invalidate_ingest_key_cache()
    return result


@fleet_router.post("/{agent_id}/revoke")
async def revoke_agent(
    agent_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    affected = await _revoke_agents([agent_id], user.id, db)
    await db.commit()
    if not affected:
        raise HTTPException(404, "Agent not found")
    invalidate_ingest_key_cache()
    return {"ok": True, "authorization_state": "revoked"}


@fleet_router.post("/{agent_id}/rotate-certificate")
async def rotate_certificate(
    agent_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    await db.execute(
        text("""INSERT INTO agent_commands (agent_id, command, requested_by)
                VALUES (:aid, 'rotate_certificate', :u)"""),
        {"aid": agent_id, "u": user.id},
    )
    await db.commit()
    return {"ok": True}


@fleet_router.post("/{agent_id}/request-diagnostics")
async def request_diagnostics(
    agent_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    row = (await db.execute(
        text("""INSERT INTO agent_commands (agent_id, command, requested_by)
                VALUES (:aid, 'upload_diagnostics', :u) RETURNING id"""),
        {"aid": agent_id, "u": user.id},
    )).first()
    await db.execute(
        text("""INSERT INTO agent_diagnostics (agent_id, requested_by, status)
                VALUES (:aid, :u, 'requested')"""),
        {"aid": agent_id, "u": user.id},
    )
    await db.commit()
    return {"ok": True, "command_id": str(row[0])}


# ── On-demand agent commands ────────────────────────────────────────
# The agent implements collect_now and refresh_config but nothing could
# queue them, so an operator had to wait out the collection interval to see
# a change. Only commands the agent actually implements are accepted —
# queueing an unsupported one just produces a failed row in its history.

AGENT_ON_DEMAND_COMMANDS = {
    "collect_now": "Collect now",
    "refresh_config": "Refresh config",
    "status": "Status report",
}


@fleet_router.post("/{agent_id}/commands/{command}")
async def queue_agent_command(
    agent_id: UUID,
    command: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    if command not in AGENT_ON_DEMAND_COMMANDS:
        raise HTTPException(
            400,
            f"Unsupported command '{command}'. Supported: "
            + ", ".join(sorted(AGENT_ON_DEMAND_COMMANDS)),
        )
    agent = (await db.execute(
        text("SELECT id, status FROM agents WHERE id = :id"), {"id": agent_id},
    )).mappings().first()
    if not agent:
        raise HTTPException(404, "Agent not found")
    if agent["status"] == "disabled":
        raise HTTPException(409, "Agent is disabled; enable it before sending commands")

    # Don't stack duplicates the agent hasn't picked up yet.
    pending = (await db.execute(
        text("""SELECT id FROM agent_commands
                WHERE agent_id = :aid AND command = :cmd
                  AND status IN ('queued', 'sent')
                LIMIT 1"""),
        {"aid": agent_id, "cmd": command},
    )).first()
    if pending:
        return {"ok": True, "queued": False, "command": command,
                "detail": f"{AGENT_ON_DEMAND_COMMANDS[command]} is already queued"}

    await db.execute(
        text("""INSERT INTO agent_commands (agent_id, command, requested_by)
                VALUES (:aid, :cmd, :u)"""),
        {"aid": agent_id, "cmd": command, "u": user.id},
    )
    await db.commit()
    return {"ok": True, "queued": True, "command": command,
            "detail": f"{AGENT_ON_DEMAND_COMMANDS[command]} queued"}


@fleet_router.post("/{agent_id}/set-update-ring")
async def set_update_ring(
    agent_id: UUID,
    ring: str = Query(..., regex="^(canary|beta|stable|pinned)$"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    await db.execute(
        text("UPDATE agents SET update_ring = :r, updated_at = NOW() WHERE id = :id"),
        {"r": ring, "id": agent_id},
    )
    await db.commit()
    return {"ok": True}


@fleet_router.delete("/{agent_id}")
async def delete_agent(
    agent_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    """Remove an agent record (offline leftovers, decommissioned hosts).

    The uninstalled/retired agent's key stops authenticating immediately;
    a live host can re-enroll with a fresh token. The server row is kept.
    """
    # Deleting the provenance row alone would cascade agent_apm_credentials but
    # leave its apm_ingest_keys row enabled and orphaned. Revoke both credential
    # families while the mapping still exists, then remove the agent.
    affected = await _revoke_agents([agent_id], user.id, db)
    if not affected:
        await db.rollback()
        raise HTTPException(404, "Agent not found")
    res = await db.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
    await db.commit()
    if res.rowcount == 0:
        raise HTTPException(404, "Agent not found")
    invalidate_ingest_key_cache()
    return {"ok": True}


PROFILE_CHANGE_CAPABILITY = "monitoring_profile_v1"


def profile_change_skip_reason(agent: dict, target_flavor: str, published_flavors: set[str]) -> Optional[str]:
    """Why an agent cannot take a monitoring-profile change, or None."""
    if agent.get("platform") != "windows":
        return "Only Windows agents support monitoring-profile changes"
    if agent.get("status") == "disabled":
        return "The agent is disabled"
    if PROFILE_CHANGE_CAPABILITY not in {str(c) for c in _json_list(agent.get("capabilities"))}:
        return ("Upgrade the agent to 1.14.2 or later first; current-user "
                "installations cannot change their profile remotely")
    if agent.get("package_flavor") != target_flavor and target_flavor not in published_flavors:
        package = "server-monitoring" if target_flavor == "core" else "APM"
        return f"No {package} package is published on this appliance"
    return None


async def _queue_profile_change(
    ids: list, data: AgentBulkAction, user_id: Any, db: AsyncSession,
) -> tuple[int, list[dict]]:
    """Queue set_monitoring_profile for every agent that can take it.

    Server monitoring only runs on the core package and any profile with APM
    on the full package; agents swap packages themselves, downloading from
    this appliance, so the needed package must be published here.
    """
    if not data.monitoring_profile:
        raise HTTPException(400, "monitoring_profile required")
    target_flavor = "core" if data.monitoring_profile == "infrastructure" else "full"
    published_flavors = {
        row[0] for row in (await db.execute(
            text("""SELECT DISTINCT flavor FROM agent_packages
                    WHERE platform = 'windows' AND channel = 'stable'"""),
        )).all()
    }
    agents = (await db.execute(
        text("""SELECT id, hostname, platform, status, capabilities, package_flavor
                FROM agents WHERE id = ANY(:ids)"""),
        {"ids": ids},
    )).mappings().all()
    params = json.dumps({
        "profile": data.monitoring_profile,
        "remove_instrumentation": data.remove_instrumentation,
    })
    queued, skipped = 0, []
    for agent in agents:
        reason = profile_change_skip_reason(dict(agent), target_flavor, published_flavors)
        if reason:
            skipped.append({"agent_id": str(agent["id"]), "hostname": agent["hostname"], "reason": reason})
            continue
        await db.execute(
            text("""INSERT INTO agent_commands (agent_id, command, params, requested_by)
                    VALUES (:aid, 'set_monitoring_profile', :p, :u)"""),
            {"aid": agent["id"], "p": params, "u": user_id},
        )
        queued += 1
    return queued, skipped


@fleet_router.post("/bulk")
async def fleet_bulk_action(
    data: AgentBulkAction,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    if not data.agent_ids:
        return {"ok": True, "affected": 0}
    ids = list(data.agent_ids)
    affected = len(ids)
    skipped: list[dict] = []
    apm_keys_changed = False
    if data.action == "authorize":
        affected = await _authorize_agents(ids, user.id, db)
    elif data.action == "revoke":
        affected = await _revoke_agents(ids, user.id, db)
        apm_keys_changed = affected > 0
    elif data.action == "change_policy":
        if not data.policy_id:
            raise HTTPException(400, "policy_id required")
        await db.execute(
            text("UPDATE agents SET policy_id = :p, updated_at = NOW() WHERE id = ANY(:ids)"),
            {"p": data.policy_id, "ids": ids},
        )
    elif data.action == "change_update_ring":
        if not data.update_ring:
            raise HTTPException(400, "update_ring required")
        await db.execute(
            text("UPDATE agents SET update_ring = :r, updated_at = NOW() WHERE id = ANY(:ids)"),
            {"r": data.update_ring, "ids": ids},
        )
    elif data.action == "trigger_upgrade":
        if data.target_version:
            # Agents download the target from this appliance, so an unknown
            # or mistyped version would only fail later on every host.
            published = (await db.execute(
                text("""SELECT 1 FROM agent_packages
                        WHERE version = :v AND channel = 'stable' LIMIT 1"""),
                {"v": data.target_version.strip().lstrip("vV")},
            )).first()
            if not published:
                raise HTTPException(
                    400,
                    f"Agent version {data.target_version} is not published on this appliance. "
                    "Copy its packages to the artifact store first.",
                )
            data.target_version = data.target_version.strip().lstrip("vV")
        packages = (await db.execute(
            text("""SELECT platform, flavor, version, signature IS NOT NULL AS signed
                    FROM agent_packages WHERE arch = 'amd64' AND channel = 'stable'
                    AND (version = :target OR (CAST(:target AS TEXT) IS NULL AND is_latest))"""),
            {"target": data.target_version},
        )).mappings().all()
        agents = (await db.execute(
            text("""SELECT id, hostname, platform, status, capabilities, package_flavor,
                           current_version, version, authorized_at, revoked_at
                    FROM agents WHERE id = ANY(:ids)"""),
            {"ids": ids},
        )).mappings().all()
        ids = []
        for agent in agents:
            reason = linux_upgrades.skip_reason(agent, packages)
            if reason:
                skipped.append({"agent_id": str(agent["id"]), "hostname": agent["hostname"],
                                "reason": reason})
            else:
                ids.append(agent["id"])
        affected = len(ids)
        await db.execute(
            text("""UPDATE agents SET desired_version = COALESCE(:v, desired_version), updated_at = NOW()
                    WHERE id = ANY(:ids)"""),
            {"v": data.target_version, "ids": ids},
        )
        for aid in ids:
            await db.execute(
                text("""INSERT INTO agent_commands (agent_id, command, params, requested_by)
                        VALUES (:aid, 'upgrade_agent', :p, :u)"""),
                {"aid": aid, "p": json.dumps({"version": data.target_version}), "u": user.id},
            )
    elif data.action == "request_diagnostics":
        for aid in ids:
            await db.execute(
                text("""INSERT INTO agent_commands (agent_id, command, requested_by)
                        VALUES (:aid, 'upload_diagnostics', :u)"""),
                {"aid": aid, "u": user.id},
            )
            await db.execute(
                text("""INSERT INTO agent_diagnostics (agent_id, requested_by, status)
                        VALUES (:aid, :u, 'requested')"""),
                {"aid": aid, "u": user.id},
            )
    elif data.action == "rotate_certificate":
        for aid in ids:
            await db.execute(
                text("""INSERT INTO agent_commands (agent_id, command, requested_by)
                        VALUES (:aid, 'rotate_certificate', :u)"""),
                {"aid": aid, "u": user.id},
            )
    elif data.action == "change_monitoring_profile":
        affected, skipped = await _queue_profile_change(ids, data, user.id, db)
    elif data.action == "disable":
        await db.execute(
            text("UPDATE agents SET status = 'disabled', updated_at = NOW() WHERE id = ANY(:ids)"),
            {"ids": ids},
        )
    elif data.action == "enable":
        await db.execute(
            text("""UPDATE agents SET status = 'enrolling', updated_at = NOW()
                    WHERE id = ANY(:ids) AND status = 'disabled'"""),
            {"ids": ids},
        )
    else:
        raise HTTPException(400, "Unknown action")
    await db.commit()
    if apm_keys_changed:
        invalidate_ingest_key_cache()
    return {"ok": True, "affected": affected, "skipped": skipped}


# ── Server monitoring overview KPIs ─────────────────────────────────

@overview_router.get("/overview")
async def overview(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    scope = await scoping.visible_tags(db, user)
    scope_sql = f" WHERE {scoping.jsonb_tags_visible('s.tags')}" if scope is not None else ""
    scope_params = {scoping.SCOPE_PARAM: scope} if scope is not None else {}

    counts = (await db.execute(
        text(f"SELECT s.status, COUNT(*) FROM servers s{scope_sql} GROUP BY s.status"),
        scope_params,
    )).all()
    status_counts = {r[0]: r[1] for r in counts}
    total_row = (await db.execute(
        text(f"SELECT COUNT(*) FROM servers s{scope_sql}"), scope_params,
    )).first()
    total = total_row[0] if total_row else 0

    os_counts_rows = (await db.execute(
        text(f"SELECT s.os_type, COUNT(*) FROM servers s{scope_sql} GROUP BY s.os_type"),
        scope_params,
    )).all()
    os_counts = {r[0]: r[1] for r in os_counts_rows}

    agent_scope_sql = (
        f" JOIN servers s ON s.id = a.server_id WHERE {scoping.jsonb_tags_visible('s.tags')}"
        if scope is not None else ""
    )
    agent_counts_rows = (await db.execute(
        text(f"SELECT a.status, COUNT(*) FROM agents a{agent_scope_sql} GROUP BY a.status"),
        scope_params,
    )).all()
    agent_counts = {r[0]: r[1] for r in agent_counts_rows}

    site_scope_sql = f" AND {scoping.jsonb_tags_visible('srv.tags')}" if scope is not None else ""
    sites_rows = (await db.execute(
        text(f"""SELECT s.id, s.name, COUNT(srv.id) AS cnt
                FROM sites s
                LEFT JOIN servers srv ON srv.site_id = s.id{site_scope_sql}
                GROUP BY s.id, s.name
                ORDER BY cnt DESC LIMIT 10"""),
        scope_params,
    )).all()
    sites = [{"id": str(r[0]), "name": r[1], "server_count": r[2]} for r in sites_rows]

    top_cpu, top_memory, top_disk, top_network = await asyncio.gather(
        asyncio.to_thread(query_top_pressure, "cpu", 5),
        asyncio.to_thread(query_top_pressure, "memory", 5),
        asyncio.to_thread(query_top_pressure, "disk", 5),
        asyncio.to_thread(query_top_pressure, "network", 5),
    )

    # Enrich with display names. The join is also the filter: metrics for
    # servers that no longer exist (or are hidden by scope) are dropped.
    async def _hydrate(items: list[dict]) -> list[dict]:
        if not items:
            return []
        ids = [it["server_id"] for it in items]
        rows = (await db.execute(
            text(f"""SELECT id, display_name, hostname FROM servers s
                     WHERE id = ANY(:ids){' AND ' + scoping.jsonb_tags_visible('s.tags')
                                          if scope is not None else ''}"""),
            {"ids": ids, **scope_params},
        )).mappings().all()
        by_id = {str(r["id"]): r for r in rows}
        out = []
        for it in items:
            r = by_id.get(it["server_id"])
            if r:
                out.append({
                    **it,
                    "display_name": r["display_name"],
                    "hostname": r.get("hostname"),
                })
        return out

    return {
        "total": total,
        "status_counts": status_counts,
        "os_counts": os_counts,
        "agent_counts": agent_counts,
        "sites": sites,
        "top_cpu": await _hydrate(top_cpu),
        "top_memory": await _hydrate(top_memory),
        "top_disk": await _hydrate(top_disk),
        "top_network": await _hydrate(top_network),
    }


# ── Software baselines (compliance) ──────────────────────────────────

def _baseline_rule_row(row: dict) -> BaselineRuleResponse:
    return BaselineRuleResponse(
        id=str(row["id"]),
        baseline_id=str(row["baseline_id"]),
        rule_type=row["rule_type"],
        package_match=row["package_match"],
        match_type=row["match_type"],
        min_version=row.get("min_version"),
        severity=row["severity"],
        notes=row.get("notes"),
        created_at=row["created_at"],
    )


def _baseline_row(row: dict, rules: list[dict] | None = None) -> BaselineResponse:
    return BaselineResponse(
        id=str(row["id"]),
        name=row["name"],
        description=row.get("description"),
        enabled=bool(row["enabled"]),
        os_type=row.get("os_type"),
        site_id=str(row["site_id"]) if row.get("site_id") else None,
        site_name=row.get("site_name"),
        match_tags=[str(t) for t in _json_list(row.get("match_tags"))],
        alerting=bool(row.get("alerting", True)),
        rule_count=len(rules) if rules is not None else row.get("rule_count") or 0,
        servers_evaluated=row.get("servers_evaluated") or 0,
        servers_compliant=row.get("servers_compliant") or 0,
        violations=row.get("violations") or 0,
        rules=[_baseline_rule_row(r) for r in (rules or [])],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


_BASELINE_STATS_SQL = "WITH valid_results AS (" + VALID_RESULTS_SQL + ")" + """
    SELECT b.*, st.name AS site_name,
           (SELECT COUNT(*) FROM software_baseline_rules r WHERE r.baseline_id = b.id) AS rule_count,
           (SELECT COUNT(DISTINCT res.server_id) FROM valid_results res
             WHERE res.baseline_id = b.id) AS servers_evaluated,
           (SELECT COUNT(*) FROM (
               SELECT res.server_id FROM valid_results res WHERE res.baseline_id = b.id
               GROUP BY res.server_id HAVING bool_and(res.status = 'compliant')
                 AND COUNT(*) = (SELECT COUNT(*) FROM software_baseline_rules br WHERE br.baseline_id = b.id)
           ) complete) AS servers_compliant,
           (SELECT COUNT(*) FROM valid_results res
             WHERE res.baseline_id = b.id AND res.status != 'compliant') AS violations
    FROM software_baselines b
    LEFT JOIN sites st ON st.id = b.site_id
"""


async def _load_baseline(db: AsyncSession, baseline_id: UUID, user: User, *, include_stats: bool = True) -> BaselineResponse:
    scope = await scoping.visible_tags(db, user) if include_stats else None
    query = _BASELINE_STATS_SQL if include_stats else "SELECT b.*, st.name AS site_name FROM software_baselines b LEFT JOIN sites st ON st.id=b.site_id"
    row = (await db.execute(
        text(query + " WHERE b.id = :id"), {"id": baseline_id, **scope_params(scope)},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Baseline not found")
    rules = (await db.execute(
        text("SELECT * FROM software_baseline_rules WHERE baseline_id = :id ORDER BY package_match"),
        {"id": baseline_id},
    )).mappings().all()
    return _baseline_row(dict(row), [dict(r) for r in rules])


@baselines_router.get("")
async def list_baselines(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    scope = await scoping.visible_tags(db, user)
    rows = (await db.execute(text(_BASELINE_STATS_SQL + " ORDER BY b.name"), scope_params(scope))).mappings().all()
    items = []
    for row in rows:
        rules = (await db.execute(
            text("SELECT * FROM software_baseline_rules WHERE baseline_id = :id ORDER BY package_match"),
            {"id": row["id"]},
        )).mappings().all()
        items.append(_baseline_row(dict(row), [dict(r) for r in rules]))
    return {"items": items}


async def _insert_rules(db: AsyncSession, baseline_id: str, rules) -> None:
    from app.services import patch_inventory
    for r in rules:
        if r.rule_type == "required_kb":
            # One or more KB numbers (any satisfies the rule), stored as written
            # by parse_kbs; versions and match types do not apply.
            try:
                kbs = patch_inventory.parse_kbs(r.package_match)
            except patch_inventory.PatchError as exc:
                raise HTTPException(422, str(exc)) from exc
            r = r.model_copy(update={"package_match": ", ".join(kbs), "match_type": "exact", "min_version": None})
        await db.execute(
            text("""INSERT INTO software_baseline_rules
                        (baseline_id, rule_type, package_match, match_type, min_version, severity, notes)
                    VALUES (:bid, :rt, :pm, :mt, :mv, :sev, :notes)"""),
            {"bid": baseline_id, "rt": r.rule_type, "pm": r.package_match,
             "mt": r.match_type, "mv": r.min_version, "sev": r.severity, "notes": r.notes},
        )


@baselines_router.post("", response_model=BaselineResponse)
async def create_baseline(
    data: BaselineCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    dup = (await db.execute(
        text("SELECT 1 FROM software_baselines WHERE name = :n"), {"n": data.name},
    )).first()
    if dup:
        raise HTTPException(409, "A baseline with this name already exists")

    row = (await db.execute(
        text("""INSERT INTO software_baselines
                    (name, description, enabled, os_type, site_id, match_tags, alerting, created_by)
                VALUES (:n, :d, :en, :os, :site, CAST(:tags AS jsonb), :al, :cb)
                RETURNING id"""),
        {"n": data.name, "d": data.description, "en": data.enabled, "os": data.os_type,
         "site": data.site_id, "tags": json.dumps(data.match_tags or []),
         "al": data.alerting, "cb": user.id},
    )).first()
    baseline_id = str(row[0])
    await _insert_rules(db, baseline_id, data.rules)
    await db.commit()

    from app.services.baseline_service import evaluate_baseline
    await evaluate_baseline(db, baseline_id)
    return await _load_baseline(db, UUID(baseline_id), user)


@baselines_router.get("/{baseline_id}", response_model=BaselineResponse)
async def get_baseline(
    baseline_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await _load_baseline(db, baseline_id, user)


@baselines_router.get("/{baseline_id}/coverage")
async def baseline_coverage(
    baseline_id: UUID,
    q: str = Query('', max_length=255),
    status: Literal['all', 'compliant', 'violated', 'not_evaluated'] = 'all',
    sort: Literal['status', 'server_name', 'primary_ip', 'violations', 'checked', 'evaluated_at'] = 'status',
    order: Literal['asc', 'desc'] = 'asc',
    page: int = Query(1, ge=1, le=1_000_000),
    page_size: int = Query(50, ge=1, le=250),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission('servers.view')),
):
    from app.services.baseline_report import coverage_report
    baseline = await _load_baseline(db, baseline_id, user, include_stats=False)
    return await coverage_report(db, baseline.model_dump(mode='json'), await scoping.visible_tags(db, user),
                                 q=q, status=status, sort=sort, order=order, page=page, page_size=page_size)


@baselines_router.get("/{baseline_id}/servers/{server_id}/checks")
async def baseline_server_checks(
    baseline_id: UUID,
    server_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission('servers.view')),
):
    from app.services.baseline_report import server_checks
    return await server_checks(db, baseline_id, server_id, await scoping.visible_tags(db, user))


@baselines_router.patch("/{baseline_id}", response_model=BaselineResponse)
async def update_baseline(
    baseline_id: UUID,
    data: BaselineUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    sets, params = [], {"id": baseline_id}
    for field in ("name", "description", "enabled", "alerting"):
        v = getattr(data, field)
        if v is not None:
            sets.append(f"{field} = :{field}")
            params[field] = v
    if data.os_type is not None or data.clear_os_type:
        sets.append("os_type = :os_type")
        params["os_type"] = None if data.clear_os_type else data.os_type
    if data.site_id is not None or data.clear_site:
        sets.append("site_id = :site_id")
        params["site_id"] = None if data.clear_site else data.site_id
    if data.match_tags is not None:
        sets.append("match_tags = CAST(:match_tags AS jsonb)")
        params["match_tags"] = json.dumps(data.match_tags)

    if sets:
        res = await db.execute(
            text(f"UPDATE software_baselines SET {', '.join(sets)}, updated_at = NOW() WHERE id = :id"),
            params,
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Baseline not found")

    if data.rules is not None:
        # Replace-all: cascade clears old results; alerts resolve on re-eval.
        await db.execute(
            text("DELETE FROM software_baseline_rules WHERE baseline_id = :id"),
            {"id": baseline_id},
        )
        await _insert_rules(db, str(baseline_id), data.rules)
    await db.commit()

    from app.services.baseline_service import evaluate_baseline
    await evaluate_baseline(db, str(baseline_id))
    return await _load_baseline(db, baseline_id, user)


@baselines_router.delete("/{baseline_id}")
async def delete_baseline(
    baseline_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    res = await db.execute(
        text("DELETE FROM software_baselines WHERE id = :id"), {"id": baseline_id},
    )
    if res.rowcount == 0:
        raise HTTPException(404, "Baseline not found")
    # Close any alerts this baseline raised.
    await db.execute(
        text("""UPDATE alerts SET status = 'resolved', resolved_at = NOW()
                WHERE status = 'active' AND metadata->>'baseline_id' = :bid"""),
        {"bid": str(baseline_id)},
    )
    await db.commit()
    return {"ok": True}


@baselines_router.post("/{baseline_id}/evaluate")
async def evaluate_baseline_now(
    baseline_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.manage")),
):
    from app.services.baseline_service import evaluate_baseline
    n = await evaluate_baseline(db, str(baseline_id))
    return {"ok": True, "servers_evaluated": n}


@baselines_router.get("/{baseline_id}/results")
async def baseline_results(
    baseline_id: UUID,
    status: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Per-server outcomes for one baseline, violations first."""
    where = "res.baseline_id = :bid"
    params: dict[str, Any] = {"bid": baseline_id}
    params.update(scope_params(await scoping.visible_tags(db, user)))
    if status:
        where += " AND res.status = :st"
        params["st"] = status
    rows = (await db.execute(
        text("WITH valid_results AS (" + VALID_RESULTS_SQL + ")" + f"""SELECT res.server_id, res.rule_id, res.status, res.found_package,
                        res.found_version, res.expected, res.severity,
                        res.first_failed_at, res.evaluated_at,
                        s.display_name AS server_name, s.hostname, s.os_type,
                        br.rule_type, br.package_match, br.match_type, br.min_version
                 FROM valid_results res
                 JOIN servers s ON s.id = res.server_id
                 JOIN software_baseline_rules br ON br.id = res.rule_id
                 WHERE {where}
                 ORDER BY (res.status = 'compliant'), s.display_name, br.package_match"""),
        params,
    )).mappings().all()
    return {"items": [dict(r) for r in rows]}
