"""What an alert rule applies to, how many things that is, and who may change it.

An alert rule is shared policy: editing it from one incident changes alerting
for every entity it targets (Alerts review A05/A20/A22). This module gives
the Alert Center and the rule APIs one description of a rule's reach:

* ``describe_scope(rule)`` — the scope kind and a readable label
  ("All devices in group Core, tagged web").
* ``affected(db, rule)`` — how many devices/servers/checks it currently
  covers, using the same matching the evaluators apply (group, type,
  location substring, tag — ANDed).
* ``rule_in_user_scope(db, rule, scope)`` — governance for tag-scoped users:
  they may only create/change rules whose target sits inside what they can
  see. Fleet-wide policy needs an unrestricted user.

``rule`` is any mapping/row with the alert_rules column names.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import scoping
from app.services.tag_service import tag_set


def _get(rule: Any, key: str):
    if isinstance(rule, dict):
        return rule.get(key)
    return getattr(rule, key, None)


def family(rule) -> str:
    metric = (_get(rule, "metric") or "").lower()
    if metric.startswith("host_") or metric in ("agent_no_metrics", "agent_enrolment_stalled",
                                                  "agent_collector_failing", "agent_data_lost"):
        return "server"
    if metric.startswith("apm_"):
        return "apm"
    if metric.startswith("netpath_"):
        return "netpath"
    if metric.startswith("udt_"):
        return "udt"
    if metric.startswith("netflow_"):
        return "netflow"
    if metric.startswith("appliance_"):
        return "appliance"
    if metric in ("vm_host_disconnected", "vm_datastore_pct", "vm_alarm"):
        return "virtualization"
    if (_get(rule, "service_check_id") or _get(rule, "service_check_group_id")
            or metric in ("service_status", "service_tls_days", "service_response_ms")):
        return "service"
    return "device"


def describe_scope(rule, names: dict | None = None) -> dict:
    """{kind, label, target}. ``names`` may carry resolved display names
    (device, group, server, service_check, service_group)."""
    n = names or {}
    fam = family(rule)
    target = _get(rule, "target")
    if fam == "server":
        if _get(rule, "server_id"):
            return {"kind": "server", "label": f"Server {n.get('server') or ''}".strip(),
                    "target": target}
        tag, group = _get(rule, "scope_tag"), _get(rule, "group_id")
        if group or tag:
            label = "Servers"
            if group:
                label += f" in {n.get('group') or 'a group'}"
            if tag:
                label += f" with tag {tag}"
            return {"kind": "server_scope", "label": label, "target": target}
        return {"kind": "global", "label": "All monitored servers", "target": target}
    if fam == "apm":
        metric = _get(rule, 'metric')
        if metric in ('apm_synthetic_down', 'apm_slo_burn'):
            noun, all_label = ('Scenario', 'All scenarios') if metric == 'apm_synthetic_down' else ('SLO', 'All SLOs')
            return {'kind': 'apm', 'label': f'{noun} {n.get("apm_entity") or target}' if target else all_label, 'target': target}
        return {"kind": "apm", "label": f"APM service {target}" if target else "All APM services",
                "target": target}
    if fam == "netpath":
        return {"kind": "netpath", "label": f"Path probe {target}" if target else "All path probes",
                "target": target}
    if fam == "udt":
        return {"kind": "udt", "label": "User device tracking", "target": target}
    if fam == "appliance":
        metric = _get(rule, "metric")
        if metric == "appliance_delivery_failures":
            label = f"Notification channel {target}" if target else "Every notification channel"
        elif metric == "appliance_sensor_offline":
            label = f"Remote sensor {target}" if target else "Every remote sensor"
        elif metric == "appliance_login_failures":
            label = f"Account {target}" if target else "Every account and source address"
        elif metric == "appliance_report_failed":
            label = f"Report schedule {target}" if target else "Every report schedule"
        else:
            label = "ZenPlus appliance"
        return {"kind": "appliance", "label": label, "target": target}
    if fam == "netflow":
        return {"kind": "netflow", "label": f"NetFlow — {_netflow_scope_label(rule)}", "target": target,
                "flow_scope": _netflow_scope(rule)}
    if fam == "virtualization":
        if target:
            label = f"Virtualisation source {n.get('virtualization_source') or ''}".strip()
        elif _get(rule, "device_id"):
            label = f"Virtualisation sources on device {n.get('device') or ''}".strip()
        else:
            label = "All virtualisation sources"
        if _get(rule, "scope_tag"):
            label += f", tagged {_get(rule, 'scope_tag')}"
        return {"kind": "virtualization", "label": label, "target": target}
    if fam == "service":
        if _get(rule, "service_check_id"):
            return {"kind": "service_check",
                    "label": f"Service check {n.get('service_check') or ''}".strip(),
                    "target": target}
        if _get(rule, "service_check_group_id"):
            return {"kind": "service_group",
                    "label": f"Service checks in group {n.get('service_group') or ''}".strip(),
                    "target": target}
        return {"kind": "global", "label": "All service checks", "target": target}
    # Additional port selectors intersect the ordinary device scope.
    selectors = _get(rule, "interface_scope") or {}
    selection = ", ".join(f"{len(selectors[k])} {label}" for k, label in (
        ("device_ids", "devices"), ("group_ids", "device groups"),
        ("interface_ids", "interfaces"), ("tag_ids", "interface tags")) if selectors.get(k))
    if selectors.get("port_mode"):
        from app.services.interface_alert_scope import PORT_MODE_LABELS
        mode = PORT_MODE_LABELS.get(selectors["port_mode"], selectors["port_mode"]).lower()
        selection = f"{selection}, {mode}" if selection else mode
    # Device family: device, or a filter combination (ANDed by the engine).
    if _get(rule, "device_id"):
        label = f"Device {n.get('device') or ''}".strip()
        if target:
            label += f", interface {target}"
        if selection:
            label += f" · Selected {selection}"
        return {"kind": "interface" if target or selection else "device", "label": label, "target": target}
    parts = []
    kind = "global"
    if _get(rule, "profile_id"):
        # Template scope (migrate-193): the template and those customised from it.
        parts.append(f"on template {n.get('template') or 'selected'}")
        kind = "template"
    if _get(rule, "group_id"):
        parts.append(f"in group {n.get('group') or 'selected'}")
        kind = "group" if kind == "global" else kind
    if _get(rule, "device_type"):
        parts.append(f"of type {_get(rule, 'device_type')}")
        kind = "device_type" if kind == "global" else kind
    if _get(rule, "location"):
        parts.append(f"at location matching “{_get(rule, 'location')}”")
        kind = "location" if kind == "global" else kind
    if _get(rule, "scope_tag"):
        parts.append(f"tagged {_get(rule, 'scope_tag')}")
        kind = "tag" if kind == "global" else kind
    # A Device Down rule not tied to a device also pages for agent servers
    # (server_availability), so say so where the rule's reach is shown.
    from app.services.server_availability import is_down_rule
    noun = "All devices and servers" if is_down_rule(rule) else "All devices"
    label = noun + ((" " + ", ".join(parts)) if parts else "")
    if selection:
        label += f" · Selected {selection}"
        kind = "interface"
    if _get(rule, "if_role"):
        from app.services.interface_roles import ROLE_LABELS
        label += f" — {ROLE_LABELS.get(_get(rule, 'if_role'), _get(rule, 'if_role')).lower()} interfaces"
    if target:
        label += f" — interface {target}"
    return {"kind": kind, "label": label, "target": target}


def _netflow_scope(rule) -> dict:
    scope = _get(rule, "flow_scope") or {}
    if isinstance(scope, str):
        import json

        try:
            scope = json.loads(scope)
        except ValueError:
            scope = {}
    return scope if isinstance(scope, dict) else {}


def _netflow_scope_label(rule) -> str:
    from app.services.netflow_alert_service import describe_scope as nf_describe

    metric = (_get(rule, "metric") or "").lower()
    label = nf_describe(_netflow_scope(rule))
    if metric == "netflow_finding":
        return f"detection findings ({label})" if _netflow_scope(rule) else "all detection findings"
    if metric == "netflow_exporter_silent" and not _netflow_scope(rule):
        return "every flow exporter"
    return label


def _netflow_exporter(rule) -> str | None:
    """The exporter a NetFlow rule is pinned to (exporter=, or iface=N@exporter)."""
    scope = _netflow_scope(rule)
    if scope.get("exporter"):
        return str(scope["exporter"])
    iface = str(scope.get("iface") or "")
    if "@" in iface:
        return iface.split("@", 1)[1]
    return None


async def scope_names(db: AsyncSession, rule) -> dict:
    """Display names for the ids a rule references."""
    out: dict = {}
    if _get(rule, 'metric') in ('apm_synthetic_down', 'apm_slo_burn') and _get(rule, 'target'):
        table = 'apm_synthetic_monitors' if _get(rule, 'metric') == 'apm_synthetic_down' else 'apm_slos'
        out['apm_entity'] = (await db.execute(text(f'SELECT name FROM {table} WHERE id::text=:id'),
                                            {'id': str(_get(rule, 'target'))})).scalar()
    if family(rule) == "virtualization" and _get(rule, "target"):
        try:
            out["virtualization_source"] = (await db.execute(text(
                "SELECT name FROM virtualization_connectors WHERE id::text = :id"),
                {"id": str(_get(rule, "target"))})).scalar()
        except Exception:
            await db.rollback()
    queries = [
        ("device", "device_id", "SELECT hostname FROM devices WHERE id = :id"),
        ("group", "group_id", "SELECT name FROM device_groups WHERE id = :id"),
        ("template", "profile_id", "SELECT name FROM device_profiles WHERE id = :id"),
        ("server", "server_id", "SELECT COALESCE(display_name, hostname) FROM servers WHERE id = :id"),
        ("service_check", "service_check_id", "SELECT name FROM service_checks WHERE id = :id"),
        ("service_group", "service_check_group_id", "SELECT name FROM service_check_groups WHERE id = :id"),
    ]
    for key, col, sql in queries:
        val = _get(rule, col)
        if val:
            try:
                out[key] = (await db.execute(text(sql), {"id": val})).scalar()
            except Exception:
                await db.rollback()
    return out


async def affected(db: AsyncSession, rule) -> dict:
    """{count, noun, shared}. count is None when it cannot be measured."""
    fam = family(rule)
    try:
        if fam == "server":
            if _get(rule, "server_id"):
                return {"count": 1, "noun": "server", "shared": False}
            where, params = [], {}
            if _get(rule, "scope_tag"):
                where.append("EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(s.tags, '[]'::jsonb)) _t"
                             " WHERE LOWER(_t) = LOWER(:tag))")
                params["tag"] = str(_get(rule, "scope_tag")).strip()
            if _get(rule, "group_id"):
                where.append("EXISTS (SELECT 1 FROM device_group_member_closure c WHERE c.group_id = CAST(:g AS uuid)"
                             " AND c.asset_kind = 'server' AND c.asset_id = s.id)")
                params["g"] = str(_get(rule, "group_id"))
            sql = "SELECT count(*) FROM servers s" + (" WHERE " + " AND ".join(where) if where else "")
            n = (await db.execute(text(sql), params)).scalar() or 0
            return {"count": int(n), "noun": "servers", "shared": n != 1}
        if fam == "service":
            if _get(rule, "service_check_id"):
                return {"count": 1, "noun": "service check", "shared": False}
            if _get(rule, "service_check_group_id"):
                n = (await db.execute(text(
                    "SELECT count(*) FROM service_checks WHERE group_id = :g"
                ), {"g": _get(rule, "service_check_group_id")})).scalar() or 0
            else:
                n = (await db.execute(text("SELECT count(*) FROM service_checks"))).scalar() or 0
            return {"count": int(n), "noun": "service checks", "shared": n != 1}
        if fam == "netpath":
            if _get(rule, "target"):
                return {"count": 1, "noun": "path probe", "shared": False}
            n = (await db.execute(text("SELECT count(*) FROM netpath_probes"))).scalar() or 0
            return {"count": int(n), "noun": "path probes", "shared": n != 1}
        if fam == "netflow":
            if _netflow_exporter(rule):
                return {"count": 1, "noun": "flow exporter", "shared": False}
            return {"count": None, "noun": "flow exporters", "shared": True}
        if fam == 'apm' and _get(rule, 'metric') in ('apm_synthetic_down', 'apm_slo_burn'):
            synthetic = _get(rule, 'metric') == 'apm_synthetic_down'
            table = 'apm_synthetic_monitors' if synthetic else 'apm_slos'
            where = ' WHERE id::text=:target' if _get(rule, 'target') else ''
            count = (await db.execute(text(f'SELECT count(*) FROM {table}{where}'),
                                     {'target': str(_get(rule, 'target'))})).scalar() or 0
            return {'count': count, 'noun': 'scenarios' if synthetic else 'SLOs', 'shared': count != 1}
        if fam == "appliance":
            metric = _get(rule, "metric")
            if metric in ("appliance_delivery_failures", "appliance_sensor_offline") and not _get(rule, "target"):
                table, noun = (("notification_channels", "notification channels")
                               if metric == "appliance_delivery_failures" else ("sensors", "remote sensors"))
                n = (await db.execute(text(f"SELECT count(*) FROM {table}"))).scalar() or 0
                return {"count": int(n), "noun": noun, "shared": n != 1}
            if metric == "appliance_report_failed" and not _get(rule, "target"):
                n = (await db.execute(text(
                    "SELECT count(*) FROM report_schedules WHERE enabled"))).scalar() or 0
                return {"count": int(n), "noun": "report schedules", "shared": n != 1}
            if metric == "appliance_login_failures" and not _get(rule, "target"):
                return {"count": None, "noun": "accounts and source addresses", "shared": True}
            return {"count": 1, "noun": "appliance", "shared": False}
        if fam == "virtualization":
            if _get(rule, "target"):
                return {"count": 1, "noun": "virtualisation source", "shared": False}
            n = (await db.execute(text("SELECT count(*) FROM virtualization_connectors"))).scalar() or 0
            return {"count": int(n), "noun": "virtualisation sources", "shared": n != 1}
        if fam in ("apm", "udt"):
            return {"count": None, "noun": "APM services" if fam == "apm" else "tracked endpoints",
                    "shared": not bool(_get(rule, "target"))}
        # device family
        selectors = _get(rule, "interface_scope")
        if not selectors and _get(rule, "device_id"):
            return {"count": 1, "noun": "device", "shared": False}
        where, params = [], {}
        if selectors:
            from app.services.interface_alert_scope import inventory_params, inventory_query
            where.append("d.id IN (SELECT device_id FROM (" + inventory_query(selectors) + ") ports)")
            params.update(inventory_params(selectors))
            if _get(rule, "device_id"):
                where.append("d.id = :explicit_device")
                params["explicit_device"] = _get(rule, "device_id")
        if _get(rule, "profile_id"):
            # The template and every template customised from it (migrate-193).
            from app.services.device_templates.family import descendants
            where.append("d.profile_id = ANY(CAST(:tpls AS uuid[]))")
            params["tpls"] = await descendants(db, _get(rule, "profile_id"))
        if _get(rule, "group_id"):
            # Group membership with subgroups (migrate-192), the same set the evaluators use.
            where.append("(d.group_id = CAST(:g AS uuid) OR EXISTS (SELECT 1 FROM device_group_member_closure c "
                         "WHERE c.group_id = CAST(:g AS uuid) AND c.asset_kind = 'device' AND c.asset_id = d.id))")
            params["g"] = str(_get(rule, "group_id"))
        if _get(rule, "device_type"):
            where.append("d.device_type = :dt")
            params["dt"] = _get(rule, "device_type")
        if _get(rule, "location"):
            where.append("d.location ILIKE '%' || :loc || '%'")
            params["loc"] = _get(rule, "location")
        if _get(rule, "scope_tag"):
            where.append("EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                         "COALESCE(d.tags, '[]'::jsonb)) _t WHERE LOWER(_t) = LOWER(:tag))")
            params["tag"] = str(_get(rule, "scope_tag")).strip()
        sql = "SELECT count(*) FROM devices d" + (" WHERE " + " AND ".join(where) if where else "")
        n = (await db.execute(text(sql), params)).scalar() or 0
        from app.services.server_availability import is_down_rule
        if is_down_rule(rule):
            # Device Down also covers agent servers (scope_tag is the only
            # filter such a rule can carry).
            s_sql = ("SELECT count(*) FROM servers s WHERE s.collection_mode = 'agent'"
                     " AND s.status <> 'disabled'")
            if _get(rule, "scope_tag"):
                s_sql += (" AND EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                          "COALESCE(s.tags, '[]'::jsonb)) _t WHERE LOWER(_t) = LOWER(:tag))")
            n += (await db.execute(text(s_sql), params)).scalar() or 0
            return {"count": int(n), "noun": "devices and servers", "shared": n != 1}
        return {"count": int(n), "noun": "devices", "shared": n != 1}
    except Exception:
        await db.rollback()
        return {"count": None, "noun": "targets", "shared": True}


async def rule_in_user_scope(db: AsyncSession, rule, scope: list[str] | None) -> bool:
    """Whether a tag-scoped user may create/change this rule."""
    if scope is None:
        return True
    if family(rule) == "virtualization" and _get(rule, "target"):
        # One virtualisation source: the same tag visibility as the connector API.
        tags = (await db.execute(text("SELECT tags FROM virtualization_connectors WHERE id::text = :id"),
                                 {"id": str(_get(rule, "target"))})).scalar()
        return tags is not None and scoping.entity_visible(tags, scope)
    if _get(rule, "device_id"):
        tags = (await db.execute(text("SELECT tags FROM devices WHERE id = :id"),
                                 {"id": _get(rule, "device_id")})).scalar()
        return scoping.entity_visible(tags, scope)
    if _get(rule, "server_id"):
        tags = (await db.execute(text("SELECT tags FROM servers WHERE id = :id"),
                                 {"id": _get(rule, "server_id")})).scalar()
        return scoping.entity_visible(tags, scope)
    if _get(rule, "service_check_id"):
        tags = (await db.execute(text("SELECT tags FROM service_checks WHERE id = :id"),
                                 {"id": _get(rule, "service_check_id")})).scalar()
        return scoping.entity_visible(tags, scope)
    if family(rule) == "netflow":
        # A scoped user may only watch an exporter whose owner device they can
        # see; fleet-wide flow policy (no exporter) needs unrestricted access.
        exporter = _netflow_exporter(rule)
        if not exporter:
            return False
        from app.api.v1.netflow.access import canonical_ip, resolve_exporter_owners

        ip = canonical_ip(exporter)
        owner = (await resolve_exporter_owners(db, [ip])).get(ip) if ip else None
        return owner is not None and bool(set(owner.tags) & set(scope))
    tag = _get(rule, "scope_tag")
    if tag and family(rule) in ("device", "server", "virtualization"):
        return bool(tag_set([tag]) & set(scope))
    return False


FLEET_RULE_DETAIL = ("This rule applies beyond your visibility scope (fleet-wide or to "
                     "entities you cannot see); changing it needs unrestricted access.")


_AUDIT_SKIP = {"updated_at", "created_at", "email_body", "recovery_email_body"}


def rule_changes(before: dict | None, after: dict | None) -> dict:
    """{field: [before, after]} for audit records (long bodies elided)."""
    b, a = dict(before or {}), dict(after or {})
    out = {}
    for key in sorted(set(b) | set(a)):
        if key in _AUDIT_SKIP:
            if b.get(key) != a.get(key):
                out[key] = ["…", "…"]
            continue
        if str(b.get(key)) != str(a.get(key)):
            out[key] = [_jsonable(b.get(key)), _jsonable(a.get(key))]
    return out


def _jsonable(v):
    if v is None or isinstance(v, (str, int, float, bool, list, dict)):
        return v
    return str(v)


async def guard_rule_change(db: AsyncSession, user, *rules) -> None:
    """403 unless every given rule version (before and/or after the change)
    sits inside the user's visibility scope."""
    from fastapi import HTTPException

    scope = await scoping.visible_tags(db, user)
    if scope is None:
        return
    for rule in rules:
        if rule is not None and not await rule_in_user_scope(db, rule, scope):
            raise HTTPException(403, FLEET_RULE_DETAIL)


