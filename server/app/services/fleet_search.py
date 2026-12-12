"""Fleet search (NemesIIS Phase 3; docs/fleet-search.md, migrate-230).

Up to 10 indicators are looked up across the servers in the caller's scope
(all of them, or chosen by server, tag or group) in what the appliance
already keeps. Every (server, indicator, source) answers on its own:

* ``found``: the source holds a match (hits, first/last seen, one sample);
* ``not_found``: the source was searchable for that server and holds none;
* ``unavailable``: the source cannot answer for that server, with the
  reason: off in the policy, an agent too old, not Windows, nothing
  reported, a list older than its freshness limit, a list cut at its limit
  (when the indicator is not in it), or the store could not be read.

A server's overall answer is found when any source found it, not_found only
when every source answered not_found, otherwise unavailable. Nothing is
inferred from a source that could not answer.

Sources: the process execution record (image path/name, SHA-256, parent,
account), Windows event details (event ID, message text, Sysmon network and
DNS events, Windows Filtering Platform connections), and the inventories
(software, services, running processes, installed updates, scheduled
tasks). File paths, registry keys and SHA-1/MD5 are checked live on the
servers only by an administrator's file check started with the search.

Never searched: command-line text (owner decision for the execution record,
2026-12-10: its filters match image name, account or SHA-256 only), so the
message text search skips process creation (Security 4688/4689, Sysmon 1)
and PowerShell script block/module events (4103/4104), whose text carries
command lines and scripts. Results keep counts, times and a short sample
(image path, service, package, task path, KB, event channel and ID), never
event message text.

Searches and their results are kept for the ``process_executions``
retention days (14 by default) and purged by the file check sweeper.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_INDICATORS = 10
MAX_SERVERS = 2000
MAX_HOURS = 90 * 24
QUERY_BUDGET_S = 20
STATES = ("found", "not_found", "unavailable")

TYPES = {
    "file": "File path or name",
    "sha256": "SHA-256",
    "sha1": "SHA-1",
    "md5": "MD5",
    "process": "Process name",
    "account": "Account",
    "service": "Service",
    "software": "Software",
    "kb": "Installed update (KB)",
    "event_id": "Event ID",
    "event_text": "Event text",
    "ip": "IP address",
    "domain": "Domain",
    "url": "URL",
    "scheduled_task": "Scheduled task",
    "registry": "Registry key",
}

SOURCES = {
    "executions": "Process execution record",
    "events": "Windows events",
    "network_events": "Network events (Sysmon 3/22, 5156)",
    "software": "Software inventory",
    "services": "Services",
    "processes": "Running processes",
    "updates": "Installed updates",
    "scheduled_tasks": "Scheduled tasks",
    "live": "Live check on the server",
}

# Which sources answer which indicator type, in display order.
TYPE_SOURCES = {
    "file": ("executions", "scheduled_tasks", "live"),
    "sha256": ("executions", "live"),
    "sha1": ("live",),
    "md5": ("live",),
    "process": ("executions", "processes"),
    "account": ("executions", "scheduled_tasks"),
    "service": ("services",),
    "software": ("software",),
    "kb": ("updates",),
    "event_id": ("events",),
    "event_text": ("events",),
    "ip": ("network_events",),
    "domain": ("network_events",),
    "url": ("network_events",),
    "scheduled_task": ("scheduled_tasks",),
    "registry": ("live",),
}

INVENTORY_FRESH = {"software": timedelta(hours=24), "services": timedelta(hours=24),
                   "processes": timedelta(hours=1)}
SYSMON = "Microsoft-Windows-Sysmon/Operational"
# Events whose text carries command lines or script text: never text-searched.
TEXT_EXCLUDED = ((("Security",), (4688, 4689)), ((SYSMON,), (1,)),
                 (("Microsoft-Windows-PowerShell/Operational",), (4103, 4104)))
# host_event_details keeps a few channels in their canonical spelling
# (server_event_service.CHANNEL_NAMES: System, Security, ...) and every other
# one in lower case, so channel conditions compare lower(log_name).
_SYSMON_STORED = SYSMON.lower()

_HEX = {"sha256": re.compile(r"^[0-9a-f]{64}$"), "sha1": re.compile(r"^[0-9a-f]{40}$"),
        "md5": re.compile(r"^[0-9a-f]{32}$")}
_DRIVE = re.compile(r"^[A-Za-z]:\\")
_IP = re.compile(r"^[0-9a-fA-F:.]{2,45}$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.)*[A-Za-z0-9_-]{1,63}\.?$")
_EVENT_ID = re.compile(r"^(?:(?P<channel>[^:]{1,128}):)?(?P<id>\d{1,5})$")
_KB = re.compile(r"^(?:KB)?(\d{6,8})$", re.IGNORECASE)


class SearchError(ValueError):
    pass


# ── Indicators ──────────────────────────────────────────────────────

def _clean(v: Any, n: int = 512) -> str:
    if not isinstance(v, str):
        raise SearchError("Indicator values must be text")
    v = v.strip()
    if not v or len(v) > n or any(ord(c) < 32 for c in v):
        raise SearchError(f"Indicator value empty, too long or with control characters: {v[:60]}")
    return v


def validated_indicators(raw: Any) -> list[dict]:
    """[{"type", "value"}] normalised; 1-10, no duplicates."""
    from app.services import file_checks
    if not isinstance(raw, list) or not raw:
        raise SearchError("Give 1 to 10 indicators")
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("type") not in TYPES:
            raise SearchError(f"Indicator type must be one of {', '.join(TYPES)}")
        kind, value = item["type"], _clean(item.get("value"))
        if kind in _HEX:
            value = value.lower()
            if not _HEX[kind].match(value):
                raise SearchError(f"Not a {TYPES[kind]}: {value[:70]}")
        elif kind == "file":
            if _DRIVE.match(value):
                try:
                    value = file_checks.validated_paths([value])[0]
                except file_checks.FileCheckError as exc:
                    raise SearchError(str(exc)) from exc
            elif "\\" in value or "/" in value or any(c in value for c in ':"<>|'):
                raise SearchError(f"A file is a full local path (C:\\...) or a file name: {value[:80]}")
        elif kind == "registry":
            try:
                value = file_checks.registry_label(file_checks.validated_registry([value])[0])
            except file_checks.FileCheckError as exc:
                raise SearchError(str(exc)) from exc
        elif kind == "kb":
            m = _KB.match(value)
            if not m:
                raise SearchError(f"Not a KB number: {value[:40]}")
            value = f"KB{m.group(1)}"
        elif kind == "event_id":
            m = _EVENT_ID.match(value)
            if not m or not 0 < int(m.group("id")) <= 65535:
                raise SearchError("An event ID is a number, optionally after its channel (Security:4625)")
        elif kind == "event_text":
            if len(value) < 3 or len(value) > 200:
                raise SearchError("Event text must be 3 to 200 characters")
        elif kind == "ip":
            import ipaddress
            try:
                value = str(ipaddress.ip_address(value))
            except ValueError as exc:
                raise SearchError(f"Not an IP address: {value[:60]}") from exc
        elif kind in ("domain", "url"):
            host = value
            if kind == "url":
                parts = urlsplit(value if "://" in value else f"http://{value}")
                host = parts.hostname or ""
            host = host.lower().rstrip(".")
            if not _DOMAIN.match(host) or "." not in host:
                raise SearchError(f"Not a domain name or URL: {value[:80]}")
            if kind == "domain":
                value = host
        entry = {"type": kind, "value": value}
        if entry not in out:
            out.append(entry)
    if len(out) > MAX_INDICATORS:
        raise SearchError(f"At most {MAX_INDICATORS} indicators per search")
    return out


def url_host(value: str) -> str:
    parts = urlsplit(value if "://" in value else f"http://{value}")
    return (parts.hostname or "").lower().rstrip(".")


def _like(value: str) -> str:
    """A file name/path with * and ? as an SQL LIKE pattern (lower case)."""
    out = value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return out.replace("*", "%").replace("?", "_")


def _has_wildcard(value: str) -> bool:
    return "*" in value or "?" in value


def _base(path: str) -> str:
    return path.rsplit("\\", 1)[-1]


# ── Answers ─────────────────────────────────────────────────────────

def answer(state: str, *, reason: Optional[str] = None, hits: Optional[int] = None, first=None, last=None,
           sample: Optional[str] = None) -> dict:
    return {"state": state, "reason": (reason or None) and reason[:200], "hits": hits,
            "first_seen": first, "last_seen": last, "sample": (sample or None) and str(sample)[:512]}


def overall(states: list[str]) -> str:
    if "found" in states:
        return "found"
    if states and all(s == "not_found" for s in states):
        return "not_found"
    if "pending" in states:
        return "pending"
    return "unavailable"


def _aware(ts) -> Optional[datetime]:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _iso(ts) -> Optional[str]:
    ts = _aware(ts)
    return ts.isoformat() if ts else None


def _caps(v: Any) -> list[str]:
    if isinstance(v, str):
        try:
            v = json.loads(v or "[]")
        except ValueError:
            return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _obj(v: Any) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except ValueError:
            return {}
    return v if isinstance(v, dict) else {}


# ── Availability per server and source ──────────────────────────────

_SERVER_SQL = """
SELECT s.id::text AS server_id, COALESCE(s.display_name, s.hostname) AS server_name, s.os_type,
       s.software_truncated, a.id::text AS agent_id, a.platform, a.capabilities, a.status AS agent_status,
       a.last_heartbeat_at, a.collection_status, a.process_execution_status, a.process_execution_status_at,
       COALESCE(p.cardinality_limits, fb.cardinality_limits) AS cardinality_limits,
       COALESCE(p.feature_flags, fb.feature_flags) AS feature_flags,
       COALESCE(p.event_log_filters, fb.event_log_filters) AS event_log_filters,
       COALESCE(p.metric_interval_s, fb.metric_interval_s) AS metric_interval_s,
       COALESCE(p.upload_interval_s, fb.upload_interval_s) AS upload_interval_s,
       us.updates_reported_at, us.updates_complete, us.tasks_reported_at, us.tasks_complete,
       (SELECT MAX(updated_at) FROM server_software_inventory x WHERE x.server_id = s.id) AS software_at,
       (SELECT MAX(updated_at) FROM server_service_inventory x WHERE x.server_id = s.id) AS services_at,
       (SELECT MAX(updated_at) FROM server_process_inventory x WHERE x.server_id = s.id) AS processes_at
