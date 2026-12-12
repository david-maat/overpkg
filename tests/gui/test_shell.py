"""Tests for the design-system shell: theme, sidebar navigation and the Settings page."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication

from overpkg.gui import theme
from overpkg.gui.pages.settings import SettingsPage, app_settings
from overpkg.gui.theme import DARK, LIGHT, manager_tone, resolve_theme, stylesheet, theme_manager
from overpkg.gui.widgets import Sidebar, machine_description
from overpkg.gui.window import MainWindow
from tests.fakes import FakeService, sample_outdated


@pytest.fixture(autouse=True)
def reset_theme():
    yield
    theme_manager().set_palette(DARK)
    theme_manager().set_compact(False)


def _window(qtbot, settings: QSettings | None = None) -> MainWindow:
    window = MainWindow(
        lambda sink: FakeService(on_event=sink, outdated_result=sample_outdated()),
        settings=settings,
    )
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
    return window


def test_icons_recolour_every_shape(qapp):
    svg = theme.svg_data("status-dot", "#123456").decode()
    assert "#123456" in svg
    assert "#78BA9F" not in svg
    assert not theme.pixmap("box", "#ffffff", 16).isNull()


def test_manager_tones_fall_back_to_neutral():
    assert manager_tone("apt") == "apt"
    assert manager_tone("something-new") == "neutral"
    assert manager_tone(None) == "neutral"
    for palette in (DARK, LIGHT):
        assert palette.tone("unknown") == palette.tones["neutral"]


def test_stylesheet_has_a_rule_per_tone():
    css = stylesheet(DARK)
    for name in DARK.tones:
        assert f'[tone="{name}"]' in css


def test_resolve_theme_choices(qapp):
    assert resolve_theme("dark") is DARK
    assert resolve_theme("light") is LIGHT
    assert resolve_theme("bogus") is DARK
    assert resolve_theme("system") in (DARK, LIGHT)


def test_machine_description_is_short():
    text = machine_description()
    assert text
    assert len(text) <= 40


def test_sidebar_navigation_and_counts(qtbot):
    sidebar = Sidebar()
    qtbot.addWidget(sidebar)
    seen: list[str] = []
    sidebar.navigate.connect(seen.append)
    sidebar.buttons["updates"].click()
    assert seen == ["updates"]
    assert sidebar.buttons["updates"].isChecked()
    assert not sidebar.buttons["installed"].isChecked()
    sidebar.set_count("updates", 12, accent=True)
    assert sidebar.buttons["updates"].count.text() == "12"
    assert sidebar.buttons["updates"].count.property("accent") is True
    sidebar.set_count("updates", None)
    assert not sidebar.buttons["updates"].count.isVisibleTo(sidebar)


def test_window_sidebar_switches_pages(qtbot):
    window = _window(qtbot)
    assert window.current_page() == "installed"
    for key in ("updates", "duplicates", "migrate", "settings", "installed"):
        window.sidebar.buttons[key].click()
        assert window.current_page() == key
        assert window.sidebar.buttons[key].isChecked()


def test_settings_persist_and_apply(qtbot):
    window = _window(qtbot)
    page = window.settings_page
    page.theme_combo.setCurrentIndex(page.theme_combo.findData("light"))
    assert theme_manager().palette is LIGHT
    assert LIGHT.window in window.styleSheet()
    page.density_combo.setCurrentIndex(page.density_combo.findData("compact"))
    assert theme_manager().compact
    page.scan_switch.click()

    stored = app_settings()
    assert stored.value("appearance/theme") == "light"
    assert stored.value("appearance/density") == "compact"
    assert stored.value("inventory/scan_on_launch") in (False, "false")

    reopened = SettingsPage(app_settings())
    qtbot.addWidget(reopened)
    assert reopened.theme == "light"
    assert reopened.compact
    assert not reopened.scan_on_launch
    assert not reopened.scan_switch.isChecked()


def test_scan_on_launch_off_skips_initial_refresh(qtbot):
    settings = app_settings()
    settings.setValue("inventory/scan_on_launch", False)
    holder: list[FakeService] = []

    def factory(sink):
        service = FakeService(on_event=sink, outdated_result=sample_outdated())
        holder.append(service)
        return service

    window = MainWindow(factory, settings=settings)
    qtbot.addWidget(window)
    assert "inventory" not in holder[0].called()
    assert "Rescan" in window.statusBar().currentMessage()
    window.refresh()
    qtbot.waitUntil(lambda: window.packages_model.rowCount() == 4, timeout=3000)


def test_slash_focuses_search(qtbot):
    window = _window(qtbot)
    page = window.installed_page
    shortcuts = [sc for sc in page.findChildren(QShortcut) if sc.key() == QKeySequence("/")]
    assert len(shortcuts) == 1
    assert shortcuts[0].context() == Qt.ShortcutContext.WidgetWithChildrenShortcut
    # Qt's shortcut map needs a really active window, which offscreen test runs don't
    # keep reliably; fire the shortcut itself and check where it puts the focus.
    window.show()
    qtbot.waitExposed(window)
    page.search_edit.setText("abc")
    shortcuts[0].activated.emit()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is page.search_edit, timeout=2000)
    assert page.search_edit.selectedText() == "abc"
