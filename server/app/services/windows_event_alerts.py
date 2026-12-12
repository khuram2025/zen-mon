"""Alert rules on collected Windows events (NemesIIS plan, Phase 1).

A server rule with metric ``host_windows_event`` fires on an event the agents
already collect: "Security 1102 (audit log cleared)", "Security 4697 (service
installed)". It matches what the agent sent, it never makes the agent collect
more: the server's agent policy must collect the channel and event ID
(``event_log_policy``), and the rule editor says which servers in scope do.

What a rule matches (``alert_rules.event_match``, migrate-222)::

    {"channel": "Security", "event_ids": [1102],
     "provider": "Microsoft-Windows-Eventlog",            # optional
     "field": {"name": "ServiceName", "value": "PSEXESVC"}}  # optional

Channel, provider and field are compared ignoring case; the field value is an
exact match. At most :data:`MAX_EVENT_IDS` IDs per rule.

Two steps, like server restarts:

1. **Results ingest** (:func:`record_matches`, called from
   ``server_event_service.ingest_state``) compares each collected event with
   the enabled rules and records a match in ``server_event_matches``. A batch
   keeps at most :data:`ROWS_PER_CONDITION` rows per rule, channel and event ID
   and counts the rest (``extra_count``), so an event storm cannot flood the
   table. Matching never fails ingest.
2. **The host rule evaluator** (:func:`evaluate_rule`) applies the rule's
   server, tag or group scope, exclusions and maintenance (a match on a server
   the rule does not judge is recorded ``not_judged``) and turns matches into
   event alerts (``app.services.event_alerts``): one open row per rule +
   server + channel + event ID (``metadata.win_event``; dedupe
   ``rule:<id>:event:<channel>:<event id>``). A repeat while the row is open
   updates ``occurrences``/``last_seen``/``last_message`` and pages again only
   after the rule's cooldown (``trigger:repeat:<n>``). A new row within the
   cooldown of the condition's last page is recorded, not sent. Rows close by
   themselves through ``alert_expiry`` after the event-alert window without a
   new event, silently; an event never "recovers".

Times: an occurrence is dated when ZenPlus received it (``last_seen``); the
event's own time is the agent's clock and is only shown. A match the evaluator
first sees more than :data:`FIRE_WINDOW_S` after it arrived (the evaluator was
down, or the rule was off) is recorded ``stale`` and raises nothing.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from app.services import event_alerts

logger = logging.getLogger(__name__)

METRIC = "host_windows_event"
MAX_EVENT_IDS = 20
ROWS_PER_CONDITION = 10        # per rule, condition and results batch
FIRE_WINDOW_S = 3600
KEEP_DAYS = 7
EVALUATE_LIMIT = 5000          # matches one rule handles per pass
BRIEF_MAX = 200
_EVENT_ID_MAX = 2**31 - 1


class MatchError(ValueError):
    """An event_match a rule cannot use (the API answers 422 with its text)."""


# ── What a rule matches ─────────────────────────────────────────────────────

def _channel(value: str) -> str:
    """The channel as ingest stores it: well-known logs in their usual case,
    others case-folded (``server_event_service.normalize``)."""
    from app.services.server_event_service import CHANNEL_NAMES
    value = value.strip()
    return CHANNEL_NAMES.get(value.casefold(), value.casefold())


def _event_ids(raw) -> list[int]:
    if raw is None:
        raise MatchError("Name at least one event ID")
    if isinstance(raw, (int, str)):
        raw = [raw]
    if not isinstance(raw, list):
        raise MatchError("Event IDs must be a list of numbers")
    ids: list[int] = []
    for item in raw:
        parts = str(item).split(",") if isinstance(item, str) else [item]
        for part in parts:
            if isinstance(part, str):
                part = part.strip()
                if not part:
                    continue
            if isinstance(part, bool):
                raise MatchError("Event IDs must be numbers")
            try:
                n = int(part)
            except (TypeError, ValueError):
                raise MatchError(f"Event ID {part!r} is not a number") from None
            if not 0 <= n <= _EVENT_ID_MAX:
                raise MatchError(f"Event ID {n} is out of range")
            if n not in ids:
                ids.append(n)
    if not ids:
        raise MatchError("Name at least one event ID")
    if len(ids) > MAX_EVENT_IDS:
        raise MatchError(f"A rule matches at most {MAX_EVENT_IDS} event IDs ({len(ids)} given): "
                         "split them over two rules")
    return sorted(ids)


def validate_match(raw: Any) -> dict:
    """The stored event_match of a rule; :class:`MatchError` when it cannot work."""
    if not isinstance(raw, dict):
        raise MatchError("A Windows event rule needs a channel and event IDs")
    channel = raw.get("channel")
    if not isinstance(channel, str) or not channel.strip():
        raise MatchError("Name the event log channel (for example Security or System)")
    if len(channel.strip()) > 128:
        raise MatchError("The channel name is longer than 128 characters")
    out: dict = {"channel": _channel(channel), "event_ids": _event_ids(raw.get("event_ids"))}
    provider = raw.get("provider")
    if provider is not None:
        if not isinstance(provider, str):
            raise MatchError("The provider must be text")
        if len(provider.strip()) > 256:
            raise MatchError("The provider name is longer than 256 characters")
        if provider.strip():
            out["provider"] = provider.strip()
    field = raw.get("field")
    if field is not None:
        if not isinstance(field, dict):
            raise MatchError("The event field needs a name and a value")
        name = str(field.get("name") or "").strip()
        value = field.get("value")
        value = "" if value is None else str(value).strip()
        if name or value:
            if not name or not value:
                raise MatchError("The event field needs both a name and a value")
            if len(name) > 64 or len(value) > 256:
                raise MatchError("The event field name is at most 64 characters, its value 256")
            out["field"] = {"name": name, "value": value}
    unknown = set(raw) - {"channel", "event_ids", "provider", "field"}
    if unknown:
        raise MatchError(f"Unknown event match keys: {', '.join(sorted(unknown))}")
    return out


def parse(raw: Any) -> dict | None:
    """A stored event_match (JSON text or dict) as a valid match, else None."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    try:
        return validate_match(raw) if raw is not None else None
    except MatchError:
        return None


