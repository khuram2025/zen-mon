"""The migration boundary never changes a live source or elects a writer."""
import asyncio
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.v1 import ha_migration as migration, collector
from app.core.database import get_db
from app.core.security import require_admin_user


def topology(**kw):
    base = dict(cluster="lab", hostname="monitor.example.test", controller_a="192.0.2.1",
                controller_b="192.0.2.2", voter="192.0.2.3", third_data=False)
    return base | kw


def summary(**kw):
    return dict(postgres_major=16, standby=False, queued=0, held=0, members=0, bindings=0,
                tables=56, views=19, unsupported=0, version="1.25.83") | kw


@pytest.mark.parametrize("bad", [
    {"hostname":"https://bad.test"}, {"hostname":"10.0.0.1"}, {"hostname":"bad.test:4000"},
    {"controller_a":"0.0.0.0"}, {"controller_b":"127.0.0.1"}, {"voter":"192.0.2.1"},
    {"cluster":"-flag"}, {"cluster":"no/path"}, {"password":"forbidden"}, {"third_data":"yes"},
    {"voter_name":"lab-a"}, {"voter_name":"lab-b"}, {"voter_name":"path/other"},
])
def test_invalid_destinations(bad):
    with pytest.raises(ValidationError):
        migration.Destination(**topology(**bad))


@pytest.mark.parametrize("bad", [
    {"queued":1}, {"version":"unknown"}, {"standby":True}, {"tables":0}, {"unsupported":1},
    {"postgres_major":15}, {"members":1}, {"bindings":1}, {"held":1},
])
def test_source_blockers(bad):
    assert not migration.blockers(summary())
    assert migration.blockers(summary(**bad))


@pytest.mark.parametrize("strict", [True, False])
def test_plan_is_offline_and_expiring(monkeypatch, strict):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import stage_migration as stage
    dst = migration.Destination(**topology(third_data=strict))
    plan = dict(format="zenplus-ha-stage-v1", plan_id=str(uuid4()), created=datetime.now(timezone.utc).isoformat(),
                source=summary(), inventory=dst.inventory(), cutover=False)
    assert stage.load_plan(plan).startswith("zstage_")
    assert sum(n["data"] for n in plan["inventory"]["nodes"]) == (3 if strict else 2)
    with pytest.raises(ValueError):
        stage.load_plan(plan | {"cutover":True})
    with pytest.raises(ValueError):
        stage.load_plan(plan | {"created":(datetime.now(timezone.utc)-timedelta(days=2)).isoformat()})


