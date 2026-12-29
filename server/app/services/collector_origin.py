"""Authenticated origin for allowlisted agent enrollment and heartbeat requests."""
import hashlib
import hmac
from ipaddress import ip_address
import os
import time
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.services.sensor_rate_limit import HA_CACHE_RETRY_S, _redis_client


def _lease_unavailable():
    # A quota timeout can open the same cache circuit before registration.
    # Keep the worker's single retry outside that interval and inside its grant.
    headers = {"Retry-After": str(HA_CACHE_RETRY_S)} if os.getenv("ZENPLUS_HA_NODE") else None
    return HTTPException(503, "Collector origin service unavailable", headers=headers)


async def register(sid, epoch, bearer):
    # A short-lived role key only. Never put the sensor credential in forwarded requests.
    derived = hmac.digest(bearer.encode(), f"agent-origin-v1:{epoch}".encode(), "sha256")
    client = await _redis_client()
    if not client:
        raise _lease_unavailable()
    try:
        await client.set(f"collector-origin:{sid}:{epoch}", derived.hex(), ex=45)
    except Exception:
        raise _lease_unavailable() from None


async def verified_origin(request, db, direct, agent=None):
    value = request.headers.get("x-zenplus-origin")
    if value is None:
        return direct
    denied = HTTPException(403, "Invalid collector origin")
    try:
        sid, epoch, source, sent, nonce, proof = value.split("|")
        sensor = UUID(sid)
        ip = str(ip_address(source))
        if (str(sensor) != sid or ip != source or str(UUID(nonce)) != nonce or
                not 0 < int(epoch) < 2**63 or abs(time.time()-int(sent)) > 30 or
                len(proof) != 64 or not proof.isascii()):
            raise denied
    except (ValueError, TypeError):
        raise denied from None
    client = await _redis_client()
    if not client:
        raise HTTPException(503, "Collector origin service unavailable")
    try:
        key = await client.get(f"collector-origin:{sid}:{epoch}")
    except Exception:
        raise HTTPException(503, "Collector origin service unavailable") from None
    if not key:
        raise denied
    data = await request.body()
    msg = "|".join([sid, epoch, source, sent, nonce, request.url.path,
                    request.headers.get("x-agent-id", ""), hashlib.sha256(data).hexdigest()])
    expected = hmac.digest(bytes.fromhex(key), msg.encode(), "sha256").hex()
    if not hmac.compare_digest(expected, proof):
        raise denied
    site = await db.scalar(text("""
        SELECT s.site_id FROM sensors s
        JOIN collector_leases l ON s.id=l.sensor_id AND l.site_id=s.site_id
        JOIN collector_policy p ON p.site_id=s.site_id
        JOIN device_monitoring_vantages v ON v.sensor_id=s.id
        JOIN devices d ON v.device_id=d.id
        WHERE s.id=:sid AND s.status IN ('online','degraded','offline')
          AND s.api_key_hash IS NOT NULL AND l.epoch=:epoch AND l.until_at>now()
          AND l.role='agents' AND p.policy->'roles' ? 'agents'
          AND p.policy->'members' ? CAST(s.id AS text)
          AND coalesce(p.policy->'addresses'->>host(d.ip_address),host(d.ip_address))=:ip LIMIT 1
    """), {"sid": sensor, "epoch": int(epoch), "ip": ip})
    if not site or (agent and agent.get('site_id') and agent['site_id'] != site):
        raise denied
    try:
        fresh = await client.set(f"collector-nonce:{sid}:{nonce}", "1", ex=65, nx=True)
    except Exception:
        raise HTTPException(503, "Collector origin service unavailable") from None
    if not fresh:
        raise denied
    request.state.collector_site_id = site
    return ip
