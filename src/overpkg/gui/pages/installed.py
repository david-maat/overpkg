"""Installed packages page: searchable, filterable table plus a package details panel."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal, override

from PySide6.QtCore import QItemSelectionModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import QSizePolicy, QTableView, QWidget

from overpkg.gui.models import ROW_ROLE, Column, Index, RowFilterProxy, RowTableModel
from overpkg.gui.table import Cell, configure_table
from overpkg.gui.theme import manager_tone
from overpkg.gui.widgets import (
    Badge,
    Button,
    Callout,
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
from overpkg.views.plans import UpdateChoice
from overpkg.views.rows import CopyRow, DupeRow, PackageRow

type Status = Literal["ok", "update", "duplicate"]

_STATUS_FILTERS: tuple[tuple[str, Status | None], ...] = (
    ("Any status", None),
    ("Up to date", "ok"),
    ("Update available", "update"),
    ("Duplicate", "duplicate"),
)


@dataclass(frozen=True, slots=True)
class InstalledRow:
    """One installed package with what the window knows about it."""

    package: PackageRow
    latest: str | None = None  # newest version when an update is available
    dupe: DupeRow | None = None  # PATH duplicate this package takes part in
    migratable: bool = False  # a curated migration exists for it

    @property
    def name(self) -> str:
        return self.package.name

    @property
    def manager(self) -> str:
        return self.package.manager

    @property
    def version(self) -> str:
        return self.package.version

    @property
    def status(self) -> Status:
        if self.dupe is not None:
            return "duplicate"
        if self.latest is not None:
            return "update"
        return "ok"

    @property
    def status_text(self) -> str:
        if self.status == "duplicate":
            return "Duplicate"
        if self.status == "update":
            return "Update"
        return "Up to date"

    @property
    def status_tone(self) -> str | None:
        if self.status == "duplicate":
            return "duplicate"
        if self.status == "update":
            return "update"
        return None

    @property
    def scope_label(self) -> str:
        return self.package.scope.capitalize()

    @property
    def install_type(self) -> str:
        return "explicit" if self.package.explicit else "dependency"

    @property
    def subtitle(self) -> str:
        parts = [self.scope_label, self.install_type]
        if self.package.arch:
            parts.append(self.package.arch)
        return " · ".join(parts)

    @property
    def hero_subtitle(self) -> str:
        return f"{self.scope_label} install · {self.install_type}"

    @property
    def dupe_copy(self) -> CopyRow | None:
        if self.dupe is None:
            return None
        for copy in (self.dupe.winner, *self.dupe.shadowed):
            if copy.manager == self.manager and copy.package == self.name:
                return copy
        return None

    @property
    def is_dupe_winner(self) -> bool:
        return (
            self.dupe is not None
            and self.dupe.winner.manager == self.manager
            and self.dupe.winner.package == self.name
        )


def _owns(dupe: DupeRow, pkg: PackageRow) -> bool:
    copies = (dupe.winner, *dupe.shadowed)
    return any(c.manager == pkg.manager and c.package == pkg.name for c in copies)


def build_installed_rows(
    packages: Sequence[PackageRow],
    updates: Sequence[UpdateChoice],
    dupes: Sequence[DupeRow],
    migratable: Collection[tuple[str, str]] = (),
) -> list[InstalledRow]:
    """Join packages with their update, PATH duplicate and migration availability.

    `migratable` holds (manager, package name) pairs that have a curated migration.
    """
    latest = {(u.manager, u.name, u.scope, u.arch): u.latest for u in updates}
    rows: list[InstalledRow] = []
    for pkg in packages:
        dupe = next((d for d in dupes if _owns(d, pkg)), None)
        key = (pkg.manager, pkg.name, pkg.scope, pkg.arch or "")
        rows.append(InstalledRow(pkg, latest.get(key), dupe, (pkg.manager, pkg.name) in migratable))
    return rows


def installed_columns() -> list[Column[InstalledRow]]:
    return [
        Column("Package", lambda r: r.name),
        Column("Manager", lambda r: r.manager),
        Column("Installed", lambda r: r.version),
        Column("Status", lambda r: r.status_text),
        Column("", lambda _r: ""),
    ]


def _installed_cells() -> list[Cell]:
    return [
        Cell("title", text=lambda r: r.name, subtitle=lambda r: r.subtitle),
        Cell("badge", text=lambda r: r.manager, tone=lambda r: manager_tone(r.manager), width=93),
        Cell("mono", text=lambda r: r.version, width=130),
        Cell("status", text=lambda r: r.status_text, tone=lambda r: r.status_tone, width=121),
        Cell("chevron", width=30),
    ]


def _row_key(row: InstalledRow) -> tuple[str, str, str, str]:
    return (row.manager, row.name, row.package.scope, row.package.arch or "")


class InstalledFilterProxy(RowFilterProxy):
    """RowFilterProxy extended with a status filter (`ok` | `update` | `duplicate`)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            text_of=lambda r: r.name,
            manager_of=lambda r: r.manager,
            parent=parent,
        )
        self._status: Status | None = None

    def set_status(self, status: Status | None) -> None:
        def _set() -> None:
            self._status = status or None

        self._update_filter(_set)

    @override
    def filterAcceptsRow(self, source_row: int, source_parent: Index) -> bool:
        if not super().filterAcceptsRow(source_row, source_parent):
            return False
        if not self._status:
            return True
        model = self.sourceModel()
        row = model.data(model.index(source_row, 0, source_parent), ROW_ROLE)
        return isinstance(row, InstalledRow) and row.status == self._status


