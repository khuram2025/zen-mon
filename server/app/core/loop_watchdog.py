"""Event-loop stall watchdog for the API workers (diagnostics only).

Every request of a uvicorn worker, and every background loop started in it,
shares one event loop. A blocking call made directly in a coroutine (a
ClickHouse query, a subprocess, a socket) stops all of them until it returns:
small requests such as the service summary then wait seconds for their first
byte although their own work takes milliseconds.

A heartbeat task stamps the time every ``BEAT_S``; a daemon thread checks the
stamp and, when the loop has not run for ``STALL_S``, logs where the loop
thread is stuck (its current stack), once per stall, and how long the stall
lasted when the loop resumes. It also reports a backlog in the default thread
pool (``asyncio.to_thread``), the other shared wait. Nothing here changes how
requests are served.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import traceback

logger = logging.getLogger("zenplus.loop_watchdog")

BEAT_S = 0.25
STALL_S = 1.0
STACK_FRAMES = 15
# A default-pool queue at least this deep for BACKLOG_HOLD_S is reported
# (at most once per BACKLOG_REPORT_S).
BACKLOG_MIN = 8
BACKLOG_HOLD_S = 5.0
BACKLOG_REPORT_S = 60.0


def default_pool_backlog(loop: asyncio.AbstractEventLoop) -> tuple[int, int] | None:
    """(queued jobs, threads) of the loop's default executor, if it exists."""
    pool = getattr(loop, "_default_executor", None)
    queue = getattr(pool, "_work_queue", None)
    if pool is None or queue is None:
        return None
    return queue.qsize(), getattr(pool, "_max_workers", 0)


class LoopWatchdog:
    def __init__(self, loop: asyncio.AbstractEventLoop, *, stall_s: float = STALL_S, beat_s: float = BEAT_S):
        self.loop = loop
        self.stall_s = stall_s
        self.beat_s = beat_s
        self._last_beat = time.monotonic()
        self._loop_thread_id = threading.get_ident()
        self._stop = threading.Event()
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._stalled_since: float | None = None
        self._backlog_since: float | None = None
        self._backlog_reported = 0.0

    def start(self) -> None:
        self._loop_thread_id = threading.get_ident()
        self._last_beat = time.monotonic()
        self._task = self.loop.create_task(self._beat())
        self._thread = threading.Thread(target=self._watch, name="loop-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()

    async def _beat(self) -> None:
        while not self._stop.is_set():
            self._last_beat = time.monotonic()
            await asyncio.sleep(self.beat_s)

    def _loop_stack(self) -> str:
        frame = sys._current_frames().get(self._loop_thread_id)
        if frame is None:
            return "(loop thread not found)"
        return "".join(traceback.format_stack(frame, limit=STACK_FRAMES))

    def check(self, now: float | None = None) -> None:
        """One watchdog pass (the thread calls this; tests call it directly)."""
        now = time.monotonic() if now is None else now
        silent = now - self._last_beat
        if silent >= self.stall_s:
            if self._stalled_since is None:
                self._stalled_since = self._last_beat
                logger.warning(
                    "API event loop blocked for %.1f s; every request on this worker is waiting. "
                    "Loop thread is running:\n%s", silent, self._loop_stack())
        elif self._stalled_since is not None:
            logger.warning("API event loop resumed after a %.1f s stall", self._last_beat - self._stalled_since)
            self._stalled_since = None

        backlog = default_pool_backlog(self.loop)
        if backlog is None or backlog[0] < BACKLOG_MIN:
            self._backlog_since = None
            return
        if self._backlog_since is None:
            self._backlog_since = now
        if now - self._backlog_since >= BACKLOG_HOLD_S and now - self._backlog_reported >= BACKLOG_REPORT_S:
            self._backlog_reported = now
            logger.warning(
                "API thread pool backlog: %d jobs queued for %d threads for %.0f s; "
                "requests that need a thread are waiting", backlog[0], backlog[1], now - self._backlog_since)

    def _watch(self) -> None:
        while not self._stop.wait(self.beat_s):
            try:
                self.check()
            except Exception:  # diagnostics must never take the worker down
                logger.debug("loop watchdog check failed", exc_info=True)