FROM servers s
LEFT JOIN LATERAL (SELECT * FROM agents x WHERE x.server_id = s.id AND x.revoked_at IS NULL
                   ORDER BY (x.status = 'disabled'), x.last_heartbeat_at DESC NULLS LAST LIMIT 1) a ON TRUE
LEFT JOIN agent_policies p ON p.id = a.policy_id
LEFT JOIN agent_policies fb ON p.id IS NULL
     AND fb.name = CASE WHEN a.platform = 'windows' THEN 'Windows Baseline' ELSE 'Linux Baseline' END
LEFT JOIN server_update_status us ON us.server_id = s.id
WHERE s.id = ANY(CAST(:ids AS uuid[]))
"""


def _offline(srv: dict, now: datetime) -> Optional[str]:
    from app.services.collection_coverage import HEARTBEAT_LATE_S, _ago
    hb = _aware(srv.get("last_heartbeat_at"))
    if hb is None:
        return "the agent has never reported"
    age = (now - hb).total_seconds()
    if age >= HEARTBEAT_LATE_S:
        return f"the agent is offline (silent for {_ago(age)}); what it saw since has not arrived"
    return None


def _event_collection(srv: dict, now: datetime, since: Optional[datetime]) -> Optional[str]:
    """Why Windows event details cannot show that an event is absent, or None."""
    from app.services import agent_collection as ac
    from app.services.windows_event_alerts import DETAILS_CAPABILITY

    if DETAILS_CAPABILITY not in _caps(srv.get("capabilities")):
        return "the agent does not send event details"
    flags = _obj(srv.get("feature_flags"))
    if ac._flag_off(flags, "events") or flags.get("event_details") is False:
        return "Windows event collection is off in this server's policy"
    offline = _offline(srv, now)
    if offline:
        return offline
    policy = {k: srv.get(k) for k in ("feature_flags", "cardinality_limits", "metric_interval_s", "upload_interval_s")}
    entry = next(e for e in ac.assess(srv.get("_collectors") or {}, policy, srv.get("last_heartbeat_at"), now)
                 if e["collector"] == "events")
    if entry["state"] == "error":
        return f"event collection reports an error ({entry['error']})"[:200]
    if entry["state"] == "none":
        return "no Windows events received from this server"
    if entry["state"] == "late":
        return ac.reason(entry, now)
    last = _aware(srv.get("_collectors", {}).get("events", {}).get("last_received_at"))
    if since is not None and (last is None or last < since):
        return "no Windows events received from this server in the window"
    return None


def _event_filters(srv: dict) -> list[dict]:
    from app.services import event_log_policy
    filters = srv.get("event_log_filters")
    if isinstance(filters, str):
        try:
            filters = json.loads(filters or "[]")
        except ValueError:
            filters = []
    return event_log_policy.config_filters(
        filters if isinstance(filters, list) else [], _obj(srv.get("cardinality_limits")), detailed=True,
        conditions=event_log_policy.CONDITIONS_CAPABILITY in _caps(srv.get("capabilities")))


def source_gate(source: str, srv: dict, now: datetime, ind: Optional[dict] = None,
                since: Optional[datetime] = None) -> tuple[Optional[str], Optional[str]]:
    """(why the source cannot answer for this server, a note that holds only
    when the indicator is not found). Both None: searchable. A source only
    answers "not found" while it was demonstrably collecting: an offline
    agent, a collector that reports an error, is late or delivered nothing in
    the window, or a policy that does not collect the event cannot prove
    absence (``since`` is the window start, aware)."""
    from app.services import collection_coverage as cc
    from app.services import patch_inventory as pi
    from app.services import process_executions as px
    from app.services.windows_event_alerts import COVERAGE_LABELS, collects

    windows = srv.get("platform") == "windows"
    if source in ("executions", "events", "network_events"):
        if not srv.get("agent_id"):
            return "no agent", None
        if not windows:
            return "not a Windows agent", None
        if srv.get("agent_status") == "disabled":
            return "the agent is disabled", None
    if source == "executions":
        if px.CAPABILITY not in _caps(srv.get("capabilities")):
            return "the agent is older than 1.17.0 (no execution record)", None
        if not px.policy_of(_obj(srv.get("cardinality_limits")))["enabled"]:
            return "the execution record is off in this server's policy", None
        offline = _offline(srv, now)
        if offline:
            return offline, None
        health = cc.executions_cell(srv, _obj(srv.get("collection_status")), now)
        if health["state"] in ("error", "late", "unknown"):
            return f"the execution record is not collecting ({health['detail']})"[:200], None
        if health["state"] == "warning":
            return None, f"the execution record is incomplete ({health['detail']})"[:160]
        return None, None
    if source in ("events", "network_events"):
        why = _event_collection(srv, now, since)
        if why:
            return why, None
        if source == "events" and ind and ind.get("type") == "event_id":
            m = _EVENT_ID.match(ind["value"])
            if m and m.group("channel"):
                channel, eid = m.group("channel").strip(), int(m.group("id"))
                covered = collects(_event_filters(srv), {"channel": channel, "event_ids": [eid]})
                if covered == "no":
                    return f"this server's policy does not collect {channel} {eid}", None
                if covered != "yes":
                    return None, COVERAGE_LABELS[covered]
        return None, None
    if source in ("software", "services", "processes"):
        at = _aware(srv.get(f"{source}_at"))
        if at is None:
            return f"no {SOURCES[source].lower()} reported", None
        limit = INVENTORY_FRESH[source]
        if now - at > limit:
            return f"the {SOURCES[source].lower()} list is older than {int(limit.total_seconds() // 3600)} h", None
        if source == "software" and srv.get("software_truncated"):
            return None, "the software list was cut at its limit"
        return None, None
    if source in ("updates", "scheduled_tasks"):
        key = "updates" if source == "updates" else "scheduled_tasks"
        at_col, complete_col = (("updates_reported_at", "updates_complete") if source == "updates"
                                else ("tasks_reported_at", "tasks_complete"))
        at = _aware(srv.get(at_col))
        if at is None:
            if not windows and srv.get("agent_id"):
                return "not a Windows agent", None
            if pi.CAPABILITY not in _caps(srv.get("capabilities")):
                return "no list reported (agent older than 1.18.0)", None
            if not pi.policy_of(_obj(srv.get("cardinality_limits")))[key]:
                return f"{SOURCES[source].lower()} are off in this server's policy", None
            return f"no {SOURCES[source].lower()} list reported yet", None
        if now - at > pi.STALE_AFTER:
            return f"the {SOURCES[source].lower()} list is older than 24 h", None
        if srv.get(complete_col) is False:
            return None, f"the {SOURCES[source].lower()} list was cut at 2,000 entries"
        return None, None
    return "not a searchable source", None


# ── Postgres sources ────────────────────────────────────────────────

def _pg_query(source: str, ind: dict) -> Optional[tuple[str, dict]]:
    """(SQL returning server_id, hits, sample[, first, last]) or None when
    the source does not answer this indicator."""
    kind, v = ind["type"], ind["value"]
    if source == "software" and kind == "software":
        return ("SELECT server_id::text, COUNT(*) AS hits, MIN(package_name || COALESCE(' ' || version, '')) AS sample "
                "FROM server_software_inventory WHERE server_id = ANY(CAST(:ids AS uuid[])) "
                "AND package_name ILIKE :p ESCAPE '\\' GROUP BY server_id", {"p": f"%{_like(v)}%"})
    if source == "services" and kind == "service":
        return ("SELECT server_id::text, COUNT(*) AS hits, MIN(service_name || COALESCE(' (' || state || ')', '')) "
                "AS sample FROM server_service_inventory WHERE server_id = ANY(CAST(:ids AS uuid[])) "
                "AND (lower(service_name) = lower(:v) OR lower(display_name) = lower(:v) "
                "OR service_name ILIKE :p ESCAPE '\\' OR display_name ILIKE :p ESCAPE '\\') GROUP BY server_id",
                {"v": v, "p": f"%{_like(v)}%"})
    if source == "processes" and kind == "process":
        name = v.lower()
        names = [name, name[:-4]] if name.endswith(".exe") else [name, name + ".exe"]
        return ("SELECT server_id::text, COUNT(*) AS hits, MIN(name) AS sample FROM server_process_inventory "
                "WHERE server_id = ANY(CAST(:ids AS uuid[])) AND lower(name) = ANY(CAST(:names AS text[])) "
                "GROUP BY server_id", {"names": names})
    if source == "updates" and kind == "kb":
        return ("SELECT server_id::text, COUNT(*) AS hits, MIN(kb || COALESCE(' ' || installed_on::text, '')) AS sample "
                "FROM server_installed_updates WHERE server_id = ANY(CAST(:ids AS uuid[])) AND upper(kb) = :v "
                "GROUP BY server_id", {"v": v.upper()})
    if source == "scheduled_tasks":
        base = ("SELECT server_id::text, COUNT(*) AS hits, MIN(path) AS sample FROM server_scheduled_tasks t "
                "WHERE server_id = ANY(CAST(:ids AS uuid[])) AND ")
        if kind == "scheduled_task":
            return base + "path ILIKE :p ESCAPE '\\' GROUP BY server_id", {"p": f"%{_like(v)}%"}
        if kind == "account":
            return (base + "(lower(run_as) = lower(:v) OR lower(run_as) LIKE '%\\' || lower(:v)) GROUP BY server_id",
                    {"v": v})
        if kind == "file":
            if _DRIVE.match(v):
                cond = "lower(i.v) LIKE :p ESCAPE '\\'" if _has_wildcard(v) else "lower(i.v) = lower(:v)"
                params = {"p": _like(v), "v": v}
            else:
                cond = "lower(i.v) LIKE :p ESCAPE '\\'"
                params = {"p": "%\\\\" + _like(v)}
            return (base + f"EXISTS (SELECT 1 FROM jsonb_array_elements_text(t.images) i(v) WHERE {cond}) "
                    "GROUP BY server_id", params)
    return None


# ── ClickHouse sources ──────────────────────────────────────────────

def _ch_query(source: str, ind: dict) -> Optional[tuple[str, str, dict]]:
    """(table, condition, params) for the source and indicator, or None."""
    kind, v = ind["type"], ind["value"]
    if source == "executions":
        if kind == "file":
            col = "image" if _DRIVE.match(v) else "image_name"
            if _has_wildcard(v):
                return "host_process_executions", f"lower({col}) LIKE {{p:String}}", {"p": _like(v)}
            return "host_process_executions", f"lower({col}) = {{v:String}}", {"v": v.lower()}
        if kind == "sha256":
            return "host_process_executions", "sha256 = {v:String}", {"v": v}
        if kind == "process":
            return ("host_process_executions",
                    "(lower(image_name) = {v:String} OR endsWith(lower(parent_image), {sv:String}))",
                    {"v": v.lower(), "sv": "\\" + v.lower()})
        if kind == "account":
            return ("host_process_executions",
                    "(lower(user) = {v:String} OR endsWith(lower(user), {sv:String}) OR user_sid = {raw:String})",
                    {"v": v.lower(), "sv": "\\" + v.lower(), "raw": v})
    if source == "events":
        if kind == "event_id":
            m = _EVENT_ID.match(v)
            cond, params = "event_id = {id:UInt32}", {"id": int(m.group("id"))}
            if m.group("channel"):
                cond += " AND lower(log_name) = {ch:String}"
                params["ch"] = m.group("channel").strip().lower()
            return "host_event_details", cond, params
        if kind == "event_text":
            excluded = " AND ".join(
                f"NOT (lower(log_name) IN ({', '.join(repr(c.lower()) for c in chans)}) "
                f"AND event_id IN ({', '.join(map(str, ids))}))"
                for chans, ids in TEXT_EXCLUDED)
            return "host_event_details", f"positionCaseInsensitive(message, {{v:String}}) > 0 AND {excluded}", {"v": v}
    if source == "network_events":
        if kind == "ip":
            return ("host_event_details",
                    f"((lower(log_name) = '{_SYSMON_STORED}' AND event_id = 3 AND (JSONExtractString(fields, 'DestinationIp') = {{v:String}} "
                    "OR JSONExtractString(fields, 'SourceIp') = {v:String})) OR (lower(log_name) = 'security' AND event_id = 5156 "
                    "AND (JSONExtractString(fields, 'DestAddress') = {v:String} "
                    "OR JSONExtractString(fields, 'SourceAddress') = {v:String})))", {"v": v})
        if kind in ("domain", "url"):
            host = v if kind == "domain" else url_host(v)
            return ("host_event_details",
                    f"(lower(log_name) = '{_SYSMON_STORED}' AND event_id = 22 AND (lower(JSONExtractString(fields, 'QueryName')) = {{v:String}} "
                    "OR endsWith(lower(JSONExtractString(fields, 'QueryName')), {sv:String})))",
                    {"v": host, "sv": "." + host})
    return None


def _ch_present_cond(kind: str) -> str:
    """Events that must exist for a network indicator to be searchable."""
    if kind == "ip":
        return f"((lower(log_name) = '{_SYSMON_STORED}' AND event_id = 3) OR (lower(log_name) = 'security' AND event_id = 5156))"
    return f"(lower(log_name) = '{_SYSMON_STORED}' AND event_id = 22)"


_SAMPLE = {"host_process_executions": "argMax(image, event_time)",
           "host_event_details": "argMax(concat(log_name, ' ', toString(event_id), ' ', provider), timestamp)"}
_TIME = {"host_process_executions": "event_time", "host_event_details": "timestamp"}


def ch_sql(table: str, cond: str) -> str:
    t = _TIME[table]
    uid = "event_uid"
    return (f"SELECT toString(server_id) AS server_key, uniqExact({uid}) AS hits, min({t}) AS first, max({t}) AS last, "
            f"{_SAMPLE[table]} AS sample FROM zenplus.{table} "
            f"WHERE server_id IN {{ids:Array(UUID)}} AND {t} >= {{since:DateTime64(3)}} AND {cond} "
            f"GROUP BY server_id SETTINGS max_execution_time = {QUERY_BUDGET_S}")


def present_sql(kind: str) -> str:
    return ("SELECT toString(server_id) AS server_key, count() AS n FROM zenplus.host_event_details "
            "WHERE server_id IN {ids:Array(UUID)} AND timestamp >= {since:DateTime64(3)} AND "
            f"{_ch_present_cond(kind)} GROUP BY server_id SETTINGS max_execution_time = {QUERY_BUDGET_S}")


# ── Servers ─────────────────────────────────────────────────────────

async def max_hours(db: AsyncSession) -> int:
    from app.services import file_checks
    return min(MAX_HOURS, await file_checks.retention_days(db) * 24)


async def resolve_servers(db: AsyncSession, *, server_ids: list[str], tags: list[str], group_ids: list[str],
                          visible: Optional[list[str]]) -> list[dict]:
    """The chosen servers (as a file check chooses them), or every server in
    the caller's scope when nothing is chosen; at most MAX_SERVERS."""
    from app.services import file_checks
    try:
        if server_ids or tags or group_ids:
            rows = await file_checks.resolve_servers(db, server_ids=list(dict.fromkeys(server_ids)), tags=tags,
                                                     group_ids=group_ids, visible=visible)
        else:
            from app.services import inventory_query as iq
            rows = [dict(r) for r in (await db.execute(text(
                f"SELECT s.id AS server_id FROM servers s WHERE {iq._scope_pred('s.tags', visible)} LIMIT :cap"),
                {**iq._scope_params(visible), "cap": MAX_SERVERS + 1})).mappings().all()]
    except file_checks.FileCheckError as exc:
        raise SearchError(str(exc)) from exc
    if not rows:
        raise SearchError("No server matches")
    if len(rows) > MAX_SERVERS:
        raise SearchError(f"The selection matches more than {MAX_SERVERS} servers; narrow it")
    return [{"server_id": str(r["server_id"])} for r in rows]


