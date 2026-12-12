"""Windows Event Log filters in agent policies.

The agent treats ``event_log_filters`` from /agents/config as the complete
list of channel/level queries to run: a non-null list replaces its built-in
defaults, so an empty list means "query nothing". Every policy stored ``[]``
(the column default, and the policy editor never set it), so each agent sent
event-log summaries only between enrolling and its first config fetch, and
the Events tab stayed empty from then on.

An empty policy list now means "the default filters", which the appliance
sends explicitly. Turning collection off is the ``event_log`` feature flag,
which the agent applies as an on/off switch.

``validated_filters`` mirrors the agent's own checks
(collectors.validatedEventLogFilters): the agent drops the whole list when
one entry is invalid, so a policy is refused at save time instead.

A policy's own filters and the role preset (1.25.52): a policy stores
``cardinality_limits.event_filter_mode``. ``add`` sends the role preset (or
the defaults, for agents without detailed events) plus the policy's own
filters; ``replace`` sends the policy's own filters alone. A policy saved
before the mode existed has none and keeps ``replace``, its old behaviour, so
an upgrade never changes what an agent collects; the policy editor creates new
policies with ``add``. Adding one line used to drop the whole preset silently.

A channel may appear in several filters (one condition per line). What is sent
is ``normalized``: one query per channel and level, the event IDs of filters
that share a level merged, and a level some filter takes whole never narrowed
by another. So no two queries overlap: the summary counts of agents without
detailed events are never doubled, and no two detailed queries share a
bookmark. A list that was already free of overlap is sent unchanged, so the
agents' bookmarks stay valid.

Conditions (agent 1.16.0, capability ``event_filter_v2``; see
``docs/event-filter-templates.md``): a filter may also name a ``provider``,
``exclude_ids`` (not with ``ids``), one EventData ``field`` (exact) and
``message`` text (contained, ignoring case; detailed events only). The agent
puts provider, exclusions and field into its query and tests the message after
reading. Older agents would ignore the conditions and collect more than asked,
so ``config_filters`` sends filters with conditions only to agents with the
capability and leaves them out for the rest. Filters with conditions are never
merged with plain ones; one is dropped only when a plain filter already takes
its channel and level whole.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

DEFAULT_LEVELS = ["critical", "error", "warning"]
DEFAULT_FILTERS: list[dict[str, Any]] = [
    {"channel": "System", "levels": DEFAULT_LEVELS},
    {"channel": "Application", "levels": DEFAULT_LEVELS},
]

# Part of every agent's config ETag. Changing what /agents/config sends for an
# unchanged policy must change the ETag too, or agents holding the old one get
# 304 Not Modified and never see it. Bump this whenever that happens.
CONFIG_REVISION = "security-1102-information-4"

LEVELS = ("critical", "error", "warning", "information", "verbose", "audit")

# collectors.go limits.
MAX_FILTERS = 32
MAX_LEVELS_PER_FILTER = 5
MAX_IDS_PER_FILTER = 64
MAX_TOTAL_LEVELS = 128
MAX_TOTAL_IDS = 512
MAX_CHANNEL_BYTES = 256
MAX_EVENT_ID = 2_147_483_647

MAX_EXCLUDE_IDS = 20
MAX_PROVIDER_BYTES = 256
MAX_FIELD_NAME_BYTES = 64
MAX_FIELD_VALUE_BYTES = 256
MESSAGE_CHARS = (3, 128)
CONDITIONS_CAPABILITY = "event_filter_v2"
CONDITION_KEYS = ("provider", "exclude_ids", "field", "message")
_FIELD_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")

FILTER_MODES = ("add", "replace")
# The mode of a policy saved before the mode existed: its own filters alone.
LEGACY_MODE = "replace"


def _literal(value: Any, what: str, channel: str, limit: int) -> str:
    """A value the agent puts inside a single-quoted XPath literal."""
    text_value = str(value if value is not None else "").strip()
    if not text_value:
        raise ValueError(f"{what} for {channel} is empty")
    if len(text_value.encode()) > limit:
        raise ValueError(f"{what} for {channel} is longer than {limit} bytes")
    if any(c in "'\"" or not c.isprintable() for c in text_value):
        raise ValueError(f"{what} for {channel} may not contain quotes or control characters")
    return text_value


def _ids(raw: Any, what: str, channel: str) -> list[int]:
    ids: list[int] = []
    for v in raw or []:
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"{what} {v!r} for {channel} is not a number") from None
        if not 1 <= n <= MAX_EVENT_ID:
            raise ValueError(f"{what} {n} for {channel} is out of range")
        if n not in ids:
            ids.append(n)
    return ids


def _conditions(f: dict, channel: str, has_ids: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if f.get("provider") not in (None, ""):
        out["provider"] = _literal(f["provider"], "Provider", channel, MAX_PROVIDER_BYTES)
    exclude = _ids(f.get("exclude_ids"), "Excluded event ID", channel)
    if exclude:
        if has_ids:
            raise ValueError(f"{channel}: use event IDs or excluded event IDs, not both")
        if len(exclude) > MAX_EXCLUDE_IDS:
            raise ValueError(f"{channel} has more than {MAX_EXCLUDE_IDS} excluded event IDs")
        out["exclude_ids"] = exclude
    field = f.get("field")
    if field not in (None, {}):
        if not isinstance(field, dict):
            raise ValueError(f"The field condition for {channel} must be a name and a value")
        name = str(field.get("name") or "").strip()
        if not name or len(name) > MAX_FIELD_NAME_BYTES or not _FIELD_NAME.match(name):
            raise ValueError(f"Field name {name!r} for {channel} must be 1 to {MAX_FIELD_NAME_BYTES} letters, "
                             "digits, '_', '.' or '-'")
        out["field"] = {"name": name, "value": _literal(field.get("value"), f"The value of {name}", channel,
                                                         MAX_FIELD_VALUE_BYTES)}
    if f.get("message") not in (None, ""):
        message = str(f["message"]).strip()
        lo, hi = MESSAGE_CHARS
        if not lo <= len(message) <= hi or any(not c.isprintable() for c in message):
            raise ValueError(f"Message text for {channel} must be {lo} to {hi} printable characters")
        out["message"] = message
    return out


def has_conditions(f: dict) -> bool:
    return any(f.get(k) for k in CONDITION_KEYS)


def validated_filters(raw: Iterable[Any] | None) -> list[dict[str, Any]]:
    """The policy's filters in stored form (channel trimmed, levels lower-case
    and de-duplicated, IDs as ints). ValueError names the first problem."""
    filters = list(raw or [])
    if len(filters) > MAX_FILTERS:
        raise ValueError(f"At most {MAX_FILTERS} event-log channels")
    out: list[dict[str, Any]] = []
    total_levels = total_ids = 0
    for i, f in enumerate(filters, 1):
        if not isinstance(f, dict):
            raise ValueError(f"Event-log filter {i} must be an object")
        channel = str(f.get("channel") or "").strip()
        if not channel:
            raise ValueError(f"Event-log filter {i} has no channel")
        if len(channel.encode()) > MAX_CHANNEL_BYTES:
            raise ValueError(f"Event-log channel {channel[:40]}… is too long")
        levels: list[str] = []
        for lv in f.get("levels") or []:
            lv = str(lv).strip().lower()
            if lv == "info":
                lv = "information"
            if lv not in LEVELS:
                raise ValueError(f"Event-log level {lv!r} for {channel} is not one of {', '.join(LEVELS)}")
            if lv not in levels:
                levels.append(lv)
        if not levels:
            raise ValueError(f"Event-log channel {channel} has no levels")
        if len(levels) > MAX_LEVELS_PER_FILTER:
            raise ValueError(f"Event-log channel {channel} has more than {MAX_LEVELS_PER_FILTER} levels")
        ids = _ids(f.get("ids"), "Event ID", channel)
        if len(ids) > MAX_IDS_PER_FILTER:
            raise ValueError(f"Event-log channel {channel} has more than {MAX_IDS_PER_FILTER} event IDs")
        conditions = _conditions(f, channel, bool(ids))
        total_levels += len(levels)
        total_ids += len(ids) + len(conditions.get("exclude_ids", []))
        if total_levels > MAX_TOTAL_LEVELS:
            raise ValueError(f"At most {MAX_TOTAL_LEVELS} event-log levels in all")
        if total_ids > MAX_TOTAL_IDS:
            raise ValueError(f"At most {MAX_TOTAL_IDS} event IDs in all")
        item: dict[str, Any] = {"channel": channel, "levels": levels}
        if ids:
            item["ids"] = ids
        item.update(conditions)
        out.append(item)
    return out


def filter_mode(limits: dict | None) -> str:
    """``add`` or ``replace`` (see the module docstring); legacy policies replace."""
    mode = (limits or {}).get("event_filter_mode") if isinstance(limits, dict) else None
    return mode if mode in FILTER_MODES else LEGACY_MODE


def base_filters(profile: int | None) -> list[dict[str, Any]]:
    """The role preset for agents with detailed events, the defaults otherwise."""
    if profile is not None:
        return role_filters(profile)
    return [dict(f, levels=list(f["levels"])) for f in DEFAULT_FILTERS]


def normalized(filters: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validated filters rewritten so that no two queries overlap.

    Per channel (the first spelling wins) and level: every event when any
    filter takes that level whole, else the event IDs of all filters for it,
    in first-seen order. Levels with the same IDs share one filter, split at
    the agent's per-filter limits. Order follows first appearance, so a list
    without overlap comes back as it was.

    Filters with conditions follow the plain ones, never merged with them:
    identical ones share their levels, and a level a plain filter takes whole
    on that channel is left out (those events are collected already)."""
    filters = list(filters)
    conditioned = [f for f in filters if has_conditions(f)]
    filters = [f for f in filters if not has_conditions(f)]
    channels: dict[str, dict[str, Any]] = {}
    for f in filters:
        ch = channels.setdefault(f["channel"].lower(), {"name": f["channel"], "levels": {}})
        ids = list(f.get("ids") or [])
        for lv in f["levels"]:
            if lv not in ch["levels"]:
                ch["levels"][lv] = list(ids) if ids else None
                continue
            current = ch["levels"][lv]
            if current is None:
                continue
            if not ids:
                ch["levels"][lv] = None
            else:
                current.extend(i for i in ids if i not in current)
    out: list[dict[str, Any]] = []
    for ch in channels.values():
        groups: dict[tuple[int, ...], list[str]] = {}
        for lv, ids in ch["levels"].items():
            groups.setdefault(tuple(ids) if ids else (), []).append(lv)
        for ids, levels in groups.items():
            for i in range(0, len(levels), MAX_LEVELS_PER_FILTER):
                chunk = levels[i:i + MAX_LEVELS_PER_FILTER]
                if not ids:
                    out.append({"channel": ch["name"], "levels": list(chunk)})
                    continue
                for j in range(0, len(ids), MAX_IDS_PER_FILTER):
                    out.append({"channel": ch["name"], "levels": list(chunk),
                                "ids": list(ids[j:j + MAX_IDS_PER_FILTER])})
    whole = {(ch_key, lv) for ch_key, ch in channels.items() for lv, ids in ch["levels"].items() if ids is None}
    merged: dict[tuple, dict[str, Any]] = {}
    for f in conditioned:
        field = f.get("field") or {}
        key = (f["channel"].lower(), tuple(f.get("ids") or ()), f.get("provider", "").lower(),
               tuple(sorted(f.get("exclude_ids") or ())), field.get("name", ""), field.get("value", ""),
               f.get("message", "").lower())
        levels = [lv for lv in f["levels"] if (f["channel"].lower(), lv) not in whole]
        if not levels:
            continue
        if key in merged:
            merged[key]["levels"].extend(lv for lv in levels if lv not in merged[key]["levels"])
        else:
            merged[key] = dict(f, levels=list(levels))
    for f in merged.values():
        for i in range(0, len(f["levels"]), MAX_LEVELS_PER_FILTER):
            out.append(dict(f, levels=f["levels"][i:i + MAX_LEVELS_PER_FILTER]))
    return out


