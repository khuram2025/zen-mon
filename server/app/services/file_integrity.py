"""File integrity monitoring (NemesIIS Phase 4; Windows agent 1.19.0).

Windows agents announcing ``file_integrity_v1`` watch the folders an agent
policy names (``cardinality_limits.file_integrity``, off by default) and
report what changed in them: created, modified (old and new SHA-256),
renamed, deleted and permissions changed (owner and DACL), with the
embedded signature and publisher of programs. The agent opens each folder
only inside its local ``file_check`` allow/deny lists and the drive-letter
guard, which a controller config can never change; never file content. See
``docs/file-integrity.md``.

The appliance validates the policy, sends it only to capable Windows agents
while it is on, stores each change (``host_file_events``, retention category
``file_events``) and the agent's per-folder status (``agents.file_integrity_status``).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

CAPABILITY = "file_integrity_v1"
POLICY_KEY = "file_integrity"
TABLE = "host_file_events"

MAX_ROOTS = 20
MAX_EXCLUDE = 50
DEFAULT_POLICY: dict[str, Any] = {
    "enabled": False, "paths": [], "exclude": [], "max_files": 20000,
    "hash_bytes_per_minute": 256 * 1024 * 1024, "max_file_bytes": 64 * 1024 * 1024,
    # The IIS preset: also watch the folders of the sites in IIS's own
    # configuration and the configuration folder (the agent reads them).
    "iis_sites": False,
}
IIS_STATES = ("ok", "not_installed", "error")
# The agent's own limits (internal/collectors/fim.go) bound these too.
_BOUNDS = {"max_files": (100, 100000), "hash_bytes_per_minute": (1 << 20, 2 << 30),
           "max_file_bytes": (64 << 10, 1 << 30)}

ACTIONS = ("created", "modified", "renamed", "deleted", "permissions_changed")
KINDS = ("file", "directory", "unknown")  # unknown: a transient path (gone before compared)
ACTION_LABELS = {"created": "Created", "modified": "Modified", "renamed": "Renamed", "deleted": "Deleted",
                 "permissions_changed": "Permissions changed"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SID = re.compile(r"^S-1-[0-9]+(-[0-9]+){0,15}$")
_MAX_PATH = 1024
_BAD_PATH_CHARS = set(':/*?"<>|')


# ── Policy ──────────────────────────────────────────────────────────

def _folder_ok(p: str) -> str | None:
    """Why a folder cannot be watched, or None: an exact local drive-letter
    folder (the agent's guard: no device, UNC or relative paths, no
    wildcards, no "." / ".." parts), never a whole drive."""
    if not isinstance(p, str) or not 4 <= len(p) <= 260:
        return "must be an exact folder such as C:\\inetpub\\wwwroot"
    if not re.match(r"^[A-Za-z]:\\", p):
        return "must start with a drive letter (C:\\…); network and device paths are not watched"
    if any(ch in _BAD_PATH_CHARS for ch in p[2:]) or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in p):
        return "must not contain wildcards or the characters : / * ? \" < > |"
    for part in p[3:].rstrip("\\").split("\\"):
        if part in ("", ".", "..") or part.endswith(".") or part.endswith(" "):
            return "must not contain empty, \".\" or \"..\" parts"
    return None


def validated_policy(raw: Any) -> dict[str, Any]:
    """The policy's file integrity settings, complete and bounded (ValueError otherwise)."""
    if raw is None:
        return json.loads(json.dumps(DEFAULT_POLICY))
    if not isinstance(raw, dict):
        raise ValueError("file_integrity must be an object")
    unknown = set(raw) - set(DEFAULT_POLICY)
    if unknown:
        raise ValueError(f"file_integrity: unknown setting {sorted(unknown)[0]}")
    out = json.loads(json.dumps(DEFAULT_POLICY))
    for key in ("enabled", "iis_sites"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"file_integrity.{key} must be true or false")
            out[key] = raw[key]
    paths = raw.get("paths", [])
    if not isinstance(paths, list) or len(paths) > MAX_ROOTS:
        raise ValueError(f"file_integrity.paths must list at most {MAX_ROOTS} folders")
    seen = set()
    for item in paths:
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict) or set(item) - {"path", "recursive"}:
            raise ValueError("file_integrity.paths entries are {path, recursive}")
        raw_path = item.get("path")
        path = raw_path.strip().rstrip("\\") if isinstance(raw_path, str) else ""
        why = "must be a folder, not a whole drive" if re.match(r"^[A-Za-z]:$", path) else _folder_ok(path)
        if why:
            raise ValueError(f"file_integrity folder {path or raw_path!r} {why}")
        recursive = item.get("recursive", True)
        if not isinstance(recursive, bool):
            raise ValueError("file_integrity.paths recursive must be true or false")
        if path.lower() in seen:
            continue
        seen.add(path.lower())
        out["paths"].append({"path": path, "recursive": recursive})
    exclude = raw.get("exclude", [])
    if not isinstance(exclude, list) or len(exclude) > MAX_EXCLUDE:
        raise ValueError(f"file_integrity.exclude must list at most {MAX_EXCLUDE} patterns")
    for pat in exclude:
        if not isinstance(pat, str) or not pat.strip() or len(pat) > 128 or \
                any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in pat) or any(ch in ':"<>|' for ch in pat):
            raise ValueError("file_integrity.exclude patterns are names or relative paths with * and ? (≤128)")
        if pat.strip() not in out["exclude"]:
            out["exclude"].append(pat.strip())
    for key, (lo, hi) in _BOUNDS.items():
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise ValueError(f"file_integrity.{key} must be an integer between {lo} and {hi}")
            out[key] = v
    if out["enabled"] and not out["paths"] and not out["iis_sites"]:
        raise ValueError("file_integrity: name at least one folder to watch, or watch the IIS sites")
    return out


