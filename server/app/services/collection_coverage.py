"""Collection coverage: per server and module, is the agent's data arriving?

NemesIIS response plan, Phase 1 part 2 (docs/collection-coverage.md). Phase 0
(``agent_collection``) judges the five data collectors from the batches that
arrive. This adds what only the agent knows, reported in its heartbeat by
agents 1.15.0+ (capability ``collection_status_v1``):

* per collector: last run, last success, last error and duration;
* data it lost before delivery (payload too large, spool full, pruned unsent,
  quarantined), counted instead of only logged (D9);
* event channels that do not exist on the host (D8);
* Windows prerequisites of the security events (process creation auditing,
  command line in 4688, Sysmon, PowerShell script block logging), read only;
* the time source and whether the clock is synchronized.

``validate_status`` bounds the block; ``record_status`` stores it on the agent
row and writes one ``agent_data_losses`` row per kind whose counter grew
(migrate-223); ``coverage`` builds the Collection coverage page: one row per
agent server, one cell per module, each with one state:

``ok`` · ``warning`` · ``late`` · ``error`` · ``off`` (turned off in the
policy) · ``unsupported`` (this agent version cannot report it) · ``never``
(nothing received yet) · ``unknown`` (cannot be established) · ``na`` (does
not apply to the platform). A state that cannot be established is unknown,
never ok.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import agent_collection

logger = logging.getLogger("zenplus.collection_coverage")

CAPABILITY = "collection_status_v1"

STATES = ("ok", "warning", "late", "error", "off", "unsupported", "never", "unknown", "na")
STATE_LABELS = {
    "ok": "OK", "warning": "Attention", "late": "Late", "error": "Error", "off": "Off in policy",
    "unsupported": "Not supported by this agent", "never": "Never received", "unknown": "Unknown",
    "na": "Not applicable",
}
PROBLEM_STATES = frozenset({"error", "late"})

MODULES = ("heartbeat", "enrolment", "version", "policy", "metrics", "processes", "events",
           "services", "inventory", "patches", "executions", "file_integrity", "clock", "prerequisites",
           "data_loss")
MODULE_LABELS = {
    "heartbeat": "Heartbeat", "enrolment": "Enrolment", "version": "Agent version", "policy": "Policy applied",
    "metrics": "Performance metrics", "processes": "Processes", "events": "Windows events",
    "services": "Services", "inventory": "Software inventory", "patches": "Updates and tasks",
    "executions": "Process executions", "file_integrity": "File integrity",
    "clock": "Clock offset",
    "prerequisites": "Event prerequisites", "data_loss": "Data loss",
}

PREREQUISITES = {
    "process_creation_audit": "Process creation auditing",
    "process_command_line": "Command line in process creation events (4688)",
    "sysmon": "Sysmon",
    "powershell_script_block_logging": "PowerShell script block logging (4104)",
}
LOSS_KINDS = ("payload_too_large", "spool_full", "pruned", "quarantined")
LOSS_LABELS = {"payload_too_large": "over the payload limit", "spool_full": "spool full",
               "pruned": "deleted unsent (spool limit)", "quarantined": "refused by the appliance"}

STATUS_MAX_BYTES = 32 * 1024
MAX_COLLECTORS = 24
MAX_CHANNELS = 32
TEXT_MAX = 300
HEARTBEAT_LATE_S = 180            # server_availability.DOWN_AFTER_S
CLOCK_LIMIT_S = 120               # the Events tab marks events beyond this offset
POLICY_GRACE_S = 900              # a changed policy has this long to be fetched
LOSS_WINDOW = timedelta(hours=24)  # coverage page
LOSS_KEEP_DAYS = 30
HOST_CHECK_STALE_S = 3 * 3600     # the agent checks every 15 minutes

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


# ── The heartbeat block ──────────────────────────────────────────────

def _text(value: Any, limit: int = TEXT_MAX) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s[:limit] or None


def _time(value: Any) -> Optional[str]:
    """An ISO time the agent sent, normalised to UTC; None when unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if ts.year < 2000:          # Go's zero time
        return None
    return ts.astimezone(timezone.utc).isoformat()


def _count(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(n, 2**53))


