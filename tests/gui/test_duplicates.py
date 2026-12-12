"""Tests for the Duplicate packages page."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QComboBox, QFrame, QLabel, QLineEdit, QPushButton

from overpkg.gui.pages.duplicates import DuplicatesPage, _GroupCard
from overpkg.gui.theme import theme_manager
from overpkg.gui.widgets import Badge
from overpkg.views.rows import CopyRow, DupeRow


def _copy(
    path: str,
    manager: str | None = "apt",
    package: str | None = "jq",
    version: str | None = "1.7.1",
    *,
    target: str | None = None,
) -> CopyRow:
    return CopyRow(path, target or path, manager, package, version)


def _sample_dupes() -> list[DupeRow]:
    jq = DupeRow(
        "jq",
        _copy("/home/linuxbrew/.linuxbrew/bin/jq", "brew", "jq", "1.7.1"),
        (_copy("/usr/bin/jq", "apt", "jq", "1.7.1"),),
    )
    rg = DupeRow(
        "rg",
        _copy("/home/user/.cargo/bin/rg", "cargo", "ripgrep", "14.1.0"),
        (
            _copy(
                "/usr/bin/rg",
                "apt",
                "ripgrep",
                "13.0.0",
                target="/usr/lib/ripgrep/rg",
            ),
            _copy("/usr/local/bin/rg", None, None, None),
        ),
    )
    fd = DupeRow(
        "fd",
        _copy("/usr/local/bin/fd", None, None, None),
        (_copy("/usr/bin/fd", "apt", "fd-find", "9.0.0"),),
    )
    return [jq, rg, fd]


def _make_page(qtbot) -> DuplicatesPage:
    page = DuplicatesPage()
    qtbot.addWidget(page)
    page.resize(1100, 800)
    page.show()
    return page


def _card_row_texts(row_widget) -> list[str]:
    return [lbl.text() for lbl in row_widget.findChildren(QLabel)]


def test_cards_order_winner_first_and_badges(qtbot) -> None:
    page = _make_page(qtbot)
    dupes = _sample_dupes()
    page.load(dupes)

    assert [c.dupe.command for c in page._cards] == ["jq", "rg", "fd"]
    assert page.meta_counts.text() == "3 groups · 7 installations"
    assert page.meta_grouping.text() == "Grouped by command"

    # First card (jq): winner brew row is first and carries "First on PATH", shadowed apt second.
    jq_card = page._cards[0]
    assert len(jq_card.copy_rows) == 2
    winner_texts = _card_row_texts(jq_card.copy_rows[0])
    shadowed_texts = _card_row_texts(jq_card.copy_rows[1])
    assert "brew" in winner_texts
    assert "/home/linuxbrew/.linuxbrew/bin/jq" in winner_texts
    assert "First on PATH" in winner_texts
    assert "apt" in shadowed_texts
    assert "/usr/bin/jq" in shadowed_texts
    assert "First on PATH" not in shadowed_texts
    assert jq_card.count_badge.text() == "2 installs"

    # Second card (rg): 3 copies, symlink tooltip shows target, unowned copy shows "unowned" + "—".
    rg_card = page._cards[1]
    assert rg_card.count_badge.text() == "3 installs"
    assert len(rg_card.copy_rows) == 3
    apt_path_labels = [
        lbl for lbl in rg_card.copy_rows[1].findChildren(QLabel) if lbl.text() == "/usr/bin/rg"
    ]
    assert len(apt_path_labels) == 1
    assert "/usr/bin/rg" in apt_path_labels[0].toolTip()
    assert "/usr/lib/ripgrep/rg" in apt_path_labels[0].toolTip()

    unowned_texts = _card_row_texts(rg_card.copy_rows[2])
    assert "unowned" in unowned_texts
    assert "—" in unowned_texts


def test_group_subtitle_distinct_packages_and_unowned(qtbot) -> None:
    page = _make_page(qtbot)
    owned_multi = DupeRow(
        "node",
        _copy("/home/user/.nvm/node", "mise", "node", "22.0.0"),
        (
            _copy("/usr/bin/node", "apt", "nodejs", "18.19.1"),
            _copy("/opt/node/bin/node", "brew", "node", "22.0.0"),
        ),
    )
    all_unowned = DupeRow(
        "tool",
        _copy("/usr/local/bin/tool", None, None, None),
        (_copy("/opt/bin/tool", None, None, None),),
    )
    page.load([owned_multi, all_unowned])

    subtitles = [
        lbl.text()
        for card in page._cards
        for lbl in card.heading.findChildren(QLabel)
        if lbl.property("role") == "row-subtitle"
    ]
    assert subtitles == ["node, nodejs", "Unowned files"]


def test_search_and_manager_filtering_and_meta_counts(qtbot) -> None:
    page = _make_page(qtbot)
    page.load(_sample_dupes())

    search = page.findChild(QLineEdit, "dupes_search")
    manager = page.findChild(QComboBox, "dupes_manager")
    assert search is not None
    assert manager is not None

    # Manager dropdown has All managers + every non-None manager sorted.
    items = [(manager.itemText(i), manager.itemData(i)) for i in range(manager.count())]
    assert items == [
        ("All managers", None),
        ("apt", "apt"),
        ("brew", "brew"),
        ("cargo", "cargo"),
    ]

    # Search by package name (case-insensitive)
    search.setText("RIPGREP")
    assert [c.dupe.command for c in page._cards] == ["rg"]
    assert page.meta_counts.text() == "1 group · 3 installations"

    # Search by path
    search.setText("linuxbrew")
    assert [c.dupe.command for c in page._cards] == ["jq"]
    assert page.meta_counts.text() == "1 group · 2 installations"

    # Search by command
    search.setText("FD")
    assert [c.dupe.command for c in page._cards] == ["fd"]
    assert page.meta_counts.text() == "1 group · 2 installations"

    # Search with no match hides panel and updates counts
    search.setText("nonexistent")
    assert page._cards == []
    assert page.meta_counts.text() == "0 groups · 0 installations"
    assert not page.panel.isVisible()

    # Clear search, filter by manager
    search.clear()
    manager.setCurrentIndex(manager.findData("cargo"))
    assert [c.dupe.command for c in page._cards] == ["rg"]
    assert page.meta_counts.text() == "1 group · 3 installations"

    # Reload keeps valid manager selection
    page.load(_sample_dupes())
    assert manager.currentData() == "cargo"
    assert [c.dupe.command for c in page._cards] == ["rg"]

    # Reload without that manager resets to All managers
    page.load([_sample_dupes()[0]])
    assert manager.currentData() is None
    assert [c.dupe.command for c in page._cards] == ["jq"]


def test_selection_and_panel_content_variants(qtbot) -> None:
    page = _make_page(qtbot)
    page.load(_sample_dupes())

    # First group is auto-selected after load (same version installed 2 times)
    assert page.selected_command == "jq"
    assert page.panel.isVisible()
    assert page._cards[0].property("selected") is True
    assert page._cards[1].property("selected") is False
    assert page.hero.title.text() == "jq"
    assert page.hero.subtitle.text() == "Same version installed 2 times"
    assert page.callout.title.text() == "brew is first on PATH"
    assert "/home/linuxbrew/.linuxbrew/bin/jq" in page.callout.body.text()
    assert page.leave_note.text() == "You can leave both copies installed."

    subcards = [f for f in page.panel.findChildren(QFrame) if f.property("role") == "subcard"]
    assert len(subcards) == 2
    first_badges = [b.text() for b in subcards[0].findChildren(Badge)]
    second_badges = [b.text() for b in subcards[1].findChildren(Badge)]
    assert first_badges == ["brew", "Active"]
    assert second_badges == ["apt", "Shadowed"]

    # Click second card (rg: 3 copies, different versions)
    qtbot.mouseClick(page._cards[1], Qt.MouseButton.LeftButton)
    assert page.selected_command == "rg"
    assert page._cards[0].property("selected") is False
    assert page._cards[1].property("selected") is True
    assert page.hero.title.text() == "rg"
    assert page.hero.subtitle.text() == "3 copies, different versions"
    assert page.callout.title.text() == "cargo is first on PATH"
    assert page.leave_note.text() == "You can leave all copies installed."

    # select() third group (fd: unowned winner)
    page.select("fd")
    assert page.selected_command == "fd"
    assert page.hero.title.text() == "fd"
    assert page.hero.subtitle.text() == "2 copies, different versions"
    assert page.callout.title.text() == "An unowned file is first on PATH"
    assert "Running fd in your shell uses /usr/local/bin/fd." in page.callout.body.text()

    # Unknown command is ignored
    page.select("does-not-exist")
    assert page.selected_command == "fd"


def test_select_clears_filter_when_target_is_hidden(qtbot) -> None:
    page = _make_page(qtbot)
    page.load(_sample_dupes())

    search = page.findChild(QLineEdit, "dupes_search")
    assert search is not None
    search.setText("jq")
    assert [c.dupe.command for c in page._cards] == ["jq"]

    page.select("fd")
    assert search.text() == ""
    assert page.selected_command == "fd"
    assert page.panel.isVisible()


def test_migrate_button_prefers_shadowed_and_handles_disabled(qtbot) -> None:
    page = _make_page(qtbot)
    dupes = _sample_dupes()

    # Both winner (cargo, ripgrep) and shadowed (apt, ripgrep) are migratable -> prefer shadowed!
    page.load(dupes, migratable={("cargo", "ripgrep"), ("apt", "ripgrep"), ("brew", "jq")})

    emitted: list[tuple[str, str]] = []
    page.migrate_requested.connect(lambda mgr, pkg: emitted.append((mgr, pkg)))

    # jq: only winner (brew, jq) is migratable -> falls back to winner
    assert page.selected_command == "jq"
    assert page.migrate_button.isEnabled()
    assert page.migrate_button.toolTip() == ""
    page.migrate_button.click()
    assert emitted == [("brew", "jq")]

    # rg: shadowed (apt, ripgrep) preferred over winner (cargo, ripgrep)
    page.select("rg")
    assert page.migrate_button.isEnabled()
    page.migrate_button.click()
    assert emitted == [("brew", "jq"), ("apt", "ripgrep")]

    # fd: no copy is in migratable -> disabled with tooltip
    page.select("fd")
    assert not page.migrate_button.isEnabled()
    assert page.migrate_button.toolTip() == "No curated migration covers fd"


def test_close_panel_and_reselect(qtbot) -> None:
    page = _make_page(qtbot)
    page.load(_sample_dupes())
    assert page.panel.isVisible()

    close_btn = page.panel.findChild(QPushButton, "panel_close")
    assert close_btn is not None
    close_btn.click()

    assert not page.panel.isVisible()
    assert page.selected_command is None
    assert all(card.property("selected") is False for card in page._cards)

    # Clicking a card re-opens the panel
    qtbot.mouseClick(page._cards[1], Qt.MouseButton.LeftButton)
    assert page.panel.isVisible()
    assert page.selected_command == "rg"
    assert page._cards[1].property("selected") is True


def test_selection_kept_across_load(qtbot) -> None:
    page = _make_page(qtbot)
    dupes = _sample_dupes()
    page.load(dupes)
    page.select("rg")
    assert page.selected_command == "rg"

    # Reload containing rg keeps rg selected
    page.load(dupes)
    assert page.selected_command == "rg"
    assert page._cards[1].property("selected") is True

    # Reload without rg falls back to the first group
    page.load([dupes[0], dupes[2]])
    assert page.selected_command == "jq"
    assert page._cards[0].property("selected") is True


def test_empty_state_and_rescan_signal(qtbot) -> None:
    page = _make_page(qtbot)
    page.load([])

    assert page._cards == []
    assert not page.panel.isVisible()
    assert page.meta_counts.text() == "0 groups · 0 installations"
    empty_cards = [f for f in page.scroll_area.findChildren(QFrame) if f.property("role") == "card"]
    assert len(empty_cards) == 1
    assert any(
        lbl.text() == "No command is shadowed on your PATH."
        for lbl in empty_cards[0].findChildren(QLabel)
    )

    rescans: list[bool] = []
    page.rescan_requested.connect(lambda: rescans.append(True))
    page.rescan_button.click()
    assert rescans == [True]


def test_density_changes_card_row_heights(qtbot) -> None:
    tm = theme_manager()
    was_compact = tm.compact
    try:
        tm.set_compact(False)
        page = _make_page(qtbot)
        page.load(_sample_dupes())
        card = page._cards[0]
        assert card.heading.height() == _GroupCard.HEADING_HEIGHT
        assert card.copy_rows[0].height() == _GroupCard.ROW_HEIGHT

        tm.set_compact(True)
        assert card.heading.height() == _GroupCard.HEADING_COMPACT
        assert card.copy_rows[0].height() == _GroupCard.ROW_COMPACT
    finally:
        tm.set_compact(was_compact)


def test_slash_shortcut_focuses_search(qtbot) -> None:
    page = _make_page(qtbot)
    page.load(_sample_dupes())
    search = page.findChild(QLineEdit, "dupes_search")
    assert search is not None
    shortcuts = [s for s in page.findChildren(QShortcut) if s.key() == QKeySequence("/")]
    assert len(shortcuts) == 1
    assert shortcuts[0].context() == Qt.ShortcutContext.WidgetWithChildrenShortcut
    search.setText("jq")
    page.rescan_button.setFocus()
    shortcuts[0].activated.emit()
    assert search.selectedText() == "jq"
