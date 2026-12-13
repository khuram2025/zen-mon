"""Agent-facing APM control plane.

The host agent authenticates with its existing ``zpa_`` credential. This
router mints an agent-scoped ``zpi_`` ingest key and accepts the process/runtime
inventory produced by the local APM worker. Plaintext ingest keys are returned
only by the enrollment response and are never stored by the controller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.agents import _authenticate as authenticate_agent
from app.api.v1.agents import _strip_bearer
from app.api.v1.apm import _new_ingest_key, invalidate_ingest_key_cache, supporting_runtime
from app.core.database import get_ch_client, get_db
from app.core.security import get_current_user, require_permission
from app.models.user import User
from app.services.audit_service import write_audit_log


router = APIRouter(prefix="/agents/apm", tags=["Agent APM"])
admin_router = APIRouter(prefix="/apm", tags=["APM agent discovery"])
logger = logging.getLogger("zenplus.apm.agents")

RuntimeT = Literal[
    "dotnet", "dotnet_framework", "java", "node", "python", "iis", "other"
]
InstrumentationStateT = Literal["none", "pending", "active", "failed", "unsupported"]


class AgentAPMEnrollRequest(BaseModel):
    environment: str = Field(default="prod", min_length=1, max_length=64)


class AgentAPMEnrollResponse(BaseModel):
    key: str
    key_id: uuid.UUID
    environment: str
    traces_path: str = "/v1/traces"


class DiscoveredProcess(BaseModel):
    process_key: str = Field(..., min_length=8, max_length=128)
    pid: int = Field(default=0, ge=0)
    ppid: int = Field(default=0, ge=0)
    exe_path: str = Field(default="", max_length=4096)
    cmdline: str = Field(default="", max_length=16384)
    runtime: RuntimeT = "other"
    runtime_version: str = Field(default="", max_length=128)
    service_name_guess: str = Field(default="", max_length=255)
    windows_service: Optional[str] = Field(default=None, max_length=255)
    iis_site: Optional[str] = Field(default=None, max_length=255)
    iis_app_pool: Optional[str] = Field(default=None, max_length=255)
    listening_ports: list[int] = Field(default_factory=list, max_length=256)
    instrumentation_state: InstrumentationStateT = "none"
    otel_detected: bool = False
    otel_endpoint: Optional[str] = Field(default=None, max_length=2048)
    artifact_path: str = Field(default="", max_length=4096)
    artifact_fingerprint: str = Field(default="", max_length=64, pattern=r"^(?:[0-9a-f]{64})?$")
    artifact_modified_at: Optional[datetime] = None


class DiscoveryReport(BaseModel):
    processes: list[DiscoveredProcess] = Field(default_factory=list, max_length=5000)


class DiscoveryAccepted(BaseModel):
    accepted: int
    reported_at: datetime


class InstrumentationRequest(BaseModel):
    enabled: bool
    restart: bool = False
    include_supporting: bool = False
    service_name: Optional[str] = Field(default=None, max_length=255)
    environment: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


async def _record_agent_deployment(db: AsyncSession, *, agent: dict, process: DiscoveredProcess) -> bool:
    # A successful removal supersedes any previous installation. A restart
    # or failed change says nothing about the effective application identity.
    command = (await db.execute(
        text("""
            SELECT command, params, completed_at FROM agent_commands
            WHERE agent_id = :agent_id AND command IN ('apm_instrument', 'apm_uninstrument')
              AND (params->>'process_key' = :process_key
                   OR (params->>'target_kind' = :target_kind
                       AND params->>'target_name' = NULLIF(:target_name, '')))
              AND status = 'succeeded'
            ORDER BY completed_at DESC NULLS LAST, created_at DESC LIMIT 1
        """),
        {"agent_id": agent["id"], "process_key": process.process_key,
         "target_kind": "iis_app_pool" if process.iis_app_pool else "windows_service",
         "target_name": process.iis_app_pool or process.windows_service or ""},
    )).mappings().first()
    manual = (await db.execute(text("""
        SELECT s.name, e.name FROM apm_runtime_mappings m
        JOIN apm_services s ON s.id = m.service_id JOIN apm_environments e ON e.id = s.env_id
        WHERE m.agent_id = :agent AND m.server_id = :server AND m.process_key = :process
          AND m.updated_at > COALESCE(CAST(:changed AS timestamptz), '-infinity')
    """), {"agent": agent["id"], "server": agent["server_id"], "process": process.process_key,
           "changed": command["completed_at"] if command else None})).first()
    if manual:
        params = {"service_name": manual[0], "environment": manual[1]}
    elif command and command["command"] == "apm_instrument":
        params = command["params"] or {}
    else:
        return False
    service_name = str(params.get("service_name") or "").strip()
    environment = str(params.get("environment") or "").strip()
    if not service_name or not environment:
        return False
    env = (await db.execute(
        text("SELECT id FROM apm_environments WHERE name = :name"), {"name": environment},
    )).first()
    if not env:
        return False
    service_id = (await db.execute(
        text("""
            INSERT INTO apm_services (name, env_id, language, health)
            VALUES (:name, :env_id, :language, 'no_data')
            ON CONFLICT (name, env_id) DO UPDATE SET
                language = COALESCE(apm_services.language, EXCLUDED.language),
                updated_at = NOW()
            RETURNING id
        """),
        {"name": service_name, "env_id": env[0], "language": process.runtime},
    )).first()[0]
    metadata = {
        "detected_by": "zenplus_agent", "agent_id": str(agent["id"]),
        "server_id": str(agent["server_id"]), "process_key": process.process_key,
        "windows_service": process.windows_service,
        "artifact_path": process.artifact_path,
        "artifact_modified_at": process.artifact_modified_at.isoformat() if process.artifact_modified_at else None,
    }
    await db.execute(
        text("""
            INSERT INTO apm_deployments
                (service_id, version, env_id, deployed_at, metadata)
            VALUES (:service_id, :version, :env_id,
                    COALESCE(:modified_at, NOW()), CAST(:metadata AS jsonb))
        """),
        {"service_id": service_id,
         "version": "artifact-" + process.artifact_fingerprint[:12],
         "env_id": env[0], "modified_at": process.artifact_modified_at,
         "metadata": json.dumps(metadata)},
    )
    return True


async def _agent_from_headers(
    db: AsyncSession,
    x_agent_id: str,
    authorization: str,
) -> dict:
    return await authenticate_agent(
        x_agent_id, _strip_bearer(authorization), db
    )


@router.post("/enroll", response_model=AgentAPMEnrollResponse, status_code=201)
async def enroll_agent_apm(
    body: AgentAPMEnrollRequest,
    db: AsyncSession = Depends(get_db),
    x_agent_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    agent = await _agent_from_headers(db, x_agent_id, authorization)
    if not agent.get("server_id"):
        raise HTTPException(409, "Agent is not attached to a server")

    env = (await db.execute(
        text("SELECT id, name FROM apm_environments WHERE name = :name"),
        {"name": body.environment},
    )).mappings().first()
    if not env:
        raise HTTPException(400, f"Unknown APM environment '{body.environment}'")

    # A call means that the host has no recoverable local APM credential.
    # Revoke any prior key before minting a replacement; the plaintext value
    # cannot and must not be recovered from Postgres.
    prior = (await db.execute(
        text("SELECT key_id FROM agent_apm_credentials WHERE agent_id = :aid"),
        {"aid": agent["id"]},
    )).first()
    if prior:
        await db.execute(
            text(
                "UPDATE apm_ingest_keys SET enabled = FALSE, revoked_at = NOW(), "
                "rotated_at = NOW() WHERE id = :kid AND revoked_at IS NULL"
            ),
            {"kid": prior[0]},
        )

    plaintext, key_hash, key_prefix = _new_ingest_key("sdk")
    row = (await db.execute(
        text(
            """
            INSERT INTO apm_ingest_keys
                (name, kind, key_hash, key_prefix, env_id, origin_allowlist)
            VALUES (:name, 'sdk', :hash, :prefix, :env, '[]'::jsonb)
            RETURNING id
            """
        ),
        {
            "name": f"ZenPlus agent {agent['id']}",
            "hash": key_hash,
            "prefix": key_prefix,
            "env": env["id"],
        },
    )).first()
    key_id = row[0]
    await db.execute(
        text(
            """
            INSERT INTO agent_apm_credentials (agent_id, key_id)
            VALUES (:aid, :kid)
            ON CONFLICT (agent_id) DO UPDATE SET
                key_id = EXCLUDED.key_id,
                rotated_at = NOW()
            """
        ),
        {"aid": agent["id"], "kid": key_id},
    )
    await db.commit()
    invalidate_ingest_key_cache()
    return AgentAPMEnrollResponse(
        key=plaintext,
        key_id=key_id,
        environment=str(env["name"]),
    )


@router.post("/discovery", response_model=DiscoveryAccepted)
async def report_discovery(
    body: DiscoveryReport,
    db: AsyncSession = Depends(get_db),
    x_agent_id: str = Header(default=""),
    authorization: str = Header(default=""),
):
    agent = await _agent_from_headers(db, x_agent_id, authorization)
    server_id = agent.get("server_id")
    if not server_id:
        raise HTTPException(409, "Agent is not attached to a server")

    # Agent 1.9+ reports a stable IIS app-pool identity. Remove legacy 1.8.x
    # w3wp rows that had PID/cmdline-derived keys so the UI does not show old
    # duplicate workers for the following 24 hours.
    if any(process.runtime == "iis" and process.iis_app_pool for process in body.processes):
        await db.execute(
            text("""
                DELETE FROM apm_agent_processes
                WHERE agent_id = :agent_id AND runtime = 'iis'
                  AND NULLIF(iis_app_pool, '') IS NULL
            """),
            {"agent_id": agent["id"]},
        )

    prior_artifacts = {
        str(row[0]): str(row[1] or "")
        for row in (await db.execute(
            text("SELECT process_key, artifact_fingerprint FROM apm_agent_processes WHERE agent_id = :agent_id"),
            {"agent_id": agent["id"]},
        )).all()
    }

    for process in body.processes:
        ports = sorted({p for p in process.listening_ports if 0 < p <= 65535})
        await db.execute(
            text(
                """
                INSERT INTO apm_agent_processes (
                    agent_id, server_id, process_key, pid, ppid, exe_path,
                    cmdline, runtime, runtime_version, service_name_guess,
                    windows_service, iis_site, iis_app_pool, listening_ports,
                    instrumentation_state, otel_detected, otel_endpoint
                    , artifact_path, artifact_fingerprint, artifact_modified_at
                ) VALUES (
                    :agent_id, :server_id, :process_key, :pid, :ppid, :exe_path,
                    :cmdline, :runtime, :runtime_version, :service_name_guess,
                    :windows_service, :iis_site, :iis_app_pool,
                    CAST(:listening_ports AS jsonb), :instrumentation_state,
                    :otel_detected, :otel_endpoint
                    , :artifact_path, :artifact_fingerprint, :artifact_modified_at
                )
                ON CONFLICT (agent_id, process_key) DO UPDATE SET
                    server_id = EXCLUDED.server_id,
                    pid = EXCLUDED.pid,
                    ppid = EXCLUDED.ppid,
                    exe_path = EXCLUDED.exe_path,
                    cmdline = EXCLUDED.cmdline,
                    runtime = EXCLUDED.runtime,
                    runtime_version = EXCLUDED.runtime_version,
                    service_name_guess = EXCLUDED.service_name_guess,
                    windows_service = EXCLUDED.windows_service,
                    iis_site = EXCLUDED.iis_site,
                    iis_app_pool = EXCLUDED.iis_app_pool,
                    listening_ports = EXCLUDED.listening_ports,
                    instrumentation_state = EXCLUDED.instrumentation_state,
                    otel_detected = EXCLUDED.otel_detected,
                    otel_endpoint = EXCLUDED.otel_endpoint,
                    artifact_path = EXCLUDED.artifact_path,
                    artifact_fingerprint = EXCLUDED.artifact_fingerprint,
                    artifact_modified_at = EXCLUDED.artifact_modified_at,
                    last_seen_at = NOW(),
                    updated_at = NOW()
                """
            ),
            {
                **process.model_dump(exclude={"listening_ports"}),
                "agent_id": agent["id"],
                "server_id": server_id,
                "listening_ports": json.dumps(ports),
            },
        )
        previous_fingerprint = prior_artifacts.get(process.process_key, "")
        if (previous_fingerprint and process.artifact_fingerprint
                and previous_fingerprint != process.artifact_fingerprint):
            if not await _record_agent_deployment(db, agent=agent, process=process):
                continue
            await db.execute(
                text("""
                    UPDATE apm_agent_processes SET last_deployment_at = NOW()
                    WHERE agent_id = :agent_id AND process_key = :process_key
                """),
                {"agent_id": agent["id"], "process_key": process.process_key},
            )
    await db.commit()
    return DiscoveryAccepted(
        accepted=len(body.processes), reported_at=datetime.now(timezone.utc)
    )


def java_platform(process: dict, parent: dict | None) -> str | None:
    if process.get("runtime") != "java":
        return None
    signatures = (
        ("WebSphere", ("websphere", "com.ibm.ws.", "wasprofile", "wlp.server")),
        ("Tomcat", ("tomcat", "catalina.")),
        ("WebLogic", ("weblogic", "bea.home")),
        ("JBoss", ("jboss", "wildfly")),
        ("Spring Boot", ("springboot", "spring.boot", "spring-boot")),
    )
    for row in (process, parent or {}):
        evidence = " ".join(str(row.get(k) or "").lower() for k in
                            ("exe_path", "cmdline", "windows_service", "service_name_guess", "artifact_path"))
        for platform, markers in signatures:
            if any(marker in evidence for marker in markers):
                return platform
    return "Java"


def _reconcile_pending(item: dict, now: datetime) -> None:
    """Derive display state without mutating command history or restarting a target."""
    status = item.get("last_command_status")
    running = status in {"queued", "sent", "running"}
    pending = item.get("instrumentation_state") == "pending"
    issued = item.get("last_command_completed_at") or item.get("last_command_created_at")
    expiry = item.get("last_command_expires_at")
    if running and expiry:
        timeout = expiry <= now
    else:
        timeout = not issued or (now - issued).total_seconds() > 900
    if (running or pending) and (timeout or status in {"failed", "expired", "cancelled"}):
        item["instrumentation_state"] = "failed"
        if running:
            item["last_command_status"] = "expired"
        item["last_command_error"] = item.get("last_command_error") or (
            "Change unconfirmed. Check agent connectivity and restart requirements before retrying."
        )


def _readiness(row: dict) -> tuple[str, str]:
    """One conservative decision with the next actionable check."""
    state = row.get("instrumentation_state")
    status = row["telemetry_status"]
    if row.get("supporting"):
        return "Supporting process", "Excluded from business application readiness."
    if not row.get("heartbeat_fresh"):
        return "Agent unavailable", "Check the agent service and its last heartbeat."
    if not row.get("apm_enabled"):
        return "APM disabled", "Enable APM on the selected agent."
    if not row.get("gateway_healthy"):
        return "Check gateway", "Check the local OTLP listener and gateway status."
    if row.get("export_errors_1m"):
        return "Export failed", "Check the gateway export errors, queue and appliance connectivity."
    if state == "failed" or row.get("last_command_status") in {"expired", "failed"}:
        return "Needs attention", "Review the last change and runtime prerequisites before retrying."
    if state == "pending" or row.get("last_command_status") in {"queued", "sent", "running"}:
        return "Change pending", "Check change history and confirm any required restart with the owner."
    if status == "unmapped":
        return "Mapping required", "Map the discovered runtime to its exact service and environment."
    if status == "credential_missing":
        return "Credential missing", "Check agent APM enrollment and the scoped ingest credential."
    if status == "unknown":
        return "Storage unknown", "Retry after checking telemetry storage availability."
    if status == "shared":
        return "Shared service telemetry", "Enable the process resource detector and verify process.pid for this instance."
    if not row.get("discovery_fresh"):
        return "Discovery stale", "Refresh runtime discovery and check for a process restart."
    if status == "stale":
        return "No recent spans", "Send a normal application request and check the current worker PID."
    if status == "receiving" and not row["transactions_15m"]:
        return "No incoming transactions", "Check server-side instrumentation and send an incoming request."
    if state != "active" and not row.get("otel_detected") and row.get("mapping") != "manual":
        return "Instrumentation unverified", "Confirm the profiler loaded after an approved restart."
    if status == "receiving" and row["transactions_15m"]:
        return "Ready", "Verified incoming transactions on the current worker in the last 15 minutes."
    if (row.get("last_command_params") or {}).get("restart") is False:
        return "Waiting for first trace", "Confirm the scheduled restart occurred, then exercise the application URL."
    return "Waiting for first trace", (
        "Check the local OTLP endpoint, service.name, environment, agent and server IDs, and process.pid. "
        "Send an incoming request and check storage again."
    )


def _attribute(output: list[dict], trace_rows, available: bool) -> None:
    """Do not copy service totals onto individual runtimes without a unique process match."""
    from collections import Counter

    def identity(p):
        return (str(p["agent_id"]), str(p["server_id"]),
                p["configured_service_name"], p["configured_environment"])

    candidates = Counter((identity(p), p.get("pid")) for p in output)
    observations = {}
    shared = set()
    for r in trace_rows:
        key = tuple(str(x) for x in r[:4])
        pid = int(r[8] or 0)
        if pid <= 0 or candidates[(key, pid)] != 1:
            if r[6]:
                shared.add(key)
            continue
        observations[key, pid] = (r[4], int(r[5]), int(r[6]), int(r[7]))

    for item in output:
        key = identity(item)
        last, traces, spans, incoming = observations.get((key, item.get("pid")), (None, 0, 0, 0))
        if not all(key):
            status = "unmapped"
        elif not available:
            status = "unknown"
        elif not item.get("apm_credential_bound"):
            status = "credential_missing"
        elif spans:
            status = "receiving"
        elif key in shared:
            status = "shared"
        elif last:
            status = "stale"
        elif item.get("mapping") or item.get("instrumentation_state") in {"pending", "active"}:
            status = "waiting_for_first_trace"
        else:
            status = "not_configured"
        item.update(telemetry_status=status, last_trace_at=last, traces_15m=traces,
                    spans_15m=spans, transactions_15m=incoming)
        item["readiness"], item["diagnosis"] = _readiness(item)


@admin_router.get("/agent-processes")
async def list_agent_processes(
    server_id: Optional[uuid.UUID] = Query(default=None),
    active_hours: int = Query(default=24, ge=1, le=720),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    rows = (await db.execute(
        text(
            """
            WITH ranked AS (
                SELECT p.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY p.agent_id,
                               p.server_id, COALESCE(NULLIF(p.iis_app_pool, ''), p.process_key)
                           ORDER BY p.last_seen_at DESC, p.updated_at DESC
                       ) AS row_rank
                FROM apm_agent_processes p
                WHERE p.last_seen_at >= NOW() - make_interval(hours => :active_hours)
            )
            SELECT p.*, a.hostname, a.status AS agent_status,
                   a.status = 'online' AND a.last_heartbeat_at >= NOW() - INTERVAL '5 minutes' AS heartbeat_fresh,
                   a.apm_status->'gateway'->'healthy' AS gateway_healthy,
                   p.last_seen_at >= NOW() - INTERVAL '15 minutes' AS discovery_fresh,
                   a.apm_status->'enabled' AS apm_enabled,
                   a.apm_status->'export_errors_1m' AS export_errors_1m,
                   a.version AS agent_version, a.capabilities AS agent_capabilities,
                   EXISTS (
                       SELECT 1 FROM agent_apm_credentials credential
                       JOIN apm_ingest_keys ingest_key
                         ON ingest_key.id = credential.key_id
                       WHERE credential.agent_id = a.id
                         AND ingest_key.enabled = TRUE
                         AND ingest_key.revoked_at IS NULL
                   ) AS apm_credential_bound,
                   COALESCE(NULLIF(s.display_name, ''), a.hostname) AS server_name,
                   COALESCE(host(s.primary_ip), host(a.last_ip)) AS server_ip,
                   manual.name AS manual_service, manual.env AS manual_env,
                   CASE WHEN effective.command = 'apm_instrument' THEN effective.params END AS effective_params,
                   latest.expires_at AS last_command_expires_at,
                   latest.id AS last_command_id,
                   latest.status AS last_command_status,
                   latest.command AS last_command,
                   latest.params AS last_command_params,
                   latest.created_at AS last_command_created_at,
                   latest.completed_at AS last_command_completed_at,
                   result.error_message AS last_command_error,
                   result.output AS last_command_output
            FROM ranked p
            JOIN agents a ON a.id = p.agent_id
            LEFT JOIN servers s ON s.id = p.server_id
            LEFT JOIN LATERAL (
                SELECT c.id, c.status, c.command, c.params, c.created_at, c.completed_at, c.expires_at
                FROM agent_commands c
                WHERE c.agent_id = p.agent_id
                  AND c.command IN ('apm_instrument','apm_uninstrument','apm_restart_target')
                  AND (c.params->>'process_key' = p.process_key
                     OR (NULLIF(p.iis_app_pool, '') IS NOT NULL
                         AND c.params->>'target_kind' = 'iis_app_pool' AND c.params->>'target_name' = p.iis_app_pool)
                     OR (NULLIF(p.windows_service, '') IS NOT NULL
                         AND c.params->>'target_kind' = 'windows_service' AND c.params->>'target_name' = p.windows_service))
                ORDER BY c.created_at DESC LIMIT 1
            ) latest ON TRUE
            LEFT JOIN LATERAL (
                SELECT c.command, c.params, c.completed_at FROM agent_commands c
                WHERE c.agent_id = p.agent_id AND c.status = 'succeeded'
                  AND c.command IN ('apm_instrument','apm_uninstrument')
                  AND (c.params->>'process_key' = p.process_key
                     OR (NULLIF(p.iis_app_pool, '') IS NOT NULL
                         AND c.params->>'target_kind' = 'iis_app_pool' AND c.params->>'target_name' = p.iis_app_pool)
                     OR (NULLIF(p.windows_service, '') IS NOT NULL
                         AND c.params->>'target_kind' = 'windows_service' AND c.params->>'target_name' = p.windows_service))
                ORDER BY c.completed_at DESC NULLS LAST, c.created_at DESC LIMIT 1
            ) effective ON TRUE
            LEFT JOIN LATERAL (
                SELECT svc.name, env.name AS env FROM apm_runtime_mappings m
                JOIN apm_services svc ON svc.id = m.service_id
                JOIN apm_environments env ON env.id = svc.env_id
                WHERE m.agent_id = p.agent_id AND m.server_id = p.server_id
                  AND m.process_key = p.process_key
                  AND (effective.completed_at IS NULL OR m.updated_at > effective.completed_at)
            ) manual ON TRUE
            LEFT JOIN agent_command_results result ON result.command_id = latest.id
            WHERE (CAST(:server_id AS uuid) IS NULL
                   OR p.server_id = CAST(:server_id AS uuid))
              AND p.row_rank = 1
            ORDER BY p.service_name_guess, p.exe_path, p.pid
            """
        ),
        {"server_id": server_id, "active_hours": active_hours},
    )).mappings().all()
    output = [dict(row) for row in rows]

    # Verify the complete path from runtime to ClickHouse. This is deliberately
    # one bounded aggregate query for the whole fleet, never one query per row.
    def _trace_health():
        return get_ch_client().query("""
            SELECT JSONExtractString(resource, 'zenplus.agent_id') AS agent_id,
                   JSONExtractString(resource, 'zenplus.server_id') AS server_id,
                   service_name, env, max(timestamp) AS last_trace_at,
                   uniqExactIf(trace_id, timestamp >= now() - INTERVAL 15 MINUTE) AS traces_15m,
                   countIf(timestamp >= now() - INTERVAL 15 MINUTE) AS spans_15m,
                   countIf(timestamp >= now() - INTERVAL 15 MINUTE
                           AND span_kind_str IN ('SERVER', 'CONSUMER')) AS transactions_15m,
                   toUInt32OrZero(trim(BOTH '"' FROM JSONExtractRaw(resource, 'process.pid'))) AS worker_pid
            FROM zenplus.apm_spans
            WHERE timestamp >= now() - INTERVAL 24 HOUR AND timestamp <= now64(9)
              AND JSONExtractString(resource, 'zenplus.agent_id') != ''
              AND JSONExtractString(resource, 'zenplus.server_id') != ''
            GROUP BY agent_id, server_id, service_name, env, worker_pid
        """).result_rows

    available = True
    trace_rows = []
    try:
        trace_rows = await asyncio.to_thread(_trace_health)
    except Exception:
        available = False
        logger.warning("APM first-trace health query failed", exc_info=True)
    by_pid = {(str(p.get("agent_id")), str(p.get("server_id")), p.get("pid")): p
              for p in output if p.get("pid")}
    for item in output:
        parent = by_pid.get((str(item["agent_id"]), str(item["server_id"]), item.get("ppid")))
        if parent and abs((item["last_seen_at"] - parent["last_seen_at"]).total_seconds()) > 120:
            parent = None
        item["java_platform"] = java_platform(item, parent)
        item["parent_runtime"] = parent["runtime"] if parent else None
        item.pop("cmdline", None)
        item.pop("last_command_output", None)
        command_params = item.pop("effective_params", None) or {}
        if item.get("manual_service"):
            command_params = {"service_name": item["manual_service"], "environment": item["manual_env"]}
        item["mapping"] = "manual" if item.get("manual_service") else "managed" if command_params else None
        service_name = str(command_params.get("service_name") or "").strip()
        environment = str(command_params.get("environment") or "").strip()
        _reconcile_pending(item, datetime.now(timezone.utc))
        item["configured_service_name"] = service_name
        item["configured_environment"] = environment
        item["supporting"] = supporting_runtime(item)
    _attribute(output, trace_rows, available)
    return output


@admin_router.post("/agent-processes/{process_id}/instrumentation", status_code=202)
async def set_process_instrumentation(
    process_id: uuid.UUID,
    body: InstrumentationRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    process = (await db.execute(
        text("""
            SELECT p.*, a.status AS agent_status, a.capabilities
            FROM apm_agent_processes p JOIN agents a ON a.id = p.agent_id
            WHERE p.id = :process_id
        """), {"process_id": process_id},
    )).mappings().first()
    if not process:
        raise HTTPException(404, "Discovered application process not found")
    capabilities = process.get("capabilities") or []
    runtime = str(process["runtime"])
    if runtime == "iis" and process.get("iis_app_pool"):
        target_kind = "iis_app_pool"
        target_name = str(process["iis_app_pool"])
        required_capability = "apm_iis_instrumentation_v1"
        minimum_version = "1.9.0"
    elif runtime in {"dotnet", "dotnet_framework", "java", "node"} and process.get("windows_service"):
        target_kind = "windows_service"
        target_name = str(process["windows_service"])
        required_capability = "apm_windows_service_instrumentation_v1"
        minimum_version = "1.10.0"
    else:
        raise HTTPException(409, "Managed instrumentation requires an IIS pool or a dedicated .NET, Java, or Node.js Windows service")
    if required_capability not in capabilities:
        raise HTTPException(409, f"This host requires ZenPlus Agent {minimum_version} or newer for this managed runtime")

    if body.enabled and not (body.service_name or "").strip():
        raise HTTPException(422, "Enter a service name")
    if body.enabled and supporting_runtime(process) and not body.include_supporting:
        raise HTTPException(409, "Explicit approval is required to instrument a supporting process")
    if body.enabled and (not body.environment or not (await db.execute(
        text("SELECT 1 FROM apm_environments WHERE name = :env"), {"env": body.environment},
    )).first()):
        raise HTTPException(422, "Select a registered environment before enabling instrumentation")
    command = "apm_instrument" if body.enabled else "apm_uninstrument"
    active = (await db.execute(
        text("""
            SELECT id FROM agent_commands
            WHERE agent_id = :agent_id
              AND command IN ('apm_instrument','apm_uninstrument','apm_restart_target')
              AND params->>'target_name' = :target_name
              AND status IN ('queued','sent','running')
              AND (expires_at IS NULL OR expires_at > NOW()) LIMIT 1
        """), {"agent_id": process["agent_id"], "target_name": target_name},
    )).first()
    if active:
        raise HTTPException(409, "An APM change is already pending for this target")

    service_name = (body.service_name or process.get("service_name_guess") or target_name).strip()
    params = {
        "process_key": process["process_key"], "runtime": runtime,
        "target_kind": target_kind, "target_name": target_name,
        "service_name": service_name, "environment": body.environment,
        "restart": body.restart,
    }
    command_id = (await db.execute(
        text("""
            INSERT INTO agent_commands
                (agent_id, command, params, expires_at, requested_by)
            VALUES (:agent_id, :command, CAST(:params AS jsonb),
                    NOW() + INTERVAL '5 minutes', :requested_by)
            RETURNING id, created_at
        """),
        {"agent_id": process["agent_id"], "command": command,
         "params": json.dumps(params), "requested_by": user.id},
    )).first()
    await db.execute(
        text("""
            UPDATE apm_agent_processes
            SET instrumentation_state = 'pending', updated_at = NOW()
            WHERE agent_id = :agent_id
              AND ((:target_kind = 'iis_app_pool' AND iis_app_pool = :target_name)
                OR (:target_kind = 'windows_service' AND windows_service = :target_name))
        """),
        {"agent_id": process["agent_id"], "target_kind": target_kind, "target_name": target_name},
    )
    await write_audit_log(
        db, actor=user,
        action="apm.instrumentation.enable" if body.enabled else "apm.instrumentation.disable",
        resource_type="apm_agent_process", resource_id=str(process_id),
        metadata={"command_id": str(command_id[0]), "include_supporting": body.include_supporting,
                  "agent_id": str(process["agent_id"]),
                  "server_id": str(process["server_id"]),
                  "target_kind": target_kind, "target_name": target_name,
                  "restart": body.restart, "service_name": service_name,
                  "environment": body.environment},
    )
    await db.commit()
    return {
        "command_id": command_id[0], "status": "queued",
        "target_name": target_name, "enabled": body.enabled,
        "restart": body.restart,
        "detail": "The agent will apply the change on its next command poll (normally within 30 seconds).",
    }
