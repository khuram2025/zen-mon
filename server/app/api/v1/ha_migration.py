"""Read-only source checks and audited, non-executable migration plans."""
import asyncio
from datetime import datetime, timezone
from ipaddress import IPv4Address
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from app.core.database import get_clickhouse_client, get_db
from app.core.security import require_admin_user
from app.services.audit_service import write_audit_log
from app.services.site_ha import local_node

router = APIRouter(prefix="/ha/migration", tags=["Controller HA"])


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    cluster: str = Field(pattern=r"^[a-z][a-z0-9-]{0,38}$")
    hostname: str = Field(min_length=3, max_length=253)
    controller_a: IPv4Address
    controller_b: IPv4Address
    voter: IPv4Address
    third_data: bool = Field(strict=True)
    voter_name: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,47}$")

    @model_validator(mode="after")
    def validate_topology(self):
        hosts = [self.controller_a, self.controller_b, self.voter]
        if len(set(hosts)) != 3 or any(
            h.is_loopback or h.is_multicast or h.is_unspecified or h.is_link_local
            or h.is_reserved or int(h) < (1 << 24) for h in hosts
        ):
            raise ValueError("Use three separate unicast addresses")
        if self.voter_name in {self.cluster + "-a", self.cluster + "-b"}:
            raise ValueError("Third voter must have its own member name")
        labels = self.hostname.lower().split(".")
        if (len(labels) < 2 or labels[-1].isdigit() or labels[-1] == "localhost" or
                any(not re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in labels)):
            raise ValueError("Use the shared DNS name without a URL, port or path")
        self.hostname = self.hostname.lower()
        return self

    def inventory(self):
        return {"cluster": self.cluster, "profile": "strict" if self.third_data else "economy",
                "nodes": [{"name": self.voter_name if ip == self.voter and self.voter_name else self.cluster + suffix,
                           "address": str(ip), "data": data}
                          for suffix, ip, data in [
                              ("-a", self.controller_a, True), ("-b", self.controller_b, True),
                              ("-c" if self.third_data else "-w", self.voter, self.third_data)]]}


def analytics():
    ch = get_clickhouse_client()
    rows = ch.query("""
        SELECT name, engine FROM system.tables WHERE database=currentDatabase()
        AND is_temporary=0 ORDER BY name
    """, settings={"max_execution_time": 5}).result_rows
    size = ch.query("""
        SELECT sum(bytes_on_disk) FROM system.parts WHERE active AND database=currentDatabase()
    """, settings={"max_execution_time": 5}).result_rows[0][0]
    supported = {"MergeTree", "ReplacingMergeTree", "SummingMergeTree", "AggregatingMergeTree"}
    return dict(history_bytes=int(size), tables=sum(engine in supported for _, engine in rows),
                views=sum(engine == "MaterializedView" for _, engine in rows),
                unsupported=sum(engine not in supported | {"MaterializedView"} for _, engine in rows))


async def inspect_source(db):
    from app.api.v1.system_updates import _get_version_info
    if local_node():
        raise HTTPException(409, "This controller already belongs to a pair")
    row = (await db.execute(text("""
        SELECT pg_database_size(current_database()) AS database_bytes,
               current_setting('server_version_num')::int / 10000 AS postgres_major,
               pg_is_in_recovery() OR current_setting('transaction_read_only')='on' AS standby,
               (SELECT count(*) FROM ha_controllers) AS members,
               (SELECT count(*) FROM ha_sites) AS bindings,
               (SELECT count(*) FROM devices) AS devices,
               (SELECT count(*) FROM agents) AS agents,
               (SELECT count(*) FROM sites) AS sites,
               (SELECT count(*) FROM sensors) AS sensors,
               (SELECT coalesce(sum((stats->>'queued')::bigint),0)::bigint FROM collector_health) AS queued,
               (SELECT coalesce(sum((stats->>'quarantined')::bigint),0)::bigint FROM collector_health) AS held
    """))).mappings().one()
    result = dict(row)
    result["version"] = _get_version_info()[0]
    try:
        result.update(await asyncio.wait_for(asyncio.to_thread(analytics), 8))
    except Exception:
        raise HTTPException(503, "Analytics inventory unavailable. Check the local database.") from None
    return result


def blockers(r):
    checks = [
        (r["members"] or r["bindings"], "Paired records exist. Review the existing cluster."),
        (r["standby"], "Use the standalone writable controller."),
        (r["postgres_major"] != 16, "The migration tool requires PostgreSQL 16."),
        (not re.fullmatch(r"\d+\.\d+\.\d+", r["version"]), "Cannot identify the installed release."),
        (r["unsupported"] or not r["tables"], "Review unknown or missing ClickHouse tables."),
        (r["queued"], "Drain all collector queues before taking a snapshot."),
        (r["held"], "Review quarantined collector batches before migration."),
    ]
    return [message for failed, message in checks if failed]


@router.get("/inventory")
async def source(response: Response, db=Depends(get_db), user=Depends(require_admin_user)):
    response.headers["Cache-Control"] = "no-store"
    snapshot = await inspect_source(db)
    return {"source": snapshot, "blockers": blockers(snapshot)}


@router.post("/plan")
async def prepare(destination: Destination, request: Request, response: Response,
                  db=Depends(get_db), user=Depends(require_admin_user)):
    response.headers["Cache-Control"] = "no-store"
    snapshot = await inspect_source(db)
    failures = blockers(snapshot)
    if failures:
        raise HTTPException(409, " ".join(failures))
    if request.url.hostname in {str(destination.controller_a), str(destination.controller_b),
                                str(destination.voter)}:
        raise HTTPException(409, "Reserve fresh hosts. Keep this source available for rollback.")
    plan_id = str(uuid4())
    plan = dict(format="zenplus-ha-stage-v1", plan_id=plan_id,
                created=datetime.now(timezone.utc).isoformat(), source=snapshot,
                inventory=destination.inventory(), hostname=destination.hostname,
                cutover=False)
    await write_audit_log(db, actor=user, action="ha.migration.plan", resource_type="controller",
                          resource_id=plan_id, metadata={"cluster": destination.cluster,
                          "profile": plan["inventory"]["profile"], "version": snapshot["version"]},
                          required=True)
    await db.commit()
    return plan
