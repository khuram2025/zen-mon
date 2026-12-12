"""On-demand file check (NemesIIS Phase 2, part 2; docs/file-check.md).

An administrator asks up to 500 servers (chosen by server, tag or group)
whether up to 10 exact local paths exist. From agent 1.18.0 (file_check_v2)
a path may end in a wildcard name (``C:\\inetpub\\wwwroot\\*.aspx``: * and ? in
the last part only, up to 100 matches each) and up to 10 registry keys
(HKLM/HKU) may be checked read-only: exists, last write, counts, a named
value's type and size, never data. An older agent checks the exact paths
and reports the wildcard and registry items unavailable. Never file content: the answer is
found / not_found / could_not_check per path, with file or directory, size
(zero included), created and modified times, owner, when it was checked,
SHA-256 and Authenticode status, and SHA-1/MD5 only when asked for, to match
indicator hashes. A server that did not answer (no agent, not Windows, agent
older than 1.17.0, offline, expired) is ``unavailable``, never "not found";
``could_not_check`` is access, a limit or a read failure on a server that
did answer.

The agent's answer is stored once, normalised, in ``file_check_targets``:
``agent_command_results`` keeps only a marker and ``agent_commands`` keeps
the paths only while the command is open. ``sweeper_loop`` expires
unanswered servers and purges checks (and their commands) after the
``process_executions`` retention days (14 by default).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CAPABILITY = "file_check_v1"
CAPABILITY_V2 = "file_check_v2"
MAX_REGISTRY = 10
MAX_MATCHES = 100
OLD_AGENT_REASON = "the agent is older than 1.18.0 (wildcards and registry checks)"
COMMAND = "file_check"
MAX_PATHS = 10
MAX_SERVERS = 500
MAX_RUNNING = 3
MAX_MATCH_HASHES = 50
MAX_SELECTORS = 20
EXPIRES_AFTER = timedelta(minutes=30)
FILE_STATES = ("found", "not_found", "could_not_check")
PATH_STATES = ("pending", "found", "not_found", "could_not_check", "unavailable")
SERVER_STATES = ("pending", "answered", "could_not_check", "unavailable")
KINDS = ("file", "directory")
SIGNATURES = ("signed", "signed_catalog", "unsigned", "invalid", "untrusted", "error", "not_checked")
EXTRA_HASHES = ("sha1", "md5")
RESULT_MARKER = {"stored_in": "file_check_targets"}
SWEEP_INTERVAL_S = 60
PURGE_INTERVAL_S = 3600
SWEEP_LOCK = "file-check-sweep"
EXPIRED_REASON = "no answer before the check expired (agent offline or disconnected)"

_DRIVE_PATH = re.compile(r"^[A-Za-z]:\\[^:/*?\"<>|\x00-\x1f]+$")
_REG_KEY = re.compile(r"^(HKLM|HKU|HKEY_LOCAL_MACHINE|HKEY_USERS)\\[^*?\x00-\x1f]+$", re.IGNORECASE)
_HEX = {64: re.compile(r"^[0-9a-f]{64}$"), 40: re.compile(r"^[0-9a-f]{40}$"), 32: re.compile(r"^[0-9a-f]{32}$")}
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


class FileCheckError(ValueError):
    """A request the appliance refuses (422)."""


# ── Request validation ──────────────────────────────────────────────

def is_pattern(path: str) -> bool:
    return any(c in path.rsplit("\\", 1)[-1] for c in "*?")


def validated_paths(raw: Any, *, allow_empty: bool = False) -> list[str]:
    """Drive-letter paths, up to 10, no streams or relative parts; * and ?
    only in the last part (the agent applies its full guard again)."""
    if not isinstance(raw, list) or (not raw and not allow_empty):
        raise FileCheckError("Give 1 to 10 paths")
    out: list[str] = []
    for p in raw:
        if not isinstance(p, str):
            raise FileCheckError("Paths must be text")
        p = p.strip()
        parts = p[3:].split("\\")
        head, last = parts[:-1], parts[-1]
        bad_last = (last.replace("*", "").replace("?", "") in (".", "..")
                    or any(c in last for c in ':/"<>|[]') or last.endswith(" "))
        if (len(p) > 1024 or not _DRIVE_PATH.match(p.replace("*", "x").replace("?", "x"))
                or any(x in ("", ".", "..") or x.endswith((".", " ")) or "*" in x or "?" in x for x in head)
                or last == "" or bad_last or (not is_pattern(p) and last.endswith("."))):
            raise FileCheckError(
                f"Not a local path (like C:\\inetpub\\wwwroot\\x.aspx or C:\\inetpub\\wwwroot\\*.aspx): {p[:80]}")
        if p.lower() not in (x.lower() for x in out):
            out.append(p)
    if len(out) > MAX_PATHS:
        raise FileCheckError(f"At most {MAX_PATHS} paths per check")
    return out


def validated_registry(raw: Any) -> list[dict]:
    """Up to 10 exact HKLM/HKU keys, each with an optional value name."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise FileCheckError("Registry checks must be a list")
    out: list[dict] = []
    for item in raw:
        key = (item.get("key") if isinstance(item, dict) else item) or ""
        value = (item.get("value") if isinstance(item, dict) else "") or ""
        if not isinstance(key, str) or not isinstance(value, str):
            raise FileCheckError("Registry keys must be text")
        key, value = key.strip().rstrip("\\"), value.strip()
        if (len(key) > 512 or not _REG_KEY.match(key) or "\\\\" in key
                or len(value) > 256 or any(ord(c) < 32 for c in value)):
            raise FileCheckError(f"Not an exact HKLM or HKU key (like HKLM\\SOFTWARE\\Vendor): {key[:80]}")
        entry = {"key": key, "value": value} if value else {"key": key}
        if entry not in out:
            out.append(entry)
    if len(out) > MAX_REGISTRY:
        raise FileCheckError(f"At most {MAX_REGISTRY} registry checks")
    return out


