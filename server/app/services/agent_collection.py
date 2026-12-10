"""Agent collection health: is each part of an agent's collection delivering?

NemesIIS response plan, Phase 0 (docs/agent-collection-health.md). A server
looked healthy while its agent heartbeated, even when its event collection had
failed for days (an Event Log RPC error) or a collector had silently stopped;
and an agent that never finished enrolling was not shown or alerted anywhere.

Collectors, as product words, and what counts as their data and their errors:

============  ===========================================  ==========================================
collector     data in a results batch                      agent error keys (health.collector_errors)
============  ===========================================  ==========================================
metrics       cpu or memory samples                        cpu, load_average, memory, filesystem,
                                                           disk_io, network, network_interface_details
processes     process samples                              process
services      service_state samples or inventory.services  service_state
events        event_log / event_detail samples or          event_log, event_log:<channel>[:<level>];
              inventory.event_collection                   event_collection query errors
inventory     inventory with software, os or hardware      software_inventory, *_inventory*
============  ===========================================  ==========================================

``observe`` reads one batch, ``record`` stores the outcome in
``agent_collector_state`` (migrate-220): a collector whose data arrived gets a
new ``last_received_at``; one the agent reports an error for keeps the error
and when it started; one that delivered without an error is cleared. A batch
that neither carries a collector's data nor an error for it changes nothing
(the collector was not due).

``assess`` judges each collector of one server:

* ``error``  the agent reports an error for it;
* ``late``   enabled in the policy, delivered before, and nothing arrived for
  longer than its horizon (three collection-plus-upload cycles, at least 10
  minutes; services 30 minutes, events 15 minutes, inventory 25 hours);
* ``off``    turned off in the agent's policy;
* ``none``   never delivered (an agent version or platform without it, or a
  quiet module): shown, never judged late;
* ``ok``.

Lateness is judged only while the heartbeat is current: a silent agent is the
availability rules' business. A late or failing collector is a *warning*
reason in the server's health and is what ``agent_collector_failing`` rules
page on (monitoring_gap_alert_service).

Enrolment: an agent that is authorized (or has a key), not revoked, and has
stayed ``enrolling`` for ``ENROLMENT_STALL_S`` since its last enrolment step
(``agents.enrolling_since``, kept by a migrate-220 trigger) is *enrolment
stalled*. An agent awaiting authorization is not stalled: it waits for an
administrator, and Agent Fleet counts it separately.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("zenplus.agent_collection")

COLLECTORS = ("metrics", "processes", "services", "events", "inventory")
LABELS = {"metrics": "Performance metrics", "processes": "Processes", "services": "Services",
          "events": "Windows events", "inventory": "Software and hardware inventory"}

ENROLMENT_STALL_S = 900
ERROR_MAX = 500

_METRIC_KINDS = frozenset({"cpu", "memory"})
_ERROR_KEYS = {
    "cpu": "metrics", "load_average": "metrics", "memory": "metrics", "filesystem": "metrics",
    "disk_io": "metrics", "network": "metrics", "network_interface_details": "metrics",
    "process": "processes", "service_state": "services", "event_log": "events",
    "software_inventory": "inventory", "memory_inventory": "inventory",
    "physical_disk_inventory": "inventory",
}
# Each collector's on/off feature flags; the agent applies the collect_* alias last.
_FLAGS = {"metrics": ("cpu", "collect_cpu"), "processes": ("process", "collect_process"),
          "services": ("service_state", "collect_service_state"),
          "events": ("event_log", "collect_event_log"), "inventory": ("inventory", "collect_inventory")}

# Horizons (seconds) beyond the policy's own cycle.
LATE_FLOOR_S = {"metrics": 600, "processes": 600, "services": 1800, "events": 900, "inventory": 25 * 3600}
CYCLES = 3

# Agent heartbeat younger than this is current (server_availability.DOWN_AFTER_S).
HEARTBEAT_CURRENT_S = 180

ENROLMENT_STALLED_SQL = (
    "({a}.status = 'enrolling' AND {a}.revoked_at IS NULL"
    " AND ({a}.authorized_at IS NOT NULL OR {a}.api_key_hash IS NOT NULL)"
    " AND {a}.enrolling_since IS NOT NULL"
    f" AND {{a}}.enrolling_since < NOW() - INTERVAL '{ENROLMENT_STALL_S} seconds')"
)


def enrolment_stalled_sql(alias: str = "a") -> str:
    """SQL predicate: the agent row under ``alias`` is enrolment stalled."""
    return ENROLMENT_STALLED_SQL.format(a=alias)


def _error_collector(key: str) -> Optional[str]:
    if key in _ERROR_KEYS:
        return _ERROR_KEYS[key]
    if key.startswith("event_log:"):
        return "events"
    if key.startswith(("cpu_inventory", "memory_inventory", "physical_disk_inventory")):
        return "inventory"
    return None


def _error_subject(key: str) -> str:
    """"event_log:System:error" -> "System (error): "; plain keys name no subject."""
    parts = key.split(":")
    if len(parts) == 1 or parts[0] != "event_log":
        return ""
    channel, level = parts[1], (parts[2] if len(parts) > 2 else "")
    return f"{channel} ({level}): " if level else f"{channel}: "


@dataclass
class Observation:
    received: bool = False
    errors: tuple[str, ...] = ()


def observe(by_kind: dict[str, list], inventory: Optional[dict], health: Optional[dict]) -> dict[str, Observation]:
    """What one results batch says about each collector (only those it mentions)."""
    inventory = inventory if isinstance(inventory, dict) else {}
    received = {
        "metrics": bool(_METRIC_KINDS.intersection(k for k, rows in by_kind.items() if rows)),
        "processes": bool(by_kind.get("process")),
        "services": bool(by_kind.get("service_state")) or "services" in inventory,
        "events": bool(by_kind.get("event_log") or by_kind.get("event_detail"))
                  or isinstance(inventory.get("event_collection"), dict),
        "inventory": any(k in inventory for k in ("software", "applications", "os", "hardware")),
    }
    errors: dict[str, list[str]] = {}
    raw = (health or {}).get("collector_errors") if isinstance(health, dict) else None
    if isinstance(raw, dict):
        for key, message in raw.items():
            collector = _error_collector(str(key))
            if collector and message:
                errors.setdefault(collector, []).append(f"{_error_subject(str(key))}{message}")
    collection = inventory.get("event_collection")
    if isinstance(collection, dict):
        for q in collection.get("queries") or []:
            if not (isinstance(q, dict) and q.get("error")):
                continue
            channel = str(q.get("channel") or "")
            # The agent also reports a read error as event_log:<channel>; keep one line per channel.
            if not any(e.startswith(f"{channel}: ") or e.startswith(f"{channel} (") for e in errors.get("events", [])):
                errors.setdefault("events", []).append(f"{channel or 'Event log'}: {q['error']}")
    out: dict[str, Observation] = {}
    for c in COLLECTORS:
        errs = tuple(dict.fromkeys(errors.get(c, ())))
        if received[c] or errs:
            out[c] = Observation(received=received[c], errors=errs)
    return out


_UPSERT_SQL = text("""
INSERT INTO agent_collector_state
       (server_id, collector, last_received_at, error, error_since, error_seen_at, updated_at)
