"""CLI tests for `overpkg upgrade` using fake adapters and a fake root executor."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest
from typer.testing import CliRunner

from overpkg.cli import upgrade as upgrade_cli
from overpkg.cli.app import app
from overpkg.core.adapter import Adapter, Runner
from overpkg.core.models import Installed, SimResult, Update
from overpkg.core.service import Service
from tests.fakes import (
    BrokenOutdatedAdapter,
    FakeRootExecutor,
    MutatingFakeAdapter,
    OutdatedFakeAdapter,
    RecordingRunner,
    pkg,
)

runner = CliRunner()


class _UpgradableFakeAdapter(MutatingFakeAdapter):
    """MutatingFakeAdapter whose installed packages all have an update to 2.0 (unless disabled)."""

    def __init__(
        self,
        id: str,
        pkgs: list[Installed] | None = None,
        *,
        needs_root: bool = False,
        fail: frozenset[str] = frozenset(),
        sim: SimResult | None = None,
        latest: str | None = "2.0",
    ) -> None:
        super().__init__(id, pkgs, needs_root=needs_root, fail=fail, sim=sim)
        self._latest = latest

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        if self._latest is None:
            return []
        return [Update(p, self._latest) for p in pkgs]


def _patch_service(
    monkeypatch: pytest.MonkeyPatch,
    adapters: Sequence[Adapter],
    root: FakeRootExecutor | None = None,
) -> FakeRootExecutor:
    """Monkeypatch `overpkg.cli.upgrade.Service` to return a Service wired to fakes."""
    fake_root = root if root is not None else FakeRootExecutor()
    monkeypatch.setattr(
        upgrade_cli,
        "Service",
        lambda **kw: Service(list(adapters), RecordingRunner(), root=fake_root, **kw),
    )
    return fake_root


def test_no_args_exits_2() -> None:
    result = runner.invoke(app, ["upgrade"])
    assert result.exit_code == 2
    assert "error: name packages to upgrade or pass --all" in result.stderr


def test_names_and_all_together_exits_2() -> None:
    result = runner.invoke(app, ["upgrade", "curl", "--all"])
    assert result.exit_code == 2
    assert "error:" in result.stderr


def test_unknown_manager_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_service(monkeypatch, [_UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])])
    result = runner.invoke(app, ["upgrade", "--all", "-m", "nope"])
    assert result.exit_code == 2
    assert "unknown manager" in result.stderr


def test_all_yes_happy_path_routes_root_and_user_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = _UpgradableFakeAdapter(
        "apt",
        [pkg("curl", "apt")],
        needs_root=True,
        sim=SimResult(ok=True, summary="1 upgraded"),
    )
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    root = _patch_service(monkeypatch, [apt, pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 0
    assert len(root.batches) == 1
    assert [(s.manager, s.name) for s in root.batches[0]] == [("apt", "curl")]
    assert apt.executed == []
    assert [(s.manager, s.name) for s in pipx.executed] == [("pipx", "black")]
    assert "Plan:" in result.stdout
    assert "(root)" in result.stdout
    assert "Some steps need root: you will be asked for your password." in result.stdout
    assert "✓ apt upgrade curl" in result.stdout
    assert "✓ pipx upgrade black" in result.stdout
    assert "→ apt: upgrade curl 2.0" in result.stderr
    assert "→ pipx: upgrade black 2.0" in result.stderr


def test_dry_run_executes_nothing_and_shows_simulation_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apt = _UpgradableFakeAdapter(
        "apt",
        [pkg("curl", "apt")],
        needs_root=True,
        sim=SimResult(
            ok=True, summary="1 upgraded, 1 newly installed", extra_changes=("libcurl4",)
        ),
    )
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    root = _patch_service(monkeypatch, [apt, pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--dry-run"])

    assert result.exit_code == 0
    assert root.batches == []
    assert pipx.executed == []
    assert "apt: 1 upgraded, 1 newly installed" in result.stdout
    assert "      also: libcurl4" in result.stdout


def test_failed_simulation_exits_1_and_executes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apt = _UpgradableFakeAdapter(
        "apt",
        [pkg("curl", "apt")],
        needs_root=True,
        sim=SimResult(ok=False, summary="broken dependencies"),
    )
    root = _patch_service(monkeypatch, [apt])

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 1
    assert root.batches == []
    assert "✗ apt: broken dependencies" in result.stdout
    assert "error: simulation failed; nothing was changed" in result.stderr


def test_confirmation_declined_aborts_without_executing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    root = _patch_service(monkeypatch, [pipx])

    result = runner.invoke(app, ["upgrade", "--all"], input="n\n")

    assert result.exit_code == 1
    assert root.batches == []
    assert pipx.executed == []
    assert "Aborted." in result.stdout


def test_confirmation_accepted_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    _patch_service(monkeypatch, [pipx])

    result = runner.invoke(app, ["upgrade", "--all"], input="y\n")

    assert result.exit_code == 0
    assert [s.name for s in pipx.executed] == ["black"]
    assert "✓ pipx upgrade black" in result.stdout


def test_execution_failure_exits_1_with_mark_and_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apt = _UpgradableFakeAdapter("apt", [pkg("curl", "apt")], needs_root=True)
    pipx = _UpgradableFakeAdapter(
        "pipx",
        [pkg("alpha", "pipx"), pkg("beta", "pipx")],
        fail=frozenset({"alpha"}),
    )
    root = _patch_service(monkeypatch, [apt, pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 1
    assert len(root.batches) == 1
    assert "✓ apt upgrade curl" in result.stdout
    assert "✗ pipx upgrade alpha: boom" in result.stdout
    assert "skipped: pipx beta" in result.stdout


def test_root_execution_failure_falls_back_to_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apt = _UpgradableFakeAdapter(
        "apt",
        [pkg("alpha", "apt"), pkg("beta", "apt")],
        needs_root=True,
    )
    _patch_service(monkeypatch, [apt], root=FakeRootExecutor(fail=frozenset({"alpha"})))

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 1
    assert "✗ apt upgrade alpha: exit 100" in result.stdout
    assert "skipped: apt beta" in result.stdout


def test_name_filtering_selects_requested_and_notes_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx"), pkg("ruff", "pipx")])
    _patch_service(monkeypatch, [pipx])

    result = runner.invoke(app, ["upgrade", "BLACK", "ghost", "--yes"])

    assert result.exit_code == 0
    assert [s.name for s in pipx.executed] == ["black"]
    assert "note: ghost: no update available" in result.stderr


def test_manager_option_narrows_to_one_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = _UpgradableFakeAdapter("apt", [pkg("curl", "apt")], needs_root=True)
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    root = _patch_service(monkeypatch, [apt, pipx])

    result = runner.invoke(app, ["upgrade", "--all", "-m", "pipx", "--yes"])

    assert result.exit_code == 0
    assert root.batches == []
    assert [s.name for s in pipx.executed] == ["black"]


def test_json_yes_emits_valid_json_with_plan_and_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apt = _UpgradableFakeAdapter(
        "apt",
        [pkg("curl", "apt")],
        needs_root=True,
        sim=SimResult(ok=True, summary="1 upgraded", extra_changes=("libcurl4",)),
    )
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    _patch_service(monkeypatch, [apt, pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--yes", "--json"])

    assert result.exit_code == 0
    assert result.stderr == ""
    data = json.loads(result.stdout)
    assert set(data) == {"plan", "report", "failures"}
    assert [s["name"] for s in data["plan"]["steps"]] == ["curl", "black"]
    assert data["plan"]["steps"][0]["needs_root"] is True
    assert data["plan"]["simulations"][0] == {
        "manager": "apt",
        "ok": True,
        "summary": "1 upgraded",
        "extra_changes": ["libcurl4"],
    }
    assert data["plan"]["warnings"] == []
    assert data["report"] is not None
    assert len(data["report"]["results"]) == 2
    assert all(r["ok"] for r in data["report"]["results"])
    assert set(data["report"]["results"][0]) == {"step", "ok", "returncode", "stderr"}
    assert data["report"]["skipped"] == []
    assert data["failures"] == []


def test_json_without_yes_or_dry_run_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    _patch_service(monkeypatch, [pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--json"])

    assert result.exit_code == 2
    assert "error: --json needs --yes (or --dry-run)" in result.stderr
    assert pipx.executed == []


def test_json_dry_run_has_null_report(monkeypatch: pytest.MonkeyPatch) -> None:
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    _patch_service(monkeypatch, [pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--dry-run", "--json"])

    assert result.exit_code == 0
    assert pipx.executed == []
    data = json.loads(result.stdout)
    assert data["report"] is None
    assert [s["name"] for s in data["plan"]["steps"]] == ["black"]
    assert data["failures"] == []


def test_nothing_outdated_prints_up_to_date_and_exits_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")], latest=None)
    _patch_service(monkeypatch, [pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 0
    assert "Everything is up to date." in result.stdout


def test_outdated_failure_causes_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = BrokenOutdatedAdapter("npm", [pkg("tsc", "npm")], {})
    pipx = _UpgradableFakeAdapter("pipx", [pkg("black", "pipx")])
    _patch_service(monkeypatch, [broken, pipx])

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 1
    assert "warning: npm: registry down" in result.stderr
    assert "✓ pipx upgrade black" in result.stdout


def test_plan_with_only_warnings_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    readonly = OutdatedFakeAdapter("ro", [pkg("tool", "ro")], {"tool": "2.0"})
    _patch_service(monkeypatch, [readonly])

    result = runner.invoke(app, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 1
    assert "warning: ro: upgrades not supported, skipping tool" in result.stderr


class _DisplayOnlyVersionAdapter(_UpgradableFakeAdapter):
    """Like flatpak/snap: upgrade steps carry no version; `latest` is display-only."""

    def plan(self, op, name, version=None, *, scope=None):  # type: ignore[override]
        return super().plan(op, name, None, scope=scope)


def test_plan_shows_display_only_latest_from_the_update(monkeypatch: pytest.MonkeyPatch) -> None:
    flatpak = _DisplayOnlyVersionAdapter("flatpak", [pkg("org.gimp.GIMP", "flatpak")])
    flatpak._latest = "3.0.4 (new build)"
    _patch_service(monkeypatch, [flatpak])

    result = runner.invoke(app, ["upgrade", "--all", "--dry-run"])

    assert result.exit_code == 0
    assert "flatpak  upgrade org.gimp.GIMP 3.0.4 (new build)" in result.stdout
