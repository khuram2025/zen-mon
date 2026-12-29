"""Opt-in pair operations. Enrollment of voting members is an offline operation."""
import asyncio
import json
import socket
import sys
from pathlib import Path
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from app.core.database import get_db
from app.core.security import require_admin_user
from app.services.audit_service import write_audit_log
from app.services.site_ha import local_node, event, voter_status

router = APIRouter(prefix="/ha", tags=["Controller HA"])


PORTS = {"syslog": ("udp",514), "netflow": ("udp",2055), "traps": ("udp",162),
         "sflow": ("udp",6343), "agents": ("tcp",443), "apm": ("tcp",4318),
         "ncm": ("tcp",8443)}


def listening(sensor, role, config=Path("/etc/zenplus-ha/listeners.json"), proc=Path("/proc/net"),
              *, legacy=False):
    if role not in PORTS:
        return role in ("discovery","interfaces")
    protocol, port = ("tcp",6514) if role=="syslog" and not legacy else PORTS[role]
    try:
        ip = json.loads(config.read_text())[str(sensor)]
        addr = int.from_bytes(socket.inet_pton(socket.AF_INET, ip), sys.byteorder)
        endpoint = f"{addr:08X}:{port:04X}"
        with (proc/protocol).open() as rows:
            for line in rows:
                fields = line.split()
                if len(fields)>3 and fields[1]==endpoint and fields[3]==("0A" if protocol=="tcp" else "07"):
                    return True
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return False


@router.get("/route/{site}/{role}", include_in_schema=False)
async def route(site: UUID, role: str, db=Depends(get_db)):
    """Anonymous LB probe. No inventory or peer information is returned."""
    if not local_node() or not voter_status()["quorum"]:
        return Response(status_code=503, headers={"Cache-Control":"no-store"})
    ok = (await db.execute(text("""
        SELECT l.sensor_id, coalesce((p.policy->>'legacy_syslog')::boolean,false) AS legacy
        FROM ha_sites h JOIN collector_leases l USING(site_id)
        JOIN ha_controllers n ON n.node=:node
        JOIN sensors s ON l.sensor_id=s.id AND s.site_id=h.site_id
        JOIN collector_policy p ON p.site_id=h.site_id
        WHERE h.site_id=:site AND l.role=:role
          AND p.policy->'roles' ? :role AND p.policy->'members' ? CAST(s.id AS text)
          AND s.status NOT IN ('disabled','offline')
          AND s.id=CASE n.slot WHEN 1 THEN h.first_sensor ELSE h.second_sensor END
          AND NOT n.draining AND n.seen>clock_timestamp()-interval '15 seconds'
          AND l.until_at>clock_timestamp()+interval '12 seconds'
    """), {"site":site, "role":role, "node":local_node()})).first()
    ready = ok and await asyncio.to_thread(listening, ok.sensor_id, role, legacy=ok.legacy)
    return Response(status_code=204 if ready else 503, headers={"Cache-Control":"no-store"})


@router.get("/status")
async def status(db=Depends(get_db), user=Depends(require_admin_user)):
    if not local_node():
        return {"node": None, "members": [], "sites": [], "events": []}
    async def rows(sql):
        return [dict(r) for r in (await db.execute(text(sql))).mappings()]
    return {
        "node":local_node(),
        "members":await rows("""SELECT node,slot,version,seen,draining,diagnostics,
            coalesce(seen > now()-interval '15 seconds',false) AS online
            FROM ha_controllers ORDER BY slot"""),
        "sites":await rows("""SELECT h.site_id,h.preferred,s.name,r.role,l.epoch,
            CASE WHEN l.until_at>clock_timestamp() THEN c.node END AS owner
            FROM ha_sites h JOIN sites s ON s.id=h.site_id
            LEFT JOIN collector_policy p ON p.site_id=h.site_id
            LEFT JOIN LATERAL jsonb_array_elements_text(p.policy->'roles') r(role) ON true
            LEFT JOIN collector_leases l ON l.site_id=h.site_id AND l.role=r.role
            LEFT JOIN ha_controllers c ON l.sensor_id=CASE c.slot
                WHEN 1 THEN h.first_sensor ELSE h.second_sensor END
            ORDER BY s.name,r.role"""),
        "queues":await rows("""SELECT s.name, h.role, w.name AS worker, h.reported_at,
            (h.stats->>'queued')::bigint AS queued,
            coalesce((h.stats->>'quarantined')::bigint,0) AS quarantined,
            (h.stats->>'oldest_s')::bigint AS oldest_s
            FROM collector_health h JOIN sensors w ON w.id=h.sensor_id
            JOIN ha_sites p ON w.id IN (p.first_sensor,p.second_sensor)
            JOIN sites s ON s.id=p.site_id
            WHERE coalesce((h.stats->>'queued')::bigint,0)>0
               OR coalesce((h.stats->>'quarantined')::bigint,0)>0
            ORDER BY h.reported_at ASC LIMIT 200"""),
        "worker_errors":await rows("""SELECT w.name AS worker, h.role, h.reported_at,
            (h.stats->>'errors')::bigint AS errors, h.stats->'error_causes' AS causes,
            coalesce((h.stats->>'lease_retries')::bigint,0) AS lease_retries
            FROM collector_health h JOIN sensors w ON w.id=h.sensor_id
            JOIN ha_sites p ON w.id IN (p.first_sensor,p.second_sensor)
            WHERE (h.stats->>'errors')::bigint>0 OR (h.stats->>'lease_retries')::bigint>0
            ORDER BY h.reported_at DESC LIMIT 200"""),
        "events":await rows("SELECT * FROM ha_events ORDER BY id DESC LIMIT 30"),
    }


