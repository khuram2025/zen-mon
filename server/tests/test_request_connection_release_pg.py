"""Request sessions hand their connection back while they wait (disposable PG).

Every authenticated request used to keep one pooled connection from its
sign-in query until the response was sent, ClickHouse time included. A
RequestSession now ends a transaction that has only read once it is idle (or
right before a known wait), and keeps the connection whenever ending the
transaction could change anything: writes, row or advisory locks, local
settings, pending ORM changes, an explicit begin(), a stream or an operation
in flight.

The pool here has ONE connection, so "released" is directly observable.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from sqlalchemy import Column, Integer, String, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from app.core import database
from app.core.database import RequestSession, ThreadedClickHouse, install_release_tracking, release_connection

from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

_Base = declarative_base()


class Thing(_Base):
    __tablename__ = "zp_release_things"
    id = Column(Integer, primary_key=True)
    name = Column(String)


@pytest.fixture
def db(pg_db):
    pg_db.execute("CREATE TABLE zp_release_things (id int PRIMARY KEY, name text)")
    pg_db.execute("INSERT INTO zp_release_things VALUES (1, 'one')")
    return pg_db


@contextlib.asynccontextmanager
async def one_connection(db, *, idle_release=False):
    engine = create_async_engine(db.url, pool_size=1, max_overflow=0, pool_timeout=3)
    install_release_tracking(engine)
    maker = async_sessionmaker(engine, class_=RequestSession, expire_on_commit=False)
    try:
        async with maker() as s:
            s._zp_idle_release = idle_release
            yield s, engine
    finally:
        await engine.dispose()


def checked_out(engine) -> int:
    return engine.sync_engine.pool.checkedout()


def run(coro):
    return asyncio.run(coro)


def test_read_only_transaction_is_released_and_the_session_keeps_working(db):
    async def main():
        async with one_connection(db) as (s, engine):
            user_row = (await s.execute(text("SELECT name FROM zp_release_things WHERE id = 1"))).scalar()
            obj = await s.get(Thing, 1)
            assert checked_out(engine) == 1
            assert await release_connection(s) is True
            assert checked_out(engine) == 0 and not s.in_transaction()
            assert obj.name == "one", "loaded objects stay usable (expire_on_commit=False)"
            # The next statement takes a connection again and sees committed data.
            db.execute("UPDATE zp_release_things SET name = 'changed' WHERE id = 1")
            again = (await s.execute(text("SELECT name FROM zp_release_things WHERE id = 1"))).scalar()
            return user_row, again

    assert run(main()) == ("one", "changed")


@pytest.mark.parametrize("statement", [
    "INSERT INTO zp_release_things VALUES (2, 'two')",
    "UPDATE zp_release_things SET name = 'x' WHERE id = 1",
    "SELECT * FROM zp_release_things WHERE id = 1 FOR UPDATE",
    "SELECT pg_advisory_xact_lock(4242)",
    "SELECT pg_advisory_lock(4243)",
    "SELECT set_config('statement_timeout', '5s', true)",
    "SET LOCAL statement_timeout = '5s'",
    "WITH u AS (UPDATE zp_release_things SET name = 'y' WHERE id = 1 RETURNING id) SELECT * FROM u",
])
def test_a_transaction_with_effects_keeps_its_connection(db, statement):
    async def main():
        async with one_connection(db) as (s, engine):
            await s.execute(text("SELECT 1"))
            await s.execute(text(statement))
            await s.execute(text("SELECT 1"))          # later reads do not clear the mark
            released = await release_connection(s)
            held = checked_out(engine)
            await s.rollback()
            return released, held

    assert run(main()) == (False, 1)
    # The write was never committed early: rollback still undid it.
    assert db.scalar("SELECT count(*) FROM zp_release_things") == 1
    assert db.scalar("SELECT name FROM zp_release_things WHERE id = 1") == "one"


def test_a_new_transaction_after_commit_is_judged_on_its_own(db):
    async def main():
        async with one_connection(db) as (s, engine):
            await s.execute(text("INSERT INTO zp_release_things VALUES (3, 'three')"))
            await s.commit()
            await s.execute(text("SELECT 1"))
            return await release_connection(s), checked_out(engine)

    assert run(main()) == (True, 0)


def test_pending_orm_changes_and_explicit_transactions_keep_the_connection(db):
    async def main():
        async with one_connection(db) as (s, engine):
            obj = await s.get(Thing, 1)
            obj.name = "dirty"
            assert await release_connection(s) is False and checked_out(engine) == 1
            await s.rollback()

            s.add(Thing(id=9, name="new"))
            await s.execute(text("SELECT 1"))          # autoflush writes the INSERT
            assert await release_connection(s) is False
            await s.rollback()

            async with s.begin():
                await s.execute(text("SELECT 1"))
                assert await release_connection(s) is False
            return checked_out(engine)

    assert run(main()) == 0
    assert db.scalar("SELECT count(*) FROM zp_release_things") == 1


def test_a_stream_pins_the_connection(db):
    async def main():
        async with one_connection(db) as (s, engine):
            result = await s.stream(text("SELECT generate_series(1, 3)"))
            assert await release_connection(s) is False
            rows = [r[0] async for r in result]
            assert await release_connection(s) is False   # pinned for the session
            return rows

    assert run(main()) == [1, 2, 3]


def test_an_operation_started_during_a_release_waits_for_it(db):
    async def main():
        async with one_connection(db) as (s, engine):
            await s.execute(text("SELECT 1"))
            release = asyncio.create_task(release_connection(s))
            await asyncio.sleep(0)                      # the release is under way
            value = (await s.execute(text("SELECT 41 + 1"))).scalar()
            return await release, value

    released, value = run(main())
    assert released is True and value == 42


def test_an_operation_in_flight_blocks_a_release(db):
    async def main():
        async with one_connection(db) as (s, engine):
            slow = asyncio.create_task(s.execute(text("SELECT pg_sleep(0.3)")))
            await asyncio.sleep(0.05)
            during = await release_connection(s)
            await slow
            return during, await release_connection(s)

    assert run(main()) == (False, True)


def test_an_idle_request_session_releases_by_itself(db):
    async def main():
        async with one_connection(db, idle_release=True) as (s, engine):
            await s.execute(text("SELECT 1"))
            await s.execute(text("SELECT 2"))
            assert checked_out(engine) == 1             # back-to-back reads keep it
            await asyncio.sleep(database.IDLE_RELEASE_S * 3)
            idle = checked_out(engine)
            await s.execute(text("INSERT INTO zp_release_things VALUES (5, 'five')"))
            await asyncio.sleep(database.IDLE_RELEASE_S * 3)
            held = checked_out(engine)
            await s.rollback()
            return idle, held

    assert run(main()) == (0, 1)


def test_get_db_session_is_released_before_a_clickhouse_wait(db, monkeypatch):
    engine = create_async_engine(db.url, pool_size=1, max_overflow=0, pool_timeout=3)
    install_release_tracking(engine)
    monkeypatch.setattr(database, "AsyncSessionLocal",
                        async_sessionmaker(engine, class_=RequestSession, expire_on_commit=False))
    seen = {}

    class Client:
        def query(self, sql):
            seen["checked_out_during_query"] = checked_out(engine)
            return "rows"

    async def handler():
        gen = database.get_db()
        s = await gen.__anext__()
        try:
            await s.execute(text("SELECT name FROM zp_release_things"))
            seen["before"] = checked_out(engine)
            out = await ThreadedClickHouse(lambda: Client()).query("SELECT 1")
            # The request can still use its session afterwards.
            seen["after"] = (await s.execute(text("SELECT count(*) FROM zp_release_things"))).scalar()
            return out
        finally:
            await gen.aclose()
            await engine.dispose()

    assert run(handler()) == "rows"
    assert seen == {"before": 1, "checked_out_during_query": 0, "after": 1}


def test_other_sessions_are_left_alone(db):
    """Plain AsyncSession (tests, sessions bound to a connection) and engines
    without tracking are never released."""
    from sqlalchemy.ext.asyncio import AsyncSession

    async def main():
        engine = create_async_engine(db.url, pool_size=1, max_overflow=0)
        try:
            async with AsyncSession(engine) as plain:
                await plain.execute(text("SELECT 1"))
                a = await release_connection(plain)
            async with RequestSession(engine) as untracked:
                await untracked.execute(text("SELECT 1"))
                b = await release_connection(untracked)
            return a, b, await release_connection()     # no request session in context
        finally:
            await engine.dispose()

    assert run(main()) == (False, False, False)


def test_requests_waiting_on_clickhouse_no_longer_starve_the_pool(db, monkeypatch):
    """The field report's pattern: requests read (sign-in), then wait seconds
    on ClickHouse. With the connection held through the wait, a pool of one
    serves one request at a time and the others time out waiting for it."""
    engine = create_async_engine(db.url, pool_size=1, max_overflow=0, pool_timeout=0.5)
    install_release_tracking(engine)
    monkeypatch.setattr(database, "AsyncSessionLocal",
                        async_sessionmaker(engine, class_=RequestSession, expire_on_commit=False))

    class SlowClient:
        def query(self, sql):
            import time
            time.sleep(0.4)
            return "rows"

    async def request():
        gen = database.get_db()
        s = await gen.__anext__()
        try:
            await s.execute(text("SELECT name FROM zp_release_things WHERE id = 1"))   # sign-in read
            return await ThreadedClickHouse(lambda: SlowClient()).query("SELECT 1")
        finally:
            await gen.aclose()

    async def main():
        try:
            started = asyncio.get_running_loop().time()
            out = await asyncio.gather(*(request() for _ in range(6)))
            return out, asyncio.get_running_loop().time() - started
        finally:
            await engine.dispose()

    out, took = run(main())
    assert out == ["rows"] * 6
    assert took < 1.5, f"six requests should overlap their ClickHouse waits, took {took:.2f}s"
