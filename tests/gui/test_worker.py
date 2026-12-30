import asyncio
import threading

import pytest

pytest.importorskip("PySide6.QtWidgets")

from concurrent.futures import wait

from overpkg.core.events import Event
from overpkg.gui.worker import AsyncRunner, EventBridge


def test_submit_delivers_result_on_gui_thread(qtbot):
    runner = AsyncRunner()
    got: list[object] = []

    async def work() -> int:
        await asyncio.sleep(0)
        return 42

    runner.submit(work, got.append)
    qtbot.waitUntil(lambda: got == [42], timeout=2000)
    assert not runner.busy
    runner.shutdown()
    runner.shutdown()


def test_errors_go_to_on_error(qtbot):
    runner = AsyncRunner()
    errors: list[BaseException] = []

    async def boom() -> None:
        raise RuntimeError("nope")

    runner.submit(boom, lambda _: None, errors.append)
    qtbot.waitUntil(lambda: len(errors) == 1, timeout=2000)
    assert str(errors[0]) == "nope"
    runner.call(lambda: 7, errors.append)
    qtbot.waitUntil(lambda: len(errors) == 2, timeout=2000)
    runner.shutdown()


def test_event_bridge_reaches_gui_thread(qtbot):
    bridge = EventBridge()
    with qtbot.waitSignal(bridge.received, timeout=2000) as blocker:
        bridge(Event("step-start", "apt", "curl"))
    assert blocker.args == [Event("step-start", "apt", "curl")]


def test_shutdown_cancels_tasks_runs_finally_and_closes_loop():
    runner = AsyncRunner()
    cleaned = threading.Event()
    delivered: list[object] = []

    async def long_work() -> str:
        try:
            await asyncio.sleep(3600)
            return "done"
        finally:
            cleaned.set()

    runner.submit(long_work, delivered.append, delivered.append)
    runner.shutdown()

    assert cleaned.is_set()
    assert not runner._thread.is_alive()
    assert runner._loop.is_closed()
    assert delivered == []

    # Second shutdown is a no-op.
    runner.shutdown()

    with pytest.raises(RuntimeError, match="runner is shut down"):
        runner.submit(long_work, delivered.append)


def test_result_never_overtakes_events_when_work_finishes_instantly(qtbot, monkeypatch):
    real = asyncio.run_coroutine_threadsafe

    def finished(coro, loop):
        future = real(coro, loop)
        wait([future])  # done before `submit` can attach its callback
        return future

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", finished)
    runner = AsyncRunner()
    bridge = EventBridge()
    order: list[str] = []
    bridge.received.connect(lambda ev: order.append(ev.kind))

    async def work() -> None:
        bridge(Event("step-start", "apt"))

    runner.submit(work, lambda _r: order.append("done"))
    assert order == []
    qtbot.waitUntil(lambda: "done" in order, timeout=3000)
    assert order == ["step-start", "done"]
    monkeypatch.undo()
    runner.shutdown()
