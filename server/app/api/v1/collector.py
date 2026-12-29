"""Site collector control and ingestion. Never trust a site from a request body."""
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import hmac

import json
import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from app.api.v1.sensor_api import _authenticate, _strip_bearer, _lock_live_sensor_for_results
from app.api.v1.sensors import SENSOR_MANAGE
from app.core.database import get_db, get_clickhouse_client
from app.core.security import user_has_permission
from app.services.audit_service import write_audit_log
from app.services import site_ha
from app.services.collector_addresses import site_map, validate_aliases
from app.services.sensor_rate_limit import enforce_sensor_quota

router = APIRouter(tags=["Site collectors"])
ROLES = {"interfaces", "syslog", "traps", "netflow", "sflow", "agents", "discovery", "apm", "ncm"}
STREAMS = ROLES - {"agents", "apm", "ncm"}


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[str] = Field(default_factory=list, max_length=len(ROLES))
    members: list[UUID] = Field(default_factory=list, max_length=2)
    interval: int = Field(default=60, ge=30, le=3600)
    legacy_syslog: bool = False
    native_reporting: bool = False
    addresses: dict[str,str] = Field(default_factory=dict, max_length=1000)

    @model_validator(mode="after")
    def check(self):
        validate_aliases(self.addresses)
        if self.addresses and (not self.roles or not self.members):
            raise ValueError("Address mappings require an active site member")
        if set(self.roles) - ROLES or (self.roles and not self.members):
            raise ValueError("Select supported roles and a registered member")
        if len(set(self.members)) != len(self.members) or len(set(self.roles)) != len(self.roles):
            raise ValueError("Duplicate assignment")
        return self


class Report(BaseModel):
    version: str = Field(max_length=100)
    queued: int = Field(ge=0)
    quarantined: int = Field(default=0, ge=0)
    replay_capable: bool = False
    dropped: int = Field(ge=0)
    kernel_drops: int = Field(default=0, ge=0)
    errors: int = Field(ge=0, le=2**63-1)
    lease_retries: int = Field(default=0, ge=0, le=2**63-1)
    error_causes: dict[str, int] = Field(default_factory=dict, max_length=64)
    accepted: int = Field(ge=0)
    oldest_s: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_counts(self):
        if self.error_causes:
            import re
            if any(not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key) or n <= 0
                   for key, n in self.error_causes.items()) or sum(self.error_causes.values()) != self.errors:
                raise ValueError("Invalid collector error breakdown")
        return self


async def _caller(request, db):
    bearer = _strip_bearer(request.headers.get("authorization"))
    sensor = await _authenticate(request.headers.get("x-sensor-id"), bearer, db)
    await _lock_live_sensor_for_results(sensor, db)
    if not sensor["site_id"]:
        raise HTTPException(409, "Assign a site first")
    return sensor, bearer


async def _policy(db, site, lock=False):
    row = (await db.execute(text(
        "SELECT revision, policy FROM collector_policy WHERE site_id=:site" +
        (" FOR SHARE" if lock else "")), {"site": site})).first()
    return (row.revision, Policy.model_validate(row.policy)) if row else (0, Policy())


def _received(site: UUID):
    # Keep raw logs, interface details and peer addresses out of settings.
    # Replayed observations can be up to 72 hours old.
    rows = get_clickhouse_client().query("""
        SELECT sensor_id,role,sum(sample_count),max(received_at),max(observed_at)
        FROM collector_batches FINAL
        WHERE site_id={site:UUID} AND observed_at >= now()-INTERVAL 73 HOUR
          AND received_at >= now()-INTERVAL 15 MINUTE
        GROUP BY sensor_id,role
    """, parameters={"site": str(site)}, settings={"max_execution_time": 3}).result_rows
    return {(str(sid), role): dict(samples=int(n), received_at=received, observed_at=observed)
            for sid, role, n, received, observed in rows}


