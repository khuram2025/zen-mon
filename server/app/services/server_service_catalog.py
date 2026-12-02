"""Server services across the estate: the catalog behind Inventory > Services and the service picker
of the alert rule editor.

Source: ``server_service_inventory`` (one row per server and service, written by the agent; Windows services,
or systemd services from Linux agents that collect them). Only each server's NEWEST snapshot counts: a
snapshot is written in one transaction, so its rows share one ``updated_at``, and a row older than the
server's newest by more than a few seconds is a service the agent no longer reports (the same rule as
``host_depth_metrics.load_service_snapshots``).

A service is grouped across servers by its name, ignoring case (``MSSQLSERVER`` on one server and
``mssqlserver`` on another are one service; the row shows the most common spelling). Windows per-user
service instances (``CDPUserSvc_4f3a1``) are grouped under their template name (``CDPUserSvc``) and marked
``per_user``: their names differ on every sign-in, so no alert rule can name them and the picker leaves
them out.

Classification (``classify``) is a fixed, ordered list of name patterns: the first pattern that matches
the service name or display name gives the category, otherwise ``other``. It only labels rows; nothing is
monitored, alerted or hidden because of it, except that the catalog leaves the operating system's own
services out unless asked (``include_os``), like the hidden software categories.

Scope: a tag-scoped caller sees only the servers its scope covers (``inventory_query._scope_pred``), in
both the catalog and the picker; a server out of scope never contributes a name, a count or a row. The
grouped table is cached per scope for 60 s (a few thousand names at most), every filter, sort and page is
Python over it.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import host_depth_metrics as hdm
from app.services import inventory_query as iq

# ── Classification ───────────────────────────────────────────────────────────

CATEGORY_LABELS: dict[str, str] = {
    "database": "Database",
    "web-server": "Web & application server",
    "directory": "Directory & identity",
    "security": "Security & endpoint protection",
    "backup": "Backup",
    "monitoring": "Monitoring & management agents",
    "virtualization": "Virtualisation & containers",
    "messaging": "Mail & messaging",
    "remote-access": "Remote access",
    "network": "Network services",
    "file-print": "File & print",
    "update": "Updates",
    "os-component": "Operating system",
    "other": "Other",
}
CATEGORIES = tuple(CATEGORY_LABELS)
# Shown only with include_os (they are on every server and drown the rest of the list).
HIDDEN_BY_DEFAULT = ("os-component",)


def _rx(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), re.IGNORECASE)


# Ordered: the first match wins, so the specific patterns come before the broad ones (``SQLWriter`` is the
# database's, ``VSS`` the backup's, ``Dnscache`` the operating system's before ``DNS`` the name server's).
# Patterns run over the service name and the display name separately; ``^...$`` patterns are exact names.
_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("os-component", _rx(r"^(dnscache|dhcp|lanmanworkstation|w32time|winmgmt|winrm|eventlog|rpcss|bits)$")),
    ("database", _rx(
        r"^mssql", r"^sqlserver", r"^sqlagent", r"^sqlbrowser$", r"^sqlwriter$", r"^sqltelemetry", r"^mssqlfdlauncher",
        r"^msolap", r"^reportserver", r"^ssisserver", r"^msdtsserver", r"sql server", r"^mysql", r"^mariadb",
        r"^postgres", r"postgresql", r"^oracle", r"^ora[a-z]*tns", r"^mongod", r"mongodb", r"^redis", r"^clickhouse",
        r"^elasticsearch", r"^opensearch", r"^cassandra", r"^influx", r"^memcached", r"^couchdb", r"^db2",
        r"^sybase", r"^firebird", r"^neo4j", r"^etcd$", r"^pgbouncer", r"^patroni")),
    ("web-server", _rx(
        r"^w3svc$", r"^iisadmin$", r"^was$", r"^apphostsvc$", r"^w3logsvc$", r"world wide web publishing",
        r"^nginx", r"^apache2?(@|$)", r"^apache ?(http|tomcat|\d)", r"^httpd", r"^tomcat", r"^php[0-9.]*-fpm", r"^jetty", r"^wildfly", r"^jboss",
        r"^aspnet_state$", r"^weblogic", r"^websphere", r"^gunicorn", r"^uwsgi", r"^caddy", r"^lighttpd", r"^iis\b", r"^pm2")),
    ("directory", _rx(
        r"^ntds$", r"^kdc$", r"^netlogon$", r"^adws$", r"^dfsr$", r"^ismserv$", r"^adfssrv$", r"^certsvc$",
        r"active directory", r"^slapd", r"^sssd", r"^krb5kdc", r"^kadmin", r"^winbind", r"^samba-ad-dc",
        r"^ias$", r"^freeradius", r"^radiusd", r"^ipa$", r"^dirsrv", r"^keycloak", r"^vault$")),
    ("security", _rx(
        r"^windefend$", r"^sense$", r"^msmpsvc$", r"^wdnissvc$", r"^mpssvc$", r"^securityhealthservice$",
        r"^wscsvc$", r"defender", r"^clam", r"^freshclam", r"falcon", r"^csfalcon", r"crowdstrike", r"sentinel",
        r"cylance", r"sophos", r"mcafee", r"^mfe", r"^ekrn$", r"\beset\b", r"symantec", r"^sepmasterservice",
        r"trend ?micro", r"^ds_agent", r"^ntrtscan", r"bitdefender", r"^epsecurityservice", r"kaspersky",
        r"^klnagent", r"^avp", r"^auditd", r"^fail2ban", r"^apparmor", r"^firewalld", r"^ufw$", r"^ossec",
        r"^wazuh", r"carbon ?black", r"^cbdefense", r"^qualys", r"^nessus", r"^osqueryd", r"^sysmon",
        r"^aide", r"^tanium", r"^cortex", r"^traps", r"^cyserver", r"^paloalto", r"^forti(client|edr|ems)",
        r"^ivanti", r"^bdesvc$", r"bitlocker", r"antivirus", r"anti-?malware", r"endpoint (protection|security)")),
    ("backup", _rx(
        r"^veeam", r"^vss$", r"^wbengine$", r"^swprv$", r"acronis", r"commvault", r"^gxcvd", r"^gxvss", r"netbackup",
        r"^bpinetd", r"^vnetd", r"arcserve", r"backup ?exec", r"^bacula", r"^bareos", r"^restic", r"^duplicati",
        r"cohesity", r"rubrik", r"^urbackup", r"^borg", r"\bbackup\b")),
    ("virtualization", _rx(
        r"^vmtools", r"^vmware", r"^open-vm-tools", r"^vmtoolsd", r"^vgauth", r"^vmms$", r"^vmcompute$", r"^vmic",
        r"hyper-v", r"^docker", r"^containerd", r"^kubelet", r"^k3s", r"^libvirt", r"^qemu-guest-agent",
        r"^xe-daemon", r"^xen", r"^spice-vdagent", r"^vboxservice", r"^hv[-_](kvp|vss|fcopy)", r"^waagent",
        r"^walinuxagent", r"^cloud-init", r"^cloud-config", r"^cloud-final", r"^podman", r"^crio", r"^google-guest",
        r"^ec2config", r"^amazonssmagent$", r"^ec2launch", r"^rdagent$", r"^windowsazure", r"^nutanix", r"^ngt")),
    ("monitoring", _rx(
        r"zenplus", r"^snmp", r"^zabbix", r"^nrpe", r"^nsclient", r"node[-_]exporter", r"windows[-_]exporter",
        r"^prometheus", r"^telegraf", r"^collectd", r"^datadog", r"^newrelic", r"splunk", r"^filebeat",
        r"^winlogbeat", r"^metricbeat", r"^auditbeat", r"^heartbeat-elastic", r"^elastic-agent", r"^nxlog",
        r"^fluent", r"^td-agent", r"^healthservice$", r"^ccmexec$", r"^smstsmgr$", r"^puppet", r"^chef-client",
        r"^salt-minion", r"^amazon-ssm-agent", r"^amazon-cloudwatch", r"^grafana", r"^alloy$", r"^vector$",
        r"^promtail", r"^checkmk", r"^cmk-agent", r"^icinga", r"^nagios", r"^prtg", r"^solarwinds", r"^manageengine",
        r"^ninjarmm", r"^ltservice", r"^ltsvcmon", r"^kaseya", r"^datto", r"^atera", r"^dynatrace", r"^oneagent",
        r"^appdynamics", r"^instana", r"monitoring agent")),
    ("messaging", _rx(
        r"^msexchange", r"exchange", r"^postfix", r"^sendmail", r"^exim", r"^dovecot", r"^smtpsvc$", r"^rabbitmq",
        r"^kafka", r"^zookeeper", r"^activemq", r"^artemis", r"^mosquitto", r"^msmq$", r"^nats", r"^opendkim",
        r"^amavis", r"^spamassassin", r"^cyrus", r"^zimbra", r"^hmailserver")),
    ("remote-access", _rx(
        r"^termservice$", r"^sessionenv$", r"^umrdpservice$", r"remote desktop", r"^sshd?$", r"^ssh@", r"^openssh",
        r"teamviewer", r"anydesk", r"vnc", r"^xrdp", r"screenconnect", r"splashtop", r"logmein", r"^tssdis$",
        r"^tscgateway", r"^rdms$", r"^tsgateway", r"^bomgar", r"^beyondtrust", r"rustdesk")),
    ("network", _rx(
        r"^dns$", r"^named$", r"^bind9?$", r"^unbound", r"^dnsmasq", r"^dhcpserver$", r"^dhcpd", r"^isc-dhcp",
        r"^kea-", r"^haproxy", r"^keepalived", r"^openvpn", r"^wg-quick", r"^wireguard", r"^strongswan", r"^ipsec",
        r"^remoteaccess$", r"^squid", r"^ntpd?$", r"^chronyd?$", r"^ntpsec", r"^systemd-timesyncd", r"^frr",
        r"^bird", r"^quagga", r"^radvd", r"^nps$", r"^wins$", r"^ipam", r"^envoy", r"^traefik", r"^varnish", r"^zerotier")),
    ("file-print", _rx(
        r"^lanmanserver$", r"^smbd?$", r"^nmbd", r"^samba$", r"^nfs", r"^rpcbind", r"^spooler$", r"^cups",
        r"^dfs$", r"^vsftpd", r"^proftpd", r"^pure-ftpd", r"^ftpsvc$", r"^msftpsvc$", r"^rsync", r"^srmsvc$",
        r"^srmreports$", r"^fsrm", r"^filezilla", r"^minio", r"^ceph", r"^glusterd", r"^iscsi(d|target)",
        r"^msiscsi$", r"^printnotify$")),
    ("update", _rx(
        r"^wuauserv$", r"^usosvc$", r"^waasmedicsvc$", r"^trustedinstaller$", r"^gupdatem?$", r"^googleupdater",
        r"^edgeupdatem?$", r"^microsoftedgeelevationservice$", r"^googlechromeelevationservice$", r"^mozillamaintenance$", r"^adobearmservice$",
        r"^unattended-upgrades", r"^packagekit", r"^apt-daily", r"^dnf-automatic", r"^dnf-makecache", r"^yum-cron",
        r"^wsusservice$", r"^wsuscertserver$", r"update service", r"\bupdater?\b")),
    ("os-component", _rx(
        r"^systemd-", r"^dbus", r"^cron(d)?$", r"^anacron", r"^atd$", r"^udev", r"^getty@", r"^serial-getty@",
        r"^polkit", r"^rsyslog", r"^syslog", r"^irqbalance", r"^tuned", r"^lvm2", r"^multipathd", r"^accounts-daemon",
        r"^snapd", r"^modemmanager", r"^networkmanager", r"^network(ing)?$", r"^wpa_supplicant", r"^avahi",
        r"^bluetooth", r"^rtkit", r"^udisks2", r"^upower", r"^thermald", r"^smartd", r"^mdmonitor", r"^kdump",
        r"^plymouth", r"^rc-local", r"^console-", r"^keyboard-setup", r"^kmod", r"^setvtrgb", r"^ufw-?init",
        r"^user@", r"^user-runtime-dir@", r"^emergency$", r"^rescue$", r"^apport", r"^whoopsie", r"^motd",
        r"^e2scrub", r"^fstrim", r"^logrotate", r"^man-db", r"^mdadm", r"^open-iscsi",
        r"^gdm", r"^lightdm", r"^display-manager", r"^colord", r"^cups-browsed", r"^firewall$",
        r"^sysstat", r"^atop", r"^acpid", r"^microcode", r"^selinux", r"^blk-availability",
        r"^import-state", r"^dracut", r"^nis-domainname", r"^loadmodules", r"^ldconfig", r"^initrd",
        # Windows built-in services (service names).
        r"^(aelookupsvc|ajrouter|alg|appidsvc|appinfo|appmgmt|appreadiness|appxsvc|audioendpointbuilder|audiosrv|"
        r"axinstsv|bfe|brokerinfrastructure|browser|bthavctpsvc|bthserv|camsvc|cdpsvc|certpropsvc|clipsvc|"
        r"comsysapp|coremessagingregistrar|cryptsvc|cscservice|dcomlaunch|defragsvc|deviceassociationservice|"
        r"deviceinstall|devquerybroker|diagtrack|diagsvc|dmenrollmentsvc|dmwappushservice|dot3svc|dps|dsmsvc|"
        r"dssvc|eaphost|efs|embeddedmode|entappsvc|eventsystem|fdphost|fdrespub|fhsvc|fontcache|fontcache3\.0\.0\.0|"
        r"frameserver|gpsvc|graphicsperfsvc|hidserv|hvhost|icssvc|ikeext|installservice|iphlpsvc|keyiso|"
        r"ktmrm|lfsvc|licensemanager|lltdsvc|lmhosts|lsm|lxpsvc|mapsbroker|mmcss|msdtc|msiserver|ncasvc|ncbservice|"
        r"ncdautosetup|netman|netprofm|netsetupsvc|nettcpportsharing|ngcctnrsvc|ngcsvc|nlasvc|nsi|pcasvc|perfhost|"
        r"phonesvc|pimindexmaintenancesvc|pla|plugplay|policyagent|power|printworkflowusersvc|profsvc|"
        r"pushtoinstall|qwave|rasauto|rasman|remoteregistry|retaildemo|rmsvc|rpceptmapper|rpclocator|samss|"
        r"scardsvr|scdeviceenum|schedule|scpolicysvc|seclogon|semgrsvc|sens|sensordataservice|sensorservice|"
        r"sensrsvc|sgrmbroker|sharedaccess|shellhwdetection|shpamsvc|smphost|smsrouter|snmptrap|sppsvc|ssdpsrv|"
        r"ssh-agent|sstpsvc|staterepository|stisvc|storsvc|svsvc|swprv|sysmain|systemeventsbroker|tabletinputservice|"
        r"tapisrv|themes|tieringengineservice|timebrokersvc|tokenbroker|trkwks|troubleshootingsvc|tzautoupdate|"
        r"ualsvc|upnphost|uevagentservice|usermanager|vaultsvc|vds|vmicguestinterface|w32tm|wbiosrvc|wcmsvc|wcncsvc|"
        r"wdiservicehost|wdisystemhost|wecsvc|wephostsvc|wercplsupport|wersvc|wiarpc|winhttpautoproxysvc|wisvc|"
        r"wlansvc|wlidsvc|wmiapsrv|wmpnetworksvc|workfolderssvc|wpdbusenum|wpnservice|wsearch|wsservice|xblauthmanager|"
        r"xblgamesave|xboxgipsvc|xboxnetapisvc|cdpusersvc|"
        r"onesyncsvc|unistoresvc|userdatasvc|wpnuserservice|messagingservice|pimindexmaintenancesvc|"
        r"bcastdvruserservice|bluetoothuserservice|captureservice|cbdhsvc|consentuxusersvc|credentialenrollmentmanagerusersvc|"
        r"deviceassociationbrokersvc|devicepickerusersvc|devicesflowusersvc|udkusersvc|webclient|wmansvc|"
        r"autotimesvc|displayenhancementservice|appvclient|"
        r"diagnosticshub\.standardcollector\.service|"
        r"spectrum|perceptionsimulation|sharedrealitysvc|mixedrealityopenxrsvc|walletservice|wfdsconmgrsvc|"
        r"wpcmonsvc|wlpasvc|wmansvc|cloudidsvc|dusmsvc|dispbrokerdesktopsvc|dialogblockingservice|"
        r"vacsvc|webthreatdefsvc|webthreatdefusersvc|"
        r"cimfs|whesvc|hns|nvagent|kpssvc|kdssvc|"
        # Added in Windows 11 24H2 / Server 2025 and recent cumulative updates (seen on real appliances).
        r"adpsvc|assignedaccessmanagersvc|dcsvc|dosvc|gameinputsvc|hgclientservice|hpatchmon|inventorysvc|"
        r"ipxlatcfgsvc|localkdc|mcmsvc|mcpmanagementservice|naturalauthentication|peerdistsvc|"
        r"printdeviceconfigurationservice|printscanbrokerservice|refsdedupsvc|rsopprov|sacsvr|"
        r"textinputmanagementservice|warpjitsvc|wsaifabricsvc|wwansvc|zthelper)$",
        r"^microsoft ", r"^windows ")),
)

# Per-user service instances: "<template>_<locally unique hex suffix>" (Windows 10 / Server 2016 and later).
_PER_USER = re.compile(r"^(?P<base>.+?)_[0-9a-f]{4,8}$", re.IGNORECASE)


def per_user_template(name: str) -> Optional[str]:
    """The template name of a Windows per-user service instance (``CDPUserSvc_4f3a1`` -> ``CDPUserSvc``), else None."""
    m = _PER_USER.match(name or "")
    if not m:
        return None
    base = m.group("base")
    # A real per-user template name ends in "Svc", "Service" or "UserSvc"; anything else ("Agent_2023") is a name.
    return base if re.search(r"(svc|service)$", base, re.IGNORECASE) else None


def classify(name: str, display_name: Optional[str] = None) -> str:
    """The category of a service from its name and display name (first matching pattern), else ``other``."""
    candidates = [c for c in ((name or "").strip(), (display_name or "").strip()) if c]
    for category, pattern in _RULES:
        if any(pattern.search(c) for c in candidates):
            return category
    return "other"


# ── States ───────────────────────────────────────────────────────────────────

# The states counted as stopped. A Linux oneshot job that finished ("exited") or a unit whose start
# conditions were not met ("skipped") is "other": not running, but never an automatic service that stopped.
# A "Service stopped" rule that names one explicitly still fires on them (host_alert_service).
STOPPED_STATES = ("stopped", "stop_pending", "dead", "failed")


def state_class(state: Optional[str]) -> str:
    """running / stopped / other for a reported state."""
    s = (state or "").strip().lower()
    if s == "running":
        return "running"
    if s in STOPPED_STATES:
        return "stopped"
    return "other"


def start_class(start_mode: Optional[str]) -> str:
    """automatic / manual / disabled / other for a reported start mode (Windows: Auto, Manual, Disabled;
    systemd agents report enabled/disabled/static)."""
    s = (start_mode or "").strip().lower()
    if s in ("auto", "automatic", "enabled", "boot", "system"):
        return "automatic"
    if s in ("manual", "demand", "static", "indirect"):
        return "manual"
    if s in ("disabled", "masked"):
        return "disabled"
    return "other"


# ── The grouped table ────────────────────────────────────────────────────────

@dataclass
class ServiceRow:
    key: str                         # lower-case name (template name for per-user services)
    name: str                        # most common spelling
    display_name: Optional[str]
    description: Optional[str]
    category: str
    per_user: bool
    platforms: list[str]
    servers: int = 0
    running: int = 0
    stopped: int = 0
    other_state: int = 0
    automatic: int = 0
    auto_stopped: int = 0            # automatic start, stopped now
    last_seen: Optional[datetime] = None
    rules: int = 0                   # enabled "Service stopped" rules that name it

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "name": self.name, "display_name": self.display_name, "description": self.description,
            "category": self.category, "category_label": CATEGORY_LABELS[self.category], "per_user": self.per_user,
            "platforms": self.platforms, "servers": self.servers, "running": self.running, "stopped": self.stopped,
            "other_state": self.other_state, "automatic": self.automatic, "auto_stopped": self.auto_stopped,
            "last_seen": self.last_seen, "rules": self.rules,
        }


@dataclass
class _Table:
    rows: list[ServiceRow]
    servers_reporting: int
    built_at: float
    by_key: dict[str, ServiceRow] = field(default_factory=dict)


_CACHE: dict[tuple, _Table] = {}
_TTL_S = 60.0

# Each server's newest snapshot, restricted to the scope, with the server's platform.
_SNAPSHOT_SQL = """
    WITH latest AS (
        SELECT server_id, max(updated_at) AS at FROM server_service_inventory GROUP BY server_id
    )
    SELECT i.server_id, i.service_name, i.display_name, i.description, i.state, i.start_mode, i.updated_at,
           COALESCE(s.os_type, 'unknown') AS os_type
      FROM server_service_inventory i
      JOIN latest l ON l.server_id = i.server_id AND i.updated_at >= l.at - interval '5 seconds'
      JOIN servers s ON s.id = i.server_id
     WHERE {scope}
