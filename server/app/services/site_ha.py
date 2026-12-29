"""Controller affinity for paired site collectors, backed by the writable PG timeline."""
import asyncio
import json
import logging
import os
from pathlib import Path
import time
from sqlalchemy import text
from fastapi import HTTPException


def voter_status(path=Path("/run/zenha-voters/status")):
    try:
        v = json.loads(path.read_text())
        if (0 <= time.monotonic() - v["seen"] < 15
                and type(v["voters"]) is int and 0 <= v["voters"] <= 3):
            return dict(quorum=v["quorum"] is True and v["voters"] >= 2,
                        voters=v["voters"], witness=v["witness"] is True)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return dict(quorum=False, voters=0, witness=False)


def local_node():
    return os.environ.get("ZENPLUS_HA_NODE", "")


def eligible(candidate, preferred, owner, draining, prefer_available):
    if draining:
        return False
    return candidate == owner or candidate == preferred or not prefer_available


async def admit(db, site, sid, role, members):
    """Serialize decisions at the site. A valid incumbent keeps its role.
    Draining prevents renewal, never shortens an outstanding signed grant.
    A healthy peer must actually request this role to count as available.
    """
    node = local_node()
    if not node:
        return True
    cfg = (await db.execute(text("""
      SELECT * FROM ha_sites WHERE site_id=:site FOR UPDATE
    """), {"site":site})).mappings().first()
    if not cfg:
        return True  # Ordinary remote sensors.
    if not voter_status()["quorum"]:
        return False
    pair = [cfg["first_sensor"], cfg["second_sensor"]]
    if set(pair) != set(members):
        raise HTTPException(409, "HA membership and site policy disagree")
    rows = (await db.execute(text("""
        SELECT node, slot, draining, seen>clock_timestamp()-interval '15 seconds' AS online
        FROM ha_controllers ORDER BY slot FOR SHARE
    """))).mappings().all()
    if len(rows) != 2:
        raise HTTPException(503, "Missing HA member")
    current = rows[pair.index(sid)]
    if current["node"] != node or not current["online"]:
        return False
    pref = next(r for r in rows if r["node"] == cfg["preferred"])
    state = (await db.execute(text("""
        SELECT (SELECT sensor_id FROM collector_leases
          WHERE site_id=:site AND role=:role AND until_at>clock_timestamp()) AS owner,
          EXISTS(SELECT 1 FROM collector_health WHERE sensor_id=:primary AND role=:role
            AND reported_at>clock_timestamp()-interval '25 seconds') OR
          GREATEST(created,changed_at)>clock_timestamp()-interval '25 seconds' AS preferred_live
        FROM ha_sites JOIN collector_policy USING(site_id) WHERE site_id=:site
    """), {"site":site, "role":role, "primary":pair[pref["slot"]-1]})).mappings().one()
    primary_live = pref["online"] and not pref["draining"] and state["preferred_live"]
    # When every node has been down, give the preferred worker one startup
    # window. A running pair losing just one member never enters this path.
    if (not state["owner"] and not pref["draining"] and current["node"] != pref["node"]
            and cfg["return_until"] and (await db.execute(text(
                "SELECT :deadline > clock_timestamp()+interval '95 seconds'"),
                {"deadline": cfg["return_until"]})).scalar()):
        return False
    if cfg["return_until"] and primary_live and current["node"] != pref["node"]:
        if (await db.execute(text("SELECT clock_timestamp()<:deadline"),
                             {"deadline":cfg["return_until"]})).scalar():
            return False
    return eligible(sid, pair[pref["slot"]-1], state["owner"], current["draining"],
                    primary_live)


async def event(db, kind, *, site=None, role=None, epoch=None, node=None):
    await db.execute(text("""
        INSERT INTO ha_events(node,site_id,role,event,epoch)
        VALUES(:node,:site,:role,:kind,:epoch)
    """), dict(node=node or local_node(), site=site, role=role, kind=kind, epoch=epoch))


def cache_ready(info):
    """A connected follower can still be loading or stalled during a full sync."""
    replica = info.get("slave0")
    if (info.get("role") != "master" or info.get("connected_slaves") != 1
            or not isinstance(replica, dict) or replica.get("state") != "online"):
        return False
    try:
        lag = int(replica["lag"])
        offset = int(replica["offset"])
        primary = int(info["master_repl_offset"])
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= lag <= 3 and 0 <= offset <= primary and primary - offset <= 1048576


