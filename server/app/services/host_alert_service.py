"""Host-metric alert evaluation.

Device/service alerting is event-driven (the Go poller pushes status changes to
alert_engine). Host metrics live in ClickHouse and arrive continuously, so they
need a *periodic* evaluator instead: every ``EVAL_INTERVAL_S`` this loads the
enabled host alert rules (``alert_rules`` rows whose ``metric`` starts with
``host_``), evaluates each against every in-scope server, and raises/resolves a
server-scoped alert via the shared helpers in server_health_service.

Threshold metrics (CPU, memory, filesystem per mount, disk utilisation) are
judged on their per-sample history through the same contract as the SNMP
evaluator (``network_conditions.evaluate``):

* ``min_duration`` is a breach-persistence hold: every sample for that long
  must breach before an incident opens (it used to widen an averaging window,
  so a 5-minute mean hovering on the threshold re-fired on every crossing).
* An open incident resolves only after its cleared condition held for the
  rule's ``clear_duration`` (NULL = 300 s, 0 = immediate), judged against the
  rule's reset threshold or, for these percent metrics, the automatic one
  2 points on the healthy side. A re-breach during that hold continues the
  same incident; nothing is re-sent.
* A missing or stale sample (older than the agent's telemetry freshness) is
  unknown: it neither raises, nor resolves, nor counts as clear time.

One incident per rule + server (+ mount for filesystems: dedupe
``rule:<id>:mount:<mount>``). Each decision is serialized per rule/server/
dimension with a transaction advisory lock, and the whole pass runs in one
API worker at a time (``alert_worker_lock``).

A rule with ``server_id IS NULL`` applies to every agent server; a rule with a
``server_id`` applies only to that one.

Combined rules (``condition_tree``, migrate-211, ``rule_conditions``): two to
ten conditions joined by AND/OR, judged once a pass on each condition's
current reading (the newest fresh sample, the service and process
inventories, the automatic-service and filesystem-forecast snapshots). One
incident per rule + server; the breach and clear holds count passes and live
in ``combined_rule_state`` (``server:<id>``, migrate-212), with each
condition's own hold. Conditions may read the server's linked device
(``on: device``). Combined rules hold every sample (no rolling average). See
docs/multi-condition-rules.md.

Availability (server_availability): ``host_agent_offline`` rules are judged
here against each server's agent heartbeat and linked ping device. A silent
agent is Agent offline, with reachability confirmed by ping or unknown; it is
never Device Down, which only the linked device's confirmed status raises.
Unscoped "Device Down" rules are still read to close server incidents that
earlier versions opened. The staleness sweep's built-in agent-offline alert
is only a fallback for servers no Agent offline rule covers.
"""

from __future__ import annotations
from app.core.crypto import encrypt_config, decrypt_config
import ssl

import asyncio
import json
import logging
import math
from types import SimpleNamespace
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import alert_phrasing as ap
from app.services import alert_notify_state as ns
from app.services import server_availability as sa
from app.services.server_health_service import (
    create_server_alert, resolve_server_alerts, server_condition_silenced,
)
from app.services.filesystem_monitoring import ch_capacity_filter
from app.services.host_metric_service import telemetry_freshness_seconds
from app.services import host_depth_metrics as hdm
from app.services import rule_conditions as rc

logger = logging.getLogger("zenplus.host_alerts")

EVAL_INTERVAL_S = 60
MIN_LOOKBACK_S = 900          # history floor so short holds still see context
# CPU, memory and disk utilisation are judged on their rolling mean over
# max(min_duration, AVERAGE_WINDOW_S), as before 1.24.16: a "> 90% for 5 min"
# rule fires on a 5-minute average, so one dip below 90% does not reset it.
AVERAGE_WINDOW_S = 120
AVERAGED_METRICS = frozenset({"host_cpu_pct", "host_memory_pct", "host_disk_util_pct"}) | hdm.AVERAGED
# One agent with a very long upload interval must not stretch every rule's
# history query (and hit HISTORY_ROW_LIMIT, which would skip the rule).
MAX_LOOKBACK_BUDGET_S = 900


def rolling_mean(series: list, window: float) -> list:
    """Each sample replaced by the mean of the samples in (ts - window, ts].

    A missing sample stays missing (a gap is never averaged into a reading),
    so the freshness and unknown-data rules of the evaluator still apply.
    """
    out: list = []
    start = 0
    total = 0.0
    count = 0
    vals = [(ts, v) for ts, v in series]
    for i, (ts, v) in enumerate(vals):
        if v is not None:
            total += v
            count += 1
        while start <= i and vals[start][0] <= ts - window:
            if vals[start][1] is not None:
                total -= vals[start][1]
                count -= 1
            start += 1
        out.append((ts, None if v is None or count == 0 else total / count))
    return out
HISTORY_ROW_LIMIT = 1_000_000

# Threshold metrics evaluated on per-sample history. Each entry is the SQL for
# (server_id, dimension, epoch seconds, value) rows between %(since)s and
# %(until)s, ordered by server, dimension and time.
_HISTORY_SQL = {
    "host_cpu_pct": (
        "SELECT toString(server_id), '', toUnixTimestamp64Milli(timestamp) / 1000, cpu_total_pct "
        "FROM zenplus.host_cpu_metrics "
        "WHERE timestamp >= %(since)s AND timestamp <= %(until)s "
        "ORDER BY server_id, timestamp LIMIT {limit}"
    ),
    "host_memory_pct": (
        "SELECT toString(server_id), '', toUnixTimestamp64Milli(timestamp) / 1000, used_pct "
        "FROM zenplus.host_memory_metrics "
        "WHERE timestamp >= %(since)s AND timestamp <= %(until)s "
        "ORDER BY server_id, timestamp LIMIT {limit}"
    ),
    # Disk utilisation keeps its server-wide meaning (the mean over the
    # server's disks), now per collection instead of per window.
    "host_disk_util_pct": (
        "SELECT toString(server_id), '', toUnixTimestamp(timestamp) AS ts, avg(util_pct) "
        "FROM zenplus.host_disk_io_metrics "
        "WHERE timestamp >= %(since)s AND timestamp <= %(until)s "
        "GROUP BY server_id, ts ORDER BY server_id, ts LIMIT {limit}"
    ),
    "host_filesystem_pct": (
        "SELECT toString(server_id), mount, toUnixTimestamp64Milli(timestamp) / 1000, used_pct "
        "FROM zenplus.host_filesystem_metrics "
        "WHERE timestamp >= %(since)s AND timestamp <= %(until)s AND {capacity} "
        "ORDER BY server_id, mount, timestamp LIMIT {limit}"
    ),
}
# Server depth metrics (alerting plan G-9): swap, disk latency, NIC errors.
_HISTORY_SQL.update(hdm.HISTORY_SQL)
# Judged on per-sample history; host_clock_skew_s reads PostgreSQL.
THRESHOLD_METRICS = frozenset(_HISTORY_SQL) | {hdm.CLOCK_SKEW}
# Judged on one reading per pass (host_depth_metrics.Snap).
SNAPSHOT_METRICS = hdm.SNAPSHOT_METRICS


def fetch_host_history(metric: str, since: float, until: float) -> dict[str, dict[str, list]]:
    """{server_id: {dimension: [(epoch s, value), ...]}} for a threshold metric.

    The dimension is the mount for filesystems and "" otherwise. Raises when
    the history cannot be read; the caller then leaves every incident as it is.
    """
    from app.core.database import get_clickhouse_client

    sql = _HISTORY_SQL[metric].format(limit=HISTORY_ROW_LIMIT, capacity=ch_capacity_filter())
    rows = get_clickhouse_client().query(sql, parameters={
        "since": datetime.fromtimestamp(since, timezone.utc),
        "until": datetime.fromtimestamp(until, timezone.utc),
    }).result_rows
    if len(rows) >= HISTORY_ROW_LIMIT:
        raise RuntimeError(f"host alert history limit reached for {metric}")
    out: dict[str, dict[str, list]] = {}
    for sid, dim, stamp, value in rows:
        out.setdefault(str(sid), {}).setdefault(str(dim or ""), []).append(
            (float(stamp), None if value is None else float(value)))
    return out


async def _freshness_budgets(db: AsyncSession) -> dict[str, int]:
    """{server_id: seconds a sample stays current} from each agent's policy."""
    rows = (await db.execute(text(
        """SELECT DISTINCT ON (a.server_id) a.server_id, p.metric_interval_s, p.upload_interval_s
           FROM agents a
           LEFT JOIN agent_policies p ON p.id = a.policy_id
           WHERE a.server_id IS NOT NULL
           ORDER BY a.server_id, a.last_heartbeat_at DESC NULLS LAST, a.created_at DESC"""
    ))).all()
    return {str(r[0]): telemetry_freshness_seconds(r[1] if r[1] is not None else 30,
                                                   r[2] if r[2] is not None else 60)
            for r in rows}


async def _servers(db: AsyncSession) -> dict[str, str]:
    """{server_id: hostname} for agent servers that can be alerted on."""
    rows = (await db.execute(text(
        "SELECT id, hostname FROM servers "
        "WHERE collection_mode = 'agent' AND status <> 'disabled'"
    ))).all()
    return {str(r[0]): (r[1] or "server") for r in rows}


async def _server_scope_rows(db: AsyncSession) -> dict[str, dict]:
    """{server_id: {id, tags, _groups}} for rules scoped by tag or group, with
    group membership (dynamic groups and subgroups) for this pass."""
    rows = (await db.execute(text("SELECT id::text, tags FROM servers"))).all()
    from app.services.device_groups import membership
    groups = await membership.load(db, "server") or {}
    return {sid: {"id": sid, "tags": tags, "_groups": groups.get(sid, set())} for sid, tags in rows}


async def _resolve_out_of_scope(db: AsyncSession, rule, in_scope: set[str]) -> int:
    """Open incidents of a tag/group-scoped rule on servers that left its scope
    (tag removed, group membership changed) are resolved without a recovery
    notice, the way an exclusion resolves them: the rule no longer watches the
    server, so it cannot say the condition cleared."""
    from app.services import alert_workflow as wf
    rows = (await db.execute(text(
        "SELECT id, status, server_id::text AS sid FROM alerts WHERE server_id IS NOT NULL"
        " AND status IN ('pending','active','acknowledged')"
        " AND (rule_id = CAST(:rid AS uuid) OR (rule_id IS NULL AND metadata->>'rule_id' = :srid))"),
        {"rid": str(rule.id), "srid": str(rule.id)})).all()
    note = f"Rule “{rule.name}” no longer covers this server (its tag or group scope)"
    n = 0
    for row in rows:
        if row.sid in in_scope:
            continue
        await db.execute(text(
            "UPDATE alerts SET status = 'resolved', resolved_at = NOW(),"
            " metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:m AS jsonb) WHERE id = :id"),
            {"id": row.id, "m": json.dumps({"resolved_by": "out_of_scope", "resolution_note": note})})
        await wf.record_event(db, row.id, "resolved", source="rule_scope", reason=note, old_status=row.status,
                              new_status="resolved", detail={"rule_id": str(rule.id), "server_id": row.sid})
        n += 1
    return n


async def _server_ips(db: AsyncSession) -> dict[str, str]:
    """{server_id: primary IP} so a message names "Server app-01 (10.0.0.5)"."""
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(
                "SELECT id, host(primary_ip) FROM servers WHERE primary_ip IS NOT NULL"))).all()
    except Exception:
        logger.debug("server IPs unavailable for alert wording", exc_info=True)
        return {}
    return {str(r[0]): str(r[1] or "") for r in rows}


async def _gateway_config(db: AsyncSession, ch, gw_type: str) -> dict | None:
    gw_id = ch.gateway_id or (decrypt_config(ch.config)).get("gateway_id")
    if gw_id:
        row = (await db.execute(
            text("SELECT config, enabled FROM notification_gateways WHERE id = :id"),
            {"id": gw_id})).first()
    else:
        row = (await db.execute(text(
            "SELECT config, enabled FROM notification_gateways "
            "WHERE type = :t AND is_default = true LIMIT 1"
        ), {"t": gw_type})).first()
    if not row:
        return None
    # `enabled` is the column the Gateways page writes; config.enabled is only
    # whatever was in the blob when it was last saved. Honouring the column is
    # what makes "disable this gateway" actually stop delivery.
    if not row.enabled:
        return None
    return decrypt_config(row.config)


# ── Notification dispatch ────────────────────────────────────────────────────

_PHONE_NOISE = re.compile(r"[\s().\-]")


