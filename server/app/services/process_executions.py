"""Process execution record (NemesIIS Phase 2, part 1; agent 1.17.0).

Windows agents announcing ``process_exec_v1`` read process starts from
Security 4688 and Sysmon 1 (exits 4689 / Sysmon 5 as an option) with their
own bookmarks, so every start is recorded however short-lived. The stream is
off by default and turned on per agent policy
(``cardinality_limits.process_execution``); see
``docs/process-execution-record.md``.

Command lines never reach the appliance raw. The agent shapes them (default:
executable and known option names) or, when an administrator opted the
policy into ``masked``, keeps the executable, allowlisted switch names and
fixed keyword values and replaces every other argument (paths, URLs,
numbers, unknown options, secrets) before spooling; input it cannot parse is
dropped, never sent raw. The appliance stores what it receives, refuses a
record whose mode is not one of those, and shows masked command lines only
to administrators. Nothing here searches, exports or forwards command-line
text.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

CAPABILITY = "process_exec_v1"
POLICY_KEY = "process_execution"
SOURCES = ("security_4688", "sysmon_1")
COMMAND_LINE_MODES = ("shape", "masked")
TABLE = "host_process_executions"

DEFAULT_POLICY: dict[str, Any] = {
    "enabled": False, "sources": list(SOURCES), "exits": False, "command_line": "shape",
    "hash": True, "max_events": 500, "max_bytes": 524288,
}
_BOUNDS = {"max_events": (50, 2000), "max_bytes": (65536, 2097152)}

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ACTIONS = ("start", "exit")
_HASH_STATES = ("ok", "unavailable", "too_large", "budget", "not_a_file", "not_local", "disabled", "skipped")
_SIGNATURE_STATES = ("signed", "signed_catalog", "unsigned", "invalid", "untrusted", "error", "unavailable",
                     "not_local", "not_a_file", "too_large", "budget", "disabled", "not_checked")
_STORED_MODES = ("shape", "masked", "absent", "refused")
_MAX_PATH = 1024
_MAX_CMD = 2048


def validated_policy(raw: Any) -> dict[str, Any]:
    """The policy's record settings, complete and bounded (ValueError otherwise)."""
    if raw is None:
        return dict(DEFAULT_POLICY)
    if not isinstance(raw, dict):
        raise ValueError("process_execution must be an object")
    unknown = set(raw) - set(DEFAULT_POLICY)
    if unknown:
        raise ValueError(f"process_execution: unknown setting {sorted(unknown)[0]}")
    out = dict(DEFAULT_POLICY)
    for key in ("enabled", "exits", "hash"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"process_execution.{key} must be true or false")
            out[key] = raw[key]
    if "sources" in raw:
        sources = raw["sources"]
        if not isinstance(sources, list) or not sources or any(s not in SOURCES for s in sources):
            raise ValueError(f"process_execution.sources must name one or more of {', '.join(SOURCES)}")
        out["sources"] = [s for s in SOURCES if s in sources]
    if "command_line" in raw:
        if raw["command_line"] not in COMMAND_LINE_MODES:
            raise ValueError("process_execution.command_line must be shape or masked")
        out["command_line"] = raw["command_line"]
    for key, (lo, hi) in _BOUNDS.items():
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise ValueError(f"process_execution.{key} must be an integer between {lo} and {hi}")
            out[key] = v
    return out


def policy_of(limits: Any) -> dict[str, Any]:
    """The record settings stored in a policy's limits; a stored block the
    validator refuses (it cannot be saved) counts as off."""
    raw = limits.get(POLICY_KEY) if isinstance(limits, dict) else None
    try:
        return validated_policy(raw)
    except ValueError:
        return dict(DEFAULT_POLICY)


def needs_admin(before: Any, after: Any) -> bool:
    """Whether a policy change needs an administrator: turning masked command
    lines on (or keeping them while changing the record's settings)."""
    old, new = policy_of(before), policy_of(after)
    if new["command_line"] != "masked" or not new["enabled"]:
        return False
    return old != new


def config_for_agent(limits: Any, capabilities: list[str], platform: str | None) -> dict[str, Any] | None:
    """What /agents/config sends as ``process_execution``: only to Windows
    agents with the capability, and only while the record is on."""
    if platform != "windows" or CAPABILITY not in capabilities:
        return None
    policy = policy_of(limits)
    return policy if policy["enabled"] else None


# ── Source health (the batch's "process_execution" block) ──────────

SOURCE_STATES = ("ok", "absent", "error")
STATUS_STALE_S = 15 * 60  # the agent reports at least every 5 minutes while on


