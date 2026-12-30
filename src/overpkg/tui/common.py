"""Pieces shared by every TUI screen: the review modal, service events and the root gate."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

from overpkg.core.events import Event
from overpkg.helper.trust import UntrustedHelperError, verify_helper_trust
from overpkg.views.plans import describe_error

type KeepaliveRunner = Callable[[], Awaitable[Any] | Any]


class ServiceEvent(Message):
    """A progress event from the Service, posted to the app with its emitting operation."""

    def __init__(self, event: Event, operation: str | None = None) -> None:
        super().__init__()
        self.event = event
        self.operation = operation


class ReviewScreen(ModalScreen[bool]):
    """Show a plan and ask for confirmation. Dismisses with True only on confirm.

    `body` is plain text (see `overpkg.views.plans.plan_text`). When `can_confirm` is false
    the confirm button is disabled and only Cancel works.
    """

    DEFAULT_CSS = """
    ReviewScreen { align: center middle; }
    ReviewScreen > Vertical {
        width: 90%; max-width: 110; height: auto; max-height: 90%;
        border: thick $primary; background: $surface; padding: 1 2;
    }
    ReviewScreen #review-title { text-style: bold; margin-bottom: 1; }
    ReviewScreen VerticalScroll { height: auto; max-height: 30; }
    ReviewScreen Horizontal { height: auto; align-horizontal: right; margin-top: 1; }
    ReviewScreen Button { margin-left: 2; }
    """

    BINDINGS = [  # noqa: RUF012
        Binding("y", "confirm", "Confirm"),
        Binding("n,escape", "cancel", "Cancel"),
    ]

    def __init__(self, title: str, body: str, *, can_confirm: bool = True) -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._can_confirm = can_confirm

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title, id="review-title")
            with VerticalScroll():
                yield Static(self._body, id="review-body", markup=False)
            with Horizontal():
                yield Button("Cancel [n]", id="cancel")
                yield Button(
                    "Confirm [y]", id="confirm", variant="primary", disabled=not self._can_confirm
                )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm":
            self.action_confirm()
        else:
            self.action_cancel()

    def action_confirm(self) -> None:
        if self._can_confirm:
            self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


def sudo_gate(
    app: App[Any],
    *,
    verify: Callable[[str], None] | None = None,
    run: Callable[..., Any] | None = None,
) -> bool:
    """Verify helper trust, then suspend the app and run `sudo -v` in the terminal.

    Before suspending or asking for a password, checks `verify_helper_trust` so the user
    is not prompted when the install is user-writable. Then suspends the app and runs
    `sudo -v` so the root helper can reuse sudo's cached credentials. Returns False if
    the helper is untrusted, suspend is unsupported, sudo failed, could not be launched,
    or was cancelled.
    """

    def _default_verify(python: str) -> None:
        # With OVERPKG_ALLOW_UNTRUSTED_HELPER=1 the warning must not be printed over the TUI.
        verify_helper_trust(python, warn=lambda msg: app.notify(msg, severity="warning"))

    verifier = verify if verify is not None else _default_verify
    try:
        verifier(sys.executable)
    except UntrustedHelperError as exc:
        app.notify(describe_error(exc), severity="error")
        return False

    runner = run if run is not None else subprocess.run
    error: OSError | None = None
    try:
        with app.suspend():
            print("overpkg needs root for some steps. sudo may ask for your password.")
            try:
                ok = runner(["sudo", "-v"], check=False).returncode == 0
            except OSError as exc:
                print(f"Cannot run sudo: {describe_error(exc)}")
                error = exc
                ok = False
    except SuspendNotSupported as exc:
        app.notify(
            f"Cannot suspend terminal for sudo: {describe_error(exc)}",
            severity="error",
        )
        return False
    if error is not None:
        app.notify(f"Cannot run sudo: {describe_error(error)}", severity="error")
        return False
    return ok


async def _refresh_sudo() -> None:
    """Run `sudo -n -v` non-interactively with DEVNULL stdio to refresh cached credentials."""
    proc = await asyncio.create_subprocess_exec(
        "sudo",
        "-n",
        "-v",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await proc.wait()
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        wait_task = asyncio.create_task(proc.wait())
        while not wait_task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(wait_task)
        raise


@asynccontextmanager
async def sudo_keepalive(
    interval: float = 60.0,
    run: KeepaliveRunner | None = None,
) -> AsyncIterator[None]:
    """Periodically refresh cached sudo credentials while a root operation runs.

    Runs `sudo -n -v` (or `run`, which may be sync or async) every `interval` seconds in
    a background asyncio task, ignoring failures, and cancels the task in a `finally`
    block when the operation ends.
    """
    if interval <= 0:
        raise ValueError(f"interval must be positive: {interval!r}")
    runner = run if run is not None else _refresh_sudo

    async def _loop() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                result = runner()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                pass

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def root_gate(app: App[Any], needed: bool, *, helper: bool = True) -> bool:
    """Run the app's root gate (default `sudo_gate`) when `needed`. True means go ahead.

    `helper` is False for root commands that do not run overpkg's own code as root, which
    therefore do not need a trusted install.

    Apps and tests override it by setting an attribute `root_gate: Callable[[App], bool]`.
    Any exception raised by the gate is reported via `app.notify` and treated as False.
    """
    if not needed:
        return True
    default = sudo_gate if helper else partial(sudo_gate, verify=lambda _python: None)
    gate = getattr(app, "root_gate", default)
    try:
        return bool(gate(app))
    except Exception as exc:
        app.notify(f"Root authentication failed: {describe_error(exc)}", severity="error")
        return False
