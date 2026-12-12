"""Available updates page: checkable, filterable updates table plus the update queue panel."""

from __future__ import annotations

import re
from collections.abc import Sequence
from itertools import zip_longest
from typing import Literal, override

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from overpkg.gui.models import ROW_ROLE, Column, Index, RowFilterProxy, RowTableModel
from overpkg.gui.table import Cell, configure_table
from overpkg.gui.theme import manager_tone, theme_manager
from overpkg.gui.widgets import (
    Button,
    FilterCombo,
    IconLabel,
    PageHeader,
    Panel,
    PanelHero,
    SearchField,
    clear_layout,
    frame,
    hbox,
    label,
    manager_badge,
    vbox,
)
from overpkg.views.plans import UpdateChoice

type BumpKind = Literal["major", "minor", "patch"]

_BUMP_CHOICES: tuple[tuple[str, BumpKind | None], ...] = (
    ("All versions", None),
    ("Major", "major"),
    ("Minor", "minor"),
    ("Patch", "patch"),
)

_MAX_VISIBLE_CARDS = 5


def _numeric_parts(version: str) -> tuple[int, ...]:
    """Extract numeric components from a version string by splitting on non-digits."""
    return tuple(int(part) for part in re.split(r"\D+", version.strip()) if part)


def classify_bump(current: str, latest: str) -> BumpKind | None:
    """Classify a version bump by the first differing numeric component.

    Splits both versions on non-digits and compares numeric components from the left:
    index 0 -> "major", index 1 -> "minor", index 2+ -> "patch". Returns None when either
    version has no numeric components or both have identical numeric components.
    """
    old = _numeric_parts(current)
    new = _numeric_parts(latest)
    if not old or not new:
        return None
    for index, (a, b) in enumerate(zip_longest(old, new, fillvalue=0)):
        if a != b:
            if index == 0:
                return "major"
            if index == 1:
                return "minor"
            return "patch"
    return None


def _package_subtitle(row: UpdateChoice) -> str:
    scope = row.scope.capitalize()
    return f"{scope} · {row.arch}" if row.arch else scope


def updates_columns() -> list[Column[UpdateChoice]]:
    return [
        Column("Package", lambda r: r.name),
        Column("Manager", lambda r: r.manager),
        Column("Installed", lambda r: r.current),
        Column("Available", lambda r: r.latest),
        Column("", lambda _r: ""),
    ]


def _updates_cells() -> list[Cell]:
    return [
        Cell("title", text=lambda r: r.name, subtitle=_package_subtitle),
        Cell("badge", text=lambda r: r.manager, tone=lambda r: manager_tone(r.manager), width=93),
        Cell("mono", text=lambda r: r.current, width=130),
        Cell("accent", text=lambda r: r.latest, width=122),
        Cell("chevron", width=30),
    ]


