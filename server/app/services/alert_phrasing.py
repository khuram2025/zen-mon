"""Human phrasing for alert notifications.

Every alert path — device status, SNMP metrics, service checks, host agents,
APM, UDT — sends mail and SMS through here so an operator reads the same
English regardless of which evaluator fired.

The rule that shapes this module: a notification is read by a person, often on
a phone, often at 3am. ``if_util_pct > 80.0`` is the rule's storage format, not
a sentence. What belongs in a message is "Interface utilisation is above 80%",
and on the way back down, how long it stayed that way.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Optional

# ── Metric catalogue ─────────────────────────────────────────────────────────
#
# ``noun``  — subject of the sentence, sentence-cased ("Interface utilisation").
# ``unit``  — appended to threshold and reading values.
# ``scale`` — divide raw values by this before formatting (bps -> Mbps).
# ``state`` — a metric that is a condition, not a quantity: phrased directly
#             instead of "<noun> is above <threshold>".

_PERCENT = {"unit": "%", "decimals": 0}

METRICS: dict[str, dict] = {
    # Reachability / ICMP
    "ping_status": {"noun": "ICMP reachability", "healthy": 1.0, "subject": "the device",
                    # A recovery from degraded says "Degraded for" (phrasing_variables).
                    "lasted": "Down for", "lasted_degraded": "Degraded for",
                    "narrative": {"down": "is down: it does not answer ping",
                                  "up": "is reachable again: it answers ping"},
                    "state": {"down": "stops responding to ping",
                              "up": "responds to ping again"},
                    "state_label": {"down": "Device unreachable (no ICMP response)",
                                    "up": "Device reachable"}},
    "rtt": {"noun": "Round-trip time", "unit": " ms", "decimals": 1},
    "packet_loss": {"noun": "Packet loss", **_PERCENT},
    "jitter": {"noun": "Jitter", "unit": " ms", "decimals": 1},

    # Device health (SNMP)
    "cpu": {"noun": "Device CPU", **_PERCENT},
    "memory": {"noun": "Device memory", **_PERCENT},
    "temperature": {"noun": "Device temperature", "unit": "°C", "decimals": 0},
    "fan_state": {"noun": "Fan state", "subject": "the device",
                  "narrative": {"down": "is reporting a failed fan", "up": "is reporting all fans healthy"},
                  "state": {"down": "reports a failed fan",
                            "up": "reports every fan healthy"},
                  "state_label": {"down": "Fan failure reported", "up": "All fans healthy"}},
    "psu_state": {"noun": "Power supply state", "subject": "the device",
                  "narrative": {"down": "is reporting a failed power supply", "up": "is reporting all power supplies healthy"},
                  "state": {"down": "reports a failed power supply",
                            "up": "reports every power supply healthy"},
                  "state_label": {"down": "Power supply failure reported",
                                  "up": "All power supplies healthy"}},
    # A reboot is an event (the uptime counter went back to zero), not a level:
    # the stored rule is a 0/1 flag, so no comparison of it means anything.
    "uptime_reset": {"noun": "Device reboot", "subject": "the device", "event": True,
                     "narrative": {"down": "rebooted",
                                   "up": "has stayed up with no further reboots"},
                     "state": {"down": "reports a reboot", "up": "stays up"},
                     "state_label": {"down": "Device reboot detected",
                                     "up": "No reboot detected"}},
    "session_count": {"noun": "Session count", "unit": " sessions", "decimals": 0},

    # Interfaces
    "if_util_pct": {"noun": "Interface utilisation", **_PERCENT},
    "if_in_bps": {"noun": "Inbound traffic", "unit": " Mbps", "scale": 1e6, "decimals": 1},
    "if_out_bps": {"noun": "Outbound traffic", "unit": " Mbps", "scale": 1e6, "decimals": 1},
    "if_errors": {"noun": "Interface errors", "unit": " errors", "decimals": 0},
    "if_discards": {"noun": "Interface discards", "unit": " discards", "decimals": 0},
    # Interface quality (alerting plan G-12; network_alert_service writes the
    # flapping and speed-change sentences itself).
    "if_error_rate_pct": {"noun": "Interface error rate", "unit": "% of packets", "decimals": 1},
    "if_discard_rate_pct": {"noun": "Interface discard rate", "unit": "% of packets", "decimals": 1},
    "if_flaps": {"noun": "Interface state changes", "unit": " changes", "decimals": 0},
    "if_speed_changed": {"noun": "Interface speed change", "subject": "the interface", "event": True,
                         "narrative": {"down": "changed its link speed",
                                       "up": "has kept its link speed"},
                         "state": {"down": "changes its link speed", "up": "keeps its link speed"},
                         "state_label": {"down": "Interface speed changed",
                                         "up": "No interface speed change"}},
    "if_oper_status": {"noun": "Interface state", "healthy": 1.0, "subject": "the interface",
                       "lasted": "Down for",
                       "narrative": {"down": "is down (link not operational)", "up": "is up again"},
                       "state": {"down": "goes operationally down",
                                 "up": "comes back up"},
                       "state_label": {"down": "Interface operationally down",
                                       "up": "Interface up"}},

    # Connectivity services
    "vpn_tunnel_state": {"noun": "VPN tunnel state", "subject": "the device",
                         "narrative": {"down": "has dropped a VPN tunnel", "up": "has restored its VPN tunnels"},
                         "state": {"down": "drops a VPN tunnel",
                                   "up": "restores its VPN tunnels"},
                         "state_label": {"down": "VPN tunnel down", "up": "VPN tunnels up"}},
    "ha_state": {"noun": "HA state", "subject": "the device",
                 "narrative": {"down": "has left its expected HA role", "up": "has returned to its expected HA role"},
                 "state": {"down": "leaves its expected HA role",
                           "up": "returns to its expected HA role"},
                 "state_label": {"down": "HA role changed unexpectedly",
                                 "up": "HA role restored"}},
    "bgp_neighbor_down": {"noun": "BGP neighbour state", "subject": "the device",
                          "narrative": {"down": "has lost a BGP neighbour", "up": "has re-established its BGP neighbours"},
                          "state": {"down": "loses a BGP neighbour",
                                    "up": "re-establishes its BGP neighbours"},
                          "state_label": {"down": "BGP neighbour down",
                                          "up": "BGP neighbours established"}},

    # Service checks and traps
    "service_status": {"noun": "Service check", "healthy": 1.0, "subject": "the service",
                       "lasted": "Failing for",
                       "narrative": {"down": "failed its availability check", "up": "passed its availability check again"},
                       "state": {"down": "fails its check",
                                 "up": "passes its check again"},
                       "state_label": {"down": "Service check failing",
                                       "up": "Service check passing"}},
    # `event`: fires on arrival, not on a threshold. A trap rule matches an OID
    # and stores a placeholder `== 0` because the wizard needs *something* in
    # the operator/threshold columns — probing that placeholder concluded the
    # rule watched the healthy state, so every trap alert announced itself as
    # "has cleared the trap condition", the opposite of what happened.
    "trap": {"noun": "SNMP trap", "subject": "the device", "event": True,
             "narrative": {"down": "has sent a matching SNMP trap", "up": "has cleared the trap condition"},
             "state": {"down": "sends a matching SNMP trap",
                       "up": "clears the trap condition"},
             "state_label": {"down": "Matching SNMP trap received",
                             "up": "Trap condition cleared"}},

    # Server agent (host) metrics
    "host_cpu_pct": {"noun": "Host CPU", **_PERCENT},
    "host_memory_pct": {"noun": "Host memory", **_PERCENT},
    "host_filesystem_pct": {"noun": "Filesystem usage", **_PERCENT},
    "host_disk_util_pct": {"noun": "Disk utilisation", **_PERCENT},
    # Server depth metrics (alerting plan G-9; host_depth_metrics.py).
    "host_swap_pct": {"noun": "Swap usage", **_PERCENT},
    "host_disk_latency_ms": {"noun": "Disk latency", "unit": " ms", "decimals": 1},
    "host_nic_errors": {"noun": "Network interface errors", "unit": " errors/s", "decimals": 1},
    "host_clock_skew_s": {"noun": "Clock offset", "unit": " s", "decimals": 0},
    "host_fs_days_left": {"noun": "Time until the filesystem is full", "unit": " days", "decimals": 1},
    "host_auto_service_stopped": {"noun": "Automatic service", "subject": "the host",
                                  "narrative": {"down": "reported that an automatic service has stopped unexpectedly",
                                                "up": "reported that the automatic service is running again"},
                                  "state": {"down": "stops an automatic service unexpectedly",
                                            "up": "runs the automatic service again"},
                                  "state_label": {"down": "Automatic service stopped",
                                                  "up": "Automatic service running"}},
    "host_service_down": {"noun": "Monitored service", "subject": "the host",
                          "narrative": {"down": "reported that a monitored service is stopped",
                                        "up": "reported that the monitored service is running again"},
                          "state": {"down": "stops a monitored service",
                                    "up": "restarts the monitored service"},
                          "state_label": {"down": "Monitored service stopped",
                                          "up": "Monitored service running"}},
    "host_process_down": {"noun": "Monitored process", "subject": "the host",
                          "narrative": {"down": "reported that a monitored process is stopped",
                                        "up": "reported that the monitored process is running again"},
                          "state": {"down": "loses a monitored process",
                                    "up": "restarts the monitored process"},
                          "state_label": {"down": "Monitored process not running",
                                          "up": "Monitored process running"}},
    # Server availability (server_availability.py). host_unreachable phrases a
    # Device Down rule's server incident: it is not a stored metric. Since
    # heartbeat silence alone no longer opens one, it only words the recovery
    # of an incident an earlier version opened.
    "host_unreachable": {"noun": "Server availability", "healthy": 1.0, "subject": "the server",
                         "lasted": "Not reporting for",
                         "narrative": {"down": "has stopped reporting: its agent is silent and no ping "
                                               "check can confirm whether it is up",
                                       "up": "is reporting again"},
                         "state": {"down": "stops reporting and cannot be reached",
                                   "up": "reports again"},
                         "state_label": {"down": "Server down (agent silent, reachability unknown)",
                                         "up": "Server reachable"}},
    "host_agent_offline": {"noun": "Server agent", "subject": "the server",
                           "lasted": "Agent silent for",
                           # Agent silence says nothing about reachability:
                           # the evaluator's detail says whether ping answers
                           # or reachability is unknown.
                           "narrative": {"down": "has stopped reporting: its monitoring agent is silent",
                                         "up": "has its monitoring agent reporting again"},
                           "state": {"down": "stops sending agent heartbeats",
                                     "up": "has its agent reporting again"},
                           "state_label": {"down": "Agent offline (heartbeat silent)",
                                           "up": "Agent reporting"}},

    "host_restart": {"noun": "Server restart", "subject": "the server", "event": True,
                     "narrative": {"down": "restarted", "up": "has had no further restarts"},
                     "state": {"down": "reports a boot or restart event", "up": "has no recent restart event"},
                     "state_label": {"down": "Server restarted", "up": "No further restarts"}},
    # Collected Windows events (windows_event_alerts): fires on a matching
    # event, stored as ">= 1"; an event never recovers, its row expires.
    "host_windows_event": {"noun": "Windows event", "subject": "the server", "event": True,
                           "narrative": {"down": "logged a matching Windows event",
                                         "up": "has logged no further matching events"},
                           "state": {"down": "logs a matching Windows event",
                                     "up": "logs no further matching events"},
                           "state_label": {"down": "Matching Windows event logged",
                                           "up": "No further matching events"}},
    # File integrity changes (file_change_alerts): fires on a matching change,
    # stored as ">= 1"; a change never recovers, its row expires.
    "host_file_change": {"noun": "File change", "subject": "the server", "event": True,
                         "narrative": {"down": "reported a matching file change",
                                       "up": "has reported no further matching file changes"},
                         "state": {"down": "reports a matching file change",
                                   "up": "reports no further matching file changes"},
                         "state_label": {"down": "Matching file change",
                                         "up": "No further matching file changes"}},
    # Process execution record (process_exec_alerts): fires on a matching
    # process start, stored as ">= 1"; a start never recovers, its row expires.
    "host_process_exec": {"noun": "Process started", "subject": "the server", "event": True,
                          "narrative": {"down": "reported a matching process start",
                                        "up": "has reported no further matching process starts"},
                          "state": {"down": "reports a matching process start",
                                    "up": "reports no further matching process starts"},
                          "state_label": {"down": "Matching process started",
                                          "up": "No further matching process starts"}},
    "host_shutdown": {"noun": "Server shutdown", "subject": "the server", "event": True,
                      "narrative": {"down": "reported a shutdown", "up": "has had no further shutdowns"},
                      "state": {"down": "reports a shutdown or power transition request", "up": "has no recent shutdown event"},
                      "state_label": {"down": "Server shutdown reported", "up": "No further shutdowns"}},

    # Application monitoring
    "apm_latency_p50": {"noun": "Median (p50) latency", "unit": " ms", "decimals": 0},
    "apm_latency_p95": {"noun": "p95 latency", "unit": " ms", "decimals": 0},
    "apm_latency_p99": {"noun": "p99 latency", "unit": " ms", "decimals": 0},
    "apm_error_rate": {"noun": "Error rate", "unit": "%", "scale": 0.01, "decimals": 2},
    "apm_throughput": {"noun": "Throughput", "unit": " req/s", "decimals": 1},
    "apm_apdex": {"noun": "Apdex score", "unit": "", "decimals": 2},
    "apm_rum_lcp_p75": {"noun": "Field LCP p75", "unit": " ms", "decimals": 0},
    "apm_rum_inp_p75": {"noun": "Field INP p75", "unit": " ms", "decimals": 0},
    "apm_rum_cls_p75": {"noun": "Field CLS p75", "unit": "", "decimals": 3},
    "apm_rum_error_session_rate": {"noun": "Error-affected sessions", "unit": "%", "scale": 0.01, "decimals": 2},
    "apm_rum_resource_failure_rate": {"noun": "Failed browser resources", "unit": "%", "scale": 0.01, "decimals": 2},
    "apm_rum_new_error_groups": {"noun": "New browser error groups", "unit": "", "decimals": 0},
    "apm_slo_burn": {"noun": "SLO burn rate", "unit": "x", "decimals": 1},
    "apm_synthetic_down": {"noun": "Synthetic journey", "subject": "the service",
                           "narrative": {"down": "failed its synthetic check", "up": "passed its synthetic check again"},
                           "state": {"down": "fails its synthetic journey",
                                     "up": "passes its synthetic journey again"},
                           "state_label": {"down": "Synthetic journey failing",
                                           "up": "Synthetic journey passing"}},
    "apm_anomaly": {"noun": "Traffic anomaly", "subject": "the service",
                    "narrative": {"down": "is deviating from its learned baseline", "up": "is back within its learned baseline"},
                    "state": {"down": "deviates from its learned baseline",
                              "up": "returns to its learned baseline"},
                    "state_label": {"down": "Deviating from learned baseline",
                                    "up": "Back within learned baseline"}},

    # User device tracker
    "udt_new_endpoint": {"noun": "New endpoint",
                         "narrative": {"down": "has seen a previously unknown endpoint", "up": "has stopped seeing new endpoints"},
                         "subject": "the tracker",
                         "state_label": {"down": "Previously unseen endpoint detected", "up": "No new endpoints"},
                         "state": {"down": "sees an endpoint it has never seen before",
                                   "up": "stops seeing new endpoints"}},
    "udt_rogue_endpoint": {"noun": "Rogue endpoint",
                           "narrative": {"down": "has seen an unauthorised endpoint", "up": "no longer sees the unauthorised endpoint"},
                         "subject": "the tracker",
                         "state_label": {"down": "Unauthorised endpoint detected", "up": "No unauthorised endpoints"},
                           "state": {"down": "sees an unauthorised endpoint",
                                     "up": "no longer sees the unauthorised endpoint"}},
    "udt_watch_endpoint": {"noun": "Watched endpoint",
                           "narrative": {"down": "has seen a watch-listed endpoint", "up": "no longer sees the watch-listed endpoint"},
                         "subject": "the tracker",
                         "state_label": {"down": "Watch-listed endpoint seen", "up": "Watch-listed endpoint gone"},
                           "state": {"down": "sees a watch-listed endpoint",
                                     "up": "no longer sees the watch-listed endpoint"}},
    "udt_endpoint_moved": {"noun": "Endpoint move",
                           "narrative": {"down": "has moved an endpoint to a different port", "up": "has settled the endpoint"},
                         "subject": "the tracker",
                         "state_label": {"down": "Endpoint moved to another port", "up": "Endpoint settled"},
                           "state": {"down": "moves an endpoint to a different port",
                                     "up": "settles the endpoint back"}},
    "udt_port_capacity_pct": {"noun": "Switch port capacity", **_PERCENT},

    # NetPath (WAN/Internet path)
    "netpath_rtt": {"noun": "Path latency", "unit": "ms", "decimals": 0, "subject": "the path"},
    "netpath_loss": {"noun": "Path packet loss", **_PERCENT, "subject": "the path"},
    "netpath_hop_count": {"noun": "Path hop count", "unit": " hops", "decimals": 0, "subject": "the path"},
    "netpath_path_change": {"noun": "Network path change", "subject": "the path",
                            "narrative": {"down": "changed the route it takes to the target",
                                          "up": "returned to a stable route"},
                            "state": {"down": "takes a different route to the target",
                                      "up": "is back on a stable route"},
                            "state_label": {"down": "Route changed", "up": "Route stable"}},
    "netpath_unreachable": {"noun": "Path unreachable", "subject": "the path",
                            "narrative": {"down": "can no longer reach the target",
                                          "up": "can reach the target again"},
                            "state": {"down": "cannot reach the target",
                                      "up": "can reach the target again"},
                            "state_label": {"down": "Target unreachable", "up": "Target reachable"}},

    # ZenPlus appliance health (appliance_alert_service, migrate-198)
    "appliance_disk_pct": {"noun": "Appliance data disk", **_PERCENT, "subject": "the appliance"},
    "appliance_db_down": {"noun": "Appliance database", "subject": "the appliance",
                          "narrative": {"down": "has a database that is not answering",
                                        "up": "has its databases answering again"},
                          "state": {"down": "has a database that stops answering",
                                    "up": "has its databases answering again"},
                          "state_label": {"down": "Database not answering", "up": "Databases answering"}},
    "appliance_backup_failed": {"noun": "Appliance backup", "subject": "the appliance",
                                "narrative": {"down": "has a failed or overdue scheduled backup",
                                              "up": "is completing its scheduled backups again"},
                                "state": {"down": "misses or fails a scheduled backup",
                                          "up": "completes its scheduled backups again"},
                                "state_label": {"down": "Scheduled backup failed or overdue",
                                                "up": "Scheduled backups completing"}},
    "appliance_update_failed": {"noun": "Appliance update", "subject": "the appliance",
                                "narrative": {"down": "failed its last update attempt",
                                              "up": "completed an update"},
                                "state": {"down": "fails an update attempt", "up": "completes an update"},
                                "state_label": {"down": "Last update failed", "up": "Last update succeeded"}},
    "appliance_license_days": {"noun": "Licence validity", "unit": " days", "decimals": 0,
                               "subject": "the appliance"},
    "appliance_time_unsynced": {"noun": "Appliance clock", "subject": "the appliance",
                                "narrative": {"down": "has a clock that is not synchronised",
                                              "up": "has its clock synchronised again"},
                                "state": {"down": "loses clock synchronisation",
                                          "up": "has its clock synchronised again"},
                                "state_label": {"down": "Clock not synchronised", "up": "Clock synchronised"}},
    "appliance_delivery_failures": {"noun": "Failed deliveries in the last hour", "unit": "",
                                    "decimals": 0, "subject": "the channel"},
    "appliance_sensor_offline": {"noun": "Remote sensor", "subject": "the sensor",
                                 "narrative": {"down": "is offline", "up": "is online again"},
                                 "state": {"down": "goes offline", "up": "comes back online"},
                                 "state_label": {"down": "Remote sensor offline", "up": "Remote sensor online"}},
    # Security and operations events (appliance_alert_service, migrate-206)
    "appliance_login_failures": {"noun": "Failed sign-ins in the last 15 minutes", "unit": "",
                                 "decimals": 0, "subject": "the account"},
    "appliance_admin_changes": {"noun": "Administrative changes in the last 15 minutes", "unit": "",
                                "decimals": 0, "subject": "the appliance"},
    "appliance_report_failed": {"noun": "Scheduled report", "subject": "the report schedule",
                                "narrative": {"down": "has a run that failed or was only partly delivered",
                                              "up": "was delivered again"},
                                "state": {"down": "fails or is only partly delivered",
                                          "up": "is delivered again"},
                                "state_label": {"down": "Report run failed or partial",
                                                "up": "Report delivered"}},
}

# Rules are stored with either spelling depending on which screen created them
# — the wizard writes ">", the link-utilization quick-rule writes "gt" — so
# everything here normalises first. Missing this silently described every
# `eq`/`lt` rule as "is above".
_OP_ALIASES = {
    "gt": ">", "gte": ">=", "ge": ">=", "lt": "<", "lte": "<=", "le": "<=",
    "eq": "==", "neq": "!=", "ne": "!=",
}


def normalize_operator(operator: Optional[str]) -> str:
    op = (operator or "").strip()
    return _OP_ALIASES.get(op.lower(), op or ">")


# Present / past phrasing per comparison operator. Present tense describes the
# rule ("is above 80%"); past tense narrates what happened ("rose above 80%").
_OPERATORS: dict[str, dict[str, str]] = {
    ">":  {"present": "is above",        "past": "rose above",       "cleared": "is back below"},
    ">=": {"present": "is at or above",  "past": "reached",          "cleared": "is back below"},
    "<":  {"present": "is below",        "past": "fell below",       "cleared": "is back above"},
    "<=": {"present": "is at or below",  "past": "fell to",          "cleared": "is back above"},
    "==": {"present": "is",              "past": "reached",          "cleared": "is no longer"},
    "!=": {"present": "is other than",   "past": "moved away from",  "cleared": "is back to"},
}


# ── Monitoring-template metrics ──────────────────────────────────────────────
#
# A template rule's metric is `tpl_<key>`; its name and unit live in the
# template (device_profiles.oid_groups: groups[].metrics[] {key, name, unit}).
# The evaluators register the templates they load each pass, so a message
# reads "UPS load on UPS ups-01 rose to 88.5% (limit 80%)", never "Ups load
# pct ... rose to 88.5 (limit 80)".

_TEMPLATE_METRICS: dict[str, dict] = {}


def register_template_metrics(oid_groups) -> None:
    """Remember display name and unit of every metric in a template's groups."""
    groups = oid_groups
    if isinstance(groups, str):
        try:
            import json as _json
            groups = _json.loads(groups)
        except ValueError:
            return
    for g in groups or []:
        if not isinstance(g, dict):
            continue
        for m in g.get("metrics") or []:
            if not isinstance(m, dict) or not m.get("key"):
                continue
            name = str(m.get("name") or "").strip()
            unit = str(m.get("unit") or "").strip()
            entry = {}
            if name:
                entry["noun"] = name[:1].upper() + name[1:]
            if unit:
                entry["unit"] = unit
            if entry:
                _TEMPLATE_METRICS[f"tpl_{m['key']}"] = entry