def test_extension_and_sequence_checks_fail_closed(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import stage_migration as stage
    replies = iter(["pgcrypto|public|1.3", "0", "counter|bigint|1|1|99|1|f|1", "counter|10|t"])
    monkeypatch.setattr(stage, "pg", lambda *a: next(replies))
    layout = stage.pg_layout("test")
    assert layout["extensions"] == {"pgcrypto":"1.3"}
    assert stage.sequence_state("test", layout) == ["counter|10|t"]
    for bad in ("pgcrypto|unexpected|1.3", "outside_allowlist|public|1.0"):
        monkeypatch.setattr(stage, "pg", lambda *a: bad)
        with pytest.raises(ValueError, match="unsupported extension"):
            stage.pg_layout("test")


def test_read_only_verify_waits_for_local_postgres(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import stage_migration as stage
    calls = []
    def readiness(argv):
        calls.append(argv)
        if len(calls) < 3:
            raise RuntimeError()
    monkeypatch.setattr(stage, "run", readiness)
    monkeypatch.setattr(stage.time, "sleep", lambda seconds: None)
    with pytest.raises(ValueError, match="unavailable"):
        stage.wait_local_postgres(timeout=0)
    stage.wait_local_postgres()
    assert len(calls) == 3 and all(cmd[4].endswith("pg_isready") for cmd in calls)


def test_direction_and_voter_identity(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import stage_migration as stage
    destination = migration.Destination(**topology(third_data=True, voter_name="lab-w"))
    inventory = destination.inventory()
    assert inventory["nodes"][2]["name"] == "lab-w"
    assert all(n["data"] for n in inventory["nodes"])
    plan = dict(format="zenplus-ha-stage-v1", plan_id=str(uuid4()), created=datetime.now(timezone.utc).isoformat(),
                source=summary(), inventory=inventory, cutover=False)
    assert stage.recovery_name(plan).startswith("zreturn_")
    assert stage.recovery_name(plan) != stage.load_plan(plan)
    with pytest.raises(ValueError, match="post-write"):
        stage.restore_return(plan, tmp_path, None, {"direction":"forward"}, None)
    with pytest.raises(ValueError, match="forward"):
        stage.restore(plan, tmp_path, None, None, {"direction":"return"}, None)
    with pytest.raises(ValueError, match="Unexpected recovery"):
        stage.snapshot(plan, tmp_path, None, "zenplus", returning=True)


def test_bound_return_requires_explicit_authority_and_separate_target(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"appliance/ha"))
    import stage_migration as stage
    inventory = migration.Destination(**topology(third_data=True)).inventory()
    plan = dict(format="zenplus-ha-stage-v1", plan_id=str(uuid4()), created=datetime.now(timezone.utc).isoformat(),
                source=summary(), inventory=inventory, cutover=False)
    with pytest.raises(ValueError, match="Refuse to detach"):
        stage.detach_recovery(plan, stage.load_plan(plan))
    with pytest.raises(ValueError, match="Explicit pair"):
        stage.restore_return(plan, tmp_path, None, dict(direction="return", drained_pair=True), None)
    with pytest.raises(ValueError, match="Explicit pair"):
        stage.restore_return(plan, tmp_path, None, dict(direction="return"), None, paired=True)
    with pytest.raises(ValueError, match="fenced return"):
        stage.snapshot(plan, tmp_path, None, "zenplus", paired=True)
    plan["inventory"] = migration.Destination(**topology()).inventory()
    with pytest.raises(ValueError, match="three data"):
        stage.drained_pair(plan)


def test_audited_plan_and_fresh_checks(monkeypatch):
    app = FastAPI()
    app.include_router(migration.router)
    audit = []
    report = summary()

    async def inventory(db):
        return report

    async def recorded(db, **kw):
        assert kw["required"]
        audit.append(kw["action"])

    class DB:
        async def commit(self):
            audit.append("commit")

    monkeypatch.setattr(migration, "inspect_source", inventory)
    monkeypatch.setattr(migration, "write_audit_log", recorded)
    app.dependency_overrides[get_db] = lambda: DB()
    client = TestClient(app)
    assert client.post("/ha/migration/plan", json=topology()).status_code in (401,403)
    app.dependency_overrides[require_admin_user] = lambda: object()
    assert client.get("/ha/migration/inventory").headers["cache-control"] == "no-store"
    report["queued"] = 123
    assert client.post("/ha/migration/plan", json=topology()).status_code == 409
    assert not audit
    report["queued"] = 0
    result = client.post("/ha/migration/plan", json=topology())
    assert result.status_code == 200 and result.json()["cutover"] is False
    assert audit == ["ha.migration.plan", "commit"]


def test_replay_bounds_check_every_timestamp_and_role(monkeypatch):
    monkeypatch.setattr(collector.site_ha, "local_node", lambda:"a")
    batch = SimpleNamespace(epoch=9, observed=100, records=[{"at":97},{"at":103}])
    class DB:
        async def execute(self, sql, args):
            assert "w.sensor_id=:sid" in str(sql) and "w.revision=:revision" in str(sql)
            assert "w.epoch=:epoch" in str(sql) and args["epoch"] == 9
            assert args["first"] == 97 and args["last"] == 103
            return SimpleNamespace(first=lambda:True)
    def allow(role):
        return asyncio.run(collector.replay_allowed(DB(),uuid4(),uuid4(),role,8,batch=batch))
    monkeypatch.setattr(collector.site_ha, "voter_status", lambda:{"quorum":False})
    assert not allow("syslog")
    monkeypatch.setattr(collector.site_ha, "voter_status", lambda:{"quorum":True})
    assert not any(allow(r) for r in ("ncm","agents","apm"))
    assert allow("syslog")