# ── Running a search ────────────────────────────────────────────────

async def run(db: AsyncSession, *, servers: list[dict], indicators: list[dict], hours: int,
              ch=None, now: Optional[datetime] = None) -> list[dict]:
    """Result rows {server_id, indicator, source, state, reason, hits,
    first_seen, last_seen, sample} for every server, indicator and source
    except the live check (read from its file check when loaded)."""
    from app.core.database import ThreadedClickHouse

    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours)).replace(tzinfo=None)
    ids = [s["server_id"] for s in servers]
    detail = {r["server_id"]: dict(r) for r in (await db.execute(
        text(_SERVER_SQL), {"ids": ids})).mappings().all()}
    from app.services import agent_collection

    states = await agent_collection.load_states(db, ids)
    for sid, srv in detail.items():
        srv["_collectors"] = states.get(sid, {})
    window_start = now - timedelta(hours=hours)
    ch = ch or ThreadedClickHouse()
    rows: list[dict] = []
    present_cache: dict[str, Any] = {}

    async def ch_rows(sql: str, params: dict) -> Any:
        res = await ch.query(sql, parameters={"ids": ids, "since": since, **params})
        return {str(r[0]): r for r in res.result_rows}

    for i, ind in enumerate(indicators):
        for source in TYPE_SOURCES[ind["type"]]:
            if source == "live":
                continue
            found: dict[str, Any] = {}
            failure: Optional[str] = None
            present: Optional[set] = None
            try:
                pg = _pg_query(source, ind)
                if pg is not None:
                    found = {str(r[0]): (r[1], None, None, r[2]) for r in (await db.execute(
                        text(pg[0]), {"ids": ids, **pg[1]})).all()}
                else:
                    table, cond, params = _ch_query(source, ind)
                    got = await ch_rows(ch_sql(table, cond), params)
                    found = {k: (r[1], r[2], r[3], r[4]) for k, r in got.items()}
                    if source == "network_events":
                        key = "ip" if ind["type"] == "ip" else "dns"
                        if key not in present_cache:
                            present_cache[key] = set(await ch_rows(present_sql(ind["type"]), {}))
                        present = present_cache[key]
            except Exception as exc:  # one source failing never fails the search
                logger.warning("fleet search source %s failed: %s", source, exc)
                failure = "the store could not be searched; try again"
            for sid in ids:
                srv = detail.get(sid) or {}
                why, note = source_gate(source, srv, now, ind, window_start)
                hit = found.get(sid)
                if failure:
                    a = answer("unavailable", reason=failure)
                elif hit:
                    # What the appliance holds stays a find, even when the source can no
                    # longer answer (collection turned off, agent offline, stale list).
                    hits, first, last, sample = hit
                    a = answer("found", reason=why and f"recorded earlier; now {why}", hits=int(hits),
                               first=_iso(first), last=_iso(last), sample=sample)
                elif why:
                    a = answer("unavailable", reason=why)
                elif note:
                    a = answer("unavailable", reason=f"{note}; the indicator may be in the part left out")
                elif present is not None and sid not in present:
                    a = answer("unavailable", reason=(
                        "no Sysmon network (3) or Windows Filtering Platform (5156) events collected in the window"
                        if ind["type"] == "ip" else "no Sysmon DNS query (22) events collected in the window"))
                else:
                    a = answer("not_found")
                rows.append({"server_id": sid, "indicator": i, "source": source, **a})
    return rows