def _template_info(key: str) -> dict:
    meta = _TEMPLATE_METRICS.get(key)
    if not meta:
        return {}
    unit = meta.get("unit", "")
    info: dict = {}
    if meta.get("noun"):
        info["noun"] = meta["noun"]
    if unit == "%":
        info.update(_PERCENT)
    elif unit:
        info.update({"unit": unit if unit.startswith("°") else f" {unit}", "decimals": 1})
    return info


def _info(metric: Optional[str]) -> dict:
    """The catalogue entry for a metric (template metrics from their template)."""
    key = (metric or "").strip()
    info = METRICS.get(key)
    if info is not None:
        return info
    if key.startswith("tpl_"):
        return _template_info(key)
    return {}


def metric_noun(metric: Optional[str]) -> str:
    """Sentence-cased subject for a metric key, or the key itself if unknown."""
    info = _info(metric)
    if info.get("noun"):
        return info["noun"]
    key = (metric or "").strip()
    if key.startswith("tpl_"):
        # A template metric no evaluator registered: `tpl_ups_load_pct` -> "Ups load pct".
        return key[4:].replace("_", " ").strip().capitalize() or "Template metric"
    return key.replace("_", " ").strip().capitalize() or "Metric"


def _display(metric: Optional[str], num: float, *, extra: int = 0,
             strip: bool = True) -> tuple[str, str]:
    """(number text, unit) for a numeric value in the metric's display units.

    ``extra`` adds decimals to the catalogue precision; ``strip`` drops
    trailing zeros ("80%" rather than "80.0%").
    """
    info = _info(metric)
    unit = info.get("unit", "")
    num /= float(info.get("scale") or 1.0)
    decimals = int(info.get("decimals", 1))
    # A link rule written in bits reads as "1.5 Gbps", never "1500 Mbps".
    if unit == " Mbps" and abs(num) >= 1000:
        num /= 1000.0
        unit, decimals = " Gbps", 2
    text_ = f"{num:.{decimals + max(0, extra)}f}"
    # Drop a trailing ".0" — "80%" reads better than "80.0%".
    if strip and "." in text_:
        text_ = text_.rstrip("0").rstrip(".")
    return text_, unit