def matches(match: dict, event: dict) -> bool:
    """Whether a normalized event (``server_event_service.normalize``) matches."""
    if str(event.get("log_name") or "").casefold() != match["channel"].casefold():
        return False
    if int(event.get("event_id") or -1) not in match["event_ids"]:
        return False
    provider = match.get("provider")
    if provider and str(event.get("provider") or "").casefold() != provider.casefold():
        return False
    field = match.get("field")
    if field:
        fields = event.get("fields") or {}
        wanted = field["name"].casefold()
        value = next((v for k, v in fields.items() if str(k).casefold() == wanted), None)
        if value is None or str(value).strip().casefold() != field["value"].casefold():
            return False
    return True


def describe(match: dict | None) -> str:
    """"Security event 1102 from Microsoft-Windows-Eventlog where ServiceName is PSEXESVC"."""
    if not match:
        return "Windows event"
    ids = match["event_ids"]
    words = f"{match['channel']} event{'s' if len(ids) > 1 else ''} {', '.join(str(i) for i in ids)}"
    if match.get("provider"):
        words += f" from {match['provider']}"
    if match.get("field"):
        words += f" where {match['field']['name']} is {match['field']['value']}"
    return words


def condition_key(log_name: str, event_id: int) -> str:
    return f"{log_name}:{int(event_id)}"


def dedupe(rule_id, log_name: str, event_id: int) -> str:
    """The incident identity: one per rule + server + channel + event ID."""
    return f"rule:{rule_id}:event:{condition_key(log_name, event_id)}"


def brief(message: str | None) -> str:
    """The first line of an event message, capped."""
    line = next((ln.strip() for ln in str(message or "").splitlines() if ln.strip()), "")
    return line if len(line) <= BRIEF_MAX else line[:BRIEF_MAX - 1].rstrip() + "…"


# ── Does the server collect it? ─────────────────────────────────────────────