async def store(db: AsyncSession, *, user, name: Optional[str], indicators: list[dict], selection: dict,
                hours: int, reason: Optional[str], servers: list[dict], rows: list[dict],
                file_check_id: Optional[str]) -> str:
    sid = await db.scalar(text(
        "INSERT INTO fleet_searches (requested_by, requested_name, name, indicators, selection, hours, reason, "
        "server_count, file_check_id) VALUES ((SELECT id FROM users WHERE id = :uid), :uname, :name, "
        "CAST(:ind AS jsonb), CAST(:sel AS jsonb), :hours, :reason, :n, CAST(:fc AS uuid)) RETURNING id"),
        {"uid": getattr(user, "id", None), "uname": getattr(user, "username", None),
         "name": (name or "").strip()[:120] or None, "ind": json.dumps(indicators), "sel": json.dumps(selection),
         "hours": hours, "reason": (reason or "").strip()[:500] or None, "n": len(servers), "fc": file_check_id})
    if rows:
        await db.execute(text(
            """INSERT INTO fleet_search_results (search_id, server_id, indicator, source, state, reason, hits,
                                                 first_seen, last_seen, sample)
               SELECT CAST(:id AS uuid), x.server_id, x.indicator, x.source, x.state, x.reason, x.hits,
                      x.first_seen, x.last_seen, x.sample
               FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS x(server_id uuid, indicator smallint, source text,
                    state text, reason text, hits integer, first_seen timestamptz, last_seen timestamptz,
                    sample text)"""), {"id": str(sid), "rows": json.dumps(rows)})
    return str(sid)