async def require_drained_queues(db, *, node=None, site=None):
    pending = (await db.execute(text("""
        SELECT 1 FROM ha_sites h JOIN collector_leases l ON l.site_id=h.site_id
        JOIN ha_controllers n ON l.sensor_id=CASE n.slot WHEN 1 THEN h.first_sensor
            ELSE h.second_sensor END
        LEFT JOIN collector_health w ON w.sensor_id=l.sensor_id AND w.role=l.role
        WHERE n.node=coalesce(CAST(:node AS text),n.node)
          AND h.site_id=coalesce(CAST(:site AS uuid),h.site_id)
          AND l.until_at>clock_timestamp()
          AND (w.reported_at IS NULL OR w.reported_at<clock_timestamp()-interval '25 seconds'
              OR coalesce((w.stats->>'queued')::bigint,1)<>0)
        LIMIT 1
    """), {"site":site, "node":node})).first()
    if pending:
        raise HTTPException(409, "Wait for fresh reports and empty collector queues before transferring roles")


class Maintenance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draining: bool


@router.put("/members/{node}")
async def maintenance(node: str, body: Maintenance, request: Request,
                      db=Depends(get_db), user=Depends(require_admin_user)):
    if not local_node():
        raise HTTPException(409, "Standalone controller")
    members = (await db.execute(text("""SELECT node,draining,diagnostics,
        coalesce(seen>clock_timestamp()-interval '15 seconds',false) AS live
        FROM ha_controllers ORDER BY slot FOR UPDATE"""))).mappings().all()
    if node not in {m["node"] for m in members}:
        raise HTTPException(404, "Unknown controller")
    votes = voter_status()
    if len(members) != 2 or not votes["quorum"] or any(
            not m["live"] for m in members if body.draining or m["node"] == node):
        raise HTTPException(409, "Restore quorum and controller connectivity")
    if body.draining and (not votes["witness"] or votes["voters"] != 3):
        raise HTTPException(409, "Restore all three voters before draining")
    if body.draining and any(m["draining"] or not m["diagnostics"].get("redundant")
                             for m in members):
        raise HTTPException(409, "Restore replication and the other controller first")
    if body.draining and (await db.execute(text("""
        SELECT 1 FROM ha_sites h CROSS JOIN ha_controllers n
        LEFT JOIN collector_policy p ON p.site_id=h.site_id
        LEFT JOIN LATERAL jsonb_array_elements_text(p.policy->'roles') r(role) ON true
        LEFT JOIN collector_health w ON w.sensor_id=CASE n.slot WHEN 1 THEN h.first_sensor
            ELSE h.second_sensor END AND w.role=r.role
        WHERE n.node<>:node AND (w.reported_at IS NULL OR
            w.reported_at<clock_timestamp()-interval '25 seconds') LIMIT 1
    """), {"node": node})).first():
        raise HTTPException(409, "Check quorum and standby workers for every site role")
    if body.draining:
        await require_drained_queues(db, node=node)
    await db.execute(text("UPDATE ha_controllers SET draining=:d WHERE node=:node"),
                     {"node":node, "d":body.draining})
    await event(db, "drain" if body.draining else "resume",node=node)
    await write_audit_log(db, actor=user, action="ha.maintenance", resource_type="controller",
                          resource_id=node, metadata=body.model_dump(), required=True)
    await db.commit()
    return {"node":node, "draining":body.draining}


@router.post("/sites/{site}/return")
async def handback(site: UUID, request: Request, db=Depends(get_db), user=Depends(require_admin_user)):
    if not local_node():
        raise HTTPException(409, "Standalone controller")
    votes = voter_status()
    if not (votes["quorum"] and votes["witness"] and votes["voters"] == 3):
        raise HTTPException(409, "Restore all three voters before returning a site")
    row = (await db.execute(text("""
        SELECT h.preferred FROM ha_sites h JOIN ha_controllers c ON c.node=h.preferred
        WHERE site_id=:site AND NOT c.draining
          AND (SELECT count(*) FROM ha_controllers WHERE NOT draining
               AND seen>clock_timestamp()-interval '15 seconds'
               AND (diagnostics->>'redundant')::boolean)=2
          AND c.seen>clock_timestamp()-interval '15 seconds'
          AND (c.diagnostics->>'redundant')::boolean
          AND (h.return_until IS NULL OR h.return_until<clock_timestamp())
        FOR UPDATE OF h
    """), {"site":site})).first()
    if not row:
        raise HTTPException(409, "Preferred member unavailable, not synchronized or already returning")
    await require_drained_queues(db, site=site)
    await db.execute(text("""UPDATE ha_sites SET return_until=clock_timestamp()+interval '90 seconds',
        revision=revision+1 WHERE site_id=:site"""), {"site":site})
    await event(db,"return_requested",site=site,node=row.preferred)
    await write_audit_log(db, actor=user, action="ha.handback", resource_type="site",
                          resource_id=str(site), metadata={"preferred":row.preferred}, required=True)
    await db.commit()
    return {"preferred":row.preferred, "state":"waiting_for_lease_expiry"}