@router.get("/sites/{site}/collector")
async def overview(site: UUID, db=Depends(get_db), user=Depends(SENSOR_MANAGE)):
    revision, policy = await _policy(db, site)
    rows = (await db.execute(text("""
        SELECT s.id,s.name,s.status,s.version,h.role,h.stats,h.reported_at,
        COALESCE(l.until_at>now(),false) AS active
        FROM sensors s LEFT JOIN collector_health h ON h.sensor_id=s.id
        LEFT JOIN collector_leases l ON l.site_id=s.site_id AND l.sensor_id=s.id AND l.role=h.role
        WHERE s.site_id=:site ORDER BY s.name,h.role
    """), {"site": site})).mappings().all()
    received = {}
    available = True
    if STREAMS.intersection(policy.roles):
        try:
            received = await asyncio.to_thread(_received, site)
        except Exception:
            # Losing the analytics store must not prevent an administrator disabling a listener.
            available = False
    health = [dict(r, receipt=received.get((str(r["id"]), r["role"]))) for r in rows]
    return {"policy": policy, "revision": revision, "health": health, "storage_available": available}


@router.put("/sites/{site}/collector")
async def configure(site: UUID, policy: Policy, request: Request, revision: int,
                    db=Depends(get_db), user=Depends(SENSOR_MANAGE)):
    if not (await db.execute(text("SELECT id FROM sites WHERE id=:id FOR UPDATE"),
                             {"id": site})).first():
        raise HTTPException(404, "Unknown site")
    if (await _policy(db, site))[0] != revision:
        raise HTTPException(409, "Settings changed. Reload.")
    previous = (await _policy(db, site))[1]
    if "ncm" in policy.roles or "ncm" in previous.roles:
        if not await user_has_permission(db, user, "ncm.manage"):
            raise HTTPException(403, "NCM permission required")
    if (previous.addresses or policy.addresses or policy.native_reporting != previous.native_reporting):
        if not await user_has_permission(db, user, "devices.manage"):
            raise HTTPException(403,"Device management permission required")
    if site_ha.local_node():
        bound = (await db.execute(text("""
            SELECT first_sensor,second_sensor FROM ha_sites WHERE site_id=:site FOR SHARE
        """), {"site":site})).first()
        if bound and set(policy.members) != set(bound):
            raise HTTPException(409, "Change the registered HA pair before replacing its members")
    assignments = None
    for sid in policy.members:
        row = (await db.execute(text("""SELECT id FROM sensors WHERE site_id=:site AND id=:id
             AND api_key_hash IS NOT NULL AND status <> 'disabled'
             AND COALESCE(bootstrap_config->>'authorization_pending','false') <> 'true'"""),
             {"site": site, "id": sid})).first()
        if not row:
            raise HTTPException(422, "Member must be authorized at this site")
        current = await _addresses(db, sid)
        site_map(current, policy.addresses)
        if len(current) > 1000:
            raise HTTPException(422, "Split the assignment before enabling this site")
        if policy.roles and assignments is not None and current != assignments:
            raise HTTPException(422, "Assign the same device addresses to both collectors")
        assignments = current
    await db.execute(text("""INSERT INTO collector_policy(site_id,policy)
        VALUES(:site,CAST(:policy AS jsonb))
        ON CONFLICT(site_id) DO UPDATE SET policy=EXCLUDED.policy,
        revision=collector_policy.revision+1, changed_at=now()"""),
        {"site": site, "policy": policy.model_dump_json()})
    await write_audit_log(db, actor=user, action="collector.configure", resource_type="site",
                          resource_id=str(site), metadata=policy.model_dump(mode="json"),
                          required=True)
    await db.commit()
    return {"revision": revision+1}


async def _addresses(db, sid):
    rows = (await db.execute(text("""SELECT DISTINCT host(d.ip_address) AS address
        FROM device_monitoring_vantages v JOIN devices d ON d.id=v.device_id
        WHERE v.sensor_id=:id AND d.ip_address IS NOT NULL LIMIT 1001"""), {"id": sid})).all()
    return {r.address for r in rows}


def assignment_scope(policy):
    if not policy.addresses:
        return ""
    return hashlib.sha256(json.dumps(policy.addresses, sort_keys=True).encode()).hexdigest()


def seal(payload, bearer):
    msg = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return {"payload": base64.b64encode(msg).decode(),
            "mac": hmac.digest(bearer.encode(), b"collector-v1:"+msg, "sha256").hex()}


