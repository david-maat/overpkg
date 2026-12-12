"""Migrate page: move a curated tool between managers, and undo past migrations.

Every service call runs off the Qt main thread via `AsyncRunner` (including the synchronous
`journal()` read). Root steps are handled by the service's pkexec helper, so this page needs
no separate root gate.
"""

from __future__ import annotations

from collections.abc import Callable, Collection

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from overpkg.core.events import Event
from overpkg.core.models import Inventory, JournalEntry, MigrationPlan, MigrationResult
from overpkg.gui.dialogs import ask_review
from overpkg.gui.models import ROW_ROLE, RowTableModel, journal_columns
from overpkg.gui.table import Cell, configure_table
from overpkg.gui.theme import manager_tone, mono_font, palette, theme_manager
from overpkg.gui.widgets import (
    Badge,
    Button,
    Callout,
    CheckItem,
    ColorRef,
    FilterCombo,
    IconLabel,
    KeyValue,
    NoteBar,
    PageHeader,
    Panel,
    PanelHero,
    divider,
    frame,
    hbox,
    label,
    manager_badge,
    set_prop,
    vbox,
)
from overpkg.gui.worker import AsyncRunner
from overpkg.views.migration import (
    JournalRow,
    MigrateCandidate,
    MigrationPlanRow,
    migration_candidates,
    migration_result_summary,
    undo_review_text,
)
from overpkg.views.plans import OperationGuard, PlanRow, describe_error, event_line
from overpkg.views.service import ServiceAPI

type ConfirmFn = Callable[[QWidget | None, str, str, bool], bool]

_STEPS = (
    ("01", "Select package"),
    ("02", "Choose manager"),
    ("03", "Review & apply"),
)

_CHECK_ICONS: dict[str, tuple[str, ColorRef]] = {
    "ok": ("check", lambda p: p.tone("success")[1]),
    "pending": ("clock", "callout_icon"),
    "fail": ("close", lambda p: p.tone("error")[1]),
}

_JOURNAL_ROW_HEIGHT = 44
_JOURNAL_COMPACT_HEIGHT = 34
_JOURNAL_HEADER_HEIGHT = 40
_JOURNAL_MAX_VISIBLE_ROWS = 6


def _plan_problem(plan: PlanRow) -> str:
    """First human-readable problem on a failing plan."""
    for sim in plan.simulations:
        if not sim.ok and sim.summary:
            return sim.summary
    if plan.warnings:
        return plan.warnings[0]
    return "Plan check failed"


def _journal_state_tone(row: JournalRow) -> str:
    if row.state == "done":
        return "success"
    if row.state == "failed":
        return "error"
    if row.state == "running":
        return "update"
    return "neutral"


def _journal_cells() -> list[Cell]:
    return [
        Cell("mono", lambda r: f"#{r.id}", width=44),
        Cell("mono", lambda r: r.created[:10] if len(r.created) >= 10 else r.created, width=88),
        Cell("title", lambda r: r.tool, width=74),
        Cell("text", lambda r: r.source, width=112),
        Cell("text", lambda r: r.target, width=92),
        Cell("status", lambda r: r.state, tone=_journal_state_tone, width=98),
        Cell("text", lambda r: r.error),
    ]


def _set_check_state(item: CheckItem, state: str) -> None:
    name, color = _CHECK_ICONS.get(state, _CHECK_ICONS["ok"])
    item.icon.set_icon(name, color)


