"""Alert rules on the process execution record (NemesIIS plan, Phase 4).

A server rule with metric ``host_process_exec`` fires on a process start the
agents' execution record already reports ("w3wp.exe started cmd.exe", "a
program ran from C:\\Windows\\Temp"). Like Windows event and file change rules
(``windows_event_alerts``, ``file_change_alerts``) it matches what was sent
and never makes the agent collect more: the server's policy must turn the
record on (``cardinality_limits.process_execution``).

What a rule matches (``alert_rules.exec_match``, migrate-236)::

    {"image_names": ["cmd.exe", "powershell.exe"],   # <= 20 exact file names
     "parent_names": ["w3wp.exe"],                   # <= 20 exact file names
     "path_contains": ["\\\\temp\\\\"],              # <= 10 fragments of the image's full path
     "trusted_publishers": ["Microsoft Corporation"],# <= 20
     "unsigned_only": true}

At least one of ``image_names``, ``parent_names`` or ``path_contains`` is
required. Every condition given must hold (AND); a list holds when any of its
entries does. Every comparison ignores case. Only starts match (never exits).
A program with a valid embedded signature (``signed``) from a trusted
publisher never matches; ``unsigned_only`` matches only a start whose
signature is neither ``signed`` nor ``signed_catalog`` (an unchecked image
counts as unsigned).

The command line is never matched, stored or sent: the match table, the
alert metadata and the page carry the image path and name, the parent image
name, the account, SHA-256, signature and publisher only.

The steps are those of Windows event rules:

1. **Results ingest** (:func:`record_matches`, after the batch's
   ``process_exec`` rows are stored) records matches in
   ``server_exec_matches``: at most :data:`ROWS_PER_CONDITION` rows per rule,
   image name and batch, the rest counted (``extra_count``). Matching never
   fails ingest; a replayed batch adds nothing.
2. **The host rule evaluator** (:func:`evaluate_rule`) applies scope,
   exclusions and maintenance (starts on a server in maintenance stay in the
   execution record; the match is ``not_judged`` and nothing pages), drops
   matches first seen more than :data:`FIRE_WINDOW_S` after arrival
   (``stale``) and raises event alerts through ``event_alerts``: one open row
   per rule + server + image name (``metadata.process_exec``; dedupe
   ``rule:<id>:exec:<image name>``). Repeats are counted and page again only
   after the rule's cooldown; ``alert_expiry`` closes rows silently after the
   event-alert window. A process start never "recovers".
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

METRIC = "host_process_exec"
MAX_NAMES = 20
MAX_FRAGMENTS = 10
MAX_PUBLISHERS = 20
FRAGMENT_MIN, FRAGMENT_MAX = 2, 128
ROWS_PER_CONDITION = 10
FIRE_WINDOW_S = 3600
KEEP_DAYS = 7
EVALUATE_LIMIT = 5000
TRUSTED_SIGNATURE = "signed"                     # a valid embedded signature (process_executions._SIGNATURE_STATES)
SIGNED_STATES = ("signed", "signed_catalog")     # what unsigned_only leaves out
UNKNOWN_IMAGE = "unknown"
KEYS = ("image_names", "parent_names", "path_contains", "trusted_publishers", "unsigned_only")
# What a match row, the alert metadata and a page may hold: never a command line.
MATCH_FIELDS = ("event_uid", "event_time", "image", "image_name", "parent_name", "account", "sha256",
                "signature", "publisher")

_NAME_BAD = re.compile(r"[\\/:*?\"<>|\x00-\x1f]")
_FRAGMENT_BAD = re.compile(r"[*?\"<>|\x00-\x1f]")


class MatchError(ValueError):
    """An exec_match a rule cannot use (the API answers 422 with its text)."""


# ── What a rule matches ─────────────────────────────────────────────────────

def _list(raw, what: str) -> list:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        raise MatchError(f"{what} must be a list")
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, str):
            raise MatchError(f"{what} must be text")
        item = item.strip()
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            out.append(item)
    return out


def _names(raw, what: str) -> list:
    names = _list(raw, what)
    if any(len(n) > 255 or _NAME_BAD.search(n) or n in (".", "..") for n in names):
        raise MatchError(f"{what}: a program is a file name only (such as cmd.exe), without a folder or wildcards")
    if len(names) > MAX_NAMES:
        raise MatchError(f"A rule matches at most {MAX_NAMES} {what.lower()}")
    return names


def validate_match(raw: Any) -> dict:
    """The stored exec_match of a rule; :class:`MatchError` when it cannot work."""
    if not isinstance(raw, dict):
        raise MatchError("A process execution rule needs the programs, parents or folders it matches")
    unknown = set(raw) - set(KEYS)
    if unknown:
        raise MatchError(f"Unknown process match keys: {', '.join(sorted(unknown))}")
    out: dict = {}
    images = _names(raw.get("image_names"), "Programs")
    if images:
        out["image_names"] = images
    parents = _names(raw.get("parent_names"), "Parent programs")
    if parents:
        out["parent_names"] = parents
    frags = _list(raw.get("path_contains"), "Path fragments")
    if any(not (FRAGMENT_MIN <= len(f) <= FRAGMENT_MAX) or _FRAGMENT_BAD.search(f) for f in frags):
        raise MatchError(f"A path fragment is plain text of {FRAGMENT_MIN} to {FRAGMENT_MAX} characters, "
                         "without wildcards, such as \\temp\\")
    if len(frags) > MAX_FRAGMENTS:
        raise MatchError(f"A rule matches at most {MAX_FRAGMENTS} path fragments")
    if frags:
        out["path_contains"] = frags
    if not (images or parents or frags):
        raise MatchError("Name at least one program, parent program or path fragment")
    pubs = _list(raw.get("trusted_publishers"), "Trusted publishers")
    if any(len(p) > 256 or any(ord(c) < 32 for c in p) for p in pubs):
        raise MatchError("A publisher name is at most 256 characters")
    if len(pubs) > MAX_PUBLISHERS:
        raise MatchError(f"A rule trusts at most {MAX_PUBLISHERS} publishers")
    if pubs:
        out["trusted_publishers"] = pubs
    unsigned = raw.get("unsigned_only", False)
    if unsigned is None:
        unsigned = False
    if not isinstance(unsigned, bool):
        raise MatchError("unsigned_only is true or false")
    if unsigned:
        out["unsigned_only"] = True
    return out


def parse(raw: Any) -> dict | None:
    """A stored exec_match (JSON text or dict) as a valid match, else None."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    try:
        return validate_match(raw) if raw is not None else None
    except MatchError:
        return None