"""


async def _rule_counts(db: AsyncSession) -> dict[str, int]:
    """{lower service name: enabled single-condition "Service stopped" rules naming it}."""
    rows = await iq._run(db, "SELECT target FROM alert_rules WHERE metric = 'host_service_down' AND enabled "
                             "AND condition_tree IS NULL AND target IS NOT NULL", {})
    counts: dict[str, int] = {}
    for r in rows:
        for name in hdm.service_targets(r["target"]):
            counts[name.lower()] = counts.get(name.lower(), 0) + 1
    return counts


def _most_common(values: dict[str, int]) -> Optional[str]:
    if not values:
        return None
    return sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def build_rows(snapshot: Sequence[Any], rule_counts: dict[str, int]) -> tuple[list[ServiceRow], int]:
    """Group snapshot rows (mappings with server_id, service_name, display_name, description, state,
    start_mode, updated_at, os_type) by service. Returns (rows, servers reporting).

    A per-user family (``CDPUserSvc_4f3a1``, ``CDPUserSvc_9b2c7``) is one row keyed by its template; the
    template service itself (``CDPUserSvc``, which Windows lists as stopped) is left out of the family's
    counts, so a family never reads as a stopped automatic service."""
    families = {t.lower() for t in (per_user_template((r["service_name"] or "").strip()) for r in snapshot) if t}
    groups: dict[str, dict[str, Any]] = {}
    reporting: set[Any] = set()
    for r in snapshot:
        raw = (r["service_name"] or "").strip()
        if not raw:
            continue
        reporting.add(r["server_id"])
        template = per_user_template(raw)
        if template is None and raw.lower() in families:
            continue            # the family's template row
        key = (template or raw).lower()
        g = groups.setdefault(key, {"names": {}, "displays": {}, "description": None, "per_user": template is not None,
                                    "platforms": set(), "servers": set(), "running": set(), "stopped": set(),
                                    "other": set(), "automatic": set(), "auto_stopped": set(), "last": None})
        spelling = template or raw
        g["names"][spelling] = g["names"].get(spelling, 0) + 1
        if r["display_name"]:
            display = str(r["display_name"])
            if template is not None:
                display = re.sub(r"_[0-9a-f]{4,8}$", "", display, flags=re.IGNORECASE)
            g["displays"][display] = g["displays"].get(display, 0) + 1
        if not g["description"] and r["description"]:
            g["description"] = str(r["description"])[:500]
        g["platforms"].add(str(r["os_type"] or "unknown"))
        sid = r["server_id"]
        g["servers"].add(sid)
        sc = state_class(r["state"])
        g[{"running": "running", "stopped": "stopped"}.get(sc, "other")].add(sid)
        if start_class(r["start_mode"]) == "automatic":
            g["automatic"].add(sid)
            if sc == "stopped":
                g["auto_stopped"].add(sid)
        at = r["updated_at"]
        if at is not None and (g["last"] is None or at > g["last"]):
            g["last"] = at
    out: list[ServiceRow] = []
    for key, g in groups.items():
        name = _most_common(g["names"]) or key
        display = _most_common(g["displays"])
        out.append(ServiceRow(
            key=key, name=name, display_name=display, description=g["description"],
            category="os-component" if g["per_user"] else classify(name, display), per_user=g["per_user"],
            platforms=sorted(g["platforms"]), servers=len(g["servers"]), running=len(g["running"]),
            stopped=len(g["stopped"]), other_state=len(g["other"]), automatic=len(g["automatic"]),
            auto_stopped=len(g["auto_stopped"]), last_seen=g["last"],
            rules=0 if g["per_user"] else rule_counts.get(key, 0),
        ))
    out.sort(key=lambda r: r.key)
    return out, len(reporting)


def _scope_key(scope: Optional[Sequence[str]]) -> tuple:
    return ("scoped", tuple(sorted(scope))) if scope is not None else ("all",)


def clear_cache() -> None:
    _CACHE.clear()


async def _table(db: AsyncSession, scope: Optional[Sequence[str]]) -> _Table:
    key = _scope_key(scope)
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit is not None and now - hit.built_at < _TTL_S:
        return hit
    for k in [k for k, t in _CACHE.items() if now - t.built_at >= _TTL_S]:
        _CACHE.pop(k, None)
    await iq._tune(db)
    snapshot = await iq._run(db, _SNAPSHOT_SQL.format(scope=iq._scope_pred("s.tags", scope)), iq._scope_params(scope))
    rows, reporting = build_rows(snapshot, await _rule_counts(db))
    table = _Table(rows=rows, servers_reporting=reporting, built_at=now, by_key={r.key: r for r in rows})
    _CACHE[key] = table
    return table


# ── Catalog ──────────────────────────────────────────────────────────────────

SORTS = ("name", "display_name", "category", "servers", "running", "stopped", "auto_stopped", "rules")
STATES = ("running", "stopped", "auto_stopped")
PLATFORMS = ("windows", "linux", "other")


def _platform_of(os_type: str) -> str:
    return os_type if os_type in ("windows", "linux") else "other"


def _matches_q(r: ServiceRow, words: list[str]) -> bool:
    hay = " ".join(x for x in (r.name, r.display_name or "", r.description or "", CATEGORY_LABELS[r.category]) if x).lower()
    return all(w in hay for w in words)


def _sort_value(r: ServiceRow, sort: str):
    if sort == "name":
        return (r.name.lower(),)
    if sort == "display_name":
        return ((r.display_name or r.name).lower(),)
    if sort == "category":
        return (CATEGORY_LABELS[r.category].lower(), r.name.lower())
    return (getattr(r, sort), r.name.lower())


def _filter(rows: Sequence[ServiceRow], *, q: Optional[str], category: Sequence[str], platform: Optional[str],
            state: Optional[str], include_os: bool, unwatched_only: bool = False) -> tuple[list[ServiceRow], int]:
    """(matching rows, rows left out only because their category is hidden by default)."""
    words = [w for w in (q or "").lower().split() if w]
    cats = set(category)
    out: list[ServiceRow] = []
    hidden = 0
    for r in rows:
        if words and not _matches_q(r, words):
            continue
        if cats and r.category not in cats:
            continue
        if platform and not any(_platform_of(p) == platform for p in r.platforms):
            continue
        if state == "running" and not r.running:
            continue
        if state == "stopped" and not r.stopped:
            continue
        if state == "auto_stopped" and not r.auto_stopped:
            continue
        if unwatched_only and r.rules:
            continue
        if not include_os and not cats and r.category in HIDDEN_BY_DEFAULT:
            hidden += 1
            continue
        out.append(r)
    return out, hidden


def _validate(category: Sequence[str], platform: Optional[str], state: Optional[str], sort: str) -> None:
    for c in category:
        if c not in CATEGORY_LABELS:
            raise iq.InvalidFilter(f"Unknown category {c!r}; expected one of {', '.join(CATEGORIES)}")
    if platform is not None and platform not in PLATFORMS:
        raise iq.InvalidFilter(f"platform must be one of {', '.join(PLATFORMS)}")
    if state is not None and state not in STATES:
        raise iq.InvalidFilter(f"state must be one of {', '.join(STATES)}")
    if sort not in SORTS:
        raise iq.InvalidFilter(f"sort must be one of {', '.join(SORTS)}")


async def catalog(db: AsyncSession, *, scope: Optional[Sequence[str]], q: Optional[str] = None,
                  category: Sequence[str] = (), platform: Optional[str] = None, state: Optional[str] = None,
                  include_os: bool = False, sort: str = "servers", order: str = "desc", page: int = 1,
                  page_size: int = iq.DEFAULT_PAGE_SIZE) -> dict[str, Any]:
    """One page of services with the category facet (counts over every filter but the category)."""
    _validate(category, platform, state, sort)
    table = await _table(db, scope)
    rows, hidden = _filter(table.rows, q=q, category=category, platform=platform, state=state, include_os=include_os)
    facet_rows, _ = _filter(table.rows, q=q, category=(), platform=platform, state=state, include_os=True)
    facet: dict[str, int] = {}
    for r in facet_rows:
        facet[r.category] = facet.get(r.category, 0) + 1
    rows.sort(key=lambda r: _sort_value(r, sort), reverse=(order == "desc"))
    if sort not in ("name", "display_name", "category"):
        # Ties stay A to Z whatever the direction.
        rows.sort(key=lambda r: r.name.lower())
        rows.sort(key=lambda r: getattr(r, sort), reverse=(order == "desc"))
    start = (page - 1) * page_size
    return {
        "items": [r.as_dict() for r in rows[start:start + page_size]],
        "total": len(rows), "page": page, "page_size": page_size,
        "hidden_os": hidden,
        "categories": [{"key": c, "label": CATEGORY_LABELS[c], "count": facet.get(c, 0)} for c in CATEGORIES],
        "servers_reporting": table.servers_reporting,
        "totals": {
            "services": len(table.rows),
            "stopped_automatic": sum(1 for r in table.rows if r.auto_stopped),
            "watched": sum(1 for r in table.rows if r.rules),
        },
        "scope": {"restricted": scope is not None, "tags": list(scope or [])},
    }


SERVER_SORTS = ("server", "state", "start_mode", "updated_at")


async def servers_of(db: AsyncSession, name: str, *, scope: Optional[Sequence[str]], state: Optional[str] = None,
                     q: Optional[str] = None, sort: str = "server", order: str = "asc", page: int = 1,
                     page_size: int = iq.DEFAULT_PAGE_SIZE) -> Optional[dict[str, Any]]:
    """The servers that report one service (by name ignoring case; a per-user template lists its instances).
    None when no server in the scope reports it."""
    if state is not None and state not in ("running", "stopped", "auto_stopped"):
        raise iq.InvalidFilter("state must be one of running, stopped, auto_stopped")
    if sort not in SERVER_SORTS:
        raise iq.InvalidFilter(f"sort must be one of {', '.join(SERVER_SORTS)}")
    key = (name or "").strip().lower()
    if not key:
        return None
    await iq._tune(db)
    params = {**iq._scope_params(scope), "key": key, "pattern": re.escape(key) + r"_[0-9a-f]{4,8}$"}
    rows = await iq._run(db, f"""
        WITH latest AS (
            SELECT server_id, max(updated_at) AS at FROM server_service_inventory GROUP BY server_id
        )
        SELECT s.id AS server_id, COALESCE(NULLIF(s.display_name, ''), s.hostname, s.id::text) AS server_name,
               s.primary_ip::text AS ip_address, COALESCE(s.os_type, 'unknown') AS os_type, s.os_name,
               i.service_name, i.display_name, i.state, i.start_mode, i.pid, i.updated_at
          FROM server_service_inventory i
          JOIN latest l ON l.server_id = i.server_id AND i.updated_at >= l.at - interval '5 seconds'
          JOIN servers s ON s.id = i.server_id
         WHERE (lower(i.service_name) = :key OR lower(i.service_name) ~ :pattern)
           AND {iq._scope_pred('s.tags', scope)}
    """, params)
    if not rows:
        return None
    items = []
    for r in rows:
        sc, mode = state_class(r["state"]), start_class(r["start_mode"])
        if state == "running" and sc != "running":
            continue
        if state == "stopped" and sc != "stopped":
            continue
        if state == "auto_stopped" and not (sc == "stopped" and mode == "automatic"):
            continue
        if q:
            hay = f"{r['server_name']} {r['ip_address'] or ''} {r['service_name']}".lower()
            if not all(w in hay for w in q.lower().split()):
                continue
        items.append({**dict(r), "server_id": str(r["server_id"]), "state_class": sc, "start_class": mode})
    keyf = {
        "server": lambda x: (x["server_name"] or "").lower(),
        "state": lambda x: ((x["state"] or "").lower(), (x["server_name"] or "").lower()),
        "start_mode": lambda x: ((x["start_mode"] or "").lower(), (x["server_name"] or "").lower()),
        "updated_at": lambda x: (x["updated_at"] is None, x["updated_at"] or datetime.min),
    }[sort]
    items.sort(key=keyf, reverse=(order == "desc"))
    start = (page - 1) * page_size
    head = rows[0]
    template = per_user_template(head["service_name"])
    return {
        "name": template or head["service_name"], "display_name": head["display_name"],
        "category": "os-component" if template else classify(head["service_name"], head["display_name"]),
        "items": items[start:start + page_size], "total": len(items), "page": page, "page_size": page_size,
    }


# ── The alert rule picker ────────────────────────────────────────────────────

PICKER_LIMIT_MAX = 200


async def picker(db: AsyncSession, *, scope: Optional[Sequence[str]], q: Optional[str] = None,
                 server_id: Optional[str] = None, limit: int = 50) -> dict[str, Any]:
    """Service names for the "Service stopped" rule editor: every service a visible server reports (or only
    the one server's), most widespread first, per-user instances left out. ``total`` counts every match."""
    if server_id is not None:
        snapshot = await iq._run(db, _SNAPSHOT_SQL.format(scope=f"{iq._scope_pred('s.tags', scope)} AND s.id = CAST(:sid AS uuid)"),
                                 {**iq._scope_params(scope), "sid": server_id})
        rows, _ = build_rows(snapshot, {})
    else:
        rows = (await _table(db, scope)).rows
    words = [w for w in (q or "").lower().split() if w]
    found = [r for r in rows if not r.per_user and (not words or _matches_q(r, words))]
    # Exact name first, then names that start with the text, then the most widespread.
    text = (q or "").strip().lower()
    found.sort(key=lambda r: (r.key != text, not r.key.startswith(text) if text else False, -r.servers, r.key))
    return {
        "items": [{"name": r.name, "display_name": r.display_name, "category": r.category,
                   "category_label": CATEGORY_LABELS[r.category], "servers": r.servers, "stopped": r.stopped,
                   "platforms": r.platforms} for r in found[:limit]],
        "total": len(found),
    }