async def replay_allowed(db, site, sid, role, revision, *, batch=None):
    """Only an authenticated member may flush records from its own expired grant."""
    node = site_ha.local_node()
    if not node or role not in STREAMS or not site_ha.voter_status()["quorum"]:
        return False
    args = dict(site=site, sid=sid, role=role, node=node, revision=revision)
    extra = ""
    if batch is not None:
        times = [batch.observed, *(item["at"] for item in batch.records)]
        args.update(first=min(times), last=max(times), epoch=batch.epoch)
        extra = " AND w.epoch=:epoch AND w.started<=:first AND w.deadline>=:last"
    row = (await db.execute(text("""
        SELECT 1 FROM ha_observation_windows w
        JOIN ha_sites h ON w.site_id=h.site_id
        JOIN ha_controllers n ON n.node=:node
        WHERE w.site_id=:site AND w.sensor_id=:sid AND w.role=:role AND w.revision=:revision
          AND w.sensor_id=CASE n.slot WHEN 1 THEN h.first_sensor ELSE h.second_sensor END
          AND NOT n.draining AND n.seen>clock_timestamp()-interval '15 seconds'
          AND w.deadline BETWEEN extract(epoch FROM clock_timestamp())-259200
                             AND extract(epoch FROM clock_timestamp())
    """ + extra + " LIMIT 1"), args)).first()
    return bool(row)


async def remember_window(db, args, row, revision):
    await db.execute(text("""
        INSERT INTO ha_observation_windows(site_id,sensor_id,role,epoch,revision,started,deadline)
        SELECT :site,:sid,:role,:epoch,:revision,:deadline-35,:deadline
          WHERE EXISTS(SELECT FROM ha_sites WHERE site_id=:site)
        ON CONFLICT(site_id,sensor_id,role,epoch,revision) DO UPDATE
          SET deadline=GREATEST(ha_observation_windows.deadline, EXCLUDED.deadline)
    """), {**args, "epoch":row.epoch, "revision":revision, "deadline":row.deadline-10})
    if row.deadline % 64 == 0:
        await db.execute(text("""DELETE FROM ha_observation_windows WHERE ctid IN
            (SELECT ctid FROM ha_observation_windows WHERE
             deadline<extract(epoch FROM clock_timestamp())-259200 LIMIT 512)"""))


