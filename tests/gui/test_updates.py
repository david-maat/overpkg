"""Tests for the Available updates page (UpdatesPage)."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit, QPushButton, QTableView

from overpkg.core.models import Installed, Scope, Update
from overpkg.gui.pages.updates import UpdatesPage, classify_bump
from overpkg.gui.theme import ThemeManager
from overpkg.views.plans import UpdateChoice


def _choice(
    name: str,
    manager: str,
    current: str,
    latest: str,
    *,
    scope: Scope = Scope.USER,
    arch: str | None = None,
) -> UpdateChoice:
    return UpdateChoice(Update(Installed(manager, name, current, scope, arch=arch), latest))


def _sample_choices() -> list[UpdateChoice]:
    # Intentionally unsorted by name so model order != initial ascending table order.
    return [
        _choice("typescript", "npm", "5.5.4", "5.6.2"),  # minor
        _choice("curl", "apt", "8.5.0", "9.0.0", scope=Scope.SYSTEM, arch="amd64"),  # major
        _choice("bat", "cargo", "0.24.0", "0.24.1"),  # patch
        _choice("firefox", "flatpak", "128.0.3", "128.0.4", arch="x86_64"),  # patch
        _choice("nightly-tool", "mise", "latest", "main"),  # unparsable -> None
    ]


def _check_row(page: UpdatesPage, source_row: int, checked: bool = True) -> None:
    state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
    idx = page.updates_model.index(source_row, 0)
    assert page.updates_model.setData(idx, state, Qt.ItemDataRole.CheckStateRole)


def _card_texts(page: UpdatesPage) -> list[list[str]]:
    return [
        [lbl.text() for lbl in card.findChildren(QLabel) if lbl.text()] for card in page.queue_cards
    ]


@pytest.mark.parametrize(
    ("current", "latest", "expected"),
    [
        ("1.2.3", "2.0.0", "major"),
        ("0.24.0", "1.0.0", "major"),
        ("1.2.3", "1.3.0", "minor"),
        ("5.5.4", "5.6.2", "minor"),
        ("1.2.3", "1.2.4", "patch"),
        ("128.0.3", "128.0.4", "patch"),
        ("1.2.3.1", "1.2.3.2", "patch"),
        ("8.5.0-2ubuntu10.4", "8.5.0-2ubuntu10.6", "patch"),
        ("v0.10.1", "v0.10.2", "patch"),
        ("1.2", "1.2.1", "patch"),
        ("1.2", "1.3", "minor"),
        ("1.2.3", "1.2.3", None),
        ("1.2", "1.2.0", None),
        ("latest", "main", None),
        ("", "1.0.0", None),
        ("1.0.0", "", None),
    ],
)
def test_classify_bump(current: str, latest: str, expected: str | None) -> None:
    assert classify_bump(current, latest) == expected


def test_initial_layout_sorting_and_signals(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)
    page.load(_sample_choices())

    view = page.findChild(QTableView, "updates_view")
    assert view is not None
    assert view is page.updates_view
    assert view.isSortingEnabled()
    header = view.horizontalHeader()
    assert header.sortIndicatorSection() == 0
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    assert [r.name for r in page.updates_proxy.visible_rows()] == [
        "bat",
        "curl",
        "firefox",
        "nightly-tool",
        "typescript",
    ]

    with qtbot.waitSignal(page.check_requested, timeout=1000):
        page.check_button.click()
    with qtbot.waitSignal(page.upgrade_requested, timeout=1000):
        page.upgrade_button.click()


def test_version_manager_and_search_filters_and_meta_texts(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)

    assert page.count_label.text() == "0 updates available"
    assert page.selected_label.text() == "0 selected"

    page.load(_sample_choices())
    assert page.count_label.text() == "5 updates available"
    assert page.selected_label.text() == "0 selected"

    search = page.findChild(QLineEdit, "updates_search")
    manager = page.findChild(QComboBox, "updates_manager")
    kind = page.findChild(QComboBox, "updates_kind")
    assert search is not None and manager is not None and kind is not None

    # Version bump filters (unparsable row only appears under "All versions").
    kind.setCurrentIndex(kind.findData("major"))
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["curl"]
    assert page.count_label.text() == "1 of 5 updates"

    kind.setCurrentIndex(kind.findData("minor"))
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["typescript"]
    assert page.count_label.text() == "1 of 5 updates"

    kind.setCurrentIndex(kind.findData("patch"))
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["bat", "firefox"]
    assert page.count_label.text() == "2 of 5 updates"

    # Combine version filter + manager filter.
    manager.setCurrentIndex(manager.findData("flatpak"))
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["firefox"]
    assert page.count_label.text() == "1 of 5 updates"

    # Clear bump filter, keep manager filter; reload preserves valid manager selection.
    kind.setCurrentIndex(kind.findData(None))
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["firefox"]
    page.load(_sample_choices())
    assert manager.currentData() == "flatpak"
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["firefox"]

    # Reload without that manager resets to "All managers".
    page.load([_choice("bat", "cargo", "0.24.0", "0.24.1")])
    assert manager.currentData() is None
    assert page.count_label.text() == "1 update available"

    # Search filter.
    page.load(_sample_choices())
    search.setText("fire")
    assert [r.name for r in page.updates_proxy.visible_rows()] == ["firefox"]
    assert page.count_label.text() == "1 of 5 updates"
    search.clear()
    assert page.count_label.text() == "5 updates available"


def test_select_all_label_and_state(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)
    assert page.select_all_button.text() == "Select all"
    assert not page.select_all_button.isEnabled()

    page.load(_sample_choices())
    select_all = page.findChild(QPushButton, "select_all")
    assert select_all is not None
    assert select_all is page.select_all_button
    assert select_all.isEnabled()
    assert select_all.text() == "Select all"

    select_all.click()
    assert len(page.checked_choices()) == 5
    assert page.selected_label.text() == "5 selected"
    assert select_all.text() == "Select none"

    # Unchecking one switches back to "Select all".
    _check_row(page, 0, checked=False)
    assert len(page.checked_choices()) == 4
    assert page.selected_label.text() == "4 selected"
    assert select_all.text() == "Select all"

    # Clicking "Select all" checks the remaining row; clicking "Select none" clears all.
    select_all.click()
    assert len(page.checked_choices()) == 5
    assert select_all.text() == "Select none"

    select_all.click()
    assert page.checked_choices() == []
    assert page.selected_label.text() == "0 selected"
    assert select_all.text() == "Select all"


def test_queue_panel_hero_cards_and_upgrade_button_text(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)
    page.load(_sample_choices())

    # 0 selected: hero shows empty message, queue section hidden, upgrade button enabled!
    assert page.queue_hero.title.text() == "Nothing selected"
    assert page.queue_hero.subtitle.text() == "Check updates to add them to the queue."
    assert page.queue_cards == []
    assert page._queue_section.isHidden()
    assert page.upgrade_button.text() == "Update packages"
    assert page.upgrade_button.isEnabled()

    # 1 selected: singular package & manager copy.
    _check_row(page, 0)  # typescript (npm, 5.5.4 -> 5.6.2)
    assert page.queue_hero.title.text() == "1 selected"
    assert page.queue_hero.subtitle.text() == "Ready to update across 1 manager"
    assert not page._queue_section.isHidden()
    assert len(page.queue_cards) == 1
    assert _card_texts(page) == [["typescript", "npm", "5.5.4", "5.6.2"]]
    assert page.upgrade_button.text() == "Update 1 package"
    assert page.upgrade_button.isEnabled()

    # 2 selected across 2 managers: cards are in table order (bat before typescript),
    # while checked_choices() returns model order (typescript before bat).
    _check_row(page, 2)  # bat (cargo, 0.24.0 -> 0.24.1)
    assert page.queue_hero.title.text() == "2 selected"
    assert page.queue_hero.subtitle.text() == "Ready to update across 2 managers"
    assert len(page.queue_cards) == 2
    assert _card_texts(page) == [
        ["bat", "cargo", "0.24.0", "0.24.1"],
        ["typescript", "npm", "5.5.4", "5.6.2"],
    ]
    assert [c.name for c in page.checked_choices()] == ["typescript", "bat"]
    assert page.upgrade_button.text() == "Update 2 packages"

    # Unchecking both restores the empty state.
    _check_row(page, 0, checked=False)
    _check_row(page, 2, checked=False)
    assert page.queue_hero.title.text() == "Nothing selected"
    assert page.queue_cards == []
    assert page._queue_section.isHidden()
    assert page.upgrade_button.text() == "Update packages"
    assert page.upgrade_button.isEnabled()


def test_checked_choices_preserves_model_order(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)
    choices = [
        _choice("zeta", "npm", "1.0.0", "2.0.0"),
        _choice("alpha", "apt", "1.0.0", "1.1.0"),
        _choice("middle", "cargo", "1.0.0", "1.0.1"),
    ]
    page.load(choices)

    # Check out of order: row 2, then row 0.
    _check_row(page, 2)
    _check_row(page, 0)
    assert [c.name for c in page.checked_choices()] == ["zeta", "middle"]
    # Table is sorted ascending, so queue cards show middle before zeta.
    assert [texts[0] for texts in _card_texts(page)] == ["middle", "zeta"]


def test_set_busy_disables_upgrade_button_with_tooltip(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)
    assert page.upgrade_button.isEnabled()
    assert page.upgrade_button.toolTip() == ""

    page.set_busy(True, "Wait: upgrade is still running")
    assert not page.upgrade_button.isEnabled()
    assert page.upgrade_button.toolTip() == "Wait: upgrade is still running"

    page.set_busy(False, "")
    assert page.upgrade_button.isEnabled()
    assert page.upgrade_button.toolTip() == ""


def test_space_toggles_current_row(qtbot) -> None:
    page = UpdatesPage()
    qtbot.addWidget(page)
    page.load(_sample_choices())

    # Proxy row 0 is "bat" (sorted ascending); focus column 2 to verify whole-row Space.
    page.updates_view.setCurrentIndex(page.updates_proxy.index(0, 2))
    qtbot.keyClick(page.updates_view, Qt.Key.Key_Space)
    assert [c.name for c in page.checked_choices()] == ["bat"]

    qtbot.keyClick(page.updates_view, Qt.Key.Key_Space)
    assert page.checked_choices() == []


def test_queue_scroll_caps_height_at_five_cards_and_follows_density(qtbot, monkeypatch) -> None:
    # Use a local ThemeManager so emitting `changed` does not trigger leaked closures
    # registered on the global singleton by table.configure_table in earlier tests.
    tm = ThemeManager()
    monkeypatch.setattr("overpkg.gui.pages.updates.theme_manager", lambda: tm)

    page = UpdatesPage()
    qtbot.addWidget(page)
    choices = [_choice(f"pkg-{i}", "cargo", "1.0.0", f"1.0.{i + 1}") for i in range(7)]
    page.load(choices)

    for i in range(5):
        _check_row(page, i)
    height_five = page.queue_scroll.height()
    assert height_five > 0

    _check_row(page, 5)
    _check_row(page, 6)
    assert len(page.queue_cards) == 7
    assert page.queue_scroll.height() == height_five

    tm.set_compact(True)
    assert page.queue_scroll.height() < height_five