def _recipients(raw, kind: str) -> list[tuple[str, str]]:
    """[(dedupe key, address as configured)] for a channel's recipient list,
    in order and without repeats. Email keys are case-insensitive; phone keys
    ignore spacing and punctuation."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,;\r\n]+", str(raw or ""))
    for item in items:
        addr = str(item or "").strip()
        if not addr:
            continue
        key = addr.lower() if kind == "email" else _PHONE_NOISE.sub("", addr)
        identity = key if kind == "email" else key.removeprefix('+').removeprefix('00')
        if key and identity not in seen:
            seen.add(identity)
            out.append((key, addr))
    return out


def _unique_channels(channel_ids) -> list[str]:
    """Channel ids in order, each once (a rule listing a channel twice, or a
    caller merging two lists, would otherwise send it twice)."""
    return list(dict.fromkeys(str(c) for c in (channel_ids or []) if c not in (None, "")))


def _key_context(ctx: dict):
    """(alert_id, event) when this dispatch is keyed, else None."""
    from app.services import alert_delivery_log as dl

    alert_id = dl._uuid_or_none(ctx.get("alert_id"))
    event = str(ctx.get("delivery_event") or "").strip()
    if not alert_id or not event or not dl.keys_enabled():
        return None
    return alert_id, event[:64]


# Direct-to-person deliveries (ctx["recipients"], e.g. escalation targets
# resolved to a user's contact methods) are keyed and logged against this
# constant channel id; equal to notification_grouping.DIRECT_CHANNEL_ID.
DIRECT_CHANNEL_ID = "00000000-0000-0000-0000-0000000000e1"


def _direct_targets(ctx: dict) -> dict[str, list[tuple[str, str, dict]]]:
    """``ctx['recipients']`` by kind: {"email": [(key, address, entry)], "sms": [...]},
    in order, each address once (same normalization as channel recipients)."""
    out: dict[str, list[tuple[str, str, dict]]] = {"email": [], "sms": []}
    seen: set[tuple[str, str]] = set()
    for entry in ctx.get("recipients") or []:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").strip().lower()
        if kind not in out:
            continue
        for key, addr in _recipients([entry.get("address")], kind):
            if (kind, key) not in seen:
                seen.add((kind, key))
                out[kind].append((key, addr, entry))
    return out


async def _direct_gateway_row(db: AsyncSession, gw_type: str):
    """The gateway row direct-to-person deliveries of a type ("smtp" / "sms")
    use: the enabled default, else the only enabled gateway of that type (a
    single gateway nobody flagged as default is still the obvious route).
    None when there is no enabled gateway, or several and none is default."""
    rows = (await db.execute(text(
        "SELECT id, config, enabled, is_default FROM notification_gateways WHERE type = :t"
        " ORDER BY is_default DESC, created_at, id"), {"t": gw_type})).fetchall()
    enabled = [r for r in rows if r.enabled]
    for r in enabled:
        if r.is_default:
            return r
    return enabled[0] if len(enabled) == 1 else None


async def _default_gateway(db: AsyncSession, gw_type: str) -> dict | None:
    """Config of the gateway direct pages of a type use (see
    :func:`_direct_gateway_row`), or None."""
    row = await _direct_gateway_row(db, gw_type)
    return decrypt_config(row.config) if row is not None else None


async def direct_gateway_kinds(db: AsyncSession) -> set[str]:
    """Contact kinds ("email", "sms") that direct pages to people can reach
    now (a usable SMTP / SMS gateway exists). Read-only; for coverage checks."""
    out = set()
    for kind, gw_type in (("email", "smtp"), ("sms", "sms")):
        if await _direct_gateway_row(db, gw_type) is not None:
            out.add(kind)
    return out


def _mail_ctx(ctx: dict) -> dict:
    """The email_render context of an alert notification."""
    from app.api.v1.alert_engine import _clean_details

    mail_ctx = {
        "severity": ctx.get("severity"),
        "status": ctx.get("status"),
        "resolved": bool(ctx.get("resolved")) or (ctx.get("status") == "RESOLVED"),
        "title": ctx.get("rule_name"),
        "hostname": ctx.get("hostname"),
        "ip_address": ctx.get("ip_address"),
        # `body` is the prose written for mail; `message` is the
        # SMS line. Reading them the wrong way round put a 140-
        # character telegram in the callout of a full-width mail.
        "message": ctx.get("body") or ctx.get("message"),
        "notice": ctx.get("notice") or "",
        "details": _clean_details(ctx.get("details") or []),
        "headline_metric": ctx.get("headline_metric") or {},
        "action_url": ctx.get("action_url") or "",
        "timestamp": ctx.get("triggered_at"),
    }
    # Incident identity and lifecycle (alert_phrasing.incident_context).
    mail_ctx.update({k: ctx[k] for k in ap.INCIDENT_KEYS if ctx.get(k)})
    # Every alert mail about a known incident links to it ("View incident",
    # "Acknowledge"), also from senders that build no incident context.
    if not mail_ctx.get("incident_id") and ctx.get("alert_id"):
        mail_ctx["incident_id"] = str(ctx["alert_id"])
    # A sender whose mail differs from its webhook payload
    # (the service path's mail has no IP line) says so here.
    mail_ctx.update(ctx.get("email_overrides") or {})
    return mail_ctx


def _alerts_url(branding) -> str:
    """The dashboard's alert list ("" when the dashboard URL is unknown), in
    alert_engine._dashboard_url's order: APP_BASE_URL, then the company
    base_url (already loaded with the notification branding)."""
    from app.core.config import get_settings
    base = (get_settings().APP_BASE_URL or "").strip() or (getattr(branding, "base_url", "") or "").strip()
    return base.rstrip("/") + "/alerts" if base else ""


async def dispatch_to_channels(db: AsyncSession, channel_ids: list, ctx: dict) -> int:
    """Send an alert to notification channels. Best-effort; returns how many
    channels (and direct recipients) accepted it — or hold it in a digest.
    Every outcome is written to the delivery log (accepted / failed / skipped
    / held) against ``ctx['alert_id']`` if given.

    Channel ids are deduplicated, and so are recipients across the channels of
    one dispatch (an address on two email channels gets one mail;
    case-insensitive).

    Durable delivery (migrate-162): when ``ctx`` carries ``alert_id`` *and*
    ``delivery_event`` ("trigger", "recovery", "escalation:L2:r1", ...), each
    (channel, recipient) is claimed in ``alert_delivery_keys`` and the claim is
    committed before anything is sent, so this function COMMITS the caller's
    session. A delivery another worker, retry or earlier pass already claimed,
    accepted or left uncertain is skipped (and counted as delivered); a failed
    one is retried. The key records accepted / failed / uncertain — an error
    that may have come after the provider took the message is uncertain and is
    never re-sent. Without both keys this behaves as it always has.

    Further ``ctx`` keys (1.24.17):

    * ``recipients``: [{"kind": "email"|"sms", "address", "user_id", "label"}]
      delivered one by one through the default SMTP / SMS gateway, with the
      same cross-channel dedupe and delivery keys (channel id
      :data:`DIRECT_CHANNEL_ID`).
    * ``priority`` (P1..P4) and ``groupable`` (default False): a groupable
      P3/P4 trigger may be held into a digest by notification_grouping
      (grouping wait or per-recipient budget). P1/P2/critical, recoveries,
      escalations and reviews are never held. A held send counts as handled.
      A recovery whose trigger still waits in an open digest is listed there
      as already recovered instead of being sent on its own.
    * ``only_recipients``: restrict channels to these recipient keys (digest
      release); ``html_body``: a pre-rendered mail body.
    """
    from app.api.v1.alert_engine import _send_email, _send_sms, _dispatch_channel_result
    from app.services import alert_delivery_log as dl
    from app.services.alert_phrasing import sms_with_timestamp
    from app.services.sms_text import warn_if_long
    from app.services import alert_storm
    from app.services import notification_grouping as ng
    from app.services.email_render import alert_subject, build_alert_email_html, build_alert_email_text
    from app.services.regional_time import notification_branding, localize_text

    branding = await notification_branding(db)
    if not ctx.get("action_url"):
        # Senders that set no link (server, SNMP, APM, NetPath, UDT, syslog,
        # reminders) still get "View incident" / "Acknowledge" in the mail.
        ctx = {**ctx, "action_url": _alerts_url(branding)}
    # Every family: {site}/{group} filled, Site/Group detail rows, and the
    # regional event time for chat and webhook payloads (notification_context).
    from app.services import notification_context
    ctx = await notification_context.prepare(db, ctx, branding)
    # SIEM forwarding (docs/siem-forwarding.md): an alert's trigger, repeat and
    # end are queued for the destinations that take the alerts stream, beside
    # the channels and before storm/grouping gates. Never raises.
    from app.services import siem_forwarding
    await siem_forwarding.enqueue_alert(db, ctx)

    kind = dl.kind_from_ctx(ctx)
    keyed = _key_context(ctx)
    # Recipients this dispatch has already handled (or found already
    # delivered for this incident event), by dedupe key.
    covered: set[str] = set()
    # ... of which these were delivered (or claimed) by an earlier dispatch.
    prior = await dl.delivered_recipients(db, *keyed) if keyed else {}
    covered.update(prior)
    raw_only = ctx.get("only_recipients")
    only = None if raw_only is None else {str(k) for k in raw_only}
    # An alert storm replaces per-asset sends with one combined notification;
    # otherwise warning grouping / budgets may hold the send.
    gate = await alert_storm.gate_for(db, ctx, keyed) or await ng.gate_for(db, ctx, keyed)
    # Channels / direct recipients that accepted (or hold) this notification.
    credited: set[str] = set()

    class _Route:
        """One channel, or one direct recipient, of this dispatch."""

        def __init__(self, ch_id: str, credit_key: str, name=None, ctype=None):
            self.id, self.credit_key, self.name, self.type = ch_id, credit_key, name, ctype
            self.timer = dl.Timer()
            self.claimed: list[str] = []
            self.in_flight: list[str] = []
            self.sent: dict = {}    # what was handed to the transport (migrate-197)

        async def log(self, outcome: str, error=None):
            await dl.record(
                db, alert_id=ctx.get("alert_id"), rule_id=ctx.get("rule_id"),
                channel_id=self.id, channel_name=self.name, channel_type=self.type, kind=kind,
                outcome=outcome, error=error,
                latency_ms=self.timer.ms if outcome not in ("skipped", "held") else None,
                **(self.sent if outcome in ("accepted", "failed") else {}))

        async def claim(self, targets: list[tuple[str, str]]) -> tuple[list[tuple[str, str]], bool]:
            """Claim targets: (targets to send to, any already delivered).
            Unkeyed dispatches send to every target."""
            if not keyed or not dl._uuid_or_none(self.id):
                return targets, False
            fresh, already = [], False
            for key, addr in targets:
                key_id, state = await dl.claim_key(db, keyed[0], keyed[1], self.id, key)
                if key_id:
                    self.claimed.append(key_id)
                    fresh.append((key, addr))
                elif state is None:
                    fresh.append((key, addr))      # keys unavailable: send as before
                else:
                    # Another dispatch owns (or delivered) this recipient for
                    # this event: no other channel of ours sends it again.
                    covered.add(key)
                    already = already or state in dl.DELIVERED_STATES
            if self.claimed:
                await db.commit()                  # the claim is durable before the send
            return fresh, already

        async def finish(self, state: str, error=None):
            if self.claimed:
                await dl.finish_keys(db, self.claimed, state, error)
                await db.commit()

        async def gated(self, targets: list[tuple[str, str]], direct_kind: str | None = None):
            """Targets still to send now after the grouping/budget gate held
            (or folded) the rest; held ones count as handled."""
            if not gate:
                return targets
            rest, routed = await gate.route(db, channel_id=self.id, channel_name=self.name,
                                            channel_type=self.type or "", targets=targets,
                                            direct_kind=direct_kind)
            for r in routed:
                covered.update(k for k in r.keys if k)
                await self.log(r.log_outcome, r.log_text)
            if routed:
                credited.add(self.credit_key)
            return rest

        async def send_addresses(self, gw: dict, ctype: str, rcpt: str, targets) -> None:
            self.in_flight = [k for k, _ in targets]
            if ctype == "email":
                mail_ctx = _mail_ctx(ctx)
                mail_ctx['branding'] = branding
                for key in ('message', 'notice'):
                    mail_ctx[key] = localize_text(str(mail_ctx.get(key) or ''), branding)
                mail_ctx['details'] = [(label, localize_text(str(value), branding))
                                       for label, value in mail_ctx.get('details', [])]
                subject = localize_text(alert_subject(ctx["subject"], ctx), branding)
                body = localize_text(ctx.get('body') or '', branding) if ctx.get('html_body') else build_alert_email_text(mail_ctx)
                self.sent = dl.sent(subject=subject, content=body, recipients_count=len(targets))
                ok = await _send_email(gw, rcpt, subject, body,
                                       html_body=ctx.get("html_body") or build_alert_email_html(mail_ctx))
                skip_reason = "config: SMTP gateway has no host"
            else:
                # Gateway template placeholders the sender offers
                # (device path: {hostname}, {ip_address}, {status}).
                message = sms_with_timestamp(ctx["message"], ctx.get("triggered_at"), branding)
                warn_if_long(message)
                self.sent = dl.sent(content=message, recipients_count=len(targets))
                ok = await _send_sms(gw, rcpt, message,
                                     values=ctx.get("sms_template_values"))
                skip_reason = "config: SMS gateway is not a usable HTTP gateway"
            # Log first: the key's commit then makes both durable.
            if ok:
                credited.add(self.credit_key)
                covered.update(self.in_flight)
                await self.log("accepted")
                await self.finish("accepted")
            else:
                await self.log("skipped", skip_reason)
                await self.finish("failed", skip_reason)

        async def failed(self, exc: BaseException):
            logger.warning("alert notify: channel %s failed: %s", self.name or self.id, exc)
            outcome = dl.outcome_for_exception(exc)
            if outcome == "uncertain":
                covered.update(self.in_flight)   # it may have arrived: never twice
            await self.log("failed", exc if outcome == "failed"
                           else f"uncertain: {dl.sanitize_error(exc)}")
            if self.claimed:
                try:
                    await self.finish(outcome, exc)
                except Exception:
                    logger.warning("alert notify: could not record outcome for channel %s", self.id)

    for ch_id in _unique_channels(channel_ids):
        route = _Route(ch_id, ch_id)
        try:
            ch = (await db.execute(text(
                "SELECT name, type, config, gateway_id, enabled FROM notification_channels WHERE id = :id"
            ), {"id": ch_id})).first()
            if not ch:
                await route.log("skipped", "config: channel no longer exists")
                continue
            route.name, route.type = ch.name, ch.type
            if not ch.enabled:
                await route.log("skipped", "config: channel disabled")
                continue
            cfg = decrypt_config(ch.config)
            if ch.type in ("email", "sms"):
                field = "recipients" if ch.type == "email" else "phone_numbers"
                listed = _recipients(cfg.get(field, ""), ch.type)
                if only is not None:
                    listed = [(k, a) for k, a in listed if k in only]
                    if not listed:
                        await route.log("skipped", "config: the held recipients are no longer on this channel")
                        continue
                gw = await _gateway_config(db, ch, "smtp" if ch.type == "email" else "sms")
                if not listed or not gw:
                    what = "recipients" if ch.type == "email" else "phone numbers"
                    await route.log("skipped", f"config: no {what}" if not listed
                                    else f"config: no enabled {'SMTP' if ch.type == 'email' else 'SMS'} gateway")
                    continue
                # A recipient counts as covered only once a channel accepted
                # the message (or possibly did): a backup channel on another
                # gateway still reaches them when this one fails.
                targets = [(k, a) for k, a in listed if k not in covered]
                if not targets:
                    if any(k in prior for k, _ in listed):
                        credited.add(ch_id)     # an earlier dispatch of this event reached them
                        await route.log("skipped", "duplicate: already delivered for this event")
                    else:
                        await route.log("skipped", "duplicate: every recipient was already notified "
                                                   "for this event by another channel")
                    continue
                targets = await route.gated(targets)
                if not targets:
                    continue
                if ch.type == "sms":
                    # Each phone gets its own claim/outcome. A failed phone
                    # must not roll back a successful phone or prevent later
                    # recipients from being attempted.
                    for target in targets:
                        phone_route = _Route(ch_id, ch_id, name=ch.name, ctype=ch.type)
                        try:
                            fresh, already = await phone_route.claim([target])
                            if not fresh:
                                if already:
                                    credited.add(ch_id)
                                await phone_route.log("skipped", "duplicate: already delivered for this event")
                                continue
                            await phone_route.send_addresses(gw, "sms", target[1], fresh)
                        except Exception as exc:
                            await phone_route.failed(exc)
                    continue
                targets, already = await route.claim(targets)
                if not targets:
                    if already:
                        credited.add(ch_id)
                    await route.log("skipped", "duplicate: already delivered for this event")
                    continue
                rcpt = ", ".join(a for _, a in targets)
                await route.send_addresses(gw, ch.type, rcpt, targets)
            elif ch.type in ("webhook", "slack", "teams", "discord", "pagerduty"):
                if not await route.gated([("", "")]):
                    continue
                targets, already = await route.claim([("", "")])
                if not targets:
                    if already:
                        credited.add(ch_id)
                    await route.log("skipped", "duplicate: already delivered for this event")
                    continue
                route.sent = dl.webhook_sent(ch.type, ctx)
                ok, err = await _dispatch_channel_result(ch.type, cfg, ctx)
                if ok:
                    credited.add(ch_id)
                    await route.log("accepted")
                    await route.finish("accepted")
                elif err is not None:
                    outcome = dl.outcome_for_exception(err)
                    await route.log("failed", err if outcome == "failed"
                                    else f"uncertain: {dl.sanitize_error(err)}")
                    await route.finish(outcome, err)
                else:
                    await route.log("skipped", "config: no URL or routing key")
                    await route.finish("failed", "config: no URL or routing key")
            else:
                await route.log("skipped", f"config: unsupported channel type {ch.type}")
        except Exception as exc:
            await route.failed(exc)

    # Direct to person: one message per recipient through the default gateway.
    direct = _direct_targets(ctx)
    for dkind in ("email", "sms"):
        gw: dict | None | bool = None
        for key, addr, entry in direct[dkind]:
            route = _Route(DIRECT_CHANNEL_ID, f"direct:{dkind}:{key}",
                           name=str(entry.get("label") or ng.DIRECT_CHANNEL_NAME)[:255], ctype=dkind)
            try:
                if key in covered:
                    if key in prior:
                        credited.add(route.credit_key)
                        await route.log("skipped", "duplicate: already delivered for this event")
                    else:
                        await route.log("skipped", "duplicate: already notified for this event "
                                                   "by another channel")
                    continue
                if gw is None:
                    gw = await _default_gateway(db, "smtp" if dkind == "email" else "sms") or False
                if not gw:
                    await route.log("skipped", "config: no usable "
                                               f"{'SMTP' if dkind == 'email' else 'SMS'} gateway (none"
                                               " enabled, or several and none is the default)")
                    continue
                targets = await route.gated([(key, addr)], direct_kind=dkind)
                if not targets:
                    continue
                targets, already = await route.claim(targets)
                if not targets:
                    if already:
                        credited.add(route.credit_key)
                    await route.log("skipped", "duplicate: already delivered for this event")
                    continue
                await route.send_addresses(gw, dkind, addr, targets)
            except Exception as exc:
                await route.failed(exc)
    if gate is not None and gate.changed:
        await db.commit()
    return len(credited)


# ── Evaluation ───────────────────────────────────────────────────────────────

async def _recovery_holds(db: AsyncSession, metric: str, server_id: str) -> bool:
    """Whether the controller's recovery window holds a service/process reading back: the controller was
    down, so a list the agent could not deliver meanwhile must not read as a stopped service."""
    from app.services import controller_recovery as cr
    recovery = await cr.load(db)
    if not recovery:
        return False
    table = "server_service_inventory" if metric == "host_service_down" else "server_process_inventory"
    observed = (await db.execute(text(f"SELECT max(updated_at) FROM {table} WHERE server_id=:sid"),
                                 {"sid": server_id})).scalar()
    return bool(recovery.hold_missing(observed, datetime.now(timezone.utc).timestamp(), 180))


async def _stopped_services(db: AsyncSession, server_id: str, names: list[str]) -> dict[str, bool] | None:
    """{name: stopped} for the services a several-service rule watches on one server, matched ignoring
    case (the service control manager ignores it too); a service the server does not report reads as not
    stopped, like the one-service rule. None while the controller's recovery window holds readings back."""
    if await _recovery_holds(db, "host_service_down", server_id):
        return None
    stopped = {str(r[0]).lower() for r in (await db.execute(text(
        """SELECT DISTINCT lower(service_name) FROM server_service_inventory
           WHERE server_id = :sid
             AND lower(service_name) = ANY(CAST(:names AS text[]))
             AND lower(state) IN ('stopped','stop_pending','dead','failed','skipped','exited')"""
    ), {"sid": server_id, "names": [n.lower() for n in names]})).all()}
    return {n: n.lower() in stopped for n in names}


