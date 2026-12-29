"""Control-plane invariants. VM evidence is recorded separately."""
import asyncio
import sys
from pathlib import Path
import pytest
from fastapi import HTTPException

from app.api.v1.high_availability import Maintenance, maintenance, route
from app.services.site_ha import cache_ready, eligible, stopping


def test_shutdown_marker_stops_heartbeats_before_request_drain(tmp_path):
    marker = tmp_path / "stopping"
    assert not stopping(marker)
    marker.touch()
    assert stopping(marker)


@pytest.mark.parametrize("change", [
    {"lag": 4}, {"state": "wait_bgsave"}, {"offset": 10}, {"offset": 3000000},
    {"lag": None}, {"state": "send_bulk"}, {"offset": -1}])
def test_replica_must_be_online_and_current(change):
    replica = dict(lag=1, state="online", offset=1999900)
    info = dict(role="master", connected_slaves=1, slave0=replica, master_repl_offset=2000000)
    assert cache_ready(info)
    assert not cache_ready(info | {"slave0": replica | change})
    assert not cache_ready(info | {"slave0": None})
    assert not cache_ready(info | {"connected_slaves": 2})


@pytest.mark.parametrize("candidate,owner,draining,online,expected", [
    ("a",None,False,True,True),
    ("b",None,False,True,False),
    ("b","b",False,True,True),
    ("b","b",True,False,False),
    ("a","a",True,True,False),
    ("b",None,False,False,True),
])
def test_preference_does_not_preempt_valid_owner(candidate,owner,draining,online,expected):
    assert eligible(candidate,"a",owner,draining,online) == expected


def test_standalone_never_advertises_or_updates_pair(monkeypatch):
    monkeypatch.delenv("ZENPLUS_HA_NODE", raising=False)
    assert asyncio.run(route(None,"syslog",None)).status_code == 503
    with pytest.raises(HTTPException) as err:
        asyncio.run(maintenance("a",Maintenance(draining=True),None,None,None))
    assert err.value.status_code == 409


def test_pair_database_must_be_verified_and_writable(monkeypatch):
    from app.core.database import _pair_args
    monkeypatch.delenv("ZENPLUS_HA_NODE", raising=False)
    assert _pair_args() == {}
    monkeypatch.setenv("ZENPLUS_HA_NODE","node-a")
    monkeypatch.setenv("ZENPLUS_HA_DATABASE_HOSTS","one,one")
    with pytest.raises(ValueError):
        _pair_args()
    monkeypatch.setenv("ZENPLUS_HA_DATABASE_HOSTS","one,two")
    assert _pair_args()["ssl"] == "verify-full"
    assert _pair_args()["target_session_attrs"] == "read-write"


def test_dark_middle_host_cannot_starve_final_writer(monkeypatch):
    import asyncpg
    from app.core import database as db
    monkeypatch.setenv("ZENPLUS_HA_NODE","node-a")
    monkeypatch.setenv("ZENPLUS_HA_DATABASE_HOSTS","a,b,c")
    monkeypatch.setattr(db,"_last_writer",None)
    calls = []
    async def connect(dsn, **kw):
        calls.append(kw["host"])
        assert kw["target_session_attrs"] == "read-write"
        assert kw["ssl"] == "verify-full" and kw["timeout"] == 2
        if kw["host"] == "a":
            raise asyncpg.TargetServerAttributeNotMatched("standby")
        if kw["host"] == "b":
            raise TimeoutError()
        return "writer"
    monkeypatch.setattr(asyncpg,"connect",connect)
    for _ in range(2):
        assert asyncio.run(db.connect_writer("unused")) == "writer"
    assert calls == ["a","b","c","c"]
    async def reject(*a, **kw):
        calls.append(kw["host"])
        raise asyncpg.InvalidPasswordError()
    monkeypatch.setattr(asyncpg,"connect",reject)
    with pytest.raises(asyncpg.InvalidPasswordError):
        asyncio.run(db.connect_writer("unused"))
    assert len(calls) == 5


