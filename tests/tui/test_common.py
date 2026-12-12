from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.app import App, SuspendNotSupported

from overpkg.helper.trust import UntrustedHelperError
from overpkg.tui.common import ReviewScreen, _refresh_sudo, root_gate, sudo_gate, sudo_keepalive


class Host(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.answers: list[bool | None] = []


@pytest.mark.parametrize(
    ("key", "can_confirm", "expected"),
    [
        ("y", True, True),
        ("n", True, False),
        ("escape", True, False),
        ("y", False, None),  # confirm disabled: still open
    ],
)
async def test_review_screen_keys(key: str, can_confirm: bool, expected: bool | None):
    app = Host()
    async with app.run_test() as pilot:
        app.push_screen(ReviewScreen("t", "body", can_confirm=can_confirm), app.answers.append)
        await pilot.pause()
        await pilot.press(key)
        await pilot.pause()
        assert app.answers == ([] if expected is None else [expected])


def test_root_gate_uses_app_override_only_when_needed():
    calls: list[object] = []

    class Gated:
        def root_gate(self, app: object) -> bool:
            calls.append(app)
            return False

    gated = Gated()
    assert root_gate(gated, False) is True  # pyright: ignore[reportArgumentType]
    assert root_gate(gated, True) is False  # pyright: ignore[reportArgumentType]
    assert calls == [gated]


def test_sudo_gate_handles_oserror_and_resumes_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("sudo: not found")

    monkeypatch.setattr("overpkg.tui.common.verify_helper_trust", lambda _py, **_kw: None)
    monkeypatch.setattr("overpkg.tui.common.subprocess.run", boom)

    events: list[str] = []
    notifications: list[tuple[str, str]] = []

    class StubApp:
        @contextmanager
        def suspend(self) -> Iterator[None]:
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        def notify(self, message: str, *, severity: str = "information") -> None:
            notifications.append((message, severity))

    assert sudo_gate(StubApp()) is False  # pyright: ignore[reportArgumentType]
    assert events == ["enter", "exit"]
    assert len(notifications) == 1
    assert notifications[0][1] == "error"
    assert "Cannot run sudo" in notifications[0][0]


def test_sudo_gate_catches_suspend_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    notifications: list[tuple[str, str]] = []
    sudo_calls: list[object] = []

    class StubApp:
        @contextmanager
        def suspend(self) -> Iterator[None]:
            yield

        def notify(self, message: str, *, severity: str = "information") -> None:
            notifications.append((message, severity))

    app = StubApp()

    def unsupported() -> Any:
        raise SuspendNotSupported("App.suspend is not supported in this environment.")

    monkeypatch.setattr(app, "suspend", unsupported)
    monkeypatch.setattr("overpkg.tui.common.verify_helper_trust", lambda _py, **_kw: None)

    def fake_run(*args: object, **kwargs: object) -> Any:
        sudo_calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    assert sudo_gate(app, run=fake_run) is False  # pyright: ignore[reportArgumentType]
    assert sudo_calls == []
    assert len(notifications) == 1
    assert notifications[0][1] == "error"
    assert "not supported" in notifications[0][0]


def test_sudo_gate_untrusted_helper_skips_suspend_and_sudo() -> None:
    events: list[str] = []
    notifications: list[tuple[str, str]] = []
    sudo_calls: list[object] = []

    class StubApp:
        @contextmanager
        def suspend(self) -> Iterator[None]:
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        def notify(self, message: str, *, severity: str = "information") -> None:
            notifications.append((message, severity))

    def untrusted(_python: str) -> None:
        raise UntrustedHelperError("refusing to run from user-writable venv")

    def fake_run(*args: object, **kwargs: object) -> Any:
        sudo_calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    assert (
        sudo_gate(StubApp(), verify=untrusted, run=fake_run) is False  # pyright: ignore[reportArgumentType]
    )
    assert events == []
    assert sudo_calls == []
    assert len(notifications) == 1
    assert notifications[0][1] == "error"
    assert "user-writable venv" in notifications[0][0]


def test_sudo_gate_trusted_helper_suspends_and_runs_sudo() -> None:
    events: list[str] = []
    notifications: list[tuple[str, str]] = []
    verified_pythons: list[str] = []
    sudo_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class StubApp:
        @contextmanager
        def suspend(self) -> Iterator[None]:
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        def notify(self, message: str, *, severity: str = "information") -> None:
            notifications.append((message, severity))

    def trusted(python: str) -> None:
        verified_pythons.append(python)

    def fake_run(*args: object, **kwargs: object) -> Any:
        sudo_calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    assert (
        sudo_gate(StubApp(), verify=trusted, run=fake_run) is True  # pyright: ignore[reportArgumentType]
    )
    assert verified_pythons == [sys.executable]
    assert events == ["enter", "exit"]
    assert sudo_calls == [((["sudo", "-v"],), {"check": False})]
    assert notifications == []


async def test_sudo_keepalive_ticks_repeatedly_and_stops_on_exit() -> None:
    calls = 0
    two_ticks = asyncio.Event()

    async def fake_run() -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            two_ticks.set()

    async with sudo_keepalive(interval=0.01, run=fake_run):
        await asyncio.wait_for(two_ticks.wait(), timeout=2.0)

    count_after_exit = calls
    assert count_after_exit >= 2
    await asyncio.sleep(0.05)
    assert calls == count_after_exit


async def test_sudo_keepalive_ignores_runner_failures() -> None:
    calls = 0
    two_ticks = asyncio.Event()

    def failing_run() -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            two_ticks.set()
        raise FileNotFoundError("sudo missing")

    async with sudo_keepalive(interval=0.01, run=failing_run):
        await asyncio.wait_for(two_ticks.wait(), timeout=2.0)

    assert calls >= 2


async def test_refresh_sudo_invokes_noninteractive_devnull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class FakeProc:
        returncode: int | None = 0

        async def wait(self) -> int:
            return 0

        def kill(self) -> None:
            pass

    async def fake_exec(*args: object, **kwargs: object) -> FakeProc:
        recorded.append((args, kwargs))
        return FakeProc()

    monkeypatch.setattr("overpkg.tui.common.asyncio.create_subprocess_exec", fake_exec)
    await _refresh_sudo()
    assert recorded == [
        (
            ("sudo", "-n", "-v"),
            {
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.DEVNULL,
                "stderr": asyncio.subprocess.DEVNULL,
            },
        )
    ]


def test_root_gate_catches_exception_and_notifies() -> None:
    notifications: list[tuple[str, str]] = []

    class BrokenGateApp:
        def root_gate(self, _app: object) -> bool:
            raise FileNotFoundError("sudo missing")

        def notify(self, message: str, *, severity: str = "information") -> None:
            notifications.append((message, severity))

    assert root_gate(BrokenGateApp(), True) is False  # pyright: ignore[reportArgumentType]
    assert len(notifications) == 1
    assert notifications[0][1] == "error"
    assert "Root authentication failed" in notifications[0][0]
    assert "sudo missing" in notifications[0][0]