def _live_answers(ind: dict, target: Optional[dict]) -> dict:
    """The live source's answer for one indicator from its file check."""
    from app.services import file_checks
    if target is None:
        return answer("unavailable", reason="not part of the live check")
    if target["state"] == "pending":
        return {**answer("unavailable", reason="waiting for the server's answer"), "state": "pending"}
    if target["state"] != "answered":
        return answer("unavailable", reason=target.get("reason") or "the server did not answer")
    kind, v = ind["type"], ind["value"]
    if kind == "file" and _DRIVE.match(v):
        f = next((x for x in target["files"] if x["path"].lower() == v.lower()), None)
        if not f:
            return answer("unavailable", reason="not answered by the agent")
        if f["state"] in ("found", "not_found"):
            matches = f.get("matches") or []
            sample = (matches[0]["path"] if matches else f["path"]) if f["state"] == "found" else None
            return answer(f["state"], hits=(len([m for m in matches if m["state"] == "found"]) or 1)
                          if f["state"] == "found" else None, last=f.get("checked_at"), sample=sample)
        return answer("unavailable", reason=f.get("reason") or "could not be checked")
    if kind == "registry":
        r = next((x for x in target.get("registry") or [] if file_checks.registry_label(x) == v), None)
        if not r:
            return answer("unavailable", reason="not answered by the agent")
        if r["state"] in ("found", "not_found"):
            return answer(r["state"], last=r.get("checked_at"), sample=r["key"] if r["state"] == "found" else None)
        return answer("unavailable", reason=r.get("reason") or "could not be checked")
    if kind in ("sha256", "sha1", "md5"):
        files = []
        for f in target["files"]:
            files += (f.get("matches") or []) if "matches" in f else [f]
        hit = next((f for f in files if f.get(kind) == v), None)
        if hit:
            return answer("found", hits=1, last=hit.get("checked_at"), sample=hit["path"])
        if not target["files"]:
            return answer("unavailable", reason="no file path in the live check to hash")
        if all(f["state"] == "not_found" or (f["state"] == "found" and (f.get("kind") != "file" or f.get(kind)))
               for f in files):
            return answer("not_found")
        return answer("unavailable", reason="not every checked file could be hashed")
    return answer("unavailable", reason="checked only by a live check")


