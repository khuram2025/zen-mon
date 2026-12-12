"""Recommended default alert rules for the whole appliance (alerting audit 2026-11-19,
plan step 2.1).

The product ships only a handful of rules (device down, latency, loss, interfaces,
CPU / memory / filesystem, agent offline, restarts). Professional monitoring
products also alert by default on service checks, certificates, critical device
CPU and memory, discards and disk saturation. These are offered here as
recommendations, like a template's recommended rules (``rule_packs``): nothing is
created or enabled until an operator accepts one, which creates one ordinary rule
remembering where it came from (``alert_rules.pack_key`` = ``default:<key>``,
``profile_id`` NULL, ``pack_accepted``).

A recommendation is shown as *covered* when an enabled, unscoped rule already
watches the same condition (for example a customer's own "Service Down" rule), so
accepting it would only duplicate alerts.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PACK_PREFIX = "default:"

# Ordered as the page shows them. ``family`` decides which create path is used:
# server metrics go through the host rule API, everything else (device, service,
# trap, syslog, monitoring gaps) the rule API.
CATALOGUE: list[dict[str, Any]] = [
    {"key": "service_down", "family": "service", "name": "Service check down",
     "description": "Any service check confirmed down for 2 minutes (after its own retries). "
                    "Also a TLS certificate within its critical days (default 7).",
     "metric": "service_status", "operator": "==", "threshold": 0, "trigger_on": "down",
     "min_duration": 120, "clear_duration": None, "severity": "critical", "priority": "P2",
     "recovery_alert": True, "cooldown": 0},
    {"key": "service_degraded", "family": "service", "name": "Service check degraded",
     "description": "Any service check in warning state for 5 minutes, including a TLS "
                    "certificate within its warning days (default 30).",
     "metric": "service_status", "operator": "==", "threshold": 0, "trigger_on": "degraded",
     "min_duration": 300, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    {"key": "certificate_expiring", "family": "service", "name": "Certificate expiring",
     "description": "A certificate checked by a service check expires within 30 days.",
     "metric": "service_tls_days", "operator": "<", "threshold": 30, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    {"key": "certificate_expiring_soon", "family": "service", "name": "Certificate expiring soon",
     "description": "A certificate checked by a service check expires within 7 days.",
     "metric": "service_tls_days", "operator": "<", "threshold": 7, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "critical", "priority": "P2",
     "recovery_alert": True, "cooldown": 0},
    {"key": "f5_certificate_expiring", "family": "device", "name": "F5 certificate expiring",
     "description": "A certificate in an F5 device's inventory expires within 30 days.",
     "metric": "f5_cert_days", "operator": "<", "threshold": 30, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    {"key": "device_degraded", "family": "device", "name": "Device degraded",
     "description": "A device whose confirmed status is Degraded (slow or lossy replies, "
                    "Settings > Monitoring limits) for 5 minutes.",
     "metric": "ping_status", "operator": "==", "threshold": 0, "trigger_on": "degraded",
     "min_duration": 300, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    {"key": "device_cpu_critical", "family": "device", "name": "Critical device CPU (SNMP)",
     "description": "SNMP-reported CPU above 95% for 5 minutes (all devices).",
     "metric": "cpu", "operator": ">", "threshold": 95, "trigger_on": "any",
     "min_duration": 300, "clear_duration": 300, "severity": "critical", "priority": "P2",
     "recovery_alert": True, "cooldown": 300},
    {"key": "device_memory_critical", "family": "device", "name": "Critical device memory (SNMP)",
     "description": "SNMP-reported memory above 95% for 5 minutes (all devices).",
     "metric": "memory", "operator": ">", "threshold": 95, "trigger_on": "any",
     "min_duration": 300, "clear_duration": 300, "severity": "critical", "priority": "P2",
     "recovery_alert": True, "cooldown": 300},
    {"key": "interface_discards", "family": "device", "name": "Interface discards high",
     "description": "More than 100 discarded packets per poll on an interface for 10 minutes.",
     "metric": "if_discards", "operator": ">", "threshold": 100, "trigger_on": "any",
     "min_duration": 600, "clear_duration": 300, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 300},
    {"key": "interface_error_rate", "family": "device", "name": "Interface error rate high",
     "description": "More than 1% of an interface's packets in error, poll after poll for 10 minutes "
                    "(the worse direction; quiet intervals under 1,000 packets are not judged).",
     "metric": "if_error_rate_pct", "operator": ">", "threshold": 1, "trigger_on": "any",
     "min_duration": 600, "clear_duration": 300, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 300},
    {"key": "interface_flapping", "family": "device", "name": "Interface flapping",
     "description": "An interface went down or came up at least 5 times in 15 minutes. "
                    "Clears once it has not changed state for 15 minutes.",
     "metric": "if_flaps", "operator": ">=", "threshold": 5, "trigger_on": "any",
     "min_duration": 900, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    {"key": "disk_io_saturated", "family": "server", "name": "Disk I/O saturated",
     "description": "Disk busy time above 90% averaged over 15 minutes (all servers).",
     "metric": "host_disk_util_pct", "operator": "gt", "threshold": 90, "trigger_on": "any",
     "min_duration": 900, "clear_duration": 900, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 300},
    # Server depth metrics (alerting plan G-9/G-10, app.services.host_depth_metrics).
    {"key": "swap_high", "family": "server", "name": "Swap usage high",
     "description": "More than 80% of a server's swap (page file) in use, averaged over 15 minutes "
                    "(all servers; servers without swap are not judged).",
     "metric": "host_swap_pct", "operator": "gt", "threshold": 80, "trigger_on": "any",
     "min_duration": 900, "clear_duration": 900, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 300},
    {"key": "filesystem_full_soon", "family": "server", "name": "Filesystem full within 7 days",
     "description": "A filesystem will be full within 7 days at its growth over the last week "
                    "(least-squares trend; needs a day of history). Clears at 8 days.",
     "metric": "host_fs_days_left", "operator": "lt", "threshold": 7, "trigger_on": "any",
     "min_duration": 3600, "clear_duration": 3600, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 300},
    {"key": "clock_skew", "family": "server", "name": "Server clock wrong",
     "description": "A server's clock is more than 60 seconds away from the appliance's, upload after "
                    "upload for 10 minutes (wrong time breaks logs, certificates and sign-in).",
     "metric": "host_clock_skew_s", "operator": "gt", "threshold": 60, "trigger_on": "any",
     "min_duration": 600, "clear_duration": 600, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 300},
    {"key": "auto_service_stopped", "family": "server", "name": "Automatic service stopped",
     "description": "A service set to start automatically stopped unexpectedly (non-zero exit code, "
                    "or failed) for 5 minutes, one alert per service. Services that finish cleanly "
                    "(trigger-start, delayed-start, one-shot) are not reported.",
     "metric": "host_auto_service_stopped", "operator": "gt", "threshold": 0, "trigger_on": "any",
     "min_duration": 300, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 300},
    {"key": "device_cold_start", "family": "trap", "name": "Device restarted (SNMP trap)",
     "description": "A device sent a coldStart trap (it restarted). One page per device per 15 minutes.",
     "metric": "trap", "operator": "==", "threshold": 1, "trap_oid": "1.3.6.1.6.3.1.1.5.1",
     "trigger_on": "any", "min_duration": 0, "clear_duration": None, "severity": "warning",
     "priority": "P3", "recovery_alert": False, "cooldown": 900},
    {"key": "syslog_critical", "family": "syslog", "name": "Critical syslog",
     "description": "A device logged an emergency, alert or critical message (syslog severity 0-2). "
                    "One page per device per 15 minutes.",
     "metric": "syslog", "operator": "<=", "threshold": 2, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "critical", "priority": "P2",
     "recovery_alert": False, "cooldown": 900},
    # Agent coverage (NemesIIS response plan, Phase 0; app.services.agent_collection).
    {"key": "agent_enrolment_stalled", "family": "monitoring", "name": "Agent enrolment stalled",
     "description": "An authorized agent has not finished enrolling 30 minutes after its last enrolment step. "
                    "Agents awaiting authorization are not included.",
     "metric": "agent_enrolment_stalled", "operator": ">=", "threshold": 30, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    {"key": "agent_collector_failing", "family": "monitoring", "name": "Agent collection failing",
     "description": "One part of an online agent's collection (performance metrics, processes, services, "
                    "Windows events or inventory) has reported an error or delivered nothing for 30 minutes.",
     "metric": "agent_collector_failing", "operator": ">=", "threshold": 30, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    # Agents 1.15.0+ count what they lose before delivery (collection_coverage, migrate-223).
    {"key": "agent_data_lost", "family": "monitoring", "name": "Agent data lost",
     "description": "An agent dropped collected data before it reached the appliance in the last hour "
                    "(payload too large, spool full, deleted unsent or refused). Agents 1.15.0 and later.",
     "metric": "agent_data_lost", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0},
    # Collected Windows events (windows_event_alerts, migrate-222). They fire only on
    # events the agent policy collects: Security audit events need the channel and IDs
    # in the server's event policy.
    {"key": "windows_audit_log_cleared", "family": "server", "name": "Security audit log cleared",
     "description": "A Windows server's Security log was cleared (Security event 1102). Needs the Security "
                    "channel's event 1102 in the server's event policy (the domain controller preset has it).",
     "metric": "host_windows_event", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "critical", "priority": "P2",
     "recovery_alert": False, "cooldown": 900,
     "event_match": {"channel": "Security", "event_ids": [1102]}},
    {"key": "windows_service_installed", "family": "server", "name": "Windows service installed",
     "description": "A service was installed on a Windows server (Security event 4697). Needs event 4697 in "
                    "the server's event policy and the \"Security System Extension\" audit policy on the server.",
     "metric": "host_windows_event", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 900,
     "event_match": {"channel": "Security", "event_ids": [4697]}},
    {"key": "windows_scheduled_task_created", "family": "server", "name": "Windows scheduled task created",
     "description": "A scheduled task was created on a Windows server (Security event 4698). Needs event 4698 "
                    "in the server's event policy and the \"Other Object Access Events\" audit policy on the server.",
     "metric": "host_windows_event", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 900,
     "event_match": {"channel": "Security", "event_ids": [4698]}},
    {"key": "windows_user_created", "family": "server", "name": "Windows user account created",
     "description": "A user account was created on a Windows server or domain controller (Security event 4720). "
                    "Needs event 4720 in the server's event policy (the domain controller preset has it).",
     "metric": "host_windows_event", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 900,
     "event_match": {"channel": "Security", "event_ids": [4720]}},
    # File integrity changes (file_change_alerts, migrate-234). They fire only on
    # folders the server's file integrity policy watches.
    {"key": "file_program_added", "family": "server", "name": "Program added or changed in a watched folder",
     "description": "A program or script (exe, dll, sys, msi, PowerShell, batch, VBScript…) was added, replaced "
                    "or renamed in a folder the server's file integrity policy watches. Programs with a valid "
                    "signature from Microsoft are left out. Windows agents 1.19.0 and later.",
     "metric": "host_file_change", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 900,
     "file_match": {"actions": ["created", "modified", "renamed"],
                    "extensions": ["bat", "cmd", "com", "dll", "exe", "hta", "msi", "ps1", "psm1", "scr", "sys",
                                   "vbs"],
                    "trusted_publishers": ["Microsoft Corporation", "Microsoft Windows"]}},
    {"key": "file_web_script_added", "family": "server", "name": "Web page or script added or changed",
     "description": "A server-side web page or handler (aspx, ashx, asmx, asp, cshtml, php, jsp…) was added, "
                    "replaced or renamed in a folder the file integrity policy watches: on a web server this is "
                    "how a web shell arrives. Expect it during deployments (use a maintenance window).",
     "metric": "host_file_change", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "critical", "priority": "P2",
     "recovery_alert": False, "cooldown": 900,
     "file_match": {"actions": ["created", "modified", "renamed"],
                    "extensions": ["asa", "asax", "ascx", "ashx", "asmx", "asp", "aspx", "cer", "cshtml", "jsp",
                                   "php", "shtml", "soap", "svc", "vbhtml"]}},
    {"key": "file_web_config_changed", "family": "server", "name": "Web server configuration changed",
     "description": "A web.config or IIS applicationHost.config file was added, changed, renamed, deleted or had "
                    "its permissions changed in a folder the file integrity policy watches (application pools, "
                    "sites, handlers and authentication live there).",
     "metric": "host_file_change", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 900,
     "file_match": {"actions": ["created", "modified", "renamed", "deleted", "permissions_changed"],
                    "names": ["web.config", "applicationHost.config", "administration.config",
                              "redirection.config"]}},
    {"key": "file_permissions_changed", "family": "server", "name": "File permissions changed in a watched folder",
     "description": "The owner or access list of a file or folder changed in a folder the file integrity policy "
                    "watches.",
     "metric": "host_file_change", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 3600,
     "file_match": {"actions": ["permissions_changed"]}},
    # Process execution record (process_exec_alerts, migrate-237). They fire only
    # on servers whose agent policy turns the execution record on.
    {"key": "exec_iis_worker_child", "family": "server", "name": "Program started by the IIS worker process",
     "description": "The IIS worker process (w3wp.exe) started another program. A web application rarely "
                    "needs to; a web shell runs its commands this way. Needs the process execution record "
                    "turned on in the server's agent policy (Windows agents 1.17.0 and later).",
     "metric": "host_process_exec", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "critical", "priority": "P2",
     "recovery_alert": False, "cooldown": 900,
     "exec_match": {"parent_names": ["w3wp.exe"]}},
    {"key": "exec_temp_or_web_folder", "family": "server", "name": "Program started from a temporary or web folder",
     "description": "A program ran from a temporary folder, the web root (inetpub) or ProgramData, where "
                    "downloaded tools and dropped payloads usually start. Programs with a valid embedded "
                    "signature from Microsoft are left out once the agent reports the signer. Needs the process "
                    "execution record turned on in the server's agent policy.",
     "metric": "host_process_exec", "operator": ">=", "threshold": 1, "trigger_on": "any",
     "min_duration": 0, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": False, "cooldown": 900,
     "exec_match": {"path_contains": ["\\temp\\", "\\inetpub\\", "\\appdata\\local\\temp\\",
                                      "\\programdata\\"],
                    "trusted_publishers": ["Microsoft Corporation", "Microsoft Windows"]}},
    # Combined rules (multi-condition rules phase 3): one alert naming both readings.
    {"key": "server_under_pressure", "family": "server", "name": "Server under pressure",
     "description": "CPU and memory both above 90% for 5 minutes on a server: one alert naming both readings.",
     "metric": "host_cpu_pct", "operator": ">", "threshold": 90, "trigger_on": "any",
     "min_duration": 300, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0, "subject_type": "server",
     "condition_tree": {"logic": "AND", "items": [
         {"metric": "host_cpu_pct", "operator": ">", "threshold": 90},
         {"metric": "host_memory_pct", "operator": ">", "threshold": 90}]}},
    {"key": "device_overloaded", "family": "device", "name": "Device overloaded",
     "description": "A device's CPU and memory both above 85% for 10 minutes: one alert naming both readings.",
     "metric": "combined", "operator": ">", "threshold": 0, "trigger_on": "any",
     "min_duration": 600, "clear_duration": None, "severity": "warning", "priority": "P3",
     "recovery_alert": True, "cooldown": 0, "subject_type": "device",
     "condition_tree": {"logic": "AND", "items": [
         {"metric": "cpu", "operator": ">", "threshold": 85},
         {"metric": "memory", "operator": ">", "threshold": 85}]}},
]

_LEVELLED_METRICS = frozenset({"service_tls_days", "cpu", "memory"})

_SCOPE_COLUMNS = ("device_id", "group_id", "device_type", "location", "scope_tag", "server_id",
                  "service_check_id", "service_check_group_id", "profile_id", "if_role", "target")

_RULES_SQL = """
    SELECT id::text, name, enabled, metric, operator, threshold, trigger_on, trap_oid, severity,
           pack_key, pack_accepted, device_id, group_id, device_type, location, scope_tag,
           server_id, service_check_id, service_check_group_id, profile_id, if_role, target,
           event_match, file_match, exec_match
      FROM alert_rules