def data_nodes():
    from app.core.database import _pair_args
    return len(_pair_args()["host"])


def replica_report(row, expected, copies):
    count, active, minimum, maximum, queue, delay, readonly, expired = row
    complete = (count == expected > 0 and active == minimum == maximum == copies
                and not readonly and not expired)
    state = "degraded"
    if complete:
        state = "pending" if queue or delay else "ready"
    return dict(analytics_sync=state == "ready", analytics_state=state,
                analytics_pending=queue, analytics_delay_s=delay)


def analytics_report():
    from app.core.database import get_clickhouse_client
    result = get_clickhouse_client().query("""
        SELECT count(), min(active_replicas), min(total_replicas), max(total_replicas),
               sum(queue_size), max(absolute_delay), max(is_readonly), max(is_session_expired)
        FROM system.replicas WHERE database=currentDatabase()
    """, settings={"max_execution_time": 2})
    expected = int(os.getenv("ZENPLUS_HA_ANALYTICS_TABLES", "56"))
    return replica_report(result.result_rows[0], expected, data_nodes())


async def start_pair(db, node):
    """Set preference only on a full cold start with expired grants."""
    async with db.transaction():
        if not await db.fetchval("SELECT pg_try_advisory_xact_lock(hashtext('ha.cold.start'))"):
            return
        await db.execute("""
            WITH cold AS (
                UPDATE ha_sites SET return_until=clock_timestamp()+interval '120 seconds'
                WHERE NOT EXISTS (SELECT FROM ha_controllers WHERE draining OR
                    seen>clock_timestamp()-interval '60 seconds')
                  AND NOT EXISTS (SELECT FROM collector_leases l WHERE
                    l.site_id=ha_sites.site_id AND until_at>clock_timestamp())
                  AND (return_until IS NULL OR return_until<clock_timestamp())
                RETURNING site_id
            )
            INSERT INTO ha_events(node,site_id,event)
                SELECT $1,site_id,'cold_start' FROM cold
        """, node)


def stopping(marker=Path("/run/zenha-api/stopping")):
    return marker.exists()


async def heartbeat():
    """Use a fresh writable connection. Never wait on a dead pooled socket to vote."""
    from app.core.config import get_settings
    from app.core.database import connect_writer
    from app.services.sensor_rate_limit import _redis_client
    logger = logging.getLogger(__name__)
    dsn = get_settings().DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
    first = True
    while not stopping():
        db = None
        try:
            cache = False
            analytics = dict(analytics_sync=False, analytics_state="unknown")
            try:
                async with asyncio.timeout(1):
                    client = await _redis_client()
                    if client:
                        info = await client.info("replication")
                        cache = cache_ready(info)
            except Exception:
                logger.warning("HA cache degraded")
            try:
                analytics = await asyncio.wait_for(asyncio.to_thread(analytics_report), 2)
            except Exception:
                logger.warning("HA analytics degraded")
            async with asyncio.timeout(8):
                db = await connect_writer(dsn)
                copies = data_nodes()
                pg = await db.fetchval("SELECT zenplus_infra.synchronous_peer()" if copies == 2 else
                                       "SELECT zenplus_infra.strict_ready()")
                votes = voter_status()
                if first and votes["quorum"] and votes["voters"] == 3:
                    await start_pair(db, local_node())
                diag = dict(pg_sync=pg, cache_sync=cache, data_nodes=copies, **votes, **analytics,
                            redundant=pg and analytics["analytics_sync"] and cache and votes["quorum"]
                            and votes["witness"] and votes["voters"] == 3)
                if stopping():
                    return
                slot = await db.fetchval("""UPDATE ha_controllers SET
                    seen=clock_timestamp(), version=$1, diagnostics=$2::jsonb
                    WHERE node=$3 RETURNING slot""",
                    os.environ.get("ZENPLUS_HA_VERSION","unknown"), json.dumps(diag), local_node())
                if not slot:
                    raise RuntimeError("Unregistered controller")
                first = False
        except Exception as exc:
            logger.warning("HA authority unavailable (%s)", type(exc).__name__)
        finally:
            if db is not None:
                db.terminate()
        await asyncio.sleep(3)
