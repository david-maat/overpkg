"""PySide6 desktop GUI (v0.3). Install with the `gui` extra; Qt is imported lazily.

Root steps go through `HelperClient(launcher="pkexec")`, so polkit shows its own
graphical password dialog. Service coroutines run on a worker thread; see
`overpkg.gui.worker` for why.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from overpkg.core.events import EventSink
    from overpkg.views.service import ServiceAPI

type ServiceFactory = Callable[[EventSink], ServiceAPI]


def default_service(on_event: EventSink) -> ServiceAPI:
    """The real service, wired to the window's event sink and the pkexec root helper."""
    from overpkg.core.service import Service
    from overpkg.helper.client import HelperClient

    return Service(on_event=on_event, root=HelperClient(launcher="pkexec"))


def run(factory: ServiceFactory | None = None) -> int:
    """Show the main window and run the Qt event loop. Returns the exit code."""
    import sys

    from PySide6.QtWidgets import QApplication

    from overpkg.gui.window import MainWindow

    qapp = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(factory or default_service)
    window.show()
    return qapp.exec()
