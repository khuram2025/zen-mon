"""CRUD for server-scoped host-metric alert rules.

These live in the same ``alert_rules`` table as device/service rules (so they
share the alerts table, notification channels and the evaluator), but expose a
focused surface: a host metric, a comparison, a threshold, an optional target
(service/process/mount name) and a scope of one server or all servers.

Incident lifecycle (host_alert_service): ``min_duration`` is how long the
breach must persist; ``clear_duration`` how long the cleared condition must
hold before the incident resolves (null = the 300 s default, 0 = at once);
``reset_threshold`` the level it must clear (null = automatic for percent
metrics: 2 points on the healthy side, returned as ``auto_reset_threshold``);
``recovery_alert`` whether a recovery notice is sent. The reset level is
stored as the rule's single condition, like network rules.

Depth metrics (``host_depth_metrics``): ``host_swap_pct``,
``host_disk_latency_ms`` (per disk), ``host_nic_errors`` (per NIC),
``host_clock_skew_s``, ``host_fs_days_left`` (per mount; ``<``/``<=`` only)
and ``host_auto_service_stopped`` (per service; stored as ``> 0``, ``target``
= service name patterns to leave out). ``host_service_down`` ("Service stopped")
names one service or several, comma separated (stored as "a, b"; at most
255 characters): several give one incident per server and service. ``cooldown`` delays a re-opened
incident's trigger until that long after the last notified one.

Combined rules (migrate-211, ``app.services.rule_conditions``): a
``condition_tree`` holds two to ten conditions joined by AND/OR, with one level
of groups. The flat metric/operator/threshold columns then mirror its first
condition (lists and exports keep working) and ``target`` / ``reset_threshold``
live on each condition instead. ``condition_tree: null`` turns a combined rule
back into a single-condition rule on its first condition.

The schedule (``schedule_start``/``schedule_end`` as HH:MM, ``schedule_days``
1-7 for Mon-Sun) limits when notifications go out, as on every other rule;
an update may move a rule between one server and all servers (``server_id``
null = all).

Windows event rules (``host_windows_event``, migrate-222,
``app.services.windows_event_alerts``): ``event_match`` names the channel,
event IDs and optionally a provider and one event field; it is required for
that metric and refused for every other one. They are stored as ">= 1" and are
event alerts: one open row per server, channel and event ID, repeats counted,
paging again after ``cooldown``; no clear level or hold applies.

File change rules (``host_file_change``, migrate-234,
``app.services.file_change_alerts``) work the same way on file integrity
changes: ``file_match`` names the kinds of change and optionally a folder,
extensions, file names and trusted publishers; one open row per server and
kind of change.

Process execution rules (``host_process_exec``, migrate-236,
``app.services.process_exec_alerts``) work the same way on the execution
record: ``exec_match`` names programs, parent programs and/or path fragments
and optionally trusted publishers and "unsigned only"; one open row per
server and image name. They never match on a command line.
"""

from __future__ import annotations

import json
from datetime import time
from typing import Annotated, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import scoping
from app.core.database import get_db
from app.core.security import get_current_user, require_permission
from app.services import alert_rule_scope as rs
from app.services import rule_conditions as rc
from app.services import alert_rule_exclusions as rx
from app.services import host_depth_metrics as hdm
from app.services import file_change_alerts as fca
from app.services import process_exec_alerts as pea
from app.services import windows_event_alerts as wea
from app.services.alert_priority import priority_for
from app.services.audit_service import write_audit_log

require_rule_manager = require_permission("alerts.manage")
from app.models.user import User

router = APIRouter(prefix="/host-alert-rules", tags=["Host Alert Rules"])

_METRIC = ("^(host_cpu_pct|host_memory_pct|host_filesystem_pct|host_disk_util_pct|host_service_down"
           "|host_process_down|host_agent_offline|host_restart|host_shutdown"
           # Server depth metrics (alerting plan G-9/G-10, migrate-208; host_depth_metrics).
           "|host_swap_pct|host_disk_latency_ms|host_nic_errors|host_clock_skew_s|host_fs_days_left"
           "|host_auto_service_stopped"
           # Collected Windows events (migrate-222; windows_event_alerts).
           "|host_windows_event"
           # File integrity changes (migrate-234; file_change_alerts).
           "|host_file_change"
           # Process execution record (migrate-236; process_exec_alerts).
           "|host_process_exec)$")
