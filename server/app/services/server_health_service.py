"""Server health status, staleness sweeping, and server-scoped alerts.

Three jobs:

* Compute a server's health (``healthy``/``warning``/``critical``) plus
  human-readable ``status_reasons`` from the freshest telemetry, every time a
  metric batch is ingested. A collector the agent reports an error for, or
  one that stopped delivering, is a warning reason (app.services.agent_collection). Health is a colour, not an alert: the alert rules
  (host_alert_service) page for the same limits with a hold and recovery.
* Periodically sweep agents/servers whose heartbeats stopped — agents roll
  ``online → stale → offline`` and their server rolls to ``stale``. Paging
  for a silent agent belongs to the availability rules (Device Down, Agent
  offline) in host_alert_service; a built-in *agent offline* alert is raised
  on the offline transition only for a server none of them covers, and
  resolved on the next successful heartbeat.
* Small helpers to raise/resolve alerts scoped to a server (used here and by
  the baseline compliance engine).

Thresholds are deliberately conservative defaults; per-policy overrides can
be layered on later without changing the storage model.
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.filesystem_monitoring import pg_capacity_filter

logger = logging.getLogger("zenplus.server_health")

# ── Health thresholds (percent) ──────────────────────────────────────

CPU_WARN, CPU_CRIT = 90.0, 98.0
MEM_WARN, MEM_CRIT = 90.0, 97.0
DISK_WARN, DISK_CRIT = 85.0, 95.0

# ── Staleness windows (seconds) ──────────────────────────────────────
# Heartbeat default is 30s: stale after ~4 missed beats, offline after 10 min.

AGENT_STALE_AFTER_S = 120
AGENT_OFFLINE_AFTER_S = 600
SERVER_STALE_AFTER_S = 300
SWEEP_INTERVAL_S = 60

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


# ── Server-scoped alert helpers ──────────────────────────────────────

async def create_server_alert(
    db: AsyncSession,
    server_id: str,
    severity: str,
    message: str,
    source: str,
    dedupe: str,
    metadata: Optional[dict[str, Any]] = None,
) -> Any:
    """Insert an active alert for a server unless an identical one is open.

    ``dedupe`` identifies the condition instance (e.g. ``baseline:<rule_id>``
    or ``agent_offline``) so repeat evaluations don't stack duplicates.
    Returns the new alert's id (truthy) when a row was created, else None.

    The check-then-insert is only atomic for callers that serialize the
    condition first (the host evaluator takes a per rule/server/dimension
    advisory lock and runs one pass per worker at a time).
    """
    # Respect an active silence (snooze until a time, or mute forever).
    silenced = (await db.execute(
        text("""SELECT 1 FROM alert_silences
                WHERE server_id = :sid AND dedupe = :dedupe
                  AND (until IS NULL OR until > NOW())
                LIMIT 1"""),
        {"sid": server_id, "dedupe": dedupe},
    )).first()
    if silenced:
        return None

    # Treat acknowledged like active so an acknowledged alert isn't re-created
    # every evaluation cycle while the condition persists.
    existing = (await db.execute(
        text("""SELECT id FROM alerts
                WHERE server_id = :sid AND status IN ('active', 'acknowledged')
                  AND metadata->>'dedupe' = :dedupe
                LIMIT 1"""),
        {"sid": server_id, "dedupe": dedupe},
    )).first()
    if existing:
        return None

    meta = dict(metadata or {})
    meta["source"] = source
    meta["dedupe"] = dedupe
    # Host-metric rules pass their rule id in metadata; link it on the row as
    # well (the FK is ON DELETE SET NULL). Without it the Alert Center showed
    # no rule and no routing for server alerts, and escalation never saw them.
    rule_id = meta.get("rule_id")
    if not (isinstance(rule_id, str) and _UUID_RE.fullmatch(rule_id)):
        rule_id = None
    return (await db.execute(
        text("""INSERT INTO alerts (server_id, rule_id, severity, message, status, metadata)
                VALUES (:sid, (SELECT id FROM alert_rules WHERE id = CAST(:rid AS uuid)),
                        :sev, :msg, 'active', CAST(:meta AS jsonb))
                RETURNING id"""),
        {"sid": server_id, "rid": rule_id, "sev": severity, "msg": message,
         "meta": json.dumps(meta)},
    )).scalar()


async def server_condition_silenced(db: AsyncSession, server_id: str, dedupe: str) -> bool:
    """Whether an active silence covers this server condition."""
    return (await db.execute(
        text("""SELECT 1 FROM alert_silences
                WHERE server_id = :sid AND dedupe = :dedupe
                  AND (until IS NULL OR until > NOW())
                LIMIT 1"""),
        {"sid": server_id, "dedupe": dedupe},
    )).first() is not None


async def resolve_server_alerts(db: AsyncSession, server_id: str, dedupe: str) -> int:
    """Resolve open alerts for a server with exactly this dedupe key.

    Exact equality on purpose: dedupe keys contain ``_`` and mount paths,
    which LIKE would treat as wildcards and resolve unrelated alerts.
    """
    res = await db.execute(
        text("""UPDATE alerts SET status = 'resolved', resolved_at = NOW()
                WHERE server_id = :sid AND status IN ('active', 'acknowledged')
                  AND metadata->>'dedupe' = :dedupe"""),
        {"sid": server_id, "dedupe": dedupe},
    )
    return res.rowcount or 0


# ── Health computation (called from metric ingest) ───────────────────

def _level(value: float, warn: float, crit: float) -> Optional[str]:
    if value >= crit:
        return "critical"
    if value >= warn:
        return "warning"
    return None


async def compute_server_health(
    db: AsyncSession,
    server_id: str,
    by_kind: dict[str, list[dict]],
) -> tuple[str, list[str], list[dict[str, str]]]:
    """Derive (status, reasons, issues) from the just-ingested batch + inventory.

    CPU/memory use the batch average (the agent already averages over its
    collection interval); filesystem usage uses the last-known inventory
    rows that the same batch just upserted.

    Service stop/start state is inventory-only here — admins opt in to
    service/process alerts via ``host_service_down`` / ``host_process_down``
    rules (evaluated by host_alert_service).

    Each issue includes ``level``, ``reason``, and a stable ``dedupe`` key
    used to mirror the condition into the alerts table.
    """
    status = "healthy"
    reasons: list[str] = []
    issues: list[dict[str, str]] = []

    def _bump(level: str, reason: str, dedupe: str) -> None:
        nonlocal status
        reasons.append(reason)
        issues.append({"level": level, "reason": reason, "dedupe": dedupe})
        if level == "critical":
            status = "critical"
        elif level == "warning" and status != "critical":
            status = "warning"

    # A batch may legitimately omit cpu/memory (inventory-only or disk-only
    # uploads). Carry forward the last computed cpu/memory issue instead of
    # silently dropping it, so status doesn't flap healthy on every partial
    # upload. (Until 1.25.18 this read the open health_threshold alert rows,
    # which are retired: see sync_health_alerts.)
    previous_issues: Optional[list] = None

    async def _carry_forward(dedupe: str) -> None:
        nonlocal previous_issues
        if previous_issues is None:
            previous_issues = await _stored_health_issues(db, server_id)
        for issue in previous_issues:
            if isinstance(issue, dict) and issue.get("dedupe") == dedupe and issue.get("reason"):
                level = "critical" if issue.get("level") == "critical" else "warning"
                _bump(level, str(issue["reason"]), dedupe)
                return

    cpu_rows = by_kind.get("cpu") or []
    if not cpu_rows:
        await _carry_forward("health:cpu")
    if cpu_rows:
        vals = [float(r.get("cpu_total_pct") or 0) for r in cpu_rows]
        avg = sum(vals) / len(vals)
        lvl = _level(avg, CPU_WARN, CPU_CRIT)
        if lvl:
            _bump(
                lvl,
                f"CPU at {avg:.1f}% (≥ {CPU_CRIT if lvl == 'critical' else CPU_WARN:.0f}%)",
                "health:cpu",
            )

    mem_rows = by_kind.get("memory") or []
    if not mem_rows:
        await _carry_forward("health:memory")
    if mem_rows:
        vals = []
        for r in mem_rows:
            pct = float(r.get("used_pct") or 0)
            if not pct:
                total, used = float(r.get("total_bytes") or 0), float(r.get("used_bytes") or 0)
                pct = (used / total * 100.0) if total else 0.0
            vals.append(pct)
        avg = sum(vals) / len(vals)
        lvl = _level(avg, MEM_WARN, MEM_CRIT)
        if lvl:
            _bump(
                lvl,
                f"Memory at {avg:.1f}% (≥ {MEM_CRIT if lvl == 'critical' else MEM_WARN:.0f}%)",
                "health:memory",
            )

    fs_rows = (await db.execute(
        text(f"""SELECT mount, used_pct FROM server_filesystem_inventory
                WHERE server_id = :sid AND used_pct IS NOT NULL
                  AND {pg_capacity_filter()}"""),
        {"sid": server_id},
    )).all()
    for mount, used_pct in fs_rows:
        lvl = _level(float(used_pct or 0), DISK_WARN, DISK_CRIT)
        if lvl:
            _bump(
                lvl,
                f"Filesystem {mount} at {float(used_pct):.1f}% (≥ {DISK_CRIT if lvl == 'critical' else DISK_WARN:.0f}%)",
                f"health:filesystem:{mount}",
            )

    # Collection health (NemesIIS plan, defect D5): a heartbeating agent whose
    # collector reports an error, or whose collector stopped delivering, is
    # never shown as healthy. A warning, never critical: the server itself may
    # be fine; what is unknown is how it is.
    from app.services import agent_collection
    try:
        assessed = (await agent_collection.assess_servers(db, [server_id])).get(server_id, [])
    except Exception:
        logger.debug("collector health unavailable for %s", server_id, exc_info=True)
        assessed = []
    now = datetime.now(timezone.utc)
    for entry in agent_collection.problems(assessed):
        _bump("warning", agent_collection.reason(entry, now), f"collection:{entry['collector']}")

    return status, reasons, issues


async def _stored_health_issues(db: AsyncSession, server_id: str) -> list:
    """The issues stored with the server's last health computation."""
    try:
        async with db.begin_nested():
            raw = (await db.execute(
                text("SELECT health_issues FROM servers WHERE id = :sid"), {"sid": server_id},
            )).scalar()
    except Exception:          # before migrate-196
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    return raw if isinstance(raw, list) else []


