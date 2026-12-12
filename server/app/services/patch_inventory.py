"""Installed Windows updates and scheduled tasks (NemesIIS Phase 3, agent
1.18.0 ``patch_inventory_v1``; docs/patch-inventory.md, migrate-230).

The agent's inventory carries ``updates`` (installed KBs, restart
indicators, the Windows Update client's last successful search and
installation) and ``scheduled_tasks`` (path, state, author, run-as, hidden,
executables, never arguments). Each list replaces the server's previous one;
``server_update_status`` records when each was reported and whether it was
complete.

Both are off by default: a policy turns each on in
``cardinality_limits.patch_inventory`` ({"updates": bool, "scheduled_tasks":
bool}; ``servers.manage``, audit-logged), and ``/agents/config`` sends the
block only to Windows agents announcing ``patch_inventory_v1``. Without it
the agent collects neither list and does not poll for update changes; a
policy saved before 1.25.56 has no block and stays off.

A server that never reported the list (no row, an agent older than 1.18.0, a
Linux server) or whose list is older than ``STALE_AFTER`` is *unknown*:
never "missing an update". Baseline ``required_kb`` rules use
``installed_kbs`` (None = not evaluated), the Patches page uses ``catalog``
and ``kb_servers``, fleet search reads the same tables.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CAPABILITY = "patch_inventory_v1"
POLICY_KEY = "patch_inventory"
DEFAULT_POLICY = {"updates": False, "scheduled_tasks": False}
STALE_AFTER = timedelta(hours=24)
MAX_UPDATES = 2000
MAX_TASKS = 2000
MAX_TASK_IMAGES = 8
RESTART_REASONS = ("component_servicing", "windows_update", "file_rename")
TASK_STATES = ("unknown", "disabled", "queued", "ready", "running")
_KB = re.compile(r"\bKB(\d{6,8})\b", re.IGNORECASE)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PatchError(ValueError):
    pass


def validated_policy(raw: Any) -> dict[str, bool]:
    if raw is None:
        return dict(DEFAULT_POLICY)
    if not isinstance(raw, dict):
        raise ValueError("patch_inventory must be an object")
    unknown = set(raw) - set(DEFAULT_POLICY)
    if unknown:
        raise ValueError(f"patch_inventory: unknown setting {sorted(unknown)[0]}")
    out = dict(DEFAULT_POLICY)
    for key in DEFAULT_POLICY:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"patch_inventory.{key} must be true or false")
            out[key] = raw[key]
    return out


def policy_of(limits: Any) -> dict[str, bool]:
    """The stored settings; missing or unusable counts as off."""
    try:
        return validated_policy(limits.get(POLICY_KEY) if isinstance(limits, dict) else None)
    except ValueError:
        return dict(DEFAULT_POLICY)


def config_for_agent(limits: Any, capabilities: list[str], platform: Optional[str]) -> Optional[dict]:
    """What /agents/config sends as ``patch_inventory``: only to Windows
    agents with the capability, only while something is on."""
    if platform != "windows" or CAPABILITY not in capabilities:
        return None
    policy = policy_of(limits)
    return policy if any(policy.values()) else None


def normalize_kb(value: Any) -> Optional[str]:
    m = _KB.search(str(value or ""))
    return f"KB{m.group(1)}" if m else None


def parse_kbs(value: str) -> list[str]:
    """A required_kb rule's package_match: KB numbers separated by commas or
    spaces (any one of them satisfies the rule, so a later cumulative update
    can be listed next to the one it supersedes)."""
    out: list[str] = []
    for part in re.split(r"[,\s;]+", value or ""):
        if not part:
            continue
        kb = normalize_kb(part if part.upper().startswith("KB") else f"KB{part}")
        if not kb or kb.upper() != ("KB" + part.upper().removeprefix("KB")):
            raise PatchError(f"Not a KB number: {part[:40]}")
        if kb not in out:
            out.append(kb)
    if not out:
        raise PatchError("Name one or more KB numbers, like KB5034441")
    if len(out) > 20:
        raise PatchError("At most 20 KB numbers per rule")
    return out


def _text(v: Any, n: int) -> Optional[str]:
    return (v.strip()[:n] or None) if isinstance(v, str) else None


def _when(v: Any) -> Optional[datetime]:
    if not isinstance(v, str) or len(v) > 40:
        return None
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t if 1995 <= t.year <= 2100 else None


def _day(v: Any) -> Optional[date]:
    if not isinstance(v, str) or not _DATE.match(v):
        return None
    try:
        d = date.fromisoformat(v)
    except ValueError:
        return None
    return d if 1995 <= d.year <= 2100 else None


def _bool(v: Any) -> Optional[bool]:
    return v if isinstance(v, bool) else None


def normalize_updates(raw: Any) -> Optional[dict]:
    """The ``updates`` block, bounded and typed; None when unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return None
    items: dict[str, dict] = {}
    for it in raw["items"][:MAX_UPDATES]:
        if not isinstance(it, dict):
            continue
        kb = normalize_kb(it.get("kb")) or _text(it.get("kb"), 64)
        if not kb or kb.lower() in (k.lower() for k in items):
            continue
        items[kb] = {"kb": kb, "title": _text(it.get("title"), 256), "description": _text(it.get("description"), 128),
                     "installed_on": _day(it.get("installed_on")), "installed_by": _text(it.get("installed_by"), 128)}
    reasons = [r for r in (raw.get("pending_reasons") if isinstance(raw.get("pending_reasons"), list) else [])
               if r in RESTART_REASONS]
    return {"items": list(items.values()),
            "complete": raw.get("complete") is True and len(raw["items"]) <= MAX_UPDATES,
            "pending_restart": _bool(raw.get("pending_restart")),
            "pending_reasons": list(dict.fromkeys(reasons)),
            "last_search_success": _when(raw.get("last_search_success")),
            "last_install_success": _when(raw.get("last_install_success"))}