_OPERATOR = "^(gt|gte|lt|lte|eq|neq|>|<|>=|<=|==|!=)$"
_HHMM = "^([01][0-9]|2[0-3]):[0-5][0-9]$"

_COLUMNS = (
    "id, name, description, enabled, metric, operator, threshold, "
    "severity, min_duration, clear_duration, cooldown, notify_channels, server_id, target, "
    "recovery_alert, conditions, condition_logic, condition_tree, priority, escalation_policy_id, "
    "schedule_start, schedule_end, schedule_days, scope_tag, group_id, event_match, file_match, exec_match, "
    "created_at, updated_at"
)
# Threshold metrics: the ones a reset threshold and clear hold apply to.
_PCT_METRICS = ("host_cpu_pct", "host_memory_pct", "host_filesystem_pct", "host_disk_util_pct",
                "host_swap_pct", "host_disk_latency_ms", "host_nic_errors", "host_clock_skew_s",
                "host_fs_days_left")
_LOW_OPS = ("lt", "lte", "<", "<=")


def _metric_rule(metric, operator, threshold, target):
    """(operator, threshold) as stored for a metric with its own shape, 422
    when they cannot work:

    * host_auto_service_stopped fires per stopped automatic service: the
      stored condition is always "> 0" (a stopped service reads 1); ``target``
      is optional and lists service name patterns to leave out.
    * host_fs_days_left is "fewer than N days until full": < or <=, N > 0.
    * host_windows_event fires on a matching event: always ">= 1".
    * host_file_change fires on a matching file change: always ">= 1".
    * host_process_exec fires on a matching process start: always ">= 1".
    """
    if metric == "host_auto_service_stopped":
        return "gt", 0.0
    if metric in (wea.METRIC, fca.METRIC, pea.METRIC):
        return "gte", 1.0
    if metric == "host_fs_days_left":
        if operator not in _LOW_OPS:
            raise HTTPException(422, "A days-until-full rule fires below a number of days: use < or <=")
        if threshold is None or float(threshold) <= 0:
            raise HTTPException(422, "Days until full must be more than 0")
    return operator, threshold


_TARGET_MAX = 255     # alert_rules.target is VARCHAR(255)


def _event_match(metric, raw) -> Optional[str]:
    """The stored event_match (JSON) of a rule: required for Windows event
    rules, refused for every other metric."""
    if metric != wea.METRIC:
        if raw:
            raise HTTPException(422, "Only a Windows event rule matches events")
        return None
    try:
        return json.dumps(wea.validate_match(raw))
    except wea.MatchError as exc:
        raise HTTPException(422, str(exc)) from exc


def _file_match(metric, raw) -> Optional[str]:
    """The stored file_match (JSON) of a rule: required for file change rules,
    refused for every other metric."""
    if metric != fca.METRIC:
        if raw:
            raise HTTPException(422, "Only a file change rule matches file changes")
        return None
    try:
        return json.dumps(fca.validate_match(raw))
    except fca.MatchError as exc:
        raise HTTPException(422, str(exc)) from exc


def _exec_match(metric, raw) -> Optional[str]:
    """The stored exec_match (JSON) of a rule: required for process execution
    rules, refused for every other metric."""
    if metric != pea.METRIC:
        if raw:
            raise HTTPException(422, "Only a process execution rule matches process starts")
        return None
    try:
        return json.dumps(pea.validate_match(raw))
    except pea.MatchError as exc:
        raise HTTPException(422, str(exc)) from exc


def _service_target(metric, target):
    """The stored target of a rule: for "Service stopped" the named services, trimmed, without
    repeats, as "a, b" (422 when they do not fit the column); other metrics' target as given."""
    if metric != "host_service_down":
        return target
    names = hdm.service_targets(target)
    if not names:
        raise HTTPException(400, "target is required for host_service_down")
    joined = ", ".join(names)
    if len(joined) > _TARGET_MAX:
        raise HTTPException(422, f"The {len(names)} services do not fit one rule ({len(joined)} of "
                                 f"{_TARGET_MAX} characters): split them over two rules")
    return joined


