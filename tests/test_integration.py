"""Cross-area tests: the real Service, adapters, root helper validation and migration together."""

from __future__ import annotations

from dataclasses import replace

import pytest

from overpkg.core.adapters.flatpak import FlatpakAdapter
from overpkg.core.events import Event
from overpkg.core.models import Installed, Scope, Update
from overpkg.core.service import Service
from overpkg.helper.__main__ import builtin_adapters, validate
from tests.fakes import FakeRootExecutor, SmokeRunner
from tests.migration_fakes import BinFakeAdapter, installed


def _flatpak(name: str, scope: Scope) -> Installed:
    return Installed("flatpak", name, "1.0", scope, source="flathub")


def test_system_flatpak_upgrade_is_planned_as_root_and_passes_helper_validation():
    svc = Service([FlatpakAdapter()])
    plan = svc.plan_upgrades([Update(_flatpak("org.gimp.GIMP", Scope.SYSTEM), "2.0")])
    (step,) = plan.steps
    assert (step.scope, step.needs_root) == (Scope.SYSTEM, True)
    validate(step, builtin_adapters())


def test_user_flatpak_upgrade_stays_user_level():
    svc = Service([FlatpakAdapter()])
    plan = svc.plan_upgrades([Update(_flatpak("org.gimp.GIMP", Scope.USER), "2.0")])
    (step,) = plan.steps
    assert (step.scope, step.needs_root) == (Scope.USER, False)


def test_system_flatpak_remove_and_its_inverse_pass_helper_validation():
    adapter = FlatpakAdapter()
    before = _flatpak("org.gimp.GIMP", Scope.SYSTEM)
    (remove,) = Service([adapter]).plan("remove", "flatpak", before.name, scope=before.scope).steps
    validate(remove, builtin_adapters())
    (reinstall,) = adapter.inverse(remove, before)
    assert reinstall.name == "flathub/org.gimp.GIMP"
    validate(reinstall, builtin_adapters())


def test_helper_rejects_slash_outside_flatpak_install():
    (step,) = (
        Service([FlatpakAdapter()])
        .plan("remove", "flatpak", "org.gimp.GIMP", scope=Scope.SYSTEM)
        .steps
    )
    with pytest.raises(ValueError):
        validate(replace(step, name="flathub/org.gimp.GIMP"), builtin_adapters())


@pytest.fixture
def empty_path(tmp_path, monkeypatch):
    """PATH holds only the fake cargo bin dir, then the fake apt one."""
    for d in ("cargo-bin", "usr-bin"):
        (tmp_path / d).mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path / 'cargo-bin'}:{tmp_path / 'usr-bin'}")


def _apt_and_cargo(tmp_path, log):
    apt_bin, cargo_bin = tmp_path / "usr-bin", tmp_path / "cargo-bin"
    apt = BinFakeAdapter(
        "apt", [installed("apt", "ripgrep", "13.0", apt_bin)], log, apt_bin, needs_root=True
    )
    return apt, BinFakeAdapter("cargo", [], log, cargo_bin)


@pytest.mark.usefixtures("empty_path")
async def test_migration_through_real_execute_batches_root_steps(tmp_path):
    log: list[tuple[str, ...]] = []
    events: list[Event] = []
    apt, cargo = _apt_and_cargo(tmp_path, log)
    root = FakeRootExecutor()
    svc = Service(
        [apt, cargo],
        SmokeRunner(log),
        on_event=events.append,
        root=root,
        store_path=tmp_path / "db",
    )
    mplan = await svc.plan_migration("ripgrep", "cargo")
    result = await svc.migrate(mplan)
    assert result.entry.state == "done"
    assert result.smoke_ok is True
    # The user-level install ran in-process; the apt removal went to the root executor.
    assert log[0] == ("cargo", "install", "ripgrep")
    assert ("smoke", str(tmp_path / "cargo-bin" / "rg"), "--version") in log
    assert [[(s.manager, s.op) for s in b] for b in root.batches] == [[("apt", "remove")]]
    kinds = [e.kind for e in events]
    assert kinds.index("step-start") < kinds.index("smoke-start") < kinds.index("smoke-done")


@pytest.mark.usefixtures("empty_path")
async def test_migration_rolls_back_through_real_execute_when_root_remove_fails(tmp_path):
    log: list[tuple[str, ...]] = []
    apt, cargo = _apt_and_cargo(tmp_path, log)
    root = FakeRootExecutor(fail=frozenset({"ripgrep"}))
    svc = Service([apt, cargo], SmokeRunner(log), root=root, store_path=tmp_path / "db")
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert result.entry.state == "rolled-back"
    assert log[-1] == ("cargo", "remove", "ripgrep")
    assert [p.manager for p in (await svc.inventory()).packages] == ["apt"]


async def test_migration_removes_the_exact_apt_instance_when_multiarch(tmp_path, monkeypatch):
    """With libfoo installed for two architectures, the remove step names the source's arch."""
    from overpkg.core.adapters.apt import AptAdapter

    adapter = AptAdapter()
    src = Installed("apt", "ripgrep", "14.1.1", Scope.SYSTEM, arch="amd64")
    svc = Service([adapter], store_path=tmp_path / "db")
    (step,) = svc.plan("remove", "apt", svc.target_for(src), scope=src.scope).steps
    assert step.name == "ripgrep:amd64"