"""


def find(key: str) -> Optional[dict]:
    return next((it for it in CATALOGUE if it["key"] == key), None)


def _unscoped(rule: dict) -> bool:
    return all(rule.get(c) in (None, "") for c in _SCOPE_COLUMNS)


def _norm_op(op: Optional[str]) -> str:
    return {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "==", "neq": "!="}.get(op or "", op or "")


def covers(rule: dict, item: dict) -> bool:
    """Does an existing enabled, unscoped rule already watch this recommendation's
    condition? Thresholds do not have to match: the operator chose theirs."""
    if item.get("condition_tree"):
        return False        # a combined recommendation is only ever accepted, never covered
    if not rule.get("enabled") or not _unscoped(rule) or rule.get("metric") != item["metric"]:
        return False
    if item["metric"] in ("service_status", "ping_status"):
        trig = rule.get("trigger_on") or "any"
        return trig == item["trigger_on"] or (trig == "any" and item["trigger_on"] == "down")
    if item["metric"] == "trap":
        return (rule.get("trap_oid") or "") in ("", item.get("trap_oid"))
    if item["metric"] == "host_windows_event":
        # Covered by a rule on the same channel that matches every recommended ID
        # and narrows nothing further (no provider or field).
        from app.services import windows_event_alerts as wea
        have, want = wea.parse(rule.get("event_match")), item["event_match"]
        return bool(have and not have.get("provider") and not have.get("field")
                    and have["channel"].casefold() == want["channel"].casefold()
                    and set(want["event_ids"]) <= set(have["event_ids"]))
    if item["metric"] == "host_file_change":
        # Covered by a rule that matches at least the same changes: every
        # recommended kind of change, no folder, no narrower extension or name
        # list, and no publisher trusted that the recommendation does not trust.
        from app.services import file_change_alerts as fca
        have, want = fca.parse(rule.get("file_match")), item["file_match"]
        if not have or have.get("folder") or not set(want["actions"]) <= set(have["actions"]):
            return False
        for key in ("extensions", "names"):
            mine = {v.casefold() for v in have.get(key) or []}
            if mine and not (want.get(key) and {v.casefold() for v in want[key]} <= mine):
                return False
        trusts = {v.casefold() for v in have.get("trusted_publishers") or []}
        return trusts <= {v.casefold() for v in want.get("trusted_publishers") or []}
    if item["metric"] == "host_process_exec":
        # Covered by a rule that matches at least the same starts: each list it
        # names takes in the recommendation's whole list (a narrower rule names
        # a list the recommendation leaves open), no "unsigned only" the
        # recommendation lacks, and no publisher trusted that it does not trust.
        from app.services import process_exec_alerts as pea
        have, want = pea.parse(rule.get("exec_match")), item["exec_match"]
        if not have or (have.get("unsigned_only") and not want.get("unsigned_only")):
            return False
        for key in ("image_names", "parent_names", "path_contains"):
            mine = {v.casefold() for v in have.get(key) or []}
            if mine and not (want.get(key) and {v.casefold() for v in want[key]} <= mine):
                return False
        trusts = {v.casefold() for v in have.get("trusted_publishers") or []}
        return trusts <= {v.casefold() for v in want.get("trusted_publishers") or []}
    if item["metric"] in _LEVELLED_METRICS and rule.get("severity") != item["severity"]:
        # Warning and critical recommendations on one metric are separate rules.
        return False
    return _norm_op(rule.get("operator")) == _norm_op(item["operator"])


def _degraded_covered(rules: list[dict]) -> Optional[dict]:
    """Device degraded is also covered by an unscoped latency or loss rule on Degraded."""
    for r in rules:
        if (r.get("enabled") and _unscoped(r) and r.get("metric") in ("rtt", "packet_loss")
                and (r.get("trigger_on") or "any") in ("degraded", "any")):
            return r
    return None


async def state(db: AsyncSession) -> list[dict]:
    rows = [dict(r) for r in (await db.execute(text(_RULES_SQL))).mappings().all()]
    by_pack = {r["pack_key"]: r for r in rows if r.get("pack_key", "") and str(r["pack_key"]).startswith(PACK_PREFIX)}
    out = []
    for it in CATALOGUE:
        entry = {**it, "status": "available", "rule": None, "covered_by": None}
        accepted = by_pack.get(PACK_PREFIX + it["key"])
        if accepted:
            entry["status"] = "accepted"
            entry["rule"] = {"id": accepted["id"], "name": accepted["name"], "enabled": bool(accepted["enabled"])}
        else:
            cover = next((r for r in rows if covers(r, it)), None)
            if cover is None and it["key"] == "device_degraded":
                cover = _degraded_covered(rows)
            if cover is not None:
                entry["status"] = "covered"
                entry["covered_by"] = {"id": cover["id"], "name": cover["name"]}
        out.append(entry)
    return out


def accepted_record(item: dict) -> str:
    keep = ("metric", "operator", "threshold", "trigger_on", "trap_oid", "min_duration",
            "clear_duration", "severity", "priority", "recovery_alert", "cooldown", "condition_tree",
            "subject_type", "event_match", "file_match", "exec_match")
    return json.dumps({k: item.get(k) for k in keep})