def validate_status(raw: Any) -> Optional[dict]:
    """The collection block, bounded and normalised; None when unusable."""
    if not isinstance(raw, dict):
        return None
    try:
        if len(json.dumps(raw, default=str)) > STATUS_MAX_BYTES:
            return None
    except (TypeError, ValueError):
        return None
    def _list(key):
        value = raw.get(key)
        return value if isinstance(value, list) else []

    collectors = {}
    craw = raw.get("collectors") if isinstance(raw.get("collectors"), dict) else {}
    for name, st in list(craw.items())[:MAX_COLLECTORS]:
        if not (isinstance(name, str) and _NAME.match(name) and isinstance(st, dict)):
            continue
        collectors[name] = {
            "last_run": _time(st.get("last_run")), "last_success": _time(st.get("last_success")),
            "last_error": _text(st.get("last_error")), "error_since": _time(st.get("error_since")),
            "duration_ms": _count(st.get("duration_ms")), "runs": _count(st.get("runs")),
            "failures": _count(st.get("failures")),
        }
    lraw = raw.get("losses") if isinstance(raw.get("losses"), dict) else {}
    losses = {k: _count(lraw.get(k)) for k in LOSS_KINDS}
    losses["since"] = _time(lraw.get("since"))
    losses["last_loss_at"] = _time(lraw.get("last_loss_at"))
    losses["last_loss"] = lraw.get("last_loss") if lraw.get("last_loss") in LOSS_KINDS else None
    channels = sorted({c for c in (_text(x, 255) for x in _list("missing_channels")[:MAX_CHANNELS]) if c})
    prereqs = []
    for p in _list("prerequisites")[:16]:
        if isinstance(p, dict) and p.get("key") in PREREQUISITES and p.get("state") in ("ok", "missing", "unknown"):
            prereqs.append({"key": p["key"], "state": p["state"], "detail": _text(p.get("detail"), 200)})
    ts = raw.get("time_source")
    time_source = None
    if isinstance(ts, dict):
        sync = ts.get("synchronized")
        time_source = {"source": _text(ts.get("source"), 200), "type": _text(ts.get("type"), 32),
                       "synchronized": sync if isinstance(sync, bool) else None,
                       "last_sync": _time(ts.get("last_sync")), "detail": _text(ts.get("detail"), 200)}
    return {"collectors": collectors, "losses": losses, "missing_channels": channels,
            "prerequisites": prereqs, "time_source": time_source, "checked_at": _time(raw.get("checked_at"))}


def loss_deltas(previous: Optional[dict], current: dict) -> dict[str, int]:
    """Batches lost since the previous heartbeat, per kind. A new ``since``
    (the agent restarted) starts its counters again from zero."""
    cur = current.get("losses") or {}
    prev = (previous or {}).get("losses") or {}
    same_run = prev.get("since") is not None and prev.get("since") == cur.get("since")
    out = {}
    for kind in LOSS_KINDS:
        now_n = _count(cur.get(kind))
        before = _count(prev.get(kind)) if same_run else 0
        if now_n > before:
            out[kind] = now_n - before
        elif now_n < before:      # counters went back without a restart: take the new value
            if now_n:
                out[kind] = now_n
    return out


async def record_status(db: AsyncSession, agent: dict, raw: Any, now: Optional[datetime] = None) -> None:
    """Store an agent's collection block and its new losses. Never fails a
    heartbeat: a storage error (for example before migrate-223) is logged and
    rolled back to a savepoint."""
    status = validate_status(raw)
    if status is None:
        return
    now = now or datetime.now(timezone.utc)
    previous = agent.get("collection_status")
    if isinstance(previous, str):
        try:
            previous = json.loads(previous)
        except ValueError:
            previous = None
    deltas = loss_deltas(previous if isinstance(previous, dict) else None, status)
    try:
        async with db.begin_nested():
            await db.execute(text(
                "UPDATE agents SET collection_status = CAST(:st AS jsonb), collection_status_at = :now "
                "WHERE id = :id"), {"st": json.dumps(status), "now": now, "id": agent["id"]})
            for kind, n in deltas.items():
                await db.execute(text(
                    "INSERT INTO agent_data_losses (agent_id, server_id, recorded_at, kind, batches) "
                    "VALUES (:aid, :sid, :now, :kind, :n)"),
                    {"aid": agent["id"], "sid": agent.get("server_id"), "now": now, "kind": kind,
                     "n": min(n, 2**31 - 1)})
            if deltas:
                await db.execute(text(
                    "DELETE FROM agent_data_losses WHERE agent_id = :aid AND recorded_at < :cut"),
                    {"aid": agent["id"], "cut": now - timedelta(days=LOSS_KEEP_DAYS)})
    except Exception:
        logger.warning("Collection status not recorded for agent %s", agent.get("id"), exc_info=True)