class HostRuleCreate(BaseModel):
    name: str
    description: Optional[str] = None
    enabled: bool = True
    # Required unless condition_tree is given (then it mirrors the first condition).
    metric: Optional[str] = Field(None, pattern=_METRIC)
    operator: str = Field("gt", pattern=_OPERATOR)
    threshold: float = 0
    severity: str = Field("warning", pattern="^(info|warning|critical)$")
    min_duration: int = Field(0, ge=0, le=86400)
    # None = the evaluator default (300 s); 0 = resolve on the first healthy sample.
    clear_duration: Optional[int] = Field(None, ge=0, le=86400)
    # None = automatic for percent metrics (threshold -/+ 2 points).
    reset_threshold: Optional[float] = Field(None, allow_inf_nan=False)
    recovery_alert: bool = False
    cooldown: int = Field(300, ge=0, le=86400)
    notify_channels: list[str] = Field(default_factory=list)
    server_id: Optional[UUID] = None
    # Without server_id: only servers with this tag and/or in this device group
    # (static or dynamic, subgroups included). None = every server.
    scope_tag: Optional[str] = Field(None, max_length=64)
    group_id: Optional[UUID] = None
    target: Optional[str] = None
    # Windows event rules only: {"channel", "event_ids", "provider"?, "field"?}.
    event_match: Optional[dict] = None
    # File change rules only: {"actions", "folder"?, "extensions"?, "names"?, "trusted_publishers"?}.
    file_match: Optional[dict] = None
    # Process execution rules only: {"image_names"?, "parent_names"?, "path_contains"?,
    # "trusted_publishers"?, "unsigned_only"?} (at least one of the first three).
    exec_match: Optional[dict] = None
    # Two or more conditions joined by AND/OR (rule_conditions); None = one condition.
    condition_tree: Optional[dict] = None
    # None = derived from severity (critical -> P2, warning -> P3, info -> P4).
    priority: Optional[str] = Field(None, pattern="^P[1-4]$")
    # None = the priority's default escalation policy.
    escalation_policy_id: Optional[UUID] = None
    # None = notify at any time / on every day.
    schedule_start: Optional[str] = Field(None, pattern=_HHMM)
    schedule_end: Optional[str] = Field(None, pattern=_HHMM)
    schedule_days: Optional[list[Annotated[int, Field(ge=1, le=7)]]] = None


class HostRuleUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    metric: Optional[str] = Field(None, pattern=_METRIC)
    operator: Optional[str] = Field(None, pattern=_OPERATOR)
    threshold: Optional[float] = None
    severity: Optional[str] = Field(None, pattern="^(info|warning|critical)$")
    min_duration: Optional[int] = Field(None, ge=0, le=86400)
    clear_duration: Optional[int] = Field(None, ge=0, le=86400)
    reset_threshold: Optional[float] = Field(None, allow_inf_nan=False)
    recovery_alert: Optional[bool] = None
    cooldown: Optional[int] = Field(None, ge=0, le=86400)
    notify_channels: Optional[list[str]] = None
    target: Optional[str] = None
    event_match: Optional[dict] = None
    file_match: Optional[dict] = None
    exec_match: Optional[dict] = None
    # A tree makes the rule combined; an explicit null makes it single again.
    condition_tree: Optional[dict] = None
    priority: Optional[str] = Field(None, pattern="^P[1-4]$")
    escalation_policy_id: Optional[UUID] = None
    # An explicit null moves the rule to all servers.
    server_id: Optional[UUID] = None
    scope_tag: Optional[str] = Field(None, max_length=64)
    group_id: Optional[UUID] = None
    schedule_start: Optional[str] = Field(None, pattern=_HHMM)
    schedule_end: Optional[str] = Field(None, pattern=_HHMM)
    schedule_days: Optional[list[Annotated[int, Field(ge=1, le=7)]]] = None


def _clock(value: Optional[str]) -> Optional[time]:
    """A validated HH:MM as the time the column stores (asyncpg binds time, not text)."""
    return time.fromisoformat(value) if value else None


def _days(value) -> Optional[str]:
    """schedule_days as stored: the distinct days in order, or NULL for every day."""
    days = sorted(set(value or []))
    return json.dumps(days) if days else None


