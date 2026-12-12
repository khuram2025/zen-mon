"""Hosts without an agent (NemesIIS response plan, Phase 1 part 4; docs/hosts-without-agent.md).

ZenPlus cannot report on a server it has never seen, but other sources it
already reads see hosts too. This module compares them with the servers that
have an agent and returns a review list of possible gaps:

* virtual machines in the virtualisation connectors' latest snapshots
  (powered-off VMs are counted, not listed);
* discovery scan results classified as server-like (``is_server_like``),
  newest result per address within ``DISCOVERY_DAYS``;
* Device Tracker endpoints classified as servers and seen within
  ``DEVICE_TRACKER_DAYS``, and the domain controllers Device Tracker reads;
* the inventory itself: servers with no agent (or only revoked ones) and
  devices of a server-category type that no server row links to.

Sightings are merged into hosts by short name (first DNS label, lower case),
else by address. A host is *covered* when one of its names matches a server
with an agent, or, for a host known only by address, when that address does.
A named host whose address belongs to an agent server under another name is a
*conflict* and stays on the list. The rest is *in inventory without an agent*
or *not in inventory*.

Name matching is approximate, so nothing is ever created from this list and no
licence node is consumed. An operator records that a listed host needs no
agent with a review (``agent_gap_reviews``, migrate-225), keyed by a name or an
address; a review applies to every host with that name or address.

The list spans every source, so only users without a visibility scope may read
it (the API refuses scoped users).
"""
from __future__ import annotations

import ipaddress
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.discovery_rules.facts import is_server_like

DISCOVERY_DAYS = 30
DEVICE_TRACKER_DAYS = 7
VM_STALE_HOURS = 24
MAX_SOURCE_ROWS = 20000          # per source query; a larger estate is reported as truncated
MAX_ITEMS = 5000

SOURCES = {
    "inventory": "ZenPlus inventory",
    "vm": "Virtual machines",
    "discovery": "Discovery scans",
    "device_tracker": "Device Tracker",
}
SIGHTING_LABELS = {
    "inventory_server": "Server without an agent",
    "inventory_device": "Server device without a server",
    "vm": "Virtual machine",
    "discovery": "Discovery scan",
    "device_tracker": "Device Tracker endpoint",
    "domain_controller": "Domain controller (Device Tracker)",
}
SIGHTING_SOURCE = {"inventory_server": "inventory", "inventory_device": "inventory", "vm": "vm",
                   "discovery": "discovery", "device_tracker": "device_tracker",
                   "domain_controller": "device_tracker"}

VERDICTS = ("conflict", "not_in_inventory", "no_agent")
VERDICT_LABELS = {
    "conflict": "Address used by an agent server under another name",
    "not_in_inventory": "Not in ZenPlus",
    "no_agent": "In ZenPlus without an agent",
}
REVIEW_REASONS = {
    "not_a_server": "Not a server",
    "agent_not_possible": "An agent cannot be installed (appliance or unsupported system)",
    "monitored_otherwise": "Monitored without an agent on purpose",
    "decommissioned": "Decommissioned",
    "other": "Other",
}
NOTE_MAX = 500

KEY_RE = re.compile(r"^(name:[a-z0-9][a-z0-9_-]{0,62}|ip:[0-9a-f.:]{2,45})$")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_POWERED_OFF = {"poweredoff", "off", "suspended", "paused", "saved", "stopped"}


# ── Identity ────────────────────────────────────────────────────────────────

def address(value: Any) -> Optional[str]:
    """A usable host address in canonical text, or None (loopback, link-local, unspecified)."""
    if value in (None, ""):
        return None
    try:
        ip = ipaddress.ip_address(str(value).strip().split("/")[0].split("%")[0])
    except ValueError:
        return None
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return None
    return str(ip)


