"""Design-system table: a delegate that paints rows like the Figma package tables.

Each column gets a `Cell` describing how to paint it (two-line title, manager badge,
mono version, status pill, chevron). The model stays a plain `RowTableModel`; the
delegate reads the row object through `ROW_ROLE`. A checkable model's check box is drawn
at the left of column 0 and toggled by clicking it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, override

from PySide6.QtCore import (
    QAbstractItemModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QRect,
    QRectF,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
)

from overpkg.gui import theme
from overpkg.gui.models import ROW_ROLE
from overpkg.gui.theme import mono_font, palette, sans_font, theme_manager

type Kind = Literal["title", "badge", "mono", "accent", "status", "text", "chevron"]
type Index = QModelIndex | QPersistentModelIndex

PAD_X = 16  # outer horizontal padding of a row (design: px-16)
CHECK = 15  # check box size
CHECK_GAP = 14  # gap after the check box (21px column - 15px box + 8px gap)


@dataclass(frozen=True, slots=True)
class Cell:
    """How to paint one column.

    kind: title (two lines: `text` + `subtitle`), badge / status (pill coloured by `tone`;
    status with tone None paints muted text), mono, accent (mono in the accent colour),
    text, chevron. `width` fixes the column width (None stretches).
    """

    kind: Kind
    text: Callable[[Any], str] = lambda _r: ""
    subtitle: Callable[[Any], str] | None = None
    tone: Callable[[Any], str | None] | None = None
    width: int | None = None


class RowDelegate(QStyledItemDelegate):
    def __init__(self, cells: list[Cell], parent: QTableView | None = None) -> None:
        super().__init__(parent)
        self.cells = cells
        self.view = parent
        self.row_heights: tuple[int, int] = (0, 0)  # (comfortable, compact)

    def apply_density(self) -> None:
        """Resize rows for the current density setting."""
        if self.view is None or not self.row_heights[0]:
            return
        comfortable, compact = self.row_heights
        height = compact if theme_manager().compact else comfortable
        self.view.verticalHeader().setDefaultSectionSize(height)
        self.view.viewport().update()

    # --- painting -----------------------------------------------------------------------

    @override
    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: Index) -> None:
        p = palette()
        row = index.data(ROW_ROLE)
        cell = self.cells[index.column()] if index.column() < len(self.cells) else Cell("text")
        rect: QRect = option.rect  # type: ignore[attr-defined]
        state = option.state  # type: ignore[attr-defined]
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, QColor(p.row_selected))
        elif state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(rect, QColor(p.row_hover))
        painter.setPen(QPen(QColor(p.row_border), 1))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())

        inner = rect.adjusted(PAD_X if index.column() == 0 else 0, 0, -8, 0)
        check = index.data(Qt.ItemDataRole.CheckStateRole)
        if index.column() == 0 and check is not None:
            box = self._check_rect(rect)
            self._paint_check(
                painter, box, check == Qt.CheckState.Checked or check == Qt.CheckState.Checked.value
            )
            inner.setLeft(box.right() + CHECK_GAP)

        if row is not None:
            self._paint_cell(
                painter, inner, cell, row, bool(state & QStyle.StateFlag.State_Selected)
            )
        painter.restore()

    def _check_rect(self, rect: QRect) -> QRect:
        return QRect(rect.left() + PAD_X, rect.center().y() - CHECK // 2, CHECK, CHECK)

    def _paint_check(self, painter: QPainter, box: QRect, checked: bool) -> None:
        p = palette()
        painter.setPen(QPen(QColor(p.primary if checked else p.checkbox_border), 1))
        painter.setBrush(QColor(p.primary if checked else p.checkbox))
        painter.drawRoundedRect(QRectF(box).adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        if checked:
            painter.drawPixmap(
                box.adjusted(1, 1, -1, -1), theme.pixmap("check", p.primary_text, CHECK - 2)
            )

    def _paint_cell(
        self, painter: QPainter, rect: QRect, cell: Cell, row: Any, selected: bool
    ) -> None:
        p = palette()
        text = cell.text(row)
        if cell.kind == "title":
            sub = cell.subtitle(row) if cell.subtitle else ""
            title_font = sans_font(13, QFont.Weight.Medium)
            sub_font = sans_font(11)
            tm, sm = QFontMetrics(title_font), QFontMetrics(sub_font)
            total = tm.height() + (3 + sm.height() if sub else 0)
            top = rect.top() + (rect.height() - total) // 2
            painter.setFont(title_font)
            painter.setPen(QColor(p.text))
            painter.drawText(
                QRect(rect.left(), top, rect.width(), tm.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                tm.elidedText(text, Qt.TextElideMode.ElideRight, rect.width()),
            )
            if sub:
                painter.setFont(sub_font)
                painter.setPen(QColor(p.text_muted))
                painter.drawText(
                    QRect(rect.left(), top + tm.height() + 3, rect.width(), sm.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    sm.elidedText(sub, Qt.TextElideMode.ElideRight, rect.width()),
                )
        elif cell.kind in ("badge", "status"):
            tone = cell.tone(row) if cell.tone else "neutral"
            if tone is None:
                self._draw_text(painter, rect, text, sans_font(11), p.text_muted)
            else:
                paint_pill(painter, rect, text, tone)
        elif cell.kind == "mono":
            self._draw_text(painter, rect, text, mono_font(12), p.text_body)
        elif cell.kind == "accent":
            self._draw_text(painter, rect, text, mono_font(12), p.accent_text)
        elif cell.kind == "chevron":
            color = p.text_body if selected else p.text_faint
            size = 14
            target = QRect(rect.right() - size - 8, rect.center().y() - size // 2, size, size)
            painter.drawPixmap(target, theme.pixmap("chev", color, size))
        else:
            self._draw_text(painter, rect, text, sans_font(12), p.text_body)

    def _draw_text(self, painter: QPainter, rect: QRect, text: str, font: Any, color: str) -> None:
        painter.setFont(font)
        painter.setPen(QColor(color))
        metrics = QFontMetrics(font)
        painter.drawText(
            rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            metrics.elidedText(text, Qt.TextElideMode.ElideRight, rect.width()),
        )

    @override
    def sizeHint(self, option: QStyleOptionViewItem, index: Index) -> QSize:
        hint = super().sizeHint(option, index)
        cell = self.cells[index.column()] if index.column() < len(self.cells) else None
        if cell is not None and cell.width:
            hint.setWidth(cell.width)
        return hint

    # --- check box toggling -------------------------------------------------------------

    @override
    def editorEvent(
        self, event: QEvent, model: QAbstractItemModel, option: QStyleOptionViewItem, index: Index
    ) -> bool:
        if index.column() != 0 or index.data(Qt.ItemDataRole.CheckStateRole) is None:
            return False
        if event.type() == QEvent.Type.MouseButtonRelease and isinstance(event, QMouseEvent):
            hit = self._check_rect(option.rect).adjusted(-6, -6, 6, 6)  # type: ignore[attr-defined]
            if event.button() == Qt.MouseButton.LeftButton and hit.contains(
                event.position().toPoint()
            ):
                current = index.data(Qt.ItemDataRole.CheckStateRole)
                checked = current in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
                new = Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
                return model.setData(index, new, Qt.ItemDataRole.CheckStateRole)
        return event.type() == QEvent.Type.MouseButtonDblClick


def paint_pill(painter: QPainter, rect: QRect, text: str, tone: str) -> QRect:
    """Paint a badge (mono 11px, padding 7/3, radius 5) vertically centred at rect.left."""
    bg, fg = palette().tone(tone)
    font = mono_font(11)
    metrics = QFontMetrics(font)
    width = min(metrics.horizontalAdvance(text) + 14, max(rect.width(), 0))
    height = metrics.height() + 6
    pill = QRect(rect.left(), rect.center().y() - height // 2 + 1, width, height)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(bg))
    painter.drawRoundedRect(QRectF(pill), 5, 5)
    painter.setFont(font)
    painter.setPen(QColor(fg))
    painter.drawText(
        pill,
        Qt.AlignmentFlag.AlignCenter,
        metrics.elidedText(text, Qt.TextElideMode.ElideRight, max(width - 10, 0)),
    )
    return pill


def configure_table(
    view: QTableView,
    cells: list[Cell],
    *,
    row_height: int,
    compact_height: int | None = None,
    checkable: bool = False,
) -> RowDelegate:
    """Style `view` as a design-system table painted by a RowDelegate over `cells`.

    Columns with a fixed `width` keep it; the first column without one stretches. Row
    height follows the theme manager's density setting.
    """
    delegate = RowDelegate(cells, view)
    view.setItemDelegate(delegate)
    view.setShowGrid(False)
    view.setMouseTracking(True)
    view.setWordWrap(False)
    view.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    view.setAlternatingRowColors(False)
    view.verticalHeader().setVisible(False)
    header = view.horizontalHeader()
    header.setHighlightSections(False)
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    header.setFixedHeight(40)
    header.setMinimumSectionSize(14)
    stretched = False
    for column, cell in enumerate(cells):
        if cell.width is not None:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, cell.width)
        elif not stretched:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
            stretched = True
        else:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
    header.setStretchLastSection(False)
    indent = PAD_X + (CHECK + CHECK_GAP if checkable else 0)
    header.setStyleSheet(f"QHeaderView::section:first {{ padding-left: {indent}px; }}")

    delegate.row_heights = (row_height, compact_height or row_height)
    # A bound slot of the delegate (a child of the view) is disconnected automatically
    # when the view is destroyed; a lambda on the global theme manager would outlive it.
    theme_manager().changed.connect(delegate.apply_density)
    delegate.apply_density()
    return delegate