# Per server, whether its agent sends the events a rule matches.
COVERAGE_STATES = ("yes", "level", "narrower", "partly", "no", "unsupported", "not_windows", "no_agent")
COVERAGE_LABELS = {
    "yes": "Collected",
    "level": "Collected if the event's level is collected",
    "narrower": "Collected only when the event also meets the policy filter's provider, field or message condition",
    "partly": "Only some of the event IDs are collected",
    "no": "Not collected by the agent policy",
    "unsupported": "Agent too old to send single events",
    "not_windows": "Not a Windows agent",
    "no_agent": "No agent",
}
DETAILS_CAPABILITY = "event_details_v1"
COVERAGE_LIST_MAX = 200


def _narrower(f: dict, match: dict) -> bool:
    """A filter condition the rule does not also require: the filter may leave
    out some of the rule's events."""
    if f.get("message"):
        return True
    provider = f.get("provider")
    if provider and provider.casefold() != str(match.get("provider") or "").casefold():
        return True
    field = f.get("field")
    return bool(field) and field != match.get("field")


def collects(filters: list[dict], match: dict) -> str:
    """How the agent's effective event filters (``event_log_policy.config_filters``)
    cover a rule's events: "yes" every ID is named on the channel; "level" no ID
    is missing but some are only collected with whole levels (it depends on the
    event's level); "narrower" none is missing but some only through a filter
    with a provider, field or message condition the rule does not share;
    "partly" some IDs are not collected; "no" none is."""
    rank = {"no": 0, "narrower": 1, "level": 2, "yes": 3}
    states = []
    for eid in match["event_ids"]:
        state = "no"
        for f in filters:
            if str(f.get("channel") or "").casefold() != match["channel"].casefold():
                continue
            # Security 1102 is emitted by Microsoft-Windows-Eventlog at
            # Level 4. An audit-only policy cannot collect it.
            if eid == 1102 and match["channel"].casefold() == "security" and "information" not in f.get("levels", []):
                continue
            ids = f.get("ids") or []
            if (ids and eid not in ids) or eid in (f.get("exclude_ids") or []):
                continue
            found = "narrower" if _narrower(f, match) else ("yes" if ids else "level")
            if rank[found] > rank[state]:
                state = found
        states.append(state)
    if all(s == "yes" for s in states):
        return "yes"
    if all(s == "no" for s in states):
        return "no"
    if "no" in states:
        return "partly"
    return "narrower" if "narrower" in states else "level"


_COVERAGE_SQL = """SELECT s.id::text AS id, COALESCE(s.display_name, s.hostname) AS name, s.tags,
        a.platform, a.capabilities, a.policy_id::text AS policy_id
    FROM servers s
    LEFT JOIN LATERAL (
        SELECT platform, capabilities, policy_id FROM agents
         WHERE server_id = s.id AND status <> 'disabled' AND revoked_at IS NULL
         ORDER BY last_heartbeat_at DESC NULLS LAST, created_at DESC LIMIT 1) a ON TRUE
    WHERE (CAST(:sid AS uuid) IS NULL OR s.id = CAST(:sid AS uuid))
    ORDER BY lower(COALESCE(s.display_name, s.hostname))"""


