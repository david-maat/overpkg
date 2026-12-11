import json

from typer.testing import CliRunner

from overpkg.cli.app import app

runner = CliRunner()


def test_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.startswith("overpkg ")


def test_adapters_json():
    result = runner.invoke(app, ["adapters", "--json"])
    assert result.exit_code == 0
    assert {"apt", "npm"} <= {r["id"] for r in json.loads(result.stdout)}


def test_unknown_manager_is_an_error():
    result = runner.invoke(app, ["outdated", "-m", "nope"])
    assert result.exit_code == 2
    assert "unknown manager" in result.stderr


def test_outdated_with_failures_is_not_reported_as_up_to_date(monkeypatch):
    from overpkg.cli import app as cli
    from overpkg.core.service import Service
    from tests.fakes import BrokenOutdatedAdapter, RecordingRunner, pkg

    monkeypatch.setattr(
        cli,
        "Service",
        lambda: Service([BrokenOutdatedAdapter("pipx", [pkg("x", "pipx")], {})], RecordingRunner()),
    )
    result = runner.invoke(app, ["outdated"])
    assert result.exit_code == 1
    assert "Everything is up to date" not in result.stdout
    assert "registry down" in result.stderr
