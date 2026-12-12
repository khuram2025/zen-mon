"""Alert rules on file integrity changes (NemesIIS plan, Phase 4).

A server rule with metric ``host_file_change`` fires on a change the agents'
file integrity record already reports ("a program was added under
C:\\inetpub", "web.config changed"). Like Windows event rules
(``windows_event_alerts``) it matches what was sent and never makes the agent
watch more: the server's policy must watch the folder (``file_integrity``).

What a rule matches (``alert_rules.file_match``, migrate-234)::

    {"actions": ["created", "modified", "renamed"],
     "folder": "C:\\\\inetpub",                        # optional: under this folder
     "extensions": ["exe", "dll", "aspx"],            # optional, <= 30
     "names": ["web.config"],                         # optional, <= 20 exact file names
     "trusted_publishers": ["Microsoft Corporation"]}  # optional, <= 20

Folder, extensions and names are compared ignoring case; a rename matches on
its new or old path. A change whose file carries a valid embedded signature
from a trusted publisher never matches (``signed`` with that publisher name),
so updates of signed programs from named vendors stay quiet. A transient
create + delete (a file gone before it was compared) has no signature and
matches like any other.

The steps are those of Windows event rules:

1. **Results ingest** (:func:`record_matches`, after the batch's file changes
   are stored) records matches in ``server_file_matches``: at most
   :data:`ROWS_PER_CONDITION` rows per rule, action and batch, the rest
   counted (``extra_count``). Matching never fails ingest.
2. **The host rule evaluator** (:func:`evaluate_rule`) applies scope,
   exclusions and maintenance (changes on a server in maintenance are kept in
   the file change record; the match is ``not_judged`` and nothing pages),
   drops matches first seen more than :data:`FIRE_WINDOW_S` after arrival
   (``stale``) and raises event alerts through ``event_alerts``: one open row
   per rule + server + action (``metadata.file_change``; dedupe
   ``rule:<id>:file:<action>``). Repeats are counted and page again only
   after the rule's cooldown; ``alert_expiry`` closes rows silently after the
   event-alert window. A file change never "recovers".
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from app.services import event_alerts

logger = logging.getLogger(__name__)

METRIC = "host_file_change"
ACTIONS = ("created", "modified", "renamed", "deleted", "permissions_changed")
ACTION_WORDS = {"created": "added", "modified": "changed", "renamed": "renamed", "deleted": "deleted",
                "permissions_changed": "permissions changed"}
MAX_EXTENSIONS = 30
MAX_NAMES = 20
MAX_PUBLISHERS = 20
ROWS_PER_CONDITION = 10
FIRE_WINDOW_S = 3600
KEEP_DAYS = 7
EVALUATE_LIMIT = 5000
TRUSTED_SIGNATURE = "signed"     # a valid embedded signature (process_executions._SIGNATURE_STATES)

_FOLDER = re.compile(r"^[A-Za-z]:\\(?:[^\\/:*?\"<>|\x00-\x1f]+(?:\\[^\\/:*?\"<>|\x00-\x1f]+)*)?$")
_EXTENSION = re.compile(r"^[a-z0-9_-]{1,16}$")
_NAME_BAD = re.compile(r"[\\/:*?\"<>|\x00-\x1f]")


class MatchError(ValueError):
    """A file_match a rule cannot use (the API answers 422 with its text)."""


# ── What a rule matches ─────────────────────────────────────────────────────

def _list(raw, what: str) -> list:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [p for p in raw.split(",")]
    if not isinstance(raw, list):
        raise MatchError(f"{what} must be a list")
    out = []
    for item in raw:
        if not isinstance(item, str):
            raise MatchError(f"{what} must be text")
        item = item.strip()
        if item and item not in out:
            out.append(item)
    return out


def validate_match(raw: Any) -> dict:
    """The stored file_match of a rule; :class:`MatchError` when it cannot work."""
    if not isinstance(raw, dict):
        raise MatchError("A file change rule needs the kinds of change it matches")
    unknown = set(raw) - {"actions", "folder", "extensions", "names", "trusted_publishers"}
    if unknown:
        raise MatchError(f"Unknown file match keys: {', '.join(sorted(unknown))}")
    actions = _list(raw.get("actions"), "Changes")
    bad = [a for a in actions if a not in ACTIONS]
    if bad:
        raise MatchError(f"Unknown change: {', '.join(bad)} (use {', '.join(ACTIONS)})")
    if not actions:
        raise MatchError("Choose at least one kind of change")
    out: dict = {"actions": [a for a in ACTIONS if a in actions]}
    folder = raw.get("folder")
    if folder is not None:
        if not isinstance(folder, str):
            raise MatchError("The folder must be text")
        folder = folder.strip().rstrip("\\")
        if folder:
            if len(folder) == 2 and folder[1] == ":":
                folder += "\\"
            if len(folder) > 260 or not _FOLDER.match(folder) or any(p in (".", "..") for p in folder.split("\\")):
                raise MatchError("The folder must be a local drive-letter path such as C:\\inetpub")
            out["folder"] = folder
    exts = [e.lower().lstrip(".") for e in _list(raw.get("extensions"), "Extensions")]
    if any(not _EXTENSION.match(e) for e in exts):
        raise MatchError("An extension is letters and digits only, such as exe or aspx")
    if len(exts) > MAX_EXTENSIONS:
        raise MatchError(f"A rule matches at most {MAX_EXTENSIONS} extensions")
    if exts:
        out["extensions"] = sorted(set(exts))
    names = _list(raw.get("names"), "File names")
    if any(len(n) > 255 or _NAME_BAD.search(n) or n in (".", "..") for n in names):
        raise MatchError("A file name is a name only, without a folder or wildcards")
    if len(names) > MAX_NAMES:
        raise MatchError(f"A rule matches at most {MAX_NAMES} file names")
    if names:
        out["names"] = names
    pubs = _list(raw.get("trusted_publishers"), "Trusted publishers")
    if any(len(p) > 256 or any(ord(c) < 32 for c in p) for p in pubs):
        raise MatchError("A publisher name is at most 256 characters")
    if len(pubs) > MAX_PUBLISHERS:
        raise MatchError(f"A rule trusts at most {MAX_PUBLISHERS} publishers")
    if pubs:
        out["trusted_publishers"] = pubs
    return out


def parse(raw: Any) -> dict | None:
    """A stored file_match (JSON text or dict) as a valid match, else None."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    try:
        return validate_match(raw) if raw is not None else None
    except MatchError:
        return None