def registry_label(item: dict) -> str:
    return item["key"] + (f" [{item['value']}]" if item.get("value") else "")


def validated_hashes(extra: Any, match: Any) -> tuple[list[str], list[str]]:
    """(extra digests to compute, indicator hashes to match). An indicator's
    length decides its algorithm (64 SHA-256, 40 SHA-1, 32 MD5); a SHA-1 or
    MD5 indicator asks for that digest. SHA-1/MD5 are for matching only."""
    algos = set()
    for a in extra or []:
        if a not in EXTRA_HASHES:
            raise FileCheckError("Extra hashes may be sha1 and md5 only")
        algos.add(a)
    hashes: list[str] = []
    for h in match or []:
        h = str(h).strip().lower()
        if not h:
            continue
        if len(h) not in _HEX or not _HEX[len(h)].match(h):
            raise FileCheckError(f"Not a SHA-256, SHA-1 or MD5 hash: {h[:70]}")
        if h not in hashes:
            hashes.append(h)
        algos.add({40: "sha1", 32: "md5"}.get(len(h), "sha256"))
    if len(hashes) > MAX_MATCH_HASHES:
        raise FileCheckError(f"At most {MAX_MATCH_HASHES} indicator hashes")
    return [a for a in EXTRA_HASHES if a in algos], hashes


def _caps(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(v) for v in value] if isinstance(value, list) else []


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default if value is None else value


# ── Starting a check ────────────────────────────────────────────────

_SERVER_COLS = """s.id AS server_id, s.tags, a.id AS agent_id, a.platform, a.capabilities, a.status AS agent_status"""
_AGENT_JOIN = """LEFT JOIN LATERAL (
    SELECT * FROM agents x WHERE x.server_id = s.id AND x.revoked_at IS NULL
    ORDER BY (x.status = 'disabled'), x.last_heartbeat_at DESC NULLS LAST LIMIT 1) a ON TRUE"""


