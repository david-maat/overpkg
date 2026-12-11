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