def _path_matches(match: dict, path: str) -> bool:
    if not path:
        return False
    low = path.casefold()
    folder = match.get("folder")
    if folder:
        f = folder.casefold().rstrip("\\") + "\\"
        if not low.startswith(f):
            return False
    name = low.rsplit("\\", 1)[-1]
    exts = match.get("extensions")
    if exts and ("." not in name or name.rsplit(".", 1)[-1] not in exts):
        return False
    names = match.get("names")
    if names and name not in {n.casefold() for n in names}:
        return False
    return True


def trusted(match: dict, change: dict) -> bool:
    """A file with a valid embedded signature from a publisher the rule trusts."""
    pubs = match.get("trusted_publishers")
    if not pubs or change.get("signature") != TRUSTED_SIGNATURE:
        return False
    publisher = str(change.get("publisher") or "").strip().casefold()
    return bool(publisher) and publisher in {p.casefold() for p in pubs}


def matches(match: dict, change: dict) -> bool:
    """Whether a normalized change (``file_integrity.normalize``) matches."""
    if change.get("action") not in match["actions"]:
        return False
    if not (_path_matches(match, change.get("path") or "")
            or (change.get("action") == "renamed" and _path_matches(match, change.get("old_path") or ""))):
        return False
    return not trusted(match, change)


def describe(match: dict | None) -> str:
    """"Files added or changed under C:\\inetpub (.aspx, .exe), except signed by Microsoft Corporation"."""
    if not match:
        return "File change"
    acts = [ACTION_WORDS[a] for a in match["actions"]]
    what = "Files " + (", ".join(acts[:-1]) + " or " + acts[-1] if len(acts) > 1 else acts[0])
    if match.get("names"):
        what = ", ".join(match["names"]) + " " + (" or ".join(acts))
    if match.get("folder"):
        what += f" under {match['folder']}"
    if match.get("extensions"):
        what += " (" + ", ".join("." + e for e in match["extensions"]) + ")"
    if match.get("trusted_publishers"):
        what += ", except programs signed by " + ", ".join(match["trusted_publishers"])
    return what


def dedupe(rule_id, action: str) -> str:
    """The incident identity: one per rule + server + kind of change."""
    return f"rule:{rule_id}:file:{action}"


# ── 1. Results ingest ───────────────────────────────────────────────────────

_RULES_SQL = """SELECT id, file_match FROM alert_rules
    WHERE enabled AND metric = :metric AND (server_id IS NULL OR server_id = CAST(:sid AS uuid))"""


