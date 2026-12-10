from app.services.notification_transport import NotificationHTTPClient
from app.services.sms_transport import send_sms_request
from app.core.crypto import encrypt_config, decrypt_config
import ssl
import json
from uuid import UUID

from app.services.interface_alert_scope import InterfaceScope
from datetime import datetime, time, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user, require_permission
from app.services import alert_rule_scope as rs
from app.services.audit_service import write_audit_log

# Rule and routing changes are policy administration, separate from triage
# (Alerts review A05): alerts.manage, plus the tag-scope guard per rule.
require_rule_manager = require_permission("alerts.manage")
from app.models.user import User
from app.services import alert_phrasing as ap
from app.services import alert_priority as prio
from app.services import netflow_alert_service as nfa
from app.services import apm_event_rules as aer
from app.services import alert_rule_exclusions as rx
from app.services import service_metric_alert_service as sma
from app.services import appliance_alert_service as apl
from app.services import virtualization_alert_service as vma
from app.services import monitoring_gap_alert_service as gap
from app.services import rule_conditions as rc
from app.core import scoping


def _validate_apm_event(rule):
    try:
        aer.validate_definition(rule)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


async def _validate_apm_event_target(db, rule):
    if rule.get('metric') not in aer.EVENT_METRICS or not rule.get('target'):
        return
    table = 'apm_synthetic_monitors' if rule['metric'] == aer.SYNTHETIC else 'apm_slos'
    found = (await db.execute(text(f'SELECT 1 FROM {table} WHERE id=:id'),
                              {'id': UUID(str(rule['target']))})).scalar()
    if not found:
        raise HTTPException(422, 'The selected scenario or SLO no longer exists')

router = APIRouter(prefix="/alert-rules", tags=["Alert Rules"])


def _validate_network_contract(metric, conditions, existing=None):
    """``existing`` is the stored rule on an update (None on create): metrics it
    already uses stay allowed, so an old rule on a retired key remains editable."""
    from app.services.network_conditions import (supported, UNMAPPED_METRICS, validate_conditions,
                                                 refuse_new_metrics)
    items = conditions or [dict(metric=metric, operator='>', threshold=0)]
    _refuse_ignored_conditions(conditions, existing)
    if any(apl.is_appliance_metric(c.get('metric')) for c in items) or apl.is_appliance_metric(metric):
        _validate_appliance_conditions(metric, items if conditions else None)
        return
    try:
        refuse_new_metrics(items, _rule_metrics(existing) if existing is not None else ())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if any(c.get('reset_threshold') is not None and not supported(c.get('metric'))
           and c.get('metric') not in sma.METRICS and c.get('metric') not in vma.METRICS for c in items):
        raise HTTPException(status_code=422, detail='Reset thresholds require a network metric')
    if any(supported(c.get('metric')) or c.get('metric') in UNMAPPED_METRICS for c in items):
        try:
            validate_conditions(items)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


# Sources whose evaluators judge only a rule's first condition: a second one
# would be stored and silently ignored, so it is refused (multi-condition
# rules phase 1, docs/multi-condition-rules.md). Server rules combine
# conditions through /host-alert-rules condition_tree instead.
_SINGLE_CONDITION_SOURCES = (
    ("apm_", "APM and browser (RUM) rules take a single condition"),
    ("udt_", "Device Tracker rules take a single condition"),
    ("netpath_", "NetPath rules take a single condition"),
    ("service_status", "Service status rules take a single condition"),
)


_COMBINED_SCOPE = {
    "device": ("device_id", "group_id", "device_type", "location", "scope_tag", "profile_id"),
    "service_check": ("service_check_id", "service_check_group_id", "scope_tag"),
    # target = the service name (APM) or the connector id (virtualisation).
    "apm_service": (),
    "virtualization": ("device_id", "scope_tag"),
    "appliance": (),
}
_SCOPE_FIELDS = ("device_id", "group_id", "device_type", "location", "profile_id", "if_role",
                 "service_check_id", "service_check_group_id", "server_id")


def _combined_or_422(tree, subject, rule: dict) -> dict:
    """A combined rule's tree as stored; 422 for a subject, tree or scope
    the combined evaluator cannot take."""
    if not subject:
        raise HTTPException(status_code=422, detail="A combined rule needs a subject_type")
    try:
        tree = rc.validate_tree(tree, subject)
    except rc.TreeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    allowed = set(_COMBINED_SCOPE[subject])
    stray = [f for f in _SCOPE_FIELDS if rule.get(f) and f not in allowed]
    if stray:
        raise HTTPException(status_code=422,
                            detail=f"A combined {rc.SUBJECT_NOUNS[subject]} rule cannot be scoped by {stray[0]}")
    return tree


def _refuse_ignored_conditions(conditions, existing=None) -> None:
    if not conditions or len(conditions) < 2:
        return
    if existing is not None and len(_json_value(existing.get('conditions')) or []) > 1:
        return      # stored before this check: stays editable
    for c in conditions:
        metric = str(c.get('metric') or '')
        for prefix, message in _SINGLE_CONDITION_SOURCES:
            if metric.startswith(prefix):
                raise HTTPException(status_code=422, detail=message)


_SERVICE_METRIC_DEVICE_SCOPES = ("group_id", "device_type", "location", "profile_id", "if_role")
_ORDER_OPERATORS = (">", ">=", "<", "<=", "gt", "gte", "lt", "lte")


