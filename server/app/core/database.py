import asyncio
import contextvars
import logging
import re
import threading

import clickhouse_connect
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Session, SessionTransactionOrigin

from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# PostgreSQL async engine
POOL_SIZE = 20
POOL_OVERFLOW = 10
def _pair_args():
    import os
    if not os.getenv("ZENPLUS_HA_NODE"):
        return {}
    hosts = os.environ["ZENPLUS_HA_DATABASE_HOSTS"].split(",")
    if (len(hosts) not in (2, 3) or len({h.lower() for h in hosts}) != len(hosts)
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", h) for h in hosts)):
        raise ValueError("HA requires two or three distinct database hosts")
    return {"host": hosts, "target_session_attrs": "read-write",
            "ssl": "verify-full", "timeout": 6, "command_timeout": 30}


class WriterUnavailable(ConnectionError):
    """The configured HA members did not provide a writable connection."""


_last_writer = None


async def connect_writer(dsn=None, *, server_settings=None):
    """Budget TLS and role detection per member. Never replay a query or transaction."""
    import asyncpg
    global _last_writer
    if dsn is None:
        dsn = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
    args = _pair_args()
    hosts = args.pop("host")
    # asyncpg applies a single deadline across all hosts in a host list.
    # The last verified writer is only a hint. Re-check the role on every connection.
    ordered = sorted(hosts, key=lambda host: host != _last_writer)
    args["timeout"] /= len(hosts)
    for index, host in enumerate(ordered):
        try:
            conn = await asyncpg.connect(dsn, host=host, server_settings=server_settings, **args)
        except (OSError, asyncpg.PostgresConnectionError,
                asyncpg.CannotConnectNowError, asyncpg.TargetServerAttributeNotMatched):
            if index == len(ordered)-1:
                raise WriterUnavailable("No writable HA member available") from None
            continue
        _last_writer = host
        return conn


engine = create_async_engine(
    settings.DATABASE_URL,
    **({"async_creator": connect_writer} if _pair_args() else {}),
    echo=settings.DEBUG,
    pool_size=POOL_SIZE,
    max_overflow=POOL_OVERFLOW,
    pool_pre_ping=True,
)


# ── Giving a request's connection back while it waits ────────────────────────
#
# A session keeps its pooled connection from its first statement until it
# commits, rolls back or closes. Every authenticated request reads the user and
# its sign-in session first, and nothing ended that transaction, so each request
# held one of its worker's connections (pool_size + max_overflow) for its whole
# duration -- including many seconds of ClickHouse work on a busy NetFlow,
# services or device page. With enough such requests in flight, short requests
# waited for a connection before they could even authenticate.
#
# A transaction that has only read can end at any point without changing what
# the request sees: PostgreSQL's READ COMMITTED takes a fresh snapshot for every
# statement anyway. So a request session ends its transaction (commit, which
# keeps loaded objects: expire_on_commit=False) after sign-in and before it
# waits on ClickHouse or a worker thread -- but only when it is safe:
#
# * the transaction began by itself (no explicit begin()/begin_nested());
# * nothing is pending in the unit of work, and no statement of the transaction
#   wrote or took anything bound to it: any statement other than a plain
#   SELECT/SHOW, and SELECTs with row locks, advisory locks (transaction or
#   session level: the connection must not return to the pool holding one),
#   set_config or INTO (_TX_EFFECT);
# * no operation of the session is in flight (an asyncio.gather may run a
#   ClickHouse wait beside a database read), and none started a stream or took
#   the raw connection.
#
# Anything else keeps the connection, exactly as before.

_TX_EFFECT_KEY = "zp_tx_effect"
_READ_START = re.compile(r"^\s*(?:\(\s*)*(SELECT|SHOW|WITH)\b", re.IGNORECASE)
_TX_EFFECT = re.compile(
    r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bFOR\s+(?:KEY\s+)?SHARE\b|ADVISORY|SET_CONFIG|\bINTO\b"
    r"|\b(?:INSERT|UPDATE|DELETE|MERGE|LOCK|NOTIFY|LISTEN)\b",
    re.IGNORECASE,
)


def statement_has_tx_effect(statement: str) -> bool:
    """True unless the statement only reads (see the rules above)."""
    return not _READ_START.match(statement or "") or bool(_TX_EFFECT.search(statement))


def _note_tx_effect(conn, cursor, statement, parameters, context, executemany):
    if statement_has_tx_effect(statement):
        conn.info[_TX_EFFECT_KEY] = True


def _clear_tx_effect(conn):
    conn.info.pop(_TX_EFFECT_KEY, None)


def _clear_tx_effect_on_checkin(dbapi_connection, connection_record):
    if connection_record is not None:
        connection_record.info.pop(_TX_EFFECT_KEY, None)


def install_release_tracking(async_engine) -> None:
    """Record, per connection, whether its transaction did more than read.
    RequestSession only releases connections of engines tracked this way."""
    sync_engine = async_engine.sync_engine
    if sync_engine.dialect.__dict__.get("_zp_tracked"):
        return
    event.listen(sync_engine, "before_cursor_execute", _note_tx_effect)
    event.listen(sync_engine, "commit", _clear_tx_effect)
    event.listen(sync_engine, "rollback", _clear_tx_effect)
    event.listen(sync_engine.pool, "checkin", _clear_tx_effect_on_checkin)
    sync_engine.dialect._zp_tracked = True


install_release_tracking(engine)


class _RequestSyncSession(Session):
    """Remembers the connections of its current transaction (for the check)."""


@event.listens_for(_RequestSyncSession, "after_begin")
def _remember_connection(session, transaction, connection):
    session.info.setdefault("zp_tx_connections", []).append(connection)


@event.listens_for(_RequestSyncSession, "after_transaction_end")
def _forget_connections(session, transaction):
    if transaction.parent is None:
        session.info.pop("zp_tx_connections", None)


# A request session idle this long between its own operations (waiting on
# ClickHouse, a worker thread, an HTTP call...) hands its connection back.
# Back-to-back queries keep it; the next statement after a release checks a
# connection out again.
IDLE_RELEASE_S = 0.1


class RequestSession(AsyncSession):
    """AsyncSession that can hand its connection back between operations."""

    sync_session_class = _RequestSyncSession

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._zp_busy = 0
        self._zp_releasing: asyncio.Event | None = None
        self._zp_pinned = False
        self._zp_idle_release = False      # get_db turns it on for request sessions
        self._zp_last_op = 0.0
        self._zp_timer: asyncio.TimerHandle | None = None
        self._zp_task: asyncio.Task | None = None

    def _zp_op_finished(self) -> None:
        if not self._zp_idle_release or self._zp_busy:
            return
        loop = asyncio.get_running_loop()
        self._zp_last_op = loop.time()
        if self._zp_timer is None:
            self._zp_timer = loop.call_later(IDLE_RELEASE_S, self._zp_idle_check)

    def _zp_idle_check(self) -> None:
        self._zp_timer = None
        if not self._zp_idle_release or self._zp_busy or self._zp_releasing is not None:
            return
        loop = asyncio.get_running_loop()
        left = self._zp_last_op + IDLE_RELEASE_S - loop.time()
        if left > 0.001:
            self._zp_timer = loop.call_later(left, self._zp_idle_check)
            return
        if self.in_transaction() and (self._zp_task is None or self._zp_task.done()):
            self._zp_task = loop.create_task(self.release_if_idle())

    def _zp_stop_idle_release(self) -> None:
        self._zp_idle_release = False
        if self._zp_timer is not None:
            self._zp_timer.cancel()
            self._zp_timer = None

    async def release_if_idle(self) -> bool:
        """End a read-only autobegun transaction so its connection returns to
        the pool; False (connection kept) whenever that is not certainly safe."""
        if self._zp_busy or self._zp_releasing is not None or self._zp_pinned:
            return False
        sync = self.sync_session
        tx = sync.get_transaction()
        if tx is None or tx.nested or tx.origin is not SessionTransactionOrigin.AUTOBEGIN:
            return False
        if sync.new or sync.dirty or sync.deleted:
            return False
        if sync.info.get("inventory.pinned"):  # inventory_query.PINNED_KEY: one REPEATABLE READ export
            return False
        conns = sync.info.get("zp_tx_connections", ())
        if not conns or not all(getattr(c.dialect, "_zp_tracked", False) for c in conns):
            return False        # an untracked engine: its writes cannot be seen
        if any(c.info.get(_TX_EFFECT_KEY) for c in conns):
            return False
        done = self._zp_releasing = asyncio.Event()
        try:
            await AsyncSession.commit(self)
            return True
        except Exception:
            logger.debug("could not end a read-only transaction early", exc_info=True)
            try:
                await AsyncSession.rollback(self)
            except Exception:
                pass
            return False
        finally:
            self._zp_releasing = None
            done.set()


def _guarded(name):
    base = getattr(AsyncSession, name)
    pins = name in ("stream", "stream_scalars", "connection")
    ends = name in ("aclose", "close", "invalidate")

    async def method(self, *args, **kwargs):
        if ends:
            self._zp_stop_idle_release()
        # Wait out a release in progress; count this operation as in flight.
        while self._zp_releasing is not None:
            await self._zp_releasing.wait()
        if pins:
            # A stream or the raw connection outlives this call: keep the
            # connection for the rest of the session.
            self._zp_pinned = True
        self._zp_busy += 1
        try:
            return await base(self, *args, **kwargs)
        finally:
            self._zp_busy -= 1
            if not ends:
                self._zp_op_finished()

    method.__name__ = method.__qualname__ = name
    method.__doc__ = base.__doc__
    return method


for _name in ("aclose", "close", "commit", "connection", "delete", "execute", "flush", "get", "get_one",
              "invalidate", "merge", "refresh", "reset", "rollback", "run_sync", "scalar", "scalars",
              "stream", "stream_scalars"):
    setattr(RequestSession, _name, _guarded(_name))


AsyncSessionLocal = async_sessionmaker(
    engine, class_=RequestSession, expire_on_commit=False
)

# The session of the request being served (set by get_db), so code that waits
# on ClickHouse or a thread can hand the request's connection back first.
_request_session: contextvars.ContextVar[AsyncSession | None] = contextvars.ContextVar(
    "zp_request_session", default=None)


async def release_connection(session: AsyncSession | None = None) -> bool:
    """Return the request's database connection to the pool before a wait, when
    its transaction has only read (``RequestSession.release_if_idle``). The
    session keeps working: its next statement takes a connection again. A no-op
    for any other session (tests' fakes, sessions bound to a connection)."""
    s = session if session is not None else _request_session.get()
    if not isinstance(s, RequestSession):
        return False
    return await s.release_if_idle()


async def to_thread_released(func, /, *args, **kwargs):
    """``asyncio.to_thread`` after handing the request's connection back."""
    await release_connection()
    return await asyncio.to_thread(func, *args, **kwargs)


class Base(DeclarativeBase):
    pass


def _writer_unavailable(exc):
    """Only map loss of a database connection or leader, never application errors."""
    import asyncpg
    from sqlalchemy.exc import DBAPIError
    if isinstance(exc, DBAPIError):
        return exc.connection_invalidated or getattr(exc.orig, "sqlstate", "") in {
            "08003", "08006", "57P01", "57P02", "57P03", "25006",
        }
    return isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError,
                            asyncpg.TargetServerAttributeNotMatched, WriterUnavailable))


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        session._zp_idle_release = True
        token = _request_session.set(session)
        try:
            yield session
        except Exception as exc:
            if _writer_unavailable(exc) and _pair_args():
                from fastapi import HTTPException
                raise HTTPException(503, "Database writer temporarily unavailable. "
                                    "Check the last operation before retrying.",
                                    headers={"Retry-After": "3", "Cache-Control": "no-store"}) from None
            raise
        finally:
            try:
                _request_session.reset(token)
            except ValueError:  # finalised in another context
                pass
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
    Before waiting, the request's database connection goes back to the pool
    when that is safe (``release_connection``).
    """

    __slots__ = ("_getter",)

    def __init__(self, getter=None):
        self._getter = getter or get_ch_client

    async def query(self, *args, **kwargs):
        getter = self._getter
        await release_connection()
        return await asyncio.to_thread(lambda: getter().query(*args, **kwargs))

    async def command(self, *args, **kwargs):
        getter = self._getter
        await release_connection()
        return await asyncio.to_thread(lambda: getter().command(*args, **kwargs))

    async def insert(self, *args, **kwargs):
        getter = self._getter
        await release_connection()
        return await asyncio.to_thread(lambda: getter().insert(*args, **kwargs))
