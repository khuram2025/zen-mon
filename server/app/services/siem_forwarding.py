"""SIEM forwarding (NemesIIS response plan, Phase 4; docs/siem-forwarding.md).

Alerts and chosen event streams are sent out by syslog (RFC 5424 with a JSON
body, over UDP, TCP or TLS) or to a Splunk HTTP Event Collector. Outbound
only: ZenPlus never ingests from the SIEM.

* **Off by default.** No destination exists until an administrator adds one
  (Settings › Security & TLS, ``/system/siem-forwarding``, ``system.admin``,
  every change audit-logged ``required=True``), and a new destination is
  disabled. At most :data:`MAX_DESTINATIONS`.
* **Streams** (:data:`STREAMS`): ``alerts`` (an alert's trigger, repeat and end,
  queued by ``host_alert_service.dispatch_to_channels`` beside the channels:
  no second evaluator), ``file_changes`` (``host_file_events``),
  ``process_executions`` (image, parent, account, SHA-256, signature; **never
  the command line**) and ``windows_event_matches`` (``server_event_matches``;
  no message text or event fields for the events whose text carries command
  lines or scripts, :data:`TEXT_EXCLUDED`). Each record is built from an
  allowlist of fields, and :func:`_strip_forbidden` removes any command-line or
  script key that could still reach it.
* **Delivery.** Records wait in ``siem_outbox`` (durable, one row per record
  and destination, bounded by :data:`MAX_QUEUE` rows and :data:`MAX_AGE` per
  destination; the oldest are dropped and counted). One worker at a time
  (``alert_worker_lock``) sends them in batches off the event loop
  (``asyncio.to_thread``) and backs off after a failure; the last success and
  the last error (scrubbed of addresses and secrets) are kept per destination.
* **TLS** is always verified (system roots plus an optional CA certificate per
  destination); a Splunk URL must be https. The token is stored encrypted
  (``app.core.crypto``) and never returned.
"""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import text

from app.services import event_text_policy

logger = logging.getLogger("zenplus.siem_forwarding")

# ── Limits and names ────────────────────────────────────────────────

MAX_DESTINATIONS = 4
MAX_QUEUE = 50_000                    # rows per destination
MAX_AGE = timedelta(hours=24)         # a row older than this is dropped
ALERT_EVENTS_KEEP = timedelta(days=7)
BATCH = 500                           # records per send
BATCH_BYTES = 1 << 20                 # and at most this much per send
BATCHES_PER_PASS = 10
SEND_INTERVAL_S = 5
BACKOFF_BASE_S = 10
BACKOFF_MAX_S = 600
TIMEOUT_S = 10.0
MAX_RECORD_BYTES = 8000
MAX_ENQUEUE = 2000                    # records per enqueue call (one results batch)
CACHE_TTL_S = 10.0
FORWARD_PASS = "zenplus:siem_forward_pass"

KINDS = ("syslog", "splunk_hec")
TRANSPORTS = ("udp", "tcp", "tls")
DEFAULT_PORTS = {"udp": 514, "tcp": 514, "tls": 6514}
FACILITIES = {16 + n: f"local{n}" for n in range(8)}

STREAMS = ("alerts", "file_changes", "process_executions", "windows_event_matches")
STREAM_LABELS = {
    "alerts": "Alerts (trigger, repeat, recovery and resolution)",
    "file_changes": "File changes (file integrity)",
    "process_executions": "Process executions (no command lines)",
    "windows_event_matches": "Windows event rule matches",
}
# The syslog MSGID of each stream (RFC 5424: printable ASCII, at most 32).
MSGIDS = {"alerts": "alert", "file_changes": "file_change", "process_executions": "process_exec",
          "windows_event_matches": "win_event", "test": "test"}

# Events whose message text carries command lines, script text, service
# image paths or task definitions are forwarded without message text or
# fields (channel, ID, provider, level, times and rule are kept): the one
# shared list in app.services.event_text_policy (fleet search and the server
# timeline use the same), channels compared ignoring case.
TEXT_EXCLUDED = event_text_policy.TEXT_EXCLUDED
# Keys never forwarded, whatever the record (command lines, script text).
_FORBIDDEN_KEY = re.compile(r"(?i)command[_ ]?line|script[_ ]?block|^payload$|^contextinfo$")


class SiemConfigError(ValueError):
    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


def text_excluded(log_name: Any, event_id: Any) -> bool:
    """True for an event whose text is never forwarded
    (:func:`app.services.event_text_policy.text_excluded`)."""
    return event_text_policy.text_excluded(log_name, event_id)


# ── Configuration ───────────────────────────────────────────────────

