"""Bulk upgrades must respect platform, signature and agent capability."""
import asyncio
import uuid
from types import SimpleNamespace

from app.api.v1.servers import fleet_bulk_action
from app.schemas.agent import AgentBulkAction


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    def __init__(self, linux_rows):
        self.linux_rows = linux_rows
        self.calls = []
        self.committed = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params or {}))
        if "FROM agent_packages" in sql:
            return _Result([dict(platform=platform, flavor="full", version="1.19.6", signed=True)
                            for platform in ("windows", "linux")])
        if "FROM agents WHERE" in sql:
            linux = {row["id"]: row for row in self.linux_rows}
            return _Result([linux.get(i, dict(id=i, platform="windows")) for i in params["ids"]])
        return _Result([])

    async def commit(self):
        self.committed = True


def test_linux_agents_are_skipped_with_a_reason():
    win, lin = uuid.uuid4(), uuid.uuid4()
    db = FakeDB([{"id": lin, "hostname": "web-01", "platform": "linux"}])
    body = AgentBulkAction(agent_ids=[win, lin], action="trigger_upgrade")
    result = asyncio.run(fleet_bulk_action(body, db=db, user=SimpleNamespace(id=uuid.uuid4())))

    assert result["affected"] == 1
    assert result["skipped"] == [{
        "agent_id": str(lin), "hostname": "web-01",
        "reason": "Install the Linux agent once from this appliance and verify authorization and systemd",
    }]
    queued = [params["aid"] for sql, params in db.calls if "'upgrade_agent'" in sql]
    assert queued == [win]
    desired = next(params for sql, params in db.calls if "SET desired_version" in sql)
    assert desired["ids"] == [win]
    assert db.committed


def test_windows_only_selection_is_unchanged():
    ids = [uuid.uuid4(), uuid.uuid4()]
    db = FakeDB([])
    body = AgentBulkAction(agent_ids=ids, action="trigger_upgrade")
    result = asyncio.run(fleet_bulk_action(body, db=db, user=SimpleNamespace(id=uuid.uuid4())))
    assert result["affected"] == 2 and result["skipped"] == []
    assert [p["aid"] for s, p in db.calls if "'upgrade_agent'" in s] == ids