def _name_of(path: str) -> str:
    return re.split(r"[\\/]", path.strip())[-1] if path else ""


def start_of(row: dict) -> dict | None:
    """The facts of one ``process_exec`` sample a rule may look at, or None
    when it is not a start (exits never match) or not a record.

    The command line (shape or masked) is deliberately left out here, so no
    later step can match on it, store it or send it."""
    from app.services import process_executions

    try:
        rec = process_executions.normalize(row)
    except ValueError:
        return None
    if rec["action"] != "start":
        return None
    image = rec["image"]
    publisher = str(row.get("publisher") or "").strip()[:256] if isinstance(row, dict) else ""
    return {
        "event_uid": rec["event_uid"],
        "event_time": rec["event_time"],
        "image": image,
        "image_name": (_name_of(image) or "")[:255],
        "parent_name": _name_of(rec["parent_image"])[:255],
        "account": (rec["user"] if rec["user"] and rec["user"] != "-" else rec["user_sid"])[:256],
        "sha256": rec["sha256"],
        "signature": rec["signature"],
        "publisher": publisher,
    }


def trusted(match: dict, start: dict) -> bool:
    """A program with a valid embedded signature from a publisher the rule trusts."""
    pubs = match.get("trusted_publishers")
    if not pubs or start.get("signature") != TRUSTED_SIGNATURE:
        return False
    publisher = str(start.get("publisher") or "").strip().casefold()
    return bool(publisher) and publisher in {p.casefold() for p in pubs}