_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")
_INDEX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
_PATH = re.compile(r"^/[A-Za-z0-9._~/-]{0,255}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
HEC_PATH = "/services/collector/event"
MAX_CA_PEM = 64 * 1024


def host_error(host: Any) -> str | None:
    """Why ``host`` is not a host name or address, or None."""
    if not isinstance(host, str) or not host.strip():
        return "Enter the host name or address of the receiver"
    h = host.strip()
    if len(h) > 253:
        return "The host name is too long"
    try:
        ipaddress.ip_address(h)
        return None
    except ValueError:
        pass
    if any(c in h for c in "/:@?#[]\\ ") or _CTRL.search(h):
        return "Enter a host name or address only, not a URL or a port"
    labels = h[:-1].split(".") if h.endswith(".") else h.split(".")
    if not all(_LABEL.match(label) for label in labels):
        return "Enter a valid host name (letters, digits, hyphens and dots)"
    return None


def _port(value: Any, default: int) -> int:
    if value in (None, ""):
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise SiemConfigError("The port must be a whole number from 1 to 65535", "port")
    return value


def parse_hec_url(url: Any) -> dict:
    """{host, port, path} of a Splunk HEC URL: https only, no credentials,
    query or fragment (a token in the URL would be stored and shown)."""
    if not isinstance(url, str) or not url.strip():
        raise SiemConfigError("Enter the HTTP Event Collector URL", "url")
    u = url.strip()
    if len(u) > 512 or _CTRL.search(u) or " " in u:
        raise SiemConfigError("The URL is too long or contains spaces", "url")
    try:
        parts = urllib.parse.urlsplit(u)
        port = parts.port
    except ValueError:
        raise SiemConfigError("The URL's port must be a whole number from 1 to 65535", "url") from None
    if parts.scheme.lower() != "https":
        raise SiemConfigError("The URL must start with https:// (TLS is required)", "url")
    if parts.username or parts.password or "@" in parts.netloc:
        raise SiemConfigError("Put the token in the token field, not in the URL", "url")
    if parts.query or parts.fragment:
        raise SiemConfigError("The URL must not carry a query or fragment (put the token in the token field)", "url")
    why = host_error(parts.hostname or "")
    if why:
        raise SiemConfigError(why, "url")
    if port is not None and not 1 <= port <= 65535:
        raise SiemConfigError("The URL's port must be a whole number from 1 to 65535", "url")
    path = parts.path or ""
    if path in ("", "/"):
        path = HEC_PATH
    if not _PATH.match(path):
        raise SiemConfigError("The URL path may contain only letters, digits and . _ ~ / -", "url")
    return {"host": parts.hostname, "port": port or 443, "path": path}


def _ca_pem(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > MAX_CA_PEM:
        raise SiemConfigError("The CA certificate must be PEM text of at most 64 KiB", "ca_pem")
    pem = value.strip()
    if "PRIVATE KEY" in pem:
        raise SiemConfigError("Paste the CA certificate only, never a private key", "ca_pem")
    if "-----BEGIN CERTIFICATE-----" not in pem:
        raise SiemConfigError("The CA certificate must be in PEM form (-----BEGIN CERTIFICATE-----)", "ca_pem")
    try:
        ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError):
        raise SiemConfigError("The CA certificate could not be read", "ca_pem") from None
    return pem + "\n"


def _token(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 256 or \
            re.search(r"[\s\x00-\x1f\x7f]", value.strip()):
        raise SiemConfigError("The token must be 1-256 characters without spaces", "token")
    return value.strip()


def validated_destinations(raw: Any, existing: dict[str, dict]) -> list[dict]:
    """The submitted destination list, complete and bounded.

    ``existing`` maps stored ids to their rows (``token_set``). A destination
    without ``token`` keeps its stored token; a new non-empty token replaces
    it. Returns dicts with ``id`` (None for new), the stored fields and
    ``token`` (the new token, or None to keep)."""
    if not isinstance(raw, list):
        raise SiemConfigError("destinations must be a list")
    if len(raw) > MAX_DESTINATIONS:
        raise SiemConfigError(f"At most {MAX_DESTINATIONS} destinations")
    out, seen_ids, seen_names = [], set(), set()
    for i, item in enumerate(raw):
        where = f"Destination {i + 1}"
        if not isinstance(item, dict):
            raise SiemConfigError(f"{where}: must be an object")
        allowed = {"id", "name", "type", "enabled", "streams", "host", "port", "transport", "facility", "url",
                   "index", "token", "ca_pem"}
        unknown = set(item) - allowed
        if unknown:
            raise SiemConfigError(f"{where}: unknown setting {sorted(unknown)[0]}")
        did = item.get("id")
        if did is not None:
            did = str(did)
            if did not in existing:
                raise SiemConfigError(f"{where}: unknown destination", "id")
            if did in seen_ids:
                raise SiemConfigError(f"{where}: listed twice", "id")
            seen_ids.add(did)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64 or _CTRL.search(name):
            raise SiemConfigError(f"{where}: the name must be 1-64 characters", "name")
        name = name.strip()
        if name.lower() in seen_names:
            raise SiemConfigError(f"{where}: another destination has the name {name}", "name")
        seen_names.add(name.lower())
        kind = item.get("type")
        if kind not in KINDS:
            raise SiemConfigError(f"{name}: the type must be syslog or splunk_hec", "type")
        enabled = item.get("enabled", False)
        if not isinstance(enabled, bool):
            raise SiemConfigError(f"{name}: enabled must be true or false", "enabled")
        streams = item.get("streams", [])
        if not isinstance(streams, list) or any(s not in STREAMS for s in streams):
            raise SiemConfigError(f"{name}: streams must name {', '.join(STREAMS)}", "streams")
        streams = [s for s in STREAMS if s in streams]
        if enabled and not streams:
            raise SiemConfigError(f"{name}: choose at least one stream to forward", "streams")
        prev = existing.get(did or "") or {}
        dest: dict[str, Any] = {"id": did, "position": i, "name": name, "kind": kind, "enabled": enabled,
                                "streams": streams, "host": None, "port": None, "transport": None, "facility": 16,
                                "url": None, "hec_index": None, "token": None, "clear_token": False,
                                "ca_pem": _ca_pem(item.get("ca_pem"))}
        try:
            if kind == "syslog":
                why = host_error(item.get("host"))
                if why:
                    raise SiemConfigError(why, "host")
                transport = item.get("transport") or "tls"
                if transport not in TRANSPORTS:
                    raise SiemConfigError("The transport must be udp, tcp or tls", "transport")
                facility = item.get("facility", 16)
                if isinstance(facility, bool) or facility not in FACILITIES:
                    raise SiemConfigError("The facility must be local0-local7 (16-23)", "facility")
                if item.get("token") or item.get("url") or item.get("index"):
                    raise SiemConfigError("A syslog destination has no URL, index or token", "type")
                dest.update(host=item["host"].strip(), transport=transport, facility=facility,
                            port=_port(item.get("port"), DEFAULT_PORTS[transport]), clear_token=True)
            else:
                parse_hec_url(item.get("url"))
                index = item.get("index") or None
                if index is not None and (not isinstance(index, str) or not _INDEX.match(index)):
                    raise SiemConfigError("The index must be lower-case letters, digits, _ and - (at most 80)",
                                          "index")
                if item.get("host") or item.get("transport") or item.get("port") not in (None, ""):
                    raise SiemConfigError("A Splunk destination takes its host and port from the URL", "type")
                token = item.get("token")
                if token not in (None, ""):
                    dest["token"] = _token(token)
                has_token = dest["token"] is not None or (prev.get("token_set") and prev.get("kind") == "splunk_hec")
                if enabled and not has_token:
                    raise SiemConfigError("Enter the HTTP Event Collector token", "token")
                dest.update(url=item["url"].strip(), hec_index=index)
        except SiemConfigError as exc:
            raise SiemConfigError(f"{name}: {exc}", exc.field) from None
        out.append(dest)
    return out


def public_view(row: dict, status: dict | None = None) -> dict:
    """What the API returns for a destination: never the token."""
    out = {"id": str(row["id"]), "name": row["name"], "type": row["kind"], "enabled": bool(row["enabled"]),
           "streams": list(row.get("streams") or []), "host": row.get("host"), "port": row.get("port"),
           "transport": row.get("transport"), "facility": row.get("facility") or 16, "url": row.get("url"),
           "index": row.get("hec_index"), "ca_pem": row.get("ca_pem"), "token_set": bool(row.get("token_set"))}
    if status is not None:
        out["status"] = status
    return out


def audit_view(row: dict) -> dict:
    """A destination as written to the audit log (no token, no certificate text)."""
    v = public_view(row)
    v.pop("ca_pem", None)
    v["ca_set"] = bool(row.get("ca_pem"))
    return v


_SELECT = """SELECT id::text AS id, position, name, kind, enabled, streams, host, port, transport, facility, url,
        hec_index, ca_pem, (token_enc IS NOT NULL) AS token_set, last_success_at, last_error, last_error_at,
        failures, next_attempt_at, sent_count, dropped_count
    FROM siem_destinations"""


async def load_destinations(db) -> list[dict]:
    rows = (await db.execute(text(_SELECT + " ORDER BY position, created_at"))).mappings().all()
    return [dict(r) for r in rows]


async def lock_config(db) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('zenplus:siem_config', 0))"))


async def save_destinations(db, dests: list[dict], existing: dict[str, dict]) -> list[dict]:
    """Writes the list (the caller holds :func:`lock_config` and commits).

    A destination left out is deleted with its queue. A destination turned
    off loses its queue; one that stops forwarding a stream loses that
    stream's queued records. A changed destination is tried again at once."""
    from app.core.crypto import CryptoError, encrypt

    keep = [d["id"] for d in dests if d["id"]]
    await db.execute(text("DELETE FROM siem_destinations WHERE NOT (id::text = ANY(:keep))"), {"keep": keep})
    for d in dests:
        params = {k: d[k] for k in ("position", "name", "kind", "enabled", "host", "port", "transport", "facility",
                                    "url", "hec_index", "ca_pem")}
        params["streams"] = d["streams"]
        token_sql = "token_enc"
        if d["token"] is not None:
            try:
                params["token"] = encrypt(d["token"])
            except CryptoError:
                raise SiemConfigError("The appliance has no encryption key configured; the token cannot be stored",
                                      "token") from None
            token_sql = ":token"
        elif d["clear_token"]:
            token_sql = "NULL"
        if d["id"]:
            params["id"] = d["id"]
            await db.execute(text(
                f"""UPDATE siem_destinations SET position = :position, name = :name, kind = :kind,
                      enabled = :enabled, streams = CAST(:streams AS text[]), host = :host, port = :port,
                      transport = :transport, facility = :facility, url = :url, hec_index = :hec_index,
                      ca_pem = :ca_pem, token_enc = {token_sql}, updated_at = NOW(),
                      failures = 0, next_attempt_at = NULL
                    WHERE id = CAST(:id AS uuid)"""), params)
            if not d["enabled"]:
                await db.execute(text("DELETE FROM siem_outbox WHERE destination_id = CAST(:id AS uuid)"),
                                 {"id": d["id"]})
            else:
                await db.execute(text("DELETE FROM siem_outbox WHERE destination_id = CAST(:id AS uuid) "
                                      "AND NOT (stream = ANY(:streams))"), {"id": d["id"], "streams": d["streams"]})
        else:
            if token_sql == "token_enc":
                token_sql = "NULL"
            row = (await db.execute(text(
                f"""INSERT INTO siem_destinations (position, name, kind, enabled, streams, host, port, transport,
                      facility, url, hec_index, ca_pem, token_enc)
                    VALUES (:position, :name, :kind, :enabled, CAST(:streams AS text[]), :host, :port, :transport,
                      :facility, :url, :hec_index, :ca_pem, {token_sql})
                    RETURNING id::text"""), params)).first()
            d["id"] = row[0]
    invalidate_cache()
    return await load_destinations(db)


async def status(db) -> dict:
    """Queue size per destination plus the totals."""
    rows = (await db.execute(text(
        "SELECT destination_id::text AS id, COUNT(*) AS n, MIN(created_at) AS oldest "
        "FROM siem_outbox GROUP BY destination_id"))).mappings().all()
    return {r["id"]: {"queued": int(r["n"]), "oldest": r["oldest"]} for r in rows}


def destination_status(row: dict, queued: dict | None) -> dict:
    def iso(v):
        return v.isoformat() if isinstance(v, datetime) else None
    q = queued or {}
    return {"queued": q.get("queued", 0), "oldest_queued_at": iso(q.get("oldest")),
            "sent": int(row.get("sent_count") or 0), "dropped": int(row.get("dropped_count") or 0),
            "last_success_at": iso(row.get("last_success_at")), "last_error": row.get("last_error"),
            "last_error_at": iso(row.get("last_error_at")), "failures": int(row.get("failures") or 0),
            "next_attempt_at": iso(row.get("next_attempt_at"))}


async def state(db) -> dict:
    """GET /system/siem-forwarding."""
    rows = await load_destinations(db)
    queued = await status(db)
    dests = [public_view(r, destination_status(r, queued.get(r["id"]))) for r in rows]
    return {
        "destinations": dests,
        "queue": {"queued": sum(d["status"]["queued"] for d in dests),
                  "dropped": sum(d["status"]["dropped"] for d in dests)},
        "streams": [{"key": s, "label": STREAM_LABELS[s]} for s in STREAMS],
        "limits": {"max_destinations": MAX_DESTINATIONS, "max_queue": MAX_QUEUE,
                   "max_age_hours": int(MAX_AGE.total_seconds() // 3600)},
    }


# ── Records (allowlists: nothing else is ever forwarded) ────────────

def _iso(v: Any) -> Optional[str]:
    if isinstance(v, datetime):
        v = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if isinstance(v, date):
        return v.isoformat()
    return str(v) if v not in (None, "") else None


def _plain(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, (datetime, date)):
        return _iso(v)
    if isinstance(v, str):
        return v[:2048]
    if isinstance(v, dict):
        return {str(k)[:128]: _plain(x) for k, x in list(v.items())[:50]}
    if isinstance(v, (list, tuple, set)):
        return [_plain(x) for x in list(v)[:50]]
    return str(v)[:2048]


def _strip_forbidden(v: Any) -> Any:
    """Removes every command-line or script key, at any depth (the last guard
    behind the allowlists)."""
    if isinstance(v, dict):
        return {k: _strip_forbidden(x) for k, x in v.items() if not _FORBIDDEN_KEY.search(str(k))}
    if isinstance(v, list):
        return [_strip_forbidden(x) for x in v]
    return v


def _bounded(record: dict) -> dict:
    """The record as forwarded: plain JSON, no forbidden key, at most
    :data:`MAX_RECORD_BYTES` (long texts are cut first)."""
    rec = _strip_forbidden(_plain(record))
    if len(json.dumps(rec, ensure_ascii=False).encode()) <= MAX_RECORD_BYTES:
        return rec
    for limit in (1024, 256, 64):
        def cut(x):
            if isinstance(x, str):
                return x[:limit]
            if isinstance(x, dict):
                return {k: cut(y) for k, y in x.items()}
            if isinstance(x, list):
                return [cut(y) for y in x[:10]]
            return x
        rec = cut(rec)
        if len(json.dumps(rec, ensure_ascii=False).encode()) <= MAX_RECORD_BYTES:
            break
    rec["truncated"] = True
    return rec


# Alerts: a subset of notification_payload.WEBHOOK_FIELDS (never recipients,
# HTML or the mail body).
ALERT_FIELDS = ("title", "subject", "message", "severity", "priority", "status", "rule_id", "rule_name",
                "alert_id", "incident_ref", "incident_url", "hostname", "ip_address", "device_id", "server_id",
                "service_check_id", "site", "group", "metric", "value", "threshold", "triggered_at",
                "first_seen", "active_for", "duration", "lifecycle", "details")
_ALERT_TEXT = ("title", "subject", "message")


def alert_event(delivery_event: Any) -> Optional[tuple[str, str, Optional[int]]]:
    """(event, claim key, repeat) for a forwarded delivery event, else None.

    A trigger and each repeat are forwarded; an incident's end once, as
    ``recovery`` (recovered, all clear) or ``resolution`` (closed by an
    operator), whichever comes first. Escalations, reminders, digests and
    storm summaries re-announce an incident already forwarded."""
    ev = str(delivery_event or "").strip()
    head, _, rest = ev.partition(":")
    if head == "trigger":
        m = re.match(r"^repeat:(\d+)$", rest)
        if rest and not m:
            return None
        return "trigger", ev[:64], int(m.group(1)) if m else None
    if head in ("recovery", "all_clear") and not rest:
        return "recovery", "end", None
    if head == "closure" and not rest:
        return "resolution", "end", None
    return None


def alert_record(ctx: dict, now: Optional[datetime] = None) -> Optional[dict]:
    """The ``alerts`` record of one dispatch ctx (None when not forwarded)."""
    from app.services import notification_payload as np

    ev = alert_event(ctx.get("delivery_event"))
    if not ctx.get("alert_id") or ev is None:
        return None
    event, _key, repeat = ev
    fields = np.webhook_fields(ctx)
    rec: dict[str, Any] = {"stream": "alerts", "id": f"{ctx['alert_id']}:{_key if _key != 'end' else event}",
                           "time": _iso(now or datetime.now(timezone.utc)), "event": event}
    if repeat is not None:
        rec["repeat"] = repeat
    rec.update({k: fields.get(k) for k in ALERT_FIELDS})
    if ctx.get("text_excluded"):
        # A Windows event rule on an event whose text carries command lines:
        # the alert's sentences quote it, so only the structured fields go.
        for k in _ALERT_TEXT:
            rec[k] = None
        who = rec.get("hostname") or "A server"
        rec["title"] = f"{who}: {rec.get('rule_name') or 'Windows event rule'} matched (event text withheld)."
        rec["text_withheld"] = True
    return _bounded(rec)


FILE_FIELDS = ("event_uid", "action", "kind", "root", "path", "old_path", "sha256", "old_sha256", "size",
               "old_size", "hash_state", "modified_at", "owner", "old_owner", "signature", "publisher", "transient")
# Never "command_line" or "command_line_mode": the record says nothing of arguments.
PROCESS_FIELDS = ("event_uid", "source", "action", "pid", "parent_pid", "process_guid", "parent_process_guid",
                  "image", "image_name", "parent_image", "user", "user_sid", "logon_id", "elevation", "integrity",
                  "sha256", "hash_status", "signature", "exit_status")
EVENT_FIELDS_MAX = 30


def file_change_record(server: dict, e: dict) -> dict:
    """One ``host_file_events`` change (``file_integrity.normalize`` output)."""
    rec = {"stream": "file_changes", "id": e["event_uid"], "time": _iso(e["event_time"]),
           "server_id": server.get("id"), "hostname": server.get("name")}
    rec.update({k: e.get(k) for k in FILE_FIELDS})
    rec["transient"] = bool(rec.get("transient"))
    return _bounded(rec)


def process_record(server: dict, e: dict) -> dict:
    """One process start or exit (``process_executions.normalize`` output),
    without its command line."""
    rec = {"stream": "process_executions", "id": e["event_uid"], "time": _iso(e["event_time"]),
           "server_id": server.get("id"), "hostname": server.get("name")}
    rec.update({k: e.get(k) for k in PROCESS_FIELDS})
    return _bounded(rec)


def event_match_record(server: dict, rule: dict, m: dict) -> dict:
    """One ``server_event_matches`` row. Events whose text carries command
    lines or scripts go without message and fields."""
    rec = {"stream": "windows_event_matches", "id": f"{rule.get('id')}:{m['event_uid']}",
           "time": _iso(m["event_time"]), "server_id": server.get("id"), "hostname": server.get("name"),
           "rule_id": rule.get("id"), "rule_name": rule.get("name"), "event_uid": m["event_uid"],
           "channel": m["log_name"], "provider": m["provider"], "event_id": int(m["event_id"]),
           "level": m.get("level"), "extra_count": int(m.get("extra_count") or 0)}
    if text_excluded(m["log_name"], m["event_id"]):
        rec["text_withheld"] = True
    else:
        fields = m.get("fields")
        if isinstance(fields, str):
            try:
                fields = json.loads(fields or "{}")
            except ValueError:
                fields = {}
        rec["message"] = str(m.get("message") or "")[:2000]
        rec["fields"] = {str(k)[:128]: str(v)[:512] for k, v in list((fields or {}).items())[:EVENT_FIELDS_MAX]
                         if not _FORBIDDEN_KEY.search(str(k))} if isinstance(fields, dict) else {}
    return _bounded(rec)


def test_record(now: Optional[datetime] = None) -> dict:
    t = now or datetime.now(timezone.utc)
    return {"stream": "test", "id": f"test:{int(t.timestamp())}", "time": _iso(t),
            "message": "ZenPlus SIEM forwarding test record"}


# ── Queueing ────────────────────────────────────────────────────────

_cache: dict[str, Any] = {"at": None, "by_stream": {}}


def invalidate_cache() -> None:
    _cache["at"] = None


def _cached(stream: str) -> Optional[list[str]]:
    at = _cache["at"]
    if at is None or time.monotonic() - at > CACHE_TTL_S:
        return None
    return _cache["by_stream"].get(stream, [])


async def _targets(db, stream: str) -> list[str]:
    hit = _cached(stream)
    if hit is not None:
        return hit
    rows = (await db.execute(text(
        "SELECT id::text, streams FROM siem_destinations WHERE enabled ORDER BY position"))).all()
    by_stream: dict[str, list[str]] = {}
    for did, streams in rows:
        for s in streams or []:
            by_stream.setdefault(s, []).append(did)
    _cache.update(at=time.monotonic(), by_stream=by_stream)
    return by_stream.get(stream, [])


async def _insert(db, targets: list[str], stream: str, records: list[dict]) -> int:
    records = records[:MAX_ENQUEUE]
    if not records or not targets:
        return 0
    await db.execute(text(
        """INSERT INTO siem_outbox (destination_id, stream, record)
           SELECT CAST(d AS uuid), :stream, r
             FROM unnest(CAST(:dests AS text[])) AS d,
                  jsonb_array_elements(CAST(:records AS jsonb)) WITH ORDINALITY AS x(r, n)
            ORDER BY d, n"""),
        {"stream": stream, "dests": targets, "records": json.dumps(records, ensure_ascii=False)})
    return len(records) * len(targets)


async def enqueue_alert(db, ctx: dict) -> int:
    """The dispatcher's hook (``host_alert_service.dispatch_to_channels``):
    queues an alert's trigger, repeat or end once per incident event."""
    try:
        ev = alert_event(ctx.get("delivery_event"))
        if not ctx.get("alert_id") or ev is None or _cached("alerts") == []:
            return 0
        async with db.begin_nested():
            targets = await _targets(db, "alerts")
            if not targets:
                return 0
            claimed = (await db.execute(text(
                "INSERT INTO siem_alert_events (alert_id, event) VALUES (:a, :e) "
                "ON CONFLICT DO NOTHING RETURNING 1"), {"a": str(ctx["alert_id"])[:64], "e": ev[1]})).first()
            if claimed is None:
                return 0
            rec = alert_record(ctx)
            return await _insert(db, targets, "alerts", [rec] if rec else [])
    except Exception:
        logger.warning("SIEM forwarding: could not queue an alert record", exc_info=True)
        return 0


async def _server(db, server_id: str) -> dict:
    row = (await db.execute(text(
        "SELECT id::text, COALESCE(NULLIF(display_name, ''), hostname) FROM servers WHERE id = CAST(:sid AS uuid)"),
        {"sid": server_id})).first()
    return {"id": str(server_id), "name": row[1] if row else None}


async def enqueue_results(db, server_id: str, by_kind: dict[str, list[dict]]) -> int:
    """Results ingest hook: file changes and process executions of one
    batch (after they were stored)."""
    from app.services import file_integrity, process_executions

    queued = 0
    plans = (("file_changes", "file_event", file_integrity.normalize, file_change_record),
             ("process_executions", "process_exec", process_executions.normalize, process_record))
    server: Optional[dict] = None
    for stream, kind, normalize, build in plans:
        rows = by_kind.get(kind) or []
        if not rows or _cached(stream) == []:
            continue
        try:
            async with db.begin_nested():
                targets = await _targets(db, stream)
                if not targets:
                    continue
                server = server or await _server(db, server_id)
                recs = []
                for r in rows[:MAX_ENQUEUE]:
                    try:
                        recs.append(build(server, normalize(r)))
                    except (ValueError, KeyError, TypeError):
                        continue
                queued += await _insert(db, targets, stream, recs)
        except Exception:
            logger.warning("SIEM forwarding: could not queue %s records", stream, exc_info=True)
    return queued


async def enqueue_event_matches(db, server_id: str, matches: list[dict]) -> int:
    """``windows_event_alerts.record_matches`` hook: the rows it just wrote
    (keys rid, uid, at, log, provider, eid, level, message, fields, extra)."""
    if not matches or _cached("windows_event_matches") == []:
        return 0
    try:
        async with db.begin_nested():
            targets = await _targets(db, "windows_event_matches")
            if not targets:
                return 0
            server = await _server(db, server_id)
            names = dict((await db.execute(text(
                "SELECT id::text, name FROM alert_rules WHERE id::text = ANY(:ids)"),
                {"ids": sorted({str(m["rid"]) for m in matches})})).all())
            recs = [event_match_record(server, {"id": str(m["rid"]), "name": names.get(str(m["rid"]))},
                                       {"event_uid": m["uid"], "event_time": m["at"], "log_name": m["log"],
                                        "provider": m["provider"], "event_id": m["eid"], "level": m["level"],
                                        "message": m.get("message"), "fields": m.get("fields"),
                                        "extra_count": m.get("extra")})
                    for m in matches]
            return await _insert(db, targets, "windows_event_matches", recs)
    except Exception:
        logger.warning("SIEM forwarding: could not queue Windows event matches", exc_info=True)
        return 0


# ── Wire formats ────────────────────────────────────────────────────

_SEVERITY = {"critical": 2, "error": 3, "warning": 4, "info": 6, "information": 6}


def syslog_severity(record: dict) -> int:
    stream = record.get("stream")
    if stream == "alerts":
        if record.get("event") in ("recovery", "resolution"):
            return 5                                   # notice
        return _SEVERITY.get(str(record.get("severity") or "warning").lower(), 4)
    if stream == "windows_event_matches":
        return {"critical": 2, "error": 3, "warning": 4}.get(str(record.get("level") or "").lower(), 5)
    if stream == "file_changes":
        return 5
    return 6


def _header_token(value: str, limit: int) -> str:
    v = "".join(c for c in str(value or "") if 33 <= ord(c) <= 126)[:limit]
    return v or "-"


def appliance_name() -> str:
    return _header_token(socket.gethostname(), 255)


def syslog_message(record: dict, *, facility: int = 16, hostname: Optional[str] = None) -> bytes:
    """RFC 5424: ``<PRI>1 TIMESTAMP HOSTNAME zenplus - MSGID - {json}``."""
    pri = facility * 8 + syslog_severity(record)
    ts = record.get("time") or _iso(datetime.now(timezone.utc))
    msgid = MSGIDS.get(str(record.get("stream")), "event")
    body = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    head = f"<{pri}>1 {_header_token(ts, 64)} {_header_token(hostname or appliance_name(), 255)} zenplus - {msgid} - "
    return (head + body).encode("utf-8")


def octet_frame(message: bytes) -> bytes:
    """RFC 6587 / RFC 5425 octet counting (TCP and TLS)."""
    return str(len(message)).encode() + b" " + message


def hec_event(record: dict, *, index: Optional[str] = None, hostname: Optional[str] = None) -> dict:
    t = record.get("time")
    try:
        epoch = datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp()
    except ValueError:
        epoch = time.time()
    ev = {"time": round(epoch, 3), "host": hostname or appliance_name(), "source": "zenplus",
          "sourcetype": f"zenplus:{record.get('stream')}", "event": record}
    if index:
        ev["index"] = index
    return ev


def _tls_context(ca_pem: Optional[str]) -> ssl.SSLContext:
    ctx = ssl.create_default_context()           # CERT_REQUIRED + hostname check, always
    if ca_pem:
        ctx.load_verify_locations(cadata=ca_pem)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class SendError(Exception):
    pass


def send_syslog(dest: dict, records: list[dict], *, timeout: float = TIMEOUT_S) -> None:
    """Blocking: runs in a worker thread."""
    host, port, transport = dest["host"], int(dest["port"]), dest["transport"]
    facility = int(dest.get("facility") or 16)
    name = appliance_name()
    messages = [syslog_message(r, facility=facility, hostname=name) for r in records]
    if transport == "udp":
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        family, kind, proto, _canon, addr = infos[0]
        with socket.socket(family, kind, proto) as s:
            s.settimeout(timeout)
            for m in messages:
                s.sendto(m, addr)
        return
    raw = socket.create_connection((host, port), timeout=timeout)
    try:
        conn = _tls_context(dest.get("ca_pem")).wrap_socket(raw, server_hostname=host) if transport == "tls" else raw
        with conn:
            conn.settimeout(timeout)
            conn.sendall(b"".join(octet_frame(m) for m in messages))
            if transport == "tls":
                # Finish the TLS exchange before closing TCP. Unread TLS 1.3
                # session tickets can otherwise cause a reset that discards
                # the final frame even after sendall() succeeded.
                conn.settimeout(min(timeout, 1.0))
                try:
                    conn.unwrap().close()
                except (ssl.SSLEOFError, TimeoutError):
                    # Some one-way collectors close without a reciprocal
                    # close_notify or wait for TCP EOF. Bound that wait.
                    pass
    finally:
        raw.close()


def send_hec(dest: dict, records: list[dict], token: str, *, timeout: float = TIMEOUT_S) -> None:
    """Blocking: runs in a worker thread. No redirects are followed."""
    target = parse_hec_url(dest["url"])
    name = appliance_name()
    body = "\n".join(json.dumps(hec_event(r, index=dest.get("hec_index"), hostname=name), ensure_ascii=False,
                                separators=(",", ":")) for r in records).encode("utf-8")
    conn = http.client.HTTPSConnection(target["host"], target["port"], timeout=timeout,
                                       context=_tls_context(dest.get("ca_pem")))
    try:
        conn.request("POST", target["path"], body=body, headers={
            "Authorization": f"Splunk {token}", "Content-Type": "application/json", "User-Agent": "ZenPlus"})
        resp = conn.getresponse()
        detail = resp.read(2048)
        if resp.status != 200:
            reason = ""
            try:
                reason = str(json.loads(detail or b"{}").get("text") or "")
            except (ValueError, AttributeError):
                pass
            raise SendError(f"HTTP {resp.status}" + (f": {reason}" if reason else ""))
    finally:
        conn.close()


def scrubbed_error(exc: BaseException | str, dest: dict, token: Optional[str] = None) -> str:
    """Error text without the destination's address, URL, token or any other
    address (appliance_alert_service.scrub)."""
    from app.services.appliance_alert_service import scrub

    msg = (str(exc) or exc.__class__.__name__) if isinstance(exc, BaseException) else str(exc)
    if isinstance(exc, ssl.SSLCertVerificationError):
        msg = f"certificate verification failed ({exc.verify_message or 'untrusted'})"
    elif isinstance(exc, socket.timeout) or isinstance(exc, TimeoutError):
        msg = "timed out"
    elif isinstance(exc, ConnectionRefusedError):
        msg = "connection refused"
    elif isinstance(exc, socket.gaierror):
        msg = "the host name could not be resolved"
    for secret in (token, dest.get("url"), dest.get("host")):
        if secret:
            msg = msg.replace(str(secret), "<destination>")
    try:
        target = parse_hec_url(dest["url"]) if dest.get("url") else None
    except SiemConfigError:
        target = None
    if target:
        msg = msg.replace(target["host"], "<destination>")
    return scrub(msg, 240)


async def _token_of(dest: dict) -> Optional[str]:
    from app.core.crypto import decrypt
    return decrypt(dest.get("token_enc")) if dest.get("token_enc") is not None else None


async def send(dest: dict, records: list[dict], token: Optional[str]) -> None:
    """Sends one batch off the event loop."""
    if dest["kind"] == "syslog":
        await asyncio.to_thread(send_syslog, dest, records)
    else:
        if not token:
            raise SendError("no token is stored")
        await asyncio.to_thread(send_hec, dest, records, token)


async def send_test(db, destination_id: str) -> dict:
    """POST /system/siem-forwarding/{id}/test: one test record, now."""
    row = (await db.execute(text(
        "SELECT id::text AS id, kind, host, port, transport, facility, url, hec_index, ca_pem, token_enc "
        "FROM siem_destinations WHERE id::text = :id"), {"id": destination_id})).mappings().first()
    if row is None:
        raise LookupError(destination_id)
    dest = dict(row)
    token = None
    try:
        token = await _token_of(dest)
        await send(dest, [test_record()], token)
        return {"ok": True, "error": None}
    except Exception as exc:
        return {"ok": False, "error": scrubbed_error(exc, dest, token)}


# ── The sender ──────────────────────────────────────────────────────

async def prune(db, now: Optional[datetime] = None) -> dict[str, int]:
    """Drops the rows beyond each destination's bound or age, counts them."""
    now = now or datetime.now(timezone.utc)
    dropped: dict[str, int] = {}
    # Rows a worker queued from a cache older than a destination's switch-off.
    await db.execute(text("DELETE FROM siem_outbox o USING siem_destinations d "
                          "WHERE o.destination_id = d.id AND NOT d.enabled"))
    ids = [r[0] for r in (await db.execute(text("SELECT id::text FROM siem_destinations WHERE enabled"))).all()]
    for did in ids:
        n = (await db.execute(text(
            """WITH cut AS (
                   SELECT id FROM siem_outbox WHERE destination_id = CAST(:d AS uuid)
                   ORDER BY id DESC OFFSET :max LIMIT 1),
               gone AS (
                   DELETE FROM siem_outbox WHERE destination_id = CAST(:d AS uuid)
                     AND (id <= COALESCE((SELECT id FROM cut), 0) OR created_at < :before)
                   RETURNING 1)
               SELECT COUNT(*) FROM gone"""),
            {"d": did, "max": MAX_QUEUE, "before": now - MAX_AGE})).scalar() or 0
        if n:
            dropped[did] = int(n)
            await db.execute(text("UPDATE siem_destinations SET dropped_count = dropped_count + :n "
                                  "WHERE id = CAST(:d AS uuid)"), {"n": int(n), "d": did})
    await db.execute(text("DELETE FROM siem_alert_events WHERE created_at < :before"),
                     {"before": now - ALERT_EVENTS_KEEP})
    return dropped


def backoff_s(failures: int) -> int:
    return min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** max(0, min(failures, 10) - 1)))


async def _batch(db, did: str) -> list[tuple[int, dict]]:
    rows = (await db.execute(text(
        "SELECT id, record FROM siem_outbox WHERE destination_id = CAST(:d AS uuid) ORDER BY id LIMIT :n"),
        {"d": did, "n": BATCH})).all()
    out, size = [], 0
    for rid, rec in rows:
        rec = rec if isinstance(rec, dict) else json.loads(rec)
        size += len(json.dumps(rec, ensure_ascii=False)) + 64
        if out and size > BATCH_BYTES:
            break
        out.append((int(rid), rec))
    return out


async def forward_pass(db, *, now: Optional[datetime] = None,
                       sender: Optional[Callable] = None) -> dict[str, Any]:
    """One sender pass (the caller holds :data:`FORWARD_PASS`): prune, then
    send each due destination's queue in batches."""
    sender = sender or send
    now = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {"dropped": await prune(db, now), "sent": {}, "failed": {}}
    await db.commit()
    dests = (await db.execute(text(
        "SELECT id::text AS id, kind, host, port, transport, facility, url, hec_index, ca_pem, token_enc, failures "
        "FROM siem_destinations WHERE enabled AND (next_attempt_at IS NULL OR next_attempt_at <= :now) "
        "ORDER BY position"), {"now": now})).mappings().all()
    await db.commit()
    for row in dests:
        dest = dict(row)
        token = None
        try:
            token = await _token_of(dest) if dest["kind"] == "splunk_hec" else None
        except Exception as exc:
            await _failed(db, dest, exc, None)
            out["failed"][dest["id"]] = "token"
            continue
        for _ in range(BATCHES_PER_PASS):
            batch = await _batch(db, dest["id"])
            await db.commit()
            if not batch:
                break
            try:
                await sender(dest, [rec for _id, rec in batch], token)
            except Exception as exc:
                await _failed(db, dest, exc, token)
                out["failed"][dest["id"]] = scrubbed_error(exc, dest, token)
                break
            await db.execute(text("DELETE FROM siem_outbox WHERE id = ANY(:ids)"),
                             {"ids": [i for i, _r in batch]})
            await db.execute(text(
                """UPDATE siem_destinations SET last_success_at = NOW(), failures = 0, next_attempt_at = NULL,
                       sent_count = sent_count + :n WHERE id = CAST(:d AS uuid)"""),
                {"n": len(batch), "d": dest["id"]})
            await db.commit()
            out["sent"][dest["id"]] = out["sent"].get(dest["id"], 0) + len(batch)
            if len(batch) < BATCH:
                break
    return out


async def _failed(db, dest: dict, exc: BaseException, token: Optional[str]) -> None:
    failures = int(dest.get("failures") or 0) + 1
    error = scrubbed_error(exc, dest, token)
    logger.warning("SIEM forwarding: destination %s failed: %s", dest["id"], error)
    await db.rollback()
    await db.execute(text(
        """UPDATE siem_destinations SET last_error = :e, last_error_at = NOW(), failures = :f,
               next_attempt_at = NOW() + make_interval(secs => :s) WHERE id = CAST(:d AS uuid)"""),
        {"e": error[:300], "f": failures, "s": backoff_s(failures), "d": dest["id"]})
    await db.commit()


async def sender_loop() -> None:
    """Background task (every worker starts one; the pass lock keeps one
    sender at a time)."""
    from app.services.alert_worker_lock import run_pass

    await asyncio.sleep(15)
    while True:
        try:
            await run_pass(FORWARD_PASS, forward_pass)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("SIEM forwarding pass failed")
        await asyncio.sleep(SEND_INTERVAL_S)
