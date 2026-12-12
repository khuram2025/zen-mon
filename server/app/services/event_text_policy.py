"""Windows events whose message text is never searched, shown or forwarded.

One shared definition (fleet search, the server timeline and, later, event
forwarding): events whose message text carries a command line, a script or a
task definition. Their metadata (channel, event ID, provider, level, times)
stays usable; only the message text is withheld.

* Security 4688 / 4689: process creation and exit (command lines);
* Security 4697 and System 7045: a service was installed (its program and
  arguments);
* Security 4698 / 4702: a scheduled task was created / updated (the task XML
  with its command and arguments);
* Sysmon 1: process creation (command lines);
* PowerShell Operational 4103 / 4104: module logging and script blocks;
* Windows PowerShell 400 / 403 / 600 / 800: engine and pipeline events, which
  carry the host application's command line and pipeline text.

The appliance stores a few channels in their canonical spelling (System,
Security, ...; ``server_event_service.CHANNEL_NAMES``) and every other one in
lower case, so every comparison here ignores case: the SQL compares
``lower(log_name)`` with lower-case names.
"""

from __future__ import annotations

SYSMON = "microsoft-windows-sysmon/operational"
POWERSHELL = "microsoft-windows-powershell/operational"
WINDOWS_POWERSHELL = "windows powershell"

# (lower-case channel, event IDs). Keep this the one list.
TEXT_EXCLUDED: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("security", (4688, 4689, 4697, 4698, 4702)),
    ("system", (7045,)),
    (SYSMON, (1,)),
    (POWERSHELL, (4103, 4104)),
    (WINDOWS_POWERSHELL, (400, 403, 600, 800)),
)


def text_excluded(log_name: object, event_id: object) -> bool:
    """Whether the message text of this event must never be searched, shown
    or forwarded (channel compared ignoring case)."""
    try:
        eid = int(event_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    channel = str(log_name or "").casefold()
    return any(channel == c and eid in ids for c, ids in TEXT_EXCLUDED)


def excluded_sql(log_name_col: str = "log_name", event_id_col: str = "event_id") -> str:
    """A ClickHouse condition true for the excluded events. Column names are
    the caller's own identifiers (never user input)."""
    return "(" + " OR ".join(
        f"(lower({log_name_col}) = '{channel}' AND {event_id_col} IN ({', '.join(map(str, ids))}))"
        for channel, ids in TEXT_EXCLUDED) + ")"


def allowed_sql(log_name_col: str = "log_name", event_id_col: str = "event_id") -> str:
    """A ClickHouse condition true for events whose text may be used."""
    return f"NOT {excluded_sql(log_name_col, event_id_col)}"