async def _scope_or_422(db: AsyncSession, server_id, scope_tag, group_id) -> tuple[Optional[str], Optional[UUID]]:
    """(scope_tag, group_id) as stored: a rule for one server has neither; a
    group must exist (static or dynamic, any member kind)."""
    tag = (scope_tag or "").strip() or None
    if server_id and (tag or group_id):
        raise HTTPException(422, "A rule for one server has no tag or group scope")
    if group_id and not (await db.execute(text("SELECT 1 FROM device_groups WHERE id = :id"),
                                          {"id": group_id})).first():
        raise HTTPException(422, "Device group not found")
    return tag, group_id


async def _policy_or_422(db: AsyncSession, policy_id) -> Optional[UUID]:
    if policy_id is None:
        return None
    if not (await db.execute(text("SELECT 1 FROM escalation_policies WHERE id = :id"),
                             {"id": policy_id})).first():
        raise HTTPException(422, "Escalation policy not found")
    return policy_id


def _channels(ids) -> str:
    """notify_channels as stored: string ids, each once, in order."""
    return json.dumps(list(dict.fromkeys(str(c) for c in ids or [] if c not in (None, ""))))


def _conditions(value) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def _reset_of(conditions, metric) -> Optional[float]:
    for c in _conditions(conditions):
        if isinstance(c, dict) and c.get("metric") == metric and c.get("reset_threshold") is not None:
            return float(c["reset_threshold"])
    return None


def _condition_json(metric, operator, threshold, reset) -> Optional[str]:
    """The stored condition for an explicit reset level (None = no condition
    row: the flat columns plus the automatic reset). 422 when the reset level
    is not on the healthy side of the trigger."""
    if reset is None:
        return None
    if metric not in _PCT_METRICS:
        raise HTTPException(422, "A reset threshold applies to threshold rules (CPU, memory, swap, filesystem, "
                                 "disk, network errors, clock offset, days until full)")
    from app.services.network_conditions import validate_conditions
    cond = {"metric": metric, "operator": operator, "threshold": float(threshold or 0),
            "reset_threshold": float(reset)}
    try:
        validate_conditions([cond])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return json.dumps([cond])


def _auto_reset(metric, operator, threshold) -> Optional[float]:
    if metric == "host_fs_days_left" and operator in _LOW_OPS and threshold is not None:
        return float(threshold) + 1.0   # one day on the healthy side (host_alert_service)
    from app.services.network_conditions import auto_reset_threshold
    return auto_reset_threshold({"metric": metric, "operator": operator, "threshold": threshold})


def _tree_or_422(tree) -> dict:
    try:
        return rc.validate_tree(tree, "server")
    except rc.TreeError as exc:
        raise HTTPException(422, str(exc)) from exc


def _tree_columns(tree: dict) -> dict:
    """The stored columns of a combined rule: the tree, and the flat columns
    mirroring its first condition."""
    m = rc.mirror(tree)
    return {"condition_tree": json.dumps(tree), "metric": m["metric"], "operator": m["operator"],
            "threshold": m["threshold"], "conditions": json.dumps(m["conditions"]),
            "condition_logic": m["condition_logic"], "target": None}


