"""Qt item models over the pure rows in `overpkg.views`.

`RowTableModel` shows any list of row dataclasses through a list of `Column`s; sorting
and filtering are done by a `RowFilterProxy` on top, so the table models stay dumb.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, override

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPersistentModelIndex,
    QSortFilterProxyModel,
    Qt,
)

from overpkg.views.migration import JournalRow
from overpkg.views.plans import ResultRow, StepRow, UpdateChoice
from overpkg.views.rows import PackageRow

type Index = QModelIndex | QPersistentModelIndex

_NO_PARENT = QModelIndex()
ROW_ROLE = Qt.ItemDataRole.UserRole + 1  # data(index, ROW_ROLE) -> the row object


# QSortFilterProxyModel.beginFilterChange appeared in Qt 6.9 and endFilterChange only in
# 6.10, while this package supports PySide6 >= 6.7: use the pair only when both exist and
# fall back to invalidateFilter() otherwise.
def has_filter_change_api(cls: type) -> bool:
    return all(hasattr(cls, name) for name in ("beginFilterChange", "endFilterChange"))


_HAS_FILTER_CHANGE = has_filter_change_api(QSortFilterProxyModel)


@dataclass(frozen=True, slots=True)
class Column[R]:
    header: str
    value: Callable[[R], object]  # display value; also the sort key

    def text(self, row: R) -> str:
        v = self.value(row)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "yes" if v else "no"
        return str(v)


class RowTableModel[R](QAbstractTableModel):
    """A read-only table of `rows`, optionally with a check box in column 0."""

    def __init__(
        self, columns: Sequence[Column[R]], *, checkable: bool = False, parent: Any = None
    ) -> None:
        super().__init__(parent)
        self.columns = list(columns)
        self.checkable = checkable
        self._rows: list[R] = []
        self._checked: set[int] = set()

    def set_rows(self, rows: Sequence[R]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._checked.clear()
        self.endResetModel()

    @property
    def rows(self) -> list[R]:
        return list(self._rows)

    def checked_rows(self) -> list[R]:
        """Checked rows in model order."""
        return [r for i, r in enumerate(self._rows) if i in self._checked]

    def set_all_checked(self, checked: bool) -> None:
        self._checked = set(range(len(self._rows))) if checked else set()
        if self._rows:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._rows) - 1, 0),
                [Qt.ItemDataRole.CheckStateRole],
            )

    @override
    def rowCount(self, parent: Index = _NO_PARENT) -> int:
        return 0 if parent.isValid() else len(self._rows)

    @override
    def columnCount(self, parent: Index = _NO_PARENT) -> int:
        return 0 if parent.isValid() else len(self.columns)

    @override
    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.columns[section].header
        return None

    @override
    def data(self, index: Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = self.columns[index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            return col.text(row)
        if role == Qt.ItemDataRole.UserRole:  # sort key
            v = col.value(row)
            return "" if v is None else v
        if role == ROW_ROLE:
            return row
        if role == Qt.ItemDataRole.CheckStateRole and self.checkable and index.column() == 0:
            on = index.row() in self._checked
            return Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        return None

    @override
    def setData(self, index: Index, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if not (self.checkable and index.isValid() and index.column() == 0):
            return False
        if role != Qt.ItemDataRole.CheckStateRole:
            return False
        state = value if isinstance(value, Qt.CheckState) else Qt.CheckState(value)
        if state == Qt.CheckState.Checked:
            self._checked.add(index.row())
        else:
            self._checked.discard(index.row())
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
        return True

    @override
    def flags(self, index: Index) -> Qt.ItemFlag:
        f = super().flags(index)
        if self.checkable and index.column() == 0:
            f |= Qt.ItemFlag.ItemIsUserCheckable
        return f


class RowFilterProxy(QSortFilterProxyModel):
    """Sorts by the raw column value and filters by a text needle and a manager id.

    `text_of(row)` gives the searchable text (default: column 0's text); `manager_of(row)`
    gives the manager id used by the manager combo box (None disables that filter).
    """

    def __init__(
        self,
        text_of: Callable[[Any], str] | None = None,
        manager_of: Callable[[Any], str | None] | None = None,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._text_of = text_of
        self._manager_of = manager_of
        self._needle = ""
        self._manager: str | None = None
        self.setSortRole(Qt.ItemDataRole.UserRole)
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def _update_filter(self, mutate: Callable[[], None]) -> None:
        """Apply a filter-state mutation using the API available in this Qt version."""
        if _HAS_FILTER_CHANGE:
            self.beginFilterChange()
            mutate()
            self.endFilterChange()
        else:
            mutate()
            self.invalidateFilter()

    def set_text(self, needle: str) -> None:
        def _set() -> None:
            self._needle = needle.strip().lower()

        self._update_filter(_set)

    def set_manager(self, manager: str | None) -> None:
        def _set() -> None:
            self._manager = manager or None

        self._update_filter(_set)

    def source_row(self, proxy_row: int) -> Any:
        """The row object behind a visible (proxy) row."""
        return self.data(self.index(proxy_row, 0), ROW_ROLE)

    def visible_rows(self) -> list[Any]:
        return [self.source_row(i) for i in range(self.rowCount())]

    @override
    def filterAcceptsRow(self, source_row: int, source_parent: Index) -> bool:
        model = self.sourceModel()
        row = model.data(model.index(source_row, 0, source_parent), ROW_ROLE)
        if self._manager and self._manager_of and self._manager_of(row) != self._manager:
            return False
        if not self._needle:
            return True
        text = (
            self._text_of(row)
            if self._text_of
            else str(model.data(model.index(source_row, 0, source_parent)))
        )
        return self._needle in text.lower()


# --- Column sets shared by the window and dialogs ---------------------------------------


def package_columns() -> list[Column[PackageRow]]:
    return [
        Column("Name", lambda r: r.name),
        Column("Version", lambda r: r.version),
        Column("Manager", lambda r: r.manager),
        Column("Scope", lambda r: r.scope),
        Column("Explicit", lambda r: r.explicit),
        Column("Arch", lambda r: r.arch),
    ]


def update_columns() -> list[Column[UpdateChoice]]:
    return [
        Column("Name", lambda r: r.name),
        Column("Manager", lambda r: r.manager),
        Column("Scope", lambda r: r.scope),
        Column("Arch", lambda r: r.arch),
        Column("Current", lambda r: r.current),
        Column("Latest", lambda r: r.latest),
    ]


def step_columns() -> list[Column[StepRow]]:
    return [
        Column("#", lambda r: r.index),
        Column("Root", lambda r: r.root_marker),
        Column("Op", lambda r: r.op),
        Column("Name", lambda r: r.name),
        Column("Version", lambda r: r.version),
        Column("Manager", lambda r: r.manager),
    ]


def result_columns() -> list[Column[ResultRow]]:
    return [
        Column("#", lambda r: r.index),
        Column("Status", lambda r: r.status),
        Column("Op", lambda r: r.op),
        Column("Name", lambda r: r.name),
        Column("Manager", lambda r: r.manager),
        Column("Exit", lambda r: r.returncode),
        Column("Detail", lambda r: r.detail),
    ]


def journal_columns() -> list[Column[JournalRow]]:
    return [
        Column("ID", lambda r: r.id),
        Column("When", lambda r: r.created),
        Column("Tool", lambda r: r.tool),
        Column("From", lambda r: r.source),
        Column("To", lambda r: r.target),
        Column("State", lambda r: r.state),
        Column("Error", lambda r: r.error),
    ]