async def losses_by_server(db: AsyncSession, since: datetime,
                           server_ids: Optional[list[str]] = None) -> dict[str, dict]:
    """{server_id: {"batches", "last_at", "kinds": {kind: batches}}} since ``since``."""
    where = " AND server_id = ANY(CAST(:ids AS uuid[]))" if server_ids is not None else ""
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT server_id::text, kind, SUM(batches), MAX(recorded_at) FROM agent_data_losses "
                f"WHERE server_id IS NOT NULL AND recorded_at >= :since{where} GROUP BY server_id, kind"),
                {"since": since, "ids": list(server_ids or [])})).all()
    except Exception:
        logger.debug("agent_data_losses unavailable", exc_info=True)
        return {}
    out: dict[str, dict] = {}
    for sid, kind, n, last in rows:
        entry = out.setdefault(sid, {"batches": 0, "last_at": None, "kinds": {}})
        entry["batches"] += int(n or 0)
        entry["kinds"][kind] = int(n or 0)
        if last is not None and (entry["last_at"] is None or last > entry["last_at"]):
            entry["last_at"] = last
    return out


# ── Cells ────────────────────────────────────────────────────────────

def _aware(ts) -> Optional[datetime]:
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _iso(ts) -> Optional[str]:
    ts = _aware(ts)
    return ts.isoformat() if ts else None


def cell(state: str, at=None, detail: Optional[str] = None) -> dict:
    return {"state": state, "at": _iso(at), "detail": detail}


def _ago(seconds: float) -> str:
    m = int(max(0, seconds) // 60)
    if m < 120:
        return f"{m} minute{'s' if m != 1 else ''}"
    h = m // 60
    return f"{h} hours" if h < 48 else f"{h // 24} days"


def _caps(value) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(c) for c in value] if isinstance(value, list) else []


def heartbeat_cell(row: dict, now: datetime) -> dict:
    if row.get("status") == "disabled":
        return cell("off", detail="agent disabled")
    hb = _aware(row.get("last_heartbeat_at"))
    if hb is None:
        return cell("never")
    age = (now - hb).total_seconds()
    if age >= HEARTBEAT_LATE_S:
        return cell("late", hb, f"silent for {_ago(age)}")
    return cell("ok", hb)


def enrolment_cell(row: dict, now: datetime) -> dict:
    if agent_collection.is_enrolment_stalled(row, now):
        return cell("error", row.get("enrolling_since"), "authorized, still enrolling: enrolment stalled")
    if row.get("authorized_at") is None and not row.get("api_key_hash"):
        return cell("warning", None, "awaiting authorization")
    if row.get("status") == "enrolling":
        return cell("ok", row.get("enrolling_since"), "enrolling")
    return cell("ok", row.get("authorized_at"))


def version_cell(row: dict, latest: dict[str, str]) -> dict:
    state = agent_collection.version_state(row.get("platform"), row.get("version"), latest)
    version = row.get("version") or None
    if state == "outdated":
        return cell("warning", None, f"{version}; newest is {latest.get(row.get('platform') or '')}")
    if state == "latest":
        return cell("ok", None, version)
    return cell("unknown", None, version or "no version reported")