def matches(match: dict, start: dict) -> bool:
    """Whether one start (:func:`start_of`) matches: every condition given holds."""
    images = match.get("image_names")
    if images and str(start.get("image_name") or "").casefold() not in {n.casefold() for n in images}:
        return False
    parents = match.get("parent_names")
    if parents and str(start.get("parent_name") or "").casefold() not in {n.casefold() for n in parents}:
        return False
    frags = match.get("path_contains")
    if frags:
        path = str(start.get("image") or "").casefold()
        if not path or not any(f.casefold() in path for f in frags):
            return False
    if match.get("unsigned_only") and start.get("signature") in SIGNED_STATES:
        return False
    return not trusted(match, start)


def _or(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def describe(match: dict | None) -> str:
    """"cmd.exe or powershell.exe started by w3wp.exe", "Program started from a path containing \\temp\\"."""
    if not match:
        return "Process started"
    what = (_or(match["image_names"]) if match.get("image_names") else "Program") + " started"
    if match.get("parent_names"):
        what += " by " + _or(match["parent_names"])
    if match.get("path_contains"):
        what += " from a path containing " + _or(match["path_contains"])
    if match.get("unsigned_only"):
        what += ", not signed"
    if match.get("trusted_publishers"):
        what += ", except programs signed by " + ", ".join(match["trusted_publishers"])
    return what


def condition_of(image_name: str) -> str:
    """The incident's image name: lower case, ``unknown`` when the record named none."""
    return (image_name or "").casefold() or UNKNOWN_IMAGE


def dedupe(rule_id, image_name: str) -> str:
    """The incident identity: one per rule + server + image name."""
    return f"rule:{rule_id}:exec:{condition_of(image_name)}"


# ── 1. Results ingest ───────────────────────────────────────────────────────

_RULES_SQL = """SELECT id, exec_match FROM alert_rules
    WHERE enabled AND metric = :metric AND (server_id IS NULL OR server_id = CAST(:sid AS uuid))"""


async def record_matches(db, server_id: str, rows: list[dict]) -> int:
    """Record the process starts of one results batch that match an enabled rule.

    ``rows`` are the batch's ``process_exec`` samples as sent (normalized here
    the way the store normalizes them). Returns how many rows were written.
    Never raises: a failure is logged and the batch's other data is kept."""
    if not rows:
        return 0
    try:
        starts = [s for s in (start_of(r) for r in rows) if s is not None]
        if not starts:
            return 0
        async with db.begin_nested():
            rules = (await db.execute(text(_RULES_SQL), {"metric": METRIC, "sid": server_id})).all()
            out = []
            for rule_id, raw in rules:
                match = parse(raw)
                if match is None:
                    continue
                groups: dict[str, list[dict]] = {}
                for s in starts:
                    if matches(match, s):
                        groups.setdefault(condition_of(s["image_name"]), []).append(s)
                for found in groups.values():
                    found.sort(key=lambda s: (s["event_time"], s["event_uid"]))
                    kept = found[:ROWS_PER_CONDITION]
                    for i, s in enumerate(kept):
                        row = {k: s[k] for k in MATCH_FIELDS}
                        row.update({"sid": server_id, "rid": str(rule_id),
                                    "extra": len(found) - len(kept) if i == len(kept) - 1 else 0})
                        out.append(row)
            written = 0
            for row in out:
                res = await db.execute(text(
                    """INSERT INTO server_exec_matches
                         (server_id, rule_id, event_uid, event_time, image, image_name, parent_name, account,
                          sha256, signature, publisher, extra_count)
                       VALUES (CAST(:sid AS uuid), CAST(:rid AS uuid), :event_uid, :event_time, :image,
                               :image_name, :parent_name, :account, :sha256, :signature, :publisher, :extra)
                       ON CONFLICT (rule_id, server_id, event_uid) DO NOTHING"""), row)
                written += res.rowcount or 0
            return written
    except Exception:
        logger.exception("Process execution rule matching failed for server %s; record kept, no alert", server_id)
        return 0


# ── 2. The evaluator ────────────────────────────────────────────────────────

_MATCHES_SQL = """SELECT id, server_id::text AS sid, event_uid, event_time, received_at, image, image_name,
        parent_name, account, sha256, signature, publisher, extra_count
    FROM server_exec_matches
    WHERE rule_id = CAST(:rid AS uuid) AND processed_at IS NULL
    ORDER BY received_at, event_time, id
    LIMIT :limit"""


async def prune(db, now: float) -> int:
    """Forget matches older than :data:`KEEP_DAYS` (processed or not)."""
    res = await db.execute(text("DELETE FROM server_exec_matches WHERE received_at < :before"),
                           {"before": datetime.fromtimestamp(now, timezone.utc) - timedelta(days=KEEP_DAYS)})
    return res.rowcount or 0


async def _finish(db, ids: list[int], outcome: str, alert_id=None) -> None:
    if ids:
        await db.execute(text(
            """UPDATE server_exec_matches SET processed_at = COALESCE(processed_at, NOW()),
                   outcome = :outcome, alert_id = CAST(:aid AS uuid)
               WHERE id = ANY(CAST(:ids AS bigint[]))"""),
            {"ids": ids, "outcome": outcome, "aid": str(alert_id) if alert_id else None})


async def _claim(db, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    rows = (await db.execute(text(
        """UPDATE server_exec_matches SET processed_at = NOW()
           WHERE id = ANY(CAST(:ids AS bigint[])) AND processed_at IS NULL RETURNING id"""),
        {"ids": ids})).all()
    return {r[0] for r in rows}


async def evaluate_rule(db, rule, targets, *, now: float, allowed: bool, counts: dict,
                        servers: dict, ips: dict, branding=None) -> None:
    """Turn one rule's new matches into event alerts on the servers it judges
    (``targets``: in scope, not excluded, not in maintenance)."""
    match = parse(getattr(rule, "exec_match", None))
    if match is None:
        match = parse((await db.execute(text("SELECT exec_match FROM alert_rules WHERE id = :id"),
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
            groups.setdefault((r["sid"], condition_of(r["image_name"])), []).append(r)
    await _finish(db, list(await _claim(db, skipped)), "not_judged")
    await _finish(db, list(await _claim(db, stale)), "stale")
    await db.commit()
    for (sid, image), items in groups.items():
        await _apply(db, rule, match, sid, image, items, now=now, allowed=allowed, counts=counts,
                     hostname=servers.get(sid, "server"), ip=ips.get(sid, ""), branding=branding)


def _program(item) -> str:
    return item["image"] or item["image_name"] or "an unnamed program"


def _entry_message(item) -> str:
    msg = f"started {_program(item)}"
    if item["parent_name"]:
        msg += f" (parent {item['parent_name']})"
    return msg


def _start_facts(item) -> dict:
    event_time = item["event_time"]
    return {"exec_image": item["image"] or None, "exec_image_name": item["image_name"] or None,
            "exec_parent": item["parent_name"] or None, "exec_account": item["account"] or None,
            "exec_sha256": item["sha256"] or None, "exec_signature": item["signature"] or None,
            "exec_publisher": item["publisher"] or None,
            "event_time": event_alerts.iso(event_time) if isinstance(event_time, datetime) else None,
            "event_uid": item["event_uid"]}


async def _apply(db, rule, match: dict, sid: str, image: str, items: list, *, now: float, allowed: bool,
                 counts: dict, hostname: str, ip: str, branding) -> None:
    from app.services import alert_phrasing as ap
    from app.services import alert_notify_state as ns
    from app.services import windows_event_alerts as wea
    from app.services.server_health_service import create_server_alert, server_condition_silenced

    key = dedupe(rule.id, image)
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"procexec:{rule.id}:{sid}:{image}"})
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
        meta = {"rule_id": str(rule.id), "metric": METRIC, "process_exec": image, **_start_facts(newest),
                **ns.sending_metadata(),
                **event_alerts.first_metadata(first["received_at"], _entry_message(first), first["event_uid"])}
        for item in items[1:]:
            meta.update(event_alerts.occurrence_patch(meta, item["received_at"], _entry_message(item),
                                                      event_id=item["event_uid"]))
        meta["occurrences"] = total
        sentence = _sentence(label, first, total)
        alert_id = await create_server_alert(db, sid, severity=rule.severity or "warning", message=sentence,
                                             source="process_execution", dedupe=key, metadata=meta)
        if not alert_id:
            await db.execute(text("UPDATE server_exec_matches SET processed_at = NULL "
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
            await _notify(db, rule, match, hostname, ip, newest, total, alert_id=alert_id,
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
                                             event_id=item["event_uid"], extra=_start_facts(item))
        meta.update(step)
        patch.update(step)
    patch["occurrences"] = event_alerts.occurrences(old_meta) + total
    await wea._stamp(db, open_row["id"], patch)
    await _finish(db, ids, "alerted", open_row["id"])
    await db.commit()
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    if allowed and event_alerts.repeat_page_due(old_meta, open_row["triggered_at"], now_dt, rule.cooldown or 0):
        sent = await _notify(db, rule, match, hostname, ip, newest, patch["occurrences"],
                             alert_id=open_row["id"], first_seen=open_row["triggered_at"],
                             event=event_alerts.repeat_event(patch), lifecycle="changed")
        if sent:
            await wea._stamp(db, open_row["id"], {"notified": True, "last_notified_at": now_dt.isoformat()})
            await db.commit()


def _sentence(label: str, item, occurrences: int) -> str:
    head = f"{label}: program {_program(item)} started"
    if item["parent_name"]:
        head += f" by {item['parent_name']}"
    if occurrences > 1:
        head += f" ({occurrences} starts)"
    return head + "."


async def _notify(db, rule, match: dict, hostname: str, ip: str, item, occurrences: int, *,
                  alert_id, first_seen, event: str, lifecycle: str) -> int:
    """Send one page through the shared dispatcher (alert id + delivery event)."""
    from app.services import alert_funnel
    from app.services import alert_phrasing as ap
    from app.services import host_alert_service as has
    from app.services import notification_context

    sev = rule.severity or "warning"
    now = datetime.now(timezone.utc)
    label = ap.host_label(hostname, ip)
    sentence = _sentence(label, item, occurrences)
    values = {"rule_name": rule.name or "Process started", "severity": sev.upper(), "status": "ALERT",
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
                    ("Program", item["image"] or item["image_name"] or None),
                    ("Started by", item["parent_name"] or None),
                    ("Account", item["account"] or None),
                    ("SHA-256", item["sha256"] or None),
                    ("Signature", signature),
                    ("Started (server clock)",
                     event_time.strftime("%Y-%m-%d %H:%M:%S UTC") if isinstance(event_time, datetime) else None),
                    ("Starts", str(occurrences) if occurrences > 1 else None)],
        "triggered_at": now.isoformat(),
        "rule_id": str(rule.id), "rule_name": rule.name,
        "alert_id": str(alert_id),
        "delivery_event": event,
        "is_recovery": False,
        **alert_funnel.notification_fields(sev, getattr(rule, "priority", None), trigger=True),
        **incident,
    })