async def _evaluate_services(db: AsyncSession, rule, names: list[str], targets: list[str], opened: dict, *,
                             now: float, allowed: bool, counts: dict, servers: dict, ips: dict, branding,
                             parents: dict) -> None:
    """A "Service stopped" rule naming several services: one incident per server and service
    (``rule:<id>:service:<name>``). An incident of a service the rule no longer names, and the one-per-server
    incident the rule had while it named one service, are closed without a recovery notice unless the
    latter can continue as a service that is still stopped."""
    wanted = {n.lower(): n for n in names}
    for sid in targets:
        states = await _stopped_services(db, sid, names)
        if states is None:
            continue
        base = (sid, _dedupe(rule, None))
        legacy = opened.get(base)
        if legacy is not None:
            stopped = [n for n in names if states[n] and (sid, _dedupe(rule, n)) not in opened]
            if stopped:
                key = _dedupe(rule, stopped[0])
                await _stamp_state(db, legacy.id, {"dedupe": key, "service": stopped[0],
                                                   "legacy_dedupe": base[1]})
                opened[(sid, key)] = opened.pop(base)
            else:
                await _resolve_unwatched(db, rule, sid, "the single service it watched before", legacy)
                opened.pop(base, None)
                counts["resolved"] += 1
        for dim in sorted(_dims_open(rule, sid, opened)):
            if dim.lower() not in wanted:
                await _resolve_unwatched(db, rule, sid, f"service {dim}", opened.pop((sid, _dedupe(rule, dim))))
                counts["resolved"] += 1
        await db.commit()
        hostname = servers.get(sid, "server")
        for name in names:
            breach = states[name]
            await _apply_state(db, rule, sid, hostname, name, breach, 1.0 if breach else 0.0,
                               f"{name} {'stopped' if breach else 'running'}", allowed=allowed, counts=counts,
                               opened=opened.get((sid, _dedupe(rule, name))), ip_address=ips.get(sid, ""),
                               branding=branding, now=now, suppressed=parents.get(sid))
        await db.commit()


async def _current_value(db: AsyncSession, rule, server_id: str, ch_fleets: dict | None = None,
                         fs_worst: dict | None = None) -> tuple[bool, float, str] | None:
    """(breach, value, detail) for a service/process rule against one server,
    or None to skip. Threshold metrics are judged on history instead."""
    metric = rule.metric

    if metric in {"host_service_down", "host_process_down"} and await _recovery_holds(db, metric, server_id):
        return None

    if metric == "host_service_down":
        if not rule.target:
            return None
        row = (await db.execute(text(
            """SELECT count(*), max(service_name) FROM server_service_inventory
               WHERE server_id = :sid
                 AND service_name = :target
                 AND lower(state) IN ('stopped','stop_pending','dead','failed','skipped','exited')"""
        ), {"sid": server_id, "target": rule.target})).first()
        n = int(row[0] or 0)
        return n > 0, float(n), (f"{rule.target} stopped" if n else f"{rule.target} running")

    if metric == "host_process_down":
        if not rule.target:
            return None
        policy = (await db.execute(text(
            """SELECT p.metric_interval_s, p.upload_interval_s
               FROM agents a
               LEFT JOIN agent_policies p ON p.id = a.policy_id
               WHERE a.server_id = :sid
               ORDER BY a.last_heartbeat_at DESC NULLS LAST, a.created_at DESC
               LIMIT 1"""
        ), {"sid": server_id})).first()
        freshness_s = telemetry_freshness_seconds(
            policy[0] if policy else 30,
            policy[1] if policy else 60,
        )
        row = (await db.execute(text(
            """SELECT count(*) FROM server_process_inventory
               WHERE server_id = :sid AND lower(name) = lower(:target)
                 AND running = TRUE
                 AND updated_at >= NOW() - make_interval(secs => :ttl)"""
        ), {"sid": server_id, "target": rule.target, "ttl": freshness_s})).first()
        running = int(row[0] or 0) > 0
        return (not running), (0.0 if running else 1.0), (f"{rule.target} {'running' if running else 'not running'}")

    return None


