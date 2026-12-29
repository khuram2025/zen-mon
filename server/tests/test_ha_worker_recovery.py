"""Worker telemetry, startup, routing and encrypted datagram retention."""
import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.api.v1.collector import Report


@pytest.fixture(autouse=True)
def ha_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "appliance/ha"))


def test_report_handles_old_and_new_workers():
    legacy = dict(version="test", queued=0, errors=2, accepted=0, oldest_s=0, dropped=0)
    assert Report(**legacy).error_causes == {}
    assert Report(**legacy, error_causes={"lease_timeout": 2}, lease_retries=1).lease_retries == 1
    for causes in [{"lease": 1}, {"raw?query": 2}, {"bad": -1, "ok": 3}]:
        with pytest.raises(ValidationError):
            Report(**legacy, error_causes=causes)


def test_source_fence_rejects_live_databases(monkeypatch):
    import stage_migration as m
    monkeypatch.setattr(m, "pg", lambda *_: "f")
    with pytest.raises(ValueError, match="drain all clients"):
        m.check_source_fence("qa_source")
    monkeypatch.setattr(m, "pg", lambda *_: "t")
    m.check_source_fence("qa_source")
    with pytest.raises(ValueError, match="Unsafe"):
        m.check_source_fence("bad.name")


def test_netflow_follows_configured_database(monkeypatch):
    from app.api.v1.netflow import common
    monkeypatch.setattr(common, "CH_DB", common._database_name("zreturn_test"))
    assert common.table_ref("flow_records") == "zreturn_test.flow_records"
    for name in ("", "1", "schema.other", "space here", "x`y"):
        with pytest.raises(ValueError):
            common._database_name(name)


def test_invalidated_transaction_skips_pool_lookup():
    from app.api.v1.netflow.access import _on_rollback

    class Broken:
        invalidated = True
        closed = False

        @property
        def info(self):
            raise AssertionError("must not reacquire an invalidated connection")

    _on_rollback(Broken())


def test_untrusted_or_unready_listener(monkeypatch):
    import worker_ready
    with pytest.raises(ValueError):
        worker_ready.wait_for_api("http://example.test", None)
    with pytest.raises(TimeoutError):
        worker_ready.wait_for_api("https://example.test", None, timeout=0)

    def invalid(*args, **kwargs):
        raise worker_ready.ssl.SSLCertVerificationError()

    monkeypatch.setattr(worker_ready.socket, "create_connection", invalid)
    with pytest.raises(worker_ready.ssl.SSLCertVerificationError):
        worker_ready.wait_for_api("https://example.test", None)


def test_udp_retained_until_one_owner(tmp_path):
    import udp_handoff as u
    tmp_path.chmod(0o700)
    assert u.owner([True, True]) is u.owner([False, False]) is None
    assert u.owner([False, True]) == 1
    q = u.Spool(tmp_path, "site", 4096, 300)
    q.add("syslog", b"example event")
    q.add("traps", b"x"*5000)
    assert q.stats["overflow"] == 1
    assert b"example event" not in (tmp_path / "queue.sqlite").read_bytes()
    q.sql.close()
    with pytest.raises(ValueError):
        u.Spool(tmp_path, "another", 4096, 300)
    q = u.Spool(tmp_path, "site", 4096, 300)
    sent = []
    q.flush("syslog", None, lambda *_: pytest.fail())
    assert q.used > 0

    def fail(*args):
        raise OSError()

    q.flush("syslog", "192.0.2.1", fail)
    assert q.stats["send_errors"] == 1 and q.used > 0
    q.flush("syslog", "192.0.2.1", lambda *args: sent.append(args))
    assert sent == [(b"example event", ("192.0.2.1", 514))]
    assert q.used == 0
    q.add("traps", b"x")
    q.sql.execute("UPDATE packets SET stamp=0")
    q.flush("traps", None, fail)
    assert q.stats["expired"] == 1


def test_agent_activity_extends_idle_deadline():
    from agent_route import bridge

    class Sink:
        def write(self, _):
            pass

        async def drain(self):
            pass

    async def exercise():
        client, server = asyncio.StreamReader(), asyncio.StreamReader()
        task = asyncio.create_task(bridge(client, Sink(), server, Sink(), idle=0.15))
        for _ in range(6):
            await asyncio.sleep(0.04)
            server.feed_data(b"x")
        assert not task.done()
        await asyncio.wait_for(task, 1)

    asyncio.run(exercise())