def effective_filters(stored: Iterable[Any] | None, profile: int | None = None,
                      mode: str = LEGACY_MODE) -> list[dict[str, Any]]:
    """What /agents/config sends: the preset (``profile`` for agents with
    detailed events, else the defaults) when the policy has no filters of its
    own; with filters, the preset plus them (``add``) or them alone
    (``replace``). A stored list the agent would reject (written before
    validation existed) falls back to the preset rather than silencing the
    collector. A merged list over the agent's limits (a preset grown by a
    later release) first tries the preset as it was before it grew
    (``previous_preset``), so the policy keeps collecting what it did, and
    only then the policy's own filters."""
    try:
        own = validated_filters(stored)
    except ValueError:
        own = []
    base = base_filters(profile)
    if not own:
        return normalized(base)
    if mode == "add":
        for preset in (base, previous_preset(base)):
            try:
                return validated_filters(normalized(preset + own))
            except ValueError:
                continue
    return normalized(own)


def previous_preset(base: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The preset as released before it grew. 1.25.54 added ``information``
    to the domain controller's Security line (Security 1102 is Level 4). Over
    the agent's limits with a policy's own filters, the preset falls back to
    this instead of being dropped whole; saving such a policy is still
    refused (``check_policy``), so an operator sees it on the next edit."""
    return [dict(f, levels=[lv for lv in f["levels"] if lv != "information"])
            if f["channel"] == "Security" and 1102 in (f.get("ids") or []) and len(f["levels"]) > 1
            else f
            for f in base]


def config_filters(stored: Iterable[Any] | None, limits: dict | None, *, detailed: bool,
                   conditions: bool = False) -> list[dict[str, Any]]:
    """The exact list /agents/config sends one agent. Agents without detailed
    events get the defaults as their preset and no ``audit`` level (they
    cannot read it); agents without ``event_filter_v2`` (``conditions``) get no
    filter with conditions (they would collect more than asked); never an empty
    list (the agent would query nothing)."""
    limits = limits if isinstance(limits, dict) else {}
    profile = int(limits.get("event_profile", 0) or 0) if detailed else None
    filters = effective_filters(stored, profile, filter_mode(limits))
    if not (conditions and detailed):
        filters = [f for f in filters if not has_conditions(f)] or effective_filters([], profile)
    if not detailed:
        filters = [dict(f, levels=[lv for lv in f["levels"] if lv != "audit"])
                   for f in filters if any(lv != "audit" for lv in f["levels"])]
        filters = filters or effective_filters([])
    return filters


def check_policy(stored: Iterable[Any] | None, limits: dict | None) -> list[dict[str, Any]]:
    """The policy's own filters as stored, refused (ValueError) when they, or
    they added to the preset, break the agent's limits."""
    own = validated_filters(stored)
    limits = limits if isinstance(limits, dict) else {}
    if own and filter_mode(limits) == "add":
        profile = int(limits.get("event_profile", 0) or 0)
        for base in (role_filters(profile), base_filters(None)):
            try:
                validated_filters(normalized(base + own))
            except ValueError as exc:
                raise ValueError(f"Added to the role preset: {exc}") from None
    return own


def role_filters(profile: int) -> list[dict[str, Any]]:
    """Explicitly assigned server roles; never infer a role from its hostname.

    Details-capable agents always collect OS lifecycle evidence separately.
    Busy audit success/process creation streams are intentionally opt-in.
    """
    base = [{"channel": "System", "levels": ["critical", "error"]},
            {"channel": "Application", "levels": ["critical", "error"]}]
    if profile == 1:  # Domain controller
        # Eventlog emits 1102 at Level 4. Keep the Level 0 query and its ID
        # order intact so existing audit bookmarks still apply.
        base += [{"channel": "Security", "levels": ["audit", "information"],
                  "ids": [4625, 4740, 4720, 4726, 4728, 4732, 4756, 1102]},
                 {"channel": "Directory Service", "levels": ["critical", "error", "warning"]},
                 {"channel": "DNS Server", "levels": ["critical", "error", "warning"]},
                 {"channel": "DFS Replication", "levels": ["critical", "error"]}]
    elif profile == 2:  # IIS
        base += [{"channel": "Microsoft-Windows-IIS-Configuration/Operational", "levels": ["critical", "error", "warning"]}]
    elif profile == 3:  # SQL Server; selected warnings in addition to errors
        base += [{"channel": "Application", "levels": ["warning"], "ids": [825, 17883, 17884, 17887, 17888]}]
    return base


def validated_limits(raw: dict) -> dict:
    mode = raw.get("event_filter_mode")
    if mode is not None and mode not in FILTER_MODES:
        raise ValueError(f"event_filter_mode must be one of {', '.join(FILTER_MODES)}")
    bounds = {"event_profile": (0, 3), "event_interval_s": (60, 3600),
              "event_max_events": (50, 1000), "event_max_bytes": (16384, 1048576),
              "event_message_bytes": (256, 8192)}
    for key, (lo, hi) in bounds.items():
        if key in raw and (isinstance(raw[key], bool) or not isinstance(raw[key], int) or not lo <= raw[key] <= hi):
            raise ValueError(f"{key} must be an integer between {lo} and {hi}")
    from app.services import process_executions
    if process_executions.POLICY_KEY in raw:
        # The process execution record's settings, stored complete.
        raw[process_executions.POLICY_KEY] = process_executions.validated_policy(raw[process_executions.POLICY_KEY])
    from app.services import patch_inventory
    if patch_inventory.POLICY_KEY in raw:
        raw[patch_inventory.POLICY_KEY] = patch_inventory.validated_policy(raw[patch_inventory.POLICY_KEY])
    from app.services import file_integrity
    if file_integrity.POLICY_KEY in raw:
        raw[file_integrity.POLICY_KEY] = file_integrity.validated_policy(raw[file_integrity.POLICY_KEY])
    return raw