def _row(r) -> dict:
    threshold = float(r.threshold) if r.threshold is not None else None
    tree = rc.parse(getattr(r, "condition_tree", None))
    return {
        "id": str(r.id),
        "name": r.name,
        "description": r.description,
        "enabled": r.enabled,
        "metric": r.metric,
        "operator": r.operator,
        "threshold": float(r.threshold) if r.threshold is not None else None,
        "severity": r.severity,
        "min_duration": r.min_duration,
        "clear_duration": r.clear_duration,
        "reset_threshold": None if tree else _reset_of(r.conditions, r.metric),
        "auto_reset_threshold": None if tree else _auto_reset(r.metric, r.operator, threshold),
        "condition_tree": tree,
        "condition_label": rc.tree_label(tree) if tree else None,
        "recovery_alert": bool(r.recovery_alert),
        "cooldown": r.cooldown,
        "notify_channels": r.notify_channels or [],
        "server_id": str(r.server_id) if r.server_id else None,
        "target": r.target,
        "priority": r.priority,
        "effective_priority": priority_for(r.priority, r.severity),
        "escalation_policy_id": str(r.escalation_policy_id) if r.escalation_policy_id else None,
        "schedule_start": r.schedule_start.strftime("%H:%M") if r.schedule_start else None,
        "schedule_end": r.schedule_end.strftime("%H:%M") if r.schedule_end else None,
        "schedule_days": r.schedule_days or [],
        "scope_tag": r.scope_tag,
        "group_id": str(r.group_id) if r.group_id else None,
        "event_match": wea.parse(getattr(r, "event_match", None)),
        "event_label": (wea.describe(wea.parse(getattr(r, "event_match", None)))
                        if r.metric == wea.METRIC else None),
        "file_match": fca.parse(getattr(r, "file_match", None)),
        "file_label": (fca.describe(fca.parse(getattr(r, "file_match", None)))
                       if r.metric == fca.METRIC else None),
        "exec_match": pea.parse(getattr(r, "exec_match", None)),
        "exec_label": (pea.describe(pea.parse(getattr(r, "exec_match", None)))
                       if r.metric == pea.METRIC else None),
        "created_at": r.created_at,
        "updated_at": r.updated_at,
    }