async def resolve_servers(db: AsyncSession, *, server_ids: list[str], tags: list[str], group_ids: list[str],
                          visible: Optional[list[str]]) -> list[dict]:
    """Servers named directly (each must exist and be in the caller's scope,
    or the request is refused) plus every server carrying any of the tags or
    in any of the groups (subgroups included), narrowed to the caller's
    scope. Servers without a usable agent are kept (they are recorded as
    unavailable, so coverage counts them), never silently dropped."""
    from app.core import scoping

    rows: dict[str, dict] = {}
    if server_ids:
        found = [dict(r) for r in (await db.execute(text(
            f"SELECT {_SERVER_COLS} FROM servers s {_AGENT_JOIN} WHERE s.id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": server_ids})).mappings().all()]
        if len(found) != len(server_ids) or not all(scoping.entity_visible(r["tags"], visible) for r in found):
            raise FileCheckError("Unknown server or a server outside your scope")
        rows.update((str(r["server_id"]), r) for r in found)
    if tags or group_ids:
        for r in (await db.execute(text(
                f"""SELECT {_SERVER_COLS} FROM servers s {_AGENT_JOIN}
                    WHERE (
                        EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(s.tags, '[]'::jsonb)) t(v)
                                WHERE lower(t.v) = ANY(CAST(:tags AS text[])))
                     OR EXISTS (SELECT 1 FROM device_group_member_closure c
                                WHERE c.asset_kind = 'server' AND c.asset_id = s.id
                                  AND c.group_id = ANY(CAST(:groups AS uuid[]))))
                    LIMIT :cap"""),
                {"tags": [t.lower() for t in tags], "groups": group_ids, "cap": MAX_SERVERS * 4})).mappings().all():
            if scoping.entity_visible(r["tags"], visible):
                rows.setdefault(str(r["server_id"]), dict(r))
    return list(rows.values())


def _unavailable_reason(r: dict) -> Optional[str]:
    if not r["agent_id"]:
        return "no agent"
    if r["platform"] != "windows":
        return "not a Windows agent"
    if CAPABILITY not in _caps(r["capabilities"]):
        return "the agent is older than 1.17.0"
    if r.get("agent_status") == "disabled":
        return "the agent is disabled"
    return None


