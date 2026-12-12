"""Server timeline (NemesIIS response plan, Phase 4c; docs/server-timeline.md).

One time-ordered view per server of what the appliance already keeps:
process executions, file changes, Windows events, service changes, software
and installed-update changes, restarts and shutdowns, and alerts. Every row
names its source and carries the original time (the server's own clock where
the source has one), the time the appliance received it (null where the
store keeps none), the agent's clock offset when that row arrived and a flag
when the offset was over ``CLOCK_FLAG_S``. An offset that was not measured is
null, never "in sync".

Nothing is collected for the timeline: it only reads. Each source answers
``available``, ``off`` (the policy does not collect it), ``unsupported``
(no agent, not Windows, an agent too old) or ``unavailable`` (its store
could not be read, or nothing was ever reported), with a reason. A store
that cannot be read makes its source unavailable; it never yields an empty
list as if nothing had happened.

Never returned: command-line text (the execution query does not select it,
masked or not) and message text of events that carry command lines or
scripts (``TEXT_EXCLUDED``: the fleet search list plus service and task
creation). Other events carry at most a one-line excerpt, as the Events tab
already shows their messages to anyone who can see the server.
"""

from __future__ import annotations

import bisect
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

SOURCES = {
    "executions": "Process executions",
    "files": "File changes",
    "events": "Windows events",
    "services": "Service changes",
    "software": "Software changes",
    "updates": "Installed updates",
    "restarts": "Restarts and shutdowns",
    "alerts": "Alerts",
}
STATES = ("available", "off", "unsupported", "unavailable")
DEFAULT_HOURS = 24
MAX_LIMIT = 1000
DEFAULT_LIMIT = 500
QUERY_BUDGET_S = 10
EXCERPT_MAX = 160
# The Events tab and Collection Coverage mark an agent clock this far off
# (collection_coverage.CLOCK_LIMIT_S); the timeline uses the same limit.
CLOCK_FLAG_S = 120
# A row arrived in the upload whose ledger entry (agent_host_result_batches)
# opened at most this long before the row was stored (the ingest deadline is
# 20 s) and not after it.
BATCH_MATCH_BEFORE_S = 60
BATCH_MATCH_AFTER_S = 2

SYSMON = "microsoft-windows-sysmon/operational"
POWERSHELL = "microsoft-windows-powershell/operational"
WINDOWS_POWERSHELL = "windows powershell"
# Event channels are stored as the agent's canonical name for a few known
# channels and lower case otherwise (server_event_service.normalize), so every
# comparison below is on lower(log_name).
# (channel, event IDs) whose message text is never returned: process creation
# and exit (command lines), PowerShell script blocks, modules and pipelines,
# and service / scheduled task creation (they carry the program's command line).
TEXT_EXCLUDED = (
    ("security", (4688, 4689, 4697, 4698, 4702)),
    (SYSMON, (1,)),
    (POWERSHELL, (4103, 4104)),
    (WINDOWS_POWERSHELL, (400, 403, 600, 800)),
    ("system", (7045,)),
)
# Service Control Manager events: the services source (never the events
# source, so a row is not shown twice).
SCM_PROVIDER = "service control manager"
SCM_EVENTS = {
    7000: "failed to start", 7001: "failed to start (dependency)", 7009: "did not respond in time",
    7011: "did not respond to a control in time", 7022: "hung on starting", 7023: "stopped with an error",
    7024: "stopped with a service error", 7026: "boot-start driver failed", 7031: "stopped unexpectedly",
    7032: "recovery action failed", 7034: "stopped unexpectedly", 7035: "was sent a control",
    7036: "changed state", 7040: "start type changed", 7045: "was installed",
}
SCM_COVERAGE_IDS = (7036, 7040, 7045)
# Fields a service row may show (never ImagePath / service file name).
_SERVICE_FIELDS = ("param1", "param2", "param3", "ServiceName", "StartType", "ServiceType", "AccountName")

LIFECYCLE_TITLES = {
    "restart": "Server started",
    "unexpected_restart": "Unexpected shutdown or restart",
    "restart_requested": "Restart requested",
    "shutdown": "Shutdown began",
    "shutdown_requested": "Shutdown requested",
}
FILE_ACTIONS = {"created": "Created", "modified": "Modified", "renamed": "Renamed", "deleted": "Deleted",
                "permissions_changed": "Permissions changed"}