class InstalledPage(QWidget):
    rescan_requested = Signal()
    compare_requested = Signal(str)  # DupeRow.command
    migrate_requested = Signal(str, str)  # manager, package name

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._selected_row: InstalledRow | None = None
        self._syncing_selection = False
        self._last_sort: tuple[int, Qt.SortOrder] = (0, Qt.SortOrder.AscendingOrder)

        self.packages_model: RowTableModel[InstalledRow] = RowTableModel(
            installed_columns(), parent=self
        )
        self.packages_proxy = InstalledFilterProxy(parent=self)
        self.packages_proxy.setSourceModel(self.packages_model)

        # --- Primary column -------------------------------------------------------------
        header = PageHeader("Installed packages")
        self.rescan_button = Button("Rescan", "secondary", icon="refresh")
        self.rescan_button.setObjectName("rescan_button")
        self.rescan_button.clicked.connect(self.rescan_requested)
        header.add_action(self.rescan_button)

        self._search_field = SearchField("Search packages…", "search")
        self._search_field.install_shortcut(self)
        self.search_edit = self._search_field.edit
        self.search_edit.textChanged.connect(self.packages_proxy.set_text)

        self.manager_combo = FilterCombo("filter")
        self.manager_combo.setObjectName("manager")
        self.manager_combo.addItem("All managers", None)
        self.manager_combo.currentIndexChanged.connect(
            lambda _i: self.packages_proxy.set_manager(self.manager_combo.currentData())
        )

        self.status_combo = FilterCombo()
        self.status_combo.setObjectName("status")
        for text, value in _STATUS_FILTERS:
            self.status_combo.addItem(text, value)
        self.status_combo.currentIndexChanged.connect(
            lambda _i: self.packages_proxy.set_status(self.status_combo.currentData())
        )

        toolbar = hbox(spacing=8)
        toolbar.addWidget(self._search_field, stretch=1)
        toolbar.addWidget(self.manager_combo)
        toolbar.addWidget(self.status_combo)

        self.count_label = label("0 packages", "meta")
        self.count_label.setObjectName("count_label")
        self.sort_label = label("", "meta")
        self.sort_label.setObjectName("sort_label")
        meta = hbox(self.count_label, None, self.sort_label, spacing=8)

        self.packages_view = QTableView(self)
        self.packages_view.setObjectName("packages_view")
        self.packages_view.setModel(self.packages_proxy)
        configure_table(
            self.packages_view,
            _installed_cells(),
            row_height=53,
            compact_height=38,
        )
        self.packages_view.setSortingEnabled(True)
        self.packages_view.sortByColumn(0, Qt.SortOrder.AscendingOrder)

        primary = QWidget(self)
        primary_layout = vbox(spacing=17)
        primary_layout.addWidget(header)
        primary_layout.addLayout(toolbar)
        primary_layout.addLayout(meta)
        primary_layout.addWidget(self.packages_view, stretch=1)
        primary.setLayout(primary_layout)

        # --- Inspector column (318px) ---------------------------------------------------
        self.details_panel = Panel("Package details", "box", closable=True, parent=self)
        self.details_panel.setObjectName("details_panel")
        self.details_panel.setFixedWidth(318)
        self.details_panel.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)
        self.details_panel.close_requested.connect(self._on_close_panel)

        self.hero = PanelHero("box")
        self.manager_tag = Badge()
        self.status_tag = Badge()
        self._tags_row = QWidget()
        self._tags_row.setLayout(hbox(self.manager_tag, self.status_tag, None, spacing=6))
        self._hero_section = self.details_panel.add_section(self.hero, self._tags_row, spacing=14)

        self.kv_installed = KeyValue("Installed version", mono=True)
        self.kv_latest = KeyValue("Latest version", mono=True)
        self.kv_scope = KeyValue("Scope")
        self.kv_install_type = KeyValue("Install type")
        self.kv_arch = KeyValue("Architecture")
        self.kv_executable = KeyValue("Executable", mono=True)
        self._kv_section = self.details_panel.add_section(
            self.kv_installed,
            self.kv_latest,
            self.kv_scope,
            self.kv_install_type,
            self.kv_arch,
            self.kv_executable,
            spacing=12,
        )

        self.dupe_callout = Callout(icon_name="info")
        self.compare_button = Button("Compare installations", "panel", icon="copies")
        self.compare_button.setObjectName("compare_button")
        self.compare_button.clicked.connect(self._on_compare_clicked)

        self.migrate_button = Button("Migrate package", "panel", icon="swap")
        self.migrate_button.setObjectName("migrate_button")
        self.migrate_button.clicked.connect(self._on_migrate_clicked)

        self._actions_section = self.details_panel.add_section(
            self.dupe_callout,
            self.compare_button,
            self.migrate_button,
            spacing=12,
        )
        self.details_panel.finish()

        root = hbox(spacing=22, margins=(28, 28, 28, 24))
        root.addWidget(primary, stretch=1)
        root.addWidget(self.details_panel, alignment=Qt.AlignmentFlag.AlignTop)
        self.setLayout(root)

        # --- Signals --------------------------------------------------------------------
        table_header = self.packages_view.horizontalHeader()
        table_header.sortIndicatorChanged.connect(self._on_sort_changed)
        self.packages_proxy.modelReset.connect(self._on_proxy_changed)
        self.packages_proxy.rowsInserted.connect(self._on_proxy_changed)
        self.packages_proxy.rowsRemoved.connect(self._on_proxy_changed)
        self.packages_proxy.layoutChanged.connect(self._on_proxy_changed)
        self.packages_view.selectionModel().selectionChanged.connect(self._on_selection_changed)

        self._show_row(None)
        self._update_meta()

    # --- data loading -------------------------------------------------------------------

    def load(self, rows: Sequence[InstalledRow]) -> None:
        """Show `rows`; refill the manager filter, keeping its selection when still valid."""
        prev_selected = self._selected_row
        self._syncing_selection = True
        try:
            self.packages_model.set_rows(rows)
            current = self.manager_combo.currentData()
            blocked = self.manager_combo.blockSignals(True)
            try:
                self.manager_combo.clear()
                self.manager_combo.addItem("All managers", None)
                for manager in sorted({r.manager for r in rows}):
                    self.manager_combo.addItem(manager, manager)
                index = self.manager_combo.findData(current)
                self.manager_combo.setCurrentIndex(max(index, 0))
            finally:
                self.manager_combo.blockSignals(blocked)
            self.packages_proxy.set_manager(self.manager_combo.currentData())
            self._selected_row = prev_selected
        finally:
            self._syncing_selection = False
        self._on_proxy_changed()

    # --- sorting & meta line ------------------------------------------------------------

    def _on_sort_changed(self, section: int, order: Qt.SortOrder) -> None:
        header = self.packages_model.headerData(section, Qt.Orientation.Horizontal)
        if not header:
            prev_section, prev_order = self._last_sort
            self.packages_view.sortByColumn(prev_section, prev_order)
            return
        self._last_sort = (section, order)
        self._update_meta()

    def _update_meta(self) -> None:
        visible = self.packages_proxy.rowCount()
        total = self.packages_model.rowCount()
        if visible != total:
            self.count_label.setText(f"{visible} of {total} packages")
        else:
            self.count_label.setText(f"{total} packages")

        table_header = self.packages_view.horizontalHeader()
        section = table_header.sortIndicatorSection()
        order = table_header.sortIndicatorOrder()
        col_name = self.packages_model.headerData(section, Qt.Orientation.Horizontal) or "package"
        arrow = "↑" if order == Qt.SortOrder.AscendingOrder else "↓"
        self.sort_label.setText(f"Sorted by {str(col_name).lower()} {arrow}")

    # --- selection & details panel ------------------------------------------------------

    def _current_selected_row(self) -> InstalledRow | None:
        indexes = self.packages_view.selectionModel().selectedRows()
        if not indexes:
            return None
        row = self.packages_proxy.source_row(indexes[0].row())
        return row if isinstance(row, InstalledRow) else None

    def _on_selection_changed(self) -> None:
        if self._syncing_selection:
            return
        row = self._current_selected_row()
        if row is not None:
            self._selected_row = row
            self._show_row(row)
            self.details_panel.show()
        else:
            self._selected_row = None
            self._show_row(None)

    def _on_proxy_changed(self) -> None:
        self._update_meta()
        if self._syncing_selection:
            return
        if self._selected_row is None:
            return
        target = _row_key(self._selected_row)
        found_row: int | None = None
        found_item: InstalledRow | None = None
        for r in range(self.packages_proxy.rowCount()):
            item = self.packages_proxy.source_row(r)
            if isinstance(item, InstalledRow) and _row_key(item) == target:
                found_row = r
                found_item = item
                break
        self._syncing_selection = True
        try:
            sel = self.packages_view.selectionModel()
            if found_row is not None and found_item is not None:
                self._selected_row = found_item
                idx = self.packages_proxy.index(found_row, 0)
                sel.select(
                    idx,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
                sel.setCurrentIndex(idx, QItemSelectionModel.SelectionFlag.NoUpdate)
                self._show_row(found_item)
            else:
                self._selected_row = None
                sel.clearSelection()
                sel.setCurrentIndex(QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)
                self._show_row(None)
        finally:
            self._syncing_selection = False

    def _show_row(self, row: InstalledRow | None) -> None:
        if row is None:
            self.hero.set_text("No package selected", "Select a package to see its details.")
            self._tags_row.hide()
            self.details_panel.set_section_visible(self._kv_section, False)
            self.details_panel.set_section_visible(self._actions_section, False)
            return

        self.hero.set_text(row.name, row.hero_subtitle)
        self.manager_tag.set_badge(row.manager, manager_tone(row.manager))
        if row.status_tone is not None:
            self.status_tag.set_badge(row.status_text, row.status_tone)
            self.status_tag.show()
        else:
            self.status_tag.hide()
        self._tags_row.show()

        self.kv_installed.set_value(row.version)
        self.kv_latest.setVisible(row.latest is not None)
        if row.latest is not None:
            self.kv_latest.set_value(row.latest)
        self.kv_scope.set_value(row.scope_label)
        self.kv_install_type.set_value("Explicit" if row.package.explicit else "Dependency")
        self.kv_arch.setVisible(bool(row.package.arch))
        if row.package.arch:
            self.kv_arch.set_value(row.package.arch)
        copy = row.dupe_copy
        self.kv_executable.setVisible(copy is not None)
        if copy is not None:
            self.kv_executable.set_value(copy.path)
        self.details_panel.set_section_visible(self._kv_section, True)

        if row.dupe is not None:
            if row.is_dupe_winner:
                others = ", ".join(dict.fromkeys(c.manager or "unowned" for c in row.dupe.shadowed))
                self.dupe_callout.set_text(
                    "First on PATH",
                    f"Your shell runs this copy of {row.dupe.command}. "
                    f"Other copies are shadowed: {others}.",
                )
            else:
                winner_mgr = row.dupe.winner.manager or "unowned"
                self.dupe_callout.set_text(
                    f"Also installed via {winner_mgr}",
                    f"Your shell resolves {row.dupe.command} to the {winner_mgr} copy first.",
                )
            self.dupe_callout.show()
            self.compare_button.show()
        else:
            self.dupe_callout.hide()
            self.compare_button.hide()

        self.migrate_button.setEnabled(row.migratable)
        self.migrate_button.setToolTip(
            "" if row.migratable else "No curated migration for this package"
        )
        self.details_panel.set_section_visible(self._actions_section, True)

    def _on_close_panel(self) -> None:
        self._syncing_selection = True
        try:
            self._selected_row = None
            sel = self.packages_view.selectionModel()
            sel.clearSelection()
            sel.setCurrentIndex(QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)
            self._show_row(None)
        finally:
            self._syncing_selection = False
        self.details_panel.hide()

    def _on_compare_clicked(self) -> None:
        if self._selected_row is not None and self._selected_row.dupe is not None:
            self.compare_requested.emit(self._selected_row.dupe.command)

    def _on_migrate_clicked(self) -> None:
        if self._selected_row is not None and self._selected_row.migratable:
            self.migrate_requested.emit(self._selected_row.manager, self._selected_row.name)
