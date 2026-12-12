"""Textual TUI (v0.2). Install with the `tui` extra; Textual is imported lazily.

Root steps: the TUI builds its Service with `HelperClient(launcher="sudo",
noninteractive=True)`. Before executing a plan that needs root, `sudo_gate` first verifies
helper trust (`verify_helper_trust`) so no password prompt appears if the install is
user-writable, then suspends the app (`App.suspend()`) and runs `sudo -v` in the real
terminal so the password prompt is visible. While the root-needing operation runs,
`sudo_keepalive` periodically refreshes cached credentials via `sudo -n -v` in the
background so long operations do not outlive sudo's timeout; the helper reuses those cached
credentials (`sudo -n`, so it fails rather than drawing a prompt over the app) while the
app shows live progress. pkexec is left to the GUI.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from overpkg.core.events import EventSink
    from overpkg.views.service import ServiceAPI

type ServiceFactory = Callable[[EventSink], ServiceAPI]


def default_service(on_event: EventSink) -> ServiceAPI:
    """The real service, wired to the app's event sink and the sudo root helper."""
    from overpkg.core.service import Service
    from overpkg.helper.client import HelperClient

    return Service(on_event=on_event, root=HelperClient(launcher="sudo", noninteractive=True))


def run(factory: ServiceFactory | None = None) -> None:
    """Run the TUI until the user quits."""
    from overpkg.tui.app import OverpkgApp

    OverpkgApp(factory or default_service).run()