def policy_cell(row: dict, now: datetime) -> dict:
    name = row.get("policy_name") or "policy"
    if row.get("config_apply_error"):
        return cell("error", row.get("config_fetched_at"), f"{name}: {str(row['config_apply_error'])[:TEXT_MAX]}")
    fetched = _aware(row.get("config_fetched_at"))
    if fetched is None:
        return cell("unknown", None, f"{name}: not fetched since the appliance upgrade")
    current_id, current_at = row.get("policy_id_effective"), _aware(row.get("policy_updated_at"))
    got_id, got_at = row.get("config_fetched_policy_id"), _aware(row.get("config_fetched_policy_at"))
    if current_id is None:
        return cell("unknown", fetched, "no policy resolved")
    if str(got_id) == str(current_id) and (current_at is None or (got_at is not None and got_at >= current_at)):
        return cell("ok", fetched, name)
    changed = current_at or fetched
    if (now - changed).total_seconds() < POLICY_GRACE_S:
        return cell("ok", fetched, f"{name}: the latest change is on its way to the agent")
    return cell("late", fetched, f"{name}: the agent has not fetched the policy's latest revision")


def collector_cells(row: dict, assessed: list[dict], status: Optional[dict]) -> dict[str, dict]:
    """The five data collectors, from what arrived (Phase 0) and what the agent says."""
    platform = row.get("platform")
    caps = _caps(row.get("capabilities"))
    agent_view = (status or {}).get("collectors") or {}
    sources = {"metrics": ("cpu", "memory"), "processes": ("process",), "services": ("service_state",),
               "events": ("event_log",), "inventory": ("inventory",)}
    out = {}
    for entry in assessed:
        c = entry["collector"]
        state = {"ok": "ok", "late": "late", "error": "error", "off": "off", "none": "never"}[entry["state"]]
        at = entry.get("since") if state in ("late", "error") else entry.get("last_received_at")
        detail = entry.get("error")
        if c == "events" and platform not in (None, "windows") and state in ("never", "ok"):
            state, detail = ("na", None) if state == "never" else (state, "agent lifecycle events")
        if c == "services" and platform == "linux" and state == "never" and "systemd_services_v1" not in caps:
            state = "unsupported"
        runs = [agent_view[k] for k in sources[c] if k in agent_view]
        if runs and state in ("ok", "never", "late"):
            took = max(r.get("duration_ms") or 0 for r in runs)
            failing = [r for r in runs if r.get("last_error")]
            if failing and state != "late":
                state, detail = "error", failing[0]["last_error"]
                at = failing[0].get("error_since") or at
            elif took and state == "ok":
                detail = f"last run took {took} ms"
        if c == "events":
            missing = (status or {}).get("missing_channels") or []
            if missing:
                note = "channel not found: " + ", ".join(missing[:5])
                detail = f"{detail}; {note}" if detail and note not in detail else (detail or note)
                if state == "ok":
                    state = "warning"
        out[c] = cell(state, at, detail)
    return out


def executions_cell(row: dict, status: Optional[dict], now: Optional[datetime] = None) -> dict:
    """The process execution record (docs/process-execution-record.md): off
    unless the policy turns it on. From the record's own status block
    (agents.process_execution_status, sent at least every 5 minutes while
    on, idle or not): an error when no configured source answers or the
    agent reports a read error, attention when one source of two is missing
    or the log wrapped before it was read; Unknown before a first report,
    Late when reports stopped."""
    from app.services import process_executions as px

    now = now or datetime.now(timezone.utc)
    if row.get("platform") not in (None, "windows"):
        return cell("na")
    policy = px.policy_of(_json_obj(row.get("cardinality_limits")))
    if not policy["enabled"]:
        return cell("off", None, "not turned on in the agent policy")
    if px.CAPABILITY not in _caps(row.get("capabilities")):
        return cell("unsupported", None, "Windows agent 1.17.0 or later records executions")
    run = ((status or {}).get("collectors") or {}).get("process_exec")
    if run and run.get("last_error"):
        return cell("error", run.get("error_since") or run.get("last_run"), run["last_error"])
    block = _json_obj(row.get("process_execution_status"))
    at = _aware(row.get("process_execution_status_at"))
    if not block or at is None:
        return cell("unknown", None, "no source status reported yet")
    if (now - at).total_seconds() > px.STATUS_STALE_S:
        return cell("late", at, f"no source status for {_ago((now - at).total_seconds())}")
    sources = [s for s in block.get("sources") or [] if s.get("source") in policy["sources"]]
    labels = {"security_4688": "Security 4688", "sysmon_1": "Sysmon"}
    errors = [f"{labels[s['source']]}: {s.get('error') or 'read error'}" for s in sources if s["state"] == "error"]
    answering = [s for s in sources if s["state"] == "ok"]
    if errors:
        return cell("error", at, "; ".join(errors))
    if not answering:
        return cell("error", at, "no configured source is present (process creation auditing off, Sysmon not installed)")
    notes = [f"{labels[s['source']]} not present" for s in sources if s["state"] == "absent"]
    notes += [f"{labels[s['source']]}: the log wrapped before it was read" for s in sources if s.get("gap")]
    if notes:
        return cell("warning", at, "; ".join(notes))
    return cell("ok", at, ", ".join(labels[s["source"]] for s in answering))


