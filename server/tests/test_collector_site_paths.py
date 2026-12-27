from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import time
import json
import hashlib
import hmac
import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1 import collector
from app.services import collector_origin
from app.services.collector_addresses import site_map


def test_overlapping_sites_are_scoped_and_fail_closed():
    aliases = ["192.0.2.10","192.0.2.11"]
    old = None
    for alias in aliases:
        policy = collector.Policy(members=[uuid4()], roles=["interfaces"], addresses={alias:"10.3.2.1"})
        assert site_map({alias}, policy.addresses) == {"10.3.2.1":alias}
        assert collector.assignment_scope(policy) != old
        old = collector.assignment_scope(policy)
        for assigned in (set(), {alias, "10.3.2.1"}):
            with pytest.raises(HTTPException):
                site_map(assigned,policy.addresses)
    for dst in ("127.0.0.1","0.0.0.0","169.254.169.254","9.9.9.9"):
        with pytest.raises(ValueError):
            collector.Policy(members=[uuid4()], roles=["agents"],addresses={aliases[0]:dst})


def test_forwarded_origin_requires_current_proof(monkeypatch):
    async def run():
        sid, site = uuid4(),uuid4()
        key = uuid4().bytes
        cache = SimpleNamespace(get=AsyncMock(return_value=key.hex()),set=AsyncMock(side_effect=[True,False]))
        monkeypatch.setattr(collector_origin,"_redis_client",AsyncMock(return_value=cache))
        db = SimpleNamespace(scalar=AsyncMock(return_value=site))
        path = "/api/v1/agents/heartbeat"
        prefix = f"{sid}|2|10.3.2.1|{int(time.time())}|{uuid4()}"
        payload = b'{}'
        msg = "|".join([prefix,path,"",hashlib.sha256(payload).hexdigest()])
        proof = prefix+"|"+hmac.digest(key,msg.encode(),"sha256").hex()
        def request(value, body=payload):
            r=Request({"type":"http","path":path,"headers":[(b"x-zenplus-origin",value.encode())]})
            r._body=body
            return r
        assert await collector_origin.verified_origin(request(proof),db,None,{"site_id":site})=="10.3.2.1"
        for r in (request(proof),request(proof,b"changed"),request(proof.replace("10.3.2.1","10.3.2.2")),request("bad")):
            with pytest.raises(HTTPException) as err:
                await collector_origin.verified_origin(r,db,None)
            assert err.value.status_code==403
        with pytest.raises(HTTPException):
            await collector_origin.verified_origin(request(proof),db,None,{"site_id":uuid4()})
    asyncio.run(run())


def test_native_rows_cannot_target_a_different_device():
    async def run():
        device=uuid4()
        db=SimpleNamespace(execute=AsyncMock(return_value=[(device,"192.0.2.1")]))
        batch=SimpleNamespace(records=[{"source":"192.0.2.1","at":int(time.time()),"data":{"device":str(uuid4()),"index":3}}])
        with pytest.raises(HTTPException) as err:
            await collector._native(db,"interfaces",batch,uuid4())
        assert err.value.status_code==403
        batch.records[0]["data"]={"device":str(device),"index":3,"in_bps":-1}
        with pytest.raises(HTTPException) as err:
            await collector._native(db,"interfaces",batch,uuid4())
        assert err.value.status_code==422
    asyncio.run(run())
