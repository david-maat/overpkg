from typer.testing import CliRunner

from overpkg.cli import frontends
from overpkg.cli.app import app


def test_missing_extra_prints_install_hint(monkeypatch):
    monkeypatch.setattr(frontends, "find_spec", lambda _name: None)
    monkeypatch.setattr(frontends, "_installed_by_apt", lambda: False)
    for cmd in ("tui", "gui"):
        result = CliRunner().invoke(app, [cmd])
        assert result.exit_code == 1
        assert f"pip install 'overpkg[{cmd}]'" in result.output


def test_missing_extra_suggests_apt_packages_for_deb_install(monkeypatch):
    monkeypatch.setattr(frontends, "find_spec", lambda _name: None)
    monkeypatch.setattr(frontends, "_installed_by_apt", lambda: True)
    tui = CliRunner().invoke(app, ["tui"])
    assert tui.exit_code == 1
    assert "sudo apt install python3-textual" in tui.output
    gui = CliRunner().invoke(app, ["gui"])
    assert "sudo apt install python3-pyside6.qtwidgets python3-pyside6.qtsvg" in gui.output


def test_gui_hint_when_only_some_qt_modules_are_installed(monkeypatch):
    for missing in ("PySide6.QtWidgets", "PySide6.QtSvg"):
        monkeypatch.setattr(
            frontends, "find_spec", lambda name, missing=missing: None if name == missing else name
        )
        result = CliRunner().invoke(app, ["gui"])
        assert result.exit_code == 1
        assert "needs the gui extra" in result.output


def test_commands_are_listed():
    result = CliRunner().invoke(app, ["--help"])
    assert "tui" in result.output and "gui" in result.output