VALUES (CAST(:sid AS uuid), :c,
        CASE WHEN CAST(:recv AS boolean) THEN CAST(:now AS timestamptz) END,
        CAST(:err AS text),
        CASE WHEN CAST(:err AS text) IS NOT NULL THEN CAST(:now AS timestamptz) END,
        CASE WHEN CAST(:err AS text) IS NOT NULL THEN CAST(:now AS timestamptz) END,
        CAST(:now AS timestamptz))
ON CONFLICT (server_id, collector) DO UPDATE SET
    last_received_at = CASE WHEN CAST(:recv AS boolean) THEN CAST(:now AS timestamptz)
                            ELSE agent_collector_state.last_received_at END,
    error = CASE WHEN CAST(:err AS text) IS NOT NULL THEN CAST(:err AS text)
                 WHEN CAST(:recv AS boolean) THEN NULL
                 ELSE agent_collector_state.error END,
    error_since = CASE WHEN CAST(:err AS text) IS NOT NULL
                           THEN COALESCE(agent_collector_state.error_since, CAST(:now AS timestamptz))
                       WHEN CAST(:recv AS boolean) THEN NULL
                       ELSE agent_collector_state.error_since END,
    error_seen_at = CASE WHEN CAST(:err AS text) IS NOT NULL THEN CAST(:now AS timestamptz)
                         ELSE agent_collector_state.error_seen_at END,
    updated_at = CAST(:now AS timestamptz)
