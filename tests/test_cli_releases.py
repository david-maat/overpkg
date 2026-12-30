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
    monkeypatch.setattr(cli, "Service", lambda: fake)
    return fake


def run(*args: str, code: int = 0):
    result = runner.invoke(app, ["releases", *args])
    assert result.exit_code == code, result.output
    return result


def test_list(svc: FakeService) -> None:
    lines = run("list").stdout.splitlines()
    assert lines[0].split() == ["cli/cli", "2.80.0", "v2.82.0", "(2026-12-01)", "2", "new"]
    assert "Up to date" in lines[1]
    assert ("releases", False) in svc.calls
    run("list", "--refresh")
    assert svc.calls[-1] == ("releases", True)


def test_list_json_and_failures(svc: FakeService) -> None:
    svc.releases_result = replace(
        svc.releases_result, failures=(AdapterFailure("github", "offline"),)
    )
    data = json.loads(run("list", "--json", code=1).stdout)
    assert [r["repo"] for r in data["releases"]] == ["cli/cli", "sharkdp/fd"]
    assert [n["tag"] for n in data["releases"][0]["new"]] == ["v2.82.0", "v2.81.0"]
    assert data["failures"] == [{"manager": "github", "error": "offline"}]
    assert "warning: github: offline" in run("list", code=1).stderr


def test_list_empty(svc: FakeService) -> None:
    svc.releases_result = replace(svc.releases_result, statuses=())
    assert "Nothing is watched" in run("list").stdout


def test_detect(svc: FakeService) -> None:
    out = run("detect").stdout
    assert "junegunn/fzf" in out and "Go build information" in out
    assert "watch_release" not in svc.called()
    data = json.loads(run("detect", "--add", "--json").stdout)
    assert data["added"] == ["junegunn/fzf"]
    assert "Found nothing new" in run("detect").stdout


def test_detect_add_reports_failures(svc: FakeService) -> None:
    svc.fail_watch = ValueError("junegunn/fzf: offline")
    assert "junegunn/fzf: offline" in run("detect", "--add", code=1).stderr


def test_add(svc: FakeService) -> None:
    assert "Watching o/r: Up to date with v1.0." in run("add", "o/r", "-V", "1.0", "--pre").stdout
    assert svc.calls[-1] == ("watch_release", ("o/r", "1.0", True))
    assert "installed version is unknown" in run("add", "o/r2").stdout
    svc.fail_watch = ValueError("o/x: repository not found (or private)")
    assert "error: o/x: repository not found" in run("add", "o/x", code=1).stderr


def test_set_and_remove(svc: FakeService) -> None:
    assert json.loads(run("set", "cli/cli", "2.82.0", "--json").stdout)["status"] == "ok"
    assert "Stopped watching cli/cli" in run("remove", "cli/cli").stdout
    assert svc.calls[-1] == ("unwatch_release", "cli/cli")


def test_log(svc: FakeService) -> None:
    out = run("log").stdout
    assert "# cli/cli: 2 new releases since 2.80.0" in out
    assert "Notes for v2.82.0" in out and "sharkdp/fd" not in out
    assert "Notes for v2.81.0" not in run("log", "cli", "-n", "1").stdout
    assert "Up to date with v10.0.0" in run("log", "https://github.com/sharkdp/fd").stdout
    assert "is not watched" in run("log", "nope", code=1).stderr
    data = json.loads(run("log", "--json").stdout)
    assert "Notes for v2.82.0" in data["releases"][0]["new"][0]["body"]


def test_log_without_new_releases(svc: FakeService) -> None:
    svc.releases_result = replace(svc.releases_result, statuses=())
    assert "No new releases." in run("log").stdout