def test_witness_has_no_data_or_application_credentials(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import cell
    inv = {"cluster":"dual","profile":"economy","nodes":[
        {"name":name,"address":"192.0.2."+str(i),"data":i<3}
        for i,name in enumerate(["a","b","w"],1)]}
    secret = {name:format(i,"064x") for i,name in enumerate(
        "superuser replication rewind application administration repl_ch keeper cache".split(),1)}
    witness = cell.render(inv,"w",secret)
    assert set(witness)=={"profile.json","etcd.json","keeper.xml","sentinel.conf"}
    assert secret["application"] not in str(witness)
    assert secret["superuser"] not in str(witness)
    peer = cell.render(inv,"b",secret)
    assert "replicaof 192.0.2.1 6379" in peer["redis.conf"]
    assert "verify required" in peer["proxy.cfg"]
    assert "replicaof" not in cell.render(inv,"a",secret)["redis.conf"]
    with pytest.raises(ValueError):
        cell.render(inv,"b",dict(secret,cache=secret["superuser"]))


def test_third_data_voter_has_no_collector_or_cache_service(monkeypatch):
    import json
    from app.core.database import _pair_args
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import cell
    inv = {"cluster":"strict","profile":"strict","nodes":[
        {"name":name, "address":"192.0.2."+str(i), "data":True}
        for i,name in enumerate(["a","b","c"],1)]}
    secret = {name:format(i,"064x") for i,name in enumerate(
        "superuser replication rewind application administration repl_ch keeper cache".split(),1)}
    third = cell.render(inv,"c",secret)
    assert {"patroni.json","clickhouse.xml","sentinel.conf","keeper.xml","voters.json"} <= third.keys()
    assert not {"redis.conf","proxy.cfg"} & third.keys()
    pg = json.loads(third["patroni.json"])
    assert pg["bootstrap"]["dcs"]["synchronous_mode_strict"] is True
    assert pg["watchdog"]["mode"] == "required"
    assert not any("zenha 192.0.2.3" in rule for rule in pg["postgresql"]["pg_hba"])
    monkeypatch.setenv("ZENPLUS_HA_NODE","a")
    monkeypatch.setenv("ZENPLUS_HA_DATABASE_HOSTS","a,b,c")
    assert _pair_args()["host"] == ["a","b","c"]
    for hosts in ["a,a,c","a,b,B","a,b,","a,b,c,d","a,b,/tmp"]:
        monkeypatch.setenv("ZENPLUS_HA_DATABASE_HOSTS",hosts)
        with pytest.raises(ValueError):
            _pair_args()


def test_voter_snapshot_expires(tmp_path, monkeypatch):
    import json
    import app.services.site_ha as service
    monkeypatch.setattr(service.time,"monotonic",lambda: 100)
    path = tmp_path/"status"
    assert not service.voter_status(path)["quorum"]
    for n, timestamp, valid in [(3,99,True),(2,98,True),(1,99,False),(3,80,False),(3,999,False)]:
        path.write_text(json.dumps(dict(voters=n,seen=timestamp,witness=True,quorum=True)))
        assert service.voter_status(path)["quorum"] is valid


def test_listener_must_use_worker_endpoint(tmp_path):
    from app.api.v1.high_availability import listening
    config = tmp_path/"listeners.json"
    config.write_text('{"sensor":"127.0.0.1"}')
    (tmp_path/"udp").write_text("0: 0100007F:0202 00000000:0000 07")
    assert listening("sensor","syslog",config,tmp_path,legacy=True)
    assert not listening("sensor","syslog",config,tmp_path)
    (tmp_path/"tcp").write_text("0: 0100007F:1972 00000000:0000 0A")
    assert listening("sensor","syslog",config,tmp_path)
    assert not listening("sensor","traps",config,tmp_path)
    assert not listening("unknown","syslog",config,tmp_path)
    (tmp_path/"tcp").write_text("0: 0100007F:01BB 00000000:0000 01")
    assert not listening("sensor","agents",config,tmp_path)
    (tmp_path/"tcp").write_text("0: 0100007F:01BB 00000000:0000 0A")
    assert listening("sensor","agents",config,tmp_path)


@pytest.mark.parametrize("fail",[True,False])
def test_rolling_stops_on_first_unhealthy_node(monkeypatch, fail):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    from rolling import maintain
    nodes = ["a","b"]
    members = [dict(node=n,online=True,draining=False,diagnostics={"redundant":True}) for n in nodes]
    sites = [dict(site_id="example",role="syslog",owner="a")]
    def status():
        return dict(members=members,sites=sites)
    def drain(node, active):
        members[nodes.index(node)]["draining"] = active
        if active:
            sites[0]["owner"] = nodes[1-nodes.index(node)]
    calls = []
    def service(node):
        assert members[nodes.index(node)]["draining"] and sites[0]["owner"] != node
        calls.append(node)
    args = (nodes,status,drain,lambda *_:True,service,lambda n: not fail)
    if fail:
        with pytest.raises(RuntimeError):
            maintain(*args)
        assert calls==["a"] and members[0]["draining"]
    else:
        maintain(*args)
        assert calls==nodes and not any(m["draining"] for m in members)


def test_queue_transfer_guard():
    from app.api.v1.high_availability import require_drained_queues
    class Reports:
        pending = True
        async def execute(self, query, params):
            assert "reported_at" in str(query) and "queued" in str(query)
            return self
        def first(self):
            return self.pending
    db=Reports()
    for target in ({"node":"a"},{"site":"site-a"}):
        db.pending = True
        with pytest.raises(HTTPException) as caught:
            asyncio.run(require_drained_queues(db, **target))
        assert caught.value.status_code == 409
        db.pending = False
        asyncio.run(require_drained_queues(db, **target))


def test_cold_start_requires_lock_and_expired_roles():
    from app.services.site_ha import start_pair
    from contextlib import asynccontextmanager
    class Db:
        writes = 0
        @asynccontextmanager
        async def transaction(self):
            yield
        async def fetchval(self, sql):
            assert "pg_try_advisory_xact_lock" in sql
            return self.lock
        async def execute(self, sql, node):
            assert "draining" in sql and "until_at>clock_timestamp()" in sql
            assert node == "a"
            self.writes += 1
    db = Db()
    db.lock = False
    asyncio.run(start_pair(db,"a"))
    assert db.writes == 0
    db.lock = True
    asyncio.run(start_pair(db,"a"))
    assert db.writes == 1


@pytest.mark.parametrize("states,index", [([True,False],0),([False,True],1),([True,True],None),([False,False],None)])
def test_local_agent_route_requires_one_endpoint(monkeypatch, states, index):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    from agent_route import select
    assert select(states) == index


@pytest.mark.parametrize("row,state", [
    ((56, 3, 3, 3, 0, 0, 0, 0), "ready"),
    ((56, 3, 3, 3, 1, 0, 0, 0), "pending"),
    ((56, 3, 3, 3, 0, 1, 0, 0), "pending"),
    ((56, 2, 3, 3, 1, 0, 0, 0), "degraded"),
    ((56, 3, 3, 3, 0, 0, 0, 1), "degraded"),
    ((56, 3, 3, 3, 0, 0, 1, 0), "degraded"),
    ((55, 3, 3, 3, 0, 0, 0, 0), "degraded"),
    ((56, 3, 2, 3, 0, 0, 0, 0), "degraded"),
])
def test_analytics_gate(row, state):
    from app.services.site_ha import replica_report
    report = replica_report(row, 56, 3)
    assert report["analytics_sync"] == (state == "ready")
    assert report["analytics_state"] == state
    assert (report["analytics_pending"], report["analytics_delay_s"]) == row[4:6]


def test_jobs_require_authority(monkeypatch):
    from app.services import ha_jobs
    class Session:
        async def fetchval(self, query, node):
            assert "pg_is_in_recovery()" in query and "NOT draining" in query
            return node == "leader"
    monkeypatch.setattr(ha_jobs, "voter_status",lambda:dict(quorum=False))
    assert not asyncio.run(ha_jobs.leader_ok(None))
    monkeypatch.setattr(ha_jobs, "voter_status",lambda:dict(quorum=True))
    monkeypatch.setattr(ha_jobs, "local_node",lambda:"leader")
    assert asyncio.run(ha_jobs.leader_ok(Session()))
    monkeypatch.setattr(ha_jobs, "local_node",lambda:"drained")
    assert not asyncio.run(ha_jobs.leader_ok(Session()))


@pytest.mark.parametrize("loss", [1, 15, 16, None])
def test_worker_cannot_start_during_leadership_change(monkeypatch, loss):
    from app.services import ha_jobs
    elapsed, pulses = [], []

    async def advance(seconds):
        elapsed.append(seconds)

    async def authorized(conn):
        return len(elapsed) != loss

    monkeypatch.setattr(ha_jobs.asyncio, "sleep", advance)
    monkeypatch.setattr(ha_jobs, "notify", lambda: pulses.append(len(elapsed)))
    monkeypatch.setattr(ha_jobs, "leader_ok", authorized)
    assert asyncio.run(ha_jobs.stable_authority(None)) is (loss is None)
    assert elapsed == [1] * (loss or 16)
    assert pulses == list(range(len(elapsed)))


def test_jobs_refuse_unsupervised_start(monkeypatch):
    from app.services import ha_jobs
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    with pytest.raises(RuntimeError, match="watchdog"):
        asyncio.run(ha_jobs.supervise())
