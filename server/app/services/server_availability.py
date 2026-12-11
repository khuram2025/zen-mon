"""Server availability: what a silent agent means, per agent server.

A server can be watched two ways: its agent's heartbeat, and ICMP when the
server is also a ping-monitored device (linked by ``servers.device_id`` or by
the same IP). The heartbeat proves the agent is running and can reach the
appliance; only the independent check (ping) can say whether the server
itself is reachable. A late heartbeat is therefore never evidence that the
server is down: it is *Agent offline*, with reachability either confirmed by
ping or unknown.

``judge`` combines the signals into one state per server:

==============  =================  ===========================================
heartbeat       ping device        state
==============  =================  ===========================================
current         any                ``up``
silent          up / degraded      ``agent_offline``         (Agent offline)
silent          none / unknown     ``reachability_unknown``  (Agent offline,
                                                               reachability
                                                               unknown)
silent          down               ``device_down``    (the device path pages
                                                       its confirmed Down)
silent          maintenance        ``maintenance``    (nobody pages)
silent          any, server in     ``maintenance``    (nobody pages)
                a maintenance
                window
silent          none / unknown,    ``upstream_down``  (nobody pages: the
                parent device                          parent's own alert
                down                                   is the root cause)
never seen      any                ``unknown``
==============  =================  ===========================================

Device Down is the device path's business: the linked ping device's own
confirmed status (``down_confirm_checks``, device_status_machine). Up to
1.25.51 an unscoped Device Down rule also paged an agent server whose
heartbeat was silent and that ping could not vouch for; a field report showed
1,094 such alerts in a day on servers that kept delivering metrics, with no
reachability evidence at all. Device Down rules are still read here, but only
to close server incidents those versions opened: a server that reports again,
or answers ping, resolves them; nothing opens a new one.

A parent device is one a ``topology_dependencies`` row names for the server
(``child_server_id``, migrate-203; enabled and suppressing). It counts as down
in the same states the device dependency suppression uses
(``topology_dependencies.SUPPRESSING_PARENT_STATUSES``: down, degraded,
unknown). Ping that answers beats the dependency: a server that answers ping
is not cut off by its parent.

A heartbeat is silent once it is older than the rule's ``min_duration``, or
``DOWN_AFTER_S`` when that is 0. ``MIN_DOWN_AFTER_S`` keeps a rule from paging
on a couple of late heartbeats (the agent beats every 30 s).

Which rules apply to a server is decided here too, so the evaluator and the
staleness sweep's fallback agree:

* ``host_agent_offline`` rules: every agent server, or the rule's one server,
  narrowed by ``scope_tag``. They own both silent states.
* ``ping_status`` rules that fire on *down* — ``trigger_on = 'down'``, or an
  'any' rule whose only condition is ``ping_status == 0`` (the seeded Device
  Down) — whose scope is not tied to a device: read only to close legacy
  server incidents (see above).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DOWN_AFTER_S = 180
MIN_DOWN_AFTER_S = 90

AGENT_OFFLINE_METRIC = "host_agent_offline"


@dataclass
class ServerSignals:
    """What ZenPlus knows about one agent server's reachability."""
    server_id: str
    hostname: str
    tags: set[str] = field(default_factory=set)
    heartbeat_at: Optional[datetime] = None
    # Status of the linked ping-enabled device, or None when there is none.
    ping: Optional[str] = None
    ping_device_id: Optional[str] = None
    # The most significant unhealthy parent device of a device -> server
    # dependency (status and name), or None.
    upstream: Optional[str] = None
    upstream_name: Optional[str] = None
    # A maintenance window covers the server itself (server, server group or
    # server tag scope, migrate-207). A window on the linked device shows as
    # ping == "maintenance", since the device's status is then 'maintenance'.
    maintenance: bool = False


def _get(rule: Any, key: str):
    if isinstance(rule, dict):
        return rule.get(key)
    return getattr(rule, key, None)


def down_after_seconds(rule: Any) -> int:
    """How long a heartbeat may be silent before the rule counts the server
    as gone: the rule's ``min_duration``, else the default, never below the
    floor."""
    configured = int(_get(rule, "min_duration") or 0)
    return max(configured or DOWN_AFTER_S, MIN_DOWN_AFTER_S)


def judge(signals: ServerSignals, now: float, after_s: int, recovery=None) -> str:
    """The server's state for a rule with this silence allowance (see the
    module table)."""
    if signals.heartbeat_at is None:
        return "unknown"
    if now - signals.heartbeat_at.timestamp() < after_s:
        return "up"
    if recovery and recovery.hold_missing(signals.heartbeat_at, now, after_s):
        return "monitoring_interrupted"
    if signals.maintenance or signals.ping == "maintenance":
        return "maintenance"
    if signals.ping == "down":
        return "device_down"
    if signals.ping in ("up", "degraded"):
        return "agent_offline"
    if signals.upstream:
        return "upstream_down"
    # No independent reachability result: the agent is offline, and whether
    # the server is up is unknown. Never "down" on heartbeat silence alone.
    return "reachability_unknown"