def format_value(metric: Optional[str], value) -> str:
    """Render a reading or threshold with its unit — 80 -> "80%", 200 -> "200 ms"."""
    if value in (None, ""):
        return ""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    text_, unit = _display(metric, num)
    return f"{text_}{unit}"


# ── Readings next to their threshold ─────────────────────────────────────────
#
# One rule for every message (audit T-11): a whole-percent reading shows no
# decimals when it is at least one point from its limit ("95%") and one
# decimal within a point of it ("90.4%", never "90%" next to "limit 90%"). A
# threshold prints exactly, without a trailing ".0" ("limit 90%", "limit
# 90.5%"). Nothing ever shows more than one extra decimal ("95.001%" read like
# a measuring error, not a reading).

READING_MAX_EXTRA_DECIMALS = 1
THRESHOLD_MAX_EXTRA_DECIMALS = 2
NEAR_THRESHOLD_POINTS = 1.0
UNAVAILABLE = "unavailable"


def _finite(value) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num and num not in (float("inf"), float("-inf")) else None


def _whole_percent(metric: Optional[str]) -> bool:
    info = _info(metric)
    return info.get("unit") == "%" and int(info.get("decimals", 1)) == 0


def _exact_extra(metric: Optional[str], num: float, cap: int) -> int:
    """Fewest extra decimals (up to ``cap``) that print ``num`` exactly."""
    exact = float(_display(metric, num, extra=cap + 6, strip=False)[0])
    for extra in range(cap + 1):
        shown = float(_display(metric, num, extra=extra, strip=False)[0])
        if abs(shown - exact) <= 1e-9 * max(1.0, abs(exact)):
            return extra
    return cap


def reading_precision(metric: Optional[str], value, operator: Optional[str] = None,
                      threshold=None) -> int:
    """Extra decimals (0 or 1) a reading is shown with.

    Whole-percent metrics: 1 within ``NEAR_THRESHOLD_POINTS`` of a threshold
    it differs from, else 0 (91.5% against 90% is "91.5%", 95.4% is "95%").
    Other metrics get one extra decimal only while the reading would print
    identical to a threshold it differs from. A non-zero reading with no
    threshold is never shown as zero ("0.4%", not "0%"). ``operator`` is
    accepted for symmetry with the rule columns.
    """
    num = _finite(value)
    thr = _finite(threshold)
    cap = READING_MAX_EXTRA_DECIMALS
    if num is None:
        return 0
    if thr is None:
        for extra in range(cap + 1):
            if num == 0 or float(_display(metric, num, extra=extra, strip=False)[0]) != 0:
                return extra
        return cap
    if num == thr:
        return 0
    if _whole_percent(metric):
        return 1 if abs(num - thr) < NEAR_THRESHOLD_POINTS else 0
    shown_thr = float(_display(metric, thr, extra=_exact_extra(metric, thr, THRESHOLD_MAX_EXTRA_DECIMALS),
                               strip=False)[0])
    for extra in range(cap + 1):
        if float(_display(metric, num, extra=extra, strip=False)[0]) != shown_thr:
            return extra
    return cap


def format_reading(metric: Optional[str], value: float | None, operator: Optional[str],
                   threshold: float | None) -> str:
    """A reading formatted against its rule's threshold (see
    :func:`reading_precision`): 90.3 against 90 -> "90.3%", 97.2 -> "97%",
    None -> "unavailable". Use :func:`format_threshold` for the threshold."""
    num = _finite(value)
    if num is None:
        return UNAVAILABLE
    extra = reading_precision(metric, num, operator, threshold)
    text_, unit = _display(metric, num, extra=extra, strip=extra == 0)
    return f"{text_}{unit}"


def format_threshold(metric: Optional[str], threshold, operator: Optional[str] = None,
                     value=None) -> str:
    """The threshold as every message shows it: exact, no trailing ".0"
    ("90%", "90.5%", "100 ms"). "" for a missing threshold, as format_value
    does. ``operator`` and ``value`` are accepted for older callers."""
    thr = _finite(threshold)
    if thr is None:
        return format_value(metric, threshold)
    extra = _exact_extra(metric, thr, THRESHOLD_MAX_EXTRA_DECIMALS)
    text_, unit = _display(metric, thr, extra=extra, strip=True)
    return f"{text_}{unit}"


# Per-poll counter metrics: a delta between two polls, so the reading names
# the interval it covers and which direction counted it.
COUNTER_METRICS = frozenset({"if_errors", "if_discards"})


def compact_interval(seconds) -> str:
    """"60 s", "5 min", "2 hours 10 minutes" — the span a counter delta covers."""
    secs = _finite(seconds)
    if secs is None or secs <= 0:
        return ""
    if secs < 120:
        return f"{secs:.0f} s"
    minutes = secs / 60.0
    if abs(minutes - round(minutes)) < 1e-6 and minutes < 120:
        return f"{round(minutes)} min"
    return humanize_duration(secs)


def counter_detail(metric: Optional[str], context: Optional[dict]) -> str:
    """"in the last 60 s (150 in, 2 out)" for a per-poll counter delta.

    ``context`` carries ``interval_s`` and the per-direction deltas ``in`` /
    ``out`` (None = not known for that direction). "" without an interval.
    """
    if not context:
        return ""
    span = compact_interval(context.get("interval_s"))
    if not span:
        return ""
    parts = []
    for key, word in (("in", "in"), ("out", "out")):
        if key not in context:
            continue
        num = _finite(context.get(key))
        parts.append(f"{num:.0f} {word}" if num is not None else f"{word} unknown")
    tail = f" ({', '.join(parts)})" if parts else ""
    return f"in the last {span}{tail}"


def reading_text(metric: Optional[str], value, operator: Optional[str] = None,
                 threshold=None, context: Optional[dict] = None) -> str:
    """The reading as a notification states it.

    :func:`format_reading`, plus, for per-poll counters with a value context,
    the interval and direction: "152 errors in the last 60 s (150 in, 2 out)".
    """
    shown = format_reading(metric, value, operator, threshold)
    key = (metric or "").strip()
    if key in COUNTER_METRICS and shown != UNAVAILABLE:
        detail = counter_detail(key, context)
        if detail:
            return f"{shown} {detail}"
    return shown


def headline_metric(metric: Optional[str], value, operator: Optional[str] = None,
                    threshold=None, *, context: Optional[dict] = None,
                    label: Optional[str] = None) -> dict:
    """The ``headline_metric`` block for an alert email.

    Reading and threshold share one precision; a counter's interval and
    direction go in ``detail`` so the large value stays short.
    """
    key = (metric or "").strip()
    out = {
        "label": label or metric_noun(key),
        "value": format_reading(key, value, operator, threshold),
        "secondary_label": "Threshold" if threshold is not None else None,
        "secondary_value": (format_threshold(key, threshold, operator, value)
                            if threshold is not None else None),
    }
    detail = counter_detail(key, context) if key in COUNTER_METRICS else ""
    if detail:
        out["detail"] = detail[0].upper() + detail[1:]
    return out


def _cmp(value: float, operator: str, threshold: float) -> bool:
    ops = {
        ">": value > threshold, ">=": value >= threshold,
        "<": value < threshold, "<=": value <= threshold,
        "==": value == threshold, "!=": value != threshold,
    }
    return ops.get(normalize_operator(operator), False)


def alerts_on_unhealthy(metric: str, operator: str, threshold) -> bool:
    """Does this condition fire on the metric's *bad* state?

    Flag metrics disagree about which number is healthy: ping_status and
    if_oper_status are 1/2-style "up" values, while `*_down` counters are 0 when
    all is well. Rather than special-case each one, test the rule against the
    known-healthy reading — if a healthy device would satisfy the condition, the
    rule is watching for the healthy state (a trigger_on='up' rule).
    """
    info = METRICS[metric]
    if info.get("event"):
        # No condition to probe: the rule fires when the event arrives, so it
        # always describes the side where it happened.
        return True
    try:
        thr = float(threshold)
    except (TypeError, ValueError):
        thr = 0.0
    healthy = float(info.get("healthy", 0.0))
    return not _cmp(healthy, operator or "==", thr)


def _state_phrase(metric: str, operator: str, threshold, *, cleared: bool,
                  narrative: bool = False) -> str:
    """Phrasing for on/off metrics, where a threshold number means nothing.

    Two voices: the rule-description one ("stops responding to ping", which
    completes "this rule fires when the device …") and the narrative one ("is
    not responding to ping", which completes "core-router-01 …").
    """
    info = METRICS[metric]
    states = (info.get("narrative") if narrative else None) or info["state"]
    wants_bad = alerts_on_unhealthy(metric, operator, threshold)
    key = "up" if (wants_bad == cleared) else "down"
    return states[key]


def condition_phrase(metric: Optional[str], operator: Optional[str], threshold,
                     *, tense: str = "present", subject: Optional[str] = None,
                     threshold_text: Optional[str] = None) -> str:
    """One condition as a clause: "Interface utilisation is above 80%".

    ``tense`` is "present" (describing the rule), "past" (it just happened) or
    "cleared" (it just stopped happening). ``subject`` names who the sentence is
    about — a hostname reads better than "the device" — and applies only to
    state metrics; a quantity is always described by its own noun, never by the
    host ("core-router-01 rose above 80%" is not a sentence anyone wants).
    ``threshold_text`` replaces the formatted threshold (see format_threshold).
    """
    key = (metric or "").strip()
    info = METRICS.get(key, {})
    if "state" in info:
        who = subject or info.get("subject") or "the device"
        return f"{who} {_state_phrase(key, operator or '==', threshold, cleared=(tense == 'cleared'), narrative=(tense != 'present'))}"
    noun = metric_noun(key)
    verb = _OPERATORS.get(normalize_operator(operator), _OPERATORS[">"])[
        tense if tense in ("present", "past", "cleared") else "present"
    ]
    value = threshold_text if threshold_text is not None else format_value(key, threshold)
    return " ".join(p for p in (noun, verb, value) if p)


