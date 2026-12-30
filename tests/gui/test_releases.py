"""Tests for the GitHub releases page."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets")

from collections.abc import Callable, Iterator

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from overpkg.core.models import AdapterFailure, ReleaseReport
from overpkg.gui.pages.releases import ReleasesPage, WatchDialog, WatchRequest
from overpkg.gui.window import MainWindow
from overpkg.gui.worker import AsyncRunner
from tests.fakes import FakeService, release_status, sample_inventory


@pytest.fixture
def make_page(qtbot) -> Iterator[Callable[..., tuple[ReleasesPage, FakeService]]]:
    runners: list[AsyncRunner] = []

    def build(fake: FakeService | None = None) -> tuple[ReleasesPage, FakeService]:
        service = fake or FakeService()
        runner = AsyncRunner()
        runners.append(runner)
        page = ReleasesPage(service, runner)
        qtbot.addWidget(page)
        page.show()
        page.load(sample_inventory())
        qtbot.waitUntil(lambda: not runner.busy, timeout=3000)
        return page, service

    yield build
    for runner in runners:
        runner.shutdown()


def repos(page: ReleasesPage) -> list[str]:
    return [r.repo for r in page.proxy.visible_rows()]


def select(page: ReleasesPage, repo: str) -> None:
    page.view.selectRow(repos(page).index(repo))


def idle(qtbot, page: ReleasesPage) -> None:
    qtbot.waitUntil(lambda: not page.runner.busy, timeout=3000)


def test_load_selects_the_first_and_shows_its_changelog(make_page) -> None:
    page, _ = make_page()
    assert repos(page) == ["cli/cli", "sharkdp/fd", "junegunn/fzf"]
    assert page.count_label.text() == "2 watched · 1 with new releases · 1 detected"
    assert page.hero.title.text() == "cli"
    assert page.hero.subtitle.text() == "2 new releases since 2.80.0"
    text = page.changelog.toPlainText()
    assert text.index("v2.82.0") < text.index("Notes for v2.82.0") < text.index("v2.81.0")
    assert page.version_button.isVisible() and page.unwatch_button.isVisible()
    assert not page.watch_button.isVisible()


def test_actions_match_the_kind_of_row(make_page) -> None:
    page, _ = make_page()
    select(page, "sharkdp/fd")  # its version is read from apt
    assert not page.version_button.isVisible()
    assert page.kv_source.value.text() == "apt"
    select(page, "junegunn/fzf")
    assert page.watch_button.isVisible()
    assert not page.unwatch_button.isVisible() and not page.changelog.isVisible()


def test_filters(make_page) -> None:
    page, _ = make_page()
    page.status_combo.setCurrentIndex(page.status_combo.findData("detected"))
    assert repos(page) == ["junegunn/fzf"]
    assert page.hero.title.text() == "fzf"
    page.status_combo.setCurrentIndex(0)
    page.search_field.edit.setText("shark")
    assert repos(page) == ["sharkdp/fd"]
    page.search_field.edit.setText("zzz")
    assert page.hero.title.text() == "No repository selected"


def test_watch_detected(qtbot, make_page) -> None:
    page, fake = make_page()
    select(page, "junegunn/fzf")
    page.watch_button.click()
    idle(qtbot, page)
    assert ("watch_release", ("junegunn/fzf", None, False)) in fake.calls
    assert page.hero.title.text() == "fzf"
    assert page.unwatch_button.isVisible()


def test_add_repository(qtbot, make_page) -> None:
    page, fake = make_page()
    page.ask_repository = lambda _p: None
    page.add_button.click()
    assert "watch_release" not in fake.called()
    page.ask_repository = lambda _p: WatchRequest("o/r", "1.0", True)
    page.add_button.click()
    idle(qtbot, page)
    assert ("watch_release", ("o/r", "1.0", True)) in fake.calls
    assert "o/r" in repos(page)


def test_failed_add_is_reported_and_unlocks(qtbot, make_page) -> None:
    page, _ = make_page(FakeService(fail_watch=ValueError("o/r: not found")))
    messages: list[str] = []
    page.status_message.connect(messages.append)
    page.ask_repository = lambda _p: WatchRequest("o/r", None, False)
    page.add_button.click()
    idle(qtbot, page)
    assert messages == ["Error: o/r: not found"]
    assert page.panel.isEnabled() and page.add_button.isEnabled()


def test_set_version_and_unwatch(qtbot, make_page) -> None:
    page, fake = make_page()
    counts: list[int] = []
    page.counted.connect(counts.append)
    page.ask_version = lambda _p, row: row.latest
    page.version_button.click()
    idle(qtbot, page)
    assert ("set_release_version", ("cli/cli", "v2.82.0")) in fake.calls
    assert counts == [0]
    page.unwatch_button.click()
    idle(qtbot, page)
    assert "cli/cli" not in repos(page)


def test_check_now_skips_the_cache(qtbot, make_page) -> None:
    page, fake = make_page()
    page.check_button.click()
    idle(qtbot, page)
    assert [arg for name, arg in fake.calls if name == "releases"] == [False, True]
    assert page.check_button.isEnabled()


def test_changelog_is_inert(make_page, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    page, _ = make_page()
    page.changelog.show_markdown("<b>raw</b> ![x](file:///etc/passwd) [link](https://x.y)")
    assert page.changelog.loadResource(2, QUrl("file:///etc/passwd")) is None
    page.changelog.anchorClicked.emit(QUrl("file:///etc/passwd"))
    page.changelog.anchorClicked.emit(QUrl("https://x.y"))
    assert opened == ["https://x.y"]


def test_watch_dialog(qtbot) -> None:
    dialog = WatchDialog()
    qtbot.addWidget(dialog)
    dialog.repo.setText(" o/r ")
    dialog.prereleases.setChecked(True)
    assert dialog.request() == WatchRequest("o/r", None, True)


def test_window_shows_count_and_failures(qtbot) -> None:
    status = release_status("o/r", "1", ["v2", "v1"], 1)
    fake = FakeService(
        releases_result=ReleaseReport((status,), (AdapterFailure("github", "o/x: offline"),))
    )
    window = MainWindow(lambda _sink: fake)
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: "offline" in window.statusBar().currentMessage(), timeout=3000)
    assert "4 packages" in window.statusBar().currentMessage()
    assert window.sidebar.buttons["releases"].count.text() == "1"
    window.show_page("releases")
    assert window.current_page() == "releases"
    window.close()


def test_failed_load_does_not_break_the_window(qtbot) -> None:
    window = MainWindow(lambda _sink: FakeService(fail_releases=RuntimeError("db locked")))
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: "db locked" in window.statusBar().currentMessage(), timeout=3000)
    assert window.packages_model.rowCount() == 4
    assert window.releases_page.check_button.isEnabled()
    window.close()