@router.get("")
async def list_host_rules(
    server_id: Optional[UUID] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """List host rules. With server_id: rules that apply to it (its own + global),
    each global one with ``excluded`` (who disabled it for this server and
    when, or null) and ``active`` (its effect on this server)."""
    if server_id:
        rows = (await db.execute(text(
            f"SELECT {_COLUMNS} FROM alert_rules "
            "WHERE metric LIKE 'host\\_%' AND (server_id = :sid OR server_id IS NULL) "
            "ORDER BY server_id NULLS FIRST, metric, threshold"
        ), {"sid": server_id})).all()
        try:
            async with db.begin_nested():
                excluded = await rx.for_asset(db, "server", server_id)
        except Exception:
            excluded = {}      # before migrate-187
        server = {"id": str(server_id), "tags": (await db.execute(text(
            "SELECT tags FROM servers WHERE id = :id"), {"id": server_id})).scalar()}
        if any(r.group_id for r in rows):
            from app.services.device_groups import membership
            server["_groups"] = await membership.groups_of(db, "server", str(server_id)) or set()
        items = []
        for r in rows:
            if not r.server_id and not rx.server_scope_covers(r._mapping, server):
                continue   # a tag / group scope that leaves this server out
            row = _row(r)
            ex = None if r.server_id else excluded.get(str(r.id))
            items.append({**row, "excluded": ex, "active": bool(r.enabled) and ex is None})
        return {"items": items}
    else:
        rows = (await db.execute(text(
            f"SELECT {_COLUMNS} FROM alert_rules WHERE metric LIKE 'host\\_%' "
            "ORDER BY server_id NULLS FIRST, metric, threshold"
        ))).all()
    return {"items": [_row(r) for r in rows]}


@router.get("/service-names")
async def service_names(
    q: Optional[str] = Query(None, max_length=200, description="Words of the service name, display name or category"),
    server_id: Optional[UUID] = Query(None, description="Only the services this server reports"),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Service names for the "Service stopped" rule editor: what the servers the caller can see report
    (Windows services and systemd units), most widespread first, classified like Inventory > Services."""
    from app.services import server_service_catalog as ssc
    scope = await scoping.visible_tags(db, user)
    return await ssc.picker(db, scope=scope, q=q, server_id=str(server_id) if server_id else None, limit=limit)


class WindowsEventCoverageRequest(BaseModel):
    event_match: dict
    server_id: Optional[UUID] = None
    scope_tag: Optional[str] = Field(None, max_length=64)
    group_id: Optional[UUID] = None


@router.post("/windows-event-coverage")
async def windows_event_coverage(
    data: WindowsEventCoverageRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("servers.view")),
):
    """For a Windows event rule being edited: which servers in its scope (that
    the caller can see) have an agent and policy that collect its events. A rule
    on an event no policy collects never fires; this says so before saving."""
    try:
        match = wea.validate_match(data.event_match)
    except wea.MatchError as exc:
        raise HTTPException(422, str(exc)) from exc
    scope = await scoping.visible_tags(db, user)
    return await wea.coverage(db, match, server_id=data.server_id,
                              scope_tag=(data.scope_tag or "").strip() or None,
                              group_id=data.group_id, visible=scope)


@router.post("")
async def create_host_rule(
    data: HostRuleCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    if data.condition_tree is not None:
        if data.reset_threshold is not None:
            raise HTTPException(422, "A combined rule keeps each condition's clear level on the condition")
        if data.event_match:
            raise HTTPException(422, "A Windows event rule cannot combine conditions")
        if data.file_match:
            raise HTTPException(422, "A file change rule cannot combine conditions")
        if data.exec_match:
            raise HTTPException(422, "A process execution rule cannot combine conditions")
        combined = _tree_columns(_tree_or_422(data.condition_tree))
        event_match = file_match = exec_match = None
    else:
        if not data.metric:
            raise HTTPException(422, "Choose what the rule watches")
        if data.metric in ("host_process_down", "host_service_down") and not data.target:
            raise HTTPException(400, f"target is required for {data.metric}")
        data.target = _service_target(data.metric, data.target)
        data.operator, data.threshold = _metric_rule(data.metric, data.operator, data.threshold, data.target)
        event_match = _event_match(data.metric, data.event_match)
        file_match = _file_match(data.metric, data.file_match)
        exec_match = _exec_match(data.metric, data.exec_match)
        combined = {"condition_tree": None, "metric": data.metric, "operator": data.operator,
                    "threshold": data.threshold, "target": data.target, "condition_logic": "AND",
                    "conditions": _condition_json(data.metric, data.operator, data.threshold,
                                                  data.reset_threshold)}
    scope_tag, group_id = await _scope_or_422(db, data.server_id, data.scope_tag, data.group_id)
    await rs.guard_rule_change(db, user, {**data.model_dump(), "metric": combined["metric"],
                                          "scope_tag": scope_tag, "group_id": group_id})
    row = (await db.execute(text(
        "INSERT INTO alert_rules "
        "(name, description, enabled, metric, operator, threshold, severity, "
        " min_duration, clear_duration, cooldown, notify_channels, server_id, target, "
        " recovery_alert, conditions, condition_logic, condition_tree, subject_type, "
        " priority, escalation_policy_id, "
        " schedule_start, schedule_end, schedule_days, scope_tag, group_id, event_match, file_match, exec_match, "
        " created_by) "
        "VALUES (:name, :description, :enabled, :metric, :operator, :threshold, :severity, "
        " :min_duration, :clear_duration, :cooldown, CAST(:notify_channels AS jsonb), :server_id, :target, "
        " :recovery_alert, CAST(:conditions AS jsonb), :condition_logic, CAST(:condition_tree AS jsonb), "
        " 'server', :priority, :escalation_policy_id, "
        " :schedule_start, :schedule_end, CAST(:schedule_days AS jsonb), :scope_tag, :group_id, "
        " CAST(:event_match AS jsonb), CAST(:file_match AS jsonb), CAST(:exec_match AS jsonb), :created_by) "
        f"RETURNING {_COLUMNS}"
    ), {
        "name": data.name, "description": data.description, "enabled": data.enabled,
        "metric": combined["metric"], "operator": combined["operator"], "threshold": combined["threshold"],
        "severity": data.severity, "min_duration": data.min_duration,
        "clear_duration": data.clear_duration, "cooldown": data.cooldown,
        "notify_channels": _channels(data.notify_channels),
        "server_id": data.server_id, "target": combined["target"],
        "recovery_alert": data.recovery_alert, "conditions": combined["conditions"],
        "condition_logic": combined["condition_logic"], "condition_tree": combined["condition_tree"],
        "priority": data.priority,
        "escalation_policy_id": await _policy_or_422(db, data.escalation_policy_id),
        "schedule_start": _clock(data.schedule_start), "schedule_end": _clock(data.schedule_end),
        "schedule_days": _days(data.schedule_days),
        "scope_tag": scope_tag, "group_id": group_id,
        "event_match": event_match,
        "file_match": file_match,
        "exec_match": exec_match,
        "created_by": user.id,
    })).first()
    await write_audit_log(db, actor=user, action="alert_rule.create", resource_type="alert_rule",
                          resource_id=str(row.id),
                          metadata={"name": data.name, "metric": combined["metric"],
                                    "combined": combined["condition_tree"] is not None,
                                    "server_id": str(data.server_id) if data.server_id else None})
    await db.commit()
    return _row(row)


@router.put("/{rule_id}")
async def update_host_rule(
    rule_id: UUID,
    data: HostRuleUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    fields = data.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(400, "no fields to update")
    before = await rs.rule_row(db, rule_id)
    if not before or not str(before.get("metric") or "").startswith("host_"):
        raise HTTPException(404, "host alert rule not found")
    if any(k in fields for k in ("server_id", "scope_tag", "group_id")):
        merged = {**before, **fields}
        if fields.get("server_id"):
            # moving to one server drops a tag / group scope
            merged["scope_tag"], merged["group_id"] = None, None
            fields["scope_tag"], fields["group_id"] = None, None
        tag, grp = await _scope_or_422(db, merged.get("server_id"), merged.get("scope_tag"), merged.get("group_id"))
        if "scope_tag" in fields:
            fields["scope_tag"] = tag
        if "group_id" in fields:
            fields["group_id"] = grp
    await rs.guard_rule_change(db, user, before, {**before, **fields})
    # NOT NULL columns: an explicit null means "leave it as it is".
    for key in ("recovery_alert", "enabled", "metric", "operator", "threshold",
                "min_duration", "cooldown", "name", "severity"):
        if key in fields and fields[key] is None:
            del fields[key]
    was_combined = rc.parse(before.get("condition_tree")) is not None
    tree_given = "condition_tree" in fields
    new_tree = fields.pop("condition_tree", None)
    if new_tree is not None:
        # A combined rule: the tree builds every condition column.
        if fields.get("reset_threshold") is not None:
            raise HTTPException(422, "A combined rule keeps each condition's clear level on the condition")
        if fields.get("event_match"):
            raise HTTPException(422, "A Windows event rule cannot combine conditions")
        if fields.get("file_match"):
            raise HTTPException(422, "A file change rule cannot combine conditions")
        if fields.get("exec_match"):
            raise HTTPException(422, "A process execution rule cannot combine conditions")
        for key in ("metric", "operator", "threshold", "target", "reset_threshold"):
            fields.pop(key, None)
        fields.update(_tree_columns(_tree_or_422(new_tree)))
        fields["event_match"] = None
        fields["file_match"] = None
        fields["exec_match"] = None
        fields["subject_type"] = "server"
    else:
        if tree_given and was_combined:
            # Back to one condition: the first one, unless the request names another.
            first = rc.leaves(rc.parse(before.get("condition_tree")))[0]
            fields.setdefault("metric", first["metric"])
            fields.setdefault("operator", first["operator"])
            fields.setdefault("threshold", first["threshold"])
            fields.setdefault("target", first.get("target"))
            fields.setdefault("reset_threshold", first.get("reset_threshold"))
            fields["condition_tree"] = None
            fields["condition_logic"] = "AND"
        elif was_combined and any(k in fields for k in ("metric", "operator", "threshold", "target",
                                                           "reset_threshold")):
            raise HTTPException(422, "This rule combines conditions: change them through condition_tree")
        if "event_match" in fields or "metric" in fields:
            merged = {**before, **fields}
            raw = fields.get("event_match") if "event_match" in fields else (
                wea.parse(before.get("event_match")) if merged.get("metric") == wea.METRIC else None)
            fields["event_match"] = _event_match(merged.get("metric"), raw)
        if "file_match" in fields or "metric" in fields:
            merged = {**before, **fields}
            raw = fields.get("file_match") if "file_match" in fields else (
                fca.parse(before.get("file_match")) if merged.get("metric") == fca.METRIC else None)
            fields["file_match"] = _file_match(merged.get("metric"), raw)
        if "exec_match" in fields or "metric" in fields:
            merged = {**before, **fields}
            raw = fields.get("exec_match") if "exec_match" in fields else (
                pea.parse(before.get("exec_match")) if merged.get("metric") == pea.METRIC else None)
            fields["exec_match"] = _exec_match(merged.get("metric"), raw)
        if "target" in fields or "metric" in fields:
            merged = {**before, **fields}
            if merged.get("metric") == "host_service_down":
                fields["target"] = _service_target("host_service_down", merged.get("target"))
        if any(k in fields for k in ("metric", "operator", "threshold")):
            merged = {**before, **fields}
            op, thr = _metric_rule(merged.get("metric"), merged.get("operator"), merged.get("threshold"),
                                   merged.get("target"))
            if (op, thr) != (merged.get("operator"), merged.get("threshold")):
                fields["operator"], fields["threshold"] = op, thr
        # The reset level lives in the rule's condition; rebuild it whenever the
        # trigger or the reset changes (a reset left on the wrong side is a 422).
        if any(k in fields for k in ("metric", "operator", "threshold", "reset_threshold")):
            merged = {**before, **fields}
            if "reset_threshold" in fields:
                reset = fields.pop("reset_threshold")
            else:
                reset = _reset_of(before.get("conditions"), before.get("metric"))
                if merged.get("metric") not in _PCT_METRICS:
                    reset = None   # a stored reset does not follow the rule to a non-threshold metric
            fields["conditions"] = _condition_json(merged.get("metric"), merged.get("operator"),
                                                   merged.get("threshold"), reset)
    if not fields:
        raise HTTPException(400, "no fields to update")
    sets, params = [], {"id": rule_id}
    for k, v in fields.items():
        if k == "notify_channels":
            sets.append("notify_channels = CAST(:notify_channels AS jsonb)")
            params["notify_channels"] = _channels(v)
        elif k in ("conditions", "condition_tree", "event_match", "file_match", "exec_match"):
            sets.append(f"{k} = CAST(:{k} AS jsonb)")
            params[k] = v
        elif k == "escalation_policy_id":
            sets.append("escalation_policy_id = :escalation_policy_id")
            params[k] = await _policy_or_422(db, v)
        elif k in ("schedule_start", "schedule_end"):
            sets.append(f"{k} = :{k}")
            params[k] = _clock(v)
        elif k == "schedule_days":
            sets.append("schedule_days = CAST(:schedule_days AS jsonb)")
            params[k] = _days(v)
        else:
            sets.append(f"{k} = :{k}")
            params[k] = v
    sets.append("updated_at = NOW()")
    row = (await db.execute(text(
        f"UPDATE alert_rules SET {', '.join(sets)} WHERE id = :id AND metric LIKE 'host\\_%' "
        f"RETURNING {_COLUMNS}"
    ), params)).first()
    if not row:
        raise HTTPException(404, "host alert rule not found")
    await write_audit_log(db, actor=user, action="alert_rule.update", resource_type="alert_rule",
                          resource_id=str(rule_id),
                          metadata={"changes": rs.rule_changes(before, await rs.rule_row(db, rule_id))})
    await db.commit()
    return _row(row)


@router.post("/{rule_id}/toggle")
async def toggle_host_rule(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    before = await rs.rule_row(db, rule_id)
    if before:
        await rs.guard_rule_change(db, user, before)
    row = (await db.execute(text(
        "UPDATE alert_rules SET enabled = NOT enabled, updated_at = NOW() "
        f"WHERE id = :id AND metric LIKE 'host\\_%' RETURNING {_COLUMNS}"
    ), {"id": rule_id})).first()
    if not row:
        raise HTTPException(404, "host alert rule not found")
    await write_audit_log(db, actor=user, action="alert_rule.toggle", resource_type="alert_rule",
                          resource_id=str(rule_id), metadata={"enabled": row.enabled})
    await db.commit()
    return _row(row)


@router.delete("/{rule_id}")
async def delete_host_rule(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    before = await rs.rule_row(db, rule_id)
    if before:
        await rs.guard_rule_change(db, user, before)
    res = await db.execute(text(
        "DELETE FROM alert_rules WHERE id = :id AND metric LIKE 'host\\_%'"
    ), {"id": rule_id})
    if not res.rowcount:
        raise HTTPException(404, "host alert rule not found")
    await write_audit_log(db, actor=user, action="alert_rule.delete", resource_type="alert_rule",
                          resource_id=str(rule_id),
                          metadata={"name": (before or {}).get("name"),
                                    "rule": rs.rule_changes({}, before)})
    await db.commit()
    return {"deleted": True}