def validate_status(raw: Any) -> dict[str, Any] | None:
    """The record's status block, bounded; None when unusable."""
    if not isinstance(raw, dict):
        return None
    sources = []
    for s in (raw.get("sources") if isinstance(raw.get("sources"), list) else [])[:4]:
        if not isinstance(s, dict) or s.get("source") not in SOURCES or s.get("state") not in SOURCE_STATES:
            continue
        sources.append({
            "source": s["source"], "state": s["state"], "channel": _text(s.get("channel"), 128),
            "error": _text(s.get("error"), 256) or None, "gap": s.get("gap") is True,
            "backlog": s.get("backlog") is True, "collected": _uint(s.get("collected")),
            "undecodable": _uint(s.get("undecodable")), "last_event_at": _text(s.get("last_event_at"), 40) or None,
        })
    if not sources:
        return None
    mode = raw.get("command_line") if raw.get("command_line") in COMMAND_LINE_MODES else None
    return {"sources": sources, "command_line": mode, "hash": raw.get("hash") is True,
            "exits": raw.get("exits") is True, "events": _uint(raw.get("events")),
            "checked_at": _text(raw.get("checked_at"), 40) or None}


async def record_status(db, agent_id: str, inventory: Any) -> None:
    """Stores the block when the batch carries one (results ingest)."""
    from sqlalchemy import text
    import json

    block = validate_status(inventory.get(POLICY_KEY) if isinstance(inventory, dict) else None)
    if block is None:
        return
    await db.execute(text("UPDATE agents SET process_execution_status = CAST(:st AS jsonb), "
                          "process_execution_status_at = NOW() WHERE id = :id"),
                     {"st": json.dumps(block), "id": agent_id})


# ── Command-line grammar (mirrors the agent; tests read its Go lists) ──
#
# What the agent can produce, and nothing else, is stored: the image name
# (or [IMAGE]), then per argument a placeholder, an allowlisted option name,
# "name=[VALUE]" / "name=[REDACTED]" / "name=<keyword>", or (masked) a fixed
# keyword; or the image name and [UNPARSEABLE]. Any other text sent under
# shape or masked is not stored: the record keeps mode "refused".

SHAPE_SAFE_OPTIONS = frozenset({
    "--bind", "--config", "--debug", "--environment", "--host", "--instance", "--listen", "--mode", "--port",
    "--profile", "--service", "--verbose", "-c", "-d", "-h", "-v"})
SHAPE_SENSITIVE_OPTIONS = frozenset({
    "--access-key", "--api-key", "--apikey", "--authorization", "--client-secret", "--connection-string",
    "--credential", "--password", "--passwd", "--pwd", "--secret", "--token", "-p", "-u"})
MASKED_KNOWN_OPTIONS = frozenset({
    "-noprofile", "-nop", "-noninteractive", "-noni", "-executionpolicy", "-ep", "-exec", "-windowstyle",
    "-command", "-file", "-nologo", "-sta", "-mta", "-version", "-inputformat", "-outputformat",
    "/quiet", "/norestart", "/passive", "/qn", "/qb", "/log", "/all", "/query", "/create", "/delete",
    "/run", "/end", "/change", "/tn", "/tr", "/sc", "/st", "/ru", "/mo", "/f", "/rl", "/it",
    "-jar", "-cp", "-classpath", "--version", "--help", "--config", "--service", "--verbose", "--profile",
    "-service", "-config", "-install", "-uninstall", "-start", "-stop",
    "-encodedcommand", "-enc", "-ec", "/rp", "--password", "--token", "--secret", "--api-key",
}) | SHAPE_SAFE_OPTIONS
MASKED_KNOWN_VALUES = frozenset({
    "bypass", "unrestricted", "remotesigned", "allsigned", "restricted", "hidden", "minimized", "maximized",
    "normal", "true", "false", "yes", "no", "on", "off", "onstart", "onlogon", "onidle", "once", "minute",
    "hourly", "daily", "weekly", "monthly", "system", "highest", "limited", "text", "xml"})
_PLACEHOLDERS = frozenset({"[ARG]", "[OPTION]", "[REDACTED]"})
_SINGLE_LETTER = re.compile(r"^[-/]{1,2}[A-Za-z0-9_.]$")


def _masked_name(name: str) -> bool:
    return bool(_SINGLE_LETTER.match(name)) or name.lower() in MASKED_KNOWN_OPTIONS