@router.post("/sensor/collector/{role}/lease")
async def lease(role: str, report: Report, request: Request, db=Depends(get_db)):
    if role not in ROLES:
        raise HTTPException(404)
    sensor, key = await _caller(request, db)
    site, sid = sensor["site_id"], sensor["id"]
    await enforce_sensor_quota("collector-control", str(sid), amount=1, limit=180)
    revision, cfg = await _policy(db, site, True)
    args = {"site": site, "sid": sid, "role": role}
    active = False
    if role in cfg.roles and sid in cfg.members:
        prev = (await db.execute(text("""SELECT stats FROM collector_health
            WHERE sensor_id=:sid AND role=:role FOR UPDATE"""), args)).scalar()
        previous_lag = (prev or {}).get("oldest_s", 0) >= 120
        lagged = report.oldest_s >= 120
        dropped = (report.dropped > (prev or {}).get("dropped",0)
                   or report.kernel_drops > (prev or {}).get("kernel_drops",0))
        if dropped or previous_lag != lagged:
            kind = "collector_drops" if dropped else "collector_lag" if lagged else "collector_recovered"
            await db.execute(text("""INSERT INTO sensor_events(sensor_id,kind,detail)
                VALUES(:sid,:kind,CAST(:data AS jsonb))"""),
                {"sid":sid,"kind":kind,"data":json.dumps(dict(role=role,oldest_s=report.oldest_s,
                    dropped=report.dropped,kernel_drops=report.kernel_drops))})
        await db.execute(text("""INSERT INTO collector_health(sensor_id,role,stats)
            VALUES(:sid,:role,CAST(:stats AS jsonb))
            ON CONFLICT(sensor_id,role) DO UPDATE SET stats=EXCLUDED.stats, reported_at=now()"""),
            {**args, "stats": report.model_dump_json()})
        if site_ha.local_node():
            permitted = await site_ha.admit(db, site, sid, role, cfg.members)
            if not permitted:
                replay = report.replay_capable and await replay_allowed(db, site, sid, role, revision)
                addresses = sorted(site_map(await _addresses(db,sid), cfg.addresses)) if replay else []
                if len(addresses) > 1000:
                    raise HTTPException(409, "Too many assigned addresses")
                await db.commit()
                return seal(dict(sensor=str(sid), site=str(site), role=role, revision=revision,
                    active=False, replay=replay, epoch=0, interval=cfg.interval, legacy=cfg.legacy_syslog,
                    addresses=addresses, paired=True, scope=assignment_scope(cfg), expires=int(time.time())+35), key)
            before = (await db.execute(text("""SELECT sensor_id FROM collector_leases
                WHERE site_id=:site AND role=:role AND until_at>clock_timestamp()"""),args)).scalar()
        # A standby can take over only after expiry; avoid flapping back to the primary.
        row = (await db.execute(text("""INSERT INTO collector_leases(site_id,role,sensor_id,until_at)
            VALUES (:site,:role,:sid,clock_timestamp()+interval '45 seconds')
            ON CONFLICT(site_id,role) DO UPDATE SET sensor_id=:sid, until_at=EXCLUDED.until_at,
            epoch=collector_leases.epoch+CASE WHEN collector_leases.sensor_id=:sid
              AND collector_leases.until_at>clock_timestamp() THEN 0 ELSE 1 END
            WHERE collector_leases.sensor_id=:sid OR collector_leases.until_at<clock_timestamp()
            RETURNING epoch, floor(extract(epoch FROM until_at))::bigint AS deadline"""), args)).first()
        active = bool(row)
        if active and site_ha.local_node() and role in STREAMS:
            await remember_window(db, args, row, revision)
        if active and site_ha.local_node() and before != sid:
            await site_ha.event(db, "acquired", site=site, role=role, epoch=row.epoch)
    if active and role == "agents":
        from app.services.collector_origin import register
        await register(sid, row.epoch, key)
    replay = not active and report.replay_capable and await replay_allowed(db, site, sid, role, revision)
    addresses = sorted(site_map(await _addresses(db, sid), cfg.addresses)) if active or replay else []
    if len(addresses)>1000:
        raise HTTPException(409, "Too many assigned addresses")
    payload = dict(sensor=str(sid), site=str(site), role=role, revision=revision,
                   active=active, replay=replay, epoch=row.epoch if active else 0, interval=cfg.interval,
                   legacy=cfg.legacy_syslog, addresses=addresses, paired=len(cfg.members)>1,
                   scope=assignment_scope(cfg),expires=row.deadline-10 if active else int(time.time())+35)
    await db.commit()
    return seal(payload, key)


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: UUID
    id: UUID
    epoch: int = Field(gt=0)
    observed: int = Field(gt=0)
    scope: str = Field(default="", max_length=64)
    records: list[dict] = Field(min_length=1, max_length=4096)