async def record_matches(db, server_id: str, rows: list[dict]) -> int:
    """Record the file changes of one results batch that match an enabled rule.

    ``rows`` are the batch's ``file_event`` samples as sent (normalized here
    the way the store normalizes them). Returns how many rows were written.
    Never raises: a failure is logged and the batch's other data is kept."""
    if not rows:
        return 0
    from app.services import file_integrity

    try:
        changes = []
        for r in rows:
            try:
                changes.append(file_integrity.normalize(r))
            except ValueError:
                continue
        if not changes:
            return 0
        async with db.begin_nested():
            rules = (await db.execute(text(_RULES_SQL), {"metric": METRIC, "sid": server_id})).all()
            out = []
            for rule_id, raw in rules:
                match = parse(raw)
                if match is None:
                    continue
                groups: dict[str, list[dict]] = {}
                for c in changes:
                    if matches(match, c):
                        groups.setdefault(c["action"], []).append(c)
                for found in groups.values():
                    found.sort(key=lambda c: (c["event_time"], c["path"]))
                    kept = found[:ROWS_PER_CONDITION]
                    for i, c in enumerate(kept):
                        out.append({"sid": server_id, "rid": str(rule_id), "uid": c["event_uid"],
                                    "at": c["event_time"], "action": c["action"], "path": c["path"],
                                    "old_path": c["old_path"], "kind": c["kind"], "sha256": c["sha256"],
                                    "signature": c["signature"], "publisher": c["publisher"],
                                    "transient": bool(c["transient"]),
                                    "extra": len(found) - len(kept) if i == len(kept) - 1 else 0})
            written = 0
            for row in out:
                res = await db.execute(text(
                    """INSERT INTO server_file_matches
                         (server_id, rule_id, event_uid, event_time, action, path, old_path, kind,
                          sha256, signature, publisher, transient, extra_count)
                       VALUES (CAST(:sid AS uuid), CAST(:rid AS uuid), :uid, :at, :action, :path, :old_path,
                               :kind, :sha256, :signature, :publisher, :transient, :extra)
                       ON CONFLICT (rule_id, server_id, event_uid) DO NOTHING"""), row)
                written += res.rowcount or 0
            return written
    except Exception:
        logger.exception("File change rule matching failed for server %s; changes kept, no alert", server_id)
        return 0


# ── 2. The evaluator ────────────────────────────────────────────────────────

_MATCHES_SQL = """SELECT id, server_id::text AS sid, event_uid, event_time, received_at, action, path,
        old_path, kind, sha256, signature, publisher, transient, extra_count
    FROM server_file_matches
    WHERE rule_id = CAST(:rid AS uuid) AND processed_at IS NULL
    ORDER BY received_at, event_time, id
    LIMIT :limit"""


async def prune(db, now: float) -> int:
    """Forget matches older than :data:`KEEP_DAYS` (processed or not)."""
    res = await db.execute(text("DELETE FROM server_file_matches WHERE received_at < :before"),
                           {"before": datetime.fromtimestamp(now, timezone.utc) - timedelta(days=KEEP_DAYS)})
    return res.rowcount or 0


async def _finish(db, ids: list[int], outcome: str, alert_id=None) -> None:
    if ids:
        await db.execute(text(
            """UPDATE server_file_matches SET processed_at = COALESCE(processed_at, NOW()),
                   outcome = :outcome, alert_id = CAST(:aid AS uuid)
               WHERE id = ANY(CAST(:ids AS bigint[]))"""),
            {"ids": ids, "outcome": outcome, "aid": str(alert_id) if alert_id else None})