async def start(db: AsyncSession, *, user, server_ids: list[str], tags: list[str], group_ids: list[str],
                paths: list[str], hash_algorithms: list[str], match_hashes: list[str], reason: Optional[str],
                visible: Optional[list[str]], registry: Optional[list[dict]] = None,
                now: Optional[datetime] = None) -> tuple[str, int]:
    """Queues one check; returns (id, servers). Holds the ``file-check-start``
    advisory lock so the running limit holds across workers."""
    now = now or datetime.now(timezone.utc)
    registry = registry or []
    if not paths and not registry:
        raise FileCheckError("Give paths or registry keys to check")
    server_ids = list(dict.fromkeys(str(s) for s in server_ids))
    tags = list(dict.fromkeys(t.strip() for t in tags if t and t.strip()))
    group_ids = list(dict.fromkeys(str(g) for g in group_ids))
    if not (server_ids or tags or group_ids):
        raise FileCheckError("Choose servers, tags or groups")
    if len(tags) > MAX_SELECTORS or len(group_ids) > MAX_SELECTORS:
        raise FileCheckError(f"At most {MAX_SELECTORS} tags and {MAX_SELECTORS} groups")
    if len(server_ids) > MAX_SERVERS:
        raise FileCheckError(f"At most {MAX_SERVERS} servers per check")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('file-check-start'))"))
    await expire(db, now)
    running = await db.scalar(text(
        "SELECT COUNT(*) FROM file_checks f WHERE f.expires_at > :now AND EXISTS "
        "(SELECT 1 FROM file_check_targets t WHERE t.check_id = f.id AND t.state = 'pending')"), {"now": now})
    if running >= MAX_RUNNING:
        raise FileCheckError(f"{MAX_RUNNING} file checks are already running; wait for one to finish")
    rows = await resolve_servers(db, server_ids=server_ids, tags=tags, group_ids=group_ids, visible=visible)
    if not rows:
        raise FileCheckError("No server matches")
    if len(rows) > MAX_SERVERS:
        raise FileCheckError(f"The selection matches more than {MAX_SERVERS} servers; narrow it")
    expires = now + EXPIRES_AFTER
    check_id = await db.scalar(text(
        "INSERT INTO file_checks (requested_by, requested_name, paths, registry, hash_algorithms, match_hashes, "
        "selection, reason, server_count, created_at, expires_at) "
        "VALUES ((SELECT id FROM users WHERE id = :uid), :name, CAST(:paths AS jsonb), CAST(:reg AS jsonb), "
        "CAST(:algos AS jsonb), CAST(:match AS jsonb), CAST(:sel AS jsonb), :reason, :n, :now, :exp) RETURNING id"),
        {"uid": getattr(user, "id", None), "name": getattr(user, "username", None), "paths": json.dumps(paths),
         "reg": json.dumps(registry),
         "algos": json.dumps(hash_algorithms), "match": json.dumps(match_hashes),
         "sel": json.dumps({"servers": len(server_ids), "tags": tags, "group_ids": group_ids}),
         "reason": (reason or "").strip()[:500] or None, "n": len(rows), "now": now, "exp": expires})
    exact = [p for p in paths if not is_pattern(p)]
    for r in rows:
        why = _unavailable_reason(r)
        v2 = CAPABILITY_V2 in _caps(r["capabilities"])
        # An agent without file_check_v2 is asked the exact paths only.
        params: dict[str, Any] = {"paths": paths if v2 else exact, "file_check_id": str(check_id)}
        if v2 and registry:
            params["registry"] = registry
        if hash_algorithms:
            params["hashes"] = hash_algorithms
        if not why and not v2 and not exact:
            why = OLD_AGENT_REASON
        if why:
            await db.execute(text(
                "INSERT INTO file_check_targets (check_id, server_id, agent_id, state, reason, completed_at) "
                "VALUES (:c, :s, :a, 'unavailable', :why, :now)"),
                {"c": check_id, "s": r["server_id"], "a": r["agent_id"], "why": why, "now": now})
            continue
        command_id = await db.scalar(text(
            "INSERT INTO agent_commands (agent_id, command, params, expires_at, requested_by) "
            "VALUES (:a, 'file_check', CAST(:p AS jsonb), :exp, (SELECT id FROM users WHERE id = :uid)) RETURNING id"),
            {"a": r["agent_id"], "p": json.dumps(params), "exp": expires, "uid": getattr(user, "id", None)})
        await db.execute(text(
            "INSERT INTO file_check_targets (check_id, server_id, agent_id, command_id) VALUES (:c, :s, :a, :cmd)"),
            {"c": check_id, "s": r["server_id"], "a": r["agent_id"], "cmd": command_id})
    return str(check_id), len(rows)


# ── Answers ─────────────────────────────────────────────────────────

def _text(v: Any, n: int) -> Optional[str]:
    return (v[:n] or None) if isinstance(v, str) and v else None