def _token_ok(tok: str, mode: str) -> bool:
    if tok in _PLACEHOLDERS:
        return True
    name, sep, value = tok.partition("=")
    if mode == "shape":
        if not sep:
            return tok in SHAPE_SAFE_OPTIONS
        return (value == "[VALUE]" and name in SHAPE_SAFE_OPTIONS) or \
            (value == "[REDACTED]" and name in SHAPE_SENSITIVE_OPTIONS)
    if not sep:
        return _masked_name(tok) or tok.lower() in MASKED_KNOWN_VALUES
    return _masked_name(name) and (value in ("[VALUE]", "[REDACTED]") or value.lower() in MASKED_KNOWN_VALUES)


def command_line_allowed(line: str, image: str, mode: str) -> bool:
    """Whether ``line`` is something the agent produces for ``image`` in ``mode``."""
    head = image_name_as_sent(image)
    for name in (head, "[IMAGE]"):
        if not name or not line.startswith(name):
            continue
        rest = line[len(name):]
        if rest == "" or rest == " [UNPARSEABLE]":
            return True
        if not rest.startswith(" "):
            continue
        tokens = rest[1:].split(" ")
        if len(line.encode()) >= _MAX_CMD - 64 and tokens and not _token_ok(tokens[-1], mode):
            tokens = tokens[:-1]  # the agent cuts a long line at 2,048 bytes, inside a token
        if tokens and all(_token_ok(t, mode) for t in tokens):
            return True
    return False


def image_name_as_sent(image: str) -> str:
    """The image's file name as the agent writes it (original case, ≤255 bytes)."""
    name = re.split(r"[\\/]", image.strip())[-1] if image else ""
    return name.encode()[:255].decode(errors="ignore")


def _text(v: Any, limit: int) -> str:
    return str(v or "").strip()[:limit]


def _uint(v: Any) -> int:
    if isinstance(v, bool):
        return 0
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if 0 <= n < 2**32 else 0


