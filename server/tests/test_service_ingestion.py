from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1 import agents
from app.schemas.agent import AgentResultsBatch
from app.services import host_insert_batcher as batcher
from app.services import host_metric_service as metrics


@pytest.mark.parametrize("code", [-2147483648, 0, 1077, 2147483647, 2147483648,
                                  3221225477, 4294967295, "4294967295"])
def test_windows_dword_and_signed_history_are_lossless(code):
    sink = metrics._CollectingClient()
    metrics._insert_service_state(sink, "a", "s", [{"exit_code": code, "pid": 4294967295}])
    _, rows, columns = sink.inserts[0]
    assert rows[0][columns.index("exit_code")] == int(code)
    assert rows[0][columns.index("pid")] == 4294967295


@pytest.mark.parametrize("bad", [4294967296, -2147483649, True, None, "bad", "0_0", 1.25, {}, []])
@pytest.mark.asyncio
async def test_invalid_service_row_isolated_before_batching(monkeypatch, bad):
    now = datetime.now(timezone.utc)
    stamp = dict(kind="service_state", timestamp=now)
    msg = AgentResultsBatch(agent_id=str(uuid4()), server_id=str(uuid4()), batch_id="b",
                            sequence_start=1, sequence_end=3, collected_at=now, sent_at=now,
                            agent_version="1.19.3", metrics=[
                                dict(stamp, data={"exit_code": bad}),
                                dict(stamp, data={"pid": bad}),
                                dict(stamp, data={"exit_code": 4294967295})])
    before = agents._host_results_batch_digest(msg)

    async def persist(a, s, bid, grouped):
        assert [v["exit_code"] for v in grouped["service_state"]] == [4294967295]
        return 1

    async def record(*args):
        pass

    monkeypatch.setattr(metrics, "_persist_metric_groups", persist)
    monkeypatch.setattr("app.services.agent_collection.record", record)
    accepted, rejected, errors, _ = await metrics.ingest_host_metric_batch(
        msg.agent_id, msg.server_id, msg, None)
    assert (accepted, rejected) == (1, 2)
    assert len(errors) == 2 and "sample 0:" in errors[0]
    assert agents._host_results_batch_digest(msg) == before


@pytest.mark.asyncio
async def test_permanent_encoder_error_no_retry_refresh_or_false_ack():
    class Broken:
        calls = 0

        def query(self, sql, **kwargs):
            self.calls += 1
            return SimpleNamespace(result_rows=[("v", "Int32")])

        def insert(self, *args, **kwargs):
            self.calls += 1
            raise batcher.DataError("Unable to encode column into type Int32")

    client = Broken()
    worker = batcher.HostInsertBatcher(lambda: client, max_rows=1)
    with pytest.raises(batcher.DataError):
        await worker.insert("test_permanent_error", ["v"], [[2**32]], "sample")
    assert client.calls == 2
    assert worker.stats["verified"] == 0


@pytest.mark.asyncio
async def test_admission_limit_releases_on_cancellation_and_times_out_before_db(monkeypatch):
    slots = asyncio.BoundedSemaphore(1)
    monkeypatch.setattr(agents, "_HOST_UPLOAD_SLOTS", slots)
    monkeypatch.setattr(agents, "_HOST_UPLOAD_WAIT_S", 0.01)
    holder = agents._host_upload_slot()
    await anext(holder)
    with pytest.raises(HTTPException) as exc:
        await anext(agents._host_upload_slot())
    assert exc.value.status_code == 503 and exc.value.headers["Retry-After"]
    with pytest.raises(asyncio.CancelledError):
        await holder.athrow(asyncio.CancelledError())
    assert not slots.locked()


def test_matching_timestamp_alone_is_not_proof_of_service_delivery():
    ts = datetime.now(timezone.utc)
    sink = metrics._CollectingClient()
    metrics._insert_service_state(sink, "a", "s", [{"timestamp": ts, "service_name": "one", "exit_code": 5}])
    table, rows, columns = sink.inserts[0]
    record = (ts, "s", "one", "unknown", "unknown", 0, 5)
    found = [record]
    client = SimpleNamespace(query=lambda *args, **kw: SimpleNamespace(result_rows=found))
    assert batcher.rows_present(client, table, columns, rows)
    assert not batcher.rows_present(client, table, columns, rows * 2)
    found[0] = (*record[:-1], 0)
    assert not batcher.rows_present(client, table, columns, rows)