def live_plan(indicators: list[dict]) -> dict:
    """What a live check would ask: full paths (wildcards allowed), registry
    keys, and hashes to match within those paths."""
    paths = [i["value"] for i in indicators if i["type"] == "file" and _DRIVE.match(i["value"])]
    registry = []
    for i in indicators:
        if i["type"] == "registry":
            key, _, rest = i["value"].partition(" [")
            registry.append({"key": key, **({"value": rest[:-1]} if rest else {})})
    hashes = [i["value"] for i in indicators if i["type"] in _HEX]
    return {"paths": paths, "registry": registry, "match_hashes": hashes if paths else []}


async def load(db: AsyncSession, search_id: str, *, visible: Optional[list[str]]) -> Optional[dict]:
    from app.core import scoping
    from app.services import file_checks

    head = (await db.execute(text(
        "SELECT id, requested_name, name, indicators, selection, hours, reason, server_count, file_check_id, "
        "created_at FROM fleet_searches WHERE id = :id"), {"id": search_id})).mappings().first()
    if not head:
        return None
    indicators = head["indicators"] if isinstance(head["indicators"], list) else json.loads(head["indicators"])
    rows = (await db.execute(text(
        "SELECT r.server_id::text AS server_id, COALESCE(s.display_name, s.hostname) AS server_name, s.tags, "
        "r.indicator, r.source, r.state, r.reason, r.hits, r.first_seen, r.last_seen, r.sample "
        "FROM fleet_search_results r JOIN servers s ON s.id = r.server_id WHERE r.search_id = :id"),
        {"id": search_id})).mappings().all()
    live = None
    if head["file_check_id"]:
        live = await file_checks.load(db, str(head["file_check_id"]), visible=visible)
    live_targets = {t["server_id"]: t for t in (live or {}).get("targets", [])}
    servers: dict[str, dict] = {}
    for r in rows:
        if not scoping.entity_visible(r["tags"], visible):
            continue
        srv = servers.setdefault(r["server_id"], {"server_id": r["server_id"], "server_name": r["server_name"],
                                                  "indicators": [dict(sources={}) for _ in indicators]})
        srv["indicators"][r["indicator"]]["sources"][r["source"]] = answer(
            r["state"], reason=r["reason"], hits=r["hits"], first=_iso(r["first_seen"]), last=_iso(r["last_seen"]),
            sample=r["sample"])
    if head["file_check_id"]:
        for t in live_targets.values():
            servers.setdefault(t["server_id"], {"server_id": t["server_id"], "server_name": t["server_name"],
                                                "indicators": [dict(sources={}) for _ in indicators]})
    for sid, srv in servers.items():
        for i, ind in enumerate(indicators):
            sources = srv["indicators"][i]["sources"]
            if "live" in TYPE_SOURCES[ind["type"]]:
                if head["file_check_id"]:
                    sources["live"] = _live_answers(ind, live_targets.get(sid))
                else:
                    sources["live"] = answer("unavailable", reason="no live check was run with this search")
            srv["indicators"][i]["state"] = overall([a["state"] for a in sources.values()])
    ordered = sorted(servers.values(), key=lambda s: (s["server_name"] or "").lower())
    summary = [{"found": 0, "not_found": 0, "unavailable": 0, "pending": 0} for _ in indicators]
    for srv in ordered:
        for i, x in enumerate(srv["indicators"]):
            summary[i][x["state"]] += 1
    return {"id": str(head["id"]), "name": head["name"], "requested_by": head["requested_name"],
            "indicators": indicators, "selection": head["selection"], "hours": head["hours"], "reason": head["reason"],
            "server_count": head["server_count"], "file_check_id": str(head["file_check_id"]) if head["file_check_id"] else None,
            "created_at": head["created_at"].isoformat(), "summary": summary, "servers": ordered,
            "sources": {k: SOURCES[k] for k in SOURCES}}


async def recent(db: AsyncSession, *, limit: int = 30) -> list[dict]:
    rows = (await db.execute(text(
        "SELECT id::text, name, requested_name, indicators, server_count, hours, file_check_id, created_at "
        "FROM fleet_searches ORDER BY created_at DESC LIMIT :n"), {"n": limit})).mappings().all()
    return [{"id": r["id"], "name": r["name"], "requested_by": r["requested_name"],
             "indicators": r["indicators"] if isinstance(r["indicators"], list) else json.loads(r["indicators"]),
             "server_count": r["server_count"], "hours": r["hours"], "live": bool(r["file_check_id"]),
             "created_at": r["created_at"].isoformat()} for r in rows]
