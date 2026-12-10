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
"""

from __future__ import annotations

from typing import Any, Iterable

DEFAULT_LEVELS = ["critical", "error", "warning"]
DEFAULT_FILTERS: list[dict[str, Any]] = [
    {"channel": "System", "levels": DEFAULT_LEVELS},
    {"channel": "Application", "levels": DEFAULT_LEVELS},
]

# Part of every agent's config ETag. Changing what /agents/config sends for an
# unchanged policy must change the ETag too, or agents holding the old one get
# 304 Not Modified and never see it. Bump this whenever that happens.
CONFIG_REVISION = "event-filter-mode-3"

LEVELS = ("critical", "error", "warning", "information", "verbose", "audit")

# collectors.go limits.
MAX_FILTERS = 32
MAX_LEVELS_PER_FILTER = 5
MAX_IDS_PER_FILTER = 64
MAX_TOTAL_LEVELS = 128
MAX_TOTAL_IDS = 512
MAX_CHANNEL_BYTES = 256
MAX_EVENT_ID = 2_147_483_647

FILTER_MODES = ("add", "replace")
# The mode of a policy saved before the mode existed: its own filters alone.
LEGACY_MODE = "replace"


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
        ids: list[int] = []
        for v in f.get("ids") or []:
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"Event ID {v!r} for {channel} is not a number") from None
            if not 1 <= n <= MAX_EVENT_ID:
                raise ValueError(f"Event ID {n} for {channel} is out of range")
            if n not in ids:
                ids.append(n)
        if len(ids) > MAX_IDS_PER_FILTER:
            raise ValueError(f"Event-log channel {channel} has more than {MAX_IDS_PER_FILTER} event IDs")
        total_levels += len(levels)
        total_ids += len(ids)
        if total_levels > MAX_TOTAL_LEVELS:
            raise ValueError(f"At most {MAX_TOTAL_LEVELS} event-log levels in all")
        if total_ids > MAX_TOTAL_IDS:
            raise ValueError(f"At most {MAX_TOTAL_IDS} event IDs in all")
        item: dict[str, Any] = {"channel": channel, "levels": levels}
        if ids:
            item["ids"] = ids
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
    without overlap comes back as it was."""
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
    return out


def effective_filters(stored: Iterable[Any] | None, profile: int | None = None,
                      mode: str = LEGACY_MODE) -> list[dict[str, Any]]:
    """What /agents/config sends: the preset (``profile`` for agents with
    detailed events, else the defaults) when the policy has no filters of its
    own; with filters, the preset plus them (``add``) or them alone
    (``replace``). A stored list the agent would reject (written before
    validation existed) falls back to the preset rather than silencing the
    collector, and a merged list over the agent's limits (a preset grown by a
    later release) to the policy's own filters."""
    try:
        own = validated_filters(stored)
    except ValueError:
        own = []
    base = base_filters(profile)
    if not own:
        return normalized(base)
    if mode == "add":
        try:
            return validated_filters(normalized(base + own))
        except ValueError:
            pass
    return normalized(own)


def config_filters(stored: Iterable[Any] | None, limits: dict | None, *, detailed: bool) -> list[dict[str, Any]]:
    """The exact list /agents/config sends one agent. Agents without detailed
    events get the defaults as their preset and no ``audit`` level (they
    cannot read it); never an empty list (the agent would query nothing)."""
    limits = limits if isinstance(limits, dict) else {}
    profile = int(limits.get("event_profile", 0) or 0) if detailed else None
    filters = effective_filters(stored, profile, filter_mode(limits))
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
        base += [{"channel": "Security", "levels": ["audit"],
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
    return raw