def _record_id(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2**63 else 0


def _time(v: Any) -> datetime:
    s = str(v or "")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?Z$", s)
    if not m:
        raise ValueError("process_exec event_time must be an ISO UTC time")
    frac = (m.group(2) or ".0")[1:7].ljust(6, "0")
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(
        microsecond=int(frac), tzinfo=timezone.utc)


def image_name(path: str) -> str:
    return re.split(r"[\\/]", path)[-1].lower() if path else ""


def normalize(data: dict) -> dict[str, Any]:
    """One record as stored (ValueError when it is not one)."""
    if not isinstance(data, dict):
        raise ValueError("process_exec data must be an object")
    uid = str(data.get("event_uid") or "")
    if not _HEX64.match(uid):
        raise ValueError("process_exec event_uid must be 64 hex characters")
    source = data.get("source")
    action = data.get("action")
    if source not in SOURCES or action not in _ACTIONS:
        raise ValueError("process_exec source/action unknown")
    mode = data.get("command_line_mode") if action == "start" else "absent"
    if mode not in _STORED_MODES:
        raise ValueError("process_exec command_line_mode must be shape, masked or absent")
    image = _text(data.get("image"), _MAX_PATH)
    command_line = _text(data.get("command_line"), _MAX_CMD) if mode != "absent" else ""
    if mode in COMMAND_LINE_MODES and not command_line_allowed(command_line, image, mode):
        # Not what an agent produces: never stored, the record says so.
        mode, command_line = "refused", ""
    sha = str(data.get("sha256") or "").lower()
    if sha and not _HEX64.match(sha):
        raise ValueError("process_exec sha256 must be 64 hex characters")
    hash_status = data.get("hash_status") or ""
    if action == "start" and hash_status not in _HASH_STATES:
        hash_status = "unavailable"
    return {
        "event_uid": uid,
        "event_time": _time(data.get("event_time")),
        "source": source,
        "action": action,
        "record_id": _record_id(data.get("record_id")),
        "pid": _uint(data.get("pid")),
        "parent_pid": _uint(data.get("parent_pid")),
        "process_guid": _text(data.get("process_guid"), 64),
        "parent_process_guid": _text(data.get("parent_process_guid"), 64),
        "image": image,
        "image_name": image_name(image),
        "parent_image": _text(data.get("parent_image"), _MAX_PATH),
        "command_line": command_line,
        "command_line_mode": mode,
        "user": _text(data.get("user"), 256),
        "user_sid": _text(data.get("user_sid"), 128),
        "logon_id": _text(data.get("logon_id"), 32),
        "elevation": _text(data.get("elevation"), 16),
        "integrity": _text(data.get("integrity"), 16),
        "sha256": sha,
        "hash_status": hash_status if action == "start" else "",
        "hash_source": _text(data.get("hash_source"), 16),
        "signature": data.get("signature") if action == "start" and data.get("signature") in _SIGNATURE_STATES else "",
        "exit_status": _text(data.get("exit_status"), 32),
    }


COLUMNS = ["server_id", "agent_id", "event_time", "received_at", "event_uid", "source", "action", "record_id",
           "pid", "parent_pid", "process_guid", "parent_process_guid", "image", "image_name", "parent_image",
           "command_line", "command_line_mode", "user", "user_sid", "logon_id", "elevation", "integrity",
           "sha256", "hash_status", "hash_source", "signature", "exit_status"]


def insert(client, agent_id: str, server_id: str, rows: list[dict]) -> int:
    """KIND_INSERTERS entry for ``process_exec``. Rows were validated when the
    batch was parsed; duplicates within a batch collapse by event_uid (the
    table also replaces by it)."""
    if len(rows) > 2000:
        raise ValueError("at most 2000 process executions per envelope")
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

MAX_LIST = 1000


def query_sql(*, action: str | None, image: str | None, user: str | None, sha256: str | None) -> tuple[str, dict]:
    """The list query (FINAL: one row per event). Filters match the image
    name, account or hash only; command-line text is never searchable."""
    where = ["server_id = {server_id:UUID}", "event_time >= {since:DateTime64(3)}", "event_time < {until:DateTime64(3)}"]
    params: dict[str, Any] = {}
    if action in _ACTIONS:
        where.append("action = {action:String}")
        params["action"] = action
    if image:
        where.append("positionCaseInsensitive(image_name, {image:String}) > 0")
        params["image"] = image.strip().lower()[:256]
    if user:
        where.append("(positionCaseInsensitive(user, {user:String}) > 0 OR user_sid = {user:String})")
        params["user"] = user.strip()[:256]
    if sha256:
        if not _HEX64.match(sha256.lower()):
            raise ValueError("sha256 must be 64 hex characters")
        where.append("sha256 = {sha256:String}")
        params["sha256"] = sha256.lower()
    cols = ", ".join(c for c in COLUMNS if c not in ("server_id", "agent_id"))
    sql = (f"SELECT {cols} FROM {TABLE} FINAL WHERE {' AND '.join(where)} "
           "ORDER BY event_time DESC, event_uid LIMIT {limit:UInt32}")
    return sql, params


def link_parents(rows: list[dict]) -> list[dict]:
    """Adds ``parent_uid``: the start of the same server whose process GUID
    (Sysmon) or PID is the row's parent and that started at or before it,
    the latest such start (PIDs are reused). Rows are dicts with event_time,
    event_uid, pid, parent_pid, process_guid, parent_process_guid, action."""
    starts = sorted((r for r in rows if r["action"] == "start"), key=lambda r: r["event_time"])
    by_guid = {r["process_guid"]: r for r in starts if r.get("process_guid")}
    by_pid: dict[int, list[dict]] = {}
    for r in starts:
        by_pid.setdefault(r["pid"], []).append(r)
    for r in rows:
        parent = None
        if r.get("parent_process_guid") and r["parent_process_guid"] in by_guid:
            parent = by_guid[r["parent_process_guid"]]
        elif r["action"] == "start" and r.get("parent_pid"):
            for cand in reversed(by_pid.get(r["parent_pid"], [])):
                if cand["event_time"] <= r["event_time"] and cand["event_uid"] != r["event_uid"]:
                    parent = cand
                    break
        r["parent_uid"] = parent["event_uid"] if parent else None
    return rows


def present(rows: list[dict], *, admin: bool) -> list[dict]:
    """Rows as the API returns them. A masked command line is shown only to
    administrators; others see that one exists, never its text."""
    out = []
    for r in rows:
        r = dict(r)
        for key in ("event_time", "received_at"):
            t = r.get(key)
            if isinstance(t, datetime):
                t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)  # the columns are UTC
                r[key] = t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        if r.get("command_line_mode") == "masked" and not admin:
            r["command_line"] = None
            r["command_line_hidden"] = True
        # 4688 may name only a SID (account "-"): show the SID in its place.
        r["account"] = r.get("user") or r.get("user_sid") or None
        out.append(r)
    return out


def window(hours: int, until: datetime | None = None) -> tuple[datetime, datetime]:
    until = until or datetime.now(timezone.utc)
    return until - timedelta(hours=max(1, min(hours, 24 * 30))), until