def validate_batch(batch, allowed, role):
    now = int(time.time())
    if not now-72*3600 <= batch.observed <= now+120:
        raise HTTPException(422, "Outside replay window")
    for item in batch.records:
        if (set(item) != {"source", "at", "data"} or
                not isinstance(item.get("source"), str) or item["source"] not in allowed):
            raise HTTPException(403, "Unexpected source")
        if type(item["at"]) is not int or not now-72*3600 <= item["at"] <= now+120:
            raise HTTPException(422, "Invalid timestamp")
        if not isinstance(item["data"], dict) or len(item["data"]) > 48:
            raise HTTPException(422, "Invalid record")
    try:
        raw = json.dumps(batch.records, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(422, "Invalid batch data") from None
    if len(raw.encode()) > 2_000_000:
        raise HTTPException(413)
    return raw


async def _native(db, role, batch, sid):
    """Map every asset to the authoritative assignment before feeding shared reports."""
    if role not in {"interfaces","traps","netflow","sflow"}:
        return
    if role in {"netflow", "sflow"}:
        from ipaddress import ip_address
        for item in batch.records:
            d = item["data"]
            try:
                for key in ("src","dst"):
                    if not isinstance(d.get(key), str):
                        raise ValueError
                    ip_address(d[key])
                for key,bits in (("sport",16),("dport",16),("proto",8),("bytes",64),
                                 ("packets",64),("input",32),("output",32),("sample",32),
                                 ("version",8),("sequence",32),("flags",8),("tos",8),("domain",32)):
                    val = d.get(key,0)
                    if type(val) is not int or not 0 <= val < (1 << bits):
                        raise ValueError
            except ValueError:
                raise HTTPException(422, "Invalid flow") from None
        return
    sources = list({i["source"] for i in batch.records})
    rows = await db.execute(text("""SELECT d.id,host(d.ip_address) FROM devices d
        JOIN device_monitoring_vantages v ON v.device_id=d.id
        WHERE v.sensor_id=:sid AND host(d.ip_address)=ANY(:sources)"""),
        {"sid":sid, "sources":sources})
    devices = {ip:str(device) for device,ip in rows}
    ports = {}
    for item in batch.records:
        d = item["data"]
        device = devices.get(item["source"])
        if not device or d.get("device",device) != device:
            raise HTTPException(403, "Mismatched collector device")
        d["device"] = device
        if role != "interfaces" or d.get("poll_failed"):
            continue
        idx = d.get("index")
        if type(idx) is not int or not 1 <= idx <= 2147483647:
            raise HTTPException(422, "Invalid port index")
        for k in ("in_bps","out_bps"):
            if k in d and (type(d[k]) not in (int,float) or not 0 <= d[k] <= 1e17):
                raise HTTPException(422,"Invalid port rate")
        for k in ("in_octets","out_octets","in_errors","out_errors","in_discards","out_discards","oper","admin","speed_mbps"):
            if k in d and (type(d[k]) is not int or not 0 <= d[k] < 2**64):
                raise HTTPException(422, "Invalid port counter")
        ports[(device,idx)] = dict(device=device,idx=idx,name=str(d.get("name",""))[:100],
            descr=str(d.get("description",""))[:160],speed=min(d.get("speed_mbps",0),10**10)*1000000,
            admin="up" if d.get("admin")==1 else "down" if d.get("admin")==2 else "unknown",
            oper="up" if d.get("oper")==1 else "down" if d.get("oper")==2 else "unknown",
            seen=item["at"])
    if ports:
        await db.execute(text("""INSERT INTO device_interfaces AS old
            (device_id,if_index,if_name,if_descr,if_speed,admin_status,oper_status,last_seen)
            SELECT device,idx,name,descr,speed,admin,oper,to_timestamp(seen)
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(device uuid,idx integer,
                name text,descr text,speed bigint,admin text,oper text,seen bigint)
            ORDER BY device,idx
            ON CONFLICT(device_id,if_index) DO UPDATE SET
                if_name=EXCLUDED.if_name,if_descr=EXCLUDED.if_descr,if_speed=EXCLUDED.if_speed,
                admin_status=EXCLUDED.admin_status,oper_status=EXCLUDED.oper_status,last_seen=EXCLUDED.last_seen
            WHERE (old.last_seen IS NULL OR old.last_seen < EXCLUDED.last_seen)
              AND (old.last_seen IS NULL OR old.last_seen < EXCLUDED.last_seen-interval '5 minutes'
                   OR (old.if_name,old.if_descr,old.if_speed,old.admin_status,old.oper_status)
                   IS DISTINCT FROM (EXCLUDED.if_name,EXCLUDED.if_descr,EXCLUDED.if_speed,EXCLUDED.admin_status,EXCLUDED.oper_status))"""),
            {"rows":json.dumps(list(ports.values()))})


def _insert(site, sid, role, batch, raw, native):
    get_clickhouse_client().insert("collector_batches", [[site,sid,role,batch.id,
        datetime.fromtimestamp(batch.observed, timezone.utc),len(batch.records),raw,int(native)]],
        column_names=["site_id","sensor_id","role","batch_id","observed_at","sample_count","records","project"],
        column_type_names=["UUID","UUID","LowCardinality(String)","UUID","DateTime64(3, 'UTC')","UInt32","String","UInt8"],
        settings={"async_insert":0,"insert_deduplication_token":f"{sid}:{batch.id}"})


@router.post("/sensor/collector/{role}/results")
async def results(role: str, batch: Batch, request: Request, db=Depends(get_db)):
    if role not in STREAMS:
        raise HTTPException(404)
    sensor, _ = await _caller(request, db)
    sid, site = sensor["id"], sensor["site_id"]
    if batch.site != site:
        raise HTTPException(403, "Invalid site")
    revision, cfg = await _policy(db, site, True)
    if role not in cfg.roles or sid not in cfg.members:
        raise HTTPException(403, "Disabled channel")
    for name, identity, cap in (("sensor",sid,900000),("site",site,1200000)):
        await enforce_sensor_quota("collector-"+name+"-"+role,str(identity),
                                   amount=len(batch.records),limit=cap)
    if batch.scope != assignment_scope(cfg):
        raise HTTPException(422, "Site addressing changed. Isolate the old queue.")
    mapped = site_map(await _addresses(db,sid),cfg.addresses)
    raw = validate_batch(batch, mapped,role)
    if cfg.addresses:
        for item in batch.records:
            ip = item["source"]
            if mapped[ip] != ip:
                item["data"]["local_source"] = ip
                item["source"] = mapped[ip]
        raw = json.dumps(batch.records, allow_nan=False, separators=(",", ":"))
        if len(raw.encode())>2_000_000:
            raise HTTPException(413)
    await enforce_sensor_quota("collector-bytes",str(sid),amount=len(raw),limit=512_000_000)
    digest = hashlib.sha256((role+str(site)+raw).encode()).hexdigest()
    args = {"sensor":sid, "id":batch.id,"digest":digest}
    claimed = (await db.execute(text("""INSERT INTO collector_receipts(sensor_id,batch_id,digest)
        VALUES(:sensor,:id,:digest) ON CONFLICT DO NOTHING RETURNING digest"""),args)).first()
    if not claimed:
        current = (await db.execute(text("""SELECT digest FROM collector_receipts
                WHERE sensor_id=:sensor AND batch_id=:id"""),args)).scalar_one()
        if current != digest:
            raise HTTPException(409,"Batch conflict")
        return {"accepted":len(batch.records),"duplicate":True}
    lease_ok = (await db.execute(text("""SELECT 1 FROM collector_leases WHERE site_id=:site
        AND role=:role AND sensor_id=:sid AND epoch=:epoch AND until_at>now() FOR SHARE"""),
        {"role":role,"site":site,"sid":sid,"epoch":batch.epoch})).first()
    if not lease_ok and not await replay_allowed(db, site, sid, role, revision, batch=batch):
        raise HTTPException(409,"Refresh collector lease")
    if cfg.native_reporting:
        await _native(db, role, batch, sid)
        if role in ("traps","interfaces"):
            raw = json.dumps(batch.records, allow_nan=False, separators=(",", ":"))
    await asyncio.to_thread(_insert,site,sid,role,batch,raw,cfg.native_reporting)
    if batch.id.int % 64 == 0:
        await db.execute(text("""DELETE FROM collector_receipts WHERE ctid IN
          (SELECT ctid FROM collector_receipts WHERE received_at<now()-interval '4 days' LIMIT 512)"""))
    await db.commit()
    return {"accepted": len(batch.records)}


class ConfigurationUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: UUID
    source: str = Field(max_length=45)
    epoch: int = Field(gt=0)
    content: str = Field(min_length=1, max_length=512000)


@router.post("/sensor/collector/ncm/backup")
async def backup(data: ConfigurationUpload, request: Request, db=Depends(get_db)):
    # Push-only import. Never expose stored credentials, SSH or config restore to the site.
    sensor, _ = await _caller(request, db)
    sid, site = sensor["id"], sensor["site_id"]
    _, cfg = await _policy(db, site, True)
    if data.site != site or "ncm" not in cfg.roles or sid not in cfg.members:
        raise HTTPException(403)
    await enforce_sensor_quota("configuration-upload",str(sid),amount=1,limit=120)
    source = site_map(await _addresses(db,sid),cfg.addresses).get(data.source)
    if not source:
        raise HTTPException(403)
    device = (await db.execute(text("""SELECT d.id FROM devices d JOIN device_ncm n ON d.id=n.device_id
        JOIN device_monitoring_vantages v ON d.id=v.device_id
        JOIN collector_leases l ON l.sensor_id=v.sensor_id AND l.site_id=:site
        WHERE v.sensor_id=:sid AND host(d.ip_address)=:source AND l.role='ncm' AND l.epoch=:epoch
        AND l.until_at>now()"""),dict(site=site,sid=sid,source=source,epoch=data.epoch))).scalar()
    if not device:
        raise HTTPException(403)
    lock = await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:id,0))"),{"id":str(device)})
    if not lock:
        raise HTTPException(409)
    if not data.content.strip() or "\x00" in data.content:
        raise HTTPException(422, "Invalid configuration")
    from app.api.v1.ncm import _save_config_version
    result = await _save_config_version(db, device, "running", data.content, "manual",
                                        "collector:"+str(sid), validated=False)
    await db.commit()
    return {"version_id":result["version_id"]}
