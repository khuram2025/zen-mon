import asyncio
import threading

import clickhouse_connect
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

settings = get_settings()

# PostgreSQL async engine
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def get_clickhouse_client():
    """Backward-compatible name for the thread-local ClickHouse client.

    The underlying urllib3 pool is thread-safe, but a
    ``clickhouse_connect.HttpClient`` session is not: concurrent operations on
    one instance fail with ``Attempt to execute concurrent queries within the
    same session``.  Several legacy call sites are dispatched through
    ``asyncio.to_thread``; routing this long-standing accessor through the
    thread-local factory fixes those callers without allowing per-request
    client creation (and its file-descriptor leak) to return.
    """
    return get_ch_client()


_ch_threadlocal = threading.local()


def get_ch_client():
    """Thread-local ClickHouse client.

    A single ``clickhouse_connect`` client session does NOT allow concurrent
    queries ("Attempt to execute concurrent queries within the same session").
    Blocking API and background work runs in a bounded threadpool (usually via
    ``asyncio.to_thread``), so each worker thread gets its own client/session.
    Thread count (and thus open clients) is bounded by the threadpool size, so
    this does not leak fds the way a per-request client would.
    """
    c = getattr(_ch_threadlocal, "client", None)
    if c is None:
        c = clickhouse_connect.get_client(
            host=settings.CLICKHOUSE_HOST,
            port=settings.CLICKHOUSE_HTTP_PORT,
            database=settings.CLICKHOUSE_DB,
            username=settings.CLICKHOUSE_USER,
            password=settings.CLICKHOUSE_PASSWORD,
        )
        _ch_threadlocal.client = c
    return c


class ThreadedClickHouse:
    """Awaitable ClickHouse calls for ``async def`` code.

    ``clickhouse_connect`` is blocking: a query made directly in a coroutine
    stops the API worker's event loop until ClickHouse answers, so every other
    request on that worker (and every background loop in it) waits as well,
    whatever it reads. Each call here runs in a worker thread and takes that
    thread's own client from ``getter`` (thread-local clients must not be shared
    across threads). Pass the getter the caller already uses, so a module that
    resolves ``get_clickhouse_client`` by name keeps doing so (tests rely on it).
    """

    __slots__ = ("_getter",)

    def __init__(self, getter=None):
        self._getter = getter or get_ch_client

    async def query(self, *args, **kwargs):
        getter = self._getter
        return await asyncio.to_thread(lambda: getter().query(*args, **kwargs))

    async def command(self, *args, **kwargs):
        getter = self._getter
        return await asyncio.to_thread(lambda: getter().command(*args, **kwargs))

    async def insert(self, *args, **kwargs):
        getter = self._getter
        return await asyncio.to_thread(lambda: getter().insert(*args, **kwargs))