async def _claim(db, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    rows = (await db.execute(text(
        """UPDATE server_file_matches SET processed_at = NOW()
           WHERE id = ANY(CAST(:ids AS bigint[])) AND processed_at IS NULL RETURNING id"""),
        {"ids": ids})).all()
    return {r[0] for r in rows}


async def evaluate_rule(db, rule, targets, *, now: float, allowed: bool, counts: dict,
                        servers: dict, ips: dict, branding=None) -> None:
    """Turn one rule's new matches into event alerts on the servers it judges
    (``targets``: in scope, not excluded, not in maintenance)."""
    match = parse(getattr(rule, "file_match", None))
    if match is None:
        match = parse((await db.execute(text("SELECT file_match FROM alert_rules WHERE id = :id"),
                                        {"id": rule.id})).scalar())
    rows = (await db.execute(text(_MATCHES_SQL), {"rid": str(rule.id), "limit": EVALUATE_LIMIT})).mappings().all()
    if not rows:
        return
    judged = set(targets)
    stale_before = datetime.fromtimestamp(now - FIRE_WINDOW_S, timezone.utc)
    skipped, stale = [], []
    groups: dict[tuple[str, str], list] = {}
    for r in rows:
        if r["sid"] not in judged or match is None:
            skipped.append(r["id"])
        elif r["received_at"] < stale_before:
            stale.append(r["id"])
        else:
            groups.setdefault((r["sid"], r["action"]), []).append(r)
    await _finish(db, list(await _claim(db, skipped)), "not_judged")
    await _finish(db, list(await _claim(db, stale)), "stale")
    await db.commit()
    for (sid, action), items in groups.items():
        await _apply(db, rule, match, sid, action, items, now=now, allowed=allowed, counts=counts,
                     hostname=servers.get(sid, "server"), ip=ips.get(sid, ""), branding=branding)


def _entry_message(item) -> str:
    path = item["path"]
    if item["action"] == "renamed" and item["old_path"]:
        path = f"{item['old_path']} → {path}"
    return f"{ACTION_WORDS[item['action']]}: {path}" + (" (briefly present)" if item["transient"] else "")


def _change_facts(item) -> dict:
    event_time = item["event_time"]
    return {"file_path": item["path"], "file_old_path": item["old_path"] or None,
            "file_sha256": item["sha256"] or None, "file_signature": item["signature"] or None,
            "file_publisher": item["publisher"] or None, "file_transient": bool(item["transient"]),
            "event_time": event_alerts.iso(event_time) if isinstance(event_time, datetime) else None,
            "event_uid": item["event_uid"]}


async def _apply(db, rule, match: dict, sid: str, action: str, items: list, *, now: float, allowed: bool,
                 counts: dict, hostname: str, ip: str, branding) -> None:
    from app.services import alert_phrasing as ap
    from app.services import alert_notify_state as ns
    from app.services import windows_event_alerts as wea
    from app.services.server_health_service import create_server_alert, server_condition_silenced

    key = dedupe(rule.id, action)
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"filechange:{rule.id}:{sid}:{action}"})
    claimed = await _claim(db, [i["id"] for i in items])
    items = [i for i in items if i["id"] in claimed]
    if not items:
        await db.commit()
        return
    ids = [i["id"] for i in items]
    if await server_condition_silenced(db, sid, key):
        await _finish(db, ids, "silenced")
        await db.commit()
        return
    label = ap.host_label(hostname, ip)
    total = sum(1 + int(i["extra_count"] or 0) for i in items)
    newest = items[-1]
    open_row = (await db.execute(text(
        f"""SELECT id, triggered_at, metadata FROM alerts
            WHERE server_id = CAST(:sid AS uuid) AND status IN {event_alerts.OPEN_STATUSES_SQL}
              AND metadata->>'dedupe' = :dedupe
            ORDER BY triggered_at DESC LIMIT 1 FOR UPDATE"""),
        {"sid": sid, "dedupe": key})).mappings().first()

    if open_row is None:
        first = items[0]
        meta = {"rule_id": str(rule.id), "metric": METRIC, "file_change": action, **_change_facts(newest),
                **ns.sending_metadata(),
                **event_alerts.first_metadata(first["received_at"], _entry_message(first), first["event_uid"])}
        for item in items[1:]:
            meta.update(event_alerts.occurrence_patch(meta, item["received_at"], _entry_message(item),
                                                      event_id=item["event_uid"]))
        meta["occurrences"] = total
        sentence = _sentence(label, action, first, total)
        alert_id = await create_server_alert(db, sid, severity=rule.severity or "warning", message=sentence,
                                             source="file_integrity", dedupe=key, metadata=meta)
        if not alert_id:
            await db.execute(text("UPDATE server_file_matches SET processed_at = NULL "
                                  "WHERE id = ANY(CAST(:ids AS bigint[]))"), {"ids": ids})
            await db.commit()
            return
        from app.services import alert_funnel
        await alert_funnel.stamp_priority(db, alert_id, getattr(rule, "priority", None), rule.severity or "warning")
        await _finish(db, ids, "alerted", alert_id)
        await db.commit()
        counts["raised"] += 1
        page = allowed and not await wea._in_cooldown(db, rule, sid, key, alert_id, now)
        if page:
            await _notify(db, rule, match, hostname, ip, action, newest, total, alert_id=alert_id,
                          first_seen=first["received_at"], event="trigger", lifecycle="new")
            await wea._stamp(db, alert_id, {"notified_at": now})
        await ns.stamp(db, alert_id, page)
        await db.commit()
        return

    old_meta = open_row["metadata"] if isinstance(open_row["metadata"], dict) else json.loads(open_row["metadata"] or "{}")
    meta = dict(old_meta)
    patch: dict = {}
    for item in items:
        step = event_alerts.occurrence_patch(meta, item["received_at"], _entry_message(item),
                                             event_id=item["event_uid"], extra=_change_facts(item))
        meta.update(step)
        patch.update(step)
    patch["occurrences"] = event_alerts.occurrences(old_meta) + total
    await wea._stamp(db, open_row["id"], patch)
    await _finish(db, ids, "alerted", open_row["id"])
    await db.commit()
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    if allowed and event_alerts.repeat_page_due(old_meta, open_row["triggered_at"], now_dt, rule.cooldown or 0):
        sent = await _notify(db, rule, match, hostname, ip, action, newest, patch["occurrences"],
                             alert_id=open_row["id"], first_seen=open_row["triggered_at"],
                             event=event_alerts.repeat_event(patch), lifecycle="changed")
        if sent:
            await wea._stamp(db, open_row["id"], {"notified": True, "last_notified_at": now_dt.isoformat()})
            await db.commit()