def policy_of(limits: Any) -> dict[str, Any]:
    """The settings stored in a policy's limits; a stored block the validator
    refuses (it cannot be saved) counts as off."""
    raw = limits.get(POLICY_KEY) if isinstance(limits, dict) else None
    try:
        return validated_policy(raw)
    except ValueError:
        return validated_policy(None)


def config_for_agent(limits: Any, capabilities: list[str], platform: str | None) -> dict[str, Any] | None:
    """What /agents/config sends as ``file_integrity``: only to Windows agents
    with the capability, and only while it is on."""
    if platform != "windows" or CAPABILITY not in capabilities:
        return None
    policy = policy_of(limits)
    return policy if policy["enabled"] else None


# ── Status (the batch's "file_integrity" block) ─────────────────────

ROOT_STATES = ("ok", "baselining", "limit", "refused", "error")
STATUS_STALE_S = 15 * 60  # the agent reports at least every 5 minutes while on


def validate_status(raw: Any) -> dict[str, Any] | None:
    """The status block, bounded; None when unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("roots"), list):
        return None
    roots = []
    for r in raw["roots"][:MAX_ROOTS * 2]:
        if not isinstance(r, dict) or r.get("state") not in ROOT_STATES:
            continue
        roots.append({"path": _text(r.get("path"), _MAX_PATH), "recursive": r.get("recursive") is True,
                      "state": r["state"], "files": _uint(r.get("files")),
                      "error": _text(r.get("error"), 256) or None,
                      "source": "iis" if r.get("source") == "iis" else None})
    out = {"roots": roots, "events": _uint(raw.get("events")), "pending": _uint(raw.get("pending")),
           "not_hashed": _uint(raw.get("not_hashed")), "overflows": _uint(raw.get("overflows")),
           "max_files": _uint(raw.get("max_files")), "cut": raw.get("cut") is True}
    iis = raw.get("iis")
    if isinstance(iis, dict) and iis.get("state") in IIS_STATES:
        skipped = iis.get("skipped") if isinstance(iis.get("skipped"), dict) else {}
        out["iis"] = {"state": iis["state"], "sites": _uint(iis.get("sites")),
                      "skipped": {k: _uint(skipped.get(k)) for k in ("variable", "not_local", "limit")},
                      "error": _text(iis.get("error"), 256) or None}
    return out


async def record_status(db, agent_id: str, inventory: Any) -> None:
    """Stores the block when the batch carries one (results ingest)."""
    from sqlalchemy import text

    block = validate_status(inventory.get(POLICY_KEY) if isinstance(inventory, dict) else None)
    if block is None:
        return
    await db.execute(text("UPDATE agents SET file_integrity_status = CAST(:st AS jsonb), "
                          "file_integrity_status_at = NOW() WHERE id = :id"),
                     {"st": json.dumps(block), "id": agent_id})


# ── Events ──────────────────────────────────────────────────────────

def _text(v: Any, limit: int) -> str:
    return str(v if v is not None else "").strip()[:limit]


def _uint(v: Any) -> int:
    if isinstance(v, bool):
        return 0
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if 0 <= n < 2**63 else 0


def _time(v: Any, *, required: bool) -> datetime | None:
    s = str(v or "")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?Z$", s)
    if not m:
        if required:
            raise ValueError("file_event detected_at must be an ISO UTC time")
        return None
    frac = (m.group(2) or ".0")[1:7].ljust(6, "0")
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(microsecond=int(frac), tzinfo=timezone.utc)


def _hash(v: Any, name: str) -> str:
    h = str(v or "").lower()
    if h and not _HEX64.match(h):
        raise ValueError(f"file_event {name} must be 64 hex characters")
    return h


def _sid(v: Any) -> str:
    s = _text(v, 184)
    return s if _SID.match(s) else ""


def normalize(data: dict) -> dict[str, Any]:
    """One change as stored (ValueError when it is not one)."""
    from app.services.process_executions import _SIGNATURE_STATES

    if not isinstance(data, dict):
        raise ValueError("file_event data must be an object")
    uid = str(data.get("event_uid") or "")
    if not _HEX64.match(uid):
        raise ValueError("file_event event_uid must be 64 hex characters")
    action = data.get("action")
    if action not in ACTIONS:
        raise ValueError("file_event action unknown")
    path = _text(data.get("path"), _MAX_PATH)
    if not re.match(r"^[A-Za-z]:\\", path):
        raise ValueError("file_event path must be a drive-letter path")
    old_path = _text(data.get("old_path"), _MAX_PATH) if action == "renamed" else ""
    modified = _time(data.get("modified"), required=False)
    return {
        "event_uid": uid,
        "event_time": _time(data.get("detected_at"), required=True),
        "action": action,
        "kind": data.get("kind") if data.get("kind") in KINDS else "file",
        "root": _text(data.get("root"), _MAX_PATH),
        "path": path,
        "old_path": old_path,
        "file_name": re.split(r"\\", path)[-1].lower(),
        "sha256": _hash(data.get("sha256"), "sha256"),
        "old_sha256": _hash(data.get("old_sha256"), "old_sha256"),
        "size": _uint(data.get("size")),
        "old_size": _uint(data.get("old_size")),
        "hash_state": _text(data.get("hash_state"), 64),
        "modified_at": modified,
        "owner": _sid(data.get("owner")),
        "old_owner": _sid(data.get("old_owner")),
        "signature": data.get("signature") if data.get("signature") in _SIGNATURE_STATES else "",
        "publisher": _text(data.get("publisher"), 256),
        # Created and deleted before the agent could compare it (only these two actions).
        "transient": 1 if data.get("transient") is True and action in ("created", "deleted") else 0,
    }


COLUMNS = ["server_id", "agent_id", "event_time", "received_at", "event_uid", "action", "kind", "root", "path",
           "old_path", "file_name", "sha256", "old_sha256", "size", "old_size", "hash_state", "modified_at",
           "owner", "old_owner", "signature", "publisher", "transient"]
MAX_PER_ENVELOPE = 2000


def insert(client, agent_id: str, server_id: str, rows: list[dict]) -> int:
    """KIND_INSERTERS entry for ``file_event``. Rows were validated when the
    batch was parsed; duplicates collapse by event_uid (the table also
    replaces by it)."""
    if len(rows) > MAX_PER_ENVELOPE:
        raise ValueError(f"at most {MAX_PER_ENVELOPE} file events per envelope")
    received = datetime.now(timezone.utc)
    by_uid = {}
    for r in rows:
        e = normalize(r)
        by_uid[e["event_uid"]] = e
    data = [[server_id, agent_id, e["event_time"], received] + [e[c] for c in COLUMNS[4:]] for e in by_uid.values()]
    if data:
        client.insert(TABLE, data, column_names=COLUMNS)
    return len(rows)


# ── Reading ─────────────────────────────────────────────────────────

def query_sql(*, action: str | None, path: str | None, sha256: str | None) -> tuple[str, dict]:
    """The list query (FINAL: one row per change)."""
    where = ["server_id = {server_id:UUID}", "event_time >= {since:DateTime64(3)}", "event_time < {until:DateTime64(3)}"]
    params: dict[str, Any] = {}
    if action in ACTIONS:
        where.append("action = {action:String}")
        params["action"] = action
    if path:
        where.append("(positionCaseInsensitive(path, {path:String}) > 0 "
                     "OR positionCaseInsensitive(old_path, {path:String}) > 0)")
        params["path"] = path.strip()[:256]
    if sha256:
        if not _HEX64.match(sha256.lower()):
            raise ValueError("sha256 must be 64 hex characters")
        where.append("(sha256 = {sha256:String} OR old_sha256 = {sha256:String})")
        params["sha256"] = sha256.lower()
    cols = ", ".join(c for c in COLUMNS if c not in ("server_id", "agent_id"))
    sql = (f"SELECT {cols} FROM {TABLE} FINAL WHERE {' AND '.join(where)} "
           "ORDER BY event_time DESC, event_uid LIMIT {limit:UInt32}")
    return sql, params


def present(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        r = dict(r)
        r["transient"] = bool(r.get("transient"))
        for key in ("event_time", "received_at", "modified_at"):
            t = r.get(key)
            if isinstance(t, datetime):
                t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)  # the columns are UTC
                r[key] = None if t.year <= 1970 else t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        out.append(r)
    return out


def window(hours: int, until: datetime | None = None) -> tuple[datetime, datetime]:
    until = until or datetime.now(timezone.utc)
    return until - timedelta(hours=max(1, min(hours, 24 * 90))), until