async def coverage(db, match: dict, *, server_id=None, scope_tag=None, group_id=None,
                   visible: list[str] | None = None) -> dict:
    """For the servers a rule would judge (one server, or every server in its tag
    and group scope, limited to those the caller may see): whether each one's
    agent collects the rule's events. ``counts`` per state, ``items`` the first
    :data:`COVERAGE_LIST_MAX` servers, worst state first."""
    from app.api.v1.agents import _capability_list
    from app.core import scoping
    from app.services import agent_collection, event_log_policy
    from app.services import alert_rule_exclusions as rx

    rows = (await db.execute(text(_COVERAGE_SQL), {"sid": str(server_id) if server_id else None})).mappings().all()
    groups = {}
    if group_id and not server_id:
        from app.services.device_groups import membership
        groups = await membership.load(db, "server") or {}
    rule = {"scope_tag": None if server_id else scope_tag, "group_id": None if server_id else group_id}
    policies = {str(p["id"]): dict(p) for p in (await db.execute(text(
        "SELECT id, name, event_log_filters, cardinality_limits, feature_flags FROM agent_policies"))).mappings().all()}
    fallback = {p["name"]: p for p in policies.values()}

    def _json(value, default):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return default
        return value if isinstance(value, type(default)) else default

    counts = {s: 0 for s in COVERAGE_STATES}
    items = []
    for r in rows:
        if visible is not None and not scoping.entity_visible(r["tags"], visible):
            continue
        if not rx.server_scope_covers(rule, {"id": r["id"], "tags": r["tags"], "_groups": groups.get(r["id"], set())}):
            continue
        if r["platform"] is None:
            state = "no_agent"
        elif r["platform"] != "windows":
            state = "not_windows"
        elif DETAILS_CAPABILITY not in _capability_list(r["capabilities"]):
            state = "unsupported"
        else:
            policy = policies.get(r["policy_id"] or "") or fallback.get("Windows Baseline") or {}
            flags = _json(policy.get("feature_flags"), {})
            if agent_collection._flag_off(flags, "events") or flags.get("event_details") is False:
                state = "no"
            else:
                filters = event_log_policy.config_filters(
                    _json(policy.get("event_log_filters"), []), _json(policy.get("cardinality_limits"), {}),
                    detailed=True,
                    conditions=event_log_policy.CONDITIONS_CAPABILITY in _capability_list(r["capabilities"]))
                state = collects(filters, match)
        counts[state] += 1
        items.append({"server_id": r["id"], "name": r["name"], "state": state,
                      "label": COVERAGE_LABELS[state],
                      "policy": (policies.get(r["policy_id"] or "") or {}).get("name") if r["platform"] else None})
    order = {s: i for i, s in enumerate(("no", "partly", "unsupported", "narrower", "level", "no_agent", "not_windows",
                                         "yes"))}
    items.sort(key=lambda i: (order[i["state"]], (i["name"] or "").lower()))
    return {"match": match, "label": describe(match), "servers": len(items), "counts": counts,
            "items": items[:COVERAGE_LIST_MAX], "truncated": len(items) > COVERAGE_LIST_MAX}


# ── 1. Results ingest ───────────────────────────────────────────────────────

_RULES_SQL = """SELECT id, event_match FROM alert_rules
    WHERE enabled AND metric = :metric AND (server_id IS NULL OR server_id = CAST(:sid AS uuid))"""


async def record_matches(db, server_id: str, events: list[dict]) -> int:
    """Record the events of one results batch that match an enabled rule.

    ``events`` are normalized (``server_event_service.normalize``). Returns how
    many rows were written. Never raises: a failure is logged and the batch's
    other data is kept (the work runs in a savepoint)."""
    if not events:
        return 0
    try:
        async with db.begin_nested():
            rules = (await db.execute(text(_RULES_SQL), {"metric": METRIC, "sid": server_id})).all()
            rows = []
            for rule_id, raw in rules:
                match = parse(raw)
                if match is None:
                    continue
                groups: dict[str, list[dict]] = {}
                for e in events:
                    if matches(match, e):
                        groups.setdefault(condition_key(e["log_name"], e["event_id"]), []).append(e)
                for found in groups.values():
                    found.sort(key=lambda e: e["timestamp"])
                    kept = found[:ROWS_PER_CONDITION]
                    for i, e in enumerate(kept):
                        extra = len(found) - len(kept) if i == len(kept) - 1 else 0
                        rows.append({"sid": server_id, "rid": str(rule_id), "uid": e["event_uid"],
                                     "at": e["timestamp"], "log": e["log_name"], "provider": e["provider"],
                                     "eid": int(e["event_id"]), "level": e.get("level") or "information",
                                     "message": str(e.get("message") or "")[:event_alerts.MESSAGE_MAX * 4],
                                     "fields": json.dumps(e.get("fields") or {}, ensure_ascii=False),
                                     "extra": extra})
            written, new_rows = 0, []
            for row in rows:
                res = await db.execute(text(
                    """INSERT INTO server_event_matches
                         (server_id, rule_id, event_uid, event_time, log_name, provider, event_id,
                          level, message, fields, extra_count)
                       VALUES (CAST(:sid AS uuid), CAST(:rid AS uuid), :uid, :at, :log, :provider, :eid,
                               :level, :message, CAST(:fields AS jsonb), :extra)
                       ON CONFLICT (rule_id, server_id, event_uid) DO NOTHING"""), row)
                written += res.rowcount or 0
                if res.rowcount:
                    new_rows.append(row)
    except Exception:
        logger.exception("Windows event rule matching failed for server %s; events kept, no alert", server_id)
        return 0
    if new_rows:
        # SIEM forwarding (docs/siem-forwarding.md); never raises.
        from app.services import siem_forwarding
        await siem_forwarding.enqueue_event_matches(db, server_id, new_rows)
    return written


