"""GitHub releases page: watched and detected repositories plus a changelog overview."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

from PySide6.QtCore import QItemSelectionModel, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLineEdit,
    QTableView,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from overpkg.core.models import (
    AdapterFailure,
    DetectionReport,
    Inventory,
    ReleaseReport,
    ReleaseStatus,
)
from overpkg.gui.models import ROW_ROLE, Column, Index, RowFilterProxy, RowTableModel
from overpkg.gui.table import Cell, configure_table
from overpkg.gui.theme import palette, theme_manager
from overpkg.gui.widgets import (
    Button,
    FilterCombo,
    KeyValue,
    PageHeader,
    Panel,
    PanelHero,
    SearchField,
    hbox,
    label,
    vbox,
)
from overpkg.gui.worker import AsyncRunner
from overpkg.views.plans import describe_error
from overpkg.views.releases import (
    ReleaseRow,
    RowStatus,
    changelog_markdown,
    is_web_url,
    overview_title,
    release_rows,
)
from overpkg.views.service import ServiceAPI

RECHECK_MS = 60 * 60 * 1000  # while the window stays open

_STATUS_FILTERS: tuple[tuple[str, RowStatus | None], ...] = (
    ("All repositories", None),
    ("New releases", "new"),
    ("Up to date", "ok"),
    ("Version unknown", "unknown"),
    ("Detected", "detected"),
)
_STATUS_TONES: dict[RowStatus, str | None] = {
    "new": "update",
    "unknown": "neutral",
    "detected": "duplicate",
}


@dataclass(frozen=True, slots=True)
class WatchRequest:
    """What the user entered in the "Watch repository" dialog."""

    repo: str
    version: str | None
    prereleases: bool


class WatchDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Watch repository")
        self.setMinimumWidth(420)
        self.repo = QLineEdit()
        self.repo.setPlaceholderText("owner/name or a GitHub URL")
        self.version = QLineEdit()
        self.version.setPlaceholderText("Leave empty to detect it")
        self.prereleases = QCheckBox("Include pre-releases")
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Watch")
        ok.setEnabled(False)
        self.repo.textChanged.connect(lambda t: ok.setEnabled(bool(t.strip())))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)
        layout.addWidget(label("Repository"))
        layout.addWidget(self.repo)
        layout.addWidget(label("Installed version"))
        layout.addWidget(self.version)
        layout.addWidget(self.prereleases)
        layout.addWidget(buttons)

    def request(self) -> WatchRequest:
        return WatchRequest(
            self.repo.text().strip(),
            self.version.text().strip() or None,
            self.prereleases.isChecked(),
        )


def ask_repository(parent: QWidget) -> WatchRequest | None:
    dialog = WatchDialog(parent)
    return dialog.request() if dialog.exec() == QDialog.DialogCode.Accepted else None


def ask_version(parent: QWidget, row: ReleaseRow) -> str | None:
    """The version of `row` the user has, with the latest release filled in."""
    text, ok = QInputDialog.getText(
        parent, "Installed version", f"Installed version of {row.name}:", text=row.latest
    )
    return text.strip() or None if ok else None


class ChangelogView(QTextBrowser):
    """Shows release notes. They are untrusted: no HTML, no resources, web links only."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("changelog")
        self.setOpenLinks(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.anchorClicked.connect(self._open)
        self._markdown = ""
        theme_manager().changed.connect(self._render)

    def show_markdown(self, text: str) -> None:
        self._markdown = text
        self._render()

    def _render(self) -> None:
        if not isValid(self):
            return
        self.document().setMarkdown(
            self._markdown,
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )
        self._style()

    def _style(self) -> None:
        """Space out blocks, wrap code and colour links; Markdown import does none of it."""
        document = self.document()
        links: list[tuple[int, int]] = []
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        block = document.begin()
        while block.isValid():
            style = block.blockFormat()
            if block.blockNumber() == 0:
                gap = 0
            elif style.headingLevel():
                gap = 24 if style.headingLevel() <= 2 else 14
            elif block.textList() is not None:
                gap = 3
            else:
                gap = 0 if style.nonBreakableLines() else 7
            style.setTopMargin(gap)
            style.setBottomMargin(0)
            style.setNonBreakableLines(False)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(style)
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                if fragment.charFormat().isAnchor():
                    links.append((fragment.position(), fragment.length()))
                it += 1
            block = block.next()
        colour = QTextCharFormat()
        colour.setForeground(QColor(palette().accent_text))
        for position, length in links:
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(colour)
        cursor.endEditBlock()

    @override
    def loadResource(self, type: int, name: QUrl | str) -> Any:
        return None

    def _open(self, url: QUrl) -> None:
        if is_web_url(url.toString()):
            QDesktopServices.openUrl(url)


def _short(source: str) -> str:
    """Fit a file path in the panel, keeping its end."""
    source = source.replace(str(Path.home()), "~", 1)
    return source if len(source) <= 36 else f"…{source[-35:]}"


def _columns() -> list[Column[ReleaseRow]]:
    return [
        Column("Project", lambda r: r.name),
        Column("Installed", lambda r: r.installed),
        Column("Latest", lambda r: r.latest),
        Column("Status", lambda r: r.status_text),
    ]


def _cells() -> list[Cell]:
    return [
        Cell("title", text=lambda r: r.name, subtitle=lambda r: r.repo),
        Cell("mono", text=lambda r: r.installed or "?", width=84),
        Cell("accent", text=lambda r: r.latest or "-", width=92),
        Cell(
            "status",
            text=lambda r: r.status_text,
            tone=lambda r: _STATUS_TONES.get(r.status),
            width=100,
        ),
    ]


class ReleasesFilterProxy(RowFilterProxy):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(text_of=lambda r: f"{r.name} {r.repo}", parent=parent)
        self._status: RowStatus | None = None

    def set_status(self, status: RowStatus | None) -> None:
        def _set() -> None:
            self._status = status

        self._update_filter(_set)

    @override
    def filterAcceptsRow(self, source_row: int, source_parent: Index) -> bool:
        if not super().filterAcceptsRow(source_row, source_parent):
            return False
        model = self.sourceModel()
        row = model.data(model.index(source_row, 0, source_parent), ROW_ROLE)
        return self._status is None or row.status == self._status


class ReleasesPage(QWidget):
    counted = Signal(int)  # watched repositories with new releases
    checked = Signal(object)  # tuple[AdapterFailure, ...] of the last check
    status_message = Signal(str)

    def __init__(
        self, service: ServiceAPI, runner: AsyncRunner, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.runner = runner
        # Dialog hooks; tests replace them.
        self.ask_repository: Callable[[QWidget], WatchRequest | None] = ask_repository
        self.ask_version: Callable[[QWidget, ReleaseRow], str | None] = ask_version
        self._inventory: Inventory | None = None
        self._generation = 0
        self._selected: ReleaseRow | None = None
        self._syncing = False

        self.model: RowTableModel[ReleaseRow] = RowTableModel(_columns(), parent=self)
        self.proxy = ReleasesFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        # --- primary column -------------------------------------------------------------
        header = PageHeader("Releases")
        self.check_button = Button("Check now", "secondary", icon="refresh")
        self.check_button.setObjectName("releases_check")
        self.check_button.clicked.connect(lambda: self.reload(refresh=True))
        self.add_button = Button("Add repository", "secondary", icon="tag")
        self.add_button.setObjectName("releases_add")
        self.add_button.clicked.connect(self.add_repository)
        header.add_action(self.check_button)
        header.add_action(self.add_button)

        self.search_field = SearchField("Search repositories…", "releases_search")
        self.search_field.install_shortcut(self)
        self.search_field.edit.textChanged.connect(self.proxy.set_text)
        self.status_combo = FilterCombo("filter")
        self.status_combo.setObjectName("releases_status")
        for text, value in _STATUS_FILTERS:
            self.status_combo.addItem(text, value)
        self.status_combo.currentIndexChanged.connect(
            lambda _i: self.proxy.set_status(self.status_combo.currentData())
        )
        toolbar = hbox(spacing=8)
        toolbar.addWidget(self.search_field, stretch=1)
        toolbar.addWidget(self.status_combo)

        self.count_label = label("", "meta")

        self.view = QTableView(self)
        self.view.setObjectName("releases_view")
        self.view.setModel(self.proxy)
        configure_table(self.view, _cells(), row_height=58, compact_height=42)

        primary = vbox(spacing=17)
        primary.addWidget(header)
        primary.addLayout(toolbar)
        primary.addWidget(self.count_label)
        primary.addWidget(self.view, stretch=1)

        # --- changelog panel --------------------------------------------------------------
        self.panel = Panel("Changelog", "tag", parent=self)
        self.panel.setMinimumWidth(350)
        self.hero = PanelHero("tag")
        self.kv_installed = KeyValue("Installed version", mono=True)
        self.kv_latest = KeyValue("Latest release", mono=True)
        self.kv_source = KeyValue("Version from")
        self._facts = self.panel.add_section(
            self.hero, self.kv_installed, self.kv_latest, self.kv_source, spacing=12
        )
        self.changelog = ChangelogView()
        self._notes_section = self.panel.add_section(self.changelog)

        self.watch_button = Button("Watch releases", "primary", icon="tag")
        self.watch_button.setObjectName("release_watch")
        self.watch_button.clicked.connect(self._watch_selected)
        self.version_button = Button("Set version", "panel", icon="check")
        self.version_button.setObjectName("release_version")
        self.version_button.clicked.connect(self._set_version)
        self.open_button = Button("GitHub", "panel", icon="link")
        self.open_button.setObjectName("release_open")
        self.open_button.setToolTip("Open the releases on GitHub")
        self.open_button.clicked.connect(self._open_selected)
        self.unwatch_button = Button("Unwatch", "panel", icon="close")
        self.unwatch_button.setObjectName("release_unwatch")
        self.unwatch_button.clicked.connect(self._unwatch)
        secondary = QWidget()
        secondary.setLayout(
            hbox(self.version_button, self.open_button, self.unwatch_button, spacing=8)
        )
        self._actions = self.panel.add_section(self.watch_button, secondary, spacing=10)
        panel_layout = self.panel.layout()
        if isinstance(panel_layout, QVBoxLayout):
            panel_layout.setStretchFactor(self._notes_section, 1)
        self.panel.finish()

        root = hbox(spacing=22, margins=(28, 28, 28, 24))
        root.addLayout(primary, stretch=3)
        root.addWidget(self.panel, stretch=2)
        self.setLayout(root)

        # --- wiring -----------------------------------------------------------------------
        self.view.selectionModel().selectionChanged.connect(self._on_selection_changed)
        for signal in (self.proxy.modelReset, self.proxy.rowsInserted, self.proxy.rowsRemoved):
            signal.connect(self._sync_selection)
        self._timer = QTimer(self)
        self._timer.setInterval(RECHECK_MS)
        self._timer.timeout.connect(lambda: self.reload(refresh=True))
        self._timer.start()
        self._show(None)
        self._sync_count()

    # --- loading ------------------------------------------------------------------------

    def load(self, inventory: Inventory, *, refresh: bool = False) -> None:
        """Check watched repositories and detect others, on the worker thread."""
        self._inventory = inventory
        self._generation += 1
        generation = self._generation
        self.check_button.setEnabled(False)
        self.count_label.setText("Checking GitHub…")

        async def work() -> tuple[ReleaseReport, DetectionReport]:
            report = await self.service.releases(inventory, refresh=refresh)
            return report, await self.service.detect_releases(inventory)

        self.runner.submit(
            work,
            lambda result: self._loaded(result[0], result[1], generation),
            lambda exc: self._load_failed(exc, generation),
        )

    def reload(self, *, refresh: bool = False) -> None:
        if self._inventory is not None:
            self.load(self._inventory, refresh=refresh)

    def _loaded(self, report: ReleaseReport, detected: DetectionReport, generation: int) -> None:
        if generation != self._generation:
            return
        self.check_button.setEnabled(True)
        self._syncing = True
        try:
            self.model.set_rows(release_rows(report, detected))
        finally:
            self._syncing = False
        self._sync_selection()
        self.counted.emit(sum(1 for s in report.statuses if s.new))
        failures: tuple[AdapterFailure, ...] = (*report.failures, *detected.failures)
        self.checked.emit(failures)

    def _load_failed(self, exc: BaseException, generation: int) -> None:
        if generation != self._generation:
            return
        self.check_button.setEnabled(True)
        self._sync_count()
        self.checked.emit((AdapterFailure("github", describe_error(exc)),))

    # --- selection ------------------------------------------------------------------------

    def _on_selection_changed(self) -> None:
        if self._syncing:
            return
        indexes = self.view.selectionModel().selectedRows()
        self._show(self.proxy.source_row(indexes[0].row()) if indexes else None)

    def _sync_selection(self, *_args: object) -> None:
        """Keep the selected repository across reloads and filters, else pick the first."""
        if self._syncing:
            return
        self._sync_count()
        rows: list[ReleaseRow] = self.proxy.visible_rows()
        key = self._selected.key if self._selected is not None else None
        index = next((i for i, r in enumerate(rows) if r.key == key), 0)
        self._syncing = True
        try:
            selection = self.view.selectionModel()
            if rows:
                selection.setCurrentIndex(
                    self.proxy.index(index, 0),
                    QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
            else:
                selection.clear()
        finally:
            self._syncing = False
        self._show(rows[index] if rows else None)

    def _sync_count(self) -> None:
        watched = [r for r in self.model.rows if r.watched]
        text = f"{len(watched)} watched"
        if new := sum(1 for r in watched if r.status == "new"):
            text += f" · {new} with new releases"
        if detected := len(self.model.rows) - len(watched):
            text += f" · {detected} detected"
        self.count_label.setText(text)

    def _show(self, row: ReleaseRow | None) -> None:
        self._selected = row
        for section in (self._notes_section, self._actions):
            self.panel.set_section_visible(section, row is not None)
        for kv in (self.kv_installed, self.kv_latest, self.kv_source):
            kv.setVisible(row is not None)
        if row is None:
            self.hero.set_text(
                "No repository selected", "Watch a repository to follow its releases."
            )
            return
        status = row.release
        self.hero.set_text(row.name, overview_title(status) if status else row.repo)
        self.kv_installed.set_value(row.installed or "unknown")
        self.kv_latest.setVisible(status is not None)
        self.kv_latest.set_value(f"{row.latest} · {row.published}" if row.latest else "none")
        self.kv_source.setVisible(bool(row.source))
        self.kv_source.key.setText("Version from" if status else "Detected by")
        self.kv_source.value.setText(_short(row.source))
        self.kv_source.value.setToolTip(row.source)
        self.changelog.show_markdown(changelog_markdown(status) if status else "")
        self.panel.set_section_visible(self._notes_section, status is not None)
        self.watch_button.setVisible(status is None)
        self.version_button.setVisible(status is not None and row.editable)
        self.unwatch_button.setVisible(status is not None)

    # --- actions ----------------------------------------------------------------------------

    def add_repository(self) -> None:
        request = self.ask_repository(self)
        if request is not None:
            self._edit(
                lambda: self.service.watch_release(
                    request.repo,
                    version=request.version,
                    prereleases=request.prereleases,
                    inventory=self._inventory,
                )
            )

    def _watch_selected(self) -> None:
        row = self._selected
        if row is not None:
            self._edit(lambda: self.service.watch_release(row.repo, inventory=self._inventory))

    def _set_version(self) -> None:
        row = self._selected
        version = self.ask_version(self, row) if row is not None else None
        if row is not None and version is not None:
            self._edit(
                lambda: self.service.set_release_version(
                    row.repo, version, inventory=self._inventory
                )
            )

    def _unwatch(self) -> None:
        row = self._selected
        if row is None:
            return

        def done(_result: object) -> None:
            self.status_message.emit(f"Stopped watching {row.repo}")
            self.reload()

        self.runner.call(lambda: self.service.unwatch_release(row.repo), done, self._edit_failed)

    def _open_selected(self) -> None:
        if self._selected is not None:
            QDesktopServices.openUrl(QUrl(self._selected.url))

    def _edit(self, call: Callable[[], Coroutine[Any, Any, ReleaseStatus]]) -> None:
        self.panel.setEnabled(False)
        self.add_button.setEnabled(False)
        self.runner.submit(call, self._edited, self._edit_failed)

    def _edited(self, status: ReleaseStatus) -> None:
        self._end_edit()
        self._selected = ReleaseRow.from_status(status)  # stays selected after the reload
        self.status_message.emit(f"{status.watch.repo}: {overview_title(status)}")
        self.reload()

    def _edit_failed(self, exc: BaseException) -> None:
        self._end_edit()
        self.status_message.emit(f"Error: {describe_error(exc)}")

    def _end_edit(self) -> None:
        self.panel.setEnabled(True)
        self.add_button.setEnabled(True)
