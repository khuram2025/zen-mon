"""Event filter templates (NemesIIS response plan, Phase 1 part 3).

One-click additions to an agent policy's own event filters for the security
events of the customer report's section 8. A template is an ordinary filter
line (``event_log_policy`` validates and sends it); the catalogue only names
it, says how busy it is and which host prerequisite it needs.

High-volume templates (process creation 4688, Sysmon process, network and DNS
events) are listed but not offered: the event budget (200 events and 256 KiB
per collection by default, at most 1,000) would be spent on them and System
and Application errors would wait. They belong to the execution record stream
of Phase 2 with its own budget.

``needed_prerequisites`` maps a server's effective filters to the
prerequisites (``collection_coverage.PREREQUISITES``) without which those
filters can never return an event; the coverage page shows a needed one that
is missing as an error.
"""

from __future__ import annotations

from typing import Any, Iterable

SECURITY = "Security"
SYSTEM = "System"
POWERSHELL = "Microsoft-Windows-PowerShell/Operational"
SYSMON = "Microsoft-Windows-Sysmon/Operational"

VOLUMES = ("low", "moderate", "high")

TEMPLATES: list[dict[str, Any]] = [
    {"key": "audit_log_cleared", "label": "Security log cleared (1102)",
     "filter": {"channel": SECURITY, "levels": ["information"], "ids": [1102]}, "volume": "low", "requires": [],
     "note": "Always logged."},
    {"key": "logon_failed", "label": "Failed sign-in (4625)",
     "filter": {"channel": SECURITY, "levels": ["audit"], "ids": [4625]}, "volume": "moderate", "requires": [],
     "note": "Needs Audit Logon failure auditing (on by default). Bursts during a password attack; the budget "
             "holds the rest for later collections."},
    {"key": "user_created", "label": "User account created (4720)",
     "filter": {"channel": SECURITY, "levels": ["audit"], "ids": [4720]}, "volume": "low", "requires": [],
     "note": "Needs Audit User Account Management (on by default on domain controllers)."},
    {"key": "service_installed_security", "label": "Service installed, security log (4697)",
     "filter": {"channel": SECURITY, "levels": ["audit"], "ids": [4697]}, "volume": "low", "requires": [],
     "note": "Needs Audit Security System Extension, which is off by default; the System template below "
             "needs no auditing."},
    {"key": "service_installed_system", "label": "Service installed, System log (7045)",
     "filter": {"channel": SYSTEM, "levels": ["information"], "ids": [7045], "provider": "Service Control Manager"},
     "volume": "low", "requires": [], "note": "Always logged."},
    {"key": "scheduled_task_created", "label": "Scheduled task created (4698)",
     "filter": {"channel": SECURITY, "levels": ["audit"], "ids": [4698]}, "volume": "low", "requires": [],
     "note": "Needs Audit Other Object Access Events, which is off by default."},
    {"key": "powershell_script_block", "label": "PowerShell script block (4104)",
     "filter": {"channel": POWERSHELL, "levels": ["warning", "verbose"], "ids": [4104]}, "volume": "moderate",
     "requires": ["powershell_script_block_logging"],
     "note": "Warning-level blocks are the ones PowerShell itself finds suspicious; verbose adds every block "
             "and can be busy on servers that run scripts."},
    {"key": "sysmon_file_created", "label": "Sysmon file created (11)",
     "filter": {"channel": SYSMON, "levels": ["information"], "ids": [11]}, "volume": "moderate",
     "requires": ["sysmon"], "note": "Volume depends on the Sysmon configuration."},
    {"key": "sysmon_registry_value", "label": "Sysmon registry value set (13)",
     "filter": {"channel": SYSMON, "levels": ["information"], "ids": [13]}, "volume": "moderate",
     "requires": ["sysmon"], "note": "Volume depends on the Sysmon configuration."},
    {"key": "windows_update_install", "label": "Windows Update installed or failed (19, 20)",
     "filter": {"channel": SYSTEM, "levels": ["information", "error"], "ids": [19, 20],
                "provider": "Microsoft-Windows-WindowsUpdateClient"}, "volume": "low", "requires": [],
     "note": "Always logged."},
    {"key": "process_created", "label": "Process created (4688)",
     "filter": {"channel": SECURITY, "levels": ["audit"], "ids": [4688]}, "volume": "high",
     "requires": ["process_creation_audit", "process_command_line"]},
    {"key": "sysmon_process_created", "label": "Sysmon process created (1)",
     "filter": {"channel": SYSMON, "levels": ["information"], "ids": [1]}, "volume": "high", "requires": ["sysmon"]},
    {"key": "sysmon_network", "label": "Sysmon network connection (3)",
     "filter": {"channel": SYSMON, "levels": ["information"], "ids": [3]}, "volume": "high", "requires": ["sysmon"]},
    {"key": "sysmon_dns", "label": "Sysmon DNS query (22)",
     "filter": {"channel": SYSMON, "levels": ["information"], "ids": [22]}, "volume": "high", "requires": ["sysmon"]},
]

HIGH_VOLUME_NOTE = ("Too busy for the event budget: System and Application errors would wait behind it. "
                    "Planned for the execution record stream, which has its own budget.")


def catalogue() -> list[dict[str, Any]]:
    """The templates for the policy editor; ``offered`` is false for high-volume ones."""
    out = []
    for t in TEMPLATES:
        offered = t["volume"] != "high"
        out.append({**t, "filter": dict(t["filter"]), "offered": offered,
                    "note": t.get("note") if offered else HIGH_VOLUME_NOTE})
    return out


def _collects(f: dict, channel: str, event_id: int | None) -> bool:
    """Whether filter ``f`` can return events of ``channel`` (``event_id``, or any)."""
    if str(f.get("channel") or "").casefold() != channel.casefold():
        return False
    if event_id is None:
        return True
    ids = f.get("ids") or []
    if ids and event_id not in ids:
        return False
    return event_id not in (f.get("exclude_ids") or [])


def needed_prerequisites(filters: Iterable[dict]) -> list[str]:
    """Prerequisites without which some of ``filters`` can return nothing."""
    filters = list(filters or [])
    need: list[str] = []

    def add(*keys: str) -> None:
        need.extend(k for k in keys if k not in need)

    for f in filters:
        if _collects(f, SYSMON, None):
            add("sysmon")
        if _collects(f, POWERSHELL, 4104):
            add("powershell_script_block_logging")
        if _collects(f, SECURITY, 4688) and "audit" in (f.get("levels") or []):
            add("process_creation_audit", "process_command_line")
    return need