async def rule_row(db: AsyncSession, rule_id) -> dict | None:
    row = (await db.execute(text("SELECT * FROM alert_rules WHERE id = :id"),
                            {"id": rule_id})).mappings().first()
    return dict(row) if row else None


async def impact(db: AsyncSession, rule: dict) -> dict:
    open_alerts = (await db.execute(text(
        "SELECT count(*) FROM alerts a WHERE a.status IN ('pending','active','acknowledged')"
        " AND (a.rule_id = :id OR (a.rule_id IS NULL AND a.metadata->>'rule_id' = :sid))"
    ), {"id": rule["id"], "sid": str(rule["id"])})).scalar() or 0
    return {
        "id": str(rule["id"]), "name": rule.get("name"), "enabled": rule.get("enabled"),
        "scope": describe_scope(rule, await scope_names(db, rule)),
        "affected": await affected(db, rule),
        "open_alerts": int(open_alerts),
        "notify_channels": len(rule.get("notify_channels") or []),
        # Assets this shared rule is disabled for (migrate-187).
        "excluded_assets": (await rule_exclusion_counts(db)).get(str(rule["id"]), 0),
    }


async def rule_exclusion_counts(db: AsyncSession) -> dict:
    from app.services.alert_rule_exclusions import counts

    return await counts(db)