_CMP = {
    "eq": lambda v, t: v == t, "==": lambda v, t: v == t,
    "neq": lambda v, t: v != t, "!=": lambda v, t: v != t,
    "lt": lambda v, t: v < t, "<": lambda v, t: v < t,
    "lte": lambda v, t: v <= t, "<=": lambda v, t: v <= t,
    "gt": lambda v, t: v > t, ">": lambda v, t: v > t,
    "gte": lambda v, t: v >= t, ">=": lambda v, t: v >= t,
}


def _fires_on_down_only(operator, threshold) -> bool:
    """Is this ping_status condition true at 0 (down) and false at 1 (up)?"""
    cmp = _CMP.get((operator or "").strip().lower())
    try:
        t = float(threshold)
    except (TypeError, ValueError):
        return False
    return cmp is not None and cmp(0.0, t) and not cmp(1.0, t)


def _selects_down(rule: Any) -> bool:
    """Does the rule's trigger mean "goes down"? Explicitly (trigger_on
    down), or as the alert engine reads an 'any' rule: its ping_status
    condition is the only thing selecting the state, so ``ping_status == 0``
    (the seeded Device Down) means down. A condition on another metric
    (latency, loss) makes it a different rule."""
    trigger = (_get(rule, "trigger_on") or "any").strip().lower()
    if trigger == "down":
        return True
    if trigger != "any":
        return False
    conditions = _get(rule, "conditions")
    if isinstance(conditions, str):
        import json
        try:
            conditions = json.loads(conditions)
        except ValueError:
            conditions = None
    if conditions:
        return all(isinstance(c, dict) and c.get("metric") == "ping_status"
                   and _fires_on_down_only(c.get("operator"), c.get("threshold"))
                   for c in conditions)
    return _fires_on_down_only(_get(rule, "operator"), _get(rule, "threshold"))


def is_down_rule(rule: Any) -> bool:
    """A ping_status rule that fires on down and is not tied to a device
    (an unscoped Device Down). It no longer pages agent servers; the server
    evaluator reads it only to close incidents earlier versions opened."""
    if (_get(rule, "metric") or "") != "ping_status":
        return False
    if not _selects_down(rule):
        return False
    if _get(rule, "service_check_id") or _get(rule, "service_check_group_id"):
        return False
    if _get(rule, "device_id") or _get(rule, "group_id") or _get(rule, "device_type"):
        return False
    if (_get(rule, "location") or "").strip():
        return False
    return True


def is_availability_rule(rule: Any) -> bool:
    return (_get(rule, "metric") or "") == AGENT_OFFLINE_METRIC or is_down_rule(rule)


def rule_covers(rule: Any, signals: ServerSignals) -> bool:
    """Does this availability rule apply to this server?"""
    server_id = _get(rule, "server_id")
    if server_id and str(server_id) != signals.server_id:
        return False
    tag = (_get(rule, "scope_tag") or "").strip().lower()
    if tag and tag not in signals.tags:
        return False
    return True


SILENT_STATES = ("agent_offline", "reachability_unknown")


def breach_for(rule: Any, state: str) -> Optional[bool]:
    """True raises (or continues), False resolves, None leaves things as they
    are: a state this rule does not own neither opens nor clears it."""
    if state == "up":
        return False
    if (_get(rule, "metric") or "") == AGENT_OFFLINE_METRIC:
        if state in SILENT_STATES:
            return True
        return None
    # A Device Down rule never opens a server incident on heartbeat silence.
    # One opened by an earlier version closes once the server reports again
    # or ping proves it answers; while reachability is unknown it is left as
    # it is (unknown neither raises nor clears).
    if state == "agent_offline":
        return False
    return None


def reachability(state: str, signals: ServerSignals) -> Optional[str]:
    """What is known about reaching the server while its agent is silent:
    ``answers_ping``, ``unknown`` (no ping check, or no current result) or
    ``down`` (the device path's confirmed Down). None while the agent
    reports."""
    if state == "agent_offline":
        return "answers_ping"
    if state == "reachability_unknown":
        return "unknown"
    if state == "device_down":
        return "down"
    return None


def describe(rule: Any, state: str, signals: ServerSignals, after_s: int) -> str:
    """What was measured, for the alert message and the Measured row."""
    mins = max(1, round(after_s / 60))
    if state == "up":
        return "agent reporting again"
    if state == "agent_offline":
        return f"agent unresponsive for over {mins} min; server still answers ping (possible agent failure or system hang; cause unconfirmed)"
    if state == "reachability_unknown":
        how = ("no ping check is configured for this server" if signals.ping is None
               else "its ping check has no current result")
        return (f"agent silent for over {mins} min; reachability unknown: {how}, "
                f"so whether the server is up is not known")
    if state == "upstream_down":
        return (f"agent silent for over {mins} min; upstream {signals.upstream_name or 'device'} "
                f"is {signals.upstream}")
    return state.replace("_", " ")