def normalize_tasks(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return None
    items: dict[str, dict] = {}
    for it in raw["items"][:MAX_TASKS]:
        if not isinstance(it, dict):
            continue
        path = _text(it.get("path"), 512)
        if not path or path.lower() in items:
            continue
        images = [i[:512] for i in (it.get("images") if isinstance(it.get("images"), list) else [])
                  if isinstance(i, str) and i.strip()][:MAX_TASK_IMAGES]
        items[path.lower()] = {
            "path": path, "enabled": _bool(it.get("enabled")),
            "state": it.get("state") if it.get("state") in TASK_STATES else None,
            "author": _text(it.get("author"), 256), "run_as": _text(it.get("run_as"), 256),
            "hidden": _bool(it.get("hidden")), "images": images,
            "last_run": _when(it.get("last_run")), "next_run": _when(it.get("next_run"))}
    return {"items": list(items.values()),
            "complete": raw.get("complete") is True and len(raw["items"]) <= MAX_TASKS}


async def store(db: AsyncSession, server_id: str, inventory: Any) -> bool:
    """Stores the blocks an inventory carries; True when the update list was
    stored (the caller re-evaluates baselines)."""
    if not isinstance(inventory, dict):
        return False
    updates = normalize_updates(inventory.get("updates"))
    tasks = normalize_tasks(inventory.get("scheduled_tasks"))
    if updates is None and tasks is None:
        return False
    await db.execute(text("INSERT INTO server_update_status (server_id) VALUES (:s) ON CONFLICT DO NOTHING"),
                     {"s": server_id})
    if updates is not None:
        await db.execute(text(
            """INSERT INTO server_installed_updates (server_id, kb, title, description, installed_on, installed_by)
               SELECT CAST(:s AS uuid), x.kb, x.title, x.description, x.installed_on, x.installed_by
               FROM jsonb_to_recordset(CAST(:rows AS jsonb))
                    AS x(kb text, title text, description text, installed_on date, installed_by text)
               ON CONFLICT (server_id, kb) DO UPDATE SET title = EXCLUDED.title,
                   description = EXCLUDED.description, installed_on = EXCLUDED.installed_on,
                   installed_by = EXCLUDED.installed_by, updated_at = NOW()"""),
            {"s": server_id, "rows": json.dumps(updates["items"], default=str)})
        await db.execute(text(
            "DELETE FROM server_installed_updates WHERE server_id = :s AND NOT (kb = ANY(CAST(:kbs AS text[])))"),
            {"s": server_id, "kbs": [i["kb"] for i in updates["items"]]})
        await db.execute(text(
            """UPDATE server_update_status SET updates_complete = :c, update_count = :n, pending_restart = :pr,
                   pending_reasons = CAST(:reasons AS jsonb), last_search_success = :ls,
                   last_install_success = :li, updates_reported_at = NOW() WHERE server_id = :s"""),
            {"s": server_id, "c": updates["complete"], "n": len(updates["items"]), "pr": updates["pending_restart"],
             "reasons": json.dumps(updates["pending_reasons"]), "ls": updates["last_search_success"],
             "li": updates["last_install_success"]})
    if tasks is not None:
        await db.execute(text(
            """INSERT INTO server_scheduled_tasks (server_id, path, enabled, state, author, run_as, hidden, images,
                                                   last_run, next_run)
               SELECT CAST(:s AS uuid), x.path, x.enabled, x.state, x.author, x.run_as, x.hidden,
                      COALESCE(x.images, '[]'::jsonb), x.last_run, x.next_run
               FROM jsonb_to_recordset(CAST(:rows AS jsonb))
                    AS x(path text, enabled boolean, state text, author text, run_as text, hidden boolean,
                         images jsonb, last_run timestamptz, next_run timestamptz)
               ON CONFLICT (server_id, path) DO UPDATE SET enabled = EXCLUDED.enabled, state = EXCLUDED.state,
                   author = EXCLUDED.author, run_as = EXCLUDED.run_as, hidden = EXCLUDED.hidden,
                   images = EXCLUDED.images, last_run = EXCLUDED.last_run, next_run = EXCLUDED.next_run,
                   updated_at = NOW()"""),
            {"s": server_id, "rows": json.dumps(tasks["items"], default=str)})
        await db.execute(text(
            "DELETE FROM server_scheduled_tasks WHERE server_id = :s AND NOT (path = ANY(CAST(:p AS text[])))"),
            {"s": server_id, "p": [t["path"] for t in tasks["items"]]})
        await db.execute(text(
            "UPDATE server_update_status SET tasks_complete = :c, task_count = :n, tasks_reported_at = NOW() "
            "WHERE server_id = :s"), {"s": server_id, "c": tasks["complete"], "n": len(tasks["items"])})
    return updates is not None


async def installed_kbs(db: AsyncSession, server_id: str, now: Optional[datetime] = None) -> Optional[dict]:
    """{"kbs": set, "complete": bool} for a current list, None when unknown
    (never reported, or older than STALE_AFTER)."""
    now = now or datetime.now(timezone.utc)
    row = (await db.execute(text(
        "SELECT updates_complete, updates_reported_at FROM server_update_status WHERE server_id = :s"),
        {"s": server_id})).mappings().first()
    if not row or not row["updates_reported_at"] or now - row["updates_reported_at"] > STALE_AFTER:
        return None
    kbs = (await db.execute(text("SELECT kb FROM server_installed_updates WHERE server_id = :s"),
                            {"s": server_id})).scalars().all()
    return {"kbs": {k.upper() for k in kbs}, "complete": bool(row["updates_complete"])}


def evaluate_required_kb(rule: dict, state: Optional[dict]) -> Optional[dict]:
    """A required_kb rule's outcome, or None when it cannot be evaluated
    (no current list, or a cut list that lacks every KB named)."""
    try:
        wanted = parse_kbs(rule["package_match"])
    except PatchError:
        return None
    expected = "Update installed: " + " or ".join(wanted)
    if state is None:
        return None
    have = [kb for kb in wanted if kb in state["kbs"]]
    if have:
        return {"status": "compliant", "found_package": have[0], "found_version": None, "expected": expected}
    if not state["complete"]:
        return None
    return {"status": "missing", "found_package": None, "found_version": None, "expected": expected}


# ── Patches page (Inventory & Compliance) ──────────────────────────────

def _scope(scope: Optional[Sequence[str]]) -> tuple[str, dict]:
    from app.services import inventory_query as iq
    return iq._scope_pred("s.tags", scope), iq._scope_params(scope)


_FRESH = "st.updates_reported_at >= NOW() - CAST(:stale AS interval)"


async def summary(db: AsyncSession, *, scope: Optional[Sequence[str]]) -> dict:
    pred, params = _scope(scope)
    row = (await db.execute(text(
        f"""SELECT COUNT(*) FILTER (WHERE s.os_type ILIKE 'windows%%') AS windows,
                   COUNT(*) FILTER (WHERE {_FRESH}) AS reporting,
                   COUNT(*) FILTER (WHERE st.updates_reported_at IS NOT NULL AND NOT ({_FRESH})) AS stale,
                   COUNT(*) FILTER (WHERE {_FRESH} AND st.pending_restart) AS pending_restart,
                   COUNT(*) FILTER (WHERE {_FRESH} AND st.last_install_success < NOW() - INTERVAL '35 days')
                       AS no_install_35d
            FROM servers s LEFT JOIN server_update_status st ON st.server_id = s.id
            WHERE {pred}"""), {**params, "stale": STALE_AFTER})).mappings().first()
    return dict(row)


async def catalog(db: AsyncSession, *, scope: Optional[Sequence[str]], q: Optional[str] = None,
                  page: int = 1, page_size: int = 50) -> dict:
    """One row per KB reported by current lists in scope: servers that have
    it, newest/oldest install date, a title."""
    pred, params = _scope(scope)
    where = [pred, _FRESH]
    if q:
        where.append("(u.kb ILIKE :q OR u.title ILIKE :q OR u.description ILIKE :q)")
        params["q"] = f"%{q.strip()[:64]}%"
    base = f"""FROM server_installed_updates u JOIN servers s ON s.id = u.server_id
               JOIN server_update_status st ON st.server_id = u.server_id WHERE {' AND '.join(where)}"""
    params["stale"] = STALE_AFTER
    total = await db.scalar(text(f"SELECT COUNT(DISTINCT u.kb) {base}"), params)
    rows = (await db.execute(text(
        f"""SELECT u.kb, MAX(u.title) AS title, MAX(u.description) AS description, COUNT(*) AS servers,
                   MIN(u.installed_on) AS first_installed, MAX(u.installed_on) AS last_installed {base}
            GROUP BY u.kb ORDER BY MAX(u.installed_on) DESC NULLS LAST, u.kb DESC
            LIMIT :lim OFFSET :off"""), {**params, "lim": page_size, "off": (page - 1) * page_size})).mappings().all()
    return {"total": total or 0, "page": page, "page_size": page_size,
            "items": [{**dict(r), "first_installed": r["first_installed"] and r["first_installed"].isoformat(),
                       "last_installed": r["last_installed"] and r["last_installed"].isoformat()} for r in rows]}


async def kb_servers(db: AsyncSession, kbs: list[str], *, scope: Optional[Sequence[str]],
                     state: Optional[str] = None, limit: int = 5000) -> dict:
    """Every Windows server in scope against one or more KBs (any of them
    counts): has / lacks (a current, complete list without it) / unknown (no
    current list, or a cut list without it)."""
    pred, params = _scope(scope)
    params.update({"kbs": [k.upper() for k in kbs], "stale": STALE_AFTER,
                   "lim": limit})
    rows = (await db.execute(text(
        f"""SELECT s.id::text AS server_id, COALESCE(s.display_name, s.hostname) AS server_name, s.os_type,
                   st.updates_reported_at, st.updates_complete, st.pending_restart, st.last_install_success,
                   ({_FRESH}) AS fresh,
                   (SELECT u.kb FROM server_installed_updates u WHERE u.server_id = s.id
                        AND upper(u.kb) = ANY(CAST(:kbs AS text[])) ORDER BY u.installed_on DESC NULLS LAST LIMIT 1)
                       AS kb,
                   (SELECT u.installed_on FROM server_installed_updates u WHERE u.server_id = s.id
                        AND upper(u.kb) = ANY(CAST(:kbs AS text[])) ORDER BY u.installed_on DESC NULLS LAST LIMIT 1)
                       AS installed_on
            FROM servers s LEFT JOIN server_update_status st ON st.server_id = s.id
            WHERE {pred} AND (s.os_type ILIKE 'windows%%' OR st.server_id IS NOT NULL)
            ORDER BY server_name LIMIT :lim"""), params)).mappings().all()
    out = []
    counts = {"has": 0, "lacks": 0, "unknown": 0}
    for r in rows:
        if r["fresh"] and r["kb"]:
            st, why = "has", None
        elif r["fresh"] and r["updates_complete"]:
            st, why = "lacks", None
        elif r["fresh"]:
            st, why = "unknown", "the update list was cut at 2,000 entries"
        elif r["updates_reported_at"]:
            st, why = "unknown", "the update list is older than 24 hours"
        else:
            st, why = "unknown", "no update list reported (agent older than 1.18.0, or not reporting)"
        counts[st] += 1
        if state and st != state:
            continue
        out.append({"server_id": r["server_id"], "server_name": r["server_name"], "os_type": r["os_type"],
                    "state": st, "reason": why, "kb": r["kb"] if st == "has" else None,
                    "installed_on": r["installed_on"].isoformat() if st == "has" and r["installed_on"] else None,
                    "pending_restart": r["pending_restart"] if r["fresh"] else None,
                    "last_install_success": r["last_install_success"].isoformat()
                    if r["fresh"] and r["last_install_success"] else None,
                    "reported_at": r["updates_reported_at"].isoformat() if r["updates_reported_at"] else None})
    return {"kbs": kbs, "counts": counts, "items": out, "truncated": len(rows) >= limit}


async def server_detail(db: AsyncSession, server_id: str) -> dict:
    st = (await db.execute(text("SELECT * FROM server_update_status WHERE server_id = :s"),
                           {"s": server_id})).mappings().first()
    updates = (await db.execute(text(
        "SELECT kb, title, description, installed_on, installed_by FROM server_installed_updates "
        "WHERE server_id = :s ORDER BY installed_on DESC NULLS LAST, kb DESC"), {"s": server_id})).mappings().all()
    tasks = (await db.execute(text(
        "SELECT path, enabled, state, author, run_as, hidden, images, last_run, next_run, first_seen "
        "FROM server_scheduled_tasks WHERE server_id = :s ORDER BY lower(path)"), {"s": server_id})).mappings().all()

    def iso(v):
        return v.isoformat() if v else None
    status = None
    if st:
        status = {k: (iso(v) if isinstance(v, (datetime, date)) else v) for k, v in dict(st).items() if k != "server_id"}
        status["pending_reasons"] = st["pending_reasons"] if isinstance(st["pending_reasons"], list) \
            else json.loads(st["pending_reasons"] or "[]")
    return {"status": status,
            "updates": [{**dict(u), "installed_on": iso(u["installed_on"])} for u in updates],
            "scheduled_tasks": [{**dict(t), "images": t["images"] if isinstance(t["images"], list)
                                 else json.loads(t["images"] or "[]"),
                                 "last_run": iso(t["last_run"]), "next_run": iso(t["next_run"]),
                                 "first_seen": iso(t["first_seen"])} for t in tasks]}
