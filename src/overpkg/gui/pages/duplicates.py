"""Duplicate packages page: one card per shadowed command plus a compare panel."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import override

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QWidget,
)
from shiboken6 import isValid

from overpkg.gui.theme import mono_font, palette, theme_manager
from overpkg.gui.widgets import (
    Badge,
    Button,
    Callout,
    ClickableFrame,
    FilterCombo,
    IconLabel,
    PageHeader,
    Panel,
    PanelHero,
    SearchField,
    clear_layout,
    divider,
    frame,
    hbox,
    label,
    manager_badge,
    set_prop,
    vbox,
)
from overpkg.views.rows import CopyRow, DupeRow


def _copies(dupe: DupeRow) -> tuple[CopyRow, ...]:
    """Every copy of `dupe`, winner first."""
    return (dupe.winner, *dupe.shadowed)


def _group_subtitle(dupe: DupeRow) -> str:
    """Distinct owning package names joined by ', ', or 'Unowned files'."""
    names = list(dict.fromkeys(c.package for c in _copies(dupe) if c.package))
    return ", ".join(names) if names else "Unowned files"


def _version_summary(dupe: DupeRow) -> str:
    copies = _copies(dupe)
    versions = [c.version for c in copies]
    if all(versions) and len(set(versions)) == 1:
        return f"Same version installed {len(copies)} times"
    return f"{len(copies)} copies, different versions"


def _path_tooltip(copy: CopyRow) -> str:
    if copy.target and copy.target != copy.path:
        return f"{copy.path}\n→ {copy.target}"
    return copy.path


def _matches_filter(dupe: DupeRow, needle: str, manager: str | None) -> bool:
    copies = _copies(dupe)
    if manager is not None and not any(c.manager == manager for c in copies):
        return False
    if not needle:
        return True
    if needle in dupe.command.lower():
        return True
    return any(
        (c.package is not None and needle in c.package.lower()) or needle in c.path.lower()
        for c in copies
    )


def _migratable_target(
    dupe: DupeRow, migratable: frozenset[tuple[str, str]]
) -> tuple[str, str] | None:
    """First copy covered by a curated migration, preferring a shadowed copy."""
    for copy in (*dupe.shadowed, dupe.winner):
        if copy.manager and copy.package and (copy.manager, copy.package) in migratable:
            return (copy.manager, copy.package)
    return None


def _meta_text(groups: int, installations: int) -> str:
    g = "group" if groups == 1 else "groups"
    i = "installation" if installations == 1 else "installations"
    return f"{groups} {g} · {installations} {i}"


class _ElidedLabel(QLabel):
    """Single-line mono label that paints elided text while preserving `.text()`."""

    def __init__(
        self,
        text: str,
        role: str = "mono-muted",
        *,
        color_attr: str = "text_muted",
        elide: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.setProperty("role", role)
        self._color_attr = color_attr
        self._elide = elide
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        theme_manager().changed.connect(self.update)

    @override
    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        font = mono_font(11)
        painter.setFont(font)
        painter.setPen(QColor(getattr(palette(), self._color_attr)))
        rect = self.contentsRect()
        metrics = QFontMetrics(font)
        elided = metrics.elidedText(self.text(), self._elide, max(rect.width(), 0))
        painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        painter.end()


class _GroupCard(ClickableFrame):
    """One shadowed command group card: heading row plus one row per copy (winner first)."""

    HEADING_HEIGHT = 56
    HEADING_COMPACT = 44
    ROW_HEIGHT = 59
    ROW_COMPACT = 42

    def __init__(self, dupe: DupeRow, *, compact: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dupe = dupe
        self.setProperty("role", "group")
        self.setProperty("selected", False)

        copies = _copies(dupe)
        layout = vbox(spacing=0)

        self.icon = IconLabel("copies", "text_muted", 17)
        title_lbl = label(dupe.command, "row-title")
        subtitle_lbl = label(_group_subtitle(dupe), "row-subtitle")
        title_box = QWidget()
        title_box.setLayout(vbox(title_lbl, subtitle_lbl, spacing=2))
        title_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.count_badge = Badge(f"{len(copies)} installs", "count")
        self.chevron = IconLabel("chev", "text_muted", 15)

        self.heading = QWidget()
        heading_layout = hbox(
            self.icon, title_box, self.count_badge, self.chevron, spacing=8, margins=(17, 0, 17, 0)
        )
        heading_layout.setAlignment(title_box, Qt.AlignmentFlag.AlignVCenter)
        self.heading.setLayout(heading_layout)
        layout.addWidget(self.heading)

        self.copy_rows: list[QWidget] = []
        for index, copy in enumerate(copies):
            layout.addWidget(divider("row-divider"))
            row = self._build_copy_row(copy, is_winner=(index == 0))
            self.copy_rows.append(row)
            layout.addWidget(row)

        self.setLayout(layout)
        self.apply_density(compact)

    def _build_copy_row(self, copy: CopyRow, *, is_winner: bool) -> QWidget:
        row = QWidget()
        mgr_slot = QWidget()
        mgr_slot.setFixedWidth(93)
        mgr_slot.setLayout(hbox(manager_badge(copy.manager), None, spacing=0))

        version_text = copy.version or "—"
        ver_lbl = _ElidedLabel(
            version_text, "mono", color_attr="text_body", elide=Qt.TextElideMode.ElideRight
        )
        ver_lbl.setFixedWidth(79)
        if copy.version:
            ver_lbl.setToolTip(copy.version)

        path_lbl = _ElidedLabel(
            copy.path, "mono-muted", color_attr="text_muted", elide=Qt.TextElideMode.ElideMiddle
        )
        path_lbl.setToolTip(_path_tooltip(copy))

        row_layout = hbox(mgr_slot, ver_lbl, path_lbl, spacing=10, margins=(17, 0, 17, 0))
        row_layout.setStretchFactor(path_lbl, 1)
        if is_winner:
            row_layout.addWidget(Badge("First on PATH", "success"))
        row.setLayout(row_layout)
        return row

    def set_selected(self, selected: bool) -> None:
        set_prop(self, "selected", selected)
        self.icon.set_icon("copies", "accent" if selected else "text_muted")
        self.chevron.set_icon("chev", "text_body" if selected else "text_muted")

    def apply_density(self, compact: bool) -> None:
        self.heading.setFixedHeight(self.HEADING_COMPACT if compact else self.HEADING_HEIGHT)
        row_h = self.ROW_COMPACT if compact else self.ROW_HEIGHT
        for row in self.copy_rows:
            row.setFixedHeight(row_h)


def _copy_subcard(copy: CopyRow, *, is_winner: bool) -> QFrame:
    """One copy subcard inside the Compare installations inspector panel."""
    card = frame("subcard")
    status = Badge("Active", "active") if is_winner else Badge("Shadowed", "neutral")
    top = QWidget()
    top.setLayout(
        hbox(manager_badge(copy.manager), label(copy.version or "—", "mono"), None, status)
    )
    path_lbl = label(copy.path, "mono-muted", wrap=True)
    path_lbl.setStyleSheet("font-size: 10px;")
    path_lbl.setToolTip(_path_tooltip(copy))
    card.setLayout(vbox(top, path_lbl, spacing=9, margins=(12, 13, 12, 13)))
    return card


class DuplicatesPage(QWidget):
    rescan_requested = Signal()
    migrate_requested = Signal(str, str)  # manager, package name of the copy to move

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dupes: list[DupeRow] = []
        self.migratable: frozenset[tuple[str, str]] = frozenset()
        self._selected: str | None = None
        self._closed_by_user = False
        self._migrate_target: tuple[str, str] | None = None
        self._cards: list[_GroupCard] = []
        self._card_by_command: dict[str, _GroupCard] = {}

        # --- Primary column ---
        header = PageHeader("Duplicate packages")
        self.rescan_button = Button("Rescan", "secondary", icon="refresh")
        self.rescan_button.setObjectName("dupes_rescan")
        self.rescan_button.clicked.connect(self.rescan_requested)
        header.add_action(self.rescan_button)

        self.search_field = SearchField("Search duplicate commands…", "dupes_search")
        self.search_field.install_shortcut(self)
        self.search_field.edit.textChanged.connect(self._on_filter_changed)

        self.manager_combo = FilterCombo("filter")
        self.manager_combo.setObjectName("dupes_manager")
        self.manager_combo.addItem("All managers", None)
        self.manager_combo.currentIndexChanged.connect(self._on_filter_changed)

        toolbar = QWidget()
        toolbar.setLayout(hbox(self.search_field, self.manager_combo, spacing=10))

        self.meta_counts = label(_meta_text(0, 0), "meta")
        self.meta_grouping = label("Grouped by command", "meta")
        meta = QWidget()
        meta.setLayout(hbox(self.meta_counts, None, self.meta_grouping, spacing=8))

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_host = QWidget()
        self._list_layout = vbox(spacing=16)
        self._list_host.setLayout(self._list_layout)
        self.scroll_area.setWidget(self._list_host)

        primary = QWidget()
        primary_layout = vbox(header, toolbar, meta, self.scroll_area, spacing=17)
        primary_layout.setStretchFactor(self.scroll_area, 1)
        primary.setLayout(primary_layout)

        # --- Inspector column ---
        self.panel = Panel("Compare installations", "copies", closable=True)
        self.panel.setFixedWidth(318)
        self.panel.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)
        self.panel.close_requested.connect(self._on_close_panel)

        self.hero = PanelHero("copies")
        self.panel.add_section(self.hero)

        self._copies_host = QWidget()
        self._copies_layout = vbox(spacing=10)
        self._copies_host.setLayout(self._copies_layout)
        self.panel.add_section(
            label("INSTALLED COPIES", "section-label"), self._copies_host, spacing=12
        )

        self.callout = Callout(icon_name="info")
        self.migrate_button = Button("Review migration", "primary", icon="swap")
        self.migrate_button.setObjectName("dupes_migrate")
        self.migrate_button.clicked.connect(self._on_migrate_clicked)
        self.leave_note = label("", "muted", wrap=True)
        self.panel.add_section(self.callout, self.migrate_button, self.leave_note, spacing=14)
        self.panel.finish()
        self.panel.hide()

        root = hbox(spacing=22, margins=(28, 28, 28, 24))
        root.addWidget(primary, stretch=1)
        root.addWidget(self.panel, alignment=Qt.AlignmentFlag.AlignTop)
        self.setLayout(root)

        theme_manager().changed.connect(self._apply_density)
        self._rebuild(auto_select=True)

    @property
    def selected_command(self) -> str | None:
        return self._selected

    def load(self, dupes: Sequence[DupeRow], migratable: Collection[tuple[str, str]] = ()) -> None:
        """Show `dupes`; refill the manager filter and preserve selection when still present."""
        self.dupes = list(dupes)
        self.migratable = frozenset(migratable)
        self._closed_by_user = False

        current_manager = self.manager_combo.currentData()
        managers = sorted({c.manager for d in self.dupes for c in _copies(d) if c.manager})
        blocked = self.manager_combo.blockSignals(True)
        try:
            self.manager_combo.clear()
            self.manager_combo.addItem("All managers", None)
            for manager in managers:
                self.manager_combo.addItem(manager, manager)
            index = self.manager_combo.findData(current_manager)
            self.manager_combo.setCurrentIndex(max(index, 0))
        finally:
            self.manager_combo.blockSignals(blocked)

        self._rebuild(auto_select=True)

    def select(self, command: str) -> None:
        """Show `command`'s group in the compare panel (used by Installed → Compare)."""
        if not any(d.command == command for d in self.dupes):
            return
        self._closed_by_user = False
        if command not in self._card_by_command:
            self._reset_filters()
            self._rebuild(auto_select=False)
        self._select_visible(command)
        card = self._card_by_command.get(command)
        if card is not None:
            self.scroll_area.ensureWidgetVisible(card)

    # --- internal -----------------------------------------------------------------------

    def _reset_filters(self) -> None:
        search_blocked = self.search_field.edit.blockSignals(True)
        combo_blocked = self.manager_combo.blockSignals(True)
        try:
            self.search_field.edit.clear()
            self.manager_combo.setCurrentIndex(0)
        finally:
            self.search_field.edit.blockSignals(search_blocked)
            self.manager_combo.blockSignals(combo_blocked)

    def _on_filter_changed(self, *_args: object) -> None:
        self._rebuild(auto_select=not self._closed_by_user)

    def _rebuild(self, *, auto_select: bool) -> None:
        needle = self.search_field.edit.text().strip().lower()
        manager = self.manager_combo.currentData()
        visible = [d for d in self.dupes if _matches_filter(d, needle, manager)]

        total_copies = sum(len(_copies(d)) for d in visible)
        self.meta_counts.setText(_meta_text(len(visible), total_copies))

        clear_layout(self._list_layout)
        self._cards.clear()
        self._card_by_command.clear()

        compact = theme_manager().compact
        if not visible:
            empty = frame("card")
            message = (
                "No command is shadowed on your PATH."
                if not self.dupes
                else "No duplicate commands match the current filter."
            )
            empty.setLayout(hbox(label(message, "muted", wrap=True), margins=(20, 22, 20, 22)))
            self._list_layout.addWidget(empty)
            self._list_layout.addStretch(1)
            self._selected = None
            self._migrate_target = None
            self.panel.hide()
            return

        for dupe in visible:
            card = _GroupCard(dupe, compact=compact)
            card.clicked.connect(lambda cmd=dupe.command: self._on_card_clicked(cmd))
            self._cards.append(card)
            self._card_by_command[dupe.command] = card
            self._list_layout.addWidget(card)
        self._list_layout.addStretch(1)

        if self._selected in self._card_by_command:
            self._select_visible(self._selected)
        elif auto_select:
            self._select_visible(visible[0].command)
        else:
            self._selected = None
            self._migrate_target = None
            self.panel.hide()

    def _on_card_clicked(self, command: str) -> None:
        self._closed_by_user = False
        self._select_visible(command)

    def _select_visible(self, command: str) -> None:
        card = self._card_by_command.get(command)
        if card is None:
            return
        self._selected = command
        for cmd, other in self._card_by_command.items():
            other.set_selected(cmd == command)
        self._populate_panel(card.dupe)
        self.panel.show()

    def _populate_panel(self, dupe: DupeRow) -> None:
        copies = _copies(dupe)
        self.hero.set_text(dupe.command, _version_summary(dupe))

        clear_layout(self._copies_layout)
        for index, copy in enumerate(copies):
            self._copies_layout.addWidget(_copy_subcard(copy, is_winner=(index == 0)))

        winner_owner = dupe.winner.manager or "An unowned file"
        self.callout.set_text(
            f"{winner_owner} is first on PATH",
            f"Running {dupe.command} in your shell uses {dupe.winner.path}. "
            "The other copies stay installed but your shell does not run them.",
        )

        target = _migratable_target(dupe, self.migratable)
        self._migrate_target = target
        if target is not None:
            self.migrate_button.setEnabled(True)
            self.migrate_button.setToolTip("")
        else:
            self.migrate_button.setEnabled(False)
            self.migrate_button.setToolTip(f"No curated migration covers {dupe.command}")

        which = "all copies" if len(copies) > 2 else "both copies"
        self.leave_note.setText(f"You can leave {which} installed.")

    def _on_close_panel(self) -> None:
        self._closed_by_user = True
        self._selected = None
        self._migrate_target = None
        for card in self._cards:
            card.set_selected(False)
        self.panel.hide()

    def _on_migrate_clicked(self) -> None:
        if self._migrate_target is not None:
            manager, package = self._migrate_target
            self.migrate_requested.emit(manager, package)

    def _apply_density(self) -> None:
        if not isValid(self):
            return
        compact = theme_manager().compact
        for card in self._cards:
            if isValid(card):
                card.apply_density(compact)