def _time(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and len(v) <= 40 and _TIME.match(v) else None


def _hex(v: Any, n: int) -> Optional[str]:
    v = str(v or "").lower()
    return v if _HEX[n].match(v) else None


def _blank(path: str, reason: str) -> dict:
    return {"path": path, "state": "could_not_check", "reason": reason, "kind": None, "size": None,
            "created": None, "modified": None, "owner": None, "checked_at": None, "sha256": None, "sha1": None,
            "md5": None, "signature": None, "matched": None}


def normalize_files(output: Any, paths: list[str], match_hashes: list[str] = (), *,
                    v2: bool = True) -> list[dict]:
    """The agent's answer, one entry per requested path, every field bounded
    and typed (nothing else of the agent's output is kept). A path the agent
    did not answer could not be checked; one it was never asked is dropped.
    ``matched`` is True when a digest equals an indicator, False when the
    file was hashed and none did, None otherwise. A wildcard path's entry is
    found when any name matched and lists the matches (``matches``, at most
    100, each a file entry); a wildcard asked of an agent without
    file_check_v2 is unavailable."""
    wanted = set(match_hashes)
    got: dict[str, dict] = {}
    by_pattern: dict[str, list[dict]] = {}
    files = output.get("files") if isinstance(output, dict) else None
    for f in (files if isinstance(files, list) else [])[:MAX_PATHS * (MAX_MATCHES + 1)]:
        if not isinstance(f, dict) or not isinstance(f.get("path"), str):
            continue
        pattern = f.get("pattern") if isinstance(f.get("pattern"), str) else None
        state = f.get("state") if f.get("state") in FILE_STATES else "could_not_check"
        found = state == "found"
        kind = f.get("kind") if found and f.get("kind") in KINDS else None
        is_file = found and kind == "file"
        size = f.get("size")
        digests = {"sha256": _hex(f.get("sha256"), 64), "sha1": _hex(f.get("sha1"), 40), "md5": _hex(f.get("md5"), 32)}
        if not is_file:
            digests = dict.fromkeys(digests)
        hashed = [d for d in digests.values() if d]
        entry = {
            "state": state, "reason": _text(f.get("reason"), 200),
            "kind": kind,
            "size": size if is_file and isinstance(size, int) and not isinstance(size, bool) and 0 <= size < 2**63 else None,
            "created": _time(f.get("created")) if found else None,
            "modified": _time(f.get("modified")) if found else None,
            "owner": _text(f.get("owner"), 256) if found else None,
            "checked_at": _time(f.get("checked_at")),
            **digests,
            "signature": f.get("signature") if is_file and f.get("signature") in SIGNATURES else None,
            "matched": (any(d in wanted for d in hashed) if hashed else None) if wanted and is_file else None,
        }
        if pattern:
            by_pattern.setdefault(pattern.lower(), []).append(dict(entry, path=f["path"][:1024]))
        else:
            got[f["path"].lower()] = entry
    out: list[dict] = []
    for p in paths:
        if not is_pattern(p):
            out.append(dict(got[p.lower()], path=p) if p.lower() in got else _blank(p, "not answered by the agent"))
            continue
        if not v2:
            out.append(dict(_blank(p, OLD_AGENT_REASON), state="unavailable", matches=[]))
            continue
        rows = by_pattern.get(p.lower())
        if not rows:
            out.append(dict(_blank(p, "not answered by the agent"), matches=[]))
            continue
        matches = [r for r in rows if r["path"].lower() != p.lower()][:MAX_MATCHES]
        own = next((r for r in rows if r["path"].lower() == p.lower()), None)  # no match / folder missing / refused
        limited = any(r["state"] == "could_not_check" and (r.get("reason") or "").startswith("limit:") for r in rows
                      if r["path"].lower() == p.lower())
        found = [m for m in matches if m["state"] == "found"]
        if found:
            state, reason = "found", ("more than 100 names matched; the first 100 are listed" if limited else None)
        elif own and not matches:
            state, reason = own["state"], own.get("reason")
        elif matches and all(m["state"] == "not_found" for m in matches):
            state, reason = "not_found", None  # every match vanished before it was checked
        else:
            state, reason = "could_not_check", "no match could be checked"
        hashed = [m for m in found if m.get("matched") is not None]
        out.append({**_blank(p, ""), "state": state, "reason": reason, "kind": None,
                    "checked_at": max((m["checked_at"] or "" for m in rows), default="") or None,
                    "matched": (any(m["matched"] for m in hashed) if hashed else None),
                    "matches": matches})
    return out


def normalize_registry(output: Any, items: list[dict], *, v2: bool = True) -> list[dict]:
    """One entry per requested registry item: found / not_found /
    could_not_check (unavailable for an agent without file_check_v2), last
    write, counts, a value's type and size. Never value data."""
    got: dict[tuple, dict] = {}
    rows = output.get("registry") if isinstance(output, dict) else None
    for r in (rows if isinstance(rows, list) else [])[:MAX_REGISTRY]:
        if not isinstance(r, dict) or not isinstance(r.get("key"), str):
            continue
        state = r.get("state") if r.get("state") in FILE_STATES else "could_not_check"
        found = state == "found"
        count = lambda v: v if found and isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2**31 else None
        got[(r["key"].lower(), str(r.get("value") or "").lower())] = {
            "state": state, "reason": _text(r.get("reason"), 200),
            "last_write": _time(r.get("last_write")) if found else None,
            "subkeys": count(r.get("subkeys")), "values": count(r.get("values")),
            "value_type": _text(r.get("value_type"), 32) if found else None,
            "value_size": count(r.get("value_size")),
            "checked_at": _time(r.get("checked_at")),
        }
    out = []
    for item in items:
        base = {"key": item["key"], "value": item.get("value") or None}
        blank = {"last_write": None, "subkeys": None, "values": None, "value_type": None, "value_size": None,
                 "checked_at": None}
        if not v2:
            out.append({**base, **blank, "state": "unavailable", "reason": OLD_AGENT_REASON})
            continue
        hit = got.get((item["key"].lower(), (item.get("value") or "").lower()))
        out.append({**base, **(hit or {**blank, "state": "could_not_check", "reason": "not answered by the agent"})})
    return out


async def record_result(db: AsyncSession, *, command_id, success: bool, output: Any, error: Optional[str]) -> None:
    """commands_result hook: stores the agent's answer on its target row and
    drops the paths from the command (the answer lives only here). A failure
    the agent reports as expiry is unavailable; any other could not check."""
    # The target row is locked and the deadline read in this transaction, so
    # an answer that arrives after the check expired (even before the
    # sweeper ran) is unavailable, never accepted.
    row = (await db.execute(text(
        "SELECT f.paths, f.registry, f.match_hashes, f.expires_at <= NOW() AS expired, a.capabilities "
        "FROM file_check_targets t JOIN file_checks f ON f.id = t.check_id "
        "LEFT JOIN agents a ON a.id = t.agent_id "
        "WHERE t.command_id = :cid AND t.state = 'pending' FOR UPDATE OF t"), {"cid": command_id})).mappings().first()
    if row and row["expired"]:
        await db.execute(text(
            "UPDATE file_check_targets SET state = 'unavailable', completed_at = NOW(), reason = :why "
            "WHERE command_id = :cid AND state = 'pending'"), {"why": EXPIRED_REASON, "cid": command_id})
    elif row:
        if success:
            v2 = CAPABILITY_V2 in _caps(row["capabilities"])
            files = normalize_files(output, _json(row["paths"], []), _json(row["match_hashes"], []), v2=v2)
            reg = normalize_registry(output, _json(row["registry"], []), v2=v2)
            await db.execute(text(
                "UPDATE file_check_targets SET state = 'answered', files = CAST(:f AS jsonb), "
                "registry = CAST(:r AS jsonb), completed_at = NOW() "
                "WHERE command_id = :cid AND state = 'pending'"),
                {"f": json.dumps(files), "r": json.dumps(reg), "cid": command_id})
        else:
            why = (error or "the agent could not run the check")[:300]
            state = "unavailable" if "expired" in why.lower() else "could_not_check"
            await db.execute(text(
                "UPDATE file_check_targets SET state = :st, reason = :why, completed_at = NOW() "
                "WHERE command_id = :cid AND state = 'pending'"), {"st": state, "why": why, "cid": command_id})
    await _strip_command_params(db, command_id=command_id)


async def _strip_command_params(db: AsyncSession, *, command_id=None) -> int:
    """Closed file_check commands keep only the check id (no paths)."""
    where = "id = :cid" if command_id is not None else "status NOT IN ('queued', 'sent')"
    res = await db.execute(text(
        f"""UPDATE agent_commands SET params = jsonb_build_object('file_check_id', params->'file_check_id')
            WHERE command = 'file_check' AND (params ? 'paths' OR params ? 'registry') AND {where}"""),
        {"cid": command_id} if command_id is not None else {})
    return res.rowcount or 0


async def expire(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Servers still pending after their check expired (agent offline or
    disconnected) become unavailable, never "not found"."""
    res = await db.execute(text(
        "UPDATE file_check_targets t SET state = 'unavailable', completed_at = :now, reason = :why "
        "FROM file_checks f WHERE f.id = t.check_id AND t.state = 'pending' AND f.expires_at <= :now"),
        {"now": now or datetime.now(timezone.utc), "why": EXPIRED_REASON})
    return res.rowcount or 0


async def retention_days(db: AsyncSession) -> int:
    """The configured ``process_executions`` retention (default 14, 1-90)."""
    from app.services import storage_service
    from app.services.storage_policy import CATEGORIES

    cat = CATEGORIES["process_executions"]
    days = (await storage_service.get_retention_settings(db))["categories"].get("process_executions")
    try:
        days = int(days) if days is not None else cat["default_days"]
    except (TypeError, ValueError):
        days = cat["default_days"]
    return min(max(days, cat["min_days"]), cat["max_days"])


async def purge(db: AsyncSession, keep_days: int, now: Optional[datetime] = None) -> dict[str, int]:
    """Checks older than the retention days go with their targets, and every
    file_check command (and its result row) older than that."""
    cut = (now or datetime.now(timezone.utc)) - timedelta(days=max(1, keep_days))
    checks = await db.execute(text("DELETE FROM file_checks WHERE created_at < :cut"), {"cut": cut})
    commands = await db.execute(text(
        "DELETE FROM agent_commands WHERE command = 'file_check' AND created_at < :cut"), {"cut": cut})
    # Fleet searches (and their results) follow the same retention.
    searches = await db.execute(text("DELETE FROM fleet_searches WHERE created_at < :cut"), {"cut": cut})
    return {"checks": checks.rowcount or 0, "commands": commands.rowcount or 0,
            "searches": searches.rowcount or 0}


async def sweep(db: AsyncSession, *, do_purge: bool, now: Optional[datetime] = None) -> Optional[dict]:
    """One sweeper pass (one worker at a time): expire, drop paths from
    closed commands, and (hourly) purge by retention."""
    got = await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": SWEEP_LOCK})
    if not got:
        await db.rollback()
        return None
    out = {"expired": await expire(db, now), "stripped": await _strip_command_params(db)}
    if do_purge:
        out.update(await purge(db, await retention_days(db), now))
    await db.commit()
    return out


async def sweeper_loop() -> None:
    """Background task (every worker starts one; the advisory lock keeps
    passes single)."""
    from app.core.database import AsyncSessionLocal

    await asyncio.sleep(20)
    last_purge: Optional[float] = None
    loop = asyncio.get_running_loop()
    while True:
        try:
            do_purge = last_purge is None or loop.time() - last_purge >= PURGE_INTERVAL_S
            async with AsyncSessionLocal() as db:
                done = await sweep(db, do_purge=do_purge)
            if done is not None and do_purge:
                last_purge = loop.time()
                if done.get("checks") or done.get("commands") or done.get("searches"):
                    logger.info("file check retention purge: %s", done)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("file check sweep failed")
        await asyncio.sleep(SWEEP_INTERVAL_S)


# ── Reading ─────────────────────────────────────────────────────────

def path_state(target: dict, path: str) -> str:
    """One server's state for one path: its answer, else the server's own
    state (pending / could_not_check / unavailable)."""
    if target["state"] == "answered":
        f = next((x for x in target["files"] if x["path"] == path), None)
        return f["state"] if f else "could_not_check"
    return target["state"]


def registry_state(target: dict, item: dict) -> str:
    if target["state"] == "answered":
        r = next((x for x in target.get("registry") or []
                  if x["key"] == item["key"] and (x.get("value") or "") == (item.get("value") or "")), None)
        return r["state"] if r else "could_not_check"
    return target["state"]


def summarize(targets: list[dict], paths: list[str], registry: Optional[list[dict]] = None) -> dict:
    """Counts per server state and, per path and registry item, per state (a
    server that did not answer counts for every item), plus indicator
    matches."""
    registry = registry or []
    servers = {s: 0 for s in SERVER_STATES}
    per_path = {p: {**{s: 0 for s in PATH_STATES}, "matched": 0} for p in paths}
    per_key = [{s: 0 for s in PATH_STATES} for _ in registry]
    for t in targets:
        servers[t["state"]] = servers.get(t["state"], 0) + 1
        for p in paths:
            per_path[p][path_state(t, p)] += 1
        for i, item in enumerate(registry):
            per_key[i][registry_state(t, item)] += 1
        if t["state"] == "answered":
            for f in t["files"]:
                if f.get("matched") and f["path"] in per_path:
                    per_path[f["path"]]["matched"] += 1
    return {"servers": servers, "paths": [{"path": p, **per_path[p]} for p in paths],
            "registry": [{"key": item["key"], "value": item.get("value") or None, **per_key[i]}
                         for i, item in enumerate(registry)]}


async def load(db: AsyncSession, check_id: str, *, visible: Optional[list[str]] = None) -> Optional[dict]:
    from app.core import scoping

    head = (await db.execute(text(
        "SELECT id, requested_name, paths, registry, hash_algorithms, match_hashes, selection, reason, server_count, "
        "created_at, expires_at FROM file_checks WHERE id = :id"), {"id": check_id})).mappings().first()
    if not head:
        return None
    paths = _json(head["paths"], [])
    registry = _json(head["registry"], [])
    rows = (await db.execute(text(
        "SELECT t.server_id::text AS server_id, COALESCE(s.display_name, s.hostname) AS server_name, s.tags, "
        "t.state, t.reason, t.files, t.registry, t.completed_at FROM file_check_targets t JOIN servers s ON s.id = t.server_id "
        "WHERE t.check_id = :id ORDER BY server_name"), {"id": check_id})).mappings().all()
    targets = []
    for r in rows:
        if not scoping.entity_visible(r["tags"], visible):
            continue
        targets.append({"server_id": r["server_id"], "server_name": r["server_name"], "state": r["state"],
                        "reason": r["reason"], "files": _json(r["files"], []),
                        "registry": _json(r["registry"], []),
                        "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None})
    return {"id": str(head["id"]), "requested_by": head["requested_name"], "paths": paths, "registry": registry,
            "hash_algorithms": _json(head["hash_algorithms"], []), "match_hashes": _json(head["match_hashes"], []),
            "selection": _json(head["selection"], {}), "reason": head["reason"],
            "server_count": head["server_count"], "created_at": head["created_at"].isoformat(),
            "expires_at": head["expires_at"].isoformat(), "targets": targets,
            "summary": summarize(targets, paths, registry)}


async def recent(db: AsyncSession, limit: int = 20) -> list[dict]:
    rows = (await db.execute(text(
        "SELECT f.id::text AS id, f.requested_name, f.paths, f.registry, f.server_count, f.created_at, "
        "COUNT(t.server_id) FILTER (WHERE t.state = 'pending') AS pending "
        "FROM file_checks f LEFT JOIN file_check_targets t ON t.check_id = f.id "
        "GROUP BY f.id ORDER BY f.created_at DESC LIMIT :n"), {"n": limit})).mappings().all()
    return [{"id": r["id"], "requested_by": r["requested_name"], "paths": _json(r["paths"], []),
             "registry": [registry_label(x) for x in _json(r["registry"], [])],
             "server_count": r["server_count"], "created_at": r["created_at"].isoformat(),
             "running": bool(r["pending"])} for r in rows]