_SIGNALS_SQL = """
SELECT s.id::text, COALESCE(s.hostname, s.display_name, 'server'), s.tags,
       hb.last_heartbeat_at, d.status, d.id::text{upstream_cols}
FROM servers s
LEFT JOIN LATERAL (
    SELECT max(a.last_heartbeat_at) AS last_heartbeat_at
    FROM agents a
    WHERE a.server_id = s.id AND a.status <> 'disabled'
) hb ON TRUE
LEFT JOIN LATERAL (
    SELECT dv.id, dv.status
    FROM devices dv
    WHERE dv.ping_enabled = TRUE
      AND (dv.id = s.device_id OR (s.primary_ip IS NOT NULL AND dv.ip_address = s.primary_ip))
    ORDER BY (dv.id = s.device_id) DESC NULLS LAST
    LIMIT 1
) d ON TRUE{upstream_join}
WHERE s.collection_mode = 'agent' AND s.status <> 'disabled'
"""

# The parent device of a device -> server dependency (migrate-203) that
# suppresses the server's availability alerts: down first, then degraded, then
# unknown (the order the device path uses).
_UPSTREAM_JOIN = """
LEFT JOIN LATERAL (
    SELECT p.status, p.hostname
    FROM topology_dependencies td JOIN devices p ON p.id = td.parent_device_id
    WHERE td.child_server_id = s.id AND td.enabled AND td.suppress_alerts
      AND p.status IN ('down', 'degraded', 'unknown')
    ORDER BY CASE p.status WHEN 'down' THEN 1 WHEN 'degraded' THEN 2 ELSE 3 END, td.updated_at DESC
    LIMIT 1
) up ON TRUE"""


def _tags(raw) -> set[str]:
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except ValueError:
            return set()
    return {str(t).strip().lower() for t in raw or [] if str(t).strip()}


async def load_signals(db: AsyncSession, server_id: str | None = None) -> dict[str, ServerSignals]:
    where = " AND s.id = CAST(:server_id AS uuid)" if server_id else ""
    params = {"server_id": server_id} if server_id else {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(_SIGNALS_SQL.format(
                upstream_cols=", up.status, up.hostname", upstream_join=_UPSTREAM_JOIN) + where),
                params)).all()
    except Exception as exc:
        if "child_server_id" not in str(exc):
            raise
        # Before migrate-203 there are no device -> server dependencies.
        rows = (await db.execute(text(_SIGNALS_SQL.format(
            upstream_cols=", NULL, NULL", upstream_join="") + where), params)).all()
    from app.services import maintenance_windows
    if server_id:
        maintained = {server_id} if rows and await maintenance_windows.server_in_maintenance(db, server_id) else set()
    else:
        maintained = await maintenance_windows.active_server_ids(db)
    return {r[0]: ServerSignals(server_id=r[0], hostname=r[1] or "server", tags=_tags(r[2]),
                                heartbeat_at=r[3], ping=r[4], ping_device_id=r[5],
                                upstream=r[6], upstream_name=r[7], maintenance=r[0] in maintained)
            for r in rows}


SINCE_KEY = "alerts.server_availability_since"


async def paging_since(db: AsyncSession) -> float:
    """When availability paging began on this appliance (epoch seconds),
    recorded the first time it is asked. A server already silent before then
    — a lab box or a decommissioned host that stopped reporting months ago —
    is recorded but not paged, so upgrading does not page for every old
    outage at once. A later outage of the same server pages as usual."""
    await db.execute(text(
        "INSERT INTO system_settings (key, value) VALUES (:k, to_jsonb(extract(epoch FROM now())))"
        " ON CONFLICT (key) DO NOTHING"), {"k": SINCE_KEY})
    value = (await db.execute(text("SELECT value FROM system_settings WHERE key = :k"),
                              {"k": SINCE_KEY})).scalar()
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def predates_paging(signals: ServerSignals, since: float) -> bool:
    return signals.heartbeat_at is not None and signals.heartbeat_at.timestamp() < since


_COVER_RULES_SQL = """
SELECT id, metric, trigger_on, operator, threshold, conditions, server_id, device_id,
       group_id, device_type, location, scope_tag, service_check_id, service_check_group_id
FROM alert_rules
WHERE enabled = TRUE AND metric IN (:agent, 'ping_status')
"""


async def covering_rules(db: AsyncSession) -> list:
    """Enabled availability rules (both kinds)."""
    rows = (await db.execute(text(_COVER_RULES_SQL), {"agent": AGENT_OFFLINE_METRIC})).all()
    return [r for r in rows if is_availability_rule(r)]


def covered(rules: Iterable, signals: ServerSignals, state: str) -> bool:
    """Whether an enabled rule pages for this server in this state. The
    staleness sweep raises its built-in, unrouted *agent offline* alert only
    when none does, so a covered server never gets two alerts for one outage.
    A server in maintenance is never paged for."""
    if state in ("maintenance", "monitoring_interrupted", "upstream_down"):
        return True
    if state in SILENT_STATES:
        def wanted(r):
            return (_get(r, "metric") or "") == AGENT_OFFLINE_METRIC
    elif state == "device_down":
        # The linked ping device is confirmed down: the device path's Device
        # Down rules page for the device.
        wanted = is_down_rule
    else:
        return False
    return any(wanted(r) and rule_covers(r, signals) for r in rules)