class UpdatesFilterProxy(RowFilterProxy):
    """Filters update rows by search text, manager id and version-bump kind."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(
            text_of=lambda r: r.name,
            manager_of=lambda r: r.manager,
            parent=parent,
        )
        self._kind: BumpKind | None = None

    def set_kind(self, kind: BumpKind | None) -> None:
        def _set() -> None:
            self._kind = kind or None

        self._update_filter(_set)

    @override
    def filterAcceptsRow(self, source_row: int, source_parent: Index) -> bool:
        if not super().filterAcceptsRow(source_row, source_parent):
            return False
        if self._kind is None:
            return True
        model = self.sourceModel()
        row = model.data(model.index(source_row, 0, source_parent), ROW_ROLE)
        if not isinstance(row, UpdateChoice):
            return False
        return classify_bump(row.current, row.latest) == self._kind


class UpdatesPage(QWidget):
    check_requested = Signal()  # "Check again": the window refreshes
    upgrade_requested = Signal()  # the window plans + runs upgrades for checked rows

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._compact = theme_manager().compact

        self.updates_model: RowTableModel[UpdateChoice] = RowTableModel(
            updates_columns(), checkable=True, parent=self
        )
        self.updates_proxy = UpdatesFilterProxy(parent=self)
        self.updates_proxy.setSourceModel(self.updates_model)

        # --- primary column (left) ------------------------------------------------------
        header = PageHeader("Available updates", self)
        self.check_button = Button("Check again", "secondary", icon="refresh", parent=self)
        self.check_button.setObjectName("check_again_button")
        self.check_button.clicked.connect(self.check_requested)
        header.add_action(self.check_button)

        self.search_field = SearchField("Search updates…", "updates_search", self)
        self.search_field.install_shortcut(self)
        self.search_field.edit.textChanged.connect(self._on_search_changed)

        self.manager_combo = FilterCombo("filter", parent=self)
        self.manager_combo.setObjectName("updates_manager")
        self.manager_combo.addItem("All managers", None)
        self.manager_combo.currentIndexChanged.connect(self._on_manager_changed)

        self.kind_combo = FilterCombo(parent=self)
        self.kind_combo.setObjectName("updates_kind")
        for text, value in _BUMP_CHOICES:
            self.kind_combo.addItem(text, value)
        self.kind_combo.currentIndexChanged.connect(self._on_kind_changed)

        toolbar = QWidget(self)
        toolbar.setFixedHeight(40)
        toolbar_layout = hbox(
            self.search_field,
            self.manager_combo,
            self.kind_combo,
            spacing=8,
        )
        toolbar_layout.setStretch(0, 1)
        toolbar.setLayout(toolbar_layout)

        self.count_label = label("0 updates available", "meta", parent=self)
        self.selected_label = label("0 selected", "meta", parent=self)
        self.select_all_button = Button("Select all", "link", parent=self)
        self.select_all_button.setObjectName("select_all")
        self.select_all_button.clicked.connect(self.toggle_select_all)

        meta = QWidget(self)
        meta.setLayout(
            hbox(
                self.count_label,
                None,
                self.selected_label,
                self.select_all_button,
                spacing=12,
            )
        )

        self.updates_view = QTableView(self)
        self.updates_view.setObjectName("updates_view")
        self.updates_view.setModel(self.updates_proxy)
        configure_table(
            self.updates_view,
            _updates_cells(),
            row_height=68,
            compact_height=44,
            checkable=True,
        )
        self.updates_view.setSortingEnabled(True)
        self.updates_view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.updates_view.installEventFilter(self)

        primary = QWidget(self)
        primary_layout = vbox(header, toolbar, meta, self.updates_view, spacing=17)
        primary_layout.setStretch(3, 1)
        primary.setLayout(primary_layout)

        # --- inspector column (right, 318px) --------------------------------------------
        self.queue_panel = Panel("Update queue", "up", parent=self)
        self.queue_panel.setFixedWidth(318)

        self.queue_hero = PanelHero("up", self.queue_panel)
        self.queue_panel.add_section(self.queue_hero)

        self.queue_scroll = QScrollArea(self.queue_panel)
        self.queue_scroll.setObjectName("queue_scroll")
        self.queue_scroll.setWidgetResizable(True)
        self.queue_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.queue_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.queue_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._queue_cards_container = QWidget(self.queue_scroll)
        self._queue_cards_layout = QVBoxLayout(self._queue_cards_container)
        self._queue_cards_layout.setContentsMargins(0, 0, 0, 0)
        self._queue_cards_layout.setSpacing(10)
        self.queue_scroll.setWidget(self._queue_cards_container)
        self._queue_cards: list[QFrame] = []

        self._queue_section = self.queue_panel.add_section(self.queue_scroll)

        queue_note = label(
            "Each update runs through the manager that installed the package.",
            "muted",
            wrap=True,
            parent=self.queue_panel,
        )
        self.upgrade_button = Button(
            "Update packages", "primary", icon="up", parent=self.queue_panel
        )
        self.upgrade_button.setObjectName("upgrade_button")
        self.upgrade_button.clicked.connect(self.upgrade_requested)
        self.queue_panel.add_section(queue_note, self.upgrade_button, spacing=14)
        self.queue_panel.finish()

        inspector = QWidget(self)
        inspector.setFixedWidth(318)
        inspector.setLayout(vbox(self.queue_panel, 1, spacing=0))

        # --- page layout ----------------------------------------------------------------
        root = QHBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 24)
        root.setSpacing(22)
        root.addWidget(primary, stretch=1)
        root.addWidget(inspector)

        # --- live wiring ----------------------------------------------------------------
        self.updates_model.dataChanged.connect(self._on_model_changed)
        self.updates_model.modelReset.connect(self._sync_all)
        self.updates_proxy.rowsInserted.connect(self._on_proxy_changed)
        self.updates_proxy.rowsRemoved.connect(self._on_proxy_changed)
        self.updates_proxy.modelReset.connect(self._on_proxy_changed)
        self.updates_proxy.layoutChanged.connect(self._on_proxy_changed)
        theme_manager().changed.connect(self._on_theme_changed)

        self._sync_all()

    # --- public API ---------------------------------------------------------------------

    def load(self, choices: Sequence[UpdateChoice]) -> None:
        """Show `choices` and refill the manager filter, preserving its selection."""
        self.updates_model.set_rows(choices)
        current = self.manager_combo.currentData()
        blocked = self.manager_combo.blockSignals(True)
        try:
            self.manager_combo.clear()
            self.manager_combo.addItem("All managers", None)
            for manager in sorted({c.manager for c in choices}):
                self.manager_combo.addItem(manager, manager)
            index = self.manager_combo.findData(current)
            self.manager_combo.setCurrentIndex(max(index, 0))
        finally:
            self.manager_combo.blockSignals(blocked)
        self.updates_proxy.set_manager(self.manager_combo.currentData())
        self._sync_all()

    def checked_choices(self) -> list[UpdateChoice]:
        """The checked rows, in model order: what "Update N packages" will upgrade."""
        return self.updates_model.checked_rows()

    def toggle_select_all(self) -> None:
        rows = self.updates_model.rows
        all_checked = bool(rows) and len(self.updates_model.checked_rows()) == len(rows)
        self.updates_model.set_all_checked(not all_checked)

    def set_busy(self, busy: bool, reason: str = "") -> None:
        """Disable the update action while another operation runs."""
        self.upgrade_button.setEnabled(not busy)
        self.upgrade_button.setToolTip(reason)

    # --- keyboard toggling --------------------------------------------------------------

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.updates_view
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() == Qt.Key.Key_Space
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
            and self._toggle_current_row()
        ):
            return True
        return super().eventFilter(watched, event)

    def _toggle_current_row(self) -> bool:
        current = self.updates_view.currentIndex()
        if not current.isValid():
            selected = self.updates_view.selectionModel().selectedRows()
            if not selected:
                return False
            current = selected[0]
        index = self.updates_proxy.index(current.row(), 0)
        state = index.data(Qt.ItemDataRole.CheckStateRole)
        checked = state in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
        new_state = Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
        return self.updates_proxy.setData(index, new_state, Qt.ItemDataRole.CheckStateRole)

    # --- filter slots -------------------------------------------------------------------

    def _on_search_changed(self, text: str) -> None:
        self.updates_proxy.set_text(text)
        self._sync_meta()

    def _on_manager_changed(self, _index: int) -> None:
        self.updates_proxy.set_manager(self.manager_combo.currentData())
        self._sync_meta()

    def _on_kind_changed(self, _index: int) -> None:
        self.updates_proxy.set_kind(self.kind_combo.currentData())
        self._sync_meta()

    # --- live state syncing -------------------------------------------------------------

    def _on_model_changed(self, *_args: object) -> None:
        self._sync_meta()
        self._sync_queue()

    def _on_proxy_changed(self, *_args: object) -> None:
        self._sync_meta()
        self._sync_queue()

    def _on_theme_changed(self) -> None:
        if not isValid(self):
            return
        compact = theme_manager().compact
        if compact != self._compact:
            self._compact = compact
            self._sync_queue()

    def _sync_all(self) -> None:
        self._sync_meta()
        self._sync_queue()

    def _is_filtered(self) -> bool:
        return bool(
            self.search_field.edit.text().strip()
            or self.manager_combo.currentData() is not None
            or self.kind_combo.currentData() is not None
        )

    def _sync_meta(self) -> None:
        total = self.updates_model.rowCount()
        visible = self.updates_proxy.rowCount()
        checked_count = len(self.updates_model.checked_rows())
        unit = "update" if total == 1 else "updates"
        if total > 0 and (visible != total or self._is_filtered()):
            self.count_label.setText(f"{visible} of {total} {unit}")
        else:
            self.count_label.setText(f"{total} {unit} available")

        self.selected_label.setText(f"{checked_count} selected")
        all_checked = total > 0 and checked_count == total
        self.select_all_button.setText("Select none" if all_checked else "Select all")
        self.select_all_button.setEnabled(total > 0)

    def _checked_in_table_order(self) -> list[UpdateChoice]:
        """Checked choices in current table (proxy) order, with filtered-out rows last."""
        rows = self.updates_model.rows
        if not rows:
            return []
        checked_indices = {
            i
            for i in range(len(rows))
            if self.updates_model.data(
                self.updates_model.index(i, 0), Qt.ItemDataRole.CheckStateRole
            )
            in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
        }
        if not checked_indices:
            return []

        ordered: list[UpdateChoice] = []
        seen: set[int] = set()
        for proxy_row in range(self.updates_proxy.rowCount()):
            src = self.updates_proxy.mapToSource(self.updates_proxy.index(proxy_row, 0)).row()
            if src in checked_indices:
                ordered.append(rows[src])
                seen.add(src)
        for src in range(len(rows)):
            if src in checked_indices and src not in seen:
                ordered.append(rows[src])
        return ordered

    def _build_queue_card(self, choice: UpdateChoice) -> QFrame:
        compact = theme_manager().compact
        card = frame("subcard", self._queue_cards_container)
        name_lbl = label(choice.name, "kv-value", parent=card)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        name_lbl.setToolTip(choice.name)
        badge = manager_badge(choice.manager, parent=card)

        top = hbox(name_lbl, badge, spacing=8)
        top.setStretch(0, 1)

        cur_lbl = label(choice.current, "mono-muted", parent=card)
        arrow = IconLabel("arrow", "text_muted", 13, parent=card)
        new_lbl = label(choice.latest, "mono-accent", parent=card)
        versions = hbox(cur_lbl, arrow, new_lbl, None, spacing=7)

        margins = (10, 8, 10, 8) if compact else (12, 13, 12, 13)
        spacing = 6 if compact else 10
        layout = QVBoxLayout(card)
        layout.setContentsMargins(*margins)
        layout.setSpacing(spacing)
        layout.addLayout(top)
        layout.addLayout(versions)
        return card

    def _sync_queue(self) -> None:
        ordered = self._checked_in_table_order()
        count = len(ordered)

        if count == 0:
            self.queue_hero.set_text("Nothing selected", "Check updates to add them to the queue.")
            self.upgrade_button.setText("Update packages")
        else:
            managers = len({c.manager for c in ordered})
            mgr_unit = "manager" if managers == 1 else "managers"
            self.queue_hero.set_text(
                f"{count} selected", f"Ready to update across {managers} {mgr_unit}"
            )
            pkg_unit = "package" if count == 1 else "packages"
            self.upgrade_button.setText(f"Update {count} {pkg_unit}")

        clear_layout(self._queue_cards_layout)
        self._queue_cards.clear()

        spacing = 6 if theme_manager().compact else 10
        self._queue_cards_layout.setSpacing(spacing)
        for choice in ordered:
            card = self._build_queue_card(choice)
            self._queue_cards_layout.addWidget(card)
            self._queue_cards.append(card)

        self.queue_panel.set_section_visible(self._queue_section, count > 0)
        if count > 0:
            visible_cards = self._queue_cards[:_MAX_VISIBLE_CARDS]
            for card in visible_cards:
                card.ensurePolished()
            height = sum(c.sizeHint().height() for c in visible_cards) + spacing * (
                len(visible_cards) - 1
            )
            self.queue_scroll.setFixedHeight(height)

    @property
    def queue_cards(self) -> list[QFrame]:
        """The subcards currently shown in the update queue section."""
        return list(self._queue_cards)