def short_name(value: Any) -> Optional[str]:
    """The comparable form of a host name: first DNS label, lower case.

    ``HQ-CRMFE01.corp.example`` → ``hq-crmfe01``; ``CORP\\HQ-CRMFE01$`` →
    ``hq-crmfe01``; ``HQ-CRMFE01 (CRM frontend)`` → ``hq-crmfe01``. An address
    or anything that does not look like a host name gives None.
    """
    if value in (None, ""):
        return None
    v = str(value).strip().lower()
    if not v or _is_ip_text(v):
        return None
    v = v.split()[0].split("(")[0].split("\\")[-1].rstrip("$").split(".")[0]
    return v if _NAME_RE.fullmatch(v) else None


def _is_ip_text(v: str) -> bool:
    try:
        ipaddress.ip_address(v.split("/")[0])
        return True
    except ValueError:
        return False


def _names(*values: Any) -> list[str]:
    out: list[str] = []
    for v in values:
        n = short_name(v)
        if n and n not in out:
            out.append(n)
    return out


def _addresses(values: Iterable[Any]) -> list[str]:
    out: list[str] = []
    for v in values:
        a = address(v)
        if a and a not in out:
            out.append(a)
    return out


def _aware(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def sighting(kind: str, *, name: Any, names: list[str], ips: list[str], seen_at: Any = None,
             origin: Optional[str] = None, os: Any = None, detail: Optional[str] = None,
             ref: Optional[dict] = None, inventory: Optional[dict] = None) -> dict:
    return {"kind": kind, "source": SIGHTING_SOURCE[kind], "label": SIGHTING_LABELS[kind],
            "name": (str(name).strip()[:255] if name not in (None, "") else None),
            "names": names, "ips": ips, "seen_at": _aware(seen_at), "origin": origin,
            "os": (str(os).strip()[:150] or None) if os else None, "detail": detail,
            "ref": ref, "inventory": inventory}


# ── Agent servers ───────────────────────────────────────────────────────────

def agent_index(rows: Iterable[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """(name → server, address → server) for servers with an agent that is not revoked."""
    by_name: dict[str, dict] = {}
    by_ip: dict[str, dict] = {}
    for r in rows:
        server = {"id": str(r["server_id"]), "name": r.get("server_name") or r.get("hostname") or ""}
        for n in _names(r.get("hostname"), r.get("display_name"), r.get("fqdn"), r.get("agent_hostname"),
                        r.get("device_hostname")):
            by_name.setdefault(n, server)
        for a in _addresses((r.get("primary_ip"), r.get("agent_ip"), r.get("device_ip"))):
            by_ip.setdefault(a, server)
    return by_name, by_ip


# ── Merge and judge ─────────────────────────────────────────────────────────

def merge(sightings: Iterable[dict]) -> list[dict]:
    """Group sightings into hosts: by any shared short name; a sighting with no
    name joins the host that already has its address. Sightings with neither
    are dropped (nothing to compare)."""
    hosts: list[dict] = []
    by_name: dict[str, dict] = {}
    by_ip: dict[str, dict] = {}
    for s in sightings:
        host = next((by_name[n] for n in s["names"] if n in by_name), None)
        if host is None and not s["names"]:
            host = next((by_ip[a] for a in s["ips"] if a in by_ip), None)
        if host is None:
            if not s["names"] and not s["ips"]:
                continue
            host = {"names": [], "ips": [], "sightings": []}
            hosts.append(host)
        host["sightings"].append(s)
        for n in s["names"]:
            if n not in host["names"]:
                host["names"].append(n)
            by_name.setdefault(n, host)
        for a in s["ips"]:
            if a not in host["ips"]:
                host["ips"].append(a)
            by_ip.setdefault(a, host)
    return hosts


def host_keys(host: dict) -> list[str]:
    return [f"name:{n}" for n in host["names"]] + [f"ip:{a}" for a in host["ips"]]


def judge(host: dict, agents_by_name: dict, agents_by_ip: dict) -> tuple[str, Optional[dict]]:
    """('covered' | 'conflict' | 'no_agent' | 'not_in_inventory', the agent server involved)."""
    for n in host["names"]:
        if n in agents_by_name:
            return "covered", agents_by_name[n]
    by_ip = next((agents_by_ip[a] for a in host["ips"] if a in agents_by_ip), None)
    if by_ip is not None:
        return ("conflict", by_ip) if host["names"] else ("covered", by_ip)
    if any(s["inventory"] for s in host["sightings"]):
        return "no_agent", None
    return "not_in_inventory", None


def _display_name(host: dict) -> str:
    for kind in ("inventory_server", "inventory_device", "domain_controller", "device_tracker", "discovery", "vm"):
        for s in host["sightings"]:
            if s["kind"] == kind and s["name"]:
                return s["name"]
    return host["names"][0] if host["names"] else host["ips"][0]


def _review_for(host: dict, reviews: dict[str, dict]) -> Optional[dict]:
    for k in host_keys(host):
        if k in reviews:
            return {**reviews[k], "key": k}
    return None


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def build(sightings: list[dict], agent_rows: list[dict], reviews: dict[str, dict]) -> dict:
    """The review list from sightings, agent servers and recorded reviews (pure; the API adds sources)."""
    agents_by_name, agents_by_ip = agent_index(agent_rows)
    covered = 0
    items: list[dict] = []
    for host in merge(sightings):
        verdict, agent = judge(host, agents_by_name, agents_by_ip)
        if verdict == "covered":
            covered += 1
            continue
        inv = next((s["inventory"] for s in host["sightings"] if s["inventory"]), None)
        seen = [s["seen_at"] for s in host["sightings"] if s["seen_at"]]
        os_name = next((s["os"] for s in host["sightings"] if s["os"]), None)
        items.append({
            "key": host_keys(host)[0],
            "name": _display_name(host),
            "names": host["names"], "ips": host["ips"], "os": os_name,
            "verdict": verdict, "verdict_label": VERDICT_LABELS[verdict],
            "agent_server": agent if verdict == "conflict" else None,
            "inventory": inv,
            "sources": sorted({s["source"] for s in host["sightings"]}),
            "sightings": [{"kind": s["kind"], "label": s["label"], "name": s["name"], "ips": s["ips"],
                           "seen_at": _iso(s["seen_at"]), "origin": s["origin"], "os": s["os"],
                           "detail": s["detail"], "ref": s["ref"]} for s in host["sightings"]],
            "last_seen": _iso(max(seen)) if seen else None,
            "review": _review_for(host, reviews),
        })
    order = {v: i for i, v in enumerate(VERDICTS)}
    items.sort(key=lambda i: (i["review"] is not None, order[i["verdict"]], i["name"].lower()))
    open_items = [i for i in items if i["review"] is None]
    counts = {v: sum(1 for i in open_items if i["verdict"] == v) for v in VERDICTS}
    counts["reviewed"] = len(items) - len(open_items)
    counts["covered"] = covered
    truncated = len(items) > MAX_ITEMS
    return {"items": items[:MAX_ITEMS], "counts": counts, "total": len(items), "truncated": truncated}


# ── Sources ─────────────────────────────────────────────────────────────────

_AGENT_SQL = """
SELECT s.id AS server_id, COALESCE(s.display_name, s.hostname) AS server_name, s.hostname, s.display_name,
       s.fqdn, host(s.primary_ip) AS primary_ip, a.hostname AS agent_hostname, host(a.last_ip) AS agent_ip,
       host(d.ip_address) AS device_ip, d.hostname AS device_hostname
FROM servers s
JOIN agents a ON a.server_id = s.id AND a.revoked_at IS NULL
LEFT JOIN devices d ON d.id = s.device_id
"""

_INVENTORY_SERVERS_SQL = """
SELECT s.id::text AS id, COALESCE(s.display_name, s.hostname) AS name, s.hostname, s.fqdn,
       host(s.primary_ip) AS ip, host(d.ip_address) AS device_ip, s.collection_mode, s.os_name, s.last_seen,
       EXISTS (SELECT 1 FROM agents r WHERE r.server_id = s.id) AS had_agent
FROM servers s
LEFT JOIN devices d ON d.id = s.device_id
WHERE NOT EXISTS (SELECT 1 FROM agents a WHERE a.server_id = s.id AND a.revoked_at IS NULL)
ORDER BY s.created_at
LIMIT :limit
"""

_INVENTORY_DEVICES_SQL = """
SELECT d.id::text AS id, d.hostname, host(d.ip_address) AS ip, d.device_type, dt.label AS type_label
FROM devices d
JOIN device_types dt ON dt.key = d.device_type AND dt.category = 'server'
WHERE NOT EXISTS (SELECT 1 FROM servers s WHERE s.device_id = d.id)
ORDER BY d.created_at
LIMIT :limit
"""

_CONNECTORS_SQL = """
SELECT id::text AS id, name, provider, status, last_success_at FROM virtualization_connectors WHERE enabled ORDER BY name
"""

_VMS_SQL = """
SELECT c.id::text AS connector_id, c.name AS connector_name, c.last_success_at, r.value AS resource
FROM virtualization_connectors c
CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(c.snapshot->'resources') = 'array' THEN c.snapshot->'resources' ELSE '[]'::jsonb END) r
WHERE c.enabled AND r.value->>'kind' = 'vm'
LIMIT :limit
"""

_DISCOVERY_SQL = """
SELECT DISTINCT ON (r.ip_address)
       r.id, host(r.ip_address) AS ip, r.hostname, r.fqdn, r.sys_name, r.device_type, r.os, r.os_version,
       r.scanned_at, r.run_id::text AS run_id, p.name AS profile_name
FROM discovery_results_v2 r
JOIN discovery_profiles p ON p.id = r.profile_id
WHERE r.scanned_at > :since AND NOT r.ignored AND r.status NOT IN ('failed', 'ignored')
ORDER BY r.ip_address, r.scanned_at DESC
LIMIT :limit
"""

_DISCOVERY_LAST_SQL = "SELECT max(scanned_at) FROM discovery_results_v2"

_ENDPOINTS_SQL = """
SELECT id::text AS id, hostname, host(ip_address) AS ip, vendor, last_seen
FROM udt_endpoints
WHERE endpoint_type = 'server' AND NOT ignored AND last_seen > :since
ORDER BY last_seen DESC
LIMIT :limit
"""

_DCS_SQL = """
SELECT id::text AS id, name, host, last_poll_at, last_status FROM udt_domain_controllers WHERE enabled ORDER BY name
"""

_REVIEWS_SQL = """
SELECT r.key, r.reason, r.note, r.reviewed_at, u.username AS reviewed_by
FROM agent_gap_reviews r LEFT JOIN users u ON u.id = r.reviewed_by
"""


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def vm_powered_off(resource: dict) -> bool:
    state = str(resource.get("power_state") or "").replace("_", "").replace(" ", "").lower()
    return state in _POWERED_OFF


def vm_sighting(resource: dict, connector_name: str, connector_id: str, seen_at: Any) -> dict:
    attrs = resource.get("attributes") if isinstance(resource.get("attributes"), dict) else {}
    ips = attrs.get("ip_addresses") if isinstance(attrs.get("ip_addresses"), list) else []
    guest = attrs.get("hostname")
    return sighting("vm", name=guest or resource.get("name"), names=_names(guest, resource.get("name")),
                    ips=_addresses(ips), seen_at=seen_at, origin=connector_name, os=attrs.get("guest_os"),
                    detail=f"VM {resource.get('name')}" if guest and resource.get("name") != guest else None,
                    ref={"kind": "virtualization_connector", "id": connector_id})


async def _rows(db: AsyncSession, sql: str, **params) -> list[dict]:
    return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


async def collect(db: AsyncSession, now: datetime) -> tuple[list[dict], list[dict], dict]:
    """(sightings, source summaries, skipped counts) read from the appliance's own tables."""
    sightings: list[dict] = []
    sources: list[dict] = []
    skipped = {"powered_off_vms": 0, "not_server_like": 0}
    limit = MAX_SOURCE_ROWS

    servers = await _rows(db, _INVENTORY_SERVERS_SQL, limit=limit)
    devices = await _rows(db, _INVENTORY_DEVICES_SQL, limit=limit)
    for r in servers:
        mode = r.get("collection_mode") or "agent"
        detail = "Its agent was revoked" if r.get("had_agent") else (
            "Waiting for an agent" if mode == "agent" else f"Collection mode: {mode}")
        sightings.append(sighting(
            "inventory_server", name=r["name"], names=_names(r.get("hostname"), r.get("name"), r.get("fqdn")),
            ips=_addresses((r.get("ip"), r.get("device_ip"))), seen_at=r.get("last_seen"), os=r.get("os_name"),
            detail=detail, ref={"kind": "server", "id": r["id"]},
            inventory={"kind": "server", "id": r["id"], "name": r["name"], "collection_mode": mode}))
    for r in devices:
        sightings.append(sighting(
            "inventory_device", name=r.get("hostname") or r.get("ip"), names=_names(r.get("hostname")),
            ips=_addresses((r.get("ip"),)), detail=f"Device type: {r.get('type_label') or r.get('device_type')}",
            ref={"kind": "device", "id": r["id"]},
            inventory={"kind": "device", "id": r["id"], "name": r.get("hostname") or r.get("ip"),
                       "collection_mode": None}))
    sources.append({"key": "inventory", "label": SOURCES["inventory"], "state": "ok",
                    "count": len(servers) + len(devices),
                    "detail": f"{len(servers)} server(s) without an agent, {len(devices)} server device(s) without a server",
                    "seen_at": None, "truncated": len(servers) >= limit or len(devices) >= limit})

    connectors = await _rows(db, _CONNECTORS_SQL)
    vms = await _rows(db, _VMS_SQL, limit=limit) if connectors else []
    vm_count = 0
    for r in vms:
        resource = _json(r["resource"])
        if not isinstance(resource, dict):
            continue
        if vm_powered_off(resource):
            skipped["powered_off_vms"] += 1
            continue
        vm_count += 1
        sightings.append(vm_sighting(resource, r["connector_name"], r["connector_id"], r.get("last_success_at")))
    stale = [c["name"] for c in connectors
             if not (t := _aware(c.get("last_success_at"))) or now - t > timedelta(hours=VM_STALE_HOURS)]
    newest = max((t for c in connectors if (t := _aware(c.get("last_success_at")))), default=None)
    sources.append({
        "key": "vm", "label": SOURCES["vm"], "count": vm_count, "seen_at": _iso(newest),
        "truncated": len(vms) >= limit,
        "state": "not_configured" if not connectors else ("stale" if stale else "ok"),
        "detail": ("No virtualisation connector is set up" if not connectors else
                   f"{len(connectors)} connector(s); {skipped['powered_off_vms']} powered-off VM(s) not listed"
                   + (f"; not read in {VM_STALE_HOURS} h: {', '.join(stale)}" if stale else "")),
    })

    since = now - timedelta(days=DISCOVERY_DAYS)
    results = await _rows(db, _DISCOVERY_SQL, since=since, limit=limit)
    disc_count = 0
    for r in results:
        if not is_server_like(r.get("device_type"), r.get("os")):
            skipped["not_server_like"] += 1
            continue
        disc_count += 1
        name = r.get("hostname") or r.get("fqdn") or r.get("sys_name")
        sightings.append(sighting(
            "discovery", name=name, names=_names(r.get("hostname"), r.get("fqdn"), r.get("sys_name")),
            ips=_addresses((r.get("ip"),)), seen_at=r.get("scanned_at"), origin=r.get("profile_name"),
            os=" ".join(x for x in (r.get("os"), r.get("os_version")) if x) or None,
            ref={"kind": "discovery_run", "id": r.get("run_id")}))
    last_scan = _aware((await db.execute(text(_DISCOVERY_LAST_SQL))).scalar())
    sources.append({
        "key": "discovery", "label": SOURCES["discovery"], "count": disc_count, "seen_at": _iso(last_scan),
        "truncated": len(results) >= limit,
        "state": "not_configured" if last_scan is None else ("stale" if last_scan < since else "ok"),
        "detail": ("No discovery scan has run" if last_scan is None else
                   f"Server-like results of the last {DISCOVERY_DAYS} days; "
                   f"{skipped['not_server_like']} other result(s) not listed"),
    })

    endpoints = await _rows(db, _ENDPOINTS_SQL, since=now - timedelta(days=DEVICE_TRACKER_DAYS), limit=limit)
    for r in endpoints:
        sightings.append(sighting(
            "device_tracker", name=r.get("hostname") or r.get("ip"), names=_names(r.get("hostname")),
            ips=_addresses((r.get("ip"),)), seen_at=r.get("last_seen"),
            detail=f"Vendor: {r['vendor']}" if r.get("vendor") else None,
            ref={"kind": "udt_endpoint", "id": r["id"]}))
    dcs = await _rows(db, _DCS_SQL)
    for r in dcs:
        sightings.append(sighting(
            "domain_controller", name=r.get("host") or r.get("name"), names=_names(r.get("host"), r.get("name")),
            ips=_addresses((r.get("host"),)), seen_at=r.get("last_poll_at"), origin=r.get("name"),
            ref={"kind": "udt_domain_controller", "id": r["id"]}))
    sources.append({
        "key": "device_tracker", "label": SOURCES["device_tracker"], "count": len(endpoints) + len(dcs),
        "seen_at": None, "truncated": len(endpoints) >= limit,
        "state": "ok" if endpoints or dcs else "not_configured",
        "detail": (f"{len(endpoints)} endpoint(s) classified as servers in the last {DEVICE_TRACKER_DAYS} days, "
                   f"{len(dcs)} domain controller(s)"),
    })
    return sightings, sources, skipped


async def load_reviews(db: AsyncSession) -> dict[str, dict]:
    out = {}
    for r in await _rows(db, _REVIEWS_SQL):
        out[r["key"]] = {"reason": r["reason"], "reason_label": REVIEW_REASONS.get(r["reason"], r["reason"]),
                         "note": r.get("note"), "reviewed_by": r.get("reviewed_by"),
                         "reviewed_at": _iso(_aware(r.get("reviewed_at")))}
    return out


async def report(db: AsyncSession, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    sightings, sources, skipped = await collect(db, now)
    agents = await _rows(db, _AGENT_SQL)
    result = build(sightings, agents, await load_reviews(db))
    return {"generated_at": now.isoformat(), "sources": sources, "skipped": skipped,
            "verdicts": [{"key": v, "label": VERDICT_LABELS[v]} for v in VERDICTS],
            "reasons": [{"key": k, "label": v} for k, v in REVIEW_REASONS.items()],
            **result}


# ── Reviews ─────────────────────────────────────────────────────────────────

def validate_review(key: Any, reason: Any, note: Any) -> tuple[str, str, Optional[str]]:
    """Normalised (key, reason, note) or ValueError with a message for the operator."""
    key = str(key or "").strip().lower()
    if key.startswith("ip:"):
        a = address(key[3:])
        key = f"ip:{a}" if a else key
    if not KEY_RE.fullmatch(key):
        raise ValueError("A review names one host by 'name:<short name>' or 'ip:<address>'")
    if reason not in REVIEW_REASONS:
        raise ValueError(f"Reason must be one of: {', '.join(REVIEW_REASONS)}")
    note = str(note).strip() if note not in (None, "") else None
    if note and len(note) > NOTE_MAX:
        raise ValueError(f"The note is limited to {NOTE_MAX} characters")
    if reason == "other" and not note:
        raise ValueError("Say why in the note when the reason is Other")
    return key, reason, note


async def save_review(db: AsyncSession, key: str, reason: str, note: Optional[str], user_id) -> None:
    await db.execute(text(
        "INSERT INTO agent_gap_reviews (key, reason, note, reviewed_by, reviewed_at) "
        "VALUES (:key, :reason, :note, :uid, now()) "
        "ON CONFLICT (key) DO UPDATE SET reason = EXCLUDED.reason, note = EXCLUDED.note, "
        "reviewed_by = EXCLUDED.reviewed_by, reviewed_at = now()"),
        {"key": key, "reason": reason, "note": note, "uid": user_id})


async def delete_review(db: AsyncSession, key: str) -> bool:
    res = await db.execute(text("DELETE FROM agent_gap_reviews WHERE key = :key"), {"key": key})
    return bool(res.rowcount)
