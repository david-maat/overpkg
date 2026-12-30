"""Run Service coroutines off the Qt main thread and deliver results back as signals.

Why a worker thread and not an asyncio/Qt event-loop bridge: qasync is an extra
dependency and `PySide6.QtAsyncio` is not shipped in `pyside6-essentials` (and is still
marked technical preview). One long-lived QThread that owns a private asyncio loop keeps
the Qt main loop untouched: `AsyncRunner.submit` schedules a coroutine on that loop with
`asyncio.run_coroutine_threadsafe`, and completion is reported through a queued Qt signal,
so callbacks always run on the GUI thread. Events the Service emits from the worker
thread are forwarded the same way by `EventBridge`.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal

from overpkg.core.events import Event

type Done = Callable[[Any], None]
type Failed = Callable[[BaseException], None]


class AsyncRunner(QObject):
    """Owns one background thread with an asyncio loop. Create once per window."""

    _finished = Signal(object, object, object, object)  # (future, callback, result, error)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._pending: set[Future[Any]] = set()
        self._pending_lock = threading.Lock()
        self._shut_down = False
        # Always queued: work that finishes before `submit` attaches its callback reports from
        # the GUI thread, and a direct call would overtake events still in the queue.
        self._finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def submit(
        self,
        work: Callable[[], Awaitable[Any]],
        on_done: Done,
        on_error: Failed | None = None,
    ) -> Future[Any]:
        """Run `work()` on the worker loop; call `on_done(result)` or `on_error(exc)` on
        the GUI thread when it finishes."""
        if self._shut_down:
            raise RuntimeError("runner is shut down")

        async def wrapped() -> Any:
            return await work()

        fut = asyncio.run_coroutine_threadsafe(wrapped(), self._loop)
        with self._pending_lock:
            self._pending.add(fut)

        def report(f: Future[Any]) -> None:
            # Runs on the worker thread. The future stays pending until `_deliver` has run
            # its callback on the GUI thread, so `busy` never reads False while a result is
            # still queued in the Qt event loop.
            if f.cancelled() or self._shut_down:
                self._forget(f)
                return
            exc = f.exception()
            if exc is not None:
                self._finished.emit(f, on_error, None, exc)
            else:
                self._finished.emit(f, on_done, f.result(), None)

        fut.add_done_callback(report)
        return fut

    def call(self, fn: Callable[[], Any], on_done: Done, on_error: Failed | None = None) -> None:
        """Run a synchronous service call (e.g. `journal`) on the worker thread too."""

        async def work() -> Any:
            return fn()

        self.submit(work, on_done, on_error)

    @property
    def busy(self) -> bool:
        with self._pending_lock:
            return bool(self._pending)

    def _forget(self, fut: Future[Any]) -> None:
        with self._pending_lock:
            self._pending.discard(fut)

    def shutdown(self, timeout: float = 5.0) -> None:
        """Cancel outstanding tasks, wait for their cleanup, stop the loop and close it.

        Safe to call more than once.
        """
        if self._shut_down:
            return
        self._shut_down = True
        if self._loop.is_running():

            async def _cancel_all() -> None:
                # Yield one turn so freshly submitted tasks enter try/finally before cancelling.
                await asyncio.sleep(0)
                current = asyncio.current_task()
                tasks = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.wait(tasks, timeout=timeout)

            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(_cancel_all(), self._loop).result(
                    timeout=timeout + 1
                )
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=timeout)
        if not self._thread.is_alive() and not self._loop.is_closed():
            self._loop.close()

    def _deliver(self, fut: Future[Any], callback: Any, result: object, error: object) -> None:
        self._forget(fut)
        if error is not None:
            if callback is not None:
                callback(error)
            return
        if callback is not None:
            callback(result)


class EventBridge(QObject):
    """Thread-safe `EventSink`: call it from any thread, `received` fires on the GUI thread."""

    received = Signal(object)

    def __call__(self, ev: Event) -> None:
        self.received.emit(ev)
