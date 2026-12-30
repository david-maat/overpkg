from __future__ import annotations

import json
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from overpkg.cli import releases as cli
from overpkg.cli.app import app
from overpkg.core.models import AdapterFailure, Inventory
from tests.fakes import FakeService

runner = CliRunner()


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch) -> FakeService:
    fake = FakeService(inventory_result=Inventory(()))
    monkeypatch.setattr(cli, "Service", lambda **_kwargs: fake)
    return fake


def run(*args: str, code: int = 0):
    result = runner.invoke(app, ["releases", *args])
    assert result.exit_code == code, result.output
    return result


def test_list(svc: FakeService) -> None:
    lines = run("list").stdout.splitlines()
    assert lines[0].split() == ["cli/cli", "2.80.0", "v2.82.0", "(2026-12-01)", "2", "new"]
    assert "Up to date" in lines[2]
    assert "Ignored: sharkdp/bat" in lines
    assert ("releases", False) in svc.calls
    run("list", "--refresh")
    assert svc.calls[-1] == ("releases", True)


def test_list_json_and_failures(svc: FakeService) -> None:
    svc.releases_result = replace(
        svc.releases_result, failures=(AdapterFailure("github", "offline"),)
    )
    data = json.loads(run("list", "--json", code=1).stdout)
    assert [r["repo"] for r in data["releases"]] == ["cli/cli", "junegunn/fzf", "sharkdp/fd"]
    assert data["ignored"] == ["sharkdp/bat"]
    assert data["releases"][0]["update"]["actions"] == ["download it", "replace the old one"]
    assert data["releases"][1]["blocked"] == "v0.76.0 has no program for this system"
    assert [n["tag"] for n in data["releases"][0]["new"]] == ["v2.82.0", "v2.81.0"]
    assert data["failures"] == [{"manager": "github", "error": "offline"}]
    assert "warning: github: offline" in run("list", code=1).stderr


def test_list_empty(svc: FakeService) -> None:
    svc.releases_result = replace(svc.releases_result, statuses=())
    assert "No installed software from GitHub" in run("list").stdout


def test_update_one(svc: FakeService) -> None:
    result = run("update", "cli", "--yes")
    assert "cli: 2.80.0 -> v2.82.0" in result.stdout and "✓ cli v2.82.0" in result.stdout
    assert ("update_releases", ["cli/cli"]) in svc.calls
    assert "Nothing to update." in run("update", "cli", "--yes").stdout


def test_update_asks_first(svc: FakeService) -> None:
    assert "download it" in run("update", "cli", "--dry-run").stdout
    assert runner.invoke(app, ["releases", "update", "cli"], input="n\n").exit_code == 1
    assert "update_releases" not in svc.called()
    assert runner.invoke(app, ["releases", "update", "cli"], input="y\n").exit_code == 0
    assert "update_releases" in svc.called()


def test_update_all_reports_what_is_blocked(svc: FakeService) -> None:
    result = run("update", "--all", "--yes")
    assert ("update_releases", ["cli/cli"]) in svc.calls
    assert "note: skipping fzf: v0.76.0 has no program for this system" in result.stderr
    # Asked for by name, it is an error.
    assert "warning: github: fzf: v0.76.0" in run("update", "fzf", "--yes", code=1).stderr


def test_update_json_and_failure(svc: FakeService) -> None:
    svc.fail_update = "offline"
    data = json.loads(run("update", "cli", "--json", "--yes", code=1).stdout)
    assert data["updates"][0]["version"] == "v2.82.0"
    assert data["results"] == [{"repo": "cli/cli", "ok": False, "error": "offline"}]
    assert "✗ cli v2.82.0: offline" in run("update", "cli", "-y", code=1).stdout


@pytest.mark.parametrize("args", [[], ["cli", "--all"], ["cli", "--json"]])
def test_update_usage_errors(svc: FakeService, args: list[str]) -> None:
    run("update", *args, code=2)
    assert svc.calls == []


def test_add(svc: FakeService) -> None:
    assert "Added o/r: Up to date with v1.0." in run("add", "o/r", "-V", "1.0", "--pre").stdout
    assert svc.calls[-1] == ("watch_release", ("o/r", "1.0", True))
    assert "installed version is unknown" in run("add", "o/r2").stdout
    svc.fail_watch = ValueError("o/x: repository not found (or private)")
    assert "error: o/x: repository not found" in run("add", "o/x", code=1).stderr


def test_set_and_remove(svc: FakeService) -> None:
    assert json.loads(run("set", "cli/cli", "2.82.0", "--json").stdout)["status"] == "ok"
    assert "Removed cli/cli" in run("remove", "cli/cli").stdout
    assert svc.calls[-1] == ("unwatch_release", "cli/cli")


def test_log(svc: FakeService) -> None:
    out = run("log").stdout
    assert "# cli/cli: 2 new releases since 2.80.0" in out
    assert "Notes for v2.82.0" in out and "sharkdp/fd" not in out
    assert "Notes for v2.81.0" not in run("log", "cli", "-n", "1").stdout
    assert "Up to date with v10.0.0" in run("log", "https://github.com/sharkdp/fd").stdout
    assert "is not on the release list" in run("log", "nope", code=1).stderr
    data = json.loads(run("log", "--json").stdout)
    assert "Notes for v2.82.0" in data["releases"][0]["new"][0]["body"]


def test_log_without_new_releases(svc: FakeService) -> None:
    svc.releases_result = replace(svc.releases_result, statuses=())
    assert "No new releases." in run("log").stdout
