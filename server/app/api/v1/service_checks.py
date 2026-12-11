import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import scoping
from app.core.database import get_db
from app.core.security import get_current_user, require_admin_user, require_permission
from app.models.user import User
from app.schemas.service_check import (
    ServiceCheckCreate,
    ServiceCheckUpdate,
    ServiceCheckResponse,
    ServiceCheckSummary,
    ServiceMetricResponse,
    ServiceCheckGroupCreate,
    ServiceCheckGroupUpdate,
    ServiceCheckGroupResponse,
    ServiceMaintenanceCreate,
    ServiceMaintenanceEnd,
    ServiceMaintenancePatch,
    ServiceMaintenanceResponse,
    ServiceCheckTemplateCreate,
    ServiceCheckTemplateUpdate,
    ServiceCheckTemplateResponse,
    ServiceCheckTemplateApply,
    ServiceCheckTemplateApplyResult,
    ServiceCredentialCreate,
    ServiceCredentialUpdate,
    ServiceCredentialResponse,
)
from app.services import audit_service, service_check_service, service_maintenance, service_metric_service
from app.services.service_check_service import ServiceCheckValidationError


async def _scope(db: AsyncSession, user: User) -> list[str] | None:
    return await scoping.visible_tags(db, user)


async def visible_check_or_404(db: AsyncSession, check_id: UUID, user: User):
    """The ORM row inside the caller's scope; out-of-scope ids are 404 (B02)."""
    sc = await service_check_service.get_visible_check(db, check_id, await _scope(db, user))
    if sc is None:
        raise HTTPException(status_code=404, detail="Service check not found")
    return sc


def _maintenance_http(exc: "service_maintenance.MaintenanceError"):
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


async def _audit_maintenance(db, user, action: str, m, extra: dict | None = None) -> None:
    await audit_service.write_audit_log(
        db, actor=user, action=f"service_check_maintenance.{action}",
        resource_type="service_check_maintenance", resource_id=str(m.id),
        metadata={"scope_type": m.scope_type,
                  "scope_check_id": str(m.scope_check_id) if m.scope_check_id else None,
                  "scope_group_id": str(m.scope_group_id) if m.scope_group_id else None,
                  "scope_tag": m.scope_tag,
                  "starts_at": str(m.starts_at), "ends_at": str(m.ends_at),
                  "reason": m.reason, **(extra or {})},
    )

def _status_matches(code: int, patterns: str) -> bool:
    """Match an HTTP status against a comma list of patterns: 200, 2xx, 200-299."""
    for raw in patterns.split(","):
        p = raw.strip().lower()
        if not p:
            continue
        if "-" in p:
            try:
                lo, hi = (int(x) for x in p.split("-", 1))
            except ValueError:
                continue
            if lo <= code <= hi:
                return True
        elif "x" in p:
            prefix = p.rstrip("x")
            try:
                lo = int(prefix.ljust(3, "0"))
                hi = int(prefix.ljust(3, "9"))
            except ValueError:
                continue
            if lo <= code <= hi:
                return True
        else:
            try:
                if int(p) == code:
                    return True
            except ValueError:
                continue
    return False


router = APIRouter(prefix="/service-checks", tags=["Service Checks"])
groups_router = APIRouter(prefix="/service-check-groups", tags=["Service Check Groups"])
maintenance_router = APIRouter(prefix="/service-check-maintenance", tags=["Service Check Maintenance"])
templates_router = APIRouter(prefix="/service-check-templates", tags=["Service Check Templates"])
credentials_router = APIRouter(prefix="/service-credentials", tags=["Service Credentials"])