def file_integrity_cell(row: dict, now: Optional[datetime] = None) -> dict:
    """File integrity (docs/file-integrity.md): off unless the policy turns it
    on. From the agent's folder status (agents.file_integrity_status, sent at
    least every 5 minutes while on): Error when a folder named in the policy
    is refused or failed, Attention when a folder holds more files than the
    limit or changes are still waiting to be compared; Unknown before a first
    report, Late when reports stopped. A folder still being recorded for the
    first time is OK (its baseline is silent)."""
    from app.services import file_integrity as fi

    now = now or datetime.now(timezone.utc)
    if row.get("platform") not in (None, "windows"):
        return cell("na")
    policy = fi.policy_of(_json_obj(row.get("cardinality_limits")))
    if not policy["enabled"]:
        return cell("off", None, "not turned on in the agent policy")
    if fi.CAPABILITY not in _caps(row.get("capabilities")):
        return cell("unsupported", None, "Windows agent 1.19.0 or later watches folders")
    block = _json_obj(row.get("file_integrity_status"))
    at = _aware(row.get("file_integrity_status_at"))
    if not block or at is None:
        return cell("unknown", None, "no folder status reported yet")
    if (now - at).total_seconds() > fi.STATUS_STALE_S:
        return cell("late", at, f"no folder status for {_ago((now - at).total_seconds())}")
    roots = [r for r in block.get("roots") or [] if isinstance(r, dict)]
    reported = {str(r.get("path") or "").lower() for r in roots}
    missing = [p["path"] for p in policy["paths"] if p["path"].lower() not in reported]
    failed = [f"{r.get('path')}: {r.get('error') or r.get('state')}" for r in roots
              if r.get("state") in ("refused", "error")]
    iis = block.get("iis") if isinstance(block.get("iis"), dict) else None
    if policy.get("iis_sites") and iis and iis.get("state") == "error":
        failed.append(f"IIS sites: {iis.get('error') or 'the IIS configuration could not be read'}")
    if failed:
        return cell("error", at, "; ".join(failed))
    if missing:
        # The agent has not applied the policy's folder list yet.
        return cell("unknown", at, "not reported yet: " + ", ".join(missing))
    if policy.get("iis_sites") and not iis:
        return cell("unknown", at, "IIS sites not reported yet")
    notes = [f"{r.get('path')}: {r.get('error') or 'file limit reached'}" for r in roots if r.get("state") == "limit"]
    if policy.get("iis_sites") and iis:
        skipped = iis.get("skipped") or {}
        if iis.get("state") == "not_installed":
            notes.append("IIS sites: IIS is not installed on this server")
        if skipped.get("limit"):
            notes.append(f"IIS sites: {skipped['limit']} not watched (more than 20 folders or 100 sites)")
        if skipped.get("variable") or skipped.get("not_local"):
            notes.append(f"IIS sites: {int(skipped.get('variable') or 0) + int(skipped.get('not_local') or 0)} "
                         "folders not watched (not a local drive-letter path or not a system path variable)")
    if block.get("not_hashed"):
        notes.append(f"{block['not_hashed']} files not hashed yet (hashing budget)")
    if block.get("pending", 0) > 1000:
        notes.append(f"{block['pending']} changes waiting to be compared")
    if notes:
        return cell("warning", at, "; ".join(notes))
    files = sum(int(r.get("files") or 0) for r in roots)
    baselining = sum(1 for r in roots if r.get("state") == "baselining")
    detail = f"{len(roots)} folder{'s' if len(roots) != 1 else ''}, {files} items"
    if baselining:
        detail += f" ({baselining} recording their first baseline)"
    return cell("ok", at, detail)