def condition_label(metric: Optional[str], operator: Optional[str], threshold,
                    *, threshold_text: Optional[str] = None) -> str:
    """Compact form for the "Condition" row of the details table."""
    key = (metric or "").strip()
    info = METRICS.get(key, {})
    if "state" in info:
        # Name the state the rule actually watches — a trigger_on='up' rule
        # labelled "Device unreachable" would be exactly backwards.
        side = "down" if alerts_on_unhealthy(key, operator or "==", threshold) else "up"
        labels = info.get("state_label") or {}
        return labels.get(side) or f"{info['noun']}: {info['state'][side]}"
    verb = _OPERATORS.get(normalize_operator(operator), _OPERATORS[">"])["present"]
    # "Interface utilisation above 80%" — the "is" is noise in a table cell.
    verb = verb[3:] if verb.startswith("is ") else verb
    value = threshold_text if threshold_text is not None else format_value(key, threshold)
    return " ".join(p for p in (metric_noun(key), verb, value) if p)


def _same_threshold(a, b) -> bool:
    x, y = _finite(a), _finite(b)
    return x is not None and x == y


def conditions_label(conditions: Optional[Iterable[dict]], logic: str = "AND",
                     *, metric: Optional[str] = None, operator: Optional[str] = None,
                     threshold=None, threshold_text: Optional[str] = None, tree=None) -> str:
    """Label for a rule that may carry several conditions.

    Falls back to the rule's single metric/operator/threshold columns when the
    ``conditions`` array is empty, which is how most rules are still stored.
    ``threshold_text`` is applied to the rule's own metric/threshold only.
    ``tree`` is a combined rule's condition tree (migrate-211), which wins:
    "(Host CPU above 90% and host memory above 90%) or service nginx stopped".
    """
    from app.services import rule_conditions as rc
    parsed = rc.parse(tree)
    if parsed:
        return rc.tree_label(parsed)
    def own(c) -> Optional[str]:
        if (threshold_text is not None and c.get("metric") == metric
                and _same_threshold(c.get("threshold"), threshold)):
            return threshold_text
        return None

    parts = [
        condition_label(c.get("metric"), c.get("operator"), c.get("threshold"),
                        threshold_text=own(c))
        for c in (conditions or [])
        if isinstance(c, dict) and c.get("metric")
    ]
    if not parts:
        if not metric:
            return ""
        return condition_label(metric, operator, threshold, threshold_text=threshold_text)
    joiner = " or " if (logic or "AND").upper() == "OR" else " and "
    return joiner.join(parts)


# ── Durations ────────────────────────────────────────────────────────────────

def humanize_duration(seconds: Optional[float]) -> str:
    """"3 minutes 25 seconds", "2 hours 14 minutes", "4 days 3 hours".

    Two units at most: the third never changes a decision, and a notification
    that reads like a stopwatch readout is harder to skim, not easier.
    """
    if seconds is None:
        return ""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total < 0:
        return ""
    if total < 5:
        return "a few seconds"
    if total < 60:
        return f"{total} second{'s' if total != 1 else ''}"

    minutes, secs = divmod(total, 60)
    if minutes < 60:
        # Seconds stop mattering once the outage is measured in tens of minutes.
        if minutes >= 10 or secs == 0:
            return f"{minutes} minute{'s' if minutes != 1 else ''}"
        return (f"{minutes} minute{'s' if minutes != 1 else ''} "
                f"{secs} second{'s' if secs != 1 else ''}")

    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        if minutes == 0:
            return f"{hours} hour{'s' if hours != 1 else ''}"
        return (f"{hours} hour{'s' if hours != 1 else ''} "
                f"{minutes} minute{'s' if minutes != 1 else ''}")

    days, hours = divmod(hours, 24)
    if hours == 0:
        return f"{days} day{'s' if days != 1 else ''}"
    return f"{days} day{'s' if days != 1 else ''} {hours} hour{'s' if hours != 1 else ''}"


def duration_between(started, ended=None) -> str:
    """Humanised gap between two timestamps; "" when the start is unknown."""
    if not started:
        return ""
    if isinstance(started, str):
        try:
            started = datetime.fromisoformat(started.replace("Z", "+00:00"))
        except ValueError:
            return ""
    ended = ended or datetime.now(timezone.utc)
    if isinstance(ended, str):
        try:
            ended = datetime.fromisoformat(ended.replace("Z", "+00:00"))
        except ValueError:
            ended = datetime.now(timezone.utc)
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=timezone.utc)
    return humanize_duration((ended - started).total_seconds())


def host_label(hostname: Optional[str], ip_address: Optional[str] = None) -> str:
    """"core-sw-01 (10.0.0.1)" — the same form the device status alerts use.

    The IP is dropped when it is missing or is already the name, so an
    unnamed device reads "10.0.0.1" rather than "10.0.0.1 (10.0.0.1)".
    """
    name = (hostname or "").strip()
    ip = (ip_address or "").strip()
    if not ip or ip == name:
        return name or ip
    return f"{name} ({ip})" if name else ip


# ── Which asset, and when ────────────────────────────────────────────────────
#
# A message names the asset the way an operator would: "Switch core-sw-01
# (10.0.0.1)", "Server app-01 (10.0.0.5)". The type comes from the device's
# own device_type; an unknown or generic type reads as "Device".

ASSET_TYPES = {
    "router": "Router", "switch": "Switch", "l3_switch": "Switch", "firewall": "Firewall",
    "server": "Server", "access_point": "Access point", "wireless_controller": "Wireless controller",
    "printer": "Printer", "load_balancer": "Load balancer", "ups": "UPS", "hypervisor": "Hypervisor",
    "storage": "Storage", "database": "Database", "camera": "Camera", "phone": "Phone",
}


def asset_type_label(device_type: Optional[str], default: str = "Device") -> str:
    """"Switch" for device_type "switch"; ``default`` for unknown/other."""
    key = str(device_type or "").strip().lower().replace("-", "_").replace(" ", "_")
    return ASSET_TYPES.get(key, default)


def asset_label(hostname: Optional[str], ip_address: Optional[str] = None,
                asset_type: Optional[str] = None) -> str:
    """"Switch core-sw-01 (10.0.0.1)": type, name and IP, each once."""
    who = host_label(hostname, ip_address)
    kind = (asset_type or "").strip()
    return f"{kind} {who}".strip() if who else kind


def short_duration(seconds) -> str:
    """Compact span for SMS-sized sentences: "45 s", "3 min", "2 h 10 min", "41 days"."""
    secs = _finite(seconds)
    if secs is None or secs < 0:
        return ""
    total = int(round(secs))
    if total < 60:
        return f"{total} s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    if days == 1:
        return f"1 day {hours} h" if hours else "1 day"
    return f"{days} days"


def clock(ts, branding=None, now=None) -> str:
    """Appliance-local time of an event: "14:44", or the organisation's date
    and time ("2026-11-07 14:44", "07/11/2026 2:44 PM") when it was not
    today. Uses the organisation's time zone, date format and 12/24 h format
    (``branding``, as notification_branding loads it); "" for no time."""
    at = _as_utc(ts) if not isinstance(ts, (int, float)) else datetime.fromtimestamp(float(ts), timezone.utc)
    if at is None:
        return ""
    if branding is None:
        from app.services.branding import Branding
        branding = Branding()
    ref = _as_utc(now) if not isinstance(now, (int, float)) else datetime.fromtimestamp(float(now), timezone.utc)
    ref = ref or datetime.now(timezone.utc)
    if branding.localize(at).date() == branding.localize(ref).date():
        return branding.fmt_time(at)
    return branding.fmt_datetime(at)


def _epoch(ts) -> Optional[float]:
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    at = _as_utc(ts)
    return at.timestamp() if at else None


# ── Event sentences (reboots, server restarts and shutdowns) ─────────────────
#
# These are events, not levels: the sentence says when it happened and what
# the asset looks like now, never a 0/1 flag ("currently 1") or the end of an
# internal observation window. ``ctx`` is what the evaluator measured; every
# key is optional and a missing one drops its clause rather than inventing it.

EVENT_SENTENCE_METRICS = frozenset({"uptime_reset", "host_restart", "host_shutdown"})


def reboot_sentence(who: str, ctx: Optional[dict], *, recovery: bool = False,
                    branding=None, now=None) -> str:
    """Device reboot (sysUpTime went back) — fire or clear.

    ctx: ``rebooted_at`` (boot time), ``uptime_s`` (uptime now),
    ``previous_uptime_s`` (before the reboot), ``reboot_count`` (reboots in
    this incident), ``first_rebooted_at``, ``hold_s`` and, on a clear,
    ``last_seen_at`` when no current uptime reading exists.
    """
    c = ctx or {}
    at = clock(c.get("rebooted_at"), branding, now)
    count = int(c.get("reboot_count") or 1)
    uptime = short_duration(c.get("uptime_s"))
    if not recovery:
        if count > 1:
            first = clock(c.get("first_rebooted_at"), branding, now)
            text_ = f"{who} rebooted again" + (f" at {at}" if at else "")
            text_ += f" ({count} reboots since {first})" if first else f" ({count} reboots)"
        else:
            text_ = f"{who} rebooted" + (f" at {at}" if at else "")
        if uptime:
            prev = short_duration(c.get("previous_uptime_s"))
            text_ += f". Uptime is now {uptime}" + (f" (was {prev})" if prev and count == 1 else "")
        return text_ + "."
    since = f" since its {at} reboot" if at else " since its reboot"
    if c.get("uptime_s") is not None:
        text_ = f"{who} has stayed up for {uptime}{since}"
        text_ += "; no further reboots." if count <= 1 else f"; no further reboots ({count} in total)."
        return text_
    seen = clock(c.get("last_seen_at"), branding, now)
    text_ = f"Reboot alert for {who} closed: no further reboots" + (f" since {at}" if at else "")
    text_ += (f", but no uptime reading since {seen} (current state unknown)."
              if seen else ", but there is no current uptime reading (current state unknown).")
    return text_


_LIFECYCLE_EVENT_TEXT = {
    "unexpected_restart": "after an unexpected shutdown or power loss",
    "restart_requested": "after a requested restart",
}


def restart_sentence(who: str, ctx: Optional[dict], *, recovery: bool = False,
                     branding=None, now=None) -> str:
    """Server restart (OS boot evidence from the agent) — fire or clear.

    ctx: ``kind`` (newest lifecycle evidence), ``boot_at`` (the OS start, if
    reported), ``requested_at`` (a restart request), ``restart_count``,
    ``first_boot_at``, ``hold_s``, and on a clear ``agent_reporting`` /
    ``heartbeat_at``.
    """
    c = ctx or {}
    boot = c.get("boot_at")
    boot_at = clock(boot, branding, now)
    if not recovery:
        count = int(c.get("restart_count") or 1)
        if boot_at:
            how = _LIFECYCLE_EVENT_TEXT.get(c.get("boot_kind") or "", "")
            if count > 1:
                first = clock(c.get("first_boot_at"), branding, now)
                text_ = f"{who} restarted again at {boot_at}" + (
                    f" ({count} restarts since {first})" if first else f" ({count} restarts)")
            else:
                text_ = f"{who} restarted at {boot_at}" + (f" {how}" if how else "")
            uptime = short_duration(c.get("uptime_s"))
            return text_ + (f". Up for {uptime}." if uptime else ".")
        requested = clock(c.get("requested_at"), branding, now)
        if requested:
            return f"{who} is restarting: a restart was requested at {requested}."
        return f"{who} restarted."
    reporting = c.get("agent_reporting")
    since = f" its {boot_at} restart" if boot_at else " the restart"
    if reporting and boot is not None and _epoch(now) is not None:
        up = short_duration(_epoch(now) - _epoch(boot))
        return f"{who} has stayed up since{since} and is reporting normally (up {up})."
    if reporting:
        return f"{who} is reporting normally; no further restarts since{since}."
    seen = clock(c.get("heartbeat_at"), branding, now)
    return (f"Restart alert for {who} closed with no further restarts, but its agent has not "
            f"reported since {seen or 'the restart'}, so its current state is unknown.")