@credentials_router.get("", response_model=list[ServiceCredentialResponse])
async def list_service_credentials(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List safe credential metadata. Secret material is never returned."""
    return await service_check_service.list_service_credentials(db)


@credentials_router.post("", response_model=ServiceCredentialResponse, status_code=201)
async def create_service_credential(
    data: ServiceCredentialCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin_user),
):
    try:
        credential = await service_check_service.create_service_credential(db, data, current_user.id)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A service credential with this name already exists")
    await audit_service.write_audit_log(
        db,
        actor=current_user,
        action="create",
        resource_type="service_credential",
        resource_id=str(credential.id),
        metadata={"name": credential.name, "auth_type": credential.auth_type},
    )
    await db.commit()
    return credential


@credentials_router.put("/{credential_id}", response_model=ServiceCredentialResponse)
async def update_service_credential(
    credential_id: UUID,
    data: ServiceCredentialUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin_user),
):
    try:
        credential = await service_check_service.update_service_credential(db, credential_id, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A service credential with this name already exists")
    if not credential:
        raise HTTPException(status_code=404, detail="Service credential not found")
    await audit_service.write_audit_log(
        db,
        actor=current_user,
        action="update",
        resource_type="service_credential",
        resource_id=str(credential.id),
        metadata={"name": credential.name, "auth_type": credential.auth_type, "secret_rotated": data.secret is not None},
    )
    await db.commit()
    return credential


@credentials_router.delete("/{credential_id}", status_code=204)
async def delete_service_credential(
    credential_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin_user),
):
    if not await service_check_service.delete_service_credential(db, credential_id):
        raise HTTPException(status_code=404, detail="Service credential not found")
    await audit_service.write_audit_log(
        db,
        actor=current_user,
        action="delete",
        resource_type="service_credential",
        resource_id=str(credential_id),
    )
    await db.commit()


@templates_router.get("", response_model=list[ServiceCheckTemplateResponse])
async def list_service_check_templates(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await service_check_service.list_templates(db)


@templates_router.post("", response_model=ServiceCheckTemplateResponse, status_code=201)
async def create_service_check_template(
    data: ServiceCheckTemplateCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    return await service_check_service.create_template(db, data, current_user.id)


@templates_router.get("/{template_id}", response_model=ServiceCheckTemplateResponse)
async def get_service_check_template(
    template_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    t = await service_check_service.get_template(db, template_id)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found")
    return t


@templates_router.put("/{template_id}", response_model=ServiceCheckTemplateResponse)
async def update_service_check_template(
    template_id: UUID,
    data: ServiceCheckTemplateUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    t = await service_check_service.update_template(db, template_id, data)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found")
    return t


@templates_router.delete("/{template_id}", status_code=204)
async def delete_service_check_template(
    template_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    ok = await service_check_service.delete_template(db, template_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Template not found")
    return None


@templates_router.post("/{template_id}/apply", response_model=ServiceCheckTemplateApplyResult)
async def apply_service_check_template(
    template_id: UUID,
    data: ServiceCheckTemplateApply,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    try:
        return await service_check_service.apply_template(
            db, template_id, data, current_user.id, visible_tags=await _scope(db, current_user))
    except ServiceCheckValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@maintenance_router.get("", response_model=list[ServiceMaintenanceResponse])
async def list_service_check_maintenance(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await service_check_service.list_maintenance(db, visible_tags=await _scope(db, current_user))


@maintenance_router.post("", response_model=ServiceMaintenanceResponse, status_code=201)
async def create_service_check_maintenance(
    data: ServiceMaintenanceCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    try:
        m = await service_maintenance.create_window(db, data, current_user.id, await _scope(db, current_user))
    except service_maintenance.MaintenanceError as exc:
        raise _maintenance_http(exc)
    await _audit_maintenance(db, current_user, "create", m)
    await db.commit()
    service_check_service.clear_fleet_cache()
    return (await service_maintenance.responses(db, [m]))[0]


@maintenance_router.post("/{maintenance_id}/end", response_model=ServiceMaintenanceResponse)
async def end_service_check_maintenance(
    maintenance_id: UUID,
    data: ServiceMaintenanceEnd | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    """Active -> ended now; scheduled -> cancelled. The record is kept (B04)."""
    reason = data.reason if data else None
    try:
        m, prior_state = await service_maintenance.end_window(
            db, maintenance_id, current_user.id, reason, await _scope(db, current_user))
    except service_maintenance.MaintenanceError as exc:
        raise _maintenance_http(exc)
    await _audit_maintenance(db, current_user, "end" if prior_state == "active" else "cancel", m,
                             {"end_reason": reason, "prior_state": prior_state})
    await db.commit()
    service_check_service.clear_fleet_cache()
    return (await service_maintenance.responses(db, [m]))[0]


@maintenance_router.patch("/{maintenance_id}", response_model=ServiceMaintenanceResponse)
async def patch_service_check_maintenance(
    maintenance_id: UUID,
    data: ServiceMaintenancePatch,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    try:
        m, changes = await service_maintenance.patch_window(db, maintenance_id, data, await _scope(db, current_user))
    except service_maintenance.MaintenanceError as exc:
        raise _maintenance_http(exc)
    await _audit_maintenance(db, current_user, "update", m, {"changes": changes})
    await db.commit()
    service_check_service.clear_fleet_cache()
    return (await service_maintenance.responses(db, [m]))[0]


@maintenance_router.delete("/{maintenance_id}", status_code=204)
async def delete_service_check_maintenance(
    maintenance_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    """Cancel a window that has not started (record kept). Started windows: 409."""
    try:
        m = await service_maintenance.cancel_window(db, maintenance_id, current_user.id, await _scope(db, current_user))
    except service_maintenance.MaintenanceError as exc:
        raise _maintenance_http(exc)
    await _audit_maintenance(db, current_user, "cancel", m)
    await db.commit()
    service_check_service.clear_fleet_cache()
    return None


@router.get("")
async def list_service_checks(
    device_id: UUID | None = None,
    check_type: str | None = None,
    status: str | None = None,
    search: str | None = None,
    group_id: UUID | None = None,
    tag: str | None = None,
    level: int | None = Query(default=None, ge=1, le=3),
    sort: Literal["name", "-name", "status", "last_check", "type"] = Query(default="name"),
    enabled: bool | None = None,
    stale: bool | None = None,
    in_maintenance: bool | None = None,
    has_credential: bool | None = None,
    sensor_id: UUID | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """`status` accepts a comma-separated set (e.g. warning,degraded)."""
    return await service_check_service.get_service_checks(
        db, device_id=device_id, check_type=check_type, status=status,
        search=search, group_id=group_id, tag=tag, level=level,
        skip=skip, limit=limit,
        visible_tags=await scoping.visible_tags(db, current_user),
        sort=sort, enabled=enabled, stale=stale, in_maintenance=in_maintenance,
        has_credential=has_credential, sensor_id=sensor_id,
    )


@router.get("/tags", response_model=list[str])
async def list_service_check_tags(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await service_check_service.list_tags(db, visible_tags=await _scope(db, current_user))


# ── Groups (mounted at /service-check-groups) ───────────────────────────────

@groups_router.get("", response_model=list[ServiceCheckGroupResponse])
async def list_service_check_groups(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await service_check_service.list_groups(db, visible_tags=await _scope(db, current_user))


@groups_router.post("", response_model=ServiceCheckGroupResponse, status_code=201)
async def create_service_check_group(
    data: ServiceCheckGroupCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    return await service_check_service.create_group(db, data)


@groups_router.put("/{group_id}", response_model=ServiceCheckGroupResponse)
async def update_service_check_group(
    group_id: UUID,
    data: ServiceCheckGroupUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    out = await service_check_service.update_group(db, group_id, data)
    if not out:
        raise HTTPException(status_code=404, detail="Group not found")
    return out


@groups_router.delete("/{group_id}", status_code=204)
async def delete_service_check_group(
    group_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    ok = await service_check_service.delete_group(db, group_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Group not found")
    return None


@router.get("/summary", response_model=ServiceCheckSummary)
async def service_check_summary(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await service_check_service.get_service_check_summary(
        db, visible_tags=await scoping.visible_tags(db, current_user))


@router.get("/uptime-stats")
async def service_check_uptime_stats(
    hours: int = Query(default=24, ge=1, le=8760),
    basis: Literal["observed_time", "confirmed"] = Query(default="observed_time"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get uptime percentages per service check over a time range from ClickHouse metrics."""
    if basis == "confirmed":
        return await service_check_service.get_confirmed_uptime_all(
            db, hours=hours, visible_tags=await scoping.visible_tags(db, current_user))
    return await service_check_service.get_observed_uptime_all(
        db, hours, visible_tags=await scoping.visible_tags(db, current_user))


@router.get("/daily-uptime")
async def service_check_daily_uptime(
    days: int = Query(default=30, ge=1, le=90),
    basis: Literal["observed_time", "confirmed"] = Query(default="observed_time"),
    timezone: str = Query(default="UTC", max_length=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Daily list bars; confirmed reporting preserves unknown monitoring gaps."""
    if basis == "confirmed":
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid reporting timezone")
        return await service_check_service.get_confirmed_uptime_all(
            db, days=days, tz_name=timezone, visible_tags=await scoping.visible_tags(db, current_user))
    return await service_check_service.get_daily_uptime_all(
        db, days, visible_tags=await scoping.visible_tags(db, current_user))


@router.post("", response_model=ServiceCheckResponse, status_code=201)
async def create_service_check(
    data: ServiceCheckCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    try:
        out = await service_check_service.create_service_check(
            db, data, current_user.id, visible_tags=await _scope(db, current_user))
    except ServiceCheckValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    def field(key):
        return out.get(key) if isinstance(out, dict) else getattr(out, key, None)

    await audit_service.write_audit_log(
        db, actor=current_user, action="service_check.create", resource_type="service_check",
        resource_id=str(field("id")),
        metadata={"name": field("name"), "check_type": field("check_type"), "level": field("level"),
                  "tags": list(field("tags") or [])},
    )
    await db.commit()
    service_check_service.clear_fleet_cache()
    return out


@router.post("/test-config")
async def test_service_check_configuration(
    data: ServiceCheckCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    """Test an unsaved HTTP configuration without persisting it or its response body."""
    if data.check_type != "http":
        raise HTTPException(status_code=400, detail="Pre-save testing currently supports HTTP(S) checks")
    try:
        runtime_credential = await service_check_service.get_runtime_service_credential(
            db, data.credential_id
        )
        if runtime_credential and runtime_credential.get("auth_type") == "form" and len(data.workflow_steps) < 2:
            raise ValueError("Form authentication requires a sign-in step followed by a protected-page navigation step")
        from app.services.service_workflow import execute_http_workflow

        # The workflow runner consumes the same dict-shaped steps stored in JSONB.
        check = SimpleNamespace(**data.model_dump(mode="python"))
        from app.services.host_overrides import central_overrides
        from app.services.probe_trust import load_probe_trust
        check.probe_trust = await load_probe_trust(db)
        # The test runs on this appliance, so it uses the manual host addresses that apply here.
        check.host_overrides = await central_overrides(db)
        result = await execute_http_workflow(check, runtime_credential)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    result.update({
        "check_id": None,
        "check_type": "http",
        "target": data.target_url,
        "preview": True,
    })
    return result


@router.get("/{check_id}", response_model=ServiceCheckResponse)
async def get_service_check(
    check_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # 404, not 403: out-of-scope ids must not be confirmable.
    sc = await service_check_service.get_service_check(db, check_id, visible_tags=await _scope(db, current_user))
    if not sc:
        raise HTTPException(status_code=404, detail="Service check not found")
    return sc


@router.put("/{check_id}", response_model=ServiceCheckResponse)
async def update_service_check(
    check_id: UUID,
    data: ServiceCheckUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    changes: dict = {}
    try:
        sc = await service_check_service.update_service_check(
            db, check_id, data, visible_tags=await _scope(db, current_user), changes_out=changes)
    except ServiceCheckValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not sc:
        raise HTTPException(status_code=404, detail="Service check not found")
    if changes:
        await audit_service.write_audit_log(
            db, actor=current_user, action="service_check.update", resource_type="service_check",
            resource_id=str(check_id), metadata={"name": sc.name, "changes": changes},
        )
        await db.commit()
    service_check_service.clear_fleet_cache()
    return sc


@router.delete("/{check_id}", status_code=204)
async def delete_service_check(
    check_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    sc = await visible_check_or_404(db, check_id, current_user)
    name = sc.name
    deleted = await service_check_service.delete_service_check(db, check_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Service check not found")
    await audit_service.write_audit_log(
        db, actor=current_user, action="service_check.delete", resource_type="service_check",
        resource_id=str(check_id), metadata={"name": name},
    )
    await db.commit()
    service_check_service.clear_fleet_cache()


class BulkDeleteRequest(BaseModel):
    check_ids: list[UUID]


@router.post("/bulk-delete")
async def bulk_delete_service_checks(
    data: BulkDeleteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    """All-or-nothing: any missing/out-of-scope id -> 404 and nothing is deleted."""
    rows = await service_check_service.get_visible_checks(db, data.check_ids, await _scope(db, current_user))
    if rows is None:
        raise HTTPException(status_code=404, detail="Service check not found")
    names = {str(r.id): r.name for r in rows}
    count = await service_check_service.bulk_delete_service_checks(
        db, data.check_ids, await _scope(db, current_user))
    if count is None:
        raise HTTPException(status_code=404, detail="Service check not found")
    for cid, name in names.items():
        await audit_service.write_audit_log(
            db, actor=current_user, action="service_check.delete", resource_type="service_check",
            resource_id=cid, metadata={"name": name, "bulk": True},
        )
    await db.commit()
    service_check_service.clear_fleet_cache()
    return {"deleted": count}


@router.get("/export/json")
async def export_service_checks(
    format: Literal["summary", "portable"] = Query(default="summary"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Default: the legacy list (summary, additive fields). `format=portable`:
    versioned schema_version 2 definition document for import."""
    scope = await _scope(db, current_user)
    if format == "portable":
        return JSONResponse(content=await service_check_service.export_portable(db, scope))
    checks = await service_check_service.export_service_checks(db, scope)
    return JSONResponse(content=checks)


@router.get("/{check_id}/related")
async def get_related_service_checks(
    check_id: UUID,
    limit: int = Query(default=16, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Parent, dependents, and checks that share this device, host, or group."""
    out = await service_check_service.get_related_service_checks(
        db, check_id, limit=limit, visible_tags=await _scope(db, current_user))
    if out is None:
        raise HTTPException(status_code=404, detail="Service check not found")
    return out


@router.get("/{check_id}/metrics", response_model=ServiceMetricResponse)
async def get_service_check_metrics(
    check_id: UUID,
    from_time: datetime | None = Query(default=None, alias="from"),
    to_time: datetime | None = Query(default=None, alias="to"),
    granularity: Literal["auto", "raw", "5m", "1h"] = Query(default="auto"),
    limit: int = Query(default=5000, ge=1, le=20000),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """raw: newest `limit` probes (ascending) + truncated/total_samples.
    5m/1h: exact per-bucket counts, success ratio and p95 from raw probes."""
    import asyncio
    sc = await visible_check_or_404(db, check_id, current_user)
    if from_time is not None and to_time is not None and to_time <= from_time:
        raise HTTPException(status_code=422, detail="'to' must be after 'from'")
    return await asyncio.to_thread(
        service_metric_service.get_service_metrics,
        check_id, from_time=from_time, to_time=to_time, granularity=granularity,
        limit=limit, interval_sec=sc.check_interval or 60,
    )


@router.get("/{check_id}/status-history")
async def get_service_check_status_history(
    check_id: UUID,
    from_time: datetime | None = Query(default=None, alias="from"),
    to_time: datetime | None = Query(default=None, alias="to"),
    limit: int = Query(default=100, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await visible_check_or_404(db, check_id, current_user)
    return service_metric_service.get_service_status_history(
        check_id, from_time=from_time, to_time=to_time, limit=limit,
    )


@router.get("/{check_id}/hourly-uptime")
async def get_service_check_hourly_uptime(
    check_id: UUID,
    days: int = Query(default=30, ge=1, le=90),
    basis: Literal["observed_time", "confirmed"] = Query(default="observed_time"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Hourly uptime % for the last N days (default 30). Powers the calendar."""
    out = await service_check_service.get_hourly_uptime(
        db, check_id, days, basis=basis, visible_tags=await _scope(db, current_user))
    if out.get("error") == "not_found":
        raise HTTPException(status_code=404, detail="Service check not found")
    return out


@router.get("/{check_id}/sla")
async def get_service_check_sla(
    check_id: UUID,
    hours: int = Query(default=720, ge=1, le=8760),
    from_time: datetime | None = Query(default=None, alias="from"),
    to_time: datetime | None = Query(default=None, alias="to"),
    basis: Literal["observed_time", "confirmed"] = Query(default="observed_time"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SLA stats: uptime %, MTTR, MTBF, incident count over a time window.

    Default window is the last 30 days (720h), valid range 1h..1y. Pass `from` and `to`
    together to score an explicit span instead — `hours` alone always ends at now, which
    is the wrong window for a historical range.
    """
    try:
        out = await service_check_service.get_service_sla(
            db, check_id, hours, from_time, to_time, basis=basis, visible_tags=await _scope(db, current_user))
    except ServiceCheckValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if out.get("error") == "not_found":
        raise HTTPException(status_code=404, detail="Service check not found")
    return out


@router.post("/{check_id}/test")
async def test_service_check(
    check_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("service_checks.manage")),
):
    """Run an on-demand test of a service check and return the result."""
    import socket
    import ssl
    import time
    import httpx

    await visible_check_or_404(db, check_id, current_user)
    try:
        check, runtime_credential = await service_check_service.get_runtime_service_check(db, check_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not check:
        raise HTTPException(status_code=404, detail="Service check not found")

    result = {
        "check_id": str(check_id),
        "check_type": check.check_type,
        "target": check.target_url or f"{check.target_host}:{check.target_port}",
        "status": "unknown",
        "response_time_ms": 0,
        "error": "",
        "diagnosis": None,
        "details": {},
    }

    # The test runs on this appliance: it uses the manual host addresses that
    # apply here, as the central poller does (docs/service-check-connections.md).
    # DNS checks never use them.
    from app.services.host_overrides import central_overrides, lookup as manual_address
    host_overrides = await central_overrides(db)
    manual = manual_address(host_overrides, check.target_host) if check.check_type in ("tcp", "tls", "icmp") else None
    if manual:
        result["details"]["manual_addresses"] = [{"host": str(check.target_host).rstrip(".").lower(), "address": manual}]
    connect_family = socket.AF_INET6 if manual and ":" in manual else socket.AF_INET

    start = time.monotonic()

    try:
        if check.check_type == "http":
            from app.services.service_workflow import execute_http_workflow
            from app.services.probe_trust import load_probe_trust
            check.probe_trust = await load_probe_trust(db)
            check.host_overrides = host_overrides
            workflow_result = await execute_http_workflow(check, runtime_credential)
            result.update(workflow_result)

        elif check.check_type == "tcp":
            host = check.target_host
            port = check.target_port or 80
            def _tcp_connect():
                sock = socket.socket(connect_family, socket.SOCK_STREAM)
                try:
                    sock.settimeout(check.timeout)
                    sock.connect((manual or host, port))
                finally:
                    sock.close()

            # Blocking connect: off the event loop, so the API keeps serving meanwhile.
            await asyncio.to_thread(_tcp_connect)
            elapsed = (time.monotonic() - start) * 1000
            result["response_time_ms"] = round(elapsed, 1)
            result["status"] = "up"
            result["details"]["connected"] = True

        elif check.check_type == "tls":
            host = check.target_host
            port = check.target_port or 443
            from app.services.probe_trust import load_probe_trust
            from app.services.probe_tls import verified_context
            # A manual address changes only where the connection goes: the certificate is verified for the name.
            ctx = await asyncio.to_thread(verified_context, host, port, max(1, min(int(check.timeout or 10), 60)), await load_probe_trust(db), "auto", manual)
            def _tls_connect():
                sock = socket.socket(connect_family, socket.SOCK_STREAM)
                sock.settimeout(check.timeout)
                wrapped = ctx.wrap_socket(sock, server_hostname=host)
                try:
                    wrapped.connect((manual or host, port))
                    return wrapped.getpeercert()
                finally:
                    wrapped.close()

            cert = await asyncio.to_thread(_tls_connect)
            elapsed = (time.monotonic() - start) * 1000
            result["response_time_ms"] = round(elapsed, 1)
            result["status"] = "up"
            result["details"]["connected"] = True
            if cert:
                result["details"]["subject"] = dict(x[0] for x in cert.get("subject", []))
                result["details"]["issuer"] = dict(x[0] for x in cert.get("issuer", []))
                result["details"]["expires"] = cert.get("notAfter", "")
                result["details"]["serial"] = cert.get("serialNumber", "")

        elif check.check_type == "icmp":
            # ICMP ping via subprocess (the Python `ping3` / raw-socket routes need
            # CAP_NET_RAW that uvicorn doesn't have). The `ping` binary works fine.
            import subprocess
            count = int((check.config or {}).get("count", 1)) or 1
            count = max(1, min(count, 10))
            proc = await asyncio.to_thread(
                subprocess.run,
                ["ping", "-c", str(count), "-W", str(max(1, check.timeout)), manual or check.target_host],
                capture_output=True, text=True, timeout=check.timeout + 5,
            )
            elapsed = (time.monotonic() - start) * 1000
            out = proc.stdout + proc.stderr
            # Parse average RTT from ping output: rtt min/avg/max/mdev = 0.3/0.5/0.7/0.1 ms
            import re
            m = re.search(r"min/avg/max/\w+\s*=\s*[\d.]+/([\d.]+)/[\d.]+", out)
            if proc.returncode == 0:
                rtt = float(m.group(1)) if m else elapsed
                result["response_time_ms"] = round(rtt, 1)
                result["status"] = "up"
                result["details"]["packets"] = count
            else:
                result["response_time_ms"] = round(elapsed, 1)
                result["status"] = "down"
                loss_m = re.search(r"(\d+)%\s*packet loss", out)
                if re.search(r"name or service not known|temporary failure in name resolution|unknown host", out, re.I):
                    result["error"] = "The hostname could not be resolved"
                    result["diagnosis"] = "dns"
                else:
                    result["error"] = f"Ping failed ({loss_m.group(1)}% packet loss)" if loss_m else "Ping failed"

        elif check.check_type == "dns":
            # DNS resolution check. Config: record_type (A|AAAA|CNAME|MX|TXT), expected (optional substring).
            import socket as _sock
            cfg = check.config or {}
            record_type = str(cfg.get("record_type", "A")).upper()
            expected = cfg.get("expected") or None

            try:
                import dns.resolver  # type: ignore
                resolver = dns.resolver.Resolver()
                resolver.lifetime = check.timeout
                resolver.timeout = check.timeout
                answers = await asyncio.to_thread(resolver.resolve, check.target_host, record_type)
                values = [str(a).rstrip('.') for a in answers]
            except ImportError:
                # Fallback: basic A-record resolution with stdlib when dnspython isn't present.
                if record_type not in ("A", "AAAA"):
                    raise RuntimeError("dnspython not installed; only A/AAAA fallback supported")
                family = _sock.AF_INET if record_type == "A" else _sock.AF_INET6
                infos = await asyncio.to_thread(_sock.getaddrinfo, check.target_host, None, family=family)
                values = sorted({info[4][0] for info in infos})

            elapsed = (time.monotonic() - start) * 1000
            result["response_time_ms"] = round(elapsed, 1)
            result["details"]["record_type"] = record_type
            result["details"]["values"] = values
            if not values:
                result["status"] = "down"
                result["error"] = "No DNS records returned"
            elif expected and not any(expected in v for v in values):
                result["status"] = "down"
                result["error"] = f"Expected '{expected}' not in answers {values}"
            else:
                result["status"] = "up"

    except (socket.timeout, TimeoutError):
        elapsed = (time.monotonic() - start) * 1000
        result["response_time_ms"] = round(elapsed, 1)
        result["status"] = "down"
        result["error"] = f"Connection timed out after {check.timeout}s"
        result["diagnosis"] = "timeout"
    except ConnectionRefusedError:
        elapsed = (time.monotonic() - start) * 1000
        result["response_time_ms"] = round(elapsed, 1)
        result["status"] = "down"
        result["error"] = "Connection refused"
        result["diagnosis"] = "connection_refused"
    except socket.gaierror:
        elapsed = (time.monotonic() - start) * 1000
        result["response_time_ms"] = round(elapsed, 1)
        result["status"] = "down"
        result["error"] = "The hostname could not be resolved"
        result["diagnosis"] = "dns"
    except ssl.SSLError as e:
        elapsed = (time.monotonic() - start) * 1000
        result["response_time_ms"] = round(elapsed, 1)
        from app.services.service_workflow import tls_diagnosis
        result["status"] = "down"
        result["error"] = f"TLS error: {e}"
        result["diagnosis"] = tls_diagnosis(str(e))[0]
    except Exception as e:
        elapsed = (time.monotonic() - start) * 1000
        result["response_time_ms"] = round(elapsed, 1)
        result["status"] = "down"
        result["error"] = str(e)
        result["diagnosis"] = "unreachable" if isinstance(e, OSError) else "request"

    # Update the service check status in PostgreSQL so the UI reflects the test result
    from sqlalchemy import update as sql_update
    from app.models.service_check import ServiceCheck as ServiceCheckModel
    now_ts = datetime.utcnow()
    update_values = {
        "status": result["status"],
        "last_check_at": now_ts,
        "last_response_ms": result["response_time_ms"],
        "last_error": result["error"] if result["error"] else None,
    }
    # Update TLS fields if available
    if check.check_type == "tls" and result["details"].get("expires"):
        update_values["tls_subject"] = str(result["details"].get("subject", {}).get("commonName", ""))
        update_values["tls_issuer"] = str(result["details"].get("issuer", {}).get("organizationName", ""))

    await db.execute(
        sql_update(ServiceCheckModel)
        .where(ServiceCheckModel.id == check_id)
        .values(**update_values)
    )
    await audit_service.write_audit_log(
        db, actor=current_user, action="service_check.test", resource_type="service_check",
        resource_id=str(check_id),
        metadata={"name": check.name, "status": result["status"], "error": result["error"] or None},
    )
    await db.commit()

    # Write metric to ClickHouse for chart / timeline data
    try:
        from app.core.database import ThreadedClickHouse, get_clickhouse_client
        ch = ThreadedClickHouse(get_clickhouse_client)
        is_up_val = 1 if result["status"] == "up" else 0
        status_code = result["details"].get("status_code")
        await ch.insert(
            "service_metrics",
            [[
                str(check_id),
                str(check.device_id) if check.device_id else None,
                now_ts,
                check.check_type,
                is_up_val,
                result["response_time_ms"],
                status_code,
                None,  # tls_days_remaining
                None,  # tls_valid
                None,  # content_matched
                result["error"] if result["error"] else None,
                "api-test",
            ]],
            column_names=[
                "service_check_id", "device_id", "timestamp", "check_type",
                "is_up", "response_ms", "status_code", "tls_days_remaining",
                "tls_valid", "content_matched", "error_message", "poller_id",
            ],
        )
    except Exception:
        pass  # Don't fail the test response if CH write fails

    return result