# ── 2. The evaluator ────────────────────────────────────────────────────────

_MATCHES_SQL = """SELECT id, server_id::text AS sid, event_uid, event_time, received_at, log_name,
        provider, event_id, level, message, fields, extra_count
    FROM server_event_matches
    WHERE rule_id = CAST(:rid AS uuid) AND processed_at IS NULL
    ORDER BY received_at, event_time, id
    LIMIT :limit"""


async def prune(db, now: float) -> int:
    """Forget matches older than :data:`KEEP_DAYS` (processed or not)."""
    res = await db.execute(text("DELETE FROM server_event_matches WHERE received_at < :before"),
                           {"before": datetime.fromtimestamp(now, timezone.utc) - timedelta(days=KEEP_DAYS)})
    return res.rowcount or 0


async def _finish(db, ids: list[int], outcome: str, alert_id=None) -> None:
    if ids:
        await db.execute(text(
            """UPDATE server_event_matches SET processed_at = COALESCE(processed_at, NOW()),
                   outcome = :outcome, alert_id = CAST(:aid AS uuid)
               WHERE id = ANY(CAST(:ids AS bigint[]))"""),
            {"ids": ids, "outcome": outcome, "aid": str(alert_id) if alert_id else None})


async def _claim(db, ids: list[int]) -> set[int]:
    """Mark matches processed; the ids this pass claimed (another pass may have
    taken some first)."""
    if not ids:
        return set()
    rows = (await db.execute(text(
        """UPDATE server_event_matches SET processed_at = NOW()
           WHERE id = ANY(CAST(:ids AS bigint[])) AND processed_at IS NULL RETURNING id"""),
        {"ids": ids})).all()
    return {r[0] for r in rows}


async def evaluate_rule(db, rule, targets, *, now: float, allowed: bool, counts: dict,
                        servers: dict, ips: dict, branding=None) -> None:
    """Turn one rule's new matches into event alerts on the servers it judges."""
    match = parse(getattr(rule, "event_match", None))
    if match is None:
        match = parse((await db.execute(text("SELECT event_match FROM alert_rules WHERE id = :id"),
                                        {"id": rule.id})).scalar())
    rows = (await db.execute(text(_MATCHES_SQL), {"rid": str(rule.id), "limit": EVALUATE_LIMIT})).mappings().all()
    if not rows:
        return
    judged = set(targets)
    stale_before = datetime.fromtimestamp(now - FIRE_WINDOW_S, timezone.utc)
    skipped, stale = [], []
    groups: dict[tuple[str, str, int], list] = {}
    for r in rows:
        if r["sid"] not in judged or match is None:
            skipped.append(r["id"])
        elif r["received_at"] < stale_before:
            stale.append(r["id"])
        else:
            groups.setdefault((r["sid"], r["log_name"], int(r["event_id"])), []).append(r)
    await _finish(db, list(await _claim(db, skipped)), "not_judged")
    await _finish(db, list(await _claim(db, stale)), "stale")
    await db.commit()
    for (sid, log_name, event_id), items in groups.items():
        await _apply(db, rule, match, sid, log_name, event_id, items, now=now, allowed=allowed,
                     counts=counts, hostname=servers.get(sid, "server"), ip=ips.get(sid, ""),
                     branding=branding)