def shutdown_sentence(who: str, ctx: Optional[dict], *, recovery: bool = False,
                      branding=None, now=None) -> str:
    """Server shutdown (OS shutdown or a shutdown request) — fire or clear."""
    c = ctx or {}
    at = clock(c.get("event_at"), branding, now)
    if not recovery:
        if c.get("kind") == "shutdown_requested":
            return f"{who}: a shutdown was requested" + (f" at {at}." if at else ".")
        return f"{who} began shutting down" + (f" at {at}." if at else ".")
    if c.get("agent_reporting"):
        return f"{who} is running again and reporting normally (shutdown at {at or 'an earlier time'})."
    seen = clock(c.get("heartbeat_at"), branding, now)
    return (f"Shutdown alert for {who} closed; its agent has not reported since "
            f"{seen or 'the shutdown'}, so it may still be powered off.")


def event_sentence(metric: str, who: str, ctx: Optional[dict], *, recovery: bool = False,
                   branding=None, now=None) -> str:
    fn = {"uptime_reset": reboot_sentence, "host_restart": restart_sentence,
          "host_shutdown": shutdown_sentence}[metric]
    return fn(who, ctx, recovery=recovery, branding=branding, now=now)


def sample_event_context(metric: Optional[str], *, recovered: bool = False, now=None) -> Optional[dict]:
    """A plausible event context for previews (reboot/restart/shutdown)."""
    key = (metric or "").strip()
    at = _epoch(now) or datetime.now(timezone.utc).timestamp()
    if key == "uptime_reset":
        return ({"rebooted_at": at - 480, "uptime_s": 480, "reboot_count": 1} if recovered
                else {"rebooted_at": at - 180, "uptime_s": 180, "previous_uptime_s": 41 * 86400 + 3600,
                      "reboot_count": 1})
    if key == "host_restart":
        return ({"boot_at": at - 780, "agent_reporting": True} if recovered
                else {"kind": "restart", "boot_at": at - 120, "boot_kind": "restart", "restart_count": 1,
                      "uptime_s": 120})
    if key == "host_shutdown":
        return ({"event_at": at - 900, "agent_reporting": True} if recovered
                else {"kind": "shutdown", "event_at": at - 60})
    return None


# ── Default message bodies ───────────────────────────────────────────────────
#
# These are `{placeholder}` templates, not finished prose: a rule may override
# any of them, and the wizard shows the effective template for editing. The
# variables they lean on are built by `message_variables()` below.

# `{host_suffix}` names the object as " — core-sw-01 (10.0.0.1)": two switches
# sharing a sysName are otherwise indistinguishable in an inbox.
DEFAULT_EMAIL_SUBJECT = "[{severity}] {status}: {rule_name}{host_suffix}"
# A recovery leads with [RESOLVED], not the severity of the fault that ended
# (email_render.alert_subject does the same for subjects a rule's author wrote).
DEFAULT_RECOVERY_EMAIL_SUBJECT = "[RESOLVED] {rule_name}{host_suffix}"

# The email body is the highlighted callout above a table that already lists
# the rule, the condition, the host and the time. So it says the one thing the
# table cannot: what happened, in a sentence.
DEFAULT_EMAIL_BODY = "{event_sentence}"
DEFAULT_RECOVERY_EMAIL_BODY = "{event_sentence}{duration_sentence}"

# SMS has no table to lean on, so it names the rule and, when known, the site
# ("ZenPlus CRITICAL - Device Down at Site Riyadh-HQ: ..."). Plain GSM-7
# characters only (a hyphen, not a dash): one non-GSM character sends the whole
# message as UCS-2, 70 characters per part (sms_text).
DEFAULT_SMS = "ZenPlus {severity} - {rule_name}{site_suffix}: {event_sentence}"
DEFAULT_RECOVERY_SMS = "ZenPlus resolved - {rule_name}{site_suffix}: {event_sentence}{duration_suffix}"


# ── Where the asset is: site and group ───────────────────────────────────────
#
# {site} is the site the alert storm and warning grouping use
# (notification_grouping.group_for "site"): the site of the asset's server
# record or of the sensor that polls it, else the device's location text.
# {group} is the device's primary group (a server's linked device's). Both are
# filled for every family by notification_context.prepare just before a send,
# so a sender that does not know them never ships "{site}" verbatim; NetPath,
# APM and appliance alerts have no asset with a site and get "".

PLACE_KEYS = ("site", "group", "site_suffix")
# A site name in an SMS is capped so the message stays near one segment.
SMS_SITE_CHARS = 24


def site_suffix(site: Optional[str]) -> str:
    """" at Site Riyadh-HQ" for an SMS; "" when the site is not known. A site
    already named "Site ..." is not prefixed twice."""
    name = brief(site, SMS_SITE_CHARS)
    if not name:
        return ""
    return f" at {name}" if name.lower().startswith("site ") else f" at Site {name}"


def place_variables(site: Optional[str] = None, group: Optional[str] = None) -> dict:
    """{site}, {group} and {site_suffix} for a template."""
    s = " ".join(str(site or "").split())
    g = " ".join(str(group or "").split())
    return {"site": s, "group": g, "site_suffix": site_suffix(s)}


# Templates the alert-rule wizard used to seed into every new rule. Nobody
# typed these — they were the pre-filled default — so a rule still carrying one
# byte-for-byte is using the default, not a customisation, and gets the current
# wording instead. Anything else the user wrote is left exactly as written.
LEGACY_DEFAULT_TEMPLATES = frozenset({
    "[{severity}] {status}: {rule_name}",
    "[{severity}] RESOLVED: {rule_name}",
    "[{severity}] Resolved: {rule_name}",
    "[{severity}] Resolved: {rule_name}{host_suffix}",
    "[{severity}] Resolved: {check_name}",
    "{status_intro}\n\nRule: {rule_name}\nSeverity: {severity}\nDevice: {hostname} "
    "({ip_address})\nStatus: {status}\nMetric: {metric} {operator} {threshold}\n"
    "Time: {timestamp}\n\n--\nZenPlus Network Monitoring",
    "[ZenPlus {severity}] {hostname} ({ip_address}) is {status}. Rule: {rule_name}",
    "[ZenPlus {severity}] {hostname} ({ip_address}) RECOVERED. Rule: {rule_name}",
    "[ZenPlus {severity}] {hostname} ({ip_address}) is {status}. RESOLVED: {rule_name}",
    "[ZenPlus {severity}] {hostname} is {status}. RESOLVED: {rule_name}",
    'The {check_type} check “{check_name}” on {target} is {status}.{error_sentence}',
    "ZenPlus {severity} — {rule_name}: {check_name} is {status} ({target}).",
    "ZenPlus resolved — {rule_name}: {check_name} is passing again.{duration_suffix}",
    # Built-in defaults before the SMS text became GSM-7 (1.25.18).
    "ZenPlus {severity} — {rule_name}: {event_sentence}",
    "ZenPlus resolved — {rule_name}: {event_sentence}{duration_suffix}",
    "ZenPlus {severity} — {rule_name}: {check_name} ({target}) {check_result}.",
    "ZenPlus resolved — {rule_name}: {check_name} ({target}) is passing again.{duration_suffix}",
    # GSM-7 defaults before the site suffix ({site_suffix}).
    "ZenPlus {severity} - {rule_name}: {event_sentence}",
    "ZenPlus resolved - {rule_name}: {event_sentence}{duration_suffix}",
    "ZenPlus {severity} - {rule_name}: {check_name} ({target}) {check_result}{error_brief}",
    "ZenPlus resolved - {rule_name}: {check_name} ({target}) is passing again.{duration_suffix}",
    "ZenPlus {severity} - {rule_name}: {hostname} sent trap {trap_label}.{trap_brief}",
    "ZenPlus {severity} - {rule_name}: {hostname} syslog {syslog_severity_label}: {event_brief}",
    "{rule_name}: {hostname}: {event_message}",
    "An alert has been triggered:",
    "The following alert has been resolved:",
})


def is_default_template(stored: Optional[str]) -> bool:
    """True when a stored template is blank or one the wizard pre-filled."""
    return not (stored or "").strip() or stored.strip() in LEGACY_DEFAULT_TEMPLATES


def effective_template(stored: Optional[str], default: str) -> str:
    """The template to render: the user's if they wrote one, else the default."""
    return default if is_default_template(stored) else stored


# ── Per-source default template sets ─────────────────────────────────────────
#
# A service check reports its own failure reason, and a trap carries its own
# message, so those paths lead with different sentences than a device does.
# The senders in alert_engine read these, and so do the rule editors — showing
# a device-shaped default on a service rule advertises text that will never be
# sent.

_SERVICE_TEMPLATES = {
    # Trigger and all-clear name the same thing, the check; the rule name is
    # in the mail's title and details. The SMS carries a short failure reason.
    "email_subject": "[{severity}] {status}: {check_name}",
    "email_body": "The {check_type} check “{check_name}” on {target} {check_result}.{error_sentence}",
    "sms_template": "ZenPlus {severity} - {rule_name}{site_suffix}: {check_name} ({target}) "
                    "{check_result}{error_brief}",
    # The service path has no {host_suffix}; its subject stays name-only.
    "recovery_email_subject": "[RESOLVED] {check_name}",
    "recovery_email_body": "The {check_type} check “{check_name}” on {target} is "
                           "passing again.{duration_sentence}",
    "recovery_sms_template": "ZenPlus resolved - {rule_name}{site_suffix}: {check_name} ({target}) "
                             "is passing again.{duration_suffix}",
}

SMS_REASON_CHARS = 60
SMS_DETAIL_CHARS = 100