""")


async def record(db: AsyncSession, server_id: str, observed: dict[str, Observation],
                 now: Optional[datetime] = None) -> None:
    """Store one batch's observations. Never fails the ingest: a storage error
    (for example before migrate-220) is logged and rolled back to a savepoint."""
    if not observed:
        return
    now = now or datetime.now(timezone.utc)
    try:
        async with db.begin_nested():
            for collector, ob in observed.items():
                err = "; ".join(ob.errors)[:ERROR_MAX] if ob.errors else None
                await db.execute(_UPSERT_SQL, {"sid": server_id, "c": collector, "recv": ob.received,
                                               "err": err, "now": now})
    except Exception:
        logger.warning("Collector state not recorded for server %s", server_id, exc_info=True)


# ── Judging ──────────────────────────────────────────────────────────

def _flag_off(flags: dict, collector: str) -> bool:
    plain, alias = _FLAGS[collector]
    value = flags[alias] if alias in flags else flags.get(plain)
    return value is False


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def late_after_s(collector: str, policy: Optional[dict]) -> int:
    """How long a delivering collector may stay silent before it is late."""
    policy = policy or {}
    interval = max(5, min(_int(policy.get("metric_interval_s"), 30), 3600))
    upload = max(5, min(_int(policy.get("upload_interval_s"), 60), 3600))
    if collector == "inventory":
        return LATE_FLOOR_S["inventory"] + upload
    if collector == "events":
        limits = policy.get("cardinality_limits") or {}
        if isinstance(limits, str):
            try:
                limits = json.loads(limits)
            except ValueError:
                limits = {}
        interval = max(interval, _int((limits or {}).get("event_interval_s"), 60))
    return max(LATE_FLOOR_S[collector], CYCLES * (interval + upload))


def _aware(ts) -> Optional[datetime]:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _flags(policy: Optional[dict]) -> dict:
    flags = (policy or {}).get("feature_flags") or {}
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except ValueError:
            flags = {}
    return flags if isinstance(flags, dict) else {}


def assess(states: dict[str, dict], policy: Optional[dict], heartbeat_at, now: datetime) -> list[dict]:
    """One entry per collector: state, since, last_received_at, error, label."""
    flags = _flags(policy)
    hb = _aware(heartbeat_at)
    current = hb is not None and (now - hb).total_seconds() < HEARTBEAT_CURRENT_S
    out = []
    for c in COLLECTORS:
        row = states.get(c) or {}
        last = _aware(row.get("last_received_at"))
        entry = {"collector": c, "label": LABELS[c], "state": "ok", "since": None,
                 "last_received_at": last.isoformat() if last else None, "error": None,
                 "late_after_s": late_after_s(c, policy)}
        if _flag_off(flags, c):
            entry["state"] = "off"
        elif row.get("error"):
            entry.update(state="error", error=row["error"],
                         since=(_aware(row.get("error_since")) or now).isoformat())
        elif last is None:
            entry["state"] = "none"
        elif current and (now - last).total_seconds() > entry["late_after_s"]:
            entry.update(state="late", since=last.isoformat())
        out.append(entry)
    return out


def problems(assessed: Iterable[dict]) -> list[dict]:
    return [e for e in assessed if e["state"] in ("error", "late")]


def reason(entry: dict, now: datetime) -> str:
    """One health reason line, e.g. "Windows events: collection error (System: RPC server unavailable)"."""
    if entry["state"] == "error":
        return f"{entry['label']}: collection error ({entry['error']})"
    last = _aware(datetime.fromisoformat(entry["last_received_at"])) if entry.get("last_received_at") else None
    minutes = int((now - last).total_seconds() // 60) if last else 0
    return f"{entry['label']}: no data for {minutes} minutes while the agent is online"


def minutes_failing(entry: dict, now: datetime) -> float:
    """Minutes a failing collector has failed (0 while ok): the
    agent_collector_failing reading. Late counts from the last data."""
    if entry["state"] not in ("error", "late") or not entry.get("since"):
        return 0.0
    since = _aware(datetime.fromisoformat(entry["since"]))
    return max(0.0, (now - since).total_seconds() / 60.0)


async def load_states(db: AsyncSession, server_ids: Optional[list[str]] = None) -> dict[str, dict[str, dict]]:
    """{server_id: {collector: row}}; {} before migrate-220."""
    where = "WHERE server_id = ANY(CAST(:ids AS uuid[]))" if server_ids is not None else ""
    params = {"ids": list(server_ids)} if server_ids is not None else {}
    if server_ids is not None and not server_ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT server_id::text, collector, last_received_at, error, error_since "
                f"FROM agent_collector_state {where}"), params)).all()
    except Exception:
        logger.debug("agent_collector_state unavailable", exc_info=True)
        return {}
    out: dict[str, dict[str, dict]] = {}
    for sid, c, last, err, since in rows:
        out.setdefault(sid, {})[c] = {"last_received_at": last, "error": err, "error_since": since}
    return out


_AGENTS_SQL = """
SELECT a.server_id::text, a.last_heartbeat_at, p.metric_interval_s, p.upload_interval_s,
       p.feature_flags, p.cardinality_limits