def _message(rule, hostname: str, detail: str) -> str:
    return f"{rule.name}: {hostname} — {detail}"


def _render(template: str, variables: dict) -> str:
    for key, value in variables.items():
        template = template.replace(f"{{{key}}}", str(value))
    return template


def _float(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _dim_key(rule) -> str:
    """The dimension's part of the dedupe key and metadata: "mount" for
    filesystems, "disk", "nic" or "service" for the depth metrics."""
    if getattr(rule, "metric", None) == "host_service_down":
        return "service"      # a rule naming several services: one incident per service
    return hdm.DIMENSION_KEYS.get(getattr(rule, "metric", None), "mount")


def _dedupe(rule, dimension: str | None) -> str:
    """The incident identity: one per rule + server (+ mount, disk, NIC or service)."""
    return f"rule:{rule.id}" + (f":{_dim_key(rule)}:{dimension}" if dimension else "")


def _dims_open(rule, sid: str, opened: dict) -> set[str]:
    """Dimensions of this rule with an open incident on the server."""
    marker = f":{_dim_key(rule)}:"
    return {d.split(marker, 1)[1] for (osid, d) in opened if osid == sid and marker in d}


def _rule_conditions(rule) -> list[dict]:
    """The rule's condition for its metric, with any reset_threshold."""
    conditions = rule.conditions
    if isinstance(conditions, str):
        try:
            conditions = json.loads(conditions)
        except ValueError:
            conditions = None
    # The rule's own threshold/operator columns are authoritative (a generic
    # /alert-rules edit does not rebuild ``conditions``); the stored condition
    # only contributes its reset level.
    for c in conditions or []:
        if isinstance(c, dict) and c.get("metric") == rule.metric:
            return [{"metric": rule.metric, "operator": rule.operator or c.get("operator"),
                     "threshold": float(rule.threshold if rule.threshold is not None
                                        else (c.get("threshold") or 0)),
                     "reset_threshold": c.get("reset_threshold")}]
    return [{"metric": rule.metric, "operator": rule.operator,
             "threshold": float(rule.threshold or 0)}]


async def _open_alert_started(db: AsyncSession, server_id: str, dedupe: str):
    """When the open alert with this dedupe key was raised, or None."""
    return (await db.execute(text(
        """SELECT MIN(triggered_at) FROM alerts
           WHERE server_id = :sid AND status IN ('active', 'acknowledged')
             AND metadata->>'dedupe' = :dedupe"""
    ), {"sid": server_id, "dedupe": dedupe})).scalar()


async def _notify_rule(db: AsyncSession, rule, hostname: str, *, value: float | None = None,
                       detail: str = "", is_recovery: bool = False,
                       duration: str = "", alert_id=None, first_seen=None,
                       event: str | None = None, ip_address: str = "",
                       context: dict | None = None, branding=None,
                       lifecycle: str | None = None, dimension: str | None = None,
                       combined: dict | None = None) -> int:
    """Send a host metric alert, or its all-clear, in the shared house style.
    Returns how many channels accepted it. ``context`` carries a restart or
    shutdown's own facts; ``lifecycle`` "changed" announces a further event
    on an open incident; ``dimension`` is the filesystem's mount, which the
    sentence and the subject name ("Filesystem D: on Server srv-a ...")."""
    sev = rule.severity or "warning"
    threshold = _float(rule.threshold)
    numeric = (value is not None and rule.metric in THRESHOLD_METRICS | {hdm.FS_DAYS_LEFT}
               and math.isfinite(value))
    reading = ap.format_reading(rule.metric, value, rule.operator, threshold) if numeric else ""
    now = datetime.now(timezone.utc)
    incident = ap.incident_context(alert_id=alert_id, first_seen=first_seen, now=now,
                                   lifecycle=lifecycle or ("recovered" if is_recovery else "new")) if alert_id else {}
    label = ap.host_label(hostname, ip_address)
    target = (getattr(rule, "target", None) or "").strip()
    status_detail = None
    if (dimension or target) and rule.metric == "host_service_down":
        status_detail = f"service {dimension or target} " + ("is running again" if is_recovery else "has stopped")
    elif target and rule.metric == "host_process_down":
        status_detail = f"process {target} " + ("is running again" if is_recovery else "is not running")
    elif rule.metric == sa.AGENT_OFFLINE_METRIC and detail:
        # Whether ping still answers or reachability is unknown: the event
        # sentence says which ("...: agent silent for over 3 min;
        # reachability unknown: no ping check is configured ...").
        status_detail = detail
    elif dimension and rule.metric == hdm.AUTO_SERVICE_STOPPED:
        status_detail = (f"automatic service {dimension} "
                         + ("is running again" if is_recovery else "has stopped unexpectedly"))
    noun = _dimension_noun(rule, dimension)
    v = ap.rule_phrasing(_phrasing_rule(rule), hostname=label, is_recovery=is_recovery,
                         reading=reading, duration=duration,
                         value=value if numeric else None, value_context=context,
                         asset_type="Server", branding=branding, now=now,
                         status_detail=status_detail, noun=noun)
    if combined:
        # A combined rule says which conditions made it true, with readings:
        # "Server web-01 (10.0.0.5): host CPU 94% (limit 90%) and host memory 92% (limit 90%)."
        who = v.get("asset") or label
        words = (detail or "").rstrip(".")
        if is_recovery:
            v["event_sentence"] = (f"{who} is back within the rule's limits: {rc._lower_first(words, 1)}."
                                   if words else f"{who} is back within the rule's limits.")
        else:
            v["event_sentence"] = f"{who}: {rc._lower_first(words, 1)}." if words else f"{who}."
        v["matched_conditions"] = words
        sentence = (combined.get("label") or v.get("condition_label") or "").rstrip(".")
        v["condition_sentence"] = v["recovery_sentence"] = f"{sentence}." if sentence else ""
    if dimension:
        # "[WARNING] ALERT: Disk space — D: on srv-a (10.0.0.5)"
        v["host_suffix"] = f" — {dimension} on {label}"
    v.update({"rule_name": rule.name or "Alert", "hostname": hostname,
              "ip_address": ip_address or "", "severity": sev.upper(),
              "status": "RESOLVED" if is_recovery else "ALERT"})
    v.update(incident)
    # {site}, {group}, {site_suffix} of the server (notification_context).
    from app.services import notification_context
    v.update(await notification_context.asset_place(db, {"alert_id": alert_id}))
    return await dispatch_to_channels(db, rule.notify_channels or [], {
        "subject": _render(ap.DEFAULT_RECOVERY_EMAIL_SUBJECT if is_recovery
                           else ap.DEFAULT_EMAIL_SUBJECT, v),
        "body": _render(ap.DEFAULT_RECOVERY_EMAIL_BODY if is_recovery
                        else ap.DEFAULT_EMAIL_BODY, v),
        "message": _render(ap.DEFAULT_RECOVERY_SMS if is_recovery else ap.DEFAULT_SMS, v),
        "event_sentence": v.get("event_sentence"),
        "hostname": hostname, "ip_address": ip_address or "",
        "status": "RESOLVED" if is_recovery else "ALERT",
        "severity": sev, "resolved": is_recovery,
        "headline_metric": ap.headline_metric(rule.metric, value, rule.operator, threshold,
                                              label=noun)
                           if numeric else None,
        "details": [("Alert rule", rule.name),
                    (hdm.DIMENSION_NOUNS[_dim_key(rule)] if rule.metric in hdm.DIMENSION_KEYS
                     else "Instance", dimension),
                    ("Condition", v.get("condition_label")),
                    # `detail` carries what the evaluator measured — which
                    # filesystem, which service — and nothing else knows it.
                    ("Measured", None if context is not None else detail),
                    ("Active for", duration if is_recovery and context is None else None)],
        "triggered_at": now.isoformat(),
        "rule_id": str(rule.id), "rule_name": rule.name,
        "alert_id": str(alert_id) if alert_id else None,
        "delivery_event": event or ("recovery" if is_recovery else "trigger"),
        "is_recovery": is_recovery,
        **_funnel_fields(sev, getattr(rule, "priority", None), trigger=not is_recovery),
        **incident,
    })


def _phrasing_rule(rule):
    """A Device Down rule paging for a server is about the server, not ICMP:
    phrase it as server availability (its stored ping_status condition would
    say "stops responding to ping", which nobody measured)."""
    if getattr(rule, "metric", None) != "ping_status":
        return rule
    return {"metric": "host_unreachable", "operator": "eq", "threshold": 0, "conditions": None}


def _funnel_fields(severity, rule_priority, *, trigger: bool) -> dict:
    from app.services import alert_funnel
    return alert_funnel.notification_fields(severity, rule_priority, trigger=trigger)


def _dimension_noun(rule, dimension: str | None) -> str | None:
    """"Filesystem D:" for a filesystem rule's mount; None without one."""
    if not dimension:
        return None
    if rule.metric in hdm.DIMENSION_KEYS:
        return f"{hdm.DIMENSION_NOUNS[_dim_key(rule)]} {dimension}"
    return f"{ap.metric_noun(rule.metric)} {dimension}"


def _detail(rule, value: float | None, dimension: str | None) -> str:
    """What was measured, for the alert message and the Measured row, worded
    like the network alerts: "Host CPU 93.8% (limit 90%)", "Filesystem D:
    87.8% (limit 85%)"."""
    noun = _dimension_noun(rule, dimension) or ap.metric_noun(rule.metric)
    if value is None:
        return f"{noun}: no current reading"
    threshold = _float(rule.threshold)
    shown = ap.format_reading(rule.metric, value, rule.operator, threshold)
    limit = ap.format_threshold(rule.metric, threshold, rule.operator) if threshold is not None else ""
    return f"{noun} {shown}" + (f" (limit {limit})" if limit else "")


async def _stamp_state(db: AsyncSession, alert_id, meta: dict) -> None:
    await db.execute(text("UPDATE alerts SET metadata = COALESCE(metadata,'{}'::jsonb) "
                          "|| CAST(:meta AS jsonb) WHERE id = :id"),
                     {"id": alert_id, "meta": json.dumps(meta)})


@dataclass
class _Open:
    """An open incident as the pass read it."""
    id: object
    notified: str | None          # raw metadata->>'notified'
    triggered_at: object
    status: str


async def _open_incidents(db: AsyncSession, rule) -> dict[tuple[str, str], _Open]:
    """{(server_id, dedupe): open incident} for one rule, read once per pass:
    ``rule:<id>`` and every ``rule:<id>:<dimension key>:<dimension>``."""
    base = _dedupe(rule, None)
    rows = (await db.execute(text(
        """SELECT id, server_id::text, metadata->>'dedupe', metadata->>'notified',
                  triggered_at, status
           FROM alerts
           WHERE server_id IS NOT NULL AND status IN ('active', 'acknowledged')
             AND (metadata->>'dedupe' = :base OR starts_with(metadata->>'dedupe', :mounts))
           ORDER BY triggered_at"""
    ), {"base": base, "mounts": f"{base}:{_dim_key(rule)}:"})).all()
    return {(r[1], r[2]): _Open(r[0], r[3], r[4], r[5]) for r in rows}


async def _lock(db: AsyncSession, rule, sid: str, dimension: str | None) -> None:
    """Serialize one rule/server/dimension across workers (released on commit)."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"host:{rule.id}:{sid}:{dimension or ''}"})


def _rounded(value) -> float | None:
    """A reading as metadata stores it (JSON has no infinity)."""
    return round(value, 2) if value is not None and math.isfinite(value) else None


async def _in_cooldown(db: AsyncSession, rule, sid: str, dedupe: str, now: float,
                       exclude_alert_id=None) -> bool:
    """True while this rule's last notified trigger for this server (and
    dimension) is younger than the rule's cooldown (alerting plan 2.8, as
    network_alert_service._trigger_allowed). The trigger then waits: it is
    recorded not-notified (pending) and the next pass after the cooldown sends
    it if the condition still breaches. A trigger that never went out (quiet
    hours, dependency, an earlier cooldown) does not start a cooldown."""
    cooldown = int(getattr(rule, "cooldown", 0) or 0)
    if cooldown <= 0:
        return False
    row = (await db.execute(text(
        """SELECT 1 FROM alerts
            WHERE server_id = :sid AND metadata->>'dedupe' = :dedupe
              AND (CAST(:aid AS uuid) IS NULL OR id <> CAST(:aid AS uuid))
              AND metadata->>'notified' = 'true'
              AND COALESCE(CASE WHEN metadata->>'notified_at' ~ '^[0-9.]+$'
                                THEN (metadata->>'notified_at')::float8 END,
                           extract(epoch FROM triggered_at)) > :since
            LIMIT 1"""),
        {"sid": sid, "dedupe": dedupe, "aid": str(exclude_alert_id) if exclude_alert_id else None,
         "since": now - cooldown})).first()
    return row is not None


async def _apply_state(db: AsyncSession, rule, sid: str, hostname: str, dimension: str | None,
                       breach: bool, value: float | None, detail: str, *, allowed: bool,
                       counts: dict, opened: _Open | None, extra: dict | None = None,
                       availability_now: float | None = None, ip_address: str = "",
                       branding=None, message: str | None = None,
                       context: dict | None = None, now: float | None = None,
                       suppressed: dict | None = None, combined: dict | None = None,
                       recovery_detail: str | None = None) -> None:
    """Raise, continue or resolve one rule/server/dimension incident.

    ``opened`` is the open incident the pass read (None = none). A new one is
    only inserted under the dimension's advisory lock, and create_server_alert
    re-checks for an open row under it; every send happens after a commit.

    ``suppressed`` is the unhealthy parent device of a device -> server
    dependency (``_suppressing_parents``): the incident is recorded with
    ``suppressed_by_dependency`` and not notified, and its trigger is sent
    late, like a quiet-hours one, if it still breaches once the parent is
    healthy again. The rule's cooldown delays a trigger the same way.
    """
    dedupe = _dedupe(rule, dimension)
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    say = dict(ip_address=ip_address, branding=branding, context=context, dimension=dimension,
               combined=combined)
    if breach:
        if opened is None:
            await _lock(db, rule, sid, dimension)
            opening = _rounded(value)
            meta = {"rule_id": str(rule.id), "metric": rule.metric,
                    # `value` follows the current reading on every pass;
                    # `trigger_value` keeps the one the incident opened at
                    # (the stored message quotes it).
                    "value": opening, "trigger_value": opening,
                    "threshold": float(rule.threshold or 0),
                    # A send in flight is neither pending nor notified, so no
                    # other pass announces it again (alert_notify_state).
                    **ns.sending_metadata(), "data_state": "current", **(extra or {})}
            if dimension:
                meta[_dim_key(rule)] = dimension
            if suppressed:
                meta.update(suppressed_by_dependency=True, **suppressed)
            new_id = await create_server_alert(
                db, sid, severity=rule.severity or "warning",
                message=message or _message(rule, ap.host_label(hostname, ip_address), detail),
                source="host_metric", dedupe=dedupe, metadata=meta,
            )
            if new_id:
                # The incident's priority is fixed when it is raised.
                from app.services import alert_funnel
                await alert_funnel.stamp_priority(db, new_id, getattr(rule, "priority", None),
                                                  rule.severity or "warning")
            await db.commit()
            if not new_id:
                return  # silenced, or another evaluator opened it first
            counts["raised"] += 1
            # Quiet hours: the alert is recorded above; only the outbound
            # notification waits for the rule's schedule window.
            if allowed and suppressed:
                allowed = False     # one outage, one page: the parent's
            if allowed and sa.is_availability_rule(rule):
                allowed = await _availability_still_breaching(db, rule, sid, availability_now)
            if allowed and await _in_cooldown(db, rule, sid, dedupe, now, exclude_alert_id=new_id):
                allowed = False
                await _stamp_state(db, new_id, {"cooldown_until": now + int(rule.cooldown or 0)})
            if allowed:
                await _notify_rule(db, rule, hostname, value=value, detail=detail,
                                   alert_id=new_id,
                                   first_seen=await _open_alert_started(db, sid, dedupe), **say)
                await _stamp_state(db, new_id, {"notified_at": now})
            await ns.stamp(db, new_id, allowed)
            await db.commit()
            return
        if rule.metric in {"host_restart", "host_shutdown"} and message:
            # One incident may cover several lifecycle signals in its hold.
            # Keep its text aligned with the newest signal, without changing
            # its identity, acknowledgement or notification state.
            await db.execute(text("""UPDATE alerts SET message=:message
                WHERE id=:id AND message IS DISTINCT FROM :message"""),
                             {"id": opened.id, "message": message})
        await _stamp_state(db, opened.id, {"value": _rounded(value),
                                           "data_state": "current", **(extra or {})})
        if (opened.status == "active" and allowed and not suppressed
                and await ns.is_pending(db, opened.id)
                and not await server_condition_silenced(db, sid, dedupe)
                and not await _in_cooldown(db, rule, sid, dedupe, now, exclude_alert_id=opened.id)
                and await ns.claim_pending(db, opened.id)):
            # Trigger was suppressed by quiet hours and the host is still
            # breaching — announce it now the window has opened, otherwise the
            # breach is never reported at all. A snoozed condition stays quiet:
            # snoozing no longer closes the row. The claim (false -> sending)
            # is committed first, so no other pass sends it as well.
            await db.commit()
            if sa.is_availability_rule(rule) and not await _availability_still_breaching(db, rule, sid, availability_now):
                await ns.stamp(db, opened.id, False)
                await db.commit()
                return
            await _notify_rule(db, rule, hostname, value=value, detail=detail,
                               alert_id=opened.id, first_seen=opened.triggered_at, **say)
            await _stamp_state(db, opened.id, {"notified_at": now})
            await ns.stamp(db, opened.id, True)
            await db.commit()
        return
    if opened is None:
        return
    n = await resolve_server_alerts(db, sid, dedupe)
    counts["resolved"] += n
    await db.commit()
    # An all-clear for a page nobody received is noise; it follows the
    # trigger's fate, and says how long the host sat over the threshold.
    if n and ns.flag_means_notified(opened.notified) and getattr(rule, "recovery_alert", False):
        await _notify_rule(db, rule, hostname, value=value,
                           detail=recovery_detail if recovery_detail is not None else detail,
                           is_recovery=True, duration=ap.duration_between(opened.triggered_at),
                           alert_id=opened.id, first_seen=opened.triggered_at, **say)


async def _adopt_legacy_mount_incident(db: AsyncSession, rule, sid: str,
                                       latest: dict[str, float], opened: dict) -> None:
    """Filesystem incidents used to be one per server (``rule:<id>``, the
    worst mount). Re-key an open one to the mount that is worst now, so an
    upgrade continues it instead of announcing that mount again."""
    base = _dedupe(rule, None)
    legacy = opened.get((sid, base))
    if legacy is None or not latest:
        return
    mount = max(latest, key=lambda m: latest[m])
    key = _dedupe(rule, mount)
    if (sid, key) in opened:
        return
    await _stamp_state(db, legacy.id, {"dedupe": key, "mount": mount, "legacy_dedupe": base})
    opened[(sid, key)] = opened.pop((sid, base))


_RULES_SQL = (
    "SELECT id, name, metric, operator, threshold, severity, min_duration, {clear}, cooldown, "
    "notify_channels, server_id, target, recovery_alert, conditions, condition_logic, condition_tree, "
    "schedule_start, schedule_end, schedule_days, {prio}, "
    "trigger_on, device_id, group_id, device_type, location, scope_tag, "
    "service_check_id, service_check_group_id "
    "FROM alert_rules WHERE enabled = true AND (metric LIKE 'host\\_%' OR metric = 'ping_status')"
)
_warned_missing_clear_duration = False


async def _load_rules(db: AsyncSession) -> list:
    """Enabled host rules, plus the Device Down rules that also cover
    servers. Before migrate-162 the clear hold is the default."""
    global _warned_missing_clear_duration
    from app.services import alert_funnel
    prio = await alert_funnel.rule_priority_column(db)
    try:
        rows = (await db.execute(text(_RULES_SQL.format(clear="clear_duration", prio=prio)))).all()
    except Exception as exc:
        if "clear_duration" not in str(exc):
            raise
        await db.rollback()
        if not _warned_missing_clear_duration:
            logger.warning("alert_rules.clear_duration missing — run migrate-162; "
                           "using the default clear hold")
            _warned_missing_clear_duration = True
        rows = (await db.execute(text(_RULES_SQL.format(clear="NULL AS clear_duration", prio=prio)))).all()
    # A ping_status rule scoped to a device, group, type or location stays a
    # device-only rule.
    return [r for r in rows if r.metric.startswith("host_") or sa.is_down_rule(r)]


async def _availability_still_breaching(db, rule, sid, now=None):
    from app.services import controller_recovery as cr
    latest = (await sa.load_signals(db, sid)).get(sid)
    if latest is None:
        return False
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    state = sa.judge(latest, now, sa.down_after_seconds(rule), await cr.load(db))
    return sa.breach_for(rule, state) is True


async def _evaluate_availability(db: AsyncSession, rule, signals: dict, opened: dict, *,
                                 now: float, since: float, allowed: bool, counts: dict,
                                 ips: dict | None = None, branding=None, excluded=None) -> None:
    """Raise or resolve one availability rule against every server it covers
    (except servers this shared rule is disabled for)."""
    after_s = sa.down_after_seconds(rule)
    for sid, sig in signals.items():
        if not sa.rule_covers(rule, sig):
            continue
        if excluded and excluded.server(rule.id, sid):
            continue
        # A slow send for another target must not make this snapshot authoritative.
        from app.services import controller_recovery as cr
        sig = (await sa.load_signals(db, sid)).get(sid)
        if sig is None:
            continue
        state = sa.judge(sig, now, after_s, await cr.load(db))
        breach = sa.breach_for(rule, state)
        if breach is None:
            incident = opened.get((sid, _dedupe(rule, None)))
            if incident and state == "monitoring_interrupted":
                await _stamp_state(db, incident.id, {"data_state": "unknown",
                                   "monitoring_state": state})
            continue
        extra = {"availability": state, "down_after_s": after_s,
                 "reachability": sa.reachability(state, sig)}
        held = breach and sa.predates_paging(sig, since)
        if held:
            # Silent since before paging began: recorded, never sent (the
            # trigger stays suppressed, and so does its recovery).
            extra["paging"] = "held: silent since before server availability paging began"
        await _apply_state(db, rule, sid, sig.hostname, None, breach, None,
                           sa.describe(rule, state, sig, after_s),
                           allowed=allowed and not held, counts=counts,
                           opened=opened.get((sid, _dedupe(rule, None))), extra=extra,
                           availability_now=now, ip_address=(ips or {}).get(sid, ""),
                           branding=branding, now=now)
        if breach:
            # This incident replaces the sweep's built-in, unrouted alert.
            await resolve_server_alerts(db, sid, "agent_offline")


async def _lifecycle_meta(db: AsyncSession, sid: str, dedupe: str):
    """(open incident metadata, newest evidence already announced, epoch s)."""
    rows = (await db.execute(text(
        """SELECT status, metadata, triggered_at FROM alerts
           WHERE server_id = :sid AND metadata->>'dedupe' = :dedupe
           ORDER BY triggered_at DESC LIMIT 20"""), {"sid": sid, "dedupe": dedupe})).all()
    known, meta = 0.0, None
    for status, raw, triggered in rows:
        m = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        seen = m.get("lifecycle_latest_at")
        # Incidents from before 1.25.3 carry no evidence time: their trigger
        # time is at or after the evidence they announced.
        known = max(known, float(seen) if seen is not None
                    else (triggered.timestamp() if triggered else 0.0))
        if meta is None and status in ("active", "acknowledged"):
            meta = m
    return meta, known


async def _evaluate_lifecycle(db: AsyncSession, rule, sid: str, hostname: str, ip: str,
                              events: list, sig, *, now: float, hold_s: int, allowed: bool,
                              counts: dict, opened: _Open | None, branding) -> None:
    """Raise, extend or close one server restart/shutdown incident.

    A restart is an event. Its incident opens on new evidence (newer than
    anything already announced and inside the fire window, so agent backlog
    never pages), stays open for ``hold_s`` after the newest evidence, says
    "restarted again" (one notification per new boot) while open, and closes
    itself afterwards with what is known now: the agent reporting normally,
    or honestly not reporting.
    """
    from app.services import server_event_service as sev

    dedupe = _dedupe(rule, None)
    ctx = sev.lifecycle_context(rule.metric, events)
    meta, known = await _lifecycle_meta(db, sid, dedupe)
    who = ap.asset_label(hostname, ip, "Server")
    heartbeat = getattr(sig, "heartbeat_at", None) if sig is not None else None
    hb = heartbeat.timestamp() if heartbeat is not None else None
    reporting = hb is not None and now - hb < sa.DOWN_AFTER_S

    if opened is None:
        if ctx is None or ctx["latest_at"] <= known + 1e-6:
            return
        if now - ctx["latest_at"] >= min(sev.LIFECYCLE_FIRE_WINDOW_S, max(hold_s, 60)):
            return
        if ctx.get("boot_at") is not None:
            ctx["uptime_s"] = max(0.0, now - ctx["boot_at"])
        sentence = ap.event_sentence(rule.metric, who, ctx, branding=branding, now=now)
        extra = {"lifecycle_latest_at": ctx["latest_at"], "lifecycle_kind": ctx["kind"],
                 "boot_at": ctx.get("boot_at"), "first_boot_at": ctx.get("first_boot_at"),
                 "restart_count": ctx.get("restart_count"), "requested_at": ctx.get("requested_at"),
                 "event_at": ctx.get("event_at"), "hold_seconds": hold_s}
        await _apply_state(db, rule, sid, hostname, None, True, float(ctx["count"]), sentence,
                           allowed=allowed, counts=counts, opened=None, extra=extra,
                           ip_address=ip, branding=branding, message=sentence, context=ctx, now=now)
        return

    meta = meta or {}
    if ctx is not None and ctx["latest_at"] > float(meta.get("lifecycle_latest_at") or known) + 1e-6:
        # Newer evidence on the open incident. A new OS boot more than two
        # minutes after the one already announced is a further restart.
        old_boot = meta.get("boot_at")
        new_boot = ctx.get("boot_at")
        again = (rule.metric == "host_restart" and new_boot is not None and old_boot is not None
                 and new_boot > float(old_boot) + 120)
        count = int(meta.get("restart_count") or 1) + (1 if again else 0)
        merged = {**ctx, "restart_count": count,
                  "first_boot_at": meta.get("first_boot_at") or ctx.get("first_boot_at"),
                  "uptime_s": max(0.0, now - new_boot) if new_boot is not None else None}
        sentence = ap.event_sentence(rule.metric, who, merged, branding=branding, now=now)
        await _stamp_state(db, opened.id, {
            "lifecycle_latest_at": ctx["latest_at"], "lifecycle_kind": ctx["kind"],
            "boot_at": new_boot if new_boot is not None else old_boot,
            "restart_count": count, "event_at": ctx.get("event_at"), "hold_seconds": hold_s,
            "data_state": "current"})
        await db.execute(text("UPDATE alerts SET message=:m WHERE id=:id"),
                         {"id": opened.id, "m": sentence})
        await db.commit()
        if again and allowed and ns.flag_means_notified(opened.notified):
            await _notify_rule(db, rule, hostname, alert_id=opened.id, first_seen=opened.triggered_at,
                               ip_address=ip, context=merged, branding=branding, lifecycle="changed",
                               event=f"restart:{int(new_boot)}")
        return

    newest = float(meta.get("lifecycle_latest_at") or known or now)
    if now - newest < hold_s:
        # Still inside the hold: continue (and announce a quiet-hours trigger).
        await _apply_state(db, rule, sid, hostname, None, True, None, "", allowed=allowed,
                           counts=counts, opened=opened, ip_address=ip, branding=branding,
                           context={**meta, "kind": meta.get("lifecycle_kind")}, now=now)
        return
    closing = {"boot_at": meta.get("boot_at"), "event_at": meta.get("event_at"),
               "kind": meta.get("lifecycle_kind"), "heartbeat_at": hb,
               "agent_reporting": reporting and (meta.get("boot_at") is None or hb >= float(meta["boot_at"]))
               and (meta.get("event_at") is None or rule.metric != "host_shutdown"
                    or hb > float(meta["event_at"]))}
    await _apply_state(db, rule, sid, hostname, None, False, None, "", allowed=allowed,
                       counts=counts, opened=opened, ip_address=ip, branding=branding,
                       context=closing, now=now)


# ── Dependencies (G-13) ──────────────────────────────────────────────────────

# The parent device of a device -> server dependency that suppresses the
# server's alerts, worst status first (the device path's order).
_PARENTS_SQL = """
SELECT DISTINCT ON (td.child_server_id)
       td.child_server_id::text, td.id::text, td.parent_device_id::text, p.hostname, p.status,
       td.dependency_type
  FROM topology_dependencies td JOIN devices p ON p.id = td.parent_device_id
 WHERE td.child_server_id IS NOT NULL AND td.enabled AND td.suppress_alerts
   AND p.status IN ('down', 'degraded', 'unknown')
 ORDER BY td.child_server_id,
          CASE p.status WHEN 'down' THEN 1 WHEN 'degraded' THEN 2 ELSE 3 END, td.updated_at DESC"""


async def _suppressing_parents(db: AsyncSession) -> dict[str, dict]:
    """{server_id: the unhealthy parent that suppresses its alerts}. Never
    raises (before migrate-203 there are no device -> server rows)."""
    try:
        async with db.begin_nested():
            rows = (await db.execute(text(_PARENTS_SQL))).all()
    except Exception:
        logger.debug("server dependencies unavailable", exc_info=True)
        return {}
    return {r[0]: {"dependency_id": r[1], "parent_device_id": r[2], "parent_hostname": r[3],
                   "parent_status": r[4], "dependency_type": r[5]} for r in rows}


# ── Snapshot metrics (host_depth_metrics) ────────────────────────────────────

async def _snapshot_readings(db: AsyncSession, rule, now: float, budgets: dict, default_budget: int,
                             cache: dict) -> dict:
    """{server: {dimension: Snap}} for a snapshot rule (None for a server
    that cannot be judged now). Raises when the source cannot be read."""
    if rule.metric == hdm.FS_DAYS_LEFT:
        if "forecast" not in cache:
            cache["forecast"] = await asyncio.to_thread(hdm.cached_fs_forecast, now)
        return hdm.fs_days_left_readings(cache["forecast"], budgets, default_budget, now)
    # host_auto_service_stopped
    if "services" not in cache:
        async with db.begin_nested():
            cache["services"] = await hdm.load_service_snapshots(db)
    latest, rows = cache["services"]
    patterns = hdm.exclude_patterns(getattr(rule, "target", None))
    candidates = hdm.stopped_candidates(rows, patterns)
    codes = cache.setdefault("exit_codes", {})
    missing = {p for p in candidates if p not in codes}
    if missing:
        found = await asyncio.to_thread(hdm.fetch_exit_codes, missing)
        codes.update({p: found.get(p, (None, None)) for p in missing})
    return hdm.auto_service_readings(latest, rows, codes, patterns=patterns, freshness=budgets,
                                     default_fresh=default_budget, now=now)


def _snapshot_condition(rule) -> dict:
    """{metric, operator, threshold, reset_threshold}: the stored reset level,
    else one day on the healthy side for the filesystem forecast."""
    cond = dict(_rule_conditions(rule)[0])
    if rule.metric == hdm.AUTO_SERVICE_STOPPED:
        # A condition, not a level: a stopped service reads 1.
        return {"metric": rule.metric, "operator": ">", "threshold": 0.0, "reset_threshold": None}
    if cond.get("reset_threshold") is None and cond.get("operator") in ("<", "<=", "lt", "lte"):
        cond["reset_threshold"] = float(cond["threshold"]) + 1.0
    return cond


def _snapshot_detail(rule, dim: str, snap) -> str:
    noun = _dimension_noun(rule, dim) or ap.metric_noun(rule.metric)
    if rule.metric == hdm.AUTO_SERVICE_STOPPED:
        return f"Automatic service {dim} {snap.detail}".strip()
    threshold = _float(rule.threshold)
    limit = f" (limit {ap.format_threshold(rule.metric, threshold, rule.operator)})" if threshold is not None else ""
    return f"{noun} {snap.detail}{limit}"


async def _evaluate_snapshot(db: AsyncSession, rule, targets: list[str], readings: dict, opened: dict, *,
                             now: float, allowed: bool, counts: dict, servers: dict, ips: dict, branding,
                             overrides, server_groups: dict, parents: dict) -> None:
    """Raise, continue or resolve each server/dimension of a snapshot rule.

    The breach hold (min_duration) and clear hold (clear_duration) are kept in
    service_metric_alert_state; an unknown reading keeps everything as it is.
    A dimension that is no longer watched (an automatic service excluded,
    uninstalled or no longer automatic in a current snapshot) is resolved
    without a recovery notice."""
    from app.services import service_metric_alert_service as smas
    from app.services import alert_rule_overrides as ovr
    from app.services.network_conditions import clear_hold_seconds
    at = datetime.fromtimestamp(now, timezone.utc)
    gone_when_absent = rule.metric == hdm.AUTO_SERVICE_STOPPED
    gone: list[str] = []      # hold rows of dimensions no longer watched
    # Every hold of this rule, read once (a server has a hundred automatic services).
    holds = {r[0]: (smas._aware(r[1]), smas._aware(r[2])) for r in (await db.execute(text(
        "SELECT asset_key, breach_since, clear_since FROM service_metric_alert_state"
        " WHERE rule_id = :rid AND asset_key LIKE 'host:%'"), {"rid": str(rule.id)})).all()}
    for sid in targets:
        per = readings.get(sid)
        dims = set(per or {}) | _dims_open(rule, sid, opened)
        for dim in sorted(dims):
            current = opened.get((sid, _dedupe(rule, dim)))
            snap = (per or {}).get(dim)
            if snap is None and per is not None and gone_when_absent:
                snap = hdm.Snap(None, state=hdm.GONE)
            key = f"host:{sid}:{dim}"
            if snap is not None and snap.state == hdm.GONE:
                if current is not None:
                    await _resolve_unwatched(db, rule, sid, dim, current)
                    counts["resolved"] += 1
                if key in holds:
                    gone.append(key)
                continue
            override = overrides.find(rule.id, server_id=sid, groups=server_groups.get(sid),
                                      instance=dim) if overrides else None
            e_rule = ovr.apply(rule, override) if override is not None else rule
            condition = _snapshot_condition(e_rule)
            value = snap.value if snap is not None else None
            breach_since, clear_since = holds.get(key, (None, None))
            if (current is None and breach_since is None
                    and (value is None or not smas.cmp(value, condition["operator"], condition["threshold"]))):
                continue      # healthy or unknown, nothing open, no hold running: nothing to do
            d = smas.decide(value=value, condition=condition, open_incident=current is not None,
                            breach_since=breach_since, clear_since=clear_since,
                            hold_s=int(e_rule.min_duration or 0),
                            clear_hold_s=clear_hold_seconds(getattr(e_rule, "clear_duration", None)),
                            now=at)
            if (d.breach_since, d.clear_since) != (breach_since, clear_since):
                await smas._save_state(db, rule.id, key, d.breach_since, d.clear_since,
                                       _rounded(value), at)
            hostname = servers.get(sid, "server")
            extra = {"data_state": "current", **(snap.context if snap is not None else {}),
                     **({"override": override.summary()} if override else {})}
            if d.action == "raise":
                await _apply_state(db, e_rule, sid, hostname, dim, True, value,
                                   _snapshot_detail(e_rule, dim, snap), allowed=allowed, counts=counts,
                                   opened=None, extra=extra, ip_address=ips.get(sid, ""),
                                   branding=branding, now=now, suppressed=parents.get(sid))
            elif d.action == "resolve":
                await _apply_state(db, e_rule, sid, hostname, dim, False, value,
                                   _snapshot_detail(e_rule, dim, snap), allowed=allowed, counts=counts,
                                   opened=current, ip_address=ips.get(sid, ""), branding=branding,
                                   now=now)
            elif current is not None:
                if value is None:
                    await _stamp_state(db, current.id, {"data_state": (snap.state if snap else "no_data")})
                elif d.clear_since is not None:
                    await _stamp_state(db, current.id, {"data_state": "pending_clear", "value": _rounded(value),
                                       "cleared_seconds": round((at - d.clear_since).total_seconds())})
                else:
                    # Still breaching: continue (and send a trigger that waited).
                    await _apply_state(db, e_rule, sid, hostname, dim, True, value,
                                       _snapshot_detail(e_rule, dim, snap), allowed=allowed,
                                       counts=counts, opened=current, extra=extra,
                                       ip_address=ips.get(sid, ""), branding=branding, now=now,
                                       suppressed=parents.get(sid))
            await db.commit()
    if gone:
        await db.execute(text("DELETE FROM service_metric_alert_state WHERE rule_id = :rid"
                              " AND asset_key = ANY(CAST(:keys AS text[]))"),
                         {"rid": str(rule.id), "keys": gone})
        await db.commit()


async def _resolve_unwatched(db: AsyncSession, rule, sid: str, dim: str, current) -> None:
    """Close an incident the rule no longer watches, without a recovery notice
    (it cannot say the condition cleared)."""
    from app.services import alert_workflow as wf
    note = f"Rule “{rule.name}” no longer watches {dim} on this server"
    await db.execute(text(
        "UPDATE alerts SET status = 'resolved', resolved_at = NOW(),"
        " metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:m AS jsonb) WHERE id = :id"
        " AND status IN ('active', 'acknowledged')"),
        {"id": current.id, "m": json.dumps({"resolved_by": "not_watched", "resolution_note": note})})
    await wf.record_event(db, current.id, "resolved", source="rule_scope", reason=note,
                          old_status=current.status, new_status="resolved",
                          detail={"rule_id": str(rule.id), "server_id": sid, "dimension": dim})


async def _load_history(db: AsyncSession, metric: str, lookback: float, now: float, cache: dict,
                        *, rule_id=None) -> dict | None:
    """{server: {dimension: series}} for a threshold metric, read once per
    pass and lookback; None when it cannot be read (alerts are preserved)."""
    key = (metric, lookback)
    if key not in cache:
        try:
            if metric == hdm.CLOCK_SKEW:
                async with db.begin_nested():
                    cache[key] = await hdm.fetch_clock_skew_history(db, now - lookback, now)
            else:
                cache[key] = await asyncio.to_thread(fetch_host_history, metric, now - lookback, now)
            if metric == hdm.DISK_LATENCY and cache[key]:
                # The Windows agent's disk times are whole seconds: not usable.
                windows = await hdm.windows_server_ids(db)
                cache[key] = {sid: dims for sid, dims in cache[key].items() if sid not in windows}
        except Exception:
            logger.exception("host rule %s history unavailable for %s; preserving alerts", rule_id, metric)
            cache[key] = None
    return cache[key]


# ── Combined rules (condition_tree, rule_conditions) ─────────────────────────

def _latest(series: list, now: float, fresh: float) -> float | None:
    """The newest sample at or before now, if it is fresh; else unknown."""
    for ts, value in reversed(series or []):
        if ts > now:
            continue
        if value is None or not math.isfinite(value) or now - ts >= fresh:
            return None
        return value
    return None


async def _tree_readings(db: AsyncSession, conditions: list[dict], targets: list[str], *, now: float,
                         budgets: dict, default_budget: int, max_budget: int, history_cache: dict,
                         snapshot_cache: dict) -> dict[str, dict[str, rc.LeafReading]] | None:
    """{server: {condition id: LeafReading}} for server conditions, each
    source read once per pass. None when a source cannot be read at all (the
    caller then leaves every incident as it is)."""
    out: dict[str, dict[str, rc.LeafReading]] = {sid: {} for sid in targets}
    lookback = max(2 * min(max_budget, MAX_LOOKBACK_BUDGET_S), MIN_LOOKBACK_S)
    for c in conditions:
        cid, metric, target = c["id"], c["metric"], c.get("target")
        spec = rc.SERVER_METRICS[metric]
        if metric in THRESHOLD_METRICS:
            history = await _load_history(db, metric, lookback, now, history_cache)
            if history is None:
                return None
            for sid in targets:
                fresh = budgets.get(sid, default_budget)
                dims = history.get(sid)
                if not dims:
                    out[sid][cid] = rc.LeafReading(known=False)       # no samples: unknown
                    continue
                if spec.instance is None:
                    out[sid][cid] = rc.LeafReading({"": _latest(dims.get("", []), now, fresh)})
                elif target:
                    out[sid][cid] = rc.LeafReading({target: _latest(dims.get(target, []), now, fresh)})
                else:
                    out[sid][cid] = rc.LeafReading({d: _latest(s, now, fresh) for d, s in dims.items()})
        elif metric in SNAPSHOT_METRICS:
            try:
                snaps = await _snapshot_readings(
                    db, SimpleNamespace(metric=metric, target=target if spec.target == "exclude" else None),
                    now, budgets, default_budget, snapshot_cache)
            except Exception:
                logger.exception("combined rule readings unavailable for %s; preserving alerts", metric)
                return None
            for sid in targets:
                per = snaps.get(sid)
                if per is None:
                    out[sid][cid] = rc.LeafReading(known=False)
                    continue
                per = {d: v for d, v in per.items() if v.state != hdm.GONE}
                if target and spec.target == "optional":
                    per = {target: per.get(target, hdm.Snap(None, state="no_data"))}
                out[sid][cid] = rc.LeafReading({d: v.value for d, v in per.items()},
                                               details={d: v.detail for d, v in per.items() if v.detail})
        else:
            # Service / process state from the inventories (one reading now).
            probe = SimpleNamespace(metric=metric, target=target)
            for sid in targets:
                res = await _current_value(db, probe, sid)
                if res is None:
                    out[sid][cid] = rc.LeafReading(known=False)
                    continue
                breach, _value, _detail = res
                out[sid][cid] = rc.LeafReading({target: 1.0 if breach else 0.0})
    return out


async def server_readings(db: AsyncSession, conditions: list[dict], server_ids: list[str], *, now: float,
                          caches: dict | None = None) -> dict[str, dict[str, rc.LeafReading]] | None:
    """Server conditions for other subjects' linked servers (combined_rule_service).
    A server in maintenance reads as unknown."""
    if not conditions or not server_ids:
        return {sid: {} for sid in server_ids}
    caches = caches if caches is not None else {}
    if "budgets" not in caches:
        caches["budgets"] = await _freshness_budgets(db)
        from app.services import maintenance_windows
        caches["maintained"] = await maintenance_windows.active_server_ids(db)
    budgets = caches["budgets"]
    default_budget = telemetry_freshness_seconds(30, 60)
    out = await _tree_readings(db, conditions, server_ids, now=now, budgets=budgets,
                               default_budget=default_budget, max_budget=max([default_budget, *budgets.values()]),
                               history_cache=caches.setdefault("history", {}),
                               snapshot_cache=caches.setdefault("snapshot", {}))
    if out is not None:
        for sid in caches["maintained"] & set(server_ids):
            out[sid] = {c["id"]: rc.LeafReading(known=False) for c in conditions}
    return out


async def _linked_device_readings(db: AsyncSession, conditions: list[dict], targets: list[str], *,
                                  now: float, links: dict, devices_cache: dict) -> dict | None:
    """Conditions on each server's linked device (``on: device``)."""
    from app.services import combined_readers as cr
    from app.services import maintenance_windows
    wanted = {links[sid] for sid in targets if links.get(sid)}
    if "devices" not in devices_cache:
        devices_cache["devices"] = await cr.load_devices(db, wanted)
        devices_cache["maintained"] = await maintenance_windows.active_device_ids(db)
    devices = {d: v for d, v in devices_cache["devices"].items() if d in wanted}
    try:
        per_device = await cr.device_readings(db, devices, conditions, now=now,
                                              unknown=set(devices_cache["maintained"]))
    except Exception:
        logger.exception("combined rule: linked device readings unavailable; preserving alerts")
        return None
    names = {d: v.hostname for d, v in devices.items()}
    return cr.relink({sid: links.get(sid) for sid in targets}, per_device, conditions, names)