def brief(text_: Optional[str], limit: int = SMS_DETAIL_CHARS) -> str:
    """Free text for an SMS: whitespace collapsed, at most ``limit`` characters,
    cut at a word with "..." when it is longer."""
    flat = " ".join(str(text_ or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[:max(1, limit - 3)]
    if " " in cut[limit // 2:]:
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ,;:.-") + "..."


def service_check_variables(status: str, error: str = "") -> dict:
    detail = (error or "").strip().rstrip(".").strip()
    short = brief(detail, SMS_REASON_CHARS)
    return {
        "check_result": {
            "down": "failed", "up": "passed", "degraded": "reported degraded performance",
            "warning": "reported a warning",
        }.get((status or "").lower(), "changed state"),
        "error_sentence": f" Failure detail: {detail}." if detail else "",
        # ": connection timed out after 5s." — the reason in an SMS, with the
        # sentence's full stop ("." alone without a reason; a cut reason
        # ends in "..." and gets no extra stop).
        "error_brief": (f": {short}" + ("" if short.endswith("...") else ".")) if short else ".",
    }


# Syslog severities (RFC 5424) as words.
SYSLOG_SEVERITIES = ("emergency", "alert", "critical", "error", "warning", "notice", "info", "debug")


def syslog_severity_label(severity) -> str:
    """"error" for 3; a word that is already a severity stays itself."""
    try:
        n = int(severity)
    except (TypeError, ValueError):
        word = str(severity or "").strip().lower()
        return word or "unknown"
    return SYSLOG_SEVERITIES[n] if 0 <= n < len(SYSLOG_SEVERITIES) else str(n)


def syslog_variables(severity, message: Optional[str]) -> dict:
    """{syslog_severity_label}, {event_brief} for the syslog templates."""
    return {"syslog_severity_label": syslog_severity_label(severity),
            "event_brief": brief(message, SMS_DETAIL_CHARS)}


def trap_variables(trap_name: Optional[str], trap_oid: Optional[str],
                   message: Optional[str]) -> dict:
    """{trap_label} (name, else OID) and {trap_brief} (" " + the trap's own
    text, capped for SMS; "" when the trap carried none)."""
    text_ = brief(message, SMS_DETAIL_CHARS)
    return {"trap_label": (trap_name or trap_oid or "unknown").strip(),
            "trap_brief": f" {text_}" if text_ else ""}


_TRAP_TEMPLATES = {
    "email_subject": DEFAULT_EMAIL_SUBJECT,
    "email_body": "{event_sentence} {trap_message}",
    # Which trap, and what it said (capped): "... sent trap linkDown. Interface
    # port3 is down".
    "sms_template": "ZenPlus {severity} - {rule_name}{site_suffix}: {hostname} sent trap "
                    "{trap_label}.{trap_brief}",
    # A trap is an event, not a state: nothing ever "clears" it, so the trap
    # path has no recovery notification to describe.
    "recovery_email_subject": None,
    "recovery_email_body": None,
    "recovery_sms_template": None,
}

_SYSLOG_TEMPLATES = {
    **_TRAP_TEMPLATES,
    'email_subject': '{rule_name}: syslog from {hostname}',
    'email_body': '{hostname} sent a matching syslog event (severity {syslog_severity}). {event_message}',
    # Product, severity word and a capped message: a raw syslog line has no
    # length limit and says nothing about where it came from.
    'sms_template': 'ZenPlus {severity} - {rule_name}{site_suffix}: {hostname} syslog '
                    '{syslog_severity_label}: {event_brief}',
}

_DEVICE_TEMPLATES = {
    "email_subject": DEFAULT_EMAIL_SUBJECT,
    "email_body": DEFAULT_EMAIL_BODY,
    "sms_template": DEFAULT_SMS,
    "recovery_email_subject": DEFAULT_RECOVERY_EMAIL_SUBJECT,
    "recovery_email_body": DEFAULT_RECOVERY_EMAIL_BODY,
    "recovery_sms_template": DEFAULT_RECOVERY_SMS,
}

TEMPLATE_FIELDS = (
    "email_subject", "email_body", "sms_template",
    "recovery_email_subject", "recovery_email_body", "recovery_sms_template",
)


def template_kind(rule) -> str:
    """Which default set a rule's notifications are built from.

    Mirrors the routing in alert_engine: metric='trap' goes to the trap path,
    anything bound to a service check goes to the service path, and everything
    else (device ping, SNMP, host, network, APM) uses the device wording.
    """
    def field(name):
        if isinstance(rule, dict):
            return rule.get(name)
        return getattr(rule, name, None)

    if (field("metric") or "") == "syslog":
        return "syslog"
    if (field("metric") or "") == "trap":
        return "trap"
    if (field("service_check_id") or field("service_check_group_id")
            or (field("metric") or "") == "service_status"):
        return "service"
    return "device"


def default_templates(kind: str = "device") -> dict:
    """The six default message templates for a source kind.

    Values may be None (a trap has no recovery notification); callers rendering
    an editor should hide those fields rather than offer text nobody sends.
    """
    if kind == "service":
        return dict(_SERVICE_TEMPLATES)
    if kind == "trap":
        return dict(_TRAP_TEMPLATES)
    if kind == "syslog":
        return dict(_SYSLOG_TEMPLATES)
    return dict(_DEVICE_TEMPLATES)


def effective_templates(rule, kind: Optional[str] = None) -> dict:
    """What this rule will actually send, per field.

    Resolves each stored template through ``effective_template`` against its
    own default, so a rule storing NULL (the common case) reports the built-in
    wording rather than a blank the editor cannot show.
    """
    def field(name):
        if isinstance(rule, dict):
            return rule.get(name)
        return getattr(rule, name, None)

    defaults = default_templates(kind or template_kind(rule))
    # Host rules use the built-in templates in host_alert_service, including
    # older rules that happen to carry unused custom template columns.
    if str(field('metric') or '').startswith('host_'):
        return defaults
    out = {}
    for name in TEMPLATE_FIELDS:
        default = defaults.get(name)
        out[name] = None if default is None else effective_template(field(name), default)
    return out


def normalize_stored_template(value: Optional[str], default: Optional[str]) -> Optional[str]:
    """What to persist for a submitted template.

    An editor that shows the default as real, editable text posts it back
    unchanged whenever the user did not touch it. Storing that would bake a
    copy onto the rule and freeze it at today's wording, so text equal to the
    default (or blank, or a legacy pre-filled default) is stored as NULL and
    keeps tracking the built-in.
    """
    if value is None:
        return None
    text_value = value.strip()
    if not text_value or is_default_template(text_value):
        return None
    if default is not None and text_value == default.strip():
        return None
    return value


# ── Which {placeholders} a rule's templates may use ──────────────────────────
#
# A placeholder no sender fills is sent verbatim ("{hostnmae}" in a page), so
# the rule API refuses one on save (alert_rules._validate_template_placeholders).
# These are the names the senders of each template kind fill: identity, the
# phrasing variables (phrasing_variables), incident lifecycle (incident_context),
# site and group (place_variables) and each family's own. Device rules also
# take {custom.<key>} for a defined custom field.

PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_.]*)\}")
CUSTOM_PLACEHOLDER_PREFIX = "custom."

_IDENTITY_VARS = ("rule_name", "hostname", "ip_address", "severity", "status", "timestamp")
# The device wording serves status, SNMP, server, NetFlow, appliance, APM,
# NetPath, Device Tracker, monitoring-gap, certificate and virtualisation rules:
# each sender's extras are listed so a working template is never refused.
_DEVICE_VARS = ("group", "location", "device_type", "status_intro", "rtt", "packet_loss",
                "reachability", "certificate", "expires_on", "check_name", "check_type",
                "target", "source", "resource", "alarm")
_SERVICE_VARS = ("check_name", "check_type", "target", "error", "check_result", "error_sentence",
                 "error_brief", "group", "location", "device_type", "rtt", "packet_loss",
                 "status_intro", "certificate", "expires_on")
_TRAP_VARS = ("trap_oid", "trap_name", "source_ip", "trap_message", "trap_label", "trap_brief")
_SYSLOG_VARS = ("event_message", "trap_message", "syslog_severity", "syslog_severity_label",
                "event_brief", "event_sentence")


def template_variables(kind: str = "device") -> frozenset:
    """Every placeholder a rule of this template kind may use."""
    base = set(_IDENTITY_VARS) | set(PLACE_KEYS)
    if kind == "syslog":
        return frozenset(base | set(_SYSLOG_VARS))
    phrased = set(phrasing_variables())
    if kind == "trap":
        return frozenset(base | phrased | set(_TRAP_VARS))
    if kind == "service":
        return frozenset(base | phrased | set(INCIDENT_KEYS) | set(_SERVICE_VARS))
    return frozenset(base | phrased | set(INCIDENT_KEYS) | set(_DEVICE_VARS))


def template_placeholders(template: Optional[str]) -> list[str]:
    """The {names} a template uses, in order, each once."""
    seen: list[str] = []
    for name in PLACEHOLDER_RE.findall(template or ""):
        if name not in seen:
            seen.append(name)
    return seen


def unknown_placeholders(template: Optional[str], kind: str = "device", *,
                         extra: Iterable[str] = (), custom_keys: Optional[Iterable[str]] = None) -> list[str]:
    """Placeholders in ``template`` that no sender of ``kind`` fills.
    ``custom_keys``: defined custom field keys ({custom.<key>}, device kind)."""
    valid = template_variables(kind) | set(extra)
    custom = None if custom_keys is None else set(custom_keys)
    out = []
    for name in template_placeholders(template):
        if name in valid:
            continue
        if (kind == "device" and name.startswith(CUSTOM_PLACEHOLDER_PREFIX)
                and (custom is None or name[len(CUSTOM_PLACEHOLDER_PREFIX):] in custom)):
            continue
        out.append(name)
    return out


# ── Device flapping notices ──────────────────────────────────────────────────
#
# One notice when a device starts flapping and one when it stops
# (device_flap_notice_service). They go once per channel to the union of the
# channels of every rule whose status notifications the episode holds, so no
# single rule renders them: these defaults are the whole text. Variables:
# {hostname} {ip} {changes} {window} {kind_label} {stable} {held_label}
# {held_sms_label} {unaffected_label} (start; see flap_held_labels) and
# {hostname} {ip} {end_reason_label} {STATUS} {since} (stop).

FLAP_START_EMAIL_SUBJECT = "[ZenPlus] {hostname} is flapping"
FLAP_START_EMAIL_BODY = (
    "{hostname} ({ip}) changed status {changes} times in the last {window} minutes "
    "({kind_label}). {held_label} for this device are held: a status that "
    "lasts {stable} minutes still notifies. Flapping ends after {stable} minutes "
    "without a change. {unaffected_label} are not affected."
)
FLAP_START_SMS = ("ZenPlus - {hostname} ({ip}) is flapping: {changes} status changes in "
                  "{window} min. {held_sms_label} held until a status lasts {stable} min.")

FLAP_STOP_EMAIL_SUBJECT = "[ZenPlus] {hostname} stopped flapping — {STATUS}"
FLAP_STOP_EMAIL_BODY = (
    "{hostname} ({ip}) has stopped flapping ({end_reason_label}). Current status: "
    "{STATUS} since {since}. Status notifications have resumed."
)
FLAP_STOP_SMS = "ZenPlus - {hostname} ({ip}) stopped flapping: {STATUS} since {since}."

# Episode kind (the union of the classes that flapped) -> what changed.
FLAP_KIND_LABELS = {
    "reachability": "up/down",
    "performance": "up/degraded",
    "both": "up/down and up/degraded",
}

# Episode kind -> the status notifications it holds. Only the flapping class
# holds its own triggers: latency/loss flapping holds Degraded, never Down
# (a move into down is reachability), and recoveries to Up are never held.
FLAP_HELD_LABELS = {
    "reachability": "Up/down notifications",
    "performance": "Degraded (latency/loss) notifications",
    "both": "Status notifications",
}
FLAP_HELD_SMS_LABELS = {
    "reachability": "Up/down alerts",
    "performance": "Degraded alerts",
    "both": "Status alerts",
}
# ... and what it leaves alone.
_FLAP_OTHER_ALERTS = "Other alerts (interfaces, services, metrics)"
FLAP_UNAFFECTED_LABELS = {
    "performance": "Down notifications and other alerts (interfaces, services, metrics)",
}

# device_flap_episodes.end_reason -> why the episode ended.
FLAP_END_REASON_LABELS = {
    "stable": "status stable",
    "disabled": "flap detection turned off",
    "maintenance": "maintenance window started",
    "owner_change": "polling owner changed or went offline",
    "reseed": "status re-synchronised",
    "not_polled": "no longer polled",
}


def flap_notice_templates(flap_event: str) -> dict:
    """{email_subject, email_body, sms_template} for 'start' or 'stop'."""
    if flap_event == "stop":
        return {"email_subject": FLAP_STOP_EMAIL_SUBJECT, "email_body": FLAP_STOP_EMAIL_BODY,
                "sms_template": FLAP_STOP_SMS}
    return {"email_subject": FLAP_START_EMAIL_SUBJECT, "email_body": FLAP_START_EMAIL_BODY,
            "sms_template": FLAP_START_SMS}


def flap_kind_label(kind: Optional[str]) -> str:
    return FLAP_KIND_LABELS.get(kind or "", "status changes")


def flap_held_labels(kind: Optional[str]) -> dict:
    """{held_label, held_sms_label, unaffected_label} for a start notice of
    an episode of ``kind`` (an unknown kind reads as every status)."""
    k = kind or ""
    return {
        "held_label": FLAP_HELD_LABELS.get(k, "Status notifications"),
        "held_sms_label": FLAP_HELD_SMS_LABELS.get(k, "Status alerts"),
        "unaffected_label": FLAP_UNAFFECTED_LABELS.get(k, _FLAP_OTHER_ALERTS),
    }


def flap_held_notice(kind: Optional[str], stable_minutes) -> str:
    """The start notice's callout line: what is held, until when."""
    text_ = (f"{flap_held_labels(kind)['held_label']} for this device are held until a "
             f"status lasts {stable_minutes} minutes.")
    if kind == "performance":
        text_ += " Down notifications are not affected."
    return text_