FROM agents a LEFT JOIN agent_policies p ON p.id = a.policy_id
WHERE a.server_id IS NOT NULL AND a.status <> 'disabled' AND a.revoked_at IS NULL
"""


async def assess_servers(db: AsyncSession, server_ids: Optional[list[str]] = None,
                         now: Optional[datetime] = None) -> dict[str, list[dict]]:
    """{server_id: assess(...)} for agent servers (the newest agent per server)."""
    now = now or datetime.now(timezone.utc)
    states = await load_states(db, server_ids)
    sql = _AGENTS_SQL + (" AND a.server_id = ANY(CAST(:ids AS uuid[]))" if server_ids is not None else "")
    sql += " ORDER BY a.server_id, a.last_heartbeat_at DESC NULLS LAST"
    rows = (await db.execute(text(sql), {"ids": list(server_ids)} if server_ids is not None else {})).all()
    out: dict[str, list[dict]] = {}
    for sid, hb, mi, ui, flags, limits in rows:
        if sid in out:
            continue
        policy = {"metric_interval_s": mi, "upload_interval_s": ui, "feature_flags": flags,
                  "cardinality_limits": limits}
        out[sid] = assess(states.get(sid, {}), policy, hb, now)
    return out


# ── Enrolment and versions ───────────────────────────────────────────

def is_enrolment_stalled(row: dict, now: Optional[datetime] = None) -> bool:
    """Python twin of :func:`enrolment_stalled_sql` for one agent row."""
    now = now or datetime.now(timezone.utc)
    since = _aware(row.get("enrolling_since"))
    return (row.get("status") == "enrolling" and row.get("revoked_at") is None
            and (row.get("authorized_at") is not None or bool(row.get("api_key_hash")))
            and since is not None and (now - since).total_seconds() > ENROLMENT_STALL_S)


async def latest_versions(db: AsyncSession) -> dict[str, str]:
    """{platform: newest stable package version} the appliance can offer."""
    from functools import cmp_to_key
    from app.services.baseline_service import compare_versions
    key = cmp_to_key(lambda a, b: compare_versions(str(a).lstrip("vV"), str(b).lstrip("vV")))
    rows = (await db.execute(text(
        "SELECT platform, version FROM agent_packages WHERE channel = 'stable' AND version IS NOT NULL"))).all()
    out: dict[str, str] = {}
    for platform, version in rows:
        if version and (platform not in out or key(version) > key(out[platform])):
            out[platform] = version
    return out


def version_state(platform: Optional[str], version: Optional[str], latest: dict[str, str]) -> str:
    """"latest", "outdated" or "unknown" (no version reported, no package published)."""
    from app.services.baseline_service import compare_versions
    newest = latest.get(platform or "")
    if not version or not newest:
        return "unknown"
    return "outdated" if compare_versions(str(version).lstrip("vV"), str(newest).lstrip("vV")) < 0 else "latest"