_SAFE_REF = re.compile(r"[^0-9A-Za-z_.:-]")


class TimelineError(ValueError):
    pass


# ── Parameters ──────────────────────────────────────────────────────

def _aware(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def _iso(ts: Any) -> Optional[str]:
    if not isinstance(ts, datetime):
        return None
    ts = _aware(ts)
    if ts.year <= 1970:
        return None
    # One width for every row, so the times also sort as text.
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def window(*, hours: Optional[int], since: Optional[datetime], until: Optional[datetime], max_hours: int,
           now: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """(since, until), aware UTC. ``since``/``until`` win over ``hours``; a
    missing ``until`` is now and a missing ``since`` is ``hours`` before
    ``until``. The window is at most ``max_hours`` (the process execution
    retention) long (TimelineError otherwise)."""
    now = now or datetime.now(timezone.utc)
    until = _aware(until) or now
    hours = DEFAULT_HOURS if hours is None else hours
    if hours < 1:
        raise TimelineError("hours must be at least 1")
    since = _aware(since) or until - timedelta(hours=hours)
    if since >= until:
        raise TimelineError("since must be before until")
    if until > now + timedelta(days=1):
        raise TimelineError("until is in the future")
    if until - since > timedelta(hours=max_hours):
        raise TimelineError(f"the time range is at most {max_hours} hours (the process execution retention)")
    return since, until


def parse_sources(raw: Optional[str]) -> list[str]:
    """The requested sources in display order (all when none are named)."""
    if raw is None or not raw.strip():
        return list(SOURCES)
    asked = {s.strip() for s in raw.split(",") if s.strip()}
    unknown = sorted(asked - set(SOURCES))
    if unknown:
        raise TimelineError(f"unknown source {unknown[0]}; sources are {', '.join(SOURCES)}")
    return [s for s in SOURCES if s in asked]


# ── Clock ───────────────────────────────────────────────────────────

def clock_fields(offset: Any) -> dict:
    """{clock_offset_s, clock_flag}: None for both when not measured."""
    if offset is None or isinstance(offset, bool):
        return {"clock_offset_s": None, "clock_flag": None}
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        return {"clock_offset_s": None, "clock_flag": None}
    return {"clock_offset_s": offset, "clock_flag": abs(offset) > CLOCK_FLAG_S}


def batch_offset(received_at: Optional[datetime], batches: list[tuple[datetime, int]]) -> Optional[int]:
    """The clock offset measured on the upload that carried a row stored at
    ``received_at``: the newest ledger entry opened at most
    BATCH_MATCH_BEFORE_S before it (and not after it). ``batches`` is sorted
    by its opening time. None when no upload matches (e.g. the ledger, kept 7
    days, no longer has it)."""
    received_at = _aware(received_at)
    if received_at is None or not batches:
        return None
    keys = [b[0] for b in batches]
    i = bisect.bisect_right(keys, received_at + timedelta(seconds=BATCH_MATCH_AFTER_S)) - 1
    if i < 0:
        return None
    opened, skew = batches[i]
    if received_at - opened > timedelta(seconds=BATCH_MATCH_BEFORE_S):
        return None
    return int(skew)


# ── Rows ────────────────────────────────────────────────────────────

def _row(source: str, *, time: Any, received_at: Any, title: str, detail: dict, ref: str,
         time_basis: str = "agent", offset: Any = None) -> dict:
    out = {"source": source, "time": _iso(time) if isinstance(time, datetime) else time,
           "time_basis": time_basis, "received_at": _iso(received_at), "title": title[:300],
           "detail": {k: v for k, v in detail.items() if v not in (None, "", [])},
           "ref": _SAFE_REF.sub("", ref)[:160]}
    out.update(clock_fields(offset) if time_basis == "agent" else {"clock_offset_s": None, "clock_flag": None})
    return out


# The execution record columns the timeline reads. command_line and
# command_line_mode are deliberately absent: the text never leaves ClickHouse.
EXECUTION_COLUMNS = ("event_time", "received_at", "event_uid", "source", "action", "pid", "image", "image_name",
                     "parent_image", "user", "user_sid", "integrity", "elevation", "sha256", "hash_status",
                     "signature", "exit_status")
FILE_COLUMNS = ("event_time", "received_at", "event_uid", "action", "kind", "path", "old_path", "file_name",
                "sha256", "old_sha256", "hash_state", "owner", "old_owner", "signature", "publisher", "transient")


def executions_sql() -> str:
    return (f"SELECT {', '.join(EXECUTION_COLUMNS)} FROM zenplus.host_process_executions FINAL "
            "WHERE server_id = {server_id:UUID} AND event_time >= {since:DateTime64(3)} "
            "AND event_time < {until:DateTime64(3)} ORDER BY event_time DESC, event_uid LIMIT {limit:UInt32} "
            f"SETTINGS max_execution_time = {QUERY_BUDGET_S}")


def files_sql() -> str:
    return (f"SELECT {', '.join(FILE_COLUMNS)} FROM zenplus.host_file_events FINAL "
            "WHERE server_id = {server_id:UUID} AND event_time >= {since:DateTime64(3)} "
            "AND event_time < {until:DateTime64(3)} ORDER BY event_time DESC, event_uid LIMIT {limit:UInt32} "
            f"SETTINGS max_execution_time = {QUERY_BUDGET_S}")


def _scm_cond() -> str:
    return (f"(lower(log_name) = 'system' AND lower(provider) = '{SCM_PROVIDER}' "
            f"AND event_id IN ({', '.join(map(str, SCM_EVENTS))}))")


def _excluded_cond() -> str:
    return " OR ".join(f"(lower(log_name) = '{ch}' AND event_id IN ({', '.join(map(str, ids))}))"
                       for ch, ids in TEXT_EXCLUDED)


def text_excluded(log_name: str, event_id: int) -> bool:
    ch = str(log_name or "").casefold()
    return any(ch == c and event_id in ids for c, ids in TEXT_EXCLUDED)


def events_sql(kind: str) -> str:
    """Windows events (``events``) or Service Control Manager events
    (``services``). The message of an excluded event never leaves ClickHouse,
    and a service row never reads the message at all."""
    if kind == "services":
        cond, message = _scm_cond(), "''"
    else:
        cond = f"NOT {_scm_cond()}"
        message = (f"if({_excluded_cond()}, '', "
                   f"substring(trimBoth(arrayElement(splitByChar('\\n', message), 1)), 1, {EXCERPT_MAX}))")
    return ("SELECT timestamp, received_at, event_uid, log_name, provider, event_id, level, component, "
            f"{message} AS excerpt, fields, clock_skew_s FROM zenplus.host_event_details FINAL "
            "WHERE server_id = {server_id:UUID} AND timestamp >= {since:DateTime64(3)} "
            f"AND timestamp < {{until:DateTime64(3)}} AND {cond} "
            "ORDER BY timestamp DESC, event_uid LIMIT {limit:UInt32} "
            f"SETTINGS max_execution_time = {QUERY_BUDGET_S}")


def execution_row(r: dict, offset: Optional[int]) -> dict:
    image = r.get("image") or ""
    name = r.get("image_name") or image.rsplit("\\", 1)[-1] or "unknown image"
    verb = "Started" if r.get("action") == "start" else "Exited"
    account = r.get("user") or r.get("user_sid") or None
    detail = {"image": image, "parent_image": r.get("parent_image"), "account": account,
              "sha256": r.get("sha256"), "hash_status": r.get("hash_status"), "signature": r.get("signature"),
              "integrity": r.get("integrity"), "pid": r.get("pid") or None, "recorded_by": r.get("source"),
              "exit_status": r.get("exit_status")}
    return _row("executions", time=r.get("event_time"), received_at=r.get("received_at"),
                title=f"{verb} {name}", detail=detail, ref=f"execution:{r.get('event_uid')}", offset=offset)


def file_row(r: dict, offset: Optional[int]) -> dict:
    action = r.get("action") or ""
    path = r.get("path") or ""
    detail = {"action": action, "kind": r.get("kind"), "path": path, "old_path": r.get("old_path"),
              "sha256": r.get("sha256"), "old_sha256": r.get("old_sha256"), "hash_state": r.get("hash_state"),
              "owner": r.get("owner"), "old_owner": r.get("old_owner"), "signature": r.get("signature"),
              "publisher": r.get("publisher"), "transient": True if r.get("transient") else None}
    name = r.get("file_name") or path.rsplit("\\", 1)[-1] or path
    return _row("files", time=r.get("event_time"), received_at=r.get("received_at"),
                title=f"{FILE_ACTIONS.get(action, action.capitalize())} {name}", detail=detail,
                ref=f"file:{r.get('event_uid')}", offset=offset)


def _fields(v: Any) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except ValueError:
            return {}
    return v if isinstance(v, dict) else {}


def event_offset(r: dict, ledger: Optional[int]) -> Optional[int]:
    """The offset stored with the event detail; 0 is also what rows stored
    before migrate-221 hold, so a 0 counts only when the upload ledger
    confirms it (else not measured)."""
    stored = r.get("clock_skew_s")
    if isinstance(stored, int) and not isinstance(stored, bool) and stored != 0:
        return stored
    return ledger


def event_row(r: dict, ledger: Optional[int] = None) -> dict:
    eid = int(r.get("event_id") or 0)
    channel = r.get("log_name") or ""
    excerpt = "" if text_excluded(channel, eid) else str(r.get("excerpt") or "")[:EXCERPT_MAX]
    detail = {"channel": channel, "event_id": eid, "provider": r.get("provider"), "level": r.get("level"),
              "component": r.get("component"), "excerpt": excerpt}
    title = f"{channel} {eid}" + (f" · {r.get('provider')}" if r.get("provider") else "")
    return _row("events", time=r.get("timestamp"), received_at=r.get("received_at"), title=title, detail=detail,
                ref=f"event:{r.get('event_uid')}", offset=event_offset(r, ledger))


def service_row(r: dict, ledger: Optional[int] = None) -> dict:
    eid = int(r.get("event_id") or 0)
    fields = _fields(r.get("fields"))
    keep = {k: str(fields[k])[:128] for k in _SERVICE_FIELDS if fields.get(k)}
    name = keep.get("ServiceName") or keep.get("param1") or r.get("component") or "A service"
    what = SCM_EVENTS.get(eid, "event")
    if eid == 7036 and keep.get("param2"):
        what = f"entered the {keep['param2']} state"
    elif eid == 7040 and keep.get("param2") and keep.get("param3"):
        what = f"start type changed from {keep['param2']} to {keep['param3']}"
    detail = {"service": name, "event_id": eid, "level": r.get("level"), "change": what,
              "start_type": keep.get("StartType"), "account": keep.get("AccountName")}
    return _row("services", time=r.get("timestamp"), received_at=r.get("received_at"),
                title=f"{name} {what}", detail=detail, ref=f"event:{r.get('event_uid')}",
                offset=event_offset(r, ledger))


def software_row(r: dict) -> dict:
    action, subject = r.get("action"), r.get("subject") or ""
    old, new = r.get("old_value"), r.get("new_value")
    if r.get("category") == "os":
        title = f"Operating system changed: {old or '?'} → {new or '?'}"
    elif action == "added":
        title = f"Installed {subject}" + (f" {new}" if new else "")
    elif action == "removed":
        title = f"Removed {subject}" + (f" {old}" if old else "")
    else:
        title = f"Updated {subject}" + (f" {old} → {new}" if old or new else "")
    detail = _fields(r.get("detail"))
    out = {"category": r.get("category"), "action": action, "name": subject, "old_version": old,
           "new_version": new, "vendor": detail.get("vendor"),
           "list_was_cut": True if detail.get("snapshot_truncated") or detail.get("budget_exceeded") else None}
    # The inventory notices a change when it compares two lists: the time is
    # the appliance's, there is no original time on the server.
    return _row("software", time=r.get("observed_at"), received_at=r.get("observed_at"), title=title, detail=out,
                ref=f"software:{r.get('id')}", time_basis="appliance")


def update_row(r: dict) -> dict:
    day = r.get("installed_on")
    stamp = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) if day else None
    kb = r.get("kb") or ""
    detail = {"kb": kb, "title": r.get("title"), "kind": r.get("description"), "installed_by": r.get("installed_by")}
    return _row("updates", time=stamp, received_at=r.get("first_seen"), title=f"Installed {kb}", detail=detail,
                ref=f"update:{kb}", time_basis="date")


def lifecycle_row(r: dict, offset: Optional[int]) -> dict:
    kind = r.get("kind") or ""
    detail = _fields(r.get("detail"))
    out = {"kind": kind, "provider": detail.get("provider"), "event_id": detail.get("event_id"),
           "maintenance": True if r.get("maintenance_suppressed") else None}
    return _row("restarts", time=r.get("event_time"), received_at=r.get("observed_at"),
                title=LIFECYCLE_TITLES.get(kind, kind.replace("_", " ").capitalize()), detail=out,
                ref=f"lifecycle:{r.get('event_uid')}", offset=offset)


def alert_rows(r: dict, since: datetime, until: datetime) -> list[dict]:
    out = []
    meta = _fields(r.get("metadata"))
    detail = {"severity": r.get("severity"), "status": r.get("status"), "rule": r.get("rule_name"),
              "message": str(r.get("message") or "")[:300], "alert_id": str(r.get("id"))}
    for at, verb in ((r.get("triggered_at"), "Alert raised"), (r.get("resolved_at"), "Alert resolved")):
        at = _aware(at)
        if at is None or not since <= at < until:
            continue
        name = r.get("rule_name") or meta.get("metric") or "alert"
        out.append(_row("alerts", time=at, received_at=at, title=f"{verb}: {name}", detail=detail,
                        ref=f"alert:{r.get('id')}:{'raised' if verb == 'Alert raised' else 'resolved'}",
                        time_basis="appliance"))
    return out


def merge(rows: dict[str, list[dict]], limit: int) -> tuple[list[dict], bool]:
    """All rows newest first, cut at ``limit`` (True when cut)."""
    allrows = [r for rs in rows.values() for r in rs]
    allrows.sort(key=lambda r: (r["time"] or "", r["source"], r["ref"]), reverse=True)
    return allrows[:limit], len(allrows) > limit


# ── Availability ────────────────────────────────────────────────────

AGENT_SQL = """
SELECT a.id::text AS agent_id, a.platform, a.capabilities, a.status AS agent_status, a.last_heartbeat_at,
       a.clock_skew_s, a.clock_skew_at,
       COALESCE(p.cardinality_limits, fb.cardinality_limits) AS cardinality_limits,
       COALESCE(p.feature_flags, fb.feature_flags) AS feature_flags,
       COALESCE(p.event_log_filters, fb.event_log_filters) AS event_log_filters
FROM agents a
LEFT JOIN agent_policies p ON p.id = a.policy_id
LEFT JOIN agent_policies fb ON p.id IS NULL
     AND fb.name = CASE WHEN a.platform = 'windows' THEN 'Windows Baseline' ELSE 'Linux Baseline' END
WHERE a.server_id = :id AND a.revoked_at IS NULL
ORDER BY (a.status = 'disabled'), a.last_heartbeat_at DESC NULLS LAST
LIMIT 1
"""


def _json(v: Any, empty: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v or "null") or empty
        except ValueError:
            return empty
    return v if v is not None else empty


def _state(state: str, reason: Optional[str] = None, note: Optional[str] = None) -> dict:
    return {"state": state, "reason": reason, "note": note}


_PHRASE = {"executions": "Process executions", "files": "File changes", "events": "Windows events",
           "services": "Service changes", "updates": "Installed updates"}


def source_states(agent: Optional[dict], server: dict, *, can_view_alerts: bool, now: datetime) -> dict[str, dict]:
    """Per source: available / off / unsupported, with a reason, from what
    the agent announces and its policy says (the store is read later; a read
    failure turns a source unavailable)."""
    from app.services import agent_collection as ac
    from app.services import event_log_policy
    from app.services import file_integrity as fi
    from app.services import patch_inventory as pi
    from app.services import process_executions as px
    from app.services.collection_coverage import HEARTBEAT_LATE_S
    from app.services.windows_event_alerts import DETAILS_CAPABILITY, collects

    out: dict[str, dict] = {}
    caps = [str(c) for c in _json(agent.get("capabilities"), [])] if agent else []
    limits = _json(agent.get("cardinality_limits"), {}) if agent else {}
    flags = _json(agent.get("feature_flags"), {}) if agent else {}
    windows = bool(agent and agent.get("platform") == "windows")
    note = None
    if agent:
        hb = _aware(agent.get("last_heartbeat_at"))
        if hb is None:
            note = "the agent has never reported"
        elif (now - hb).total_seconds() >= HEARTBEAT_LATE_S:
            note = "the agent is offline: what the server recorded since has not arrived"
        elif agent.get("agent_status") == "disabled":
            note = "the agent is disabled"

    def windows_only(label: str) -> Optional[dict]:
        if not agent:
            return _state("unsupported", "no agent on this server")
        if not windows:
            return _state("unsupported", f"{label} are recorded only by Windows agents")
        return None

    for key, mod, version in (("executions", px, "1.17.0"), ("files", fi, "1.19.0")):
        st = windows_only(_PHRASE[key])
        if st is None:
            if mod.CAPABILITY not in caps:
                st = _state("unsupported", f"the agent is older than {version}")
            elif not mod.policy_of(limits)["enabled"]:
                st = _state("off", "off in this server's agent policy")
            else:
                st = _state("available", note=note)
        out[key] = st

    for key in ("events", "services"):
        st = windows_only(_PHRASE[key])
        if st is None:
            if DETAILS_CAPABILITY not in caps:
                st = _state("unsupported", "the agent does not send event details")
            elif ac._flag_off(flags, "events") or flags.get("event_details") is False:
                st = _state("off", "Windows event collection is off in this server's agent policy")
            elif key == "services":
                filters = event_log_policy.config_filters(
                    _json(agent.get("event_log_filters"), []), limits, detailed=True,
                    conditions=event_log_policy.CONDITIONS_CAPABILITY in caps)
                # 7036/7040/7045 are Information events: a filter without that level cannot collect them.
                filters = [f for f in filters if "information" in (f.get("levels") or ["information"])]
                covered = collects(filters, {"channel": "System", "event_ids": list(SCM_COVERAGE_IDS)})
                if covered == "no":
                    st = _state("off", "this server's policy does not collect Service Control Manager events "
                                       "(System 7036, 7040, 7045)")
                elif covered != "yes":
                    st = _state("available", note="; ".join(x for x in (
                        "some service events are collected only at some levels or with conditions", note) if x))
                else:
                    st = _state("available", note=note)
            else:
                st = _state("available", note=note)
        out[key] = st

    if not agent:
        out["software"] = _state("unsupported", "no agent on this server")
    elif ac._flag_off(flags, "inventory"):
        out["software"] = _state("off", "inventory collection is off in this server's agent policy")
    elif server.get("inventory_baselined_at") is None:
        out["software"] = _state("unavailable", "no software inventory reported yet: changes are recorded "
                                                "from the second complete list on")
    else:
        out["software"] = _state("available", note=note)

    st = windows_only(_PHRASE["updates"])
    if st is None:
        if server.get("updates_reported_at") is not None:
            stale = now - _aware(server["updates_reported_at"]) > pi.STALE_AFTER
            st = _state("available", note="; ".join(x for x in (
                "the update list is older than 24 h" if stale else None,
                "the update list was cut at 2,000 entries" if server.get("updates_complete") is False else None,
                note) if x) or None)
        elif pi.CAPABILITY not in caps:
            st = _state("unsupported", "the agent is older than 1.18.0")
        elif not pi.policy_of(limits)["updates"]:
            st = _state("off", "installed updates are off in this server's agent policy")
        else:
            st = _state("unavailable", "no update list reported yet")
    out["updates"] = st

    out["restarts"] = _state("unsupported", "no agent on this server") if not agent else _state("available", note=note)
    out["alerts"] = (_state("available") if can_view_alerts
                     else _state("unavailable", "your role does not include viewing alerts (alerts.view)"))
    return out


# ── Reading ─────────────────────────────────────────────────────────

SERVER_SQL = """
SELECT s.id, s.inventory_baselined_at, us.updates_reported_at, us.updates_complete
FROM servers s LEFT JOIN server_update_status us ON us.server_id = s.id
WHERE s.id = :id
"""


def _ch_read(sid: str, since: datetime, until: datetime, sources: list[str], limit: int) -> dict[str, Any]:
    """Runs in a worker thread: {source: rows (list of dicts) | Exception}."""
    from app.core.database import get_ch_client

    params = {"server_id": sid, "since": since.replace(tzinfo=None), "until": until.replace(tzinfo=None),
              "limit": limit}
    plans = {"executions": executions_sql, "files": files_sql,
             "events": lambda: events_sql("events"), "services": lambda: events_sql("services")}
    out: dict[str, Any] = {}
    client = None
    for key in sources:
        if key not in plans:
            continue
        try:
            client = client or get_ch_client()
            res = client.query(plans[key](), parameters=params)
            out[key] = [dict(zip(res.column_names, row)) for row in res.result_rows]
        except Exception as exc:  # each store answers on its own
            out[key] = exc
    return out


async def _pg_rows(db: AsyncSession, key: str, sid: str, since: datetime, until: datetime, limit: int) -> list[dict]:
    if key == "software":
        sql = ("SELECT id, observed_at, category, action, subject, old_value, new_value, detail "
               "FROM inventory_change_events WHERE asset_kind = 'server' AND asset_id = :sid "
               "AND category IN ('software', 'os') AND observed_at >= :since AND observed_at < :until "
               "ORDER BY observed_at DESC, id DESC LIMIT :limit")
        params = {"sid": sid, "since": since, "until": until, "limit": limit}
    elif key == "updates":
        sql = ("SELECT kb, title, description, installed_on, installed_by, first_seen FROM server_installed_updates "
               "WHERE server_id = :sid AND installed_on >= :d0 AND installed_on <= :d1 "
               "ORDER BY installed_on DESC, kb DESC LIMIT :limit")
        params = {"sid": sid, "d0": since.date(), "d1": until.date(), "limit": limit}
    elif key == "restarts":
        sql = ("SELECT event_uid, kind, event_time, observed_at, maintenance_suppressed, detail "
               "FROM server_lifecycle_events WHERE server_id = :sid AND event_time >= :since AND event_time < :until "
               "ORDER BY event_time DESC, event_uid LIMIT :limit")
        params = {"sid": sid, "since": since, "until": until, "limit": limit}
    elif key == "alerts":
        sql = ("SELECT a.id, a.status, a.severity, a.message, a.triggered_at, a.resolved_at, a.metadata, "
               "r.name AS rule_name FROM alerts a LEFT JOIN alert_rules r ON r.id = a.rule_id "
               "WHERE a.server_id = :sid AND ((a.triggered_at >= :since AND a.triggered_at < :until) "
               "OR (a.resolved_at >= :since AND a.resolved_at < :until)) "
               "ORDER BY GREATEST(a.triggered_at, COALESCE(a.resolved_at, a.triggered_at)) DESC LIMIT :limit")
        params = {"sid": sid, "since": since, "until": until, "limit": limit}
    else:
        return []
    return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


async def _batches(db: AsyncSession, sid: str, stamps: list[datetime]) -> list[tuple[datetime, int]]:
    """The upload ledger entries that may have carried rows stored at
    ``stamps`` (sorted by opening time)."""
    stamps = [_aware(s) for s in stamps if isinstance(s, datetime)]
    if not stamps:
        return []
    rows = (await db.execute(text(
        "SELECT created_at, clock_skew_s FROM agent_host_result_batches "
        "WHERE server_id = :sid AND completed_at IS NOT NULL AND created_at >= :lo AND created_at <= :hi "
        "ORDER BY created_at LIMIT 50000"),
        {"sid": sid, "lo": min(stamps) - timedelta(seconds=BATCH_MATCH_BEFORE_S),
         "hi": max(stamps) + timedelta(seconds=BATCH_MATCH_AFTER_S)})).all()
    return [(_aware(r[0]), int(r[1] or 0)) for r in rows]


async def build(db: AsyncSession, server_id: str, *, since: datetime, until: datetime, sources: list[str],
                limit: int, can_view_alerts: bool, now: Optional[datetime] = None) -> dict:
    """The timeline of one server (the caller checked scope and permission)."""
    import asyncio

    now = now or datetime.now(timezone.utc)
    limit = max(1, min(int(limit), MAX_LIMIT))
    agent = (await db.execute(text(AGENT_SQL), {"id": server_id})).mappings().first()
    agent = dict(agent) if agent else None
    server = dict((await db.execute(text(SERVER_SQL), {"id": server_id})).mappings().first() or {})
    states = source_states(agent, server, can_view_alerts=can_view_alerts, now=now)

    ch_sources = [s for s in sources if s in ("executions", "files", "events", "services")]
    ch = await asyncio.to_thread(_ch_read, server_id, since, until, ch_sources, limit) if ch_sources else {}

    raw: dict[str, list[dict]] = {}
    for key in sources:
        if key == "alerts" and not can_view_alerts:
            raw[key] = []
            continue
        if key in ch_sources:
            got = ch.get(key)
            if isinstance(got, Exception):
                logger.warning("timeline %s query failed: %s", key, type(got).__name__)
                states[key] = _state("unavailable", "the store could not be read")
                raw[key] = []
                continue
            raw[key] = got or []
        else:
            try:
                raw[key] = await _pg_rows(db, key, server_id, since, until, limit)
            except Exception as exc:
                logger.warning("timeline %s query failed: %s", key, type(exc).__name__)
                await db.rollback()
                states[key] = _state("unavailable", "the store could not be read")
                raw[key] = []

    stamps = [r.get("received_at") for k in ("executions", "files", "events", "services") for r in raw.get(k, [])]
    stamps += [r.get("observed_at") for r in raw.get("restarts", [])]
    try:
        batches = await _batches(db, server_id, stamps)
    except Exception as exc:  # no ledger: offsets that need it are "not measured"
        logger.warning("timeline upload ledger query failed: %s", type(exc).__name__)
        await db.rollback()
        batches = []

    rows: dict[str, list[dict]] = {}
    for key, items in raw.items():
        if key == "executions":
            rows[key] = [execution_row(r, batch_offset(r.get("received_at"), batches)) for r in items]
        elif key == "files":
            rows[key] = [file_row(r, batch_offset(r.get("received_at"), batches)) for r in items]
        elif key == "events":
            rows[key] = [event_row(r, batch_offset(r.get("received_at"), batches)) for r in items]
        elif key == "services":
            rows[key] = [service_row(r, batch_offset(r.get("received_at"), batches)) for r in items]
        elif key == "software":
            rows[key] = [software_row(r) for r in items]
        elif key == "updates":
            rows[key] = [update_row(r) for r in items]
        elif key == "restarts":
            rows[key] = [lifecycle_row(r, batch_offset(r.get("observed_at"), batches)) for r in items]
        elif key == "alerts":
            rows[key] = [x for r in items for x in alert_rows(r, since, until)]
    items, cut = merge(rows, limit)
    # A source that filled its own bound has older rows nobody has seen.
    cut = cut or any(len(raw.get(k, [])) >= limit for k in sources)
    shown: dict[str, int] = {}
    for r in items:
        shown[r["source"]] = shown.get(r["source"], 0) + 1

    out_sources = {}
    for key in SOURCES:
        st = states[key]
        entry = {"label": SOURCES[key], **st, "requested": key in sources}
        if key in sources:
            entry["shown"] = shown.get(key, 0)
            # More rows than the per-source bound, or rows cut by the overall limit.
            entry["more"] = len(raw.get(key, [])) >= limit or shown.get(key, 0) < len(rows.get(key, []))
        out_sources[key] = entry

    measured = _aware(agent.get("clock_skew_at")) if agent else None
    server_clock = {"measured_at": _iso(measured), **(clock_fields(agent.get("clock_skew_s"))
                                                        if measured else clock_fields(None))}
    return {"server_id": server_id, "since": _iso(since), "until": _iso(until),
            "hours": round((until - since).total_seconds() / 3600, 2), "limit": limit,
            "clock_flag_s": CLOCK_FLAG_S, "server_clock": server_clock, "sources": out_sources,
            "items": items, "truncated": cut}