def flap_end_reason_label(reason: Optional[str]) -> str:
    return FLAP_END_REASON_LABELS.get(reason or "", "ended")


def _threshold_text(metric: Optional[str], operator: Optional[str], threshold,
                    value, reading: Optional[str]) -> str:
    """The threshold as every part of one message shows it."""
    if _finite(threshold) is None:
        return format_value(metric, threshold) if threshold is not None else ""
    return format_threshold(metric, threshold, operator)


# Numeric sentences: "<Noun> on <asset> rose to 97% (limit 90%)." The verb
# follows the rule's direction; a recovery says what it returned to.
_READING_VERBS = {
    ">": ("rose to", "returned to"), ">=": ("rose to", "returned to"),
    "<": ("fell to", "returned to"), "<=": ("fell to", "returned to"),
    "==": ("is", "changed to"), "!=": ("changed to", "returned to"),
}


def phrasing_variables(*, metric: Optional[str] = None, operator: Optional[str] = None,
                       threshold=None, conditions: Optional[Iterable[dict]] = None,
                       condition_logic: str = "AND", reading: Optional[str] = None,
                       duration: str = "", is_recovery: bool = False,
                       subject_noun: Optional[str] = None, value=None,
                       value_context: Optional[dict] = None,
                       device_status: Optional[str] = None,
                       asset_type: Optional[str] = None, event_time=None,
                       branding=None, status_detail: Optional[str] = None,
                       now=None, recovered_from: Optional[str] = None,
                       noun: Optional[str] = None,
                       status_cause: Optional[str] = None,
                       tree=None, matched: str = "") -> dict:
    """The condition/duration half of the template variables.

    Kept separate from the identity half (host, severity, timestamps) because
    every evaluator already knows who it is talking about, but each phrases the
    condition the same way. ``reading`` is the current value already formatted
    for display ("87%"), which the evaluators know and the rule columns do not.

    ``value`` is the raw reading: when given (and ``reading`` is not), the
    reading is formatted here with :func:`reading_text`, so it never prints
    equal to a threshold it is on the other side of, and a per-poll counter
    states its interval and direction (``value_context``: ``interval_s``,
    ``in``, ``out``). The threshold is shown with the reading's precision in
    the sentence, the condition label and ``{threshold_value}``.

    The event sentence names the asset with its type (``asset_type``, e.g.
    "Switch") ahead of ``subject_noun``; ``{host_suffix}`` keeps the plain
    "name (IP)". ``event_time`` (with the organisation ``branding``) adds when
    a state change happened in appliance-local time. On/off states never show
    their raw flag value, and reboot/restart/shutdown events are phrased from
    ``value_context`` (see :func:`event_sentence`).

    ``recovered_from`` ("down"/"degraded") is the status a device recovery
    closed: it says "Degraded for", not "Down for". ``noun`` replaces the
    metric's noun in the event sentence ("Filesystem D:"). ``status_cause`` is
    appended to a numeric event sentence ("; status degraded: packet loss 33%
    (limit 10%)") when the device status had a different cause than the rule.
    """
    key = (metric or "").strip()
    info = _info(key)
    is_state = "state" in info
    if is_state:
        # A state's stored value (1/0/2) is an internal flag, never a reading.
        reading = None
    elif reading is None and value is not None:
        reading = reading_text(key, value, operator, threshold, value_context)
    thr_text = None if is_state else _threshold_text(key, operator, threshold, value, reading)

    tense = "cleared" if is_recovery else "past"
    phrase = condition_phrase(metric, operator, threshold, tense=tense, threshold_text=thr_text)
    present = condition_phrase(metric, operator, threshold, tense="present",
                               threshold_text=thr_text)
    label = conditions_label(conditions, condition_logic, metric=metric,
                             operator=operator, threshold=threshold,
                             threshold_text=thr_text, tree=tree)

    base_noun = metric_noun(key)
    noun_ = (noun or "").strip() or base_noun
    who_plain = subject_noun or None
    who = (f"{asset_type} {subject_noun}".strip() if asset_type and subject_noun
           else (subject_noun or None))
    at = clock(event_time, branding, now) if event_time is not None and branding is not None else ""

    def _finish(text_: str, *, with_reading: bool = True) -> str:
        """Sentence-case and punctuate, then hang the reading off the end."""
        if not text_:
            return ""
        # Openings that already carry their own casing are left alone: a
        # hostname ("core-router-01 is not responding", never "Core-router-01")
        # and a metric noun the catalogue deliberately lower-cases ("p95").
        keeps_case = ((who and text_.startswith(who)) or (who_plain and text_.startswith(who_plain))
                      or text_.startswith(noun_))
        if not keeps_case:
            text_ = text_[0].upper() + text_[1:]
        text_ = text_.rstrip(".")
        if reading and with_reading:
            text_ += f" ({'now' if is_recovery else 'currently'} {reading})"
        return text_ + "."

    def _numeric(target: Optional[str]) -> str:
        """"Memory on Server srv-a (10.0.0.5) rose to 97% (limit 90%)"."""
        lead = f"{noun_} on {target}" if target else noun_
        if not reading or reading == UNAVAILABLE:
            rest = phrase[len(base_noun):].lstrip() if phrase.startswith(base_noun) else phrase
            text_ = f"{lead} {rest}".strip()
            if reading == UNAVAILABLE and not is_recovery:
                text_ += " (no current reading)"
            return text_
        verbs = _READING_VERBS.get(normalize_operator(operator), _READING_VERBS[">"])
        shown = str(reading)
        text_ = f"{lead} {verbs[1] if is_recovery else verbs[0]} {shown}"
        if thr_text:
            text_ = (f"{text_[:-1]}; limit {thr_text})" if shown.endswith(")")
                     else f"{text_} (limit {thr_text})")
        return text_

    # One sentence that names who it is about, so a template needs nothing else:
    #   "Router core-router-01 (10.0.0.1) is down: it does not answer ping (since 14:44)."
    #   "Interface utilisation on core-router-01 rose to 87% (limit 80%)."
    if key in EVENT_SENTENCE_METRICS and value_context is not None:
        event = event_sentence(key, who or info.get("subject", "the device"), value_context,
                               recovery=is_recovery, branding=branding, now=now)
    elif key == "ping_status" and device_status in ("up", "down", "degraded"):
        subject = who or METRICS[key]["subject"]
        detail = (status_detail or "").strip()
        detail = detail[:1].lower() + detail[1:]
        if device_status == "degraded":
            event = f"{subject} has degraded connectivity" + (f" since {at}" if at else "")
            if detail:
                event += f": {detail}"
        elif device_status == "down":
            event = (f"{subject} went down at {at}: it does not answer ping" if at
                     else f"{subject} {METRICS[key]['narrative']['down']}")
        elif detail and detail not in ("responding again", "up"):
            event = f"{subject} is back to normal" + (f" at {at}" if at else "") + f": {detail}"
        else:
            event = (f"{subject} came back up at {at}: it answers ping again" if at
                     else f"{subject} {METRICS[key]['narrative']['up']}")
    elif is_state and status_detail:
        # The evaluator knows which service/process: "Server srv-a (10.0.0.5):
        # service MSSQLSERVER has stopped."
        event = f"{who or info.get('subject', 'the device')}: {status_detail}"
        if at:
            event += f" (since {at})"
    elif is_state:
        event = condition_phrase(metric, operator, threshold, tense=tense, subject=who)
        if at:
            event += f" (since {at})"
    else:
        event = _numeric(who)
        if status_cause:
            event = f"{event.rstrip('.')}; {status_cause.strip().rstrip('.')}"

    sentence = _finish(phrase)
    reading_value = (format_reading(key, value, operator, threshold)
                     if value is not None and not is_state else (reading or ""))
    # Events carry their own "when" and "now"; a duration would be the hold.
    lasted_word = info.get("lasted", "Lasted")
    if (recovered_from or "").lower() == "degraded" and info.get("lasted_degraded"):
        lasted_word = info["lasted_degraded"]
    lasted = "" if info.get("event") else f" {lasted_word} {duration}." if duration else ""

    return {
        "event_sentence": _finish(event, with_reading=False),
        "metric": metric or "",
        "metric_label": metric_noun(metric),
        "operator": operator or "",
        # `{threshold}` stays the raw number: templates written before this
        # module existed say "{threshold}%", and a formatted value would double
        # the unit. `{threshold_value}` is the formatted one.
        "threshold": "" if threshold is None else str(threshold),
        "threshold_value": (thr_text if thr_text is not None
                            else format_value(metric, threshold)) if threshold is not None else "",
        "condition": label or present,
        "condition_label": label or present,
        "condition_sentence": sentence,
        "recovery_sentence": sentence,
        "reading": reading or "",
        # The bare value ("152 errors") and, for counters, the window it
        # covers ("in the last 60 s (150 in, 2 out)").
        "reading_value": reading_value,
        "reading_detail": (counter_detail(key, value_context)
                           if key in COUNTER_METRICS else ""),
        "duration": duration,
        # Both read as a clause appended after a finished sentence, so a
        # template can end with one without gluing words together.
        "duration_sentence": lasted,
        "duration_suffix": lasted,
        "host_suffix": f" — {subject_noun}" if subject_noun else "",
        "asset": who or "",
        "event_time": at,
        # A combined rule: the conditions that made it true, with their readings.
        "matched_conditions": matched or "",
    }


def sample_reading(metric: Optional[str], operator: Optional[str], threshold,
                   *, recovered: bool = False) -> str:
    """A plausible reading for previews — "87%" against a threshold of 80%.

    Preview mail has to show what a real one looks like, and a real one leads
    with a number. Inventing one from the threshold beats leaving a gap.
    """
    key = (metric or "").strip()
    if "state" in METRICS.get(key, {}):
        return ""
    try:
        thr = float(threshold)
    except (TypeError, ValueError):
        return ""
    if thr == 0:
        return format_value(key, 1.0 if not recovered else 0.0)
    op = normalize_operator(operator)
    breaching = op in (">", ">=", "!=")
    # Overshoot when the rule watches for "too high", undershoot when it watches
    # for "too low"; the recovered sample lands comfortably the other side.
    if breaching:
        factor = 1.09 if not recovered else 0.52
    else:
        factor = 0.61 if not recovered else 1.24
    value = thr * factor
    if _info(key).get("unit") == "%" and not key.startswith("apm_"):
        value = max(0.0, min(100.0, value))
        # A 95% threshold overshoots the ceiling, and "currently 100%" next to
        # "above 95%" reads like a rounding bug. Sit it between the two instead.
        if breaching and not recovered and value >= 100.0:
            value = min(99.0, thr + (100.0 - thr) * 0.6)
    return format_value(key, value)


def rule_phrasing(rule, *, hostname: str = "", is_recovery: bool = False,
                  reading: Optional[str] = None, duration: str = "",
                  subject_noun: Optional[str] = None, value=None,
                  value_context: Optional[dict] = None,
                  device_status: Optional[str] = None, **extra) -> dict:
    """`phrasing_variables` for an alert_rules row (ORM row, mapping or dict).

    ``extra`` passes asset_type, event_time, branding, status_detail and now
    through to :func:`phrasing_variables`."""
    def field(name, default=None):
        if isinstance(rule, dict):
            return rule.get(name, default)
        return getattr(rule, name, default)

    conditions = field("conditions") or None
    if isinstance(conditions, str):
        try:
            import json as _json
            conditions = _json.loads(conditions)
        except Exception:
            conditions = None

    return phrasing_variables(
        metric=field("metric"), operator=field("operator"), threshold=field("threshold"),
        conditions=conditions, condition_logic=field("condition_logic") or "AND",
        tree=field("condition_tree"),
        reading=reading, duration=duration, is_recovery=is_recovery,
        subject_noun=subject_noun or (hostname or None),
        value=value, value_context=value_context, device_status=device_status, **extra,
    )