def _validate_service_metric(rule: dict) -> None:
    """Certificate-expiry / response-time rules (migrate-199): one condition on
    one of these metrics, an ordering operator, a sensible limit, a clear level
    on the healthy side, and the scope the metric's asset has (service checks:
    check, check group, linked device, tag; F5 certificates: the device scopes)."""
    conditions = _json_value(rule.get("conditions")) or None
    items = conditions or [dict(metric=rule.get("metric"), operator=rule.get("operator"),
                                threshold=rule.get("threshold"))]
    metrics = [c.get("metric") for c in items]
    if not any(m in sma.METRICS for m in metrics):
        return
    if len(items) != 1:
        raise HTTPException(status_code=422,
                            detail="Certificate-expiry and response-time rules take a single condition")
    c = items[0]
    metric, op = c.get("metric"), (c.get("operator") or "").strip()
    if op not in _ORDER_OPERATORS:
        raise HTTPException(status_code=422, detail="Use <, <=, > or >= for this metric")
    try:
        threshold = float(c.get("threshold"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="A numeric limit is required") from None
    if metric == sma.RESPONSE_MS and threshold <= 0:
        raise HTTPException(status_code=422, detail="The response-time limit must be above 0 ms")
    if metric in sma.DAYS_METRICS and not -3650 <= threshold <= 3650:
        raise HTTPException(status_code=422, detail="The limit must be between -3650 and 3650 days")
    reset = c.get("reset_threshold")
    if reset is not None:
        high = op in (">", ">=", "gt", "gte")
        if (high and float(reset) > threshold) or (not high and float(reset) < threshold):
            raise HTTPException(status_code=422,
                                detail="The clear level must lie on the healthy side of the limit")
    if metric in sma.SERVICE_METRICS:
        if any(rule.get(k) for k in _SERVICE_METRIC_DEVICE_SCOPES):
            raise HTTPException(status_code=422, detail=(
                "Service check rules are scoped by service check, service check group, "
                "linked device or tag"))
    elif rule.get("service_check_id") or rule.get("service_check_group_id"):
        raise HTTPException(status_code=422,
                            detail="F5 certificate rules are scoped by device, not by service check")


def _validate_appliance_conditions(metric, conditions):
    """Appliance rules take one condition on one appliance metric; a reset
    (clear) level, when given, lies on the healthy side of the trigger."""
    items = conditions or []
    if items and (len(items) != 1 or items[0].get('metric') != metric):
        raise HTTPException(status_code=422,
                            detail='Appliance health rules take a single condition on their own metric')
    if not apl.is_appliance_metric(metric):
        raise HTTPException(status_code=422,
                            detail='Appliance health metrics cannot be combined with other metrics')
    if items and items[0].get('reset_threshold') is not None:
        op = ap.normalize_operator(items[0].get('operator'))
        reset, thr = float(items[0]['reset_threshold']), float(items[0]['threshold'])
        if not ((op in ('>', '>=') and reset <= thr) or (op in ('<', '<=') and reset >= thr)):
            raise HTTPException(status_code=422,
                                detail='Reset threshold must lie on the healthy side of the trigger')


# Appliance rules are about the ZenPlus appliance itself: the device-family
# scope columns mean nothing for them (and would confuse the tag-scope guard).
_APPLIANCE_CLEARED = ("device_id", "group_id", "service_check_id", "service_check_group_id",
                      "device_type", "location", "scope_tag", "trap_oid", "profile_id", "if_role")


def _rule_metrics(rule) -> set:
    """Every metric a stored rule uses (flat column and conditions)."""
    out = {rule.get('metric')} if rule.get('metric') else set()
    conds = rule.get('conditions')
    if isinstance(conds, str):
        try:
            conds = json.loads(conds)
        except ValueError:
            conds = None
    out.update(c.get('metric') for c in conds or [] if isinstance(c, dict))
    return out


async def _validate_template_states(db, conditions):
    """A "==" / "!=" condition on a template state (enum) metric must name one of
    the metric's codes in at least one template; 422 lists the known states."""
    from app.services import template_states as ts
    wanted = {c.get('metric')[4:] for c in conditions or []
              if str(c.get('metric') or '').startswith('tpl_') and c.get('operator') in ('==', '!=', 'eq', 'neq')}
    if not wanted:
        return
    rows = (await db.execute(text(
        "SELECT g.value FROM device_profiles p, jsonb_array_elements(p.oid_groups) g "
        "WHERE jsonb_typeof(p.oid_groups) = 'array' AND EXISTS (SELECT 1 FROM jsonb_array_elements("
        "  CASE WHEN jsonb_typeof(g.value->'metrics') = 'array' THEN g.value->'metrics' ELSE '[]'::jsonb END) m "
        "  WHERE m.value->>'key' = ANY(:keys))"), {"keys": sorted(wanted)})).all()
    infos: dict[str, list] = {}
    for (group,) in rows:
        for key, info in ts.metric_index([group if isinstance(group, dict) else json.loads(group)]).items():
            if key in wanted and info.is_state:
                infos.setdefault(key, []).append(info)
    for c in conditions or []:
        key = str(c.get('metric') or '')[4:]
        if key not in infos or c.get('operator') not in ('==', '!=', 'eq', 'neq'):
            continue
        code = c.get('threshold')
        if any(info.label(code) is not None for info in infos[key]):
            continue
        info = infos[key][0]
        known = ", ".join(f"{k} = {info.label(k)}" for k in info.known_codes())
        raise HTTPException(status_code=422, detail=(
            f"{info.group_name}: {info.name} has no state {float(code):g}; its states are {known}"))


_VIRT_REJECTED_SCOPES = ("group_id", "device_type", "location", "profile_id", "if_role",
                         "service_check_id", "service_check_group_id", "server_id")


async def _validate_virtualization_metric(db: AsyncSession, rule: dict) -> None:
    """Virtualisation rules (migrate-201): one condition on vm_host_disconnected,
    vm_datastore_pct or vm_alarm. The state metrics must fire on their worst
    value and never on 0; the percent metric takes an ordering operator, a
    limit within 0-100 and a clear level on the healthy side. Scope: one
    connector (target), the connector's linked device (device_id) or a
    connector tag (scope_tag); status-style triggers do not apply."""
    conditions = _json_value(rule.get("conditions")) or None
    items = conditions or [dict(metric=rule.get("metric"), operator=rule.get("operator"),
                                threshold=rule.get("threshold"))]
    if not any(c.get("metric") in vma.METRICS for c in items):
        return
    if len(items) != 1:
        raise HTTPException(status_code=422, detail="Virtualisation rules take a single condition")
    c = items[0]
    metric, op = c.get("metric"), (c.get("operator") or "").strip()
    try:
        threshold = float(c.get("threshold"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="A numeric limit is required") from None
    reset = c.get("reset_threshold")
    if metric in vma.STATE_METRICS:
        values = vma.STATE_VALUES[metric]
        if op not in ("==", ">", ">=", "eq", "gt", "gte") or sma.cmp(0, op, threshold) \
                or not sma.cmp(values[-1], op, threshold):
            raise HTTPException(status_code=422, detail=(
                "Use == 1 or >= 1 for a host disconnection; >= 1 (red or yellow) or >= 2 (red) for an alarm"))
        if reset is not None:
            raise HTTPException(status_code=422, detail="This metric clears when the state clears; "
                                                        "it takes no clear level")
    else:
        if op not in _ORDER_OPERATORS:
            raise HTTPException(status_code=422, detail="Use <, <=, > or >= for this metric")
        if not 0 <= threshold <= 100:
            raise HTTPException(status_code=422, detail="The limit must be between 0 and 100 %")
        if reset is not None:
            high = op in (">", ">=", "gt", "gte")
            if (high and float(reset) > threshold) or (not high and float(reset) < threshold):
                raise HTTPException(status_code=422,
                                    detail="The clear level must lie on the healthy side of the limit")
    if any(rule.get(k) for k in _VIRT_REJECTED_SCOPES):
        raise HTTPException(status_code=422, detail=(
            "Virtualisation rules are scoped by virtualisation source, its linked device or a source tag"))
    if (rule.get("trigger_on") or "any") != "any":
        raise HTTPException(status_code=422, detail="Virtualisation rules do not take a status trigger")
    target = (rule.get("target") or "").strip()
    if target:
        try:
            UUID(target)
        except ValueError:
            raise HTTPException(status_code=422, detail="Virtualisation source not found") from None
        found = (await db.execute(text("SELECT 1 FROM virtualization_connectors WHERE id = CAST(:id AS uuid)"),
                                  {"id": target})).first()
        if not found:
            raise HTTPException(status_code=422, detail="Virtualisation source not found")


_GAP_SERVER_FORBIDDEN = ("device_id", "device_type", "location", "profile_id", "if_role",
                         "service_check_id", "service_check_group_id", "target")
_GAP_DEVICE_FORBIDDEN = ("server_id", "service_check_id", "service_check_group_id", "if_role", "target")


def _validate_monitoring_gap(rule: dict) -> None:
    """Monitoring gap rules (migrate-202, docs/monitoring-gap-alerts.md): one
    condition ``> N`` or ``>= N`` minutes, 1..10080, any status trigger, and
    the scope the asset has (SNMP: the device scopes; agents: group and tag)."""
    conditions = _json_value(rule.get("conditions")) or None
    items = conditions or [dict(metric=rule.get("metric"), operator=rule.get("operator"),
                                threshold=rule.get("threshold"))]
    metrics = [c.get("metric") for c in items]
    if not any(m in gap.METRICS for m in metrics) and rule.get("metric") not in gap.METRICS:
        return
    if len(items) != 1 or items[0].get("metric") != rule.get("metric", items[0].get("metric")):
        raise HTTPException(status_code=422, detail="Monitoring gap rules take a single condition")
    c = items[0]
    # agent_data_lost counts collections lost in an hour; the others are minutes.
    unit = "collections" if c.get("metric") == gap.AGENT_DATA_LOST else "minutes"
    if (c.get("operator") or "").strip() not in gap.OPERATORS:
        raise HTTPException(status_code=422, detail=f"Use > or >= {unit} for a monitoring gap")
    try:
        minutes = float(c.get("threshold"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=f"The gap in {unit} is required") from None
    if not 1 <= minutes <= gap.MAX_MINUTES:
        raise HTTPException(status_code=422,
                            detail=f"The gap must be between 1 and {gap.MAX_MINUTES} {unit}")
    if c.get("reset_threshold") is not None:
        raise HTTPException(status_code=422,
                            detail="A monitoring gap clears when data returns; it takes no clear level")
    if (rule.get("trigger_on") or "any") != "any":
        raise HTTPException(status_code=422, detail="Monitoring gap rules use the trigger 'any'")
    forbidden = _GAP_SERVER_FORBIDDEN if c.get("metric") in gap.SERVER_METRICS else _GAP_DEVICE_FORBIDDEN
    if any(rule.get(k) for k in forbidden):
        raise HTTPException(status_code=422, detail=(
            "Agent rules of this kind are scoped by server, group or tag" if c.get("metric") in gap.SERVER_METRICS
            else "SNMP unreachable rules are scoped by device, group, type, location or tag"))


def _validate_interface_selectors(scope, metric, conditions, tree):
    from app.services.network_conditions import INTERFACE_METRICS
    metrics = [c["metric"] for c in conditions] if conditions else [metric]
    if scope and (tree or not any(m in INTERFACE_METRICS for m in metrics)):
        raise HTTPException(422, "Interface targeting requires an interface condition")


async def _validate_template_scope(db, metric, conditions, profile_id, if_role):
    """Template scope and interface roles (migrate-193) belong to SNMP and template
    metric rules, the ones network_alert_service evaluates; roles to interface metrics."""
    from app.services.network_alert_service import INTERFACE_METRICS, NETWORK_METRICS
    metrics = [c.get("metric") for c in (conditions or [])] or [metric]
    network = all(m in NETWORK_METRICS or str(m or "").startswith("tpl_") for m in metrics)
    if profile_id:
        if not network:
            raise HTTPException(status_code=422,
                                detail="A template scope applies to SNMP interface, device and template metric rules")
        exists = (await db.execute(text("SELECT 1 FROM device_profiles WHERE id = CAST(:id AS uuid)"),
                                   {"id": str(profile_id)})).first()
        if not exists:
            raise HTTPException(status_code=422, detail="The template does not exist")
    if if_role and not all(m in INTERFACE_METRICS for m in metrics):
        raise HTTPException(status_code=422, detail="An interface role applies to interface metrics only")


def _merge_condition_update(current, fields):
    """A partial flat edit must not leave a different compound rule active."""
    merged = dict(fields)
    conditions = merged.get('conditions', current.get('conditions'))
    if isinstance(conditions, str):
        conditions = json.loads(conditions)
    if conditions:
        conditions = [dict(c) for c in conditions]
        if 'conditions' not in merged:
            for key in ('metric', 'operator', 'threshold'):
                if key in merged:
                    conditions[0][key] = merged[key]
        merged.update({key: conditions[0][key] for key in ('metric', 'operator', 'threshold')})
        merged['conditions'] = conditions
    metric = merged.get('metric', current.get('metric'))
    _validate_network_contract(metric, conditions, existing=current)
    if metric == 'syslog':
        threshold = merged.get('threshold', current.get('threshold', 0))
        if threshold is None or not 0 <= threshold <= 7 or int(threshold) != threshold:
            raise HTTPException(status_code=422, detail='Syslog severity must be an integer from 0 to 7')
        merged['recovery_alert'] = False
        merged['min_duration'] = 0
    return merged


# NetFlow rules keep their scope in flow_scope; the device-family scope
# columns mean nothing for them and would confuse the tag-scope guard.
_NETFLOW_CLEARED = ("device_id", "group_id", "service_check_id", "service_check_group_id",
                    "device_type", "location", "scope_tag", "trap_oid", "target")


async def _netflow_definition(metric, operator, threshold, flow_scope, flow_params):
    """(operator, threshold, canonical scope, stored params) for a NetFlow rule;
    422 with the reason otherwise. Finding rules are on/off: == 1."""
    if metric == nfa.FINDING:
        operator, threshold = "==", 1.0
    try:
        scope, params = await nfa.validate_definition(metric, operator, threshold, flow_scope, flow_params)
    except nfa.RuleDefinitionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ap.normalize_operator(operator), float(threshold), scope, params


def _unique_channels(ids) -> list[str]:
    """Channel ids as stored: strings, each once, in order. A channel listed
    twice used to be sent twice."""
    return list(dict.fromkeys(str(c) for c in ids or [] if c not in (None, "")))


def _json_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

# Network-device (SNMP) metric keys, evaluated by network_alert_service.
_NETWORK_METRICS = (
    "cpu|memory|uptime_reset|temperature|fan_state|psu_state|"
    "if_in_bps|if_out_bps|if_util_pct|if_errors|if_discards|if_oper_status|"
    # Interface quality (migrate-205): error/discard share of packets,
    # oper-status changes in the rule's window, a link speed change.
    "if_error_rate_pct|if_discard_rate_pct|if_flaps|if_speed_changed|"
    "session_count|vpn_tunnel_state|ha_state|bgp_neighbor_down"
)
# APM and browser-RUM metric keys. Server RED keys are scoped by service; RUM
# keys are scoped by browser application ID. Rates are fractions in [0,1].
_APM_METRICS = (
    "apm_latency_p50|apm_latency_p95|apm_latency_p99|"
    "apm_error_rate|apm_throughput|apm_apdex|"
    "apm_rum_lcp_p75|apm_rum_inp_p75|apm_rum_cls_p75|"
    "apm_rum_error_session_rate|apm_rum_resource_failure_rate|apm_rum_new_error_groups|"
    "apm_slo_burn|apm_synthetic_down|apm_anomaly"
)
# User Device Tracker metric keys (migrate-060 CHECK), evaluated by
# udt_alert_service. The first four are event-driven (threshold acts as an
# on/off toggle); udt_port_capacity_pct is a numeric percentage with
# raise/resolve.
_UDT_METRICS = (
    "udt_new_endpoint|udt_rogue_endpoint|udt_watch_endpoint|"
    "udt_endpoint_moved|udt_port_capacity_pct"
)
# NetPath (WAN/Internet path) metric keys (migrate-076 CHECK), evaluated by
# netpath_alert_service. netpath_rtt / netpath_loss / netpath_hop_count are
# numeric with raise/resolve; netpath_path_change / netpath_unreachable are
# event-driven (threshold acts as an on/off toggle). Scope: `target` = probe
# name (empty = all probes).
_NETPATH_METRICS = (
    "netpath_rtt|netpath_loss|netpath_hop_count|"
    "netpath_path_change|netpath_unreachable"
)
# Monitoring-template metric keys (migrate-062 CHECK allows the tpl_ prefix):
# any series a template emits (tpl_<metric key>), evaluated per device by
# network_alert_service._eval_template against ALL matching instance series.
_TPL_METRICS = r"tpl_[a-z0-9_]{1,60}"
# NetFlow metric keys (migrate-143 CHECK), evaluated by netflow_alert_service.
# Scope = alert_rules.flow_scope (FlowFilter, canonical keys); parameters
# (window, band, hold/clear evaluations, flap suppression, per-metric options)
# = alert_rules.flow_params. One condition per rule (no compound conditions).
_NETFLOW_METRICS = nfa.METRIC_PATTERN
# Certificate-expiry and response-time keys (migrate-199), evaluated by
# service_metric_alert_service: days until a service check's certificate
# expires, a service check's average response time (ms) and days until an F5
# inventory certificate expires. One condition per rule.
_SERVICE_LEVEL_METRICS = "service_tls_days|service_response_ms|f5_cert_days"
# Subjects of combined rules saved through /alert-rules (server rules go
# through /host-alert-rules), see combined_rule_service.
_COMBINED_SUBJECTS = "device|service_check|apm_service|virtualization|appliance"
# ZenPlus appliance health (migrate-198 CHECK), evaluated by
# appliance_alert_service. Not tied to a device or server: one incident per
# rule + dimension (channel for delivery failures, sensor for sensor offline,
# database for db_down); `target` optionally narrows to one channel or sensor.
_APPLIANCE_METRICS = "|".join(apl.APPLIANCE_METRICS)
# Virtualisation keys (migrate-201), evaluated by virtualization_alert_service:
# an ESXi host disconnected (1/0), datastore used %, an active platform alarm
# (2 red, 1 yellow). One condition per rule.
_VIRT_METRICS = "vm_host_disconnected|vm_datastore_pct|vm_alarm"
# Monitoring gaps (migrate-202), evaluated by monitoring_gap_alert_service:
# minutes a device's SNMP polls have gone unanswered while it answers ping,
# minutes an agent has sent no host metrics while it heartbeats, and
# (migrate-220) minutes an authorized agent has stayed enrolling or one of its
# collectors has failed.
_GAP_METRICS = "|".join(sorted(gap.METRICS))
_CONDITION_METRICS = f"ping_status|rtt|packet_loss|jitter|service_status|{_NETWORK_METRICS}|{_APM_METRICS}|{_UDT_METRICS}|{_NETPATH_METRICS}|{_TPL_METRICS}|{_NETFLOW_METRICS}|{_SERVICE_LEVEL_METRICS}|{_APPLIANCE_METRICS}|{_VIRT_METRICS}|{_GAP_METRICS}"


class ConditionItem(BaseModel):
    metric: str = Field(..., pattern=f"^({_CONDITION_METRICS})$")
    operator: str = Field(..., pattern="^(>|<|>=|<=|==|!=)$")
    threshold: float = Field(..., allow_inf_nan=False)
    reset_threshold: Optional[float] = Field(None, allow_inf_nan=False)


class EscalationLevel(BaseModel):
    """One SLA escalation tier: if the alert is still active and unacknowledged
    ``after_minutes`` after triggering, page ``notify_channels``. An optional
    ``repeat_every_minutes`` re-pages this tier on that cadence until
    ack/resolve (capped by the rule's max_repeat; 0 = unlimited)."""
    after_minutes: int = Field(..., ge=1, le=10080)
    notify_channels: list[str] = Field(..., min_length=1, max_length=20)
    repeat_every_minutes: Optional[int] = Field(default=None, ge=1, le=1440)


async def _validated_policy(db: AsyncSession, policy_id) -> Optional[UUID]:
    """The rule's escalation policy id if it exists (422 otherwise)."""
    if policy_id is None:
        return None
    found = (await db.execute(text("SELECT 1 FROM escalation_policies WHERE id = :id"),
                              {"id": policy_id})).first()
    if not found:
        raise HTTPException(status_code=422, detail="Escalation policy not found")
    return policy_id


def _validated_escalation(levels: Optional[list[EscalationLevel]]) -> Optional[list[dict]]:
    """Normalise and sanity-check escalation tiers; None when empty.

    Tiers are stored sorted by deadline and must not share one — two tiers due
    at the same minute is one tier with more channels, and the sweeper's
    "highest due level wins" rule would silently swallow the lower one.
    """
    if not levels:
        return None
    if len(levels) > 5:
        raise HTTPException(status_code=422, detail="At most 5 escalation levels")
    out = sorted((lv.model_dump() for lv in levels), key=lambda lv: lv["after_minutes"])
    for lv in out:
        lv["notify_channels"] = _unique_channels(lv.get("notify_channels"))
    deadlines = [lv["after_minutes"] for lv in out]
    if len(set(deadlines)) != len(deadlines):
        raise HTTPException(status_code=422,
                            detail="Escalation levels must have distinct delays")
    return out


class AlertRuleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    enabled: bool = True

    metric: str = Field(..., pattern=f"^({_CONDITION_METRICS}|trap|syslog|combined)$")
    operator: str = Field(..., pattern="^(>|<|>=|<=|==|!=)$")
    threshold: float = Field(..., allow_inf_nan=False)

    # E2: optional trap-OID filter for metric='trap' rules (empty = any trap).
    trap_oid: Optional[str] = None

    # Per-interface scope for network metrics (if_*): interface name/descr/alias
    # substring or exact if_index. Empty = all monitored interfaces on the device.
    target: Optional[str] = None

    # E1: optional compound conditions. When non-empty these are the source of
    # truth (combined by condition_logic); the flat metric/operator/threshold
    # above are kept in sync with conditions[0] for backward compatibility.
    conditions: Optional[list[ConditionItem]] = None
    condition_logic: str = Field(default="AND", pattern="^(AND|OR)$")
    # Combined rules (migrate-211/212, rule_conditions): the conditions as a
    # tree and what the rule watches. Server rules use /host-alert-rules.
    condition_tree: Optional[dict] = None
    subject_type: Optional[str] = Field(default=None, pattern=f"^({_COMBINED_SUBJECTS})$")

    trigger_on: str = Field(default="any", pattern="^(any|down|up|degraded)$")
    recovery_alert: bool = False

    device_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    service_check_id: Optional[UUID] = None
    service_check_group_id: Optional[UUID] = None
    device_type: Optional[str] = None
    location: Optional[str] = None
    scope_tag: Optional[str] = Field(default=None, max_length=120)
    # Device Templates phase 3 (migrate-193): devices on this template or one
    # customised from it (SNMP/template metric rules), and for interface
    # metrics only interfaces with this role.
    profile_id: Optional[UUID] = None
    interface_scope: Optional[InterfaceScope] = None
    if_role: Optional[str] = Field(default=None, pattern="^(uplink|access|wan|server|tunnel|vlan|loopback|management)$")

    severity: str = Field(default="warning", pattern="^(info|warning|critical)$")
    notify_channels: list[str] = Field(default_factory=list)
    cooldown: int = Field(default=300, ge=0)
    min_duration: int = Field(default=0, ge=0)
    # Metric (SNMP) rules: seconds the cleared condition must hold before an
    # open incident resolves. None = the evaluator default (300 s); 0 = at once.
    clear_duration: Optional[int] = Field(default=None, ge=0, le=86400)
    max_repeat: int = Field(default=0, ge=0)
    # Device status rules: notify at once even while the device is flapping
    # (by default a flapping device's triggers wait for its status to settle).
    notify_while_flapping: bool = False

    # SLA escalation tiers (see EscalationLevel). None/empty = no escalation.
    escalation_levels: Optional[list[EscalationLevel]] = None
    # Incident priority (None = derived from severity: critical -> P2,
    # warning -> P3, info -> P4) and the escalation policy that routes this
    # rule's incidents (None = the priority's default policy, else the legacy
    # escalation_levels above).
    priority: Optional[str] = Field(default=None, pattern="^P[1-4]$")
    escalation_policy_id: Optional[UUID] = None

    # NetFlow rules only (metric netflow_*): FlowFilter scope and parameters.
    flow_scope: Optional[dict] = None
    flow_params: Optional[dict] = None

    schedule_start: Optional[str] = None  # HH:MM
    schedule_end: Optional[str] = None    # HH:MM
    schedule_days: Optional[list[int]] = None  # 1-7 (Mon-Sun)

    # Message templates
    email_subject: Optional[str] = None
    email_body: Optional[str] = None
    sms_template: Optional[str] = None
    recovery_email_subject: Optional[str] = None
    recovery_email_body: Optional[str] = None
    recovery_sms_template: Optional[str] = None


class AlertRuleUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    enabled: Optional[bool] = None

    metric: Optional[str] = Field(None, pattern=f"^({_CONDITION_METRICS}|trap|syslog|combined)$")
    operator: Optional[str] = Field(None, pattern="^(>|<|>=|<=|==|!=|eq|neq|gt|lt|gte|lte)$")
    threshold: Optional[float] = Field(None, allow_inf_nan=False)
    trap_oid: Optional[str] = None
    target: Optional[str] = None

    conditions: Optional[list[ConditionItem]] = None
    condition_logic: Optional[str] = Field(None, pattern="^(AND|OR)$")
    condition_tree: Optional[dict] = None
    subject_type: Optional[str] = Field(None, pattern=f"^({_COMBINED_SUBJECTS})$")

    trigger_on: Optional[str] = Field(None, pattern="^(any|down|up|degraded)$")
    recovery_alert: Optional[bool] = None

    device_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    service_check_id: Optional[UUID] = None
    service_check_group_id: Optional[UUID] = None
    device_type: Optional[str] = None
    location: Optional[str] = None
    scope_tag: Optional[str] = Field(default=None, max_length=120)
    profile_id: Optional[UUID] = None
    interface_scope: Optional[InterfaceScope] = None
    if_role: Optional[str] = Field(default=None, pattern="^(uplink|access|wan|server|tunnel|vlan|loopback|management)$")

    severity: Optional[str] = Field(None, pattern="^(info|warning|critical)$")
    notify_channels: Optional[list[str]] = None
    cooldown: Optional[int] = Field(None, ge=0)
    min_duration: Optional[int] = Field(None, ge=0)
    # Explicit null resets to the evaluator default.
    clear_duration: Optional[int] = Field(None, ge=0, le=86400)
    max_repeat: Optional[int] = Field(None, ge=0)
    notify_while_flapping: Optional[bool] = None

    escalation_levels: Optional[list[EscalationLevel]] = None
    # Explicit null: priority derived from severity / no rule policy.
    priority: Optional[str] = Field(default=None, pattern="^P[1-4]$")
    escalation_policy_id: Optional[UUID] = None

    flow_scope: Optional[dict] = None
    flow_params: Optional[dict] = None

    schedule_start: Optional[str] = None
    schedule_end: Optional[str] = None
    schedule_days: Optional[list[int]] = None

    # Message templates
    email_subject: Optional[str] = None
    email_body: Optional[str] = None
    sms_template: Optional[str] = None
    recovery_email_subject: Optional[str] = None
    recovery_email_body: Optional[str] = None
    recovery_sms_template: Optional[str] = None


# The six message templates, in the order the editor shows them.
_TEMPLATE_FIELDS = (
    "email_subject", "email_body", "sms_template",
    "recovery_email_subject", "recovery_email_body", "recovery_sms_template",
)


class AlertRuleDraft(BaseModel):
    """A rule still being composed — enough of one to render its notifications.

    Everything is optional and unknown keys are ignored, so the wizard can post
    its whole in-progress payload (scope ids, channels, schedule) and get back
    the mail those settings would produce without saving anything.
    """
    model_config = ConfigDict(extra="ignore")

    name: Optional[str] = None
    severity: str = "warning"
    metric: Optional[str] = "ping_status"
    operator: Optional[str] = None
    threshold: Optional[float] = None
    conditions: Optional[list] = None
    condition_logic: Optional[str] = "AND"
    trigger_on: Optional[str] = None
    recovery_alert: bool = False
    device_type: Optional[str] = None
    location: Optional[str] = None
    scope_tag: Optional[str] = None
    group_id: Optional[str] = None
    service_check_id: Optional[str] = None
    service_check_group_id: Optional[str] = None
    target: Optional[str] = None
    trap_oid: Optional[str] = None
    flow_scope: Optional[dict] = None
    flow_params: Optional[dict] = None
    email_subject: Optional[str] = None
    email_body: Optional[str] = None
    sms_template: Optional[str] = None
    recovery_email_subject: Optional[str] = None
    recovery_email_body: Optional[str] = None
    recovery_sms_template: Optional[str] = None


class AlertRulePreview(BaseModel):
    """Unsaved template edits to render the preview with (all optional)."""
    email_subject: Optional[str] = None
    email_body: Optional[str] = None
    sms_template: Optional[str] = None
    recovery_email_subject: Optional[str] = None
    recovery_email_body: Optional[str] = None
    recovery_sms_template: Optional[str] = None


class AlertRuleSimulation(AlertRulePreview):
    """Send the selected preview, including unsaved wording, without saving it."""
    is_recovery: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Columns to SELECT in list / get queries
_RULE_COLUMNS = (
    "id, name, description, enabled, metric, operator, threshold, duration, "
    "device_id, group_id, service_check_id, service_check_group_id, "
    "severity, notify_channels, cooldown, "
    "device_type, location, scope_tag, trigger_on, recovery_alert, "
    "min_duration, clear_duration, max_repeat, notify_while_flapping, escalation_levels, "
    "priority, escalation_policy_id, "
    "schedule_start, schedule_end, schedule_days, "
    "email_subject, email_body, sms_template, "
    "recovery_email_subject, recovery_email_body, recovery_sms_template, "
    "conditions, condition_logic, condition_tree, subject_type, trap_oid, target, flow_scope, flow_params, "
    "server_id, created_at, updated_at, created_by, "
    "profile_id, pack_key, pack_accepted, if_role, interface_scope"
)


def _row_to_dict(row) -> dict:
    schedule_start = row.schedule_start
    schedule_end = row.schedule_end
    if schedule_start is not None and not isinstance(schedule_start, str):
        schedule_start = schedule_start.strftime("%H:%M")
    if schedule_end is not None and not isinstance(schedule_end, str):
        schedule_end = schedule_end.strftime("%H:%M")

    return {
        "id": str(row.id),
        "name": row.name,
        "description": row.description,
        "enabled": row.enabled,
        "metric": row.metric,
        "operator": row.operator,
        "threshold": float(row.threshold) if row.threshold is not None else None,
        "duration": row.duration,
        "device_id": str(row.device_id) if row.device_id else None,
        "group_id": str(row.group_id) if row.group_id else None,
        "service_check_id": str(row.service_check_id) if row.service_check_id else None,
        "service_check_group_id": str(row.service_check_group_id) if row.service_check_group_id else None,
        "severity": row.severity,
        "notify_channels": row.notify_channels if row.notify_channels else [],
        "cooldown": row.cooldown,
        "device_type": row.device_type,
        "location": row.location,
        "scope_tag": row.scope_tag,
        "trigger_on": row.trigger_on,
        "recovery_alert": row.recovery_alert,
        "min_duration": row.min_duration,
        "clear_duration": getattr(row, "clear_duration", None),
        "max_repeat": row.max_repeat,
        "notify_while_flapping": bool(getattr(row, "notify_while_flapping", False)),
        "escalation_levels": getattr(row, "escalation_levels", None) or [],
        "priority": getattr(row, "priority", None),
        "effective_priority": prio.priority_for(getattr(row, "priority", None), row.severity),
        "escalation_policy_id": (str(row.escalation_policy_id)
                                 if getattr(row, "escalation_policy_id", None) else None),
        "schedule_start": schedule_start,
        "schedule_end": schedule_end,
        "schedule_days": row.schedule_days if row.schedule_days else [],
        "email_subject": row.email_subject,
        "email_body": row.email_body,
        "sms_template": row.sms_template,
        "recovery_email_subject": row.recovery_email_subject,
        "recovery_email_body": row.recovery_email_body,
        "recovery_sms_template": row.recovery_sms_template,
        "conditions": getattr(row, "conditions", None) or None,
        "condition_logic": getattr(row, "condition_logic", None) or "AND",
        # Combined server rules (migrate-211): the conditions as a tree.
        "condition_tree": rc.parse(getattr(row, "condition_tree", None)),
        "subject_type": getattr(row, "subject_type", None),
        "profile_id": str(row.profile_id) if getattr(row, "profile_id", None) else None,
        "pack_key": getattr(row, "pack_key", None),
        "pack_accepted": getattr(row, "pack_accepted", None),
        "interface_scope": getattr(row, "interface_scope", None),
        "if_role": getattr(row, "if_role", None),
        "trap_oid": getattr(row, "trap_oid", None),
        "target": getattr(row, "target", None),
        "flow_scope": getattr(row, "flow_scope", None),
        "flow_params": getattr(row, "flow_params", None),
        # Server (host_*) rules: the one server they watch, None = every server.
        "server_id": str(row.server_id) if getattr(row, "server_id", None) else None,
        "family": rs.family({"metric": row.metric,
                             "service_check_id": row.service_check_id,
                             "service_check_group_id": row.service_check_group_id}),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "created_by": str(row.created_by) if row.created_by else None,
    }


def _clock(value) -> Optional[time]:
    """A schedule time as the column stores it. asyncpg binds a time, not text,
    so passing the editor's "08:00" string straight through failed every save
    that set a schedule."""
    if value in (None, ""):
        return None
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        raise HTTPException(status_code=422, detail="Schedule times are HH:MM (00:00-23:59)")


_TEMPLATE_FIELD_LABELS = {
    "email_subject": "email subject", "email_body": "email body", "sms_template": "SMS",
    "recovery_email_subject": "recovery email subject", "recovery_email_body": "recovery email body",
    "recovery_sms_template": "recovery SMS",
}


def _family_placeholders(rule: dict) -> set[str]:
    """Placeholders a NetFlow, appliance or APM event rule's own sender adds
    to the device wording (the ones its preview shows)."""
    out: set[str] = set()
    for build in (lambda: nfa.preview_phrasing(rule, is_recovery=False),
                  lambda: apl.preview_variables(rule, is_recovery=False),
                  # The event's own facts are variables too (failed step, error, burn rates).
                  lambda: (aer.phrasing(rule.get("metric"), "sample", {
                      "failed_step": "", "error": "", "service": "", "tier": "", "long_burn": 0,
                      "short_burn": 0, "factor": 0}, recovery=False)
                           if rule.get("metric") in aer.EVENT_METRICS else None)):
        try:
            out.update((build() or {}).keys())
        except Exception:
            continue
    return out


async def _custom_field_keys(db: AsyncSession) -> set[str] | None:
    """Defined device custom field keys ({custom.<key>}); None when unknown."""
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT key FROM custom_field_defs WHERE 'device' = ANY(asset_kinds)"))).scalars().all()
        return {str(k) for k in rows}
    except Exception:
        return None


async def _validate_template_placeholders(db: AsyncSession, templates: dict, rule: dict) -> None:
    """422 when a submitted template uses a {placeholder} that no sender of
    this rule fills (it would be sent verbatim). Lists the unknown names and
    every valid one for the rule's template kind."""
    present = {k: v for k, v in templates.items()
               if isinstance(v, str) and v.strip() and not ap.is_default_template(v)}
    # Server-agent rules always send the built-in wording (templates_editable).
    if not present or str(rule.get("metric") or "").startswith("host_"):
        return
    kind = ap.template_kind(rule)
    extra = _family_placeholders(rule)
    custom_keys = await _custom_field_keys(db)
    problems = {}
    for name in _TEMPLATE_FIELDS:
        if name in present:
            unknown = ap.unknown_placeholders(present[name], kind, extra=extra, custom_keys=custom_keys)
            if unknown:
                problems[name] = unknown
    if not problems:
        return
    names = list(dict.fromkeys(n for field in _TEMPLATE_FIELDS for n in problems.get(field, [])))
    valid = sorted(ap.template_variables(kind) | extra)
    if kind == "device" and custom_keys:
        valid += sorted(f"{ap.CUSTOM_PLACEHOLDER_PREFIX}{k}" for k in custom_keys)
    where = ", ".join(_TEMPLATE_FIELD_LABELS.get(f, f) for f in _TEMPLATE_FIELDS if f in problems)
    braces = ", ".join("{" + n + "}" for n in names)
    raise HTTPException(status_code=422, detail={
        "code": "unknown_template_placeholder",
        "message": (f"Unknown placeholder{'s' if len(names) > 1 else ''} {braces} in the {where}: "
                    f"nothing fills {'them' if len(names) > 1 else 'it'}, so it would be sent as "
                    f"typed. Valid placeholders for this rule: "
                    + ", ".join("{" + v + "}" for v in valid) + "."),
        "unknown": names,
        "fields": problems,
        "valid": valid,
        "template_kind": kind,
    })


def _normalized_templates(submitted: dict, kind: str) -> dict:
    """Submitted template fields, with "same as the default" reduced to NULL."""
    defaults = ap.default_templates(kind)
    return {
        name: ap.normalize_stored_template(submitted.get(name), defaults.get(name))
        for name in _TEMPLATE_FIELDS
    }


def _with_templates(rule: dict) -> dict:
    """Attach the message text this rule actually sends.

    The six template columns are NULL on almost every rule — that is how a rule
    tracks the built-in wording instead of freezing a copy of it. But a NULL is
    not something an editor can show, so the rule carries its resolved text
    alongside: ``template_kind`` names the default set, ``effective_templates``
    is what will be sent per field, and ``default_templates`` is what "reset to
    default" restores. The stored columns stay exactly as they are, so the
    editor can still tell customised from default.
    """
    kind = ap.template_kind(rule)
    rule["template_kind"] = kind
    rule["default_templates"] = ap.default_templates(kind)
    rule["effective_templates"] = ap.effective_templates(rule, kind)
    rule["templates_editable"] = not str(rule.get("metric") or "").startswith("host_")
    # The {placeholders} a save accepts for this kind (see _validate_template_placeholders).
    rule["template_variables"] = sorted(ap.template_variables(kind))
    return rule


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/template-defaults")
async def get_template_defaults(user: User = Depends(get_current_user)):
    """The built-in message templates, per rule kind.

    A rule being created has no id to preview against, and the wizard switches
    kind as the user picks a source — so it reads the whole map once and shows
    the set matching the current source. Keeping the text here rather than in
    the client is what stops the editor advertising device wording on a
    service-check rule.
    """
    kinds = ("device", "service", "trap", "syslog")
    out: dict = {kind: ap.default_templates(kind) for kind in kinds}
    # The {placeholders} a save accepts per kind (_validate_template_placeholders), and
    # the extra ones a family's own sender adds (APM events, appliance, NetFlow), so the
    # editor never offers a placeholder that a save would refuse.
    out["variables"] = {kind: sorted(ap.template_variables(kind)) for kind in kinds}
    extras = {}
    for metric in (*sorted(aer.EVENT_METRICS), *apl.APPLIANCE_METRICS, *nfa.METRICS):
        names = sorted(_family_placeholders({"metric": metric, "operator": ">", "threshold": 1}))
        if names:
            extras[metric] = names
    out["extras"] = extras
    return out


# ---------------------------------------------------------------------------
# Per-asset exclusions (migrate-187, docs/alert-rule-exclusions.md)
# ---------------------------------------------------------------------------

class ExclusionBody(BaseModel):
    """Turn a shared rule off for one device or server only."""
    asset_kind: str = Field(..., pattern="^(device|server)$")
    asset_id: UUID
    reason: Optional[str] = Field(default=None, max_length=rx.REASON_MAX)


def _exclusion_http(exc: "rx.ExclusionError") -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.detail)


@router.get("/for-asset")
async def rules_for_asset(
    asset_kind: str = Query(..., pattern="^(device|server)$"),
    asset_id: UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The alert rules that apply to one device or server: shared rules (with
    whether they are disabled for this asset, by whom and when) and the
    asset's own rules. ``active`` is the rule's effect on this asset."""
    asset = await rx.asset_row(db, asset_kind, asset_id)
    if asset is None or not scoping.entity_visible(asset.get("tags"), await scoping.visible_tags(db, user)):
        raise HTTPException(status_code=404, detail=f"{asset_kind.capitalize()} not found")
    return {"asset": {"kind": asset_kind, "id": str(asset["id"]), "name": asset.get("name")},
            "items": await rx.rules_for_asset(db, asset_kind, asset)}


# ── Overrides and effective thresholds (migrate-193) ───────────────────────

@router.get("/effective")
async def effective_thresholds_for_asset(
    asset_kind: str = Query(..., pattern="^(device|server)$"),
    asset_id: UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Every rule covering one device or server with the values in force for it and
    their source: the rule, an override (which row), an exclusion or the rule being off."""
    from app.services import effective_thresholds as eff
    asset = await rx.asset_row(db, asset_kind, asset_id)
    if asset is None or not scoping.entity_visible(asset.get("tags"), await scoping.visible_tags(db, user)):
        raise HTTPException(status_code=404, detail=f"{asset_kind.capitalize()} not found")
    return {"asset": {"kind": asset_kind, "id": str(asset["id"]), "name": asset.get("name")},
            "items": await eff.for_asset(db, asset_kind, asset)}


class OverrideBody(BaseModel):
    device_id: Optional[UUID] = None
    server_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    instance_pattern: Optional[str] = Field(default=None, max_length=200)
    metric: Optional[str] = Field(default=None, max_length=80)
    threshold: Optional[float] = Field(default=None, allow_inf_nan=False)
    reset_threshold: Optional[float] = Field(default=None, allow_inf_nan=False)
    min_duration: Optional[int] = Field(default=None, ge=0, le=86400)
    clear_duration: Optional[int] = Field(default=None, ge=0, le=86400)
    priority: Optional[str] = Field(default=None, pattern="^P[1-4]$")
    reason: str = Field(..., min_length=1, max_length=500)
    expires_at: Optional[datetime] = None
    position: Optional[int] = Field(default=None, ge=0, le=100000)


class OverrideOrder(BaseModel):
    ids: list[UUID] = Field(..., max_length=500)


def _overridable(rule: dict) -> None:
    from app.services.host_alert_service import THRESHOLD_METRICS
    from app.services.network_alert_service import NETWORK_METRICS
    conds = _json_value(rule.get("conditions")) or [{"metric": rule.get("metric")}]
    metrics = {c.get("metric") for c in conds}
    if metrics == {"uptime_reset"}:
        raise HTTPException(status_code=422, detail="A restart rule has no threshold to override")
    if all(m in NETWORK_METRICS or str(m or "").startswith("tpl_") for m in metrics):
        return
    if metrics <= set(THRESHOLD_METRICS):
        return
    raise HTTPException(status_code=422, detail="Overrides apply to SNMP, template and server metric rules")


async def _override_rule(db: AsyncSession, user: User, rule_id: UUID) -> dict:
    rule = await rs.rule_row(db, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    await rs.guard_rule_change(db, user, rule)
    _overridable(rule)
    return rule


async def _check_override_target(db: AsyncSession, user: User, rule: dict, fields: dict) -> None:
    """The target exists, fits the rule's kind and is visible; a group row needs an unscoped user."""
    from app.services.host_alert_service import THRESHOLD_METRICS
    server_rule = rule.get("metric") in THRESHOLD_METRICS
    scope = await scoping.visible_tags(db, user)
    if fields.get("group_id"):
        if scope is not None:
            raise HTTPException(status_code=403, detail="A group override needs a user without a tag scope")
        if not (await db.execute(text("SELECT 1 FROM device_groups WHERE id = CAST(:id AS uuid)"),
                                 {"id": fields["group_id"]})).first():
            raise HTTPException(status_code=422, detail="The group does not exist")
        return
    kind = "device" if fields.get("device_id") else "server"
    if (kind == "server") != server_rule:
        raise HTTPException(status_code=422, detail=f"This rule evaluates {'servers' if server_rule else 'devices'}")
    asset = await rx.asset_row(db, kind, fields[f"{kind}_id"])
    if asset is None or not scoping.entity_visible(asset.get("tags"), scope):
        raise HTTPException(status_code=404, detail=f"{kind.capitalize()} not found")


@router.get("/{rule_id}/overrides")
async def list_rule_overrides(rule_id: UUID, db: AsyncSession = Depends(get_db),
                              user: User = Depends(get_current_user)):
    from app.services import alert_rule_overrides as ovr
    rule = await rs.rule_row(db, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    scope = await scoping.visible_tags(db, user)
    items, hidden = [], 0
    for it, tags in await ovr.list_for_rule(db, rule_id):
        if it["group_id"] is None and not scoping.entity_visible(tags, scope):
            hidden += 1
            continue
        items.append(it)
    return {"items": items, "hidden": hidden}


async def _save_override(db: AsyncSession, user: User, rule_id: UUID, data: OverrideBody,
                         override_id: Optional[UUID] = None) -> dict:
    from app.services import alert_rule_overrides as ovr
    rule = await _override_rule(db, user, rule_id)
    try:
        fields = ovr.validate(data.model_dump(), rule)
    except ovr.OverrideError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await _check_override_target(db, user, rule, fields)
    params = {**fields, "rule_id": str(rule_id), "uid": user.id, "uname": getattr(user, "username", None)}
    if override_id is None:
        row = (await db.execute(text("""
            INSERT INTO alert_rule_overrides (rule_id, position, device_id, server_id, group_id, instance_pattern,
                   metric, threshold, reset_threshold, min_duration, clear_duration, priority, reason, expires_at,
                   created_by, created_by_name)
            VALUES (CAST(:rule_id AS uuid), :position, CAST(:device_id AS uuid), CAST(:server_id AS uuid),
                    CAST(:group_id AS uuid), :instance_pattern, :metric, :threshold, :reset_threshold,
                    :min_duration, :clear_duration, :priority, :reason, :expires_at,
                    (SELECT id FROM users WHERE id = :uid), :uname)
            RETURNING id::text
        """), params)).first()
        oid, action = row[0], "alert_rule.override_create"
    else:
        before = (await db.execute(text("SELECT 1 FROM alert_rule_overrides WHERE id = :id AND rule_id = :rid"),
                                   {"id": override_id, "rid": rule_id})).first()
        if not before:
            raise HTTPException(status_code=404, detail="Override not found")
        await db.execute(text("""
            UPDATE alert_rule_overrides SET position = :position, device_id = CAST(:device_id AS uuid),
                   server_id = CAST(:server_id AS uuid), group_id = CAST(:group_id AS uuid),
                   instance_pattern = :instance_pattern, metric = :metric, threshold = :threshold,
                   reset_threshold = :reset_threshold, min_duration = :min_duration,
                   clear_duration = :clear_duration, priority = :priority, reason = :reason,
                   expires_at = :expires_at, updated_at = now()
             WHERE id = :id
        """), {**params, "id": override_id})
        oid, action = str(override_id), "alert_rule.override_update"
    await write_audit_log(db, actor=user, action=action, resource_type="alert_rule", resource_id=str(rule_id),
                          metadata={"name": rule.get("name"), "override_id": oid,
                                    **{k: (v.isoformat() if isinstance(v, datetime) else v)
                                       for k, v in fields.items()}})
    await db.commit()
    rows = await ovr.list_for_rule(db, rule_id)
    return next(it for it, _ in rows if it["id"] == oid)


@router.post("/{rule_id}/overrides", status_code=201)
async def create_rule_override(rule_id: UUID, data: OverrideBody, db: AsyncSession = Depends(get_db),
                               user: User = Depends(require_rule_manager)):
    return await _save_override(db, user, rule_id, data)


@router.put("/{rule_id}/overrides/{override_id}")
async def update_rule_override(rule_id: UUID, override_id: UUID, data: OverrideBody,
                               db: AsyncSession = Depends(get_db), user: User = Depends(require_rule_manager)):
    return await _save_override(db, user, rule_id, data, override_id)


@router.delete("/{rule_id}/overrides/{override_id}", status_code=204)
async def delete_rule_override(rule_id: UUID, override_id: UUID, db: AsyncSession = Depends(get_db),
                               user: User = Depends(require_rule_manager)):
    rule = await _override_rule(db, user, rule_id)
    row = (await db.execute(text(
        "SELECT device_id::text, server_id::text, group_id::text FROM alert_rule_overrides "
        "WHERE id = :id AND rule_id = :rid"), {"id": override_id, "rid": rule_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Override not found")
    await _check_override_target(db, user, rule, dict(row))
    await db.execute(text("DELETE FROM alert_rule_overrides WHERE id = :id"), {"id": override_id})
    await write_audit_log(db, actor=user, action="alert_rule.override_delete", resource_type="alert_rule",
                          resource_id=str(rule_id), metadata={"name": rule.get("name"), "override_id": str(override_id)})
    await db.commit()


@router.post("/{rule_id}/overrides/reorder")
async def reorder_rule_overrides(rule_id: UUID, data: OverrideOrder, db: AsyncSession = Depends(get_db),
                                 user: User = Depends(require_rule_manager)):
    """Positions follow the given order (device/server rows are still tried before group rows)."""
    from app.services import alert_rule_overrides as ovr
    rule = await _override_rule(db, user, rule_id)
    if await scoping.visible_tags(db, user) is not None:
        raise HTTPException(status_code=403, detail="Reordering overrides needs a user without a tag scope")
    existing = {r[0] for r in (await db.execute(text(
        "SELECT id::text FROM alert_rule_overrides WHERE rule_id = :rid FOR UPDATE"), {"rid": rule_id})).all()}
    ids = [str(i) for i in data.ids]
    if set(ids) != existing or len(ids) != len(existing):
        raise HTTPException(status_code=409, detail="The overrides changed; reload and try again")
    for n, oid in enumerate(ids):
        await db.execute(text("UPDATE alert_rule_overrides SET position = :p, updated_at = now() WHERE id = :id"),
                         {"p": (n + 1) * 10, "id": oid})
    await write_audit_log(db, actor=user, action="alert_rule.override_reorder", resource_type="alert_rule",
                          resource_id=str(rule_id), metadata={"name": rule.get("name"), "order": ids})
    await db.commit()
    return {"items": [it for it, _ in await ovr.list_for_rule(db, rule_id)]}


@router.get("/{rule_id}/exclusions")
async def list_rule_exclusions(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The devices and servers this rule is disabled for (those the caller can
    see; ``hidden`` counts the others)."""
    rule = await rs.rule_row(db, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    out = await rx.for_rule(db, rule_id, await scoping.visible_tags(db, user))
    return {"rule_id": str(rule_id), "kinds": sorted(rx.kinds_for_rule(rule)), **out}


@router.post("/{rule_id}/exclusions")
async def create_rule_exclusion(
    rule_id: UUID,
    body: ExclusionBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    """Disable a shared rule for one device or server. The rule keeps running
    for every other asset; its open incidents on this one are resolved."""
    rule = await rs.rule_row(db, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    try:
        out = await rx.exclude(db, user, rule, body.asset_kind, body.asset_id, body.reason)
    except rx.ExclusionError as exc:
        raise _exclusion_http(exc)
    await db.commit()
    return out


@router.delete("/{rule_id}/exclusions/{asset_kind}/{asset_id}")
async def delete_rule_exclusion(
    rule_id: UUID,
    asset_kind: str,
    asset_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    """Re-enable a shared rule for one device or server."""
    rule = await rs.rule_row(db, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    try:
        removed = await rx.include(db, user, rule, asset_kind, asset_id)
    except rx.ExclusionError as exc:
        raise _exclusion_http(exc)
    await db.commit()
    return {"removed": removed}


# ---------------------------------------------------------------------------
# NetFlow rule family (CR-07)
# ---------------------------------------------------------------------------

@router.get("/netflow/catalog")
async def netflow_rule_catalog(user: User = Depends(get_current_user)):
    """What the wizard offers for NetFlow rules: metrics with their units,
    operators, defaults and which FlowFilter keys each may be scoped by, plus
    the application and IP-group names a scope may name."""
    from app.services import netflow_classify, netflow_groups

    applications: list[str] = []
    groups: list[str] = []
    try:
        await netflow_classify.load_rules()
        await netflow_groups.load_groups()
        applications = sorted(netflow_classify.known_applications())
        groups = sorted(netflow_groups.group_names())
    except Exception:  # names are suggestions; the server still validates
        pass
    return {
        "applications": applications,
        "groups": groups,
        "metrics": [
            {"metric": key, **info, "scope_keys": sorted(nfa._SCOPE_KEYS_BY_METRIC[key])}
            for key, info in nfa.METRIC_INFO.items()
        ],
        "finding_severities": list(nfa.FINDING_SEVERITIES),
        "finding_confidences": list(nfa.FINDING_CONFIDENCES),
        "eval_interval_s": nfa.EVAL_INTERVAL_S,
    }


class NetflowRuleDraft(BaseModel):
    """A NetFlow rule condition to test against live flow data."""
    model_config = ConfigDict(extra="ignore")

    metric: str = Field(..., pattern=f"^({nfa.METRIC_PATTERN})$")
    operator: str = Field(">", pattern="^(>|<|>=|<=|==|!=|eq|neq|gt|lt|gte|lte)$")
    threshold: float = Field(0, allow_inf_nan=False)
    flow_scope: Optional[dict] = None
    flow_params: Optional[dict] = None


async def _netflow_visibility(db: AsyncSession, user: User):
    from app.api.v1.netflow.access import VIEW_PERMISSION, visibility_for_user

    vis = await visibility_for_user(db, user)
    if not vis.can(VIEW_PERMISSION):
        raise HTTPException(status_code=403, detail="Viewing NetFlow data needs the netflow.view permission")
    return vis


class InterfacePreviewBody(BaseModel):
    """A rule draft's interface scope fields, for the match count before saving."""
    model_config = ConfigDict(extra="ignore")
    metrics: list[str] = Field(default_factory=list, max_length=20)
    rule_id: Optional[UUID] = None
    device_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    device_type: Optional[str] = Field(default=None, max_length=100)
    location: Optional[str] = Field(default=None, max_length=255)
    scope_tag: Optional[str] = Field(default=None, max_length=100)
    profile_id: Optional[UUID] = None
    if_role: Optional[str] = Field(default=None, pattern="^(uplink|access|wan|server|tunnel|vlan|loopback|management)$")
    target: Optional[str] = Field(default=None, max_length=255)
    interface_scope: Optional[InterfaceScope] = None


@router.post("/interface-preview")
async def interface_rule_preview(
    draft: InterfacePreviewBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """How many interfaces on how many devices an interface rule draft matches,
    their discovered port modes, and which matched devices have monitoring gaps
    (docs/interface-alert-targets.md). Read only; limited to the caller's
    visibility scope."""
    from app.services.interface_rule_preview import preview
    body = draft.model_dump(mode="json")
    body["interface_scope"] = draft.interface_scope.stored() if draft.interface_scope else None
    return await preview(db, body, visible=await scoping.visible_tags(db, user),
                         rule_id=str(draft.rule_id) if draft.rule_id else None)


@router.post("/netflow/evaluate")
async def evaluate_netflow_rule_draft(
    draft: NetflowRuleDraft,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Dry-run a NetFlow condition against live flow data -- the readings the
    evaluator would see now, restricted to the caller's flow visibility.
    Nothing is stored and no alert is raised."""
    vis = await _netflow_visibility(db, user)
    op, thr, scope, params = await _netflow_definition(
        draft.metric, draft.operator, draft.threshold, draft.flow_scope, draft.flow_params)
    for key in ("exporter",):
        if scope.get(key) and not vis.allows(scope[key]):
            raise HTTPException(status_code=404, detail="Exporter not found")
    iface = scope.get("iface") or ""
    if "@" in iface and not vis.allows(iface.split("@", 1)[1]):
        raise HTTPException(status_code=404, detail="Exporter not found")
    rule = nfa.rule_from_row({"id": "draft", "name": "Draft", "metric": draft.metric, "operator": op,
                              "threshold": thr, "flow_scope": scope, "flow_params": params})
    ev = await nfa.evaluate(rule, vis=vis, db=db)
    return nfa.evaluation_payload(rule, ev)


@router.get("")
async def list_alert_rules(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    result = await db.execute(
        text(f"SELECT {_RULE_COLUMNS} FROM alert_rules ORDER BY created_at DESC")
    )
    rows = result.fetchall()
    excluded = await rx.counts(db)
    fired = await _last_triggered(db)
    return {"data": [{**_with_templates(_row_to_dict(r)), "exclusion_count": excluded.get(str(r.id), 0),
                      "last_triggered_at": fired.get(str(r.id))}
                     for r in rows]}


async def _last_triggered(db: AsyncSession) -> dict[str, str]:
    """{rule id: ISO time of its newest alert} for the rule list's "Last fired".

    One index probe per rule (idx_alerts_rule_any, then the newest row of that
    rule) rather than a scan of the whole alerts table. Rules that never fired
    are absent. A failure leaves the column empty instead of failing the list."""
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT r.id::text, (SELECT max(a.triggered_at) FROM alerts a WHERE a.rule_id = r.id) "
                "FROM alert_rules r"))).all()
    except Exception:
        return {}
    return {str(rid): at.isoformat() for rid, at in rows if at is not None}


@router.post("", status_code=201)
async def create_alert_rule(
    data: AlertRuleCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    now = datetime.now(timezone.utc)
    await rs.guard_rule_change(db, user, data.model_dump())

    # E1: when compound conditions are supplied, they are authoritative and the
    # flat metric/operator/threshold columns mirror conditions[0] (those columns
    # are NOT NULL and keep older clients / the legacy engine path working).
    conditions = [c.model_dump() for c in data.conditions] if data.conditions else None
    metric, operator, threshold = data.metric, data.operator, data.threshold
    if conditions:
        metric = conditions[0]["metric"]
        operator = conditions[0]["operator"]
        threshold = conditions[0]["threshold"]

    scope = data.interface_scope.stored() if data.interface_scope else None
    _validate_interface_selectors(scope, metric, conditions, data.condition_tree)
    tree = None
    if data.condition_tree is not None or metric == rc.COMBINED_METRIC:
        if data.condition_tree is None:
            raise HTTPException(status_code=422, detail="A combined rule needs its conditions (condition_tree)")
        tree = _combined_or_422(data.condition_tree, data.subject_type, data.model_dump())
        m = rc.mirror(tree, data.subject_type)
        metric, operator, threshold, conditions = m["metric"], m["operator"], m["threshold"], None
        data.condition_logic = m["condition_logic"]
    else:
        _validate_network_contract(metric, conditions)
        _validate_service_metric({**data.model_dump(), "metric": metric, "operator": operator,
                                  "threshold": threshold, "conditions": conditions})
        await _validate_virtualization_metric(db, {**data.model_dump(), "metric": metric, "operator": operator,
                                                   "threshold": threshold, "conditions": conditions})
        _validate_monitoring_gap({**data.model_dump(), "metric": metric, "operator": operator,
                                  "threshold": threshold, "conditions": conditions})
        await _validate_template_scope(db, metric, conditions, data.profile_id, data.if_role)
        await _validate_template_states(db, conditions or [dict(metric=metric, operator=operator, threshold=threshold)])
        if metric == 'syslog':
            _merge_condition_update({'metric': metric, 'threshold': threshold}, {})
        _validate_apm_event({**data.model_dump(), 'metric': metric, 'operator': operator,
                             'threshold': threshold, 'conditions': conditions})
        await _validate_apm_event_target(db, {**data.model_dump(), 'metric': metric})
    await _validate_template_placeholders(
        db, {f: getattr(data, f, None) for f in _TEMPLATE_FIELDS},
        {**data.model_dump(), "metric": metric, "operator": operator, "threshold": threshold,
         "conditions": conditions})

    flow_scope = flow_params = None
    cleared: set[str] = set()
    if nfa.is_netflow_metric(metric) or any(nfa.is_netflow_metric(c["metric"]) for c in conditions or []):
        if conditions:
            raise HTTPException(status_code=422,
                                detail="NetFlow rules take a single condition (no compound conditions)")
        operator, threshold, flow_scope, flow_params = await _netflow_definition(
            metric, operator, threshold, data.flow_scope, data.flow_params)
        cleared = set(_NETFLOW_CLEARED)
    elif data.flow_scope or data.flow_params:
        raise HTTPException(status_code=422, detail="flow_scope and flow_params only apply to NetFlow metrics")
    if apl.is_appliance_metric(metric):
        cleared = set(_APPLIANCE_CLEARED)

    params: dict = {
        "name": data.name,
        "description": data.description,
        "enabled": data.enabled,
        "metric": metric,
        "operator": operator,
        "threshold": threshold,
        "conditions": json.dumps(conditions) if conditions else None,
        "condition_logic": data.condition_logic or "AND",
        "condition_tree": json.dumps(tree) if tree else None,
        "subject_type": data.subject_type if tree else None,
        "trap_oid": (data.trap_oid or None),
        "target": (data.target or None),
        "flow_scope": json.dumps(flow_scope) if flow_scope is not None else None,
        "flow_params": json.dumps(flow_params) if flow_params is not None else None,
        "duration": 0 if metric == 'syslog' else data.min_duration,
        "device_id": data.device_id,
        "group_id": data.group_id,
        "service_check_id": data.service_check_id,
        "service_check_group_id": data.service_check_group_id,
        "severity": data.severity,
        "notify_channels": json.dumps(_unique_channels(data.notify_channels)),
        "cooldown": data.cooldown,
        "device_type": data.device_type,
        "location": data.location,
        "scope_tag": (data.scope_tag or "").strip() or None,
        "profile_id": data.profile_id,
        "interface_scope": json.dumps(scope) if scope else None,
        "if_role": data.if_role,
        "trigger_on": data.trigger_on,
        "recovery_alert": False if metric == 'syslog' else data.recovery_alert,
        "min_duration": 0 if metric == 'syslog' else data.min_duration,
        "clear_duration": data.clear_duration,
        "max_repeat": data.max_repeat,
        "notify_while_flapping": data.notify_while_flapping,
        "escalation_levels": json.dumps(_validated_escalation(data.escalation_levels))
                             if data.escalation_levels else None,
        "priority": data.priority,
        "escalation_policy_id": await _validated_policy(db, data.escalation_policy_id),
        "schedule_start": _clock(data.schedule_start),
        "schedule_end": _clock(data.schedule_end),
        "schedule_days": json.dumps(data.schedule_days) if data.schedule_days else None,
        # The editors show the default as real, editable text, so text that
        # matches it is posted back untouched — store NULL for those so the
        # rule keeps tracking the built-in wording (see normalize_stored_template).
        **_normalized_templates(
            {f: getattr(data, f, None) for f in _TEMPLATE_FIELDS},
            ap.template_kind({"metric": metric,
                              "service_check_id": data.service_check_id,
                              "service_check_group_id": data.service_check_group_id}),
        ),
        "created_at": now,
        "updated_at": now,
        "created_by": user.id,
    }
    for key in cleared:
        params[key] = None
    if cleared or tree:
        params["trigger_on"] = "any"

    result = await db.execute(
        text(
            "INSERT INTO alert_rules "
            "(name, description, enabled, metric, operator, threshold, duration, "
            "conditions, condition_logic, condition_tree, subject_type, "
            "trap_oid, target, flow_scope, flow_params, "
            "device_id, group_id, service_check_id, service_check_group_id, "
            "severity, notify_channels, cooldown, "
            "device_type, location, scope_tag, trigger_on, recovery_alert, "
            "min_duration, clear_duration, max_repeat, notify_while_flapping, escalation_levels, "
            "priority, escalation_policy_id, "
            "schedule_start, schedule_end, schedule_days, "
            "email_subject, email_body, sms_template, "
            "recovery_email_subject, recovery_email_body, recovery_sms_template, "
            "created_at, updated_at, created_by, profile_id, if_role, interface_scope) "
            "VALUES "
            "(:name, :description, :enabled, :metric, :operator, :threshold, :duration, "
            "CAST(:conditions AS jsonb), :condition_logic, CAST(:condition_tree AS jsonb), :subject_type, "
            ":trap_oid, :target, "
            "CAST(:flow_scope AS jsonb), CAST(:flow_params AS jsonb), "
            ":device_id, :group_id, :service_check_id, :service_check_group_id, "
            ":severity, CAST(:notify_channels AS jsonb), :cooldown, "
            ":device_type, :location, :scope_tag, :trigger_on, :recovery_alert, "
            ":min_duration, :clear_duration, :max_repeat, :notify_while_flapping, CAST(:escalation_levels AS jsonb), "
            ":priority, :escalation_policy_id, "
            ":schedule_start, :schedule_end, "
            "CAST(:schedule_days AS jsonb), "
            ":email_subject, :email_body, :sms_template, "
            ":recovery_email_subject, :recovery_email_body, :recovery_sms_template, "
            ":created_at, :updated_at, :created_by, :profile_id, :if_role, CAST(:interface_scope AS jsonb)) "
            f"RETURNING {_RULE_COLUMNS}"
        ),
        params,
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=500, detail="Failed to create alert rule")
    created = _row_to_dict(row)
    await write_audit_log(db, actor=user, action="alert_rule.create", resource_type="alert_rule",
                          resource_id=created["id"],
                          metadata={"name": created["name"],
                                    "scope": rs.describe_scope(created)["label"],
                                    "fields": rs.rule_changes({}, created)})
    await db.commit()
    return _with_templates(created)


@router.get("/{rule_id}")
async def get_alert_rule(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    result = await db.execute(
        text(f"SELECT {_RULE_COLUMNS} FROM alert_rules WHERE id = :id"),
        {"id": rule_id},
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    return _with_templates(_row_to_dict(row))


@router.put("/{rule_id}")
async def update_alert_rule(
    rule_id: UUID,
    data: AlertRuleUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    fields = data.model_dump(exclude_unset=True)
    # NOT NULL column: an explicit null means "leave it as it is".
    if fields.get("notify_while_flapping", False) is None:
        del fields["notify_while_flapping"]
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update")
    before = await rs.rule_row(db, rule_id)
    if not before:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    if "interface_scope" in fields:
        fields["interface_scope"] = data.interface_scope.stored() if data.interface_scope else None
    merged_scope = {**before, **fields}
    _validate_interface_selectors(merged_scope.get("interface_scope"), merged_scope["metric"],
                                  merged_scope.get("conditions"), merged_scope.get("condition_tree"))
    await rs.guard_rule_change(db, user, before, {**before, **fields})

    # Combined rules (rule_conditions): the tree is the rule; the flat
    # condition columns never change on their own.
    combined = rc.parse(before.get("condition_tree")) is not None or fields.get("condition_tree") is not None
    if combined:
        if "condition_tree" in fields and fields["condition_tree"] is None:
            raise HTTPException(status_code=422, detail="A combined rule stays combined; create a new rule "
                                                        "for a single condition")
        if any(k in fields for k in ("metric", "operator", "threshold", "conditions")) \
                and fields.get("metric", rc.COMBINED_METRIC) != rc.COMBINED_METRIC:
            raise HTTPException(status_code=422, detail="This rule combines conditions: change them through "
                                                        "condition_tree")
        for k in ("metric", "operator", "threshold", "conditions"):
            fields.pop(k, None)
        subject = fields.get("subject_type") or before.get("subject_type")
        if before.get("subject_type") and subject != before.get("subject_type"):
            raise HTTPException(status_code=422, detail="A combined rule keeps its subject")
        if "condition_tree" in fields or any(k in fields for k in _SCOPE_FIELDS + ("scope_tag",)):
            tree = _combined_or_422(fields.get("condition_tree") or rc.parse(before.get("condition_tree")),
                                    subject, {**before, **fields})
            m = rc.mirror(tree, subject)
            fields.update(condition_tree=tree, subject_type=subject, metric=m["metric"],
                          operator=m["operator"], threshold=m["threshold"], conditions=None,
                          condition_logic=m["condition_logic"], trigger_on="any")

    # E1: keep flat metric/operator/threshold mirrored to conditions[0] when a
    # non-empty conditions array is supplied (empty array reverts to legacy).
    if not combined and fields.get("conditions"):
        c0 = fields["conditions"][0]
        fields["metric"] = c0["metric"]
        fields["operator"] = c0["operator"]
        fields["threshold"] = c0["threshold"]

    if not combined and any(k in fields for k in ('metric', 'operator', 'threshold', 'conditions')):
        current_rule = (await db.execute(text(
            'SELECT metric, operator, threshold, conditions FROM alert_rules WHERE id = :id'),
            {'id': rule_id})).mappings().first()
        if not current_rule:
            raise HTTPException(status_code=404, detail='Alert rule not found')
        fields = _merge_condition_update(current_rule, fields)

    if not combined:
        _validate_apm_event({**before, **fields})
        await _validate_apm_event_target(db, {**before, **fields})
        _validate_service_metric({**before, **fields})
        await _validate_virtualization_metric(db, {**before, **fields})
        _validate_monitoring_gap({**before, **fields})
    if not combined and any(k in fields for k in ("profile_id", "if_role", "metric", "conditions")):
        merged = {**before, **fields}
        await _validate_template_scope(db, merged.get("metric"), _json_value(merged.get("conditions")),
                                       merged.get("profile_id"), merged.get("if_role"))
    if not combined and any(k in fields for k in ("metric", "operator", "threshold", "conditions")):
        merged = {**before, **fields}
        await _validate_template_states(db, _json_value(merged.get("conditions")) or [dict(
            metric=merged.get("metric"), operator=merged.get("operator"), threshold=merged.get("threshold"))])

    # NetFlow rules: validate the merged definition; a changed definition
    # makes the old subjects meaningless, so their state and open alerts go.
    netflow_reset = False
    merged_metric = fields.get("metric", before.get("metric"))
    was_netflow = nfa.is_netflow_metric(before.get("metric"))
    if nfa.is_netflow_metric(merged_metric):
        if fields.get("conditions"):
            raise HTTPException(status_code=422,
                                detail="NetFlow rules take a single condition (no compound conditions)")
        op, thr, scope, nf_params = await _netflow_definition(
            merged_metric,
            fields.get("operator", before.get("operator")),
            fields.get("threshold", before.get("threshold")),
            fields["flow_scope"] if "flow_scope" in fields else _json_value(before.get("flow_scope")),
            fields["flow_params"] if "flow_params" in fields else _json_value(before.get("flow_params")),
        )
        new_def = (merged_metric, op, thr, scope, nf_params)
        old_def = (before.get("metric"), ap.normalize_operator(before.get("operator")),
                   float(before.get("threshold") or 0), _json_value(before.get("flow_scope")) or {},
                   _json_value(before.get("flow_params")) or {})
        fields.update({"metric": merged_metric, "operator": op, "threshold": thr,
                       "flow_scope": scope, "flow_params": nf_params, "conditions": None,
                       "trigger_on": "any"})
        for key in _NETFLOW_CLEARED:
            fields[key] = None
        netflow_reset = was_netflow and new_def != old_def
        if fields.get("enabled") is False and before.get("enabled"):
            netflow_reset = True
    else:
        if fields.get("flow_scope") or fields.get("flow_params"):
            raise HTTPException(status_code=422,
                                detail="flow_scope and flow_params only apply to NetFlow metrics")
        if was_netflow:
            fields["flow_scope"] = None
            fields["flow_params"] = None
            netflow_reset = True
    if apl.is_appliance_metric(merged_metric):
        for key in _APPLIANCE_CLEARED:
            if before.get(key) is not None or key in fields:
                fields[key] = None
        fields["trigger_on"] = "any"

    # Templates equal to the built-in default are stored as NULL, so a rule
    # keeps tracking the wording rather than freezing a copy the editor merely
    # displayed. Which default applies depends on the rule's kind, which this
    # request may itself be changing — so classify the merged rule.
    if any(f in fields for f in _TEMPLATE_FIELDS):
        current = (await db.execute(
            text("SELECT metric, service_check_id, service_check_group_id "
                 "FROM alert_rules WHERE id = :id"),
            {"id": rule_id},
        )).first()
        if not current:
            raise HTTPException(status_code=404, detail="Alert rule not found")
        kind = ap.template_kind({
            "metric": fields.get("metric", current.metric),
            "service_check_id": fields.get("service_check_id", current.service_check_id),
            "service_check_group_id": fields.get(
                "service_check_group_id", current.service_check_group_id),
        })
        await _validate_template_placeholders(
            db, {n: fields[n] for n in _TEMPLATE_FIELDS if n in fields},
            {**before, **fields, "metric": fields.get("metric", current.metric),
             "service_check_id": fields.get("service_check_id", current.service_check_id),
             "service_check_group_id": fields.get("service_check_group_id",
                                                  current.service_check_group_id)})
        defaults = ap.default_templates(kind)
        for name in _TEMPLATE_FIELDS:
            if name in fields:
                fields[name] = ap.normalize_stored_template(fields[name], defaults.get(name))

    set_parts = []
    params: dict = {"id": rule_id, "updated_at": datetime.now(timezone.utc)}

    # Special-case columns that need casts
    _jsonb_cols = {"interface_scope", "notify_channels", "schedule_days", "flow_scope", "flow_params", "condition_tree"}
    _time_cols = {"schedule_start", "schedule_end"}

    for key, value in fields.items():
        if key == "conditions":
            set_parts.append("conditions = CAST(:conditions AS jsonb)")
            params["conditions"] = json.dumps(value) if value else None
        elif key == "escalation_levels":
            # Empty list clears escalation; validation re-parses because
            # exclude_unset dumps gave us plain dicts.
            levels = [EscalationLevel(**lv) for lv in (value or [])]
            set_parts.append("escalation_levels = CAST(:escalation_levels AS jsonb)")
            validated = _validated_escalation(levels)
            params["escalation_levels"] = json.dumps(validated) if validated else None
        elif key == "escalation_policy_id":
            set_parts.append("escalation_policy_id = :escalation_policy_id")
            params[key] = await _validated_policy(db, value)
        elif key == "notify_channels":
            set_parts.append("notify_channels = CAST(:notify_channels AS jsonb)")
            params[key] = json.dumps(_unique_channels(value)) if value is not None else None
        elif key in _jsonb_cols:
            set_parts.append(f"{key} = CAST(:{key} AS jsonb)")
            params[key] = json.dumps(value) if value is not None else None
        elif key in _time_cols:
            set_parts.append(f"{key} = :{key}")
            params[key] = _clock(value)
        elif key == "device_id" or key == "group_id":
            set_parts.append(f"{key} = :{key}")
            params[key] = value
        elif key == "scope_tag":
            # "" means the user cleared tag scope; store NULL so the engine's
            # `if rule.scope_tag` guard treats it as unscoped rather than
            # matching devices against an empty tag name.
            set_parts.append(f"{key} = :{key}")
            params[key] = (value or "").strip() or None
        else:
            set_parts.append(f"{key} = :{key}")
            params[key] = value

    # Keep legacy duration column in sync with min_duration
    if "min_duration" in fields:
        set_parts.append("duration = :min_duration_dup")
        params["min_duration_dup"] = fields["min_duration"]

    set_parts.append("updated_at = :updated_at")
    set_clause = ", ".join(set_parts)

    result = await db.execute(
        text(
            f"UPDATE alert_rules SET {set_clause} "
            f"WHERE id = :id "
            f"RETURNING {_RULE_COLUMNS}"
        ),
        params,
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    closed = await nfa.reset_rule(db, str(rule_id)) if netflow_reset else 0
    after = await rs.rule_row(db, rule_id)
    await write_audit_log(db, actor=user, action="alert_rule.update", resource_type="alert_rule",
                          resource_id=str(rule_id),
                          metadata={"name": after.get("name") if after else None,
                                    "changes": rs.rule_changes(before, after),
                                    "affected": await rs.affected(db, after or before),
                                    **({"netflow_alerts_closed": closed} if netflow_reset else {})})
    await db.commit()
    return _with_templates(_row_to_dict(row))


@router.delete("/{rule_id}", status_code=204)
async def delete_alert_rule(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    before = await rs.rule_row(db, rule_id)
    if not before:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    await rs.guard_rule_change(db, user, before)
    affected = await rs.affected(db, before)
    if nfa.is_netflow_metric(before.get("metric")):
        # Nothing would ever evaluate (and so resolve) them once the rule is gone.
        await nfa.reset_rule(db, str(rule_id), reason="rule_deleted")
    result = await db.execute(
        text("DELETE FROM alert_rules WHERE id = :id RETURNING id"),
        {"id": rule_id},
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    await write_audit_log(db, actor=user, action="alert_rule.delete", resource_type="alert_rule",
                          resource_id=str(rule_id),
                          metadata={"name": before.get("name"), "affected": affected,
                                    "rule": rs.rule_changes({}, before)})
    await db.commit()


class ToggleBody(BaseModel):
    """Explicit target state (a stale page cannot flip a rule the wrong way)
    and an optional reason for the audit trail."""
    enabled: Optional[bool] = None
    reason: Optional[str] = Field(default=None, max_length=500)


@router.get("/{rule_id}/impact")
async def alert_rule_impact(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Who a change to this rule affects: scope, target count, open alerts."""
    rule = await rs.rule_row(db, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    return await rs.impact(db, rule)


@router.get("/{rule_id}/netflow-status")
async def netflow_rule_status(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Last evaluation of a NetFlow rule per subject (value, streaks, flapping,
    unknown reasons), restricted to the caller's flow visibility."""
    rule = await rs.rule_row(db, rule_id)
    if not rule or not nfa.is_netflow_metric(rule.get("metric")):
        raise HTTPException(status_code=404, detail="NetFlow alert rule not found")
    vis = await _netflow_visibility(db, user)
    return await nfa.rule_status(db, str(rule_id), vis)


@router.post("/{rule_id}/toggle")
async def toggle_alert_rule(
    rule_id: UUID,
    body: Optional[ToggleBody] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    before = await rs.rule_row(db, rule_id)
    if not before:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    await rs.guard_rule_change(db, user, before)
    target = (not before["enabled"]) if body is None or body.enabled is None else body.enabled
    result = await db.execute(
        text(
            "UPDATE alert_rules SET enabled = :enabled, updated_at = :now "
            "WHERE id = :id "
            "RETURNING id, name, enabled"
        ),
        {"id": rule_id, "now": datetime.now(timezone.utc), "enabled": target},
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Alert rule not found")
    if not row.enabled and before["enabled"] and nfa.is_netflow_metric(before.get("metric")):
        await nfa.reset_rule(db, str(rule_id), reason="rule_disabled")
    if bool(before["enabled"]) != bool(row.enabled):
        await write_audit_log(db, actor=user, action="alert_rule.toggle", resource_type="alert_rule",
                              resource_id=str(rule_id),
                              metadata={"name": row.name, "enabled": row.enabled,
                                        "reason": body.reason if body else None,
                                        "affected": await rs.affected(db, before)})
    await db.commit()
    return {
        "id": str(row.id),
        "name": row.name,
        "enabled": row.enabled,
        "message": f"Rule '{ row.name }' {'enabled' if row.enabled else 'disabled'}",
    }


def _render_template(template: str, variables: dict) -> str:
    """Replace {var_name} placeholders with values."""
    result = template
    for key, value in variables.items():
        result = result.replace(f"{{{key}}}", str(value))
    return result


def _condition_text(rule: dict) -> str:
    """The rule's condition label, as alert mails show it."""
    try:
        return ap.rule_phrasing(rule).get("condition_label") or ""
    except Exception:
        return ap.metric_noun(rule.get("metric"))


def _build_alert_message(rule_dict: dict, is_recovery: bool = False, branding=None) -> dict:
    """Build a preview/simulation alert message from a rule.

    Uses the same phrasing helpers and the same default templates as the live
    evaluators, so what an operator approves in the preview dialog is what the
    recipient gets.
    """
    from app.api.v1.alert_engine import RTT_UNAVAILABLE

    now = datetime.now(timezone.utc)
    trigger = rule_dict.get("trigger_on", "any")
    metric = rule_dict.get("metric") or "ping_status"
    if metric.startswith('host_'):
        rule_dict = {**rule_dict, **{key: None for key in _TEMPLATE_FIELDS}}
    operator = rule_dict.get("operator") or "=="
    threshold = rule_dict.get("threshold", 0)

    kind = ap.template_kind(rule_dict)
    if is_recovery:
        device_status = "UP"
        status_intro = "The following alert has been resolved:"
    else:
        device_status = "DOWN" if trigger == "down" else "DEGRADED" if trigger == "degraded" else "UP" if trigger == "up" else "ALERT"
        status_intro = "An alert has been triggered:"
        if device_status == "ALERT":
            if kind == "service":
                device_status = "DOWN"
            elif kind == "device" and metric == "ping_status":
                device_status = "DOWN" if ap.alerts_on_unhealthy(metric, operator, threshold) else "UP"

    # Preview against something the rule could plausibly fire on: an APM rule
    # previewed against "core-router-01" teaches the reader nothing about the
    # mail their service team will get.
    if metric.startswith("apm_"):
        hostname = "checkout-api"
    elif metric.startswith("host_"):
        hostname = "app-server-01"
    elif kind == "service":
        hostname = "Dashboard HTTPS"
    elif metric.startswith("netflow_"):
        hostname = "edge-router-01"
    else:
        hostname = "core-router-01"
    down_device = kind == "device" and metric == "ping_status" and device_status == "DOWN"
    reading = ap.sample_reading(metric, operator, threshold, recovered=is_recovery)
    # A worked example beats a placeholder: the recovery preview has to show
    # the "how long was it broken" line, so the sample carries a duration.
    sample_duration = ap.humanize_duration(3 * 60 + 25) if is_recovery else ""

    variables = {
        "severity": (rule_dict.get("severity") or "warning").upper(),
        "rule_name": rule_dict.get("name", "Alert Rule"),
        "hostname": hostname,
        "ip_address": "10.0.0.1",
        "status": device_status,
        "status_intro": status_intro,
        "device_type": rule_dict.get("device_type") or "router",
        "group": "Core Network",
        # A sample site; NetPath, APM and appliance alerts have no site.
        **{k: v for k, v in ap.place_variables(
            "" if metric.startswith(("apm_", "netpath_")) or apl.is_appliance_metric(metric)
            else "Riyadh-HQ").items() if k != "group"},
        "location": rule_dict.get("location") or "DC-1 Rack A1",
        # "Now" rather than a frozen date: a preview/test mail stamped months in
        # the past reads as stale data rather than as a sample.
        "timestamp": branding.fmt_datetime(now, with_tz=True) if branding is not None else now.strftime("%H:%M UTC on %d %b %Y"),
        "rtt": RTT_UNAVAILABLE if down_device else "45.2 ms",
        "packet_loss": "100%" if down_device else "0%" if device_status == "UP" else "15%",
        "check_name": "Dashboard HTTPS",
        "check_type": "HTTP",
        "target": "https://service.example.com",
        "error": "" if is_recovery else "connection timed out after 5s",
        "trap_message": "Link state changed on the monitored interface.",
        **ap.trap_variables("linkDown", "1.3.6.1.6.3.1.1.5.3",
                            "Link state changed on the monitored interface."),
        **ap.service_check_variables(device_status, "" if is_recovery else "Connection timed out after 5 seconds"),
        **ap.rule_phrasing(rule_dict, hostname=ap.host_label(hostname, "10.0.0.1")
                           if kind == "device" and not metric.startswith("apm_") else hostname,
                           is_recovery=is_recovery,
                           subject_noun=f"{ap.host_label(hostname, '10.0.0.1')} / uplink" if metric.startswith("if_") else None,
                           reading=reading, duration=sample_duration,
                           device_status=device_status.lower() if kind == "device" else None,
                           # Reboots and restarts are events: the preview shows
                           # a worked example of when it happened and what now.
                           value_context=ap.sample_event_context(metric, recovered=is_recovery, now=now),
                           asset_type=("Server" if metric.startswith("host_") else
                                       ap.asset_type_label(rule_dict.get("device_type") or "router")
                                       if kind == "device" and not metric.startswith(("apm_", "netflow_", "udt_", "netpath_"))
                                       else None),
                           branding=branding, now=now,
                           event_time=now if metric == "ping_status" else None),
    }

    if metric in aer.EVENT_METRICS:
        name = 'Checkout journey' if metric == aer.SYNTHETIC else 'Checkout availability'
        details = {'failed_step': 'Submit payment', 'error': 'HTTP 503', 'service': 'checkout-api',
                   'tier': 'fast', 'long_burn': 16, 'short_burn': 18, 'factor': 14.4}
        variables.update(aer.phrasing(metric, name, details, recovery=is_recovery, duration=sample_duration))
        device_status = variables['status']

    # NetFlow rules phrase their sample reading exactly as the evaluator does
    # (bands, windows, exporter silence vs device reachability).
    nf_vars = nfa.preview_phrasing(rule_dict, is_recovery=is_recovery, duration=sample_duration)
    if nf_vars:
        variables.update(nf_vars)

    # Appliance health rules are about the ZenPlus appliance, never a router.
    apl_vars = apl.preview_variables(rule_dict, is_recovery=is_recovery, branding=branding)
    if apl_vars:
        variables.update(apl_vars, host_suffix=f" — {apl_vars['hostname']}", asset=apl_vars["hostname"])

    if metric == 'syslog':
        variables.update(event_message='Interface uplink changed state', syslog_severity=int(threshold or 0),
                         event_sentence=f'{hostname} sent a matching syslog event.', status='SYSLOG',
                         **ap.syslog_variables(int(threshold or 0), 'Interface uplink changed state'))
        device_status = 'SYSLOG'

    # `effective_template` also treats the wizard's old pre-filled templates as
    # "no template", so a rule created before this wording existed previews
    # (and sends) the current text rather than the field dump it was seeded with.
    templates = ap.effective_templates(rule_dict, kind)
    prefix = "recovery_" if is_recovery else ""
    subject_tpl = templates[prefix + "email_subject"]
    body_tpl = templates[prefix + "email_body"]
    sms_tpl = templates[prefix + "sms_template"]

    return {
        "subject": _render_template(subject_tpl, variables),
        "email_body": _render_template(body_tpl, variables),
        "sms_body": ap.sms_with_timestamp(_render_template(sms_tpl, variables), now, branding),
        "sim_hostname": variables["hostname"],
        "sim_ip": variables["ip_address"],
        "device_status": device_status,
        "severity": variables["severity"],
        # Return raw templates for editing
        "email_subject_template": subject_tpl,
        "email_body_template": body_tpl,
        "sms_template": sms_tpl,
        # Sample values behind every {placeholder}, so the editor can show what
        # each variable resolves to instead of just naming it.
        "variables": variables,
        "iso_timestamp": now.isoformat(),
    }


# Rules whose readings the alert mail leads with (round-trip time / packet loss);
# every other metric family has no sample reading worth inventing.
_PING_METRICS = {"ping_status", "rtt", "packet_loss", "jitter"}


def _preview_email_ctx(rule_dict: dict, msg: dict, is_recovery: bool,
                       action_url: str = "") -> dict:
    """Context for the *real* alert email, filled with the preview's samples.

    Deliberately mirrors the ctx alert_engine builds when a rule actually
    fires — same headline metric, same details rows — so the mail shown in the
    preview dialog is the mail the recipient will get, not an approximation.
    """
    from app.api.v1.alert_engine import _clean_details

    variables = msg.get("variables") or {}
    metric = rule_dict.get("metric") or ""
    is_ping = metric in _PING_METRICS

    ctx = {
        "product_name": "ZenPlus",
        "severity": rule_dict.get("severity") or "warning",
        "resolved": is_recovery,
        "status": msg["device_status"],
        "title": rule_dict.get("name") or "Alert",
        "hostname": msg["sim_hostname"],
        "ip_address": msg["sim_ip"],
        "message": msg["email_body"],
        "notice": "Preview — the device, readings and time below are sample "
                  "values. No alert has been raised and nothing was sent.",
        "details": _clean_details([
            ("Alert rule", rule_dict.get("name")),
            ("Site", variables.get("site")),
            ("Condition", variables.get("condition_label")),
            ("Active for", variables.get("duration") if is_recovery else None),
            ("Round-trip time", variables.get("rtt") if is_ping else None),
            ("Packet loss", variables.get("packet_loss") if is_ping else None),
            ("Group", rule_dict.get("group_id") and variables.get("group")),
            ("Location", rule_dict.get("location")),
            ("Device type", rule_dict.get("device_type")),
            ("Tag", rule_dict.get("scope_tag")),
            ("Flow scope", variables.get("flow_scope_label")),
            ("Scenario", variables.get('scenario_name')),
            ("Failed step", variables.get('failed_step') if metric == aer.SYNTHETIC and not is_recovery else None),
            ("Error", variables.get('error') if metric == aer.SYNTHETIC and not is_recovery else None),
            ("SLO", variables.get('slo_name')),
        ]),
        "action_url": action_url,
        "timestamp": msg.get("iso_timestamp"),
    }
    if is_ping:
        ctx["headline_metric"] = {
            "label": "Round-trip time",
            "value": variables.get("rtt"),
            "secondary_label": "Packet loss",
            "secondary_value": variables.get("packet_loss"),
        }
    elif variables.get("reading") and metric not in aer.EVENT_METRICS:
        # Every other metric family leads with the reading that fired the rule,
        # next to the threshold it crossed — the two numbers a reader compares.
        ctx["headline_metric"] = {
            "label": ap.metric_noun(metric),
            "value": variables["reading"],
            "secondary_label": "Threshold",
            "secondary_value": variables.get("threshold_value"),
        }
    return ctx


async def _preview_payload(db: AsyncSession, rule: dict, stored: dict) -> dict:
    """Render a rule's trigger and reset notifications as the engine builds them.

    Shared by the saved-rule preview and the draft preview the wizard uses
    while a rule is still being composed, so what an editor shows is never a
    second implementation of what the sender does.
    """
    from app.api.v1.alert_engine import _dashboard_url
    from app.services.email_render import (
        build_alert_email_html, build_alert_email_text,
    )
    action_url = await _dashboard_url(db, "/alerts")

    from app.services.regional_time import notification_branding
    branding = await notification_branding(db)

    def _render(is_recovery: bool) -> dict:
        msg = _build_alert_message(rule, is_recovery=is_recovery, branding=branding)
        ctx = _preview_email_ctx(rule, msg, is_recovery, action_url)
        ctx['branding'] = branding
        msg["email_html"] = build_alert_email_html(ctx)
        msg["email_text"] = build_alert_email_text(ctx)
        return msg

    alert_msg = _render(False)
    # The reset mail is rendered whenever the rule has reset wording at all —
    # not only once recovery notifications are switched on. Deciding whether to
    # switch them on means reading what they would say.
    kind = ap.template_kind(rule)
    recovery_msg = _render(True) if ap.default_templates(kind)["recovery_email_body"] else None

    return {
        "alert": alert_msg,
        "recovery": recovery_msg,
        "recovery_enabled": bool(rule.get("recovery_alert")),
        "templates": {
            "stored": stored,
            "kind": kind,
            "defaults": ap.default_templates(kind),
            "effective": ap.effective_templates(rule, kind),
            "editable": not str(rule.get("metric") or "").startswith("host_"),
        },
    }


@router.post("/preview")
async def preview_alert_rule_draft(
    draft: AlertRuleDraft,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Render the notifications for a rule that has not been saved yet.

    The wizard previews as its templates are typed, and a rule that does not
    exist has no id to preview against. It used to create a disabled throwaway
    rule and delete it again for every preview — one write, one delete and a
    leaked rule whenever the delete failed. This renders from the draft alone
    and touches nothing.
    """
    rule = draft.model_dump()
    return await _preview_payload(db, rule, {k: rule.get(k) for k in _TEMPLATE_FIELDS})


@router.post("/{rule_id}/preview")
async def preview_alert_rule(
    rule_id: UUID,
    overrides: Optional[AlertRulePreview] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Render what this rule's notifications will look like.

    Returns the rendered HTML/plain-text email exactly as the alert engine
    builds it, plus the SMS body and the raw templates. Any template supplied
    in the body is used instead of the stored one, so the editor can preview
    unsaved edits; a blank string means "fall back to the built-in default".
    """
    result = await db.execute(
        text(f"SELECT {_RULE_COLUMNS} FROM alert_rules WHERE id = :id"),
        {"id": rule_id},
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Alert rule not found")

    rule = _row_to_dict(row)
    stored = {k: rule.get(k) for k in _TEMPLATE_FIELDS}
    if overrides is not None:
        for key, value in overrides.model_dump(exclude_unset=True).items():
            rule[key] = value or None

    return await _preview_payload(db, rule, stored)


@router.post("/{rule_id}/simulate")
async def simulate_alert_rule(
    rule_id: UUID,
    options: Optional[AlertRuleSimulation] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_rule_manager),
):
    import httpx
    import smtplib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    # Get rule
    result = await db.execute(
        text(f"SELECT {_RULE_COLUMNS} FROM alert_rules WHERE id = :id"),
        {"id": rule_id},
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Alert rule not found")

    rule = _row_to_dict(row)
    is_recovery = bool(options and options.is_recovery)
    if is_recovery and not ap.default_templates(ap.template_kind(rule))["recovery_email_body"]:
        raise HTTPException(status_code=400, detail="This event rule has no recovery notification")
    if options is not None:
        for key, value in options.model_dump(exclude_unset=True, exclude={'is_recovery'}).items():
            rule[key] = value or None
    from app.services.regional_time import notification_branding
    branding = await notification_branding(db)
    alert_msg = _build_alert_message(rule, is_recovery=is_recovery, branding=branding)
    notify_channels = rule.get("notify_channels", [])
    results = []

    if not notify_channels:
        return {"message": "No notification channels configured for this rule", "results": []}

    for ch_id in notify_channels:
        ch_result = await db.execute(
            text("SELECT id, name, type, config, enabled, gateway_id FROM notification_channels WHERE id = :id"),
            {"id": ch_id},
        )
        ch_row = ch_result.first()
        if not ch_row:
            results.append({"channel": ch_id, "status": "error", "detail": "Channel not found"})
            continue
        if not ch_row.enabled:
            results.append({"channel": ch_row.name, "status": "skipped", "detail": "Channel disabled"})
            continue

        ch_config = decrypt_config(ch_row.config)

        try:
            if ch_row.type == "sms":
                phones = ch_config.get("phone_numbers", "")
                if not phones:
                    results.append({"channel": ch_row.name, "status": "error", "detail": "No phone numbers"})
                    continue

                # Get SMS gateway
                gw_id = ch_row.gateway_id or ch_config.get("gateway_id")
                if gw_id:
                    gw_res = await db.execute(text("SELECT config FROM notification_gateways WHERE id = :id"), {"id": gw_id})
                else:
                    gw_res = await db.execute(text("SELECT config FROM notification_gateways WHERE type = 'sms' AND is_default = true LIMIT 1"))
                gw_row = gw_res.first()
                if not gw_row:
                    gw_raw = await db.execute(text("SELECT value FROM system_settings WHERE key = 'sms'"))
                    gw_row2 = gw_raw.first()
                    gw_cfg = decrypt_config(gw_row2[0]) if gw_row2 else None
                else:
                    gw_cfg = decrypt_config(gw_row.config)

                if not gw_cfg:
                    results.append({"channel": ch_row.name, "status": "error", "detail": "No SMS gateway"})
                    continue

                if gw_cfg.get("provider") == "custom_http" and gw_cfg.get("api_url"):
                    resp = await send_sms_request(gw_cfg, {
                        # Marked as a test: a phone shows no "[TEST]" subject.
                        'recipients': phones, 'message': f"TEST: {alert_msg['sms_body']}",
                        'sender': gw_cfg.get('sender_name') or 'ZenPlus',
                        'hostname': alert_msg['sim_hostname'], 'ip_address': alert_msg['sim_ip'],
                        'status': alert_msg['device_status'],
                    }, client_factory=NotificationHTTPClient)

                    results.append({"channel": ch_row.name, "type": "sms", "status": "sent", "detail": f"Status {resp.status_code}", "recipients": phones})
                else:
                    results.append({"channel": ch_row.name, "type": "sms", "status": "skipped", "detail": f"Provider {gw_cfg.get('provider')} not supported for simulation"})

            elif ch_row.type == "email":
                recipients = ch_config.get("recipients", "")
                if not recipients:
                    results.append({"channel": ch_row.name, "status": "error", "detail": "No recipients"})
                    continue

                gw_id = ch_row.gateway_id or ch_config.get("gateway_id")
                if gw_id:
                    gw_res = await db.execute(text("SELECT config FROM notification_gateways WHERE id = :id"), {"id": gw_id})
                else:
                    gw_res = await db.execute(text("SELECT config FROM notification_gateways WHERE type = 'smtp' AND is_default = true LIMIT 1"))
                gw_row = gw_res.first()
                if not gw_row:
                    gw_raw = await db.execute(text("SELECT value FROM system_settings WHERE key = 'smtp'"))
                    gw_row2 = gw_raw.first()
                    gw_cfg = decrypt_config(gw_row2[0]) if gw_row2 else None
                else:
                    gw_cfg = decrypt_config(gw_row.config)

                if not gw_cfg or not gw_cfg.get("host"):
                    results.append({"channel": ch_row.name, "status": "error", "detail": "No SMTP gateway configured"})
                    continue

                recipient_list = [r.strip() for r in recipients.split(",") if r.strip()]

                # Render the same styled email a real alert produces, so what
                # the operator receives when testing is what their users will
                # actually get. This used to send the raw template text as a
                # plain-text part only, which arrived looking like a debug dump
                # and told them nothing about how the real alert would look.
                from app.services.email_render import (
                    build_alert_email_html, build_alert_email_text,
                )
                sim_ctx = {
                    "product_name": "ZenPlus",
                    "severity": (rule.get("severity") or "warning"),
                    "resolved": is_recovery,
                    "status": f"TEST · {alert_msg['device_status']}",
                    "title": rule.get("name") or "Alert rule test",
                    "hostname": alert_msg["sim_hostname"],
                    "ip_address": alert_msg["sim_ip"],
                    "message": alert_msg["email_body"],
                    # No headline value: a test has no measurement, and showing
                    # the bare condition ("== 0") in the slot reserved for a
                    # reading reads as a broken number rather than a threshold.
                    "notice": f"Test {'recovery' if is_recovery else 'trigger'} notification. "
                              "The device and readings below are sample values; no alert has been raised or resolved.",
                    "details": [
                        ("Alert rule", rule.get("name")),
                        # The condition as a person reads it ("Host CPU above
                        # 90%"), never the storage form "host_cpu_pct > 90.0".
                        ("Condition", _condition_text(rule)),
                        ("Sample device", f"{alert_msg['sim_hostname']} ({alert_msg['sim_ip']})"),
                    ],
                    "timestamp": alert_msg["iso_timestamp"],
                    "branding": branding,
                }
                html_body = build_alert_email_html(sim_ctx)
                text_body = build_alert_email_text(sim_ctx)

                msg = MIMEMultipart("alternative")
                msg["From"] = f"{gw_cfg.get('from_name', 'ZenPlus')} <{gw_cfg.get('from_email', '')}>"
                msg["To"] = ", ".join(recipient_list)
                msg["Subject"] = f"[TEST] {alert_msg['subject']}"
                # Plain part first: last attachment wins in multipart/alternative.
                msg.attach(MIMEText(text_body, "plain"))
                msg.attach(MIMEText(html_body, "html"))

                enc = gw_cfg.get("encryption", "tls")
                if enc == "ssl":
                    server = smtplib.SMTP_SSL(gw_cfg["host"], gw_cfg.get("port", 465), timeout=10, context=ssl.create_default_context())
                else:
                    server = smtplib.SMTP(gw_cfg["host"], gw_cfg.get("port", 587), timeout=10)
                    from app.core.smtp_tls import starttls_if_needed
                    starttls_if_needed(server, enc)
                if gw_cfg.get("username"):
                    server.login(gw_cfg["username"], gw_cfg.get("password", ""))
                server.sendmail(gw_cfg.get("from_email", ""), recipient_list, msg.as_string())
                server.quit()
                results.append({"channel": ch_row.name, "type": "email", "status": "sent", "detail": f"Sent to {recipients}"})

            else:
                results.append({"channel": ch_row.name, "type": ch_row.type, "status": "skipped", "detail": "Simulation not supported for this type"})

        except Exception as e:
            results.append({"channel": ch_row.name, "status": "error", "detail": str(e)[:200]})

    sent = sum(1 for r in results if r["status"] == "sent")
    return {
        "message": f"Simulation complete: {sent}/{len(results)} notifications sent",
        "alert_preview": alert_msg,
        "results": results,
    }
