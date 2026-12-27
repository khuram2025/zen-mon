"""Resolve explicitly assigned inventory aliases only inside an authorized collector site."""
from ipaddress import ip_address, ip_network

from fastapi import HTTPException
from sqlalchemy import text

PRIVATE = tuple(map(ip_network, ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16","fc00::/7")))


def validate_aliases(entries):
    for canonical, local in entries.items():
        source, target = ip_address(canonical), ip_address(local)
        if (str(source) != canonical or str(target) != local or source == target or
                source.version != target.version or not any(target in net for net in PRIVATE)):
            raise ValueError("Use a unique inventory IP and a private site IP of the same family")
    if len(set(entries.values())) != len(entries):
        raise ValueError("Two devices cannot occupy the same local address")


def site_map(assigned, entries):
    """Return local to unique inventory address. Refuse ambiguous inputs."""
    result = {entries.get(addr,addr):addr for addr in assigned}
    if len(result) != len(assigned) or not entries.keys() <= set(assigned):
        raise HTTPException(409,"Address mapping and device assignments disagree")
    return result


async def aliases_for_sensor(db, sid):
    aliases = await db.scalar(text("""SELECT p.policy->'addresses' FROM sensors s
        JOIN collector_policy p ON p.site_id=s.site_id
        WHERE s.id=:sid AND p.policy->'members' ? CAST(s.id AS text)
        AND jsonb_array_length(p.policy->'roles')>0"""),{"sid":sid})
    if not aliases:
        return {}
    rows = await db.execute(text("""SELECT host(d.ip_address) FROM device_monitoring_vantages v
        JOIN devices d ON d.id=v.device_id WHERE v.sensor_id=:sid AND d.ip_address IS NOT NULL"""),{"sid":sid})
    site_map(set(rows.scalars()),aliases)
    return aliases