def message_variables(*, rule_name: str, hostname: str, ip_address: str = "",
                      severity: str = "warning", status: str = "",
                      timestamp: Optional[datetime] = None, **phrasing) -> dict:
    """Full template variable set: identity plus phrasing."""
    now = timestamp or datetime.now(timezone.utc)
    is_recovery = bool(phrasing.get("is_recovery"))
    return {
        "rule_name": rule_name or "Alert",
        "hostname": hostname or "",
        "ip_address": ip_address or "",
        "severity": (severity or "warning").upper(),
        "status": (status or ("RESOLVED" if is_recovery else "ALERT")).upper(),
        "timestamp": now.strftime("%H:%M UTC on %d %b %Y"),
        **phrasing_variables(**phrasing),
    }


# ── Incident lifecycle context ───────────────────────────────────────────────
#
# Every alert delivery says which incident it is about and where that incident
# is in its life: the first mail, a reminder of a continuing fault, an
# escalation, a material change, or the recovery. Without it a recipient cannot
# tell the fourth mail about one memory incident from four separate incidents.

LIFECYCLES = ("new", "reminder", "escalated", "changed", "recovered")
# The ctx keys incident_context returns (copy these into an email ctx).
INCIDENT_KEYS = ("incident_ref", "incident_id", "first_seen", "active_for",
                 "lifecycle", "lifecycle_label", "lifecycle_tag")
_LIFECYCLE_ALIASES = {
    "new": "new", "trigger": "new", "triggered": "new", "late_trigger": "new",
    "reminder": "reminder", "repeat": "reminder",
    "escalated": "escalated", "escalation": "escalated",
    "changed": "changed", "change": "changed",
    "recovered": "recovered", "recovery": "recovered", "resolved": "recovered",
    "all_clear": "recovered",
}


def normalize_lifecycle(lifecycle: Optional[str]) -> str:
    """One of :data:`LIFECYCLES`; ValueError for anything else."""
    key = _LIFECYCLE_ALIASES.get(str(lifecycle or "").strip().lower())
    if key is None:
        raise ValueError(f"unknown alert lifecycle {lifecycle!r}; expected one of {LIFECYCLES}")
    return key


def incident_ref(alert_id) -> str:
    """Short stable incident reference: "INC-3f2a9c1d" for an alert uuid.

    The first 8 hex digits of the uuid (no dashes), so the same incident
    carries the same reference in every mail, the UI and the delivery log.
    "" for a missing id; a non-uuid id is used as it is.
    """
    if alert_id in (None, ""):
        return ""
    raw = str(alert_id).strip()
    try:
        from uuid import UUID
        return f"INC-{UUID(raw).hex[:8]}"
    except (ValueError, AttributeError, TypeError):
        return f"INC-{raw}" if raw else ""


def _as_utc(ts) -> Optional[datetime]:
    if ts in (None, ""):
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def sms_with_timestamp(message: str, timestamp, branding=None) -> str:
    """The SMS as it is sent: the original event stamped in the configured
    zone (including queued delivery), in the GSM-7 alphabet (sms_text).

    No stamp is added when the sentence already states the event's local time
    ("went down at 14:44"): a second date line only costs a segment.
    """
    from app.services.sms_text import to_gsm7

    return to_gsm7(_stamped(message, timestamp, branding))


def _stamped(message: str, timestamp, branding=None) -> str:
    event_time = _as_utc(timestamp) or datetime.now(timezone.utc)
    if branding is not None:
        from app.services.regional_time import localize_text, timestamp_label
        message = localize_text(message, branding)
        stamp = timestamp_label(event_time, branding)
        if '{timestamp}' in message:
            return message.replace('{timestamp}', stamp)
        if (stamp in message or timestamp_label(event_time, branding, seconds=True) in message
                or branding.fmt_time(event_time) in message):
            return message
        return f'{message.rstrip()}\n{stamp}'
    stamp = event_time.strftime("%d %b %Y %H:%M UTC")
    if "{timestamp}" in message:
        return message.replace("{timestamp}", stamp)
    if any(rendered in message for rendered in (
        stamp,
        event_time.strftime("%Y-%m-%d %H:%M:%S UTC"),
        event_time.strftime("%H:%M UTC on %d %b %Y"),
    )):
        return message
    return f"{message.rstrip()}\n{stamp}"


def lifecycle_label(lifecycle: str, *, reminder_index: Optional[int] = None,
                    reminder_total: Optional[int] = None,
                    escalation_level: Optional[int] = None) -> str:
    """"New", "Reminder 2 of 3", "Escalated to level 2", "Changed", "Recovered"."""
    kind = normalize_lifecycle(lifecycle)
    if kind == "reminder":
        if reminder_index and reminder_total:
            return f"Reminder {int(reminder_index)} of {int(reminder_total)}"
        if reminder_index:
            return f"Reminder {int(reminder_index)}"
        return "Reminder"
    if kind == "escalated":
        return f"Escalated to level {int(escalation_level)}" if escalation_level else "Escalated"
    return {"new": "New", "changed": "Changed", "recovered": "Recovered"}[kind]


def lifecycle_tag(lifecycle: str, *, reminder_index: Optional[int] = None,
                  reminder_total: Optional[int] = None,
                  escalation_level: Optional[int] = None) -> str:
    """The compact subject form: "New", "Reminder 2/3", "Escalated L2"."""
    kind = normalize_lifecycle(lifecycle)
    if kind == "reminder":
        if reminder_index and reminder_total:
            return f"Reminder {int(reminder_index)}/{int(reminder_total)}"
        return f"Reminder {int(reminder_index)}" if reminder_index else "Reminder"
    if kind == "escalated":
        return f"Escalated L{int(escalation_level)}" if escalation_level else "Escalated"
    return {"new": "New", "changed": "Changed", "recovered": "Recovered"}[kind]


def incident_context(*, alert_id, first_seen, now, lifecycle: str,
                     reminder_index: int | None = None, reminder_total: int | None = None,
                     escalation_level: int | None = None) -> dict:
    """Incident identity and lifecycle keys for a notification ctx.

    Returns ``incident_ref`` ("INC-3f2a9c1d"), ``incident_id`` (the alert id
    as a string), ``first_seen`` (ISO 8601 UTC, "" when unknown),
    ``active_for`` (human duration from first seen to ``now``; on a recovery
    this is the total duration), ``lifecycle`` (one of :data:`LIFECYCLES`),
    ``lifecycle_label`` ("New", "Reminder 2 of 3", "Escalated to level 2",
    "Recovered") and ``lifecycle_tag`` (the subject form). email_render
    shows them in every alert email that carries them; the same keys are
    usable as template variables ({incident_ref}, {lifecycle_label}, ...).
    Aliases such as "trigger"/"recovery"/"escalation" are accepted;
    an unknown lifecycle raises ValueError.
    """
    kind = normalize_lifecycle(lifecycle)
    seen = _as_utc(first_seen)
    at = _as_utc(now) or datetime.now(timezone.utc)
    extras = dict(reminder_index=reminder_index, reminder_total=reminder_total,
                  escalation_level=escalation_level)
    return {
        "incident_ref": incident_ref(alert_id),
        "incident_id": "" if alert_id in (None, "") else str(alert_id),
        "first_seen": seen.isoformat() if seen else "",
        "active_for": duration_between(seen, at) if seen else "",
        "lifecycle": kind,
        "lifecycle_label": lifecycle_label(kind, **extras),
        "lifecycle_tag": lifecycle_tag(kind, **extras),
    }


# Status words a lifecycle tag makes redundant right after "[SEVERITY]":
# "[WARNING] [New] ALERT: ..." says the same thing twice.
_SUBJECT_REDUNDANT = {
    "new": ("ALERT: ",),
    "reminder": ("ALERT: ",),
    "escalated": ("ALERT: ",),
    "changed": ("ALERT: ",),
    "recovered": ("Resolved: ", "RESOLVED: "),
}


def incident_subject(subject: str, ctx: Optional[dict]) -> str:
    """Add the lifecycle tag and incident ref to an email subject.

    "[WARNING] ALERT: Memory high — srv-a" becomes
    "[WARNING] [New] Memory high — srv-a [INC-3f2a9c1d]": the severity stays
    first so existing inbox rules keep matching, the tag follows it, and the
    ref goes last. Idempotent; a ctx without incident keys leaves the subject
    unchanged. A subject the rule's author wrote keeps all of its words.
    """
    subject = subject or ""
    if not ctx:
        return subject
    tag = str(ctx.get("lifecycle_tag") or "").strip()
    ref = str(ctx.get("incident_ref") or "").strip()
    kind = str(ctx.get("lifecycle") or "").strip().lower()
    if not tag and not ref:
        return subject
    head, rest = "", subject
    if rest.startswith("[") and "]" in rest:
        close = rest.index("]") + 1
        head, rest = rest[:close], rest[close:].lstrip()
    if tag and f"[{tag}]" not in (head, rest[:len(tag) + 2]):
        for word in _SUBJECT_REDUNDANT.get(kind, ()):
            if rest.startswith(word):
                rest = rest[len(word):]
                break
        rest = f"[{tag}] {rest}".rstrip()
    out = f"{head} {rest}".strip() if head else rest
    if ref and f"[{ref}]" not in out:
        out = f"{out} [{ref}]".strip()
    return out


# ── Priority in subjects, incident links ─────────────────────────────────────

def priority_subject(subject: str, priority) -> str:
    """Put the priority tag after the leading severity tag:
    "[WARNING] [New] Memory high [INC-3f2a9c1d]" becomes
    "[WARNING] [P3] [New] Memory high [INC-3f2a9c1d]". Idempotent; a subject
    without a leading tag gets the priority first; no priority = unchanged."""
    from app.services.alert_priority import subject_tag

    subject = subject or ""
    tag = subject_tag(priority)
    if not tag or tag in subject:
        return subject
    if subject.startswith("[") and "]" in subject:
        close = subject.index("]") + 1
        return f"{subject[:close]} {tag} {subject[close:].lstrip()}".rstrip()
    return f"{tag} {subject}".rstrip()


# Top-level dashboard sections an alert action_url may point into; what
# precedes the first of them is the dashboard base URL.
_DASHBOARD_SECTIONS = ("/alerts", "/alert-rules", "/services", "/devices", "/servers", "/apm",
                       "/netflow", "/netpath", "/udt", "/sensors", "/network", "/maps")


def dashboard_base(action_url: Optional[str]) -> str:
    """The dashboard base of an absolute action URL ("" when it is not one)."""
    from urllib.parse import urlsplit

    url = str(action_url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    path = parts.path or ""
    cut = len(path)
    for section in _DASHBOARD_SECTIONS:
        i = path.find(section)
        while i >= 0:
            end = i + len(section)
            if end == len(path) or path[end] in "/?#":
                cut = min(cut, i)
                break
            i = path.find(section, i + 1)
    return f"{parts.scheme}://{parts.netloc}{path[:cut].rstrip('/')}"


def incident_links(ctx: Optional[dict]) -> tuple[str, str]:
    """("View incident" URL, "Acknowledge" URL) for an alert email.

    Explicit ``incident_url`` / ``ack_url`` win; otherwise they are built
    from the dashboard base of ``action_url`` and ``incident_id``:
    ``/alerts/<id>`` and ``/alerts/<id>?ack=1``. The acknowledge page needs a
    signed-in user and asks for an explicit confirmation — the link itself
    never changes anything (mail scanners follow links). ("", "") when
    neither can be known.
    """
    c = ctx or {}
    view = str(c.get("incident_url") or "").strip()
    ack = str(c.get("ack_url") or "").strip()
    if not view:
        base = dashboard_base(c.get("action_url"))
        aid = str(c.get("incident_id") or c.get("alert_id") or "").strip()
        if base and aid:
            view = f"{base}/alerts/{aid}"
    if view and not ack:
        ack = f"{view}{'&' if '?' in view else '?'}ack=1"
    return view, ack
