"""What an interface alert rule draft covers, before it is saved
(docs/interface-alert-targets.md).

The preview answers three questions for the rule editor:

* how many interfaces on how many devices the rule matches, with the same
  device scope, interface selection (``interface_scope`` incl. port mode),
  interface filter and role tests the evaluator uses
  (``network_alert_service._device_in_scope`` / ``interface_selected``);
* what the discovered switchport modes of the candidate interfaces are, so a
  trunk filter shows what it keeps and what it drops;
* which matched devices cannot be judged right now (monitoring gaps): no
  fresh SNMP interface data, SNMP polls failing, device down, in maintenance,
  behind a failed dependency, polled by an offline sensor, or excluded from
  the rule. Those interfaces are included in the rule, but a link change on
  them cannot be seen until telemetry returns.

It only reads. Devices outside the caller's visibility scope are left out of
every count.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("zenplus.interface_rule_preview")

MAX_ROWS = 200
# Interface data older than this (or three poll intervals, if longer) is a gap:
# the same 15 minutes the device list uses for "SNMP: no data".
STALE_AFTER_S = 15 * 60

GAP_LABELS = {
    "maintenance": "In maintenance: not evaluated",
    "excluded": "Rule turned off for this device",
    "down": "Device down: link changes cannot be seen",
    "sensor_offline": "Polled by an offline remote sensor",
    "upstream_down": "Behind a failed dependency: alerts held",
    "snmp_failing": "SNMP polls failing",
    "snmp_no_data": "SNMP: no data",
    "no_interfaces": "No interfaces collected",
    "no_match": "No interface matches the filters",
}
# The order gaps are reported in when several apply.
_GAP_ORDER = tuple(GAP_LABELS)


def draft_rule(d: dict) -> SimpleNamespace:
    keys = ("device_id", "group_id", "device_type", "location", "scope_tag", "profile_id",
            "if_role", "target")
    return SimpleNamespace(**{k: (d.get(k) or None) for k in keys})


async def _maintenance_status_devices(db: AsyncSession) -> dict[str, dict]:
    """SNMP devices set to maintenance by hand: the evaluator never loads them."""
    from app.services.device_groups import membership
    from app.services.tag_service import tag_set
    rows = (await db.execute(text(
        "SELECT d.id::text, d.hostname, d.device_type, d.location, d.group_id::text, d.tags, "
        "COALESCE(host(d.ip_address), host(d.managed_ip)), d.profile_id::text, d.snmp_poll_interval "
        "FROM devices d WHERE (d.snmp_enabled = true OR d.poll_mode = 'via_controller') "
        "AND d.status = 'maintenance'"))).all()
    if not rows:
        return {}
    groups = await membership.load(db, "device")
    return {r[0]: {"hostname": r[1] or "device", "device_type": r[2], "location": r[3], "group_id": r[4],
                   "tags": tag_set(r[5]), "ip": r[6] or "", "profile_id": r[7],
                   "poll_interval": int(r[8] or 60),
                   "groups": (groups.get(r[0], set()) if groups is not None else None)}
            for r in rows}


async def _device_states(db: AsyncSession, ids: list[str]) -> dict[str, dict]:
    """Status, raw tags, SNMP poll outcome and interface freshness per device."""
    if not ids:
        return {}
    rows = (await db.execute(text(
        "SELECT d.id::text, d.status, d.tags, "
        "(SELECT max(di.last_seen) FROM device_interfaces di WHERE di.device_id = d.id) "
        "FROM devices d WHERE d.id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})).all()
    out = {r[0]: {"status": r[1], "tags": r[2], "last_seen": r[3]} for r in rows}
    try:
        async with db.begin_nested():
            for r in (await db.execute(text(
                    "SELECT device_id::text, failing_since, last_ok_at FROM device_snmp_poll_state "
                    "WHERE device_id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})).all():
                if r[0] in out:
                    out[r[0]].update(failing_since=r[1], last_ok_at=r[2])
    except Exception:
        logger.debug("SNMP poll state unavailable", exc_info=True)
    try:
        async with db.begin_nested():
            for r in (await db.execute(text(
                    "SELECT o.device_id::text, s.name FROM device_polling_owner o "
                    "JOIN sensors s ON s.id = o.sensor_id WHERE o.owner_kind = 'sensor' "
                    "AND s.status = 'offline' AND o.device_id = ANY(CAST(:ids AS uuid[]))"),
                    {"ids": ids})).all():
                if r[0] in out:
                    out[r[0]]["offline_sensor"] = r[1]
    except Exception:
        logger.debug("polling owner unavailable", exc_info=True)
    return out


async def _port_modes(db: AsyncSession, ids: list[str]) -> dict[tuple[str, int], str]:
    if not ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT device_id::text, if_index, port_mode FROM udt_port_state "
                "WHERE device_id = ANY(CAST(:ids AS uuid[])) AND port_mode IS NOT NULL"), {"ids": ids})).all()
    except Exception:
        logger.debug("port modes unavailable (before migrate-219)", exc_info=True)
        return {}
    return {(r[0], int(r[1])): r[2] for r in rows}


def _age(ts: Optional[datetime], now: datetime) -> Optional[float]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds()


def device_gaps(state: dict, *, poll_interval: int, interfaces: int, now: datetime) -> list[str]:
    """Monitoring gaps for one matched device, most important first."""
    gaps = []
    status = (state.get("status") or "").lower()
    if status == "maintenance" or state.get("maintenance"):
        gaps.append("maintenance")
    if state.get("excluded"):
        gaps.append("excluded")
    if status == "down":
        gaps.append("down")
    if state.get("offline_sensor"):
        gaps.append("sensor_offline")
    if state.get("upstream_down"):
        gaps.append("upstream_down")
    if state.get("failing_since") is not None and status in ("up", "degraded"):
        gaps.append("snmp_failing")
    stale_after = max(STALE_AFTER_S, 3 * int(poll_interval or 60))
    age = _age(state.get("last_seen"), now)
    if interfaces and status != "down" and "snmp_failing" not in gaps and (age is None or age > stale_after):
        gaps.append("snmp_no_data")
    if not interfaces and state.get("explicit"):
        gaps.append("no_interfaces" if not state.get("any_interfaces") else "no_match")
    return gaps


async def preview(db: AsyncSession, draft: dict, *, visible: Optional[list[str]],
                  rule_id: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Matched interfaces and devices for a rule draft (see the module docstring)."""
    from app.core import scoping
    from app.services import network_alert_service as nas
    from app.services import alert_rule_exclusions
    from app.services.device_templates import family as tfamily
    from app.services.interface_alert_scope import without_port_mode
    from app.services.maintenance_windows import active_device_ids
    from app.services.network_conditions import INTERFACE_METRICS

    now = now or datetime.now(timezone.utc)
    rule = draft_rule(draft)
    scope = draft.get("interface_scope") or None
    mode = (scope or {}).get("port_mode")
    metrics = [m for m in (draft.get("metrics") or []) if m]
    oper_status = "if_oper_status" in metrics or not metrics
    if metrics and not any(m in INTERFACE_METRICS for m in metrics):
        return {"applies": False}

    devices = await nas._snmp_devices(db)
    manual_maintenance = await _maintenance_status_devices(db)
    candidates = {**devices, **{k: {**v, "manual_maintenance": True} for k, v in manual_maintenance.items()}}
    family = await tfamily.load(db)
    interfaces = await nas._interfaces(db)
    ports = await nas.selected_ports(db, scope)
    base_ports = await nas.selected_ports(db, without_port_mode(scope)) if mode else ports
    excluded = await alert_rule_exclusions.load(db) if rule_id else None
    maintenance = await active_device_ids(db)

    explicit = set()
    if rule.device_id:
        explicit.add(str(rule.device_id))
    explicit.update(str(x) for x in (scope or {}).get("device_ids", []))

    in_scope: dict[str, dict] = {}
    for did, dev in candidates.items():
        if not nas._device_in_scope(rule, did, dev, family):
            continue
        if visible is not None and not scoping.entity_visible(list(dev.get("tags") or []), visible):
            continue
        in_scope[did] = dev

    rows, totals = [], {"interfaces": 0, "devices": 0, "not_watched": 0}
    modes_total = {"trunk": 0, "access": 0, "unknown": 0}
    filtered_by_mode = 0
    port_modes = await _port_modes(db, list(in_scope))
    for did, dev in in_scope.items():
        ifaces = interfaces.get(did, [])
        role_rules = family.roles(dev.get("profile_id")) if rule.if_role else None
        base = [i for i in ifaces if nas.interface_selected(rule, did, i, base_ports, role_rules)]
        chosen = [i for i in base if ports is None or (did, i["if_index"]) in ports]
        counts = {"trunk": 0, "access": 0, "unknown": 0}
        for i in chosen:
            counts[port_modes.get((did, i["if_index"])) or "unknown"] += 1
        for i in base:
            modes_total[port_modes.get((did, i["if_index"])) or "unknown"] += 1
        filtered_by_mode += len(base) - len(chosen)
        if not chosen and did not in explicit:
            continue
        # Admin-down and never-up ports cannot raise Interface down (network_history.entities).
        not_watched = sum(1 for i in chosen if not i["admin_up"] or not i.get("ever_up", True)) if oper_status else 0
        totals["interfaces"] += len(chosen)
        totals["not_watched"] += not_watched
        totals["devices"] += 1 if chosen else 0
        rows.append({"device_id": did, "hostname": dev["hostname"], "ip": dev.get("ip") or "",
                     "interfaces": len(chosen), "not_watched": not_watched, "modes": counts,
                     "_explicit": did in explicit, "_any": bool(ifaces),
                     "_poll": dev.get("poll_interval") or 60, "_manual": dev.get("manual_maintenance")})

    states = await _device_states(db, [r["device_id"] for r in rows])
    from app.api.v1.alert_engine import _find_suppressing_dependency
    gap_devices = gap_interfaces = 0
    gap_counts: dict[str, int] = {}
    for r in rows:
        st = dict(states.get(r["device_id"], {}))
        st["maintenance"] = r.pop("_manual") or r["device_id"] in maintenance
        st["excluded"] = bool(excluded and excluded.device(rule_id, r["device_id"]))
        st["explicit"] = r.pop("_explicit")
        st["any_interfaces"] = r.pop("_any")
        if len(rows) <= MAX_ROWS and (st.get("status") or "") not in ("down", "maintenance"):
            try:
                st["upstream_down"] = bool(await _find_suppressing_dependency(db, r["device_id"]))
            except Exception:
                logger.debug("dependency lookup failed", exc_info=True)
        gaps = device_gaps(st, poll_interval=r.pop("_poll"), interfaces=r["interfaces"], now=now)
        r["status"] = st.get("status")
        r["gaps"] = [{"code": g, "label": GAP_LABELS[g]} for g in gaps]
        if gaps:
            gap_devices += 1
            gap_interfaces += r["interfaces"]
            for g in gaps:
                gap_counts[g] = gap_counts.get(g, 0) + 1
        since = st.get("failing_since") if "snmp_failing" in gaps else (
            st.get("last_seen") if "snmp_no_data" in gaps else None)
        r["data_since"] = since.isoformat() if isinstance(since, datetime) else None
    rows.sort(key=lambda r: (not r["gaps"], -r["interfaces"], r["hostname"].lower()))
    return {
        "applies": True,
        "devices": totals["devices"],
        "interfaces": totals["interfaces"],
        "not_watched": totals["not_watched"],
        "port_mode": mode,
        "port_modes": modes_total,
        "filtered_by_port_mode": filtered_by_mode,
        "gap_devices": gap_devices,
        "gap_interfaces": gap_interfaces,
        "gaps": [{"code": g, "label": GAP_LABELS[g], "devices": gap_counts[g]}
                 for g in _GAP_ORDER if g in gap_counts],
        "rows": rows[:MAX_ROWS],
        "truncated": len(rows) > MAX_ROWS,
    }


def summary_from(data: Any) -> str:
    """One line for logs and tests: '12 interfaces on 3 devices, 1 with gaps'."""
    if not data or not data.get("applies"):
        return "not an interface rule"
    return (f"{data['interfaces']} interfaces on {data['devices']} devices"
            + (f", {data['gap_devices']} with monitoring gaps" if data.get("gap_devices") else ""))