async def _evaluate_tree(db: AsyncSession, rule, tree: dict, targets: list[str], readings: dict,
                         opened: dict, *, now: float, allowed: bool, counts: dict, servers: dict,
                         ips: dict, branding, overrides, server_groups: dict, parents: dict) -> None:
    """Raise, continue or resolve each server's incident of a combined rule.

    The tree is judged on this pass's readings (rule_conditions.judge); the
    breach hold (min_duration), the clear hold (clear_duration) and each
    condition's own hold count passes in combined_rule_state. An unknown
    result changes nothing and restarts the rule's holds, as for every other
    rule."""
    from app.services import alert_rule_overrides as ovr
    from app.services import combined_readers as cr
    from app.services.network_conditions import clear_hold_seconds
    at = datetime.fromtimestamp(now, timezone.utc)
    states = await cr.load_states(db, rule.id)
    label = rc.tree_label(tree)
    for sid in targets:
        key = f"server:{sid}"
        current = opened.get((sid, _dedupe(rule, None)))
        override = overrides.find(rule.id, server_id=sid, groups=server_groups.get(sid),
                                  instance=None) if overrides else None
        e_rule = ovr.apply(rule, override) if override is not None else rule
        e_tree = rc.apply_override(tree, override)
        per = readings.get(sid, {})
        hold = states.get(key) or cr.HoldState()
        result = rc.judge(e_tree, per, active=current is not None, leaf_since=hold.leaf_since, now=now)
        if current is None and hold.breach_since is None and result.state is not True \
                and result.leaf_since == hold.leaf_since:
            continue        # healthy or unknown, nothing open, no hold running
        st = rc.step(result.state, open_incident=current is not None, breach_since=hold.breach_since,
                     clear_since=hold.clear_since, hold_s=int(e_rule.min_duration or 0),
                     clear_hold_s=clear_hold_seconds(getattr(e_rule, "clear_duration", None)), now=at)
        new = cr.HoldState(st.breach_since, st.clear_since, result.leaf_since)
        if (new.breach_since, new.clear_since, new.leaf_since) != (hold.breach_since, hold.clear_since,
                                                                   hold.leaf_since):
            await cr.save_state(db, rule.id, key, new, at)
        hostname = servers.get(sid, "server")
        say = dict(allowed=allowed, counts=counts, ip_address=ips.get(sid, ""), branding=branding,
                   now=now, combined={"label": label})
        extra = {"combined": True, "data_state": "current",
                 "matched": rc.matched_metadata(e_tree, result),
                 "condition_states": rc.states_metadata(result),
                 **({"override": override.summary()} if override else {})}
        if st.action == "raise":
            await _apply_state(db, e_rule, sid, hostname, None, True, None, rc.describe(e_tree, result, per),
                               opened=None, extra=extra, suppressed=parents.get(sid), **say)
        elif st.action == "resolve":
            await _apply_state(db, e_rule, sid, hostname, None, False, None, rc.describe(e_tree, result, per),
                               opened=current,
                               recovery_detail=rc.describe(e_tree, result, per, matched_only=False), **say)
        elif st.action == "continue":
            await _apply_state(db, e_rule, sid, hostname, None, True, None, rc.describe(e_tree, result, per),
                               opened=current, extra=extra, suppressed=parents.get(sid), **say)
        elif current is not None:
            if result.state is None:
                await _stamp_state(db, current.id, {"data_state": "no_data",
                                                    "condition_states": rc.states_metadata(result)})
            elif st.clear_since is not None:
                await _stamp_state(db, current.id, {
                    "data_state": "pending_clear", "condition_states": rc.states_metadata(result),
                    "cleared_seconds": round((at - st.clear_since).total_seconds())})
        await db.commit()