def patches_cell(row: dict, now: Optional[datetime] = None) -> dict:
    """Installed updates and scheduled tasks (docs/patch-inventory.md): off
    unless the policy turns either on; Unknown before a first list, Late when
    a list turned on is older than 24 h, Attention when one was cut at
    2,000 entries."""
    from app.services import patch_inventory as pi

    now = now or datetime.now(timezone.utc)
    if row.get("platform") not in (None, "windows"):
        return cell("na")
    policy = pi.policy_of(_json_obj(row.get("cardinality_limits")))
    if not any(policy.values()):
        return cell("off", None, "not turned on in the agent policy")
    if pi.CAPABILITY not in _caps(row.get("capabilities")):
        return cell("unsupported", None, "Windows agent 1.18.0 or later reports updates and scheduled tasks")
    parts = [("updates", "updates", "updates_reported_at", "updates_complete", "update_count"),
             ("scheduled_tasks", "scheduled tasks", "tasks_reported_at", "tasks_complete", "task_count")]
    notes, late, unknown, cut, seen = [], [], [], [], []
    for key, label, at_col, complete_col, count_col in parts:
        if not policy[key]:
            continue
        at = _aware(row.get(at_col))
        if at is None:
            unknown.append(label)
        elif now - at > pi.STALE_AFTER:
            late.append(f"{label}: last list {_ago((now - at).total_seconds())} ago")
        else:
            seen.append((at, f"{row.get(count_col) or 0} {label}"))
            if row.get(complete_col) is False:
                cut.append(f"{label}: list cut at 2,000 entries")
    newest = max((a for a, _ in seen), default=None)
    if late:
        return cell("late", newest, "; ".join(late + [f"{u}: not reported yet" for u in unknown]))
    if unknown:
        return cell("unknown", newest, "; ".join(f"{u}: not reported yet" for u in unknown))
    if cut:
        return cell("warning", newest, "; ".join(cut))
    return cell("ok", newest, ", ".join(n for _, n in seen))


def clock_cell(row: dict, status: Optional[dict]) -> dict:
    measured = _aware(row.get("clock_skew_at"))
    ts = (status or {}).get("time_source") or {}
    source = ts.get("source")
    note = None
    if ts.get("synchronized") is False:
        note = ts.get("detail") or "the clock is not synchronized from a time source"
    elif source:
        note = f"time source {source}"
    if measured is None:
        return cell("unknown", None, note or "not measured yet")
    skew = float(row.get("clock_skew_s") or 0)
    if abs(skew) > CLOCK_LIMIT_S:
        side = "ahead" if skew > 0 else "behind"
        text_ = f"{_ago(abs(skew)) if abs(skew) >= 60 else f'{int(abs(skew))} s'} {side}"
        return cell("error", measured, f"{text_}{'; ' + note if note else ''}")
    if ts.get("synchronized") is False:
        return cell("warning", measured, note)
    return cell("ok", measured, note or f"{skew:+.0f} s")


def needed_prerequisites(row: dict) -> list[str]:
    """Prerequisites the agent's effective event filters depend on
    (``event_templates.needed_prerequisites``); none while event collection is off."""
    from app.services import event_log_policy, event_templates

    if row.get("platform") not in (None, "windows"):
        return []
    flags = _json_obj(row.get("feature_flags"))
    if agent_collection._flag_off(flags, "events"):
        return []
    caps = _caps(row.get("capabilities"))
    raw = row.get("event_log_filters")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    filters = event_log_policy.config_filters(
        raw if isinstance(raw, list) else [], _json_obj(row.get("cardinality_limits")),
        detailed="event_details_v1" in caps, conditions=event_log_policy.CONDITIONS_CAPABILITY in caps)
    return event_templates.needed_prerequisites(filters)


