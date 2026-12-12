import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt

from overpkg.gui import models as gui_models
from overpkg.gui.models import (
    ROW_ROLE,
    RowFilterProxy,
    RowTableModel,
    package_columns,
    update_columns,
)
from overpkg.views.plans import UpdateChoice
from overpkg.views.rows import PackageRow
from tests.fakes import sample_inventory, sample_outdated


def _packages(qtbot) -> tuple[RowTableModel[PackageRow], RowFilterProxy]:
    model = RowTableModel(package_columns())
    model.set_rows([PackageRow.from_installed(p) for p in sample_inventory().packages])
    proxy = RowFilterProxy(text_of=lambda r: r.name, manager_of=lambda r: r.manager)
    proxy.setSourceModel(model)
    return model, proxy


def test_headers_and_display(qtbot):
    model, _ = _packages(qtbot)
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(model.columnCount())]
    assert headers == ["Name", "Version", "Manager", "Scope", "Explicit", "Arch"]
    assert model.rowCount() == 4
    assert model.data(model.index(0, 0)) == "bat"
    assert model.data(model.index(0, 4)) == "yes"
    assert model.data(model.index(0, 5)) == ""
    assert model.data(model.index(0, 0), ROW_ROLE).manager == "cargo"


def test_filter_by_text_and_manager(qtbot):
    _, proxy = _packages(qtbot)
    proxy.set_manager("apt")
    assert [r.name for r in proxy.visible_rows()] == ["curl", "ripgrep"]
    proxy.set_text("RIP")
    assert [r.name for r in proxy.visible_rows()] == ["ripgrep"]
    proxy.set_manager(None)
    proxy.set_text("")
    assert proxy.rowCount() == 4


def test_sort_descending_by_name(qtbot):
    _, proxy = _packages(qtbot)
    proxy.sort(0, Qt.SortOrder.DescendingOrder)
    assert [r.name for r in proxy.visible_rows()] == ["ripgrep", "prettier", "curl", "bat"]


def test_checkable_rows(qtbot):
    model = RowTableModel(update_columns(), checkable=True)
    model.set_rows([UpdateChoice(u) for u in sample_outdated().updates])
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(model.columnCount())]
    assert headers == ["Name", "Manager", "Scope", "Arch", "Current", "Latest"]
    idx = model.index(1, 0)
    assert model.flags(idx) & Qt.ItemFlag.ItemIsUserCheckable
    assert model.setData(idx, Qt.CheckState.Checked.value, Qt.ItemDataRole.CheckStateRole)
    assert [r.name for r in model.checked_rows()] == ["curl"]
    model.set_all_checked(True)
    assert len(model.checked_rows()) == 3
    model.set_rows(model.rows)
    assert model.checked_rows() == []


@pytest.mark.parametrize("has_filter_change", [True, False])
def test_filter_works_with_and_without_begin_filter_change(qtbot, monkeypatch, has_filter_change):
    monkeypatch.setattr(gui_models, "_HAS_FILTER_CHANGE", has_filter_change)
    model = RowTableModel(package_columns())
    model.set_rows([PackageRow.from_installed(p) for p in sample_inventory().packages])

    class _NoFilterChangeProxy(RowFilterProxy):
        def beginFilterChange(self) -> None:  # type: ignore[override]
            raise AssertionError("beginFilterChange must not be called when unavailable")

        def endFilterChange(self, *args: object, **kwargs: object) -> None:  # type: ignore[override]
            raise AssertionError("endFilterChange must not be called when unavailable")

    proxy_cls = RowFilterProxy if has_filter_change else _NoFilterChangeProxy
    proxy = proxy_cls(text_of=lambda r: r.name, manager_of=lambda r: r.manager)
    proxy.setSourceModel(model)

    assert proxy.rowCount() == 4
    proxy.set_manager("apt")
    assert proxy.rowCount() == 2
    proxy.set_text("rip")
    assert proxy.rowCount() == 1
    assert proxy.visible_rows()[0].name == "ripgrep"
    proxy.set_manager(None)
    proxy.set_text("")
    assert proxy.rowCount() == 4


def test_filter_change_api_requires_both_methods():
    """Qt 6.9 has beginFilterChange but not endFilterChange: that must count as absent."""
    from overpkg.gui.models import has_filter_change_api

    class Qt69:
        def beginFilterChange(self) -> None: ...

    class Qt610(Qt69):
        def endFilterChange(self) -> None: ...

    assert has_filter_change_api(Qt69) is False
    assert has_filter_change_api(Qt610) is True
