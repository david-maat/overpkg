"""Tests for the Installed packages page."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton

from overpkg.core.models import Installed, Scope, Update
from overpkg.gui import models as gui_models
from overpkg.gui.pages.installed import InstalledPage, InstalledRow, build_installed_rows
from overpkg.views.plans import UpdateChoice
from overpkg.views.rows import CopyRow, DupeRow, PackageRow


def _sample_rows() -> list[InstalledRow]:
    """Four rows covering plain, update, duplicate-winner and duplicate-shadowed states."""
    pkgs = [
        PackageRow("bat", "0.24.0", "cargo", "user", True),
        PackageRow("curl", "8.5.0", "apt", "system", False, "amd64"),
        PackageRow("ripgrep", "14.1.0", "cargo", "user", True),
        PackageRow("ripgrep", "13.0.0", "apt", "system", True, "amd64"),
    ]
    updates = [
        UpdateChoice(Update(Installed("cargo", "bat", "0.24.0", Scope.USER), "0.25.0")),
        UpdateChoice(
            Update(Installed("apt", "ripgrep", "13.0.0", Scope.SYSTEM, arch="amd64"), "14.0.0")
        ),
    ]
    dupes = [
        DupeRow(
            "rg",
            CopyRow("/home/u/.cargo/bin/rg", "/home/u/.cargo/bin/rg", "cargo", "ripgrep", "14.1.0"),
            (CopyRow("/usr/bin/rg", "/usr/bin/rg", "apt", "ripgrep", "13.0.0"),),
        )
    ]
    migratable = {("apt", "ripgrep"), ("cargo", "bat")}
    return build_installed_rows(pkgs, updates, dupes, migratable)


def _select_by(page: InstalledPage, *, name: str, manager: str | None = None) -> int:
    for r in range(page.packages_proxy.rowCount()):
        row = page.packages_proxy.source_row(r)
        if row.name == name and (manager is None or row.manager == manager):
            page.packages_view.selectRow(r)
            return r
    raise AssertionError(f"Row not found in proxy: {name=} {manager=}")


def test_build_installed_rows_joins_status_latest_dupe_and_migratable() -> None:
    rows = _sample_rows()
    by_key = {(r.manager, r.name): r for r in rows}

    bat = by_key[("cargo", "bat")]
    assert bat.status == "update"
    assert bat.status_text == "Update"
    assert bat.status_tone == "update"
    assert bat.latest == "0.25.0"
    assert bat.dupe is None
    assert bat.migratable is True
    assert bat.subtitle == "User · explicit"

    curl = by_key[("apt", "curl")]
    assert curl.status == "ok"
    assert curl.status_text == "Up to date"
    assert curl.status_tone is None
    assert curl.latest is None
    assert curl.dupe is None
    assert curl.migratable is False
    assert curl.subtitle == "System · dependency · amd64"

    rg_cargo = by_key[("cargo", "ripgrep")]
    assert rg_cargo.status == "duplicate"
    assert rg_cargo.status_text == "Duplicate"
    assert rg_cargo.status_tone == "duplicate"
    assert rg_cargo.latest is None
    assert rg_cargo.dupe is not None
    assert rg_cargo.is_dupe_winner is True
    assert rg_cargo.dupe_copy is not None
    assert rg_cargo.dupe_copy.path == "/home/u/.cargo/bin/rg"
    assert rg_cargo.migratable is False

    rg_apt = by_key[("apt", "ripgrep")]
    # Duplicate takes precedence over update for status, while latest is still attached.
    assert rg_apt.status == "duplicate"
    assert rg_apt.latest == "14.0.0"
    assert rg_apt.dupe is not None
    assert rg_apt.is_dupe_winner is False
    assert rg_apt.dupe_copy is not None
    assert rg_apt.dupe_copy.path == "/usr/bin/rg"
    assert rg_apt.migratable is True


@pytest.mark.parametrize("has_filter_change", [True, False])
def test_status_filter_and_meta_line(qtbot, monkeypatch, has_filter_change: bool) -> None:
    monkeypatch.setattr(gui_models, "_HAS_FILTER_CHANGE", has_filter_change)
    page = InstalledPage()
    qtbot.addWidget(page)
    page.load(_sample_rows())

    assert page.packages_proxy.rowCount() == 4
    assert page.count_label.text() == "4 packages"
    assert page.sort_label.text() == "Sorted by package ↑"

    # Filter to "Up to date"
    page.status_combo.setCurrentIndex(page.status_combo.findData("ok"))
    assert [r.name for r in page.packages_proxy.visible_rows()] == ["curl"]
    assert page.count_label.text() == "1 of 4 packages"

    # Filter to "Update available"
    page.status_combo.setCurrentIndex(page.status_combo.findData("update"))
    assert [r.name for r in page.packages_proxy.visible_rows()] == ["bat"]
    assert page.count_label.text() == "1 of 4 packages"

    # Filter to "Duplicate"
    page.status_combo.setCurrentIndex(page.status_combo.findData("duplicate"))
    assert len(page.packages_proxy.visible_rows()) == 2
    assert all(r.status == "duplicate" for r in page.packages_proxy.visible_rows())
    assert page.count_label.text() == "2 of 4 packages"

    # Combine with manager filter
    page.manager_combo.setCurrentIndex(page.manager_combo.findData("apt"))
    assert [(r.manager, r.name) for r in page.packages_proxy.visible_rows()] == [("apt", "ripgrep")]
    assert page.count_label.text() == "1 of 4 packages"

    # Reset filters
    page.manager_combo.setCurrentIndex(0)
    page.status_combo.setCurrentIndex(0)
    assert page.packages_proxy.rowCount() == 4
    assert page.count_label.text() == "4 packages"


def test_sorting_updates_meta_line_and_sorts_status_by_text(qtbot) -> None:
    page = InstalledPage()
    qtbot.addWidget(page)
    page.load(_sample_rows())

    header = page.packages_view.horizontalHeader()
    assert header.sortIndicatorSection() == 0
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    assert page.sort_label.text() == "Sorted by package ↑"

    # Re-sort descending on column 0
    page.packages_view.sortByColumn(0, Qt.SortOrder.DescendingOrder)
    assert page.sort_label.text() == "Sorted by package ↓"
    assert [r.name for r in page.packages_proxy.visible_rows()] == [
        "ripgrep",
        "ripgrep",
        "curl",
        "bat",
    ]

    # Sort ascending by Status (column 3) — sorts by displayed text: Duplicate, Up to date, Update
    page.packages_view.sortByColumn(3, Qt.SortOrder.AscendingOrder)
    assert page.sort_label.text() == "Sorted by status ↑"
    assert [r.status_text for r in page.packages_proxy.visible_rows()] == [
        "Duplicate",
        "Duplicate",
        "Up to date",
        "Update",
    ]

    # Clicking the blank chevron column (column 4) keeps the previous sort column
    page.packages_view.sortByColumn(4, Qt.SortOrder.AscendingOrder)
    assert header.sortIndicatorSection() == 3
    assert page.sort_label.text() == "Sorted by status ↑"


def test_details_panel_empty_and_for_all_row_types(qtbot) -> None:
    page = InstalledPage()
    qtbot.addWidget(page)
    page.show()
    page.load(_sample_rows())

    # Initial empty state
    assert page.details_panel.isVisible()
    assert page.hero.title.text() == "No package selected"
    assert page.hero.subtitle.text() == "Select a package to see its details."
    assert page._tags_row.isHidden()
    assert page._kv_section.isHidden()
    assert page._actions_section.isHidden()

    # 1. Plain row (curl: apt, system, dependency, amd64, not migratable)
    _select_by(page, name="curl")
    assert page.hero.title.text() == "curl"
    assert page.hero.subtitle.text() == "System install · dependency"
    assert not page._tags_row.isHidden()
    assert page.manager_tag.text() == "apt"
    assert page.status_tag.isHidden()
    assert not page._kv_section.isHidden()
    assert page.kv_installed.value.text() == "8.5.0"
    assert page.kv_latest.isHidden()
    assert page.kv_scope.value.text() == "System"
    assert page.kv_install_type.value.text() == "Dependency"
    assert not page.kv_arch.isHidden()
    assert page.kv_arch.value.text() == "amd64"
    assert page.kv_executable.isHidden()
    assert page.dupe_callout.isHidden()
    assert page.compare_button.isHidden()
    assert not page.migrate_button.isEnabled()
    assert page.migrate_button.toolTip() == "No curated migration for this package"

    # 2. Update row (bat: cargo, user, explicit, no arch, migratable)
    _select_by(page, name="bat")
    assert page.hero.title.text() == "bat"
    assert page.hero.subtitle.text() == "User install · explicit"
    assert page.manager_tag.text() == "cargo"
    assert not page.status_tag.isHidden()
    assert page.status_tag.text() == "Update"
    assert page.kv_installed.value.text() == "0.24.0"
    assert not page.kv_latest.isHidden()
    assert page.kv_latest.value.text() == "0.25.0"
    assert page.kv_scope.value.text() == "User"
    assert page.kv_install_type.value.text() == "Explicit"
    assert page.kv_arch.isHidden()
    assert page.kv_executable.isHidden()
    assert page.dupe_callout.isHidden()
    assert page.compare_button.isHidden()
    assert page.migrate_button.isEnabled()
    assert page.migrate_button.toolTip() == ""

    # 3. Duplicate winner row (ripgrep via cargo)
    _select_by(page, name="ripgrep", manager="cargo")
    assert page.hero.title.text() == "ripgrep"
    assert page.manager_tag.text() == "cargo"
    assert not page.status_tag.isHidden()
    assert page.status_tag.text() == "Duplicate"
    assert not page.kv_executable.isHidden()
    assert page.kv_executable.value.text() == "/home/u/.cargo/bin/rg"
    assert not page.dupe_callout.isHidden()
    assert page.dupe_callout.title.text() == "First on PATH"
    assert page.dupe_callout.body.text() == (
        "Your shell runs this copy of rg. Other copies are shadowed: apt."
    )
    assert not page.compare_button.isHidden()
    assert not page.migrate_button.isEnabled()

    # 4. Duplicate shadowed row (ripgrep via apt, also has latest update & migratable)
    _select_by(page, name="ripgrep", manager="apt")
    assert page.manager_tag.text() == "apt"
    assert page.status_tag.text() == "Duplicate"
    assert not page.kv_latest.isHidden()
    assert page.kv_latest.value.text() == "14.0.0"
    assert not page.kv_executable.isHidden()
    assert page.kv_executable.value.text() == "/usr/bin/rg"
    assert not page.dupe_callout.isHidden()
    assert page.dupe_callout.title.text() == "Also installed via cargo"
    assert page.dupe_callout.body.text() == ("Your shell resolves rg to the cargo copy first.")
    assert not page.compare_button.isHidden()
    assert page.migrate_button.isEnabled()


def test_signals_rescan_compare_and_migrate(qtbot) -> None:
    page = InstalledPage()
    qtbot.addWidget(page)
    page.show()
    page.load(_sample_rows())

    rescans: list[bool] = []
    compares: list[str] = []
    migrates: list[tuple[str, str]] = []
    page.rescan_requested.connect(lambda: rescans.append(True))
    page.compare_requested.connect(compares.append)
    page.migrate_requested.connect(lambda m, n: migrates.append((m, n)))

    page.rescan_button.click()
    assert rescans == [True]

    # Shadowed dupe that is migratable emits both compare and migrate
    _select_by(page, name="ripgrep", manager="apt")
    page.compare_button.click()
    page.migrate_button.click()
    assert compares == ["rg"]
    assert migrates == [("apt", "ripgrep")]

    # Non-migratable package keeps migrate button disabled and emits nothing
    _select_by(page, name="curl")
    assert not page.migrate_button.isEnabled()
    page.migrate_button.click()
    assert migrates == [("apt", "ripgrep")]


def test_close_panel_clears_selection_and_reselect_reopens(qtbot) -> None:
    page = InstalledPage()
    qtbot.addWidget(page)
    page.show()
    page.load(_sample_rows())

    row_idx = _select_by(page, name="bat")
    assert page.details_panel.isVisible()
    assert page.hero.title.text() == "bat"

    close_btn = page.details_panel.findChild(QPushButton, "panel_close")
    assert close_btn is not None
    close_btn.click()

    assert page.details_panel.isHidden()
    assert page.packages_view.selectionModel().selectedRows() == []

    # Reselecting even the same row shows the panel again with its details
    page.packages_view.selectRow(row_idx)
    assert page.details_panel.isVisible()
    assert page.hero.title.text() == "bat"


def test_selection_preserved_when_visible_and_cleared_when_filtered_out(qtbot) -> None:
    page = InstalledPage()
    qtbot.addWidget(page)
    page.show()
    page.load(_sample_rows())

    _select_by(page, name="curl")
    assert page.hero.title.text() == "curl"

    # Narrow filter that still matches curl: selection & panel stay on curl
    page.search_edit.setText("cu")
    assert len(page.packages_view.selectionModel().selectedRows()) == 1
    assert page.hero.title.text() == "curl"

    # Filter curl out: selection & panel clear (panel stays visible in empty state)
    page.search_edit.setText("bat")
    assert page.packages_view.selectionModel().selectedRows() == []
    assert page.details_panel.isVisible()
    assert page.hero.title.text() == "No package selected"
    assert page._kv_section.isHidden()
    assert page._actions_section.isHidden()


def test_manager_combo_selection_kept_across_load(qtbot) -> None:
    page = InstalledPage()
    qtbot.addWidget(page)
    rows = _sample_rows()
    page.load(rows)

    assert [page.manager_combo.itemData(i) for i in range(page.manager_combo.count())] == [
        None,
        "apt",
        "cargo",
    ]
    page.manager_combo.setCurrentIndex(page.manager_combo.findData("apt"))
    assert page.manager_combo.currentData() == "apt"
    assert page.packages_proxy.rowCount() == 2

    # Reload with apt still present -> selection is kept
    page.load(rows)
    assert page.manager_combo.currentData() == "apt"
    assert page.packages_proxy.rowCount() == 2

    # Reload without apt -> falls back to "All managers" (None)
    cargo_only = [r for r in rows if r.manager == "cargo"]
    page.load(cargo_only)
    assert page.manager_combo.currentData() is None
    assert page.manager_combo.currentIndex() == 0
    assert page.packages_proxy.rowCount() == len(cargo_only)