class _PlanStepRow(QWidget):
    """One numbered row in the Execution plan card."""

    def __init__(self, number: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.badge = Badge(number, "step")
        self.title_label = label("", "row-title")
        self.detail_label = label("", "row-subtitle")
        self.root_badge = Badge("Requires root", "update")
        self.root_badge.hide()

        text_box = QWidget()
        text_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        text_box.setLayout(vbox(None, self.title_label, self.detail_label, None, spacing=3))

        row = hbox(self.badge, text_box, self.root_badge, spacing=11, margins=(16, 0, 16, 0))
        row.setAlignment(self.badge, Qt.AlignmentFlag.AlignVCenter)
        row.setAlignment(self.root_badge, Qt.AlignmentFlag.AlignVCenter)
        self.setLayout(row)
        self.set_compact(theme_manager().compact)

    def set_content(self, title: str, detail: str, *, needs_root: bool = False) -> None:
        self.title_label.setText(title)
        self.detail_label.setText(detail)
        self.detail_label.setToolTip(detail if len(detail) > 64 else "")
        self.root_badge.setVisible(needs_root)

    def set_compact(self, compact: bool) -> None:
        self.setFixedHeight(52 if compact else 64)


class MigrateTab(QWidget):
    """Curated tool migration workflow, live event log, and rollback journal."""

    status_message = Signal(str)  # one-line status for the window's status bar
    changed = Signal()  # emitted after a migration or rollback finishes (success or error)

    def __init__(
        self,
        service: ServiceAPI,
        runner: AsyncRunner,
        parent: QWidget | None = None,
        *,
        guard: OperationGuard | None = None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.runner = runner
        self.guard = guard if guard is not None else OperationGuard()
        self.confirm: ConfirmFn = ask_review
        self.last_result: MigrationResult | None = None
        self._busy = False
        self._journal: dict[int, JournalEntry] = {}
        self._plan: MigrationPlan | None = None
        self._plan_row: MigrationPlanRow | None = None
        self._active_step = 1

        self.tool_combo = FilterCombo(variant="select")
        self.tool_combo.setObjectName("tool_combo")
        self.tool_combo.setMinimumWidth(200)

        self.target_combo = FilterCombo(variant="select")
        self.target_combo.setObjectName("target_combo")
        self.target_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self.plan_button = Button("Review migration", "primary", icon="arrow", trailing=True)
        self.plan_button.setObjectName("plan_button")
        self.plan_button.setMinimumWidth(164)

        self.apply_button = Button("Apply migration", "primary", icon="arrow", trailing=True)
        self.apply_button.setObjectName("apply_button")
        self.apply_button.setMinimumWidth(164)

        self.back_button = Button("Back", "secondary", icon="back")
        self.back_button.setObjectName("back_button")
        self.back_button.setMinimumWidth(88)

        self.migrate_log = QPlainTextEdit()
        self.migrate_log.setObjectName("migrate_log")
        self.migrate_log.setReadOnly(True)
        self.migrate_log.setFont(mono_font(11))
        self.migrate_log.setMinimumHeight(120)
        self.migrate_log.setMaximumHeight(200)

        self.journal_model: RowTableModel[JournalRow] = RowTableModel(
            journal_columns(), parent=self
        )
        self.journal_view = QTableView()
        self.journal_view.setObjectName("journal_view")
        self.journal_view.setModel(self.journal_model)
        configure_table(
            self.journal_view,
            _journal_cells(),
            row_height=_JOURNAL_ROW_HEIGHT,
            compact_height=_JOURNAL_COMPACT_HEIGHT,
        )

        self.undo_button = Button("Undo selected", "secondary", icon="back")
        self.undo_button.setObjectName("undo_button")

        self._step_badges: list[Badge] = []
        self._step_labels: list[QLabel] = []

        self._build_layout()
        self._connect_signals()
        self._sync_view()

    @property
    def in_review(self) -> bool:
        return self._plan is not None and self._plan_row is not None

    @property
    def current_step(self) -> int:
        return self._active_step

    # --- layout -------------------------------------------------------------------------

    def _build_layout(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 24)
        root.setSpacing(22)

        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        primary = QWidget()
        primary_layout = QVBoxLayout(primary)
        primary_layout.setContentsMargins(0, 0, 6, 0)
        primary_layout.setSpacing(20)

        primary_layout.addWidget(PageHeader("Migrate a package"))
        primary_layout.addWidget(self._build_stepper())
        primary_layout.addWidget(self._build_destination_card())
        primary_layout.addWidget(self._build_plan_card())

        self._note_bar = NoteBar("")
        self._note_bar.hide()
        primary_layout.addWidget(self._note_bar)

        actions = QWidget()
        actions.setLayout(
            hbox(self.back_button, None, self.plan_button, self.apply_button, spacing=12)
        )
        primary_layout.addWidget(actions)

        primary_layout.addWidget(self._build_activity_card())
        primary_layout.addWidget(self._build_history_card())
        primary_layout.addStretch(1)

        scroll.setWidget(primary)
        root.addWidget(scroll, stretch=1)

        self.panel = self._build_inspector()
        root.addWidget(self.panel, alignment=Qt.AlignmentFlag.AlignTop)

    def _build_stepper(self) -> QFrame:
        card = frame("card")
        card.setFixedHeight(52)
        row = hbox(spacing=19, margins=(16, 0, 16, 0))
        for idx, (num, title) in enumerate(_STEPS):
            if idx > 0:
                row.addWidget(IconLabel("chev", "text_faint", 13))
            badge = Badge(num, "step")
            badge.setObjectName(f"step_badge_{idx + 1}")
            lbl = label(title, "body")
            lbl.setObjectName(f"step_label_{idx + 1}")
            self._step_badges.append(badge)
            self._step_labels.append(lbl)
            item = QWidget()
            item.setLayout(hbox(badge, lbl, spacing=10))
            row.addWidget(item)
        row.addStretch(1)
        card.setLayout(row)
        return card

    def _build_destination_card(self) -> QFrame:
        card = frame("card")
        layout = vbox(spacing=18, margins=(20, 18, 20, 18))

        picker_label = label("Package", "muted")
        top = hbox(
            label("Package & destination", "card-title"),
            None,
            picker_label,
            self.tool_combo,
            spacing=10,
        )
        layout.addLayout(top)

        # Current manager box
        current_box = frame("subcard")
        self._source_badge = manager_badge(None)
        self._source_detail = label("", "mono")
        self._source_check = IconLabel("check", "text_muted", 14)
        source_row = QWidget()
        source_row.setMinimumHeight(40)
        source_row.setLayout(
            hbox(self._source_badge, self._source_detail, None, self._source_check, spacing=10)
        )
        self._source_caption = label("", "muted")
        current_box.setLayout(
            vbox(
                label("Current manager", "muted"),
                source_row,
                self._source_caption,
                spacing=10,
                margins=(18, 15, 18, 15),
            )
        )

        # Target manager box
        target_box = frame("subcard")
        self._target_badge = manager_badge(None)
        target_row = QWidget()
        target_row.setMinimumHeight(40)
        target_row.setLayout(hbox(self._target_badge, self.target_combo, spacing=10))
        self._target_status = label("", "muted", wrap=True)
        target_box.setLayout(
            vbox(
                label("Target manager", "muted"),
                target_row,
                self._target_status,
                spacing=10,
                margins=(18, 15, 18, 15),
            )
        )

        boxes = QHBoxLayout()
        boxes.setSpacing(14)
        boxes.addWidget(current_box, stretch=1)
        boxes.addWidget(
            IconLabel("arrow", "text_muted", 17), alignment=Qt.AlignmentFlag.AlignCenter
        )
        boxes.addWidget(target_box, stretch=1)
        layout.addLayout(boxes)

        card.setLayout(layout)
        return card

    def _build_plan_card(self) -> QFrame:
        self._plan_card = frame("card")
        layout = vbox(spacing=0)

        self._plan_heading = QWidget()
        self._plan_heading.setFixedHeight(40 if theme_manager().compact else 46)
        heading_title = label("Execution plan", "card-title")
        heading_title.setStyleSheet("font-size: 13px;")
        self._plan_heading.setLayout(hbox(heading_title, None, margins=(16, 0, 16, 0)))
        layout.addWidget(self._plan_heading)

        self._plan_steps = [
            _PlanStepRow("01"),
            _PlanStepRow("02"),
            _PlanStepRow("03"),
        ]
        for step_row in self._plan_steps:
            layout.addWidget(divider("row-divider"))
            layout.addWidget(step_row)

        self._plan_card.setLayout(layout)
        self._plan_card.hide()
        return self._plan_card

    def _build_activity_card(self) -> QFrame:
        self._activity_card = frame("card")
        self._activity_card.setLayout(
            vbox(
                label("Activity", "card-title"),
                self.migrate_log,
                spacing=12,
                margins=(20, 18, 20, 18),
            )
        )
        self._activity_card.hide()
        return self._activity_card

    def _build_history_card(self) -> QFrame:
        card = frame("card")
        self._journal_empty = label("No migrations yet.", "muted")
        self._journal_empty.setObjectName("journal_empty")

        footer = QWidget()
        footer.setLayout(hbox(None, self.undo_button))

        card.setLayout(
            vbox(
                label("Migration history", "card-title"),
                self._journal_empty,
                self.journal_view,
                footer,
                spacing=14,
                margins=(20, 18, 20, 18),
            )
        )
        return card

    def _build_inspector(self) -> Panel:
        panel = Panel("Migration summary", "swap")
        panel.setFixedWidth(318)

        # Section 1: Hero + manager arrow flow
        self._hero = PanelHero("swap")
        self._panel_from_badge = manager_badge(None)
        self._panel_to_badge = manager_badge(None)
        self._panel_flow = QWidget()
        self._panel_flow.setLayout(
            hbox(
                self._panel_from_badge,
                IconLabel("arrow", "text_muted", 13),
                self._panel_to_badge,
                None,
                spacing=8,
            )
        )
        panel.add_section(self._hero, self._panel_flow, spacing=14)

        # Section 2: Review stats (review only)
        self._kv_install_steps = KeyValue("Install steps", "", mono=True)
        self._kv_remove_steps = KeyValue("Remove steps", "", mono=True)
        self._kv_current_version = KeyValue("Current version", "", mono=True)
        self._kv_needs_root = KeyValue("Needs root", "")
        self._stats_section = panel.add_section(
            self._kv_install_steps,
            self._kv_remove_steps,
            self._kv_current_version,
            self._kv_needs_root,
            spacing=12,
        )

        # Section 3: Before removal checklist + root callout (review only)
        self._check_install = CheckItem("Install plan is valid", "ok")
        self._check_remove = CheckItem("Removal plan is valid", "ok")
        self._check_smoke = CheckItem("Smoke test runs before removal", "pending")
        checklist = QWidget()
        checklist.setLayout(
            vbox(
                label("BEFORE REMOVAL", "section-label"),
                self._check_install,
                self._check_remove,
                self._check_smoke,
                spacing=9,
            )
        )
        self._root_callout = Callout(
            "System approval required",
            "You may be asked to authorize this through polkit. Nothing is removed if you cancel.",
            "shield",
        )
        self._checks_section = panel.add_section(checklist, self._root_callout, spacing=14)

        panel.finish()
        return panel

    # --- signals ------------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self.tool_combo.currentIndexChanged.connect(self._on_tool_changed)
        self.target_combo.currentIndexChanged.connect(self._on_target_changed)
        self.plan_button.clicked.connect(self.plan)
        self.apply_button.clicked.connect(self.apply)
        self.back_button.clicked.connect(self.back)
        self.undo_button.clicked.connect(self.undo)
        sel = self.journal_view.selectionModel()
        if sel is not None:
            sel.selectionChanged.connect(self._update_buttons)
        self.guard.subscribe(self._on_guard_changed)
        theme_manager().changed.connect(self._on_theme_changed)

    def _on_guard_changed(self) -> None:
        if isValid(self):
            self._update_buttons()

    def _on_theme_changed(self) -> None:
        if not isValid(self):
            return
        compact = theme_manager().compact
        self._plan_heading.setFixedHeight(40 if compact else 46)
        for row in self._plan_steps:
            row.set_compact(compact)
        self._sync_stepper()
        self._sync_journal_view()

    # --- public API ---------------------------------------------------------------------

    def load(self, inventory: Inventory, available: Collection[str]) -> None:
        """Refill the tool picker from a fresh inventory and reload the journal."""
        candidates = migration_candidates(inventory.packages, available=available)
        self._fill_candidates(candidates)
        self.reload_journal()

    def select_package(self, manager: str, name: str) -> bool:
        """Pick the candidate installed as `name` by `manager`. False if there is none."""
        for i in range(self.tool_combo.count()):
            data = self.tool_combo.itemData(i)
            if isinstance(data, MigrateCandidate) and (data.manager, data.name) == (manager, name):
                if self.tool_combo.currentIndex() == i:
                    if self.in_review:
                        self.back()
                else:
                    self.tool_combo.setCurrentIndex(i)
                return True
        return False

    def reload_journal(self) -> None:
        """Read the migration journal off the GUI thread and refresh the table."""
        self.runner.call(
            lambda: self.service.journal(),
            self._on_journal_loaded,
            self._on_journal_error,
        )

    def log_event(self, event: Event) -> None:
        """Called by the window for every service event; logs it while a migration runs."""
        if self._busy and isValid(self):
            self._log(event_line(event))

    def plan(self) -> None:
        """Plan the selected migration off-thread and display the review inline."""
        candidate = self._current_candidate()
        target = self.target_combo.currentText()
        if candidate is None or not target:
            return
        token = self.guard.acquire("migrate")
        if token is None:
            self.status_message.emit(self.guard.reason)
            return
        tool = candidate.tool
        try:
            self.runner.submit(
                lambda: self.service.plan_migration(tool, target),
                lambda mplan: self._on_plan_ready(mplan, token),
                lambda exc: self._on_plan_error(exc, token),
            )
        except Exception:
            self.guard.release(token)
            raise

    def apply(self) -> None:
        """Execute the currently reviewed migration plan off-thread."""
        mplan = self._plan
        plan_row = self._plan_row
        if mplan is None or plan_row is None or not plan_row.ok:
            return
        token = self.guard.acquire("migrate")
        if token is None:
            self.status_message.emit(self.guard.reason)
            return
        self._busy = True
        try:
            self.runner.submit(
                lambda: self.service.migrate(mplan),
                lambda result: self._on_action_done(result, token, clear_plan=True),
                lambda exc: self._on_action_error(exc, token, clear_plan=True),
            )
        except Exception:
            self._busy = False
            self.guard.release(token)
            raise

    def back(self) -> None:
        """Leave the review stage and drop the pending migration plan."""
        if self._plan is None and self._plan_row is None:
            return
        self._plan = None
        self._plan_row = None
        self._sync_view()

    def undo(self) -> None:
        """Confirm and roll back the selected journal entry."""
        row = self._selected_journal_row()
        if row is None or not row.can_undo:
            return
        token = self.guard.acquire("undo")
        if token is None:
            self.status_message.emit(self.guard.reason)
            return
        submitted = False
        try:
            entry = self._journal.get(row.id)
            prompt = undo_review_text(entry) if entry is not None else f"Undo {row.tool}?"
            if not self.confirm(self, f"Undo migration #{row.id}", prompt, True):
                self._log("Cancelled.")
                return
            self._busy = True
            journal_id = row.id
            self.runner.submit(
                lambda: self.service.rollback(journal_id),
                lambda result: self._on_action_done(result, token, clear_plan=False),
                lambda exc: self._on_action_error(exc, token, clear_plan=False),
            )
            submitted = True
        finally:
            if not submitted:
                self._busy = False
                self.guard.release(token)

    # --- selection and async callbacks --------------------------------------------------

    def _fill_candidates(self, candidates: list[MigrateCandidate]) -> None:
        self._plan = None
        self._plan_row = None
        self.tool_combo.blockSignals(True)
        try:
            self.tool_combo.clear()
            if candidates:
                for candidate in candidates:
                    self.tool_combo.addItem(candidate.label, candidate)
            else:
                self.tool_combo.addItem("No curated tools to migrate", None)
        finally:
            self.tool_combo.blockSignals(False)
        self._on_tool_changed(self.tool_combo.currentIndex())

    def _on_tool_changed(self, _index: int) -> None:
        self._plan = None
        self._plan_row = None
        self.target_combo.blockSignals(True)
        try:
            self.target_combo.clear()
            candidate = self._current_candidate()
            if candidate is not None:
                for target in candidate.targets:
                    self.target_combo.addItem(target)
        finally:
            self.target_combo.blockSignals(False)
        self._sync_view()

    def _on_target_changed(self, _index: int) -> None:
        self._plan = None
        self._plan_row = None
        self._sync_view()

    def _on_journal_loaded(self, entries: list[JournalEntry]) -> None:
        if not isValid(self):
            return
        self._journal = {entry.id: entry for entry in entries}
        self.journal_model.set_rows([JournalRow.from_entry(entry) for entry in entries])
        self._sync_journal_view()
        self._update_buttons()

    def _on_journal_error(self, exc: BaseException) -> None:
        if not isValid(self):
            return
        self._log(f"Cannot read the journal: {describe_error(exc)}")

    def _on_plan_ready(self, mplan: MigrationPlan, token: int) -> None:
        try:
            if not isValid(self):
                return
            self._plan = mplan
            self._plan_row = MigrationPlanRow.from_plan(mplan)
            self._sync_view()
        finally:
            self.guard.release(token)

    def _on_plan_error(self, exc: BaseException, token: int) -> None:
        try:
            if not isValid(self):
                return
            msg = f"Cannot migrate: {describe_error(exc)}"
            self._log(msg)
            self.status_message.emit(msg.splitlines()[0] if msg else "")
        finally:
            self.guard.release(token)

    def _on_action_done(self, result: MigrationResult, token: int, *, clear_plan: bool) -> None:
        try:
            self._busy = False
            if not isValid(self):
                return
            summary = migration_result_summary(result)
            self._log(summary)
            first_line = summary.splitlines()[0] if summary else ""
            self.status_message.emit(first_line)
            self.last_result = result
            if clear_plan:
                self._plan = None
                self._plan_row = None
                self._sync_view()
            self.reload_journal()
            self.changed.emit()
        finally:
            self.guard.release(token)

    def _on_action_error(self, exc: BaseException, token: int, *, clear_plan: bool) -> None:
        try:
            self._busy = False
            if not isValid(self):
                return
            msg = f"Error: {describe_error(exc)}"
            self._log(msg)
            first_line = msg.splitlines()[0] if msg else ""
            self.status_message.emit(first_line)
            if clear_plan:
                self._plan = None
                self._plan_row = None
                self._sync_view()
            self.changed.emit()
        finally:
            self.guard.release(token)

    # --- view synchronization -----------------------------------------------------------

    def _sync_view(self) -> None:
        candidate = self._current_candidate()
        target = self.target_combo.currentText()
        mplan = self._plan
        plan_row = self._plan_row
        in_review = mplan is not None and plan_row is not None

        if in_review:
            self._active_step = 3
        elif candidate is not None:
            self._active_step = 2
        else:
            self._active_step = 1

        self._sync_stepper()
        self._sync_destination(candidate, target, mplan, plan_row)
        self._sync_plan(mplan, plan_row)
        self._sync_inspector(candidate, target, mplan, plan_row)
        self._sync_journal_view()
        self._update_buttons()

    def _sync_stepper(self) -> None:
        strong = palette().text_strong
        for idx, (badge, lbl) in enumerate(zip(self._step_badges, self._step_labels, strict=True)):
            active = (idx + 1) == self._active_step
            badge.set_tone("step-active" if active else "step")
            lbl.setStyleSheet(f"color: {strong}; font-weight: 500;" if active else "")

    def _sync_destination(
        self,
        candidate: MigrateCandidate | None,
        target: str,
        mplan: MigrationPlan | None,
        plan_row: MigrationPlanRow | None,
    ) -> None:
        if mplan is not None and plan_row is not None:
            src = mplan.source
            self._source_badge.set_badge(src.manager, manager_tone(src.manager))
            self._source_badge.show()
            self._source_detail.setText(f"{mplan.tool}  ·  {src.version}")
            self._source_check.show()
            self._source_caption.setText(f"Installed as {src.name} via {src.manager}")

            self._target_badge.set_badge(mplan.to_manager, manager_tone(mplan.to_manager))
            self._target_badge.show()
            if plan_row.install.ok:
                set_prop(self._target_status, "role", "success")
                self._target_status.setText(f"Will install {mplan.to_name} with {mplan.to_manager}")
            else:
                set_prop(self._target_status, "role", "callout-title")
                self._target_status.setText(_plan_problem(plan_row.install))
            return

        if candidate is not None:
            self._source_badge.set_badge(candidate.manager, manager_tone(candidate.manager))
            self._source_badge.show()
            self._source_detail.setText(f"{candidate.tool}  ·  {candidate.version}")
            self._source_check.show()
            self._source_caption.setText(f"Installed as {candidate.name} via {candidate.manager}")

            if target:
                self._target_badge.set_badge(target, manager_tone(target))
                self._target_badge.show()
            else:
                self._target_badge.hide()
            set_prop(self._target_status, "role", "muted")
            self._target_status.setText(f"Pick where {candidate.tool} should live")
            return

        self._source_badge.hide()
        self._source_detail.setText("No package selected")
        self._source_check.hide()
        self._source_caption.setText("No curated tools to migrate")
        self._target_badge.hide()
        set_prop(self._target_status, "role", "muted")
        self._target_status.setText("Install a curated tool via one manager to migrate it")

    def _sync_plan(self, mplan: MigrationPlan | None, plan_row: MigrationPlanRow | None) -> None:
        if mplan is None or plan_row is None:
            self._plan_card.hide()
            self._note_bar.hide()
            return

        install_count = len(plan_row.install.steps)
        install_detail = f"{install_count} step{'s' if install_count != 1 else ''} planned"
        if not plan_row.install.ok:
            install_detail = f"{install_detail} · {_plan_problem(plan_row.install)}"

        remove_detail = plan_row.source
        if not plan_row.remove.ok:
            remove_detail = f"{remove_detail} · {_plan_problem(plan_row.remove)}"

        self._plan_steps[0].set_content(
            f"Install {mplan.to_name} with {mplan.to_manager}",
            install_detail,
            needs_root=plan_row.install.needs_root,
        )
        self._plan_steps[1].set_content(
            "Smoke test the new copy",
            f"Runs {plan_row.smoke} from the new install",
        )
        self._plan_steps[2].set_content(
            f"Remove the {mplan.source.manager} copy",
            remove_detail,
            needs_root=plan_row.remove.needs_root,
        )
        self._plan_card.show()

        self._note_bar.set_text(
            f"If a step fails, overpkg rolls back and the {mplan.source.manager} "
            "installation stays in place."
        )
        self._note_bar.show()

    def _sync_inspector(
        self,
        candidate: MigrateCandidate | None,
        target: str,
        mplan: MigrationPlan | None,
        plan_row: MigrationPlanRow | None,
    ) -> None:
        if mplan is not None and plan_row is not None:
            self._hero.set_text(mplan.tool, f"Move ownership to {mplan.to_manager}")
            self._panel_from_badge.set_badge(
                mplan.source.manager, manager_tone(mplan.source.manager)
            )
            self._panel_to_badge.set_badge(mplan.to_manager, manager_tone(mplan.to_manager))
            self._panel_flow.show()

            self._kv_install_steps.set_value(str(len(plan_row.install.steps)))
            self._kv_remove_steps.set_value(str(len(plan_row.remove.steps)))
            self._kv_current_version.set_value(mplan.source.version)
            self._kv_needs_root.set_value("Yes" if plan_row.needs_root else "No")
            self.panel.set_section_visible(self._stats_section, True)

            _set_check_state(self._check_install, "ok" if plan_row.install.ok else "fail")
            _set_check_state(self._check_remove, "ok" if plan_row.remove.ok else "fail")
            _set_check_state(self._check_smoke, "pending")
            self._root_callout.setVisible(plan_row.needs_root)
            self.panel.set_section_visible(self._checks_section, True)
            return

        self.panel.set_section_visible(self._stats_section, False)
        self.panel.set_section_visible(self._checks_section, False)

        if candidate is None:
            self._hero.set_text(
                "Nothing to migrate",
                "overpkg only moves curated tools installed exactly once.",
            )
            self._panel_flow.hide()
            return

        self._hero.set_text(
            candidate.tool,
            f"Move ownership to {target}" if target else "",
        )
        self._panel_from_badge.set_badge(candidate.manager, manager_tone(candidate.manager))
        if target:
            self._panel_to_badge.set_badge(target, manager_tone(target))
            self._panel_flow.show()
        else:
            self._panel_flow.hide()

    def _sync_journal_view(self) -> None:
        rows = self.journal_model.rowCount()
        has_rows = rows > 0
        self.journal_view.setVisible(has_rows)
        self._journal_empty.setVisible(not has_rows)
        if has_rows:
            row_h = _JOURNAL_COMPACT_HEIGHT if theme_manager().compact else _JOURNAL_ROW_HEIGHT
            visible = min(rows, _JOURNAL_MAX_VISIBLE_ROWS)
            self.journal_view.setFixedHeight(_JOURNAL_HEADER_HEIGHT + 2 + visible * row_h)

    def _current_candidate(self) -> MigrateCandidate | None:
        data = self.tool_combo.currentData()
        return data if isinstance(data, MigrateCandidate) else None

    def _selected_journal_row(self) -> JournalRow | None:
        sel = self.journal_view.selectionModel()
        if sel is None:
            return None
        indexes = sel.selectedRows() or sel.selectedIndexes()
        if not indexes:
            return None
        row = indexes[0].data(ROW_ROLE)
        return row if isinstance(row, JournalRow) else None

    def _update_buttons(self) -> None:
        idle = not self.guard.busy
        reason = self.guard.reason
        has_candidate = self._current_candidate() is not None
        has_target = self.target_combo.count() > 0
        in_review = self.in_review
        plan_ok = self._plan_row.ok if self._plan_row is not None else False

        self.tool_combo.setEnabled(idle and has_candidate)
        self.target_combo.setEnabled(idle and has_candidate and has_target)

        self.plan_button.setVisible(not in_review)
        self.plan_button.setEnabled(idle and has_candidate and has_target and not in_review)
        self.plan_button.setToolTip(reason)

        self.apply_button.setVisible(in_review)
        self.apply_button.setEnabled(idle and in_review and plan_ok)
        self.apply_button.setToolTip(reason)

        self.back_button.setVisible(in_review)
        self.back_button.setEnabled(idle and in_review)
        self.back_button.setToolTip(reason)

        selected = self._selected_journal_row()
        self.undo_button.setEnabled(idle and selected is not None and selected.can_undo)
        self.undo_button.setToolTip(reason)

    def _log(self, line: str) -> None:
        self.migrate_log.appendPlainText(line)
        self._activity_card.show()