def _json_obj(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def prerequisites_cell(row: dict, status: Optional[dict], now: datetime, needed: Iterable[str] = ()) -> dict:
    """Error when a prerequisite the policy's event filters need is missing
    (those filters can never return an event); attention for any other missing one."""
    if row.get("platform") not in (None, "windows"):
        return cell("na")
    if CAPABILITY not in _caps(row.get("capabilities")):
        return cell("unsupported", None, "agent 1.15.0 or later reports it")
    checked = _aware((status or {}).get("checked_at"))
    prereqs = (status or {}).get("prerequisites") or []
    if checked is None or not prereqs:
        return cell("unknown", None, "not checked yet")
    missing = [PREREQUISITES[p["key"]] for p in prereqs if p["state"] == "missing"]
    unknown = [PREREQUISITES[p["key"]] for p in prereqs if p["state"] == "unknown"]
    if (now - checked).total_seconds() > HOST_CHECK_STALE_S:
        return cell("unknown", checked, "last check is out of date")
    needed = set(needed)
    blocking = [PREREQUISITES[p["key"]] for p in prereqs if p["state"] == "missing" and p["key"] in needed]
    if blocking:
        others = [m for m in missing if m not in blocking]
        return cell("error", checked, "the policy collects events that need: " + ", ".join(blocking)
                    + (" (missing; also missing: " + ", ".join(others) + ")" if others else " (missing)"))
    if missing:
        return cell("warning", checked, "missing: " + ", ".join(missing))
    if unknown:
        return cell("unknown", checked, "could not read: " + ", ".join(unknown))
    return cell("ok", checked, "all present")


def data_loss_cell(row: dict, status: Optional[dict], recent: Optional[dict]) -> dict:
    if CAPABILITY not in _caps(row.get("capabilities")):
        return cell("unsupported", None, "agent 1.15.0 or later reports it")
    if status is None:
        return cell("unknown", None, "not reported yet")
    if recent and recent.get("batches"):
        parts = [f"{n} {LOSS_LABELS[k]}" for k, n in sorted(recent["kinds"].items()) if n]
        return cell("warning", recent.get("last_at"),
                    f"{recent['batches']} collection{'s' if recent['batches'] != 1 else ''} lost in 24 hours: "
                    + ", ".join(parts))
    return cell("ok", (status.get("losses") or {}).get("since"), "nothing lost in 24 hours")


# ── The page ─────────────────────────────────────────────────────────

_ROWS_SQL = """
SELECT DISTINCT ON (s.id)
       s.id::text AS server_id, COALESCE(s.display_name, s.hostname) AS server_name,
       host(COALESCE(s.primary_ip, a.last_ip)) AS ip, s.tags AS server_tags,
       a.id::text AS agent_id, a.platform, a.version, a.status, a.authorized_at, a.revoked_at,
       a.api_key_hash IS NOT NULL AS api_key_hash, a.enrolling_since, a.last_heartbeat_at,
       a.capabilities, a.config_apply_error, a.config_fetched_at, a.config_fetched_policy_id,
       a.config_fetched_policy_at, a.clock_skew_s, a.clock_skew_at, a.collection_status,
       a.collection_status_at, a.process_execution_status, a.process_execution_status_at,
       a.file_integrity_status, a.file_integrity_status_at,
       us.updates_reported_at, us.updates_complete, us.update_count,
       us.tasks_reported_at, us.tasks_complete, us.task_count,
       COALESCE(p.id, fb.id) AS policy_id_effective, COALESCE(p.name, fb.name) AS policy_name,
       COALESCE(p.updated_at, fb.updated_at) AS policy_updated_at,
       COALESCE(p.metric_interval_s, fb.metric_interval_s) AS metric_interval_s,
       COALESCE(p.upload_interval_s, fb.upload_interval_s) AS upload_interval_s,
       COALESCE(p.feature_flags, fb.feature_flags) AS feature_flags,
       COALESCE(p.cardinality_limits, fb.cardinality_limits) AS cardinality_limits,
       CASE WHEN p.id IS NULL THEN fb.event_log_filters ELSE p.event_log_filters END AS event_log_filters
FROM agents a
JOIN servers s ON s.id = a.server_id
LEFT JOIN server_update_status us ON us.server_id = s.id
LEFT JOIN agent_policies p ON p.id = a.policy_id
LEFT JOIN agent_policies fb ON p.id IS NULL
     AND fb.name = CASE WHEN a.platform = 'windows' THEN 'Windows Baseline' ELSE 'Linux Baseline' END
WHERE a.revoked_at IS NULL
ORDER BY s.id, (a.status = 'disabled'), a.last_heartbeat_at DESC NULLS LAST
"""


def build_row(row: dict, states: dict, latest: dict, recent: Optional[dict], now: datetime) -> dict:
    status = row.get("collection_status")
    if isinstance(status, str):
        try:
            status = json.loads(status)
        except ValueError:
            status = None
    status = status if isinstance(status, dict) else None
    policy = {k: row.get(k) for k in ("metric_interval_s", "upload_interval_s", "feature_flags", "cardinality_limits")}
    assessed = agent_collection.assess(states, policy, row.get("last_heartbeat_at"), now)
    cells = {"heartbeat": heartbeat_cell(row, now), "enrolment": enrolment_cell(row, now),
             "version": version_cell(row, latest), "policy": policy_cell(row, now)}
    cells.update(collector_cells(row, assessed, status))
    cells["patches"] = patches_cell(row, now)
    cells["executions"] = executions_cell(row, status, now)
    cells["file_integrity"] = file_integrity_cell(row, now)
    cells["clock"] = clock_cell(row, status)
    cells["prerequisites"] = prerequisites_cell(row, status, now, needed_prerequisites(row))
    cells["data_loss"] = data_loss_cell(row, status, recent)
    if row.get("status") == "disabled":
        cells = {m: (c if m in ("heartbeat", "version") else cell("off", None, "agent disabled"))
                 for m, c in cells.items()}
    worst = "ok"
    for c in cells.values():
        if c["state"] in PROBLEM_STATES:
            worst = "problem"
            break
        if c["state"] in ("warning", "unknown") and worst == "ok":
            worst = "attention"
    return {"server_id": row["server_id"], "server_name": row.get("server_name") or "server",
            "ip": row.get("ip") or "", "agent_id": row["agent_id"], "platform": row.get("platform"),
            "version": row.get("version"), "policy": row.get("policy_name"),
            "status_reported_at": _iso(row.get("collection_status_at")),
            "time_source": (status or {}).get("time_source"),
            "prerequisites": (status or {}).get("prerequisites") or [],
            "overall": worst, "cells": cells}


async def coverage(db: AsyncSession, *, visible: Optional[list[str]] = None,
                   now: Optional[datetime] = None) -> dict:
    """The Collection coverage page: rows, counts per module and state."""
    from app.core import scoping
    now = now or datetime.now(timezone.utc)
    rows = [dict(r) for r in (await db.execute(text(_ROWS_SQL))).mappings().all()]
    if visible is not None:
        rows = [r for r in rows if scoping.entity_visible(r.get("server_tags"), visible)]
    ids = [r["server_id"] for r in rows]
    states = await agent_collection.load_states(db, ids)
    latest = await agent_collection.latest_versions(db)
    recent = await losses_by_server(db, now - LOSS_WINDOW, ids)
    items = [build_row(r, states.get(r["server_id"], {}), latest, recent.get(r["server_id"]), now) for r in rows]
    items.sort(key=lambda i: ({"problem": 0, "attention": 1, "ok": 2}[i["overall"]], i["server_name"].lower()))
    counts = {m: {s: 0 for s in STATES} for m in MODULES}
    for item in items:
        for m, c in item["cells"].items():
            counts[m][c["state"]] += 1
    overall = {k: sum(1 for i in items if i["overall"] == k) for k in ("problem", "attention", "ok")}
    return {"generated_at": now.isoformat(), "modules": [{"key": m, "label": MODULE_LABELS[m]} for m in MODULES],
            "states": [{"key": s, "label": STATE_LABELS[s]} for s in STATES], "prerequisite_labels": PREREQUISITES,
            "counts": counts, "overall": overall, "total": len(items), "items": items}