def _entry_message(item) -> str:
    text_ = brief(item["message"])
    return f"{item['provider']} {item['event_id']}" + (f": {text_}" if text_ else "")


def _event_facts(item) -> dict:
    """What the row keeps about the newest matching event."""
    event_time = item["event_time"]
    return {"event_provider": item["provider"], "event_level": item["level"],
            "event_time": event_alerts.iso(event_time) if isinstance(event_time, datetime) else None,
            "event_uid": item["event_uid"]}


async def _apply(db, rule, match: dict, sid: str, log_name: str, event_id: int, items: list, *,
                 now: float, allowed: bool, counts: dict, hostname: str, ip: str, branding) -> None:
    from app.services import alert_phrasing as ap
    from app.services import alert_notify_state as ns
    from app.services.server_health_service import create_server_alert, server_condition_silenced

    key = dedupe(rule.id, log_name, event_id)
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"winevent:{rule.id}:{sid}:{log_name}:{event_id}"})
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
    received = [i["received_at"] for i in items]
    open_row = (await db.execute(text(
        f"""SELECT id, triggered_at, metadata FROM alerts
            WHERE server_id = CAST(:sid AS uuid) AND status IN {event_alerts.OPEN_STATUSES_SQL}
              AND metadata->>'dedupe' = :dedupe
            ORDER BY triggered_at DESC LIMIT 1 FOR UPDATE"""),
        {"sid": sid, "dedupe": key})).mappings().first()

    if open_row is None:
        first = items[0]
        meta = {"rule_id": str(rule.id), "metric": METRIC, "win_event": condition_key(log_name, event_id),
                "event_channel": log_name, "event_id": event_id, **_event_facts(newest),
                **ns.sending_metadata(),
                **event_alerts.first_metadata(received[0], _entry_message(first), first["event_uid"])}
        for item in items[1:]:
            meta.update(event_alerts.occurrence_patch(meta, item["received_at"], _entry_message(item),
                                                      event_id=item["event_uid"]))
        meta["occurrences"] = total
        sentence = _sentence(label, log_name, event_id, first, 1)
        alert_id = await create_server_alert(db, sid, severity=rule.severity or "warning", message=sentence,
                                             source="windows_event", dedupe=key, metadata=meta)
        if not alert_id:
            # Another pass opened it between the read and the insert (the
            # advisory lock makes this rare): leave the matches for the next pass.
            await db.execute(text("UPDATE server_event_matches SET processed_at = NULL "
                                  "WHERE id = ANY(CAST(:ids AS bigint[]))"), {"ids": ids})
            await db.commit()
            return
        from app.services import alert_funnel
        await alert_funnel.stamp_priority(db, alert_id, getattr(rule, "priority", None), rule.severity or "warning")
        await _finish(db, ids, "alerted", alert_id)
        await db.commit()
        counts["raised"] += 1
        page = allowed and not await _in_cooldown(db, rule, sid, key, alert_id, now)
        if page:
            await _notify(db, rule, match, hostname, ip, log_name, event_id, newest, total, alert_id=alert_id,
                          first_seen=received[0], event="trigger", lifecycle="new", branding=branding)
            await _stamp(db, alert_id, {"notified_at": now})
        await ns.stamp(db, alert_id, page)
        await db.commit()
        return

    old_meta = open_row["metadata"] if isinstance(open_row["metadata"], dict) else json.loads(open_row["metadata"] or "{}")
    meta = dict(old_meta)
    patch: dict = {}
    for item in items:
        step = event_alerts.occurrence_patch(meta, item["received_at"], _entry_message(item),
                                             event_id=item["event_uid"], extra=_event_facts(item))
        meta.update(step)
        patch.update(step)
    patch["occurrences"] = event_alerts.occurrences(old_meta) + total
    await _stamp(db, open_row["id"], patch)
    await _finish(db, ids, "alerted", open_row["id"])
    await db.commit()
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    if allowed and event_alerts.repeat_page_due(old_meta, open_row["triggered_at"], now_dt, rule.cooldown or 0):
        sent = await _notify(db, rule, match, hostname, ip, log_name, event_id, newest, patch["occurrences"],
                             alert_id=open_row["id"], first_seen=open_row["triggered_at"],
                             event=event_alerts.repeat_event(patch), lifecycle="changed", branding=branding)
        if sent:
            await _stamp(db, open_row["id"], {"notified": True, "last_notified_at": now_dt.isoformat()})
            await db.commit()