async def evaluate_host_rules(db: AsyncSession, *, now: float | None = None) -> dict[str, int]:
    rules = await _load_rules(db)
    if not rules:
        return {"rules": 0, "raised": 0, "resolved": 0}

    from app.services.alert_schedule import notifications_allowed, get_configured_timezone
    from app.services.network_conditions import clear_hold_seconds, evaluate, validate_conditions
    from app.services.regional_time import notification_branding
    from app.services import server_event_service as sev
    _tz = await get_configured_timezone(db)
    branding = await notification_branding(db)
    servers = await _servers(db)
    ips = await _server_ips(db)
    lifecycle_window = max([sev.LIFECYCLE_FIRE_WINDOW_S] + [
        sev.lifecycle_hold_seconds(getattr(r, "clear_duration", None)) + 60
        for r in rules if r.metric in {"host_restart", "host_shutdown"}])
    budgets = await _freshness_budgets(db)
    default_budget = telemetry_freshness_seconds(30, 60)
    max_budget = max([default_budget, *budgets.values()])
    now = datetime.now(timezone.utc).timestamp() if now is None else now

    history_cache: dict[tuple[str, int], dict | None] = {}
    snapshot_cache: dict = {}
    device_links: dict | None = None      # combined rules: server -> linked device
    linked_devices: dict = {}
    lifecycle = None
    from app.services import file_change_alerts as fca
    from app.services import process_exec_alerts as pea
    from app.services import windows_event_alerts as wea
    windows_pruned = False
    files_pruned = False
    execs_pruned = False
    signals: dict | None = None
    since = 0.0
    counts = {"raised": 0, "resolved": 0}
    from app.services import alert_rule_exclusions
    from app.services import alert_rule_exclusions as rx
    excluded = await alert_rule_exclusions.load(db)
    # Maintenance windows (alerting plan 2.7): servers in maintenance now are
    # not judged at all. Their open incidents stay open, unchanged and quiet;
    # the first pass after the window judges them again.
    from app.services import maintenance_windows
    maintained = await maintenance_windows.active_server_ids(db)
    # Device -> server dependencies (G-13): servers behind an unhealthy parent.
    parents = await _suppressing_parents(db)
    scoped_servers: dict | None = None
    # Per-server overrides (migrate-193), once per pass, with server group membership.
    from app.services import alert_rule_overrides as ovr
    overrides = await ovr.load(db)
    server_groups: dict = {}
    if overrides:
        from app.services.device_groups import membership
        server_groups = await membership.load(db, "server") or {}
    for rule in rules:
        allowed = notifications_allowed(
            getattr(rule, "schedule_start", None), getattr(rule, "schedule_end", None),
            getattr(rule, "schedule_days", None), _tz,
        )
        targets = [str(rule.server_id)] if rule.server_id else list(servers)
        if not rule.server_id and (getattr(rule, "scope_tag", None) or getattr(rule, "group_id", None)):
            # Tag / group scope (servers classified by tags or dynamic groups).
            if scoped_servers is None:
                scoped_servers = await _server_scope_rows(db)
            targets = [sid for sid in targets if rx.server_scope_covers(rule, scoped_servers.get(sid) or {"id": sid})]
            await _resolve_out_of_scope(db, rule, set(targets))
        if excluded:
            # A shared rule disabled for single servers (migrate-187) skips them.
            targets = [sid for sid in targets if not excluded.server(rule.id, sid)]
        if maintained and not sa.is_availability_rule(rule):
            # Availability rules read maintenance through their own signals.
            targets = [sid for sid in targets if sid not in maintained]

        opened = await _open_incidents(db, rule)

        tree = rc.parse(getattr(rule, "condition_tree", None))
        if tree is not None:
            try:
                tree = rc.validate_tree(tree, "server")
            except rc.TreeError as exc:
                logger.error("host rule %s skipped: %s", rule.id, exc)
                continue
            from app.services import combined_readers as cr
            parts = cr.split(tree)
            readings = await _tree_readings(db, parts.get("self", []), targets, now=now, budgets=budgets,
                                            default_budget=default_budget, max_budget=max_budget,
                                            history_cache=history_cache, snapshot_cache=snapshot_cache)
            if readings is not None and parts.get("device"):
                if device_links is None:
                    device_links = await cr.server_device_links(db)
                linked = await _linked_device_readings(db, parts["device"], targets, now=now,
                                                       links=device_links, devices_cache=linked_devices)
                if linked is None:
                    readings = None
                else:
                    for sid in targets:
                        readings[sid].update(linked.get(sid, {}))
            if readings is None:
                await db.rollback()
                continue        # a source could not be read: every incident stays as it is
            await _evaluate_tree(db, rule, tree, targets, readings, opened, now=now, allowed=allowed,
                                 counts=counts, servers=servers, ips=ips, branding=branding,
                                 overrides=overrides, server_groups=server_groups, parents=parents)
            await db.commit()
            continue

        if rule.metric == wea.METRIC:
            # Collected Windows events (migrate-222): event alerts, one open row per condition.
            if not windows_pruned:
                await wea.prune(db, now)
                windows_pruned = True
            await wea.evaluate_rule(db, rule, targets, now=now, allowed=allowed, counts=counts,
                                    servers=servers, ips=ips, branding=branding)
            await db.commit()
            continue

        if rule.metric == fca.METRIC:
            # File integrity changes (migrate-234): event alerts, one open row per kind of change.
            if not files_pruned:
                await fca.prune(db, now)
                files_pruned = True
            await fca.evaluate_rule(db, rule, targets, now=now, allowed=allowed, counts=counts,
                                    servers=servers, ips=ips, branding=branding)
            await db.commit()
            continue

        if rule.metric == pea.METRIC:
            # Process execution record (migrate-236): event alerts, one open row per image name.
            if not execs_pruned:
                await pea.prune(db, now)
                execs_pruned = True
            await pea.evaluate_rule(db, rule, targets, now=now, allowed=allowed, counts=counts,
                                    servers=servers, ips=ips, branding=branding)
            await db.commit()
            continue

        if rule.metric in {"host_restart", "host_shutdown"}:
            if lifecycle is None:
                if signals is None:
                    signals = await sa.load_signals(db)
                    since = await sa.paging_since(db)
                in_maintenance = [s.server_id for s in signals.values()
                                  if s.ping == "maintenance" or s.maintenance]
                if in_maintenance:
                    await db.execute(text("""UPDATE server_lifecycle_events SET maintenance_suppressed=TRUE
                        WHERE server_id=ANY(CAST(:ids AS uuid[])) AND event_time>=:since"""),
                        {"ids":in_maintenance,"since":datetime.fromtimestamp(now-900,timezone.utc)})
                lifecycle = await sev.recent_lifecycle(db, now, lifecycle_window)
            hold_s = sev.lifecycle_hold_seconds(getattr(rule, "clear_duration", None))
            for sid in targets:
                await _evaluate_lifecycle(db, rule, sid, servers.get(sid, "server"), ips.get(sid, ""),
                                          lifecycle.get(sid, []), signals.get(sid), now=now,
                                          hold_s=hold_s, allowed=allowed, counts=counts,
                                          opened=opened.get((sid, _dedupe(rule, None))),
                                          branding=branding)
            await db.commit()
            continue

        if sa.is_availability_rule(rule):
            if signals is None:
                signals = await sa.load_signals(db)
                since = await sa.paging_since(db)
                await db.commit()
            await _evaluate_availability(db, rule, signals, opened, now=now, since=since,
                                         allowed=allowed, counts=counts, ips=ips, branding=branding,
                                         excluded=excluded)
            await db.commit()
            continue

        if rule.metric in SNAPSHOT_METRICS:
            try:
                readings = await _snapshot_readings(db, rule, now, budgets, default_budget, snapshot_cache)
            except Exception:
                logger.exception("host rule %s readings unavailable; preserving alerts", rule.id)
                await db.rollback()
                continue
            await _evaluate_snapshot(db, rule, targets, readings, opened, now=now, allowed=allowed,
                                     counts=counts, servers=servers, ips=ips, branding=branding,
                                     overrides=overrides, server_groups=server_groups, parents=parents)
            await db.commit()
            continue

        if rule.metric == "host_service_down" and len(hdm.service_targets(rule.target)) > 1:
            await _evaluate_services(db, rule, hdm.service_targets(rule.target), targets, opened, now=now,
                                     allowed=allowed, counts=counts, servers=servers, ips=ips,
                                     branding=branding, parents=parents)
            continue

        if rule.metric not in THRESHOLD_METRICS:
            if rule.metric == "host_service_down":
                # Back to one service: the per-service incidents of the several-service rule are no longer watched.
                for sid in targets:
                    for dim in sorted(_dims_open(rule, sid, opened)):
                        await _resolve_unwatched(db, rule, sid, f"service {dim}", opened.pop((sid, _dedupe(rule, dim))))
                        counts["resolved"] += 1
            for sid in targets:
                res = await _current_value(db, rule, sid)
                if res is None:
                    continue
                breach, value, detail = res
                await _apply_state(db, rule, sid, servers.get(sid, "server"), None,
                                   breach, value, detail, allowed=allowed, counts=counts,
                                   opened=opened.get((sid, _dedupe(rule, None))),
                                   ip_address=ips.get(sid, ""), branding=branding,
                                   now=now, suppressed=parents.get(sid))
            await db.commit()
            continue

        conditions = _rule_conditions(rule)
        try:
            validate_conditions(conditions)
        except ValueError as exc:
            logger.error("host rule %s skipped: %s", rule.id, exc)
            continue
        averaged = rule.metric in AVERAGED_METRICS
        window = max(int(rule.min_duration or 0), AVERAGE_WINDOW_S) if averaged else 0
        # Averaged metrics already carry their persistence in the window;
        # filesystem readings are judged per sample with min_duration as hold.
        hold = 0 if averaged else int(rule.min_duration or 0)
        clear_hold = clear_hold_seconds(getattr(rule, "clear_duration", None))
        o_hold, o_clear = overrides.longest_holds(rule.id)
        lookback = max(max(window, o_hold if averaged else 0)
                       + max(hold, clear_hold, 0 if averaged else o_hold, o_clear)
                       + 2 * min(max_budget, MAX_LOOKBACK_BUDGET_S), MIN_LOOKBACK_S)
        history = await _load_history(db, rule.metric, lookback, now, history_cache, rule_id=rule.id)
        if history is None:
            continue

        for sid in targets:
            hostname = servers.get(sid, "server")
            fresh = budgets.get(sid, default_budget)
            series_by_dim = history.get(sid, {})
            if rule.metric == "host_filesystem_pct":
                if rule.target:
                    series_by_dim = {m: s for m, s in series_by_dim.items() if m == rule.target}
                latest = {m: s[-1][1] for m, s in series_by_dim.items()
                          if s and s[-1][1] is not None and s[-1][0] + fresh > now}
                await _adopt_legacy_mount_incident(db, rule, sid, latest, opened)
                # Mounts with samples, plus any with an open incident whose
                # samples stopped (they are stamped unknown, never resolved).
                dims = sorted(set(series_by_dim) | {
                    d.split(":mount:", 1)[1] for (osid, d) in opened
                    if osid == sid and ":mount:" in d})
            elif rule.metric in hdm.DIMENSION_KEYS:
                # Disks / NICs with samples, plus any with an open incident
                # whose samples stopped (stamped unknown, never resolved).
                dims = sorted(set(series_by_dim) | _dims_open(rule, sid, opened))
            else:
                dims = [None]
            for dim in dims:
                # The first matching override for this server (and mount); none = the rule.
                override = overrides.find(rule.id, server_id=sid, groups=server_groups.get(sid),
                                          instance=dim) if overrides else None
                e_rule, e_conditions, e_hold, e_clear, e_window = rule, conditions, hold, clear_hold, window
                if override is not None:
                    e_rule = ovr.apply(rule, override)
                    e_conditions = ovr.effective_conditions(SimpleNamespace(
                        conditions=conditions, metric=rule.metric, operator=rule.operator,
                        threshold=rule.threshold), override)
                    if averaged:
                        e_window = max(int(e_rule.min_duration or 0), AVERAGE_WINDOW_S)
                    else:
                        e_hold = int(e_rule.min_duration or 0)
                    e_clear = clear_hold_seconds(getattr(e_rule, "clear_duration", None))
                series = series_by_dim.get(dim or "", [])
                if averaged:
                    series = rolling_mean(series, e_window)
                current = opened.get((sid, _dedupe(rule, dim)))
                result = evaluate(e_conditions, "AND", {rule.metric: series}, now=now, hold=e_hold,
                                  max_gap=fresh, active=current is not None,
                                  clear_hold=e_clear)
                value = result.values.get(rule.metric)
                if result.breach is None:
                    # Unknown, a breach still inside its hold, or a clear
                    # still inside its clear hold: neither a trigger nor a
                    # recovery. An open incident keeps going.
                    if current is not None:
                        await _stamp_state(db, current.id, {
                            "data_state": result.reason,
                            **({"value": round(value, 2)} if value is not None else {}),
                            "cleared_seconds": round(result.cleared_seconds)})
                    continue
                await _apply_state(db, e_rule, sid, hostname, dim, result.breach, value,
                                   _detail(e_rule, value, dim), allowed=allowed, counts=counts,
                                   opened=current,
                                   extra={"held_seconds": round(result.held_seconds),
                                          **({"override": override.summary()} if override else {})},
                                   ip_address=ips.get(sid, ""), branding=branding,
                                   now=now, suppressed=parents.get(sid))
        await db.commit()

    if counts["raised"] or counts["resolved"]:
        logger.info("host alert eval: %d rules, %d raised, %d resolved",
                    len(rules), counts["raised"], counts["resolved"])
    return {"rules": len(rules), **counts}


async def run_host_alert_pass(session_factory=None):
    """One evaluation pass, in one API worker at a time (None when skipped)."""
    from app.services.alert_worker_lock import HOST_ALERT_PASS, run_pass
    return await run_pass(HOST_ALERT_PASS, evaluate_host_rules, session_factory)


async def host_alert_evaluator_loop() -> None:
    await asyncio.sleep(20)  # let the app boot and first metrics land
    while True:
        try:
            await run_host_alert_pass()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("host alert evaluation failed")
        await asyncio.sleep(EVAL_INTERVAL_S)