async def sync_health_alerts(
    db: AsyncSession,
    server_id: str,
    issues: list[dict[str, str]],
) -> None:
    """Retire the built-in health_threshold alerts (alerting audit N-02).

    Health used to be mirrored into alert rows: one row per agent upload above
    a fixed limit, closed by the next upload below it — no hold, no clear
    level, no asset name, no route. On one appliance that was 58% of all alert
    rows (one server, 2,412 alerts in 30 days). The server alert rules (High /
    Critical CPU, memory, filesystem) cover the same limits with a hold, a
    clear level and a recovery. The health colour and reasons on the server
    pages are unchanged; only the alert rows stop. Any still open is closed
    administratively (migrate-196 closes the existing ones at upgrade)."""
    await db.execute(
        text("""UPDATE alerts SET status = 'resolved', resolved_at = NOW(),
                       metadata = COALESCE(metadata, '{}'::jsonb)
                                  || jsonb_build_object('resolved_by', 'migration',
                                                        'retired', 'health_threshold')
                WHERE server_id = :sid AND status IN ('pending', 'active', 'acknowledged')
                  AND metadata->>'source' = 'health_threshold'"""),
        {"sid": server_id},
    )


async def store_server_health(
    db: AsyncSession,
    server_id: str,
    status: str,
    reasons: list[str],
    issues: Optional[list[dict[str, str]]] = None,
) -> None:
    """Persist computed health; never overrides disabled servers."""
    await db.execute(
        text("""UPDATE servers SET
                    status = CASE WHEN status = 'disabled' THEN status ELSE :st END,
                    status_reasons = CAST(:reasons AS jsonb),
                    updated_at = NOW()
                WHERE id = :sid"""),
        {"sid": server_id, "st": status, "reasons": json.dumps(reasons)},
    )
    if issues is not None:
        # The issues themselves, for the next partial upload's carry-forward.
        try:
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE servers SET health_issues = CAST(:issues AS jsonb) WHERE id = :sid"),
                    {"sid": server_id, "issues": json.dumps(issues)},
                )
        except Exception:      # before migrate-196
            logger.debug("servers.health_issues missing; carry-forward disabled", exc_info=True)
        await sync_health_alerts(db, server_id, issues)


