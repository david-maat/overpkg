from typer.testing import CliRunner

from overpkg.cli import frontends
from overpkg.cli.app import app


def test_missing_extra_prints_install_hint(monkeypatch):
    monkeypatch.setattr(frontends, "find_spec", lambda _name: None)
    for cmd in ("tui", "gui"):
        result = CliRunner().invoke(app, [cmd])
        assert result.exit_code == 1
        assert f"pip install 'overpkg[{cmd}]'" in result.output


def test_commands_are_listed():
    result = CliRunner().invoke(app, ["--help"])
    assert "tui" in result.output and "gui" in result.output