async def _stamp(db, alert_id, meta: dict) -> None:
    await db.execute(text("UPDATE alerts SET metadata = COALESCE(metadata,'{}'::jsonb) || CAST(:m AS jsonb) "
                          "WHERE id = :id"), {"id": alert_id, "m": json.dumps(meta, default=str)})


async def _in_cooldown(db, rule, sid: str, key: str, alert_id, now: float) -> bool:
    """True while this condition's last page on the server is younger than the
    rule's cooldown (a row closed by hand and raised again stays quiet)."""
    cooldown = int(getattr(rule, "cooldown", 0) or 0)
    if cooldown <= 0:
        return False
    row = (await db.execute(text(
        f"""SELECT 1 FROM alerts
            WHERE server_id = CAST(:sid AS uuid) AND metadata->>'dedupe' = :dedupe AND id <> :aid
              AND metadata->>'notified' = 'true'
              AND {event_alerts.last_page_sql('alerts')} > :since
            LIMIT 1"""),
        {"sid": sid, "dedupe": key, "aid": alert_id,
         "since": datetime.fromtimestamp(now - cooldown, timezone.utc)})).first()
    return row is not None


def _sentence(label: str, log_name: str, event_id: int, item, occurrences: int) -> str:
    what = f"{log_name} event {event_id} ({item['provider']})"
    text_ = brief(item["message"])
    if occurrences > 1:
        head = f"{label} logged {what} {occurrences} times"
    else:
        head = f"{label} logged {what}"
    return f"{head}: {text_}" if text_ else f"{head}."


async def _notify(db, rule, match: dict, hostname: str, ip: str, log_name: str, event_id: int, item,
                  occurrences: int, *, alert_id, first_seen, event: str, lifecycle: str, branding) -> int:
    """Send one page through the shared dispatcher (alert id + delivery event)."""
    from app.services import alert_funnel
    from app.services import alert_phrasing as ap
    from app.services import host_alert_service as has
    from app.services import notification_context
    from app.services import siem_forwarding

    sev = rule.severity or "warning"
    now = datetime.now(timezone.utc)
    label = ap.host_label(hostname, ip)
    sentence = _sentence(label, log_name, event_id, item, occurrences)
    values = {"rule_name": rule.name or "Windows event", "severity": sev.upper(), "status": "ALERT",
              "host_suffix": f" — {label}", "event_sentence": sentence, "site_suffix": ""}
    values.update(await notification_context.asset_place(db, {"alert_id": alert_id}))

    def render(template: str) -> str:
        import re
        return re.sub(r"\{([a-z_]+)\}", lambda m: str(values.get(m[1], m[0])), template)

    event_time = item["event_time"]
    fields = item["fields"] if isinstance(item["fields"], dict) else json.loads(item["fields"] or "{}")
    account = "\\".join(v for v in (fields.get("SubjectDomainName"), fields.get("SubjectUserName")) if v) or None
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
                    ("Event", f"{log_name} {event_id} from {item['provider']}"),
                    ("Level", item["level"]),
                    ("Account", account),
                    ("Event time (server clock)",
                     event_time.strftime("%Y-%m-%d %H:%M:%S UTC") if isinstance(event_time, datetime) else None),
                    ("Occurrences", str(occurrences) if occurrences > 1 else None)],
        "triggered_at": now.isoformat(),
        "rule_id": str(rule.id), "rule_name": rule.name,
        "alert_id": str(alert_id),
        "delivery_event": event,
        "is_recovery": False,
        # The sentence quotes the event's message: SIEM forwarding withholds it
        # for events whose text carries command lines (docs/siem-forwarding.md).
        "text_excluded": siem_forwarding.text_excluded(log_name, event_id),
        **alert_funnel.notification_fields(sev, getattr(rule, "priority", None), trigger=True),
        **incident,
    })