def _sentence(label: str, action: str, item, occurrences: int) -> str:
    path = item["path"]
    if action == "renamed" and item["old_path"]:
        what = f"renamed {item['old_path']} to {path}"
    elif action == "permissions_changed":
        what = f"changed the permissions of {path}"
    else:
        what = f"{ACTION_WORDS[action]} {path}"
        if item["transient"]:
            what += " (briefly present: created and deleted before it was compared)"
    head = f"{label}: file {what}"
    if occurrences > 1:
        head += f" ({occurrences} changes)"
    return head + "."


async def _notify(db, rule, match: dict, hostname: str, ip: str, action: str, item, occurrences: int, *,
                  alert_id, first_seen, event: str, lifecycle: str) -> int:
    """Send one page through the shared dispatcher (alert id + delivery event)."""
    from app.services import alert_funnel
    from app.services import alert_phrasing as ap
    from app.services import host_alert_service as has
    from app.services import notification_context

    sev = rule.severity or "warning"
    now = datetime.now(timezone.utc)
    label = ap.host_label(hostname, ip)
    sentence = _sentence(label, action, item, occurrences)
    values = {"rule_name": rule.name or "File change", "severity": sev.upper(), "status": "ALERT",
              "host_suffix": f" — {label}", "event_sentence": sentence, "site_suffix": ""}
    values.update(await notification_context.asset_place(db, {"alert_id": alert_id}))

    def render(template: str) -> str:
        return re.sub(r"\{([a-z_]+)\}", lambda m: str(values.get(m[1], m[0])), template)

    event_time = item["event_time"]
    signature = item["signature"] or None
    if signature and item["publisher"]:
        signature = f"{signature} ({item['publisher']})"
    incident = ap.incident_context(alert_id=alert_id, first_seen=first_seen, now=now, lifecycle=lifecycle)
    return await has.dispatch_to_channels(db, rule.notify_channels or [], {
        "subject": render(ap.DEFAULT_EMAIL_SUBJECT),
        "body": render(ap.DEFAULT_EMAIL_BODY),
        "message": render(ap.DEFAULT_SMS),
        "event_sentence": sentence,
        "hostname": hostname, "ip_address": ip or "",
        "status": "ALERT", "severity": sev, "resolved": False,
        "details": [("Alert rule", rule.name),
                    ("Rule matches", describe(match)),
                    ("Change", ACTION_WORDS[action]),
                    ("Path", item["path"]),
                    ("Old path", item["old_path"] or None),
                    ("SHA-256", item["sha256"] or None),
                    ("Signature", signature),
                    ("Detected (server clock)",
                     event_time.strftime("%Y-%m-%d %H:%M:%S UTC") if isinstance(event_time, datetime) else None),
                    ("Changes", str(occurrences) if occurrences > 1 else None)],
        "triggered_at": now.isoformat(),
        "rule_id": str(rule.id), "rule_name": rule.name,
        "alert_id": str(alert_id),
        "delivery_event": event,
        "is_recovery": False,
        **alert_funnel.notification_fields(sev, getattr(rule, "priority", None), trigger=True),
        **incident,
    })