async def refresh_server_health(db: AsyncSession, server_id: str) -> tuple[str, list[str]]:
    """Recompute health from inventory + latest metrics (no new ingest required)."""
    status, reasons, issues = await compute_server_health(db, server_id, {})
    await store_server_health(db, server_id, status, reasons, issues)
    return status, reasons


# ── Staleness sweep ──────────────────────────────────────────────────

def agent_offline_message(hostname, last_heartbeat, branding=None) -> str:
    """"Agent on srv-01 is offline. Last heartbeat 2026-11-19 14:44 +03." in
    the organisation's regional time (``branding``; UTC without one)."""
    text_ = f"Agent on {hostname or 'server'} is offline."
    if not last_heartbeat:
        return text_
    from app.services.branding import Branding
    from app.services.regional_time import timestamp_label
    return f"{text_} Last heartbeat {timestamp_label(last_heartbeat, branding or Branding())}."


async def sweep_stale(db: AsyncSession) -> dict[str, int]:
    """Roll agents online→stale→offline and servers →stale on missing data.

    Raises a critical *agent offline* alert per server on the offline
    transition (resolved again by the next heartbeat in agents.py).
    """
    from app.services import controller_recovery as cr
    recovery = await cr.load(db)
    recovery_params = recovery.sql_parameters() if recovery else {}
    def observable(column, seconds):
        return cr.silence_is_observable(column, str(seconds)) if recovery else "TRUE"

    stale = await db.execute(
        text(f"""UPDATE agents SET status = 'stale', updated_at = NOW()
                 WHERE status = 'online'
                   AND last_heartbeat_at < NOW() - INTERVAL '{AGENT_STALE_AFTER_S} seconds'
                   AND {observable('last_heartbeat_at', AGENT_STALE_AFTER_S)}
                 RETURNING id"""),
        recovery_params,
    )
    stale_n = len(stale.fetchall())

    offline = await db.execute(
        text(f"""UPDATE agents SET status = 'offline', updated_at = NOW()
                 WHERE status IN ('online', 'stale')
                   AND last_heartbeat_at < NOW() - INTERVAL '{AGENT_OFFLINE_AFTER_S} seconds'
                   AND {observable('last_heartbeat_at', AGENT_OFFLINE_AFTER_S)}
                 RETURNING id, server_id, hostname, last_heartbeat_at"""),
        recovery_params,
    )
    offline_rows = offline.fetchall()

    servers_stale = await db.execute(
        text(f"""UPDATE servers SET
                     status = 'stale',
                     status_reasons = CAST(:reason AS jsonb),
                     updated_at = NOW()
                 WHERE collection_mode = 'agent'
                   AND status NOT IN ('disabled', 'stale', 'unknown')
                   AND (last_seen IS NULL OR last_seen < NOW() - INTERVAL '{SERVER_STALE_AFTER_S} seconds')
                   AND {observable('last_seen', SERVER_STALE_AFTER_S)}
                 RETURNING id"""),
        {"reason": json.dumps(["No data received from agent (heartbeats stopped)"]), **recovery_params},
    )
    servers_n = len(servers_stale.fetchall())

    # The built-in alert has no rule, so no channel or escalation policy: it is
    # only raised for a server no Agent offline rule pages for (a silent
    # agent is Agent offline whether ping answers or reachability is unknown;
    # a linked ping device that is down is the device path's — see
    # server_availability).
    from app.services import server_availability as sa
    rules = await sa.covering_rules(db) if offline_rows else []
    signals = await sa.load_signals(db) if rules else {}
    now = datetime.now(timezone.utc).timestamp()
    branding = None
    for row in offline_rows:
        agent_id, server_id, hostname, last_hb = row
        if not server_id:
            continue
        sig = signals.get(str(server_id))
        if sig is not None and sa.covered(rules, sig, sa.judge(sig, now, AGENT_OFFLINE_AFTER_S)):
            continue
        if branding is None and last_hb:
            # The organisation's regional time, as every other alert text.
            from app.services.regional_time import notification_branding
            branding = await notification_branding(db)
        await create_server_alert(
            db,
            str(server_id),
            severity="critical",
            message=agent_offline_message(hostname, last_hb, branding),
            source="agent_offline",
            dedupe="agent_offline",
            metadata={"agent_id": str(agent_id)},
        )

    # Device maintenance fallback: ping-enabled devices leave 'maintenance'
    # via the poller's next poll, but ping-disabled devices have no status
    # writer — reset any whose windows have all ended (one-off, or the
    # current occurrence of a recurring one: maintenance_windows decides).
    # Tolerates the device_maintenance table not existing yet (pre-migrate-053).
    maint_reset_n = 0
    try:
        from app.services import maintenance_windows as mw
        active = await mw.active_now_sql(db)
        maint_reset = await db.execute(
            text(f"""
                UPDATE devices SET status = 'unknown', status_changed_at = NOW(), updated_at = NOW()
                WHERE status = 'maintenance' AND ping_enabled = false
                  AND NOT EXISTS (
                      SELECT 1 FROM device_maintenance m
                      JOIN devices d ON d.id = devices.id AND {mw.COVERS_DEVICE_SQL}
                      WHERE {active}
                  )
                RETURNING id
            """),
        )
        maint_reset_n = len(maint_reset.fetchall())
    except Exception:
        logger.debug("device maintenance fallback sweep skipped", exc_info=True)

    await db.commit()
    if stale_n or offline_rows or servers_n or maint_reset_n:
        logger.info("sweep: %d agents stale, %d offline, %d servers stale, %d devices left maintenance",
                    stale_n, len(offline_rows), servers_n, maint_reset_n)
    return {"agents_stale": stale_n, "agents_offline": len(offline_rows), "servers_stale": servers_n}


async def health_sweeper_loop() -> None:
    """Background task: run the staleness sweep every SWEEP_INTERVAL_S."""
    from app.core.database import AsyncSessionLocal

    # Let the app finish booting before the first sweep.
    await asyncio.sleep(10)
    while True:
        try:
            async with AsyncSessionLocal() as db:
                await sweep_stale(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("staleness sweep failed")
        await asyncio.sleep(SWEEP_INTERVAL_S)
