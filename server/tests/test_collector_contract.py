from datetime import datetime, timezone
from uuid import uuid4
import base64
import json
import hashlib
import hmac
import pytest
from fastapi import HTTPException
from app.api.v1.collector import Batch, Policy, seal, validate_batch


def test_collector_policy_closed_by_default():
    assert Policy().roles == []
    for params in ({"roles":["agents"]}, {"members":[uuid4()],"roles":["shell"]},
                   {"members":[uuid4() for _ in range(3)]}, {"interval":1}):
        with pytest.raises(ValueError):
            Policy(**params)


def test_integrity_of_grant():
    payload = {"site":str(uuid4()),"active":True}
    key = uuid4().hex
    token = seal(payload,key)
    msg = base64.b64decode(token["payload"])
    assert json.loads(msg)==payload
    assert hmac.compare_digest(token["mac"],hmac.new(key.encode(),b"collector-v1:"+msg,hashlib.sha256).hexdigest())


def test_time_and_source_validation():
    now=int(datetime.now(timezone.utc).timestamp())
    body = Batch(id=uuid4(), site=uuid4(), epoch=1, observed=now,
                 records=[{"at":now,"source":"192.0.2.1","data":{"index":1}}])
    assert json.loads(validate_batch(body,{"192.0.2.1"},"interfaces"))==body.records
    with pytest.raises(HTTPException) as err:
        validate_batch(body,{"192.0.2.2"},"interfaces")
    assert err.value.status_code==403
    body.records[0]["source"] = []
    with pytest.raises(HTTPException) as malformed:
        validate_batch(body, {"192.0.2.1"}, "interfaces")
    assert malformed.value.status_code == 403
    body.records[0]["source"] = "192.0.2.1"
    body.records[0]["at"]-=3600*73
    with pytest.raises(HTTPException) as err:
        validate_batch(body,{"192.0.2.1"},"interfaces")
    assert err.value.status_code==422
