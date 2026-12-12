import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from overpkg.core import migration, store
from overpkg.core.events import Event
from overpkg.core.models import Installed, Scope, SimResult, Step, StepResult
from tests.fakes import MutableFakeAdapter, PlanningService, SmokeRunner, pkg
from tests.migration_fakes import COMMANDS, BinFakeAdapter, exe, installed


class Crash(BaseException):
    """Simulates the process dying mid-step (not an Exception, so nothing catches it)."""


class CrashingAdapter(BinFakeAdapter):
    """Dies before its remove takes effect."""

    async def execute(self, step, runner):
        if step.op == "remove":
            raise Crash
        return await super().execute(step, runner)


class CrashAfterRemoveAdapter(BinFakeAdapter):
    """The removal takes effect, then the process dies before the result is journaled."""

    async def execute(self, step, runner):
        if step.op == "remove":
            self.apply(step)
            raise Crash
        return await super().execute(step, runner)


class PartialRemoveAdapter(BinFakeAdapter):
    """dpkg removed the package, then a maintainer script failed: an error with an effect."""

    async def execute(self, step, runner):
        if step.op == "remove":
            self.log.append((self.id, step.op, step.name))
            self.apply(step)
            return StepResult(step, False, 1, stderr="post-removal script failed")
        return await super().execute(step, runner)


class NoUndoRemoveAdapter(BinFakeAdapter):
    """A source whose removal cannot be taken back (like a go `(devel)` build)."""

    def inverse(self, step, before):
        return [] if step.op == "remove" else super().inverse(step, before)


class MultiArchAptAdapter(BinFakeAdapter):
    """Apt-like fake with arch-qualified targets (`name:arch`) and Scope.SYSTEM."""

    def target_for(self, pkg: Installed) -> str:
        return f"{pkg.name}:{pkg.arch}" if pkg.arch else pkg.name

    def plan(self, op, name, version=None, *, scope=None):
        return [Step(self.id, op, name, version, scope or Scope.SYSTEM, True)]

    def inverse(self, step, before):
        if step.op == "remove":
            return self.plan(
                "install", step.name, before.version if before else None, scope=step.scope
            )
        return super().inverse(step, before)

    def apply(self, step):
        base, _, arch = step.name.partition(":")
        pkg_arch = arch or None
        if step.op == "install":
            binary = exe(self.bin_dir / COMMANDS.get(base, base))
            self._pkgs.append(
                Installed(
                    self.id,
                    base,
                    step.version or "9.9",
                    step.scope,
                    binaries=(binary,),
                    arch=pkg_arch,
                )
            )
        elif step.op == "remove":
            matching = [
                p for p in self._pkgs if p.name == base and (pkg_arch is None or p.arch == pkg_arch)
            ]
            for p in matching:
                for b in p.binaries:
                    b.unlink(missing_ok=True)
            self._pkgs[:] = [p for p in self._pkgs if p not in matching]


class MiseLikeAdapter(BinFakeAdapter):
    """Mise-like fake whose remove inverse requires `before.source` to be the global config."""

    global_config = "/home/user/.config/mise/config.toml"

    def inverse(self, step, before):
        if step.op == "remove":
            if before is None or before.source != self.global_config:
                return []
            return self.plan("install", step.name, before.version)
        return super().inverse(step, before)

    def apply(self, step):
        if step.op == "install":
            binary = exe(self.bin_dir / COMMANDS.get(step.name, step.name))
            self._pkgs.append(
                Installed(
                    self.id,
                    step.name,
                    step.version or "9.9",
                    Scope.USER,
                    binaries=(binary,),
                    source=self.global_config,
                )
            )
        else:
            super().apply(step)


class ShimmedFakeAdapter(BinFakeAdapter):
    """Mise-like destination adapter that exposes `(real_bin, shim_bin)` as two distinct files."""

    def __init__(self, *args, shim_dir: Path, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.shim_dir = shim_dir

    def apply(self, step):
        if step.op == "install":
            cmd = COMMANDS.get(step.name, step.name)
            real_bin = exe(self.bin_dir / cmd)
            shim_bin = exe(self.shim_dir / cmd)
            self._pkgs.append(
                Installed(
                    self.id,
                    step.name,
                    step.version or "9.9",
                    Scope.USER,
                    binaries=(real_bin, shim_bin),
                )
            )
        else:
            super().apply(step)


class FailingInstallWithCopyAdapter(BinFakeAdapter):
    """Install fails while leaving a destination copy present in the inventory."""

    async def execute(self, step, runner):
        if step.op == "install":
            self.log.append((self.id, step.op, step.name))
            self.apply(step)
            return StepResult(step, False, 1, stderr="install aborted")
        return await super().execute(step, runner)


class ChangingSimAdapter(BinFakeAdapter):
    """Returns successive SimResults across calls to simulate()."""

    def __init__(self, *args, sim_results: Sequence[SimResult] = (), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._sim_results = list(sim_results)

    async def simulate(self, steps, runner):
        if self._sim_results:
            return self._sim_results.pop(0)
        return await super().simulate(steps, runner)


@pytest.fixture(autouse=True)
def bins(tmp_path, monkeypatch):
    """PATH holds the cargo bin dir, then the apt one; nothing from the real PATH."""
    dirs = {"apt": tmp_path / "usr-bin", "cargo": tmp_path / "cargo-bin"}
    for d in dirs.values():
        d.mkdir()
    monkeypatch.setenv("PATH", f"{dirs['cargo']}:{dirs['apt']}")
    return dirs


def make(
    tmp_path,
    *,
    apt=None,
    cargo=None,
    fail_apt=None,
    fail_cargo=None,
    smoke_rc=0,
    sim_ok=True,
    cargo_cls=BinFakeAdapter,
    apt_cls=BinFakeAdapter,
    extra=(),
):
    log: list[tuple[str, ...]] = []
    events: list[Event] = []
    apt_dir, cargo_dir = tmp_path / "usr-bin", tmp_path / "cargo-bin"
    apt_pkgs = [installed("apt", "ripgrep", "13.0", apt_dir)] if apt is None else apt
    a = apt_cls("apt", apt_pkgs, log, apt_dir, fail=fail_apt, needs_root=True, extra=extra)
    c = cargo_cls("cargo", cargo or [], log, cargo_dir, fail=fail_cargo, sim_ok=sim_ok)
    svc = PlanningService(
        [a, c], SmokeRunner(log, smoke_rc), on_event=events.append, store_path=tmp_path / "db"
    )
    return svc, log, events


def new_rg(tmp_path) -> str:
    return str(tmp_path / "cargo-bin" / "rg")


def managers(packages) -> list[tuple[str, str]]:
    return [(p.manager, p.name) for p in packages]


# --- plan_migration ------------------------------------------------------------------


async def test_plan_picks_source_and_builds_rollback(tmp_path):
    svc, log, _ = make(tmp_path)
    mplan = await svc.plan_migration("ripgrep", "cargo")
    assert (mplan.source.manager, mplan.source.name, mplan.to_name) == ("apt", "ripgrep", "ripgrep")
    assert [(s.manager, s.op) for s in mplan.install.steps] == [("cargo", "install")]
    assert [(s.manager, s.op, s.needs_root) for s in mplan.remove.steps] == [
        ("apt", "remove", True)
    ]
    assert [(s.manager, s.op, s.version) for s in mplan.rollback_steps] == [
        ("apt", "install", "13.0"),
        ("cargo", "remove", None),
    ]
    assert mplan.install.simulations and mplan.remove.simulations
    assert mplan.smoke == ("rg", "--version")
    assert log == []  # planning never executes anything


async def test_plan_uses_per_manager_smoke(tmp_path):
    svc, _, _ = make(tmp_path, apt=[], cargo=[pkg("fd-find", "cargo")])
    mplan = await svc.plan_migration("fd", "apt")
    assert mplan.smoke == ("fdfind", "--version")


@pytest.mark.parametrize(
    ("tool", "to", "apt", "cargo", "message"),
    [
        ("nonsense", "cargo", None, None, "not in the curated"),
        ("ripgrep", "npm", None, None, "unknown manager"),
        ("ruff", "cargo", None, None, "no known package name on cargo"),
        ("ripgrep", "cargo", [], [], "not installed"),
        ("ripgrep", "cargo", [], [pkg("ripgrep", "cargo")], "already installed with cargo only"),
        (
            "ripgrep",
            "cargo",
            None,
            [pkg("ripgrep", "cargo")],
            "already installed with cargo and also with apt",
        ),
    ],
)
async def test_plan_errors(tmp_path, tool, to, apt, cargo, message):
    svc, _, _ = make(tmp_path, apt=apt, cargo=cargo)
    with pytest.raises(ValueError, match=message):
        await svc.plan_migration(tool, to)


async def test_plan_ambiguous_source(tmp_path):
    log: list[tuple[str, ...]] = []
    svc = PlanningService(
        [
            MutableFakeAdapter("apt", [pkg("ripgrep", "apt")], log),
            MutableFakeAdapter("cargo", [pkg("ripgrep", "cargo")], log),
            MutableFakeAdapter("mise", [], log),
        ],
        SmokeRunner(log),
        store_path=tmp_path / "db",
    )
    with pytest.raises(ValueError, match=r"several managers.*exactly one"):
        await svc.plan_migration("ripgrep", "mise")


async def test_plan_ignores_binary_name_guesses(tmp_path):
    guess = replace(pkg("my-rg", "apt"), binaries=(Path("/usr/bin/rg"),))
    svc, _, _ = make(tmp_path, apt=[guess])
    with pytest.raises(ValueError, match="not installed"):
        await svc.plan_migration("ripgrep", "cargo")


# --- migrate -------------------------------------------------------------------------


async def test_migrate_happy_path(tmp_path):
    svc, log, events = make(tmp_path)
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert log == [
        ("cargo", "install", "ripgrep"),
        ("smoke", new_rg(tmp_path), "--version"),
        ("apt", "remove", "ripgrep"),
    ]
    assert result.entry.state == "done"
    assert result.entry.pending is None and result.entry.created_target is True
    assert result.entry.to_version == "9.9"
    assert result.warnings == ()
    assert result.smoke_ok is True and result.report.ok
    assert [(s.manager, s.op) for s in result.entry.steps_done] == [
        ("cargo", "install"),
        ("apt", "remove"),
    ]
    assert [e.kind for e in events if e.kind.startswith("smoke")] == ["smoke-start", "smoke-done"]
    assert svc.journal() == [result.entry]
    inv = await svc.inventory()
    assert [(p.manager, p.name) for p in inv.packages] == [("cargo", "ripgrep")]


async def test_migrate_refuses_failed_simulation(tmp_path):
    svc, log, _ = make(tmp_path, sim_ok=False)
    mplan = await svc.plan_migration("ripgrep", "cargo")
    with pytest.raises(ValueError, match="simulation"):
        await svc.migrate(mplan)
    assert log == [] and svc.journal() == []


async def test_install_failure_changes_nothing(tmp_path):
    svc, log, _ = make(tmp_path, fail_cargo={("install", "ripgrep")})
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert log == [("cargo", "install", "ripgrep")]
    assert result.entry.state == "rolled-back"
    assert result.entry.created_target is False
    assert result.entry.steps_done == ()
    assert "cargo install ripgrep failed: boom" in (result.entry.error or "")
    assert result.smoke_ok is None and not result.report.ok


async def test_smoke_failure_rolls_back(tmp_path):
    svc, log, events = make(tmp_path, smoke_rc=1)
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert log == [
        ("cargo", "install", "ripgrep"),
        ("smoke", new_rg(tmp_path), "--version"),
        ("cargo", "remove", "ripgrep"),
    ]
    assert result.entry.state == "rolled-back"
    assert result.smoke_ok is False
    assert "smoke test" in (result.entry.error or "")
    assert [s.op for s in result.report.skipped] == ["remove"]
    assert ("rollback-done", "ok") in [(e.kind, e.detail) for e in events]


async def test_remove_failure_rolls_back(tmp_path):
    svc, log, _ = make(tmp_path, fail_apt={("remove", "ripgrep")})
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert log[-2:] == [("apt", "remove", "ripgrep"), ("cargo", "remove", "ripgrep")]
    assert result.entry.state == "rolled-back"
    assert result.entry.steps_done == ()
    inv = await svc.inventory()
    assert [(p.manager, p.name) for p in inv.packages] == [("apt", "ripgrep")]


async def test_rollback_failure_marks_failed_and_keeps_steps(tmp_path):
    svc, _, events = make(tmp_path, smoke_rc=1, fail_cargo={("remove", "ripgrep")})
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert result.entry.state == "failed"
    assert "rollback failed" in (result.entry.error or "")
    assert [(s.manager, s.op) for s in result.entry.steps_done] == [("cargo", "install")]
    assert any(e.kind == "rollback-done" and e.detail.startswith("failed") for e in events)


async def test_crash_mid_migration_can_be_rolled_back(tmp_path):
    svc, log, _ = make(tmp_path, apt_cls=CrashingAdapter)
    with pytest.raises(Crash):
        await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    (entry,) = svc.journal()
    assert entry.state == "running"
    assert [(s.manager, s.op) for s in entry.steps_done] == [("cargo", "install")]

    result = await svc.rollback(entry.id)
    assert result.entry.state == "rolled-back"
    assert log[-1] == ("cargo", "remove", "ripgrep")


# --- rollback ------------------------------------------------------------------------


async def test_rollback_of_done_reinstalls_old_before_removing_new(tmp_path):
    svc, log, _ = make(tmp_path)
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    log.clear()
    result = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep"), ("cargo", "remove", "ripgrep")]
    assert result.entry.state == "rolled-back" and result.entry.steps_done == ()
    inv = await svc.inventory()
    assert [(p.manager, p.version) for p in inv.packages] == [("apt", "13.0")]
    with pytest.raises(ValueError, match="already rolled back"):
        await svc.rollback(done.entry.id)


async def test_rollback_refuses_planned_and_unknown(tmp_path):
    svc, _, _ = make(tmp_path)
    conn = store.connect(svc.store_path)
    entry_id = store.journal_add(
        conn,
        tool="ripgrep",
        from_manager="apt",
        from_name="ripgrep",
        from_version="13.0",
        to_manager="cargo",
        to_name="ripgrep",
    )
    conn.close()
    with pytest.raises(ValueError, match="never started"):
        await svc.rollback(entry_id)
    with pytest.raises(KeyError):
        await svc.rollback(999)


async def test_retry_after_failed_rollback(tmp_path):
    svc, _, _ = make(tmp_path, smoke_rc=1, fail_cargo={("remove", "ripgrep")})
    failed = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert failed.entry.state == "failed"
    svc.adapter("cargo").fail.clear()  # pyright: ignore[reportAttributeAccessIssue]
    result = await svc.rollback(failed.entry.id)
    assert result.entry.state == "rolled-back"
    assert "smoke test" in (result.entry.error or "")  # the original cause is kept


async def test_rollback_from_journal_without_installed_source(tmp_path):
    """A crash can leave only the journal; rollback rebuilds `before` from it."""
    svc, log, _ = make(tmp_path, apt=[], cargo=[installed("cargo", "ripgrep", "14.0", tmp_path)])
    conn = store.connect(svc.store_path)
    entry_id = store.journal_add(
        conn,
        tool="ripgrep",
        from_manager="apt",
        from_name="ripgrep",
        from_version="13.0",
        to_manager="cargo",
        to_name="ripgrep",
        state="running",
        created_target=True,
    )
    steps = [
        Step("cargo", "install", "ripgrep", None, Scope.USER, False),
        Step("apt", "remove", "ripgrep", None, Scope.SYSTEM, True),
    ]
    store.journal_update(conn, entry_id, state="running", steps_done=steps)
    conn.close()
    await svc.rollback(entry_id)
    assert log == [("apt", "install", "ripgrep"), ("cargo", "remove", "ripgrep")]
    inv = await svc.inventory()
    assert [(p.manager, p.version) for p in inv.packages] == [("apt", "13.0")]


# --- #1 / #5: reconcile with the inventory before undoing ----------------------------


async def test_crash_after_remove_took_effect_reinstalls_before_removing_new(tmp_path):
    """The removal happened but was never journaled: undo must restore the old copy first,
    not just remove the new one (which would leave nothing)."""
    svc, log, _ = make(tmp_path, apt_cls=CrashAfterRemoveAdapter)
    with pytest.raises(Crash):
        await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    (entry,) = svc.journal()
    assert entry.state == "running"
    assert entry.pending is not None and (entry.pending.manager, entry.pending.op) == (
        "apt",
        "remove",
    )
    assert managers((await svc.inventory()).packages) == [("cargo", "ripgrep")]

    log.clear()
    result = await svc.rollback(entry.id)
    assert log == [("apt", "install", "ripgrep"), ("cargo", "remove", "ripgrep")]
    assert result.entry.state == "rolled-back" and result.entry.pending is None
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep")]


async def test_failed_remove_that_took_effect_restores_source_first(tmp_path):
    svc, log, _ = make(tmp_path, apt_cls=PartialRemoveAdapter)
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert log[-3:] == [
        ("apt", "remove", "ripgrep"),
        ("apt", "install", "ripgrep"),
        ("cargo", "remove", "ripgrep"),
    ]
    assert result.entry.state == "rolled-back"
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep")]


async def test_undo_stops_when_the_inventory_cannot_tell(tmp_path):
    svc, log, _ = make(tmp_path, apt_cls=CrashAfterRemoveAdapter)
    with pytest.raises(Crash):
        await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    (entry,) = svc.journal()
    svc.adapter("apt").list_error = "dpkg lock"  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()
    result = await svc.rollback(entry.id)
    assert log == []  # nothing guessed, nothing removed
    assert result.entry.state == "failed"
    assert "listing packages failed (apt: dpkg lock)" in (result.entry.error or "")
    assert result.entry.pending == entry.pending  # still recorded for a later retry


async def test_undo_keeps_target_when_reinstall_does_not_bring_source_back(tmp_path):
    svc, log, _ = make(tmp_path)
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    apt = svc.adapter("apt")
    apt.apply = lambda step: None  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()
    result = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep")]  # the new copy is never removed
    assert result.entry.state == "failed"
    assert "still not installed" in (result.entry.error or "")
    assert managers((await svc.inventory()).packages) == [("cargo", "ripgrep")]


async def test_undo_does_not_remove_target_when_source_vanished_on_its_own(tmp_path):
    """Smoke failed (source untouched), then the user removed the apt copy themselves."""
    svc, log, _ = make(tmp_path, smoke_rc=1, fail_cargo={("remove", "ripgrep")})
    failed = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert failed.entry.state == "failed"
    svc.adapter("apt").apply(Step("apt", "remove", "ripgrep", None, Scope.USER, True))  # pyright: ignore[reportAttributeAccessIssue]
    svc.adapter("cargo").fail.clear()  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()
    result = await svc.rollback(failed.entry.id)
    assert log == []
    assert result.entry.state == "failed"
    assert "did not remove it" in (result.entry.error or "")


# --- #2: stale plans, incomplete inventories, created flag, lock ---------------------


@pytest.mark.parametrize("broken", ["apt", "cargo"])
async def test_plan_refuses_incomplete_inventory(tmp_path, broken):
    svc, _, _ = make(tmp_path)
    svc.adapter(broken).list_error = "timeout"  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValueError, match=f"listing packages failed \\({broken}: timeout\\)"):
        await svc.plan_migration("ripgrep", "cargo")


async def test_migrate_refuses_when_target_appeared_since_plan(tmp_path):
    """A copy installed after the preview would make the install a no-op, and rollback
    would then remove the user's own copy."""
    svc, log, _ = make(tmp_path)
    mplan = await svc.plan_migration("ripgrep", "cargo")
    svc.adapter("cargo").apply(Step("cargo", "install", "ripgrep", None, Scope.USER, False))  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValueError, match="now installed with cargo:ripgrep"):
        await svc.migrate(mplan)
    assert log == [] and svc.journal() == []


async def test_migrate_refuses_when_source_changed_since_plan(tmp_path):
    svc, log, _ = make(tmp_path)
    mplan = await svc.plan_migration("ripgrep", "cargo")
    stale = replace(mplan, source=replace(mplan.source, version="12.0"))
    with pytest.raises(ValueError, match="changed since the plan was made"):
        await svc.migrate(stale)
    assert log == [] and svc.journal() == []


async def test_undo_never_removes_a_target_it_cannot_prove_it_created(tmp_path):
    """Journals from before schema v3 do not know; the copy is left in place."""
    svc, log, _ = make(tmp_path, apt=[], cargo=[installed("cargo", "ripgrep", "14.0", tmp_path)])
    conn = store.connect(svc.store_path)
    entry_id = store.journal_add(
        conn,
        tool="ripgrep",
        from_manager="apt",
        from_name="ripgrep",
        from_version="13.0",
        to_manager="cargo",
        to_name="ripgrep",
        state="done",
    )
    steps = [
        Step("cargo", "install", "ripgrep", None, Scope.USER, False),
        Step("apt", "remove", "ripgrep", None, Scope.SYSTEM, True),
    ]
    store.journal_update(conn, entry_id, state="done", steps_done=steps)
    conn.close()
    result = await svc.rollback(entry_id)
    assert log == [("apt", "install", "ripgrep")]
    assert result.entry.state == "failed"
    assert "cannot tell whether it created it" in (result.entry.error or "")


async def test_migrate_and_undo_refuse_while_the_tool_is_locked(tmp_path):
    svc, log, _ = make(tmp_path)
    mplan = await svc.plan_migration("ripgrep", "cargo")
    with (
        store.tool_lock("ripgrep", svc.store_path),
        pytest.raises(ValueError, match="already running"),
    ):
        await svc.migrate(mplan)
    assert log == [] and svc.journal() == []
    done = await svc.migrate(mplan)
    log.clear()
    with (
        store.tool_lock("ripgrep", svc.store_path),
        pytest.raises(ValueError, match="already running"),
    ):
        await svc.rollback(done.entry.id)
    assert log == [] and svc.journal()[0].state == "done"


# --- #3: smoke by absolute path, PATH checks -----------------------------------------


async def test_smoke_never_runs_the_old_copy(tmp_path):
    """The new copy installs no `rg`: running `rg` from PATH would hit /usr/bin/rg."""
    svc, log, _ = make(tmp_path)
    cargo = svc.adapter("cargo")
    cargo.apply = lambda step: cargo._pkgs.append(pkg(step.name, "cargo", "14.0"))  # pyright: ignore[reportAttributeAccessIssue]
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert not any(entry[0] == "smoke" for entry in log)
    assert result.entry.state == "rolled-back"
    assert "no `rg` executable from cargo ripgrep" in (result.entry.error or "")
    assert ("apt", "remove", "ripgrep") not in log


async def test_off_path_blocks_before_removal(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "usr-bin"))  # ~/.cargo/bin is not on PATH
    svc, log, _ = make(tmp_path)
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert ("apt", "remove", "ripgrep") not in log
    assert log[-1] == ("cargo", "remove", "ripgrep")
    assert result.entry.state == "rolled-back"
    assert "is not on PATH" in (result.entry.error or "")
    assert "--allow-off-path" in (result.entry.error or "")
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep")]


async def test_off_path_allowed_warns(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "usr-bin"))
    svc, log, events = make(tmp_path)
    mplan = replace(await svc.plan_migration("ripgrep", "cargo"), allow_off_path=True)
    result = await svc.migrate(mplan)
    assert result.entry.state == "done"
    assert log[-1] == ("apt", "remove", "ripgrep")
    (warning,) = result.warnings
    assert f"add {tmp_path / 'cargo-bin'} to PATH" in warning
    assert any(e.kind == "step-output" and "not on PATH" in e.detail for e in events)


async def test_warns_when_another_copy_still_wins_on_path(tmp_path, monkeypatch):
    other = exe(tmp_path / "local-bin" / "rg")
    monkeypatch.setenv("PATH", f"{other.parent}:{tmp_path / 'cargo-bin'}")
    svc, _, _ = make(tmp_path)
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert result.entry.state == "done"
    assert result.warnings == (
        f"`rg` resolves to {other}, not to the new copy at {tmp_path / 'cargo-bin' / 'rg'}",
    )


# --- #4: packages removed as a side effect -------------------------------------------


async def test_migrate_refuses_extra_removals_unless_allowed(tmp_path):
    svc, log, _ = make(tmp_path, extra=("remove elpa-rg",))
    mplan = await svc.plan_migration("ripgrep", "cargo")
    with pytest.raises(ValueError, match="would also change: remove elpa-rg"):
        await svc.migrate(mplan)
    assert log == [] and svc.journal() == []
    result = await svc.migrate(replace(mplan, allow_extra_changes=True))
    assert result.entry.state == "done"


# --- #6: steps that cannot be undone -------------------------------------------------


async def test_plan_refuses_source_removal_without_inverse(tmp_path):
    svc, _, _ = make(tmp_path, apt_cls=NoUndoRemoveAdapter)
    with pytest.raises(ValueError, match=r"apt cannot undo apt remove ripgrep 13\.0"):
        await svc.plan_migration("ripgrep", "cargo")


async def test_rollback_stops_when_a_needed_inverse_is_empty(tmp_path):
    """Like a go `(devel)` removal: planned as not reversible, and its inverse is empty."""
    svc, log, _ = make(tmp_path)
    apt = svc.adapter("apt")
    plan = apt.plan
    apt.plan = lambda *a, **kw: [replace(s, reversible=False) for s in plan(*a, **kw)]  # pyright: ignore[reportAttributeAccessIssue]
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    svc.adapter("apt").inverse = lambda step, before: []  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()
    result = await svc.rollback(done.entry.id)
    assert log == []  # the new copy stays: it is the only one left
    assert result.entry.state == "failed"
    assert "cannot undo" in (result.entry.error or "")
    assert managers((await svc.inventory()).packages) == [("cargo", "ripgrep")]


# --- source identity in journal, created_target timing, late simulate gate -----------


async def test_rollback_reinstalls_exact_arch_when_different_arch_present(tmp_path):
    """If ripgrep:amd64 is gone and ripgrep:i386 is present, rollback must reinstall amd64."""
    apt_dir = tmp_path / "usr-bin"
    amd64 = Installed(
        "apt", "ripgrep", "13.0", Scope.SYSTEM, binaries=(exe(apt_dir / "rg"),), arch="amd64"
    )
    svc, log, _ = make(tmp_path, apt=[amd64], apt_cls=MultiArchAptAdapter)
    mplan = await svc.plan_migration("ripgrep", "cargo")
    done = await svc.migrate(mplan)
    assert done.entry.state == "done"
    assert (done.entry.from_scope, done.entry.from_arch) == (Scope.SYSTEM, "amd64")

    # Another architecture appears while the original amd64 source is gone.
    i386 = Installed(
        "apt", "ripgrep", "13.0", Scope.SYSTEM, binaries=(exe(apt_dir / "rg-i386"),), arch="i386"
    )
    svc.adapter("apt")._pkgs.append(i386)  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()

    undone = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep:amd64"), ("cargo", "remove", "ripgrep")]
    assert undone.entry.state == "rolled-back"
    inv = await svc.inventory()
    assert ("apt", "ripgrep", "amd64") in [(p.manager, p.name, p.arch) for p in inv.packages]


async def test_rollback_stops_failed_when_only_wrong_arch_present_and_reinstall_fails(tmp_path):
    """With only ripgrep:i386 installed, a failed amd64 reinstall leaves cargo in place."""
    apt_dir = tmp_path / "usr-bin"
    amd64 = Installed(
        "apt", "ripgrep", "13.0", Scope.SYSTEM, binaries=(exe(apt_dir / "rg"),), arch="amd64"
    )
    svc, log, _ = make(tmp_path, apt=[amd64], apt_cls=MultiArchAptAdapter)
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))

    apt = svc.adapter("apt")
    apt._pkgs.append(  # pyright: ignore[reportAttributeAccessIssue]
        Installed(
            "apt",
            "ripgrep",
            "13.0",
            Scope.SYSTEM,
            binaries=(exe(apt_dir / "rg-i386"),),
            arch="i386",
        )
    )
    apt.fail.add(("install", "ripgrep:amd64"))  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()

    undone = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep:amd64")]
    assert undone.entry.state == "failed"
    assert ("cargo", "ripgrep") in managers((await svc.inventory()).packages)


async def test_rollback_from_journal_preserves_source_for_mise_inverse(tmp_path, monkeypatch):
    """A mise-like source whose inverse needs `before.source` computes the same undo steps."""
    mise_dir = tmp_path / "mise-bin"
    cargo_dir = tmp_path / "cargo-bin"
    mise_dir.mkdir()
    monkeypatch.setenv("PATH", f"{cargo_dir}:{mise_dir}")

    log: list[tuple[str, ...]] = []
    src = Installed(
        "mise",
        "ripgrep",
        "14.0",
        Scope.USER,
        binaries=(exe(mise_dir / "rg"),),
        source=MiseLikeAdapter.global_config,
    )
    svc = PlanningService(
        [
            MiseLikeAdapter("mise", [src], log, mise_dir),
            BinFakeAdapter("cargo", [], log, cargo_dir),
        ],
        SmokeRunner(log),
        store_path=tmp_path / "db",
    )

    mplan = await svc.plan_migration("ripgrep", "cargo")
    done = await svc.migrate(mplan)
    assert done.entry.state == "done"
    assert done.entry.from_source == MiseLikeAdapter.global_config

    removals = [s for s in done.entry.steps_done if s.manager == "mise"]
    from_journal = migration._undo_steps(  # pyright: ignore[reportPrivateUsage]
        svc,
        done.entry.steps_done,
        migration._journal_source(done.entry, removals),  # pyright: ignore[reportPrivateUsage]
    )
    assert from_journal == mplan.rollback_steps

    undone = await svc.rollback(done.entry.id)
    assert undone.entry.state == "rolled-back"
    assert tuple(r.step for r in undone.report.results) == mplan.rollback_steps


async def test_failed_install_that_left_a_copy_is_claimed_and_rolled_back(tmp_path):
    """An install that fails but leaves the destination installed (e.g. apt postinst failure):
    the recheck saw it absent under the lock, so the copy is ours and rollback removes it."""
    svc, log, _ = make(tmp_path, cargo_cls=FailingInstallWithCopyAdapter)
    result = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert result.entry.created_target is True
    assert result.entry.state == "rolled-back"
    assert ("cargo", "remove", "ripgrep") in log
    assert ("cargo", "ripgrep") not in managers((await svc.inventory()).packages)


async def test_migrate_rolls_back_when_late_extra_changes_appear_before_remove(tmp_path):
    """Re-simulating removal right before running it catches dependents installed after preview."""
    log: list[tuple[str, ...]] = []
    apt_dir, cargo_dir = tmp_path / "usr-bin", tmp_path / "cargo-bin"
    apt = ChangingSimAdapter(
        "apt",
        [installed("apt", "ripgrep", "13.0", apt_dir)],
        log,
        apt_dir,
        needs_root=True,
        sim_results=[
            SimResult(True, "ok", ()),
            SimResult(True, "ok", ("remove elpa-rg",)),
        ],
    )
    cargo = BinFakeAdapter("cargo", [], log, cargo_dir)
    svc = PlanningService([apt, cargo], SmokeRunner(log), store_path=tmp_path / "db")

    mplan = await svc.plan_migration("ripgrep", "cargo")
    result = await svc.migrate(mplan)
    assert ("apt", "remove", "ripgrep") not in log
    assert log == [
        ("cargo", "install", "ripgrep"),
        ("smoke", new_rg(tmp_path), "--version"),
        ("cargo", "remove", "ripgrep"),
    ]
    assert result.entry.state == "rolled-back"
    assert "would also change: remove elpa-rg" in (result.entry.error or "")
    assert [s.op for s in result.report.skipped] == ["remove"]
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep")]


async def test_migrate_rolls_back_when_fresh_remove_simulation_fails(tmp_path):
    """If the removal simulation fails right before removing, the fresh install is rolled back."""
    log: list[tuple[str, ...]] = []
    apt_dir, cargo_dir = tmp_path / "usr-bin", tmp_path / "cargo-bin"
    apt = ChangingSimAdapter(
        "apt",
        [installed("apt", "ripgrep", "13.0", apt_dir)],
        log,
        apt_dir,
        needs_root=True,
        sim_results=[
            SimResult(True, "ok", ()),
            SimResult(False, "broken dependencies", ()),
        ],
    )
    cargo = BinFakeAdapter("cargo", [], log, cargo_dir)
    svc = PlanningService([apt, cargo], SmokeRunner(log), store_path=tmp_path / "db")

    mplan = await svc.plan_migration("ripgrep", "cargo")
    result = await svc.migrate(mplan)
    assert ("apt", "remove", "ripgrep") not in log
    assert log[-1] == ("cargo", "remove", "ripgrep")
    assert result.entry.state == "rolled-back"
    assert "broken dependencies" in (result.entry.error or "")
    assert [s.op for s in result.report.skipped] == ["remove"]
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep")]


# --- rollback safety: destination simulate, to_version, v3 flags, from_source, shims -


async def test_rollback_refuses_target_removal_with_extra_changes(tmp_path):
    """If a package came to depend on the destination after migration, undo leaves it in place."""
    svc, log, _ = make(tmp_path)
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert done.entry.state == "done"

    svc.adapter("cargo").extra = ("remove dependent-pkg",)  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()
    undone = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep")]
    assert undone.entry.state == "failed"
    assert "remove dependent-pkg" in (undone.entry.error or "")
    assert "remove it manually" in (undone.entry.error or "")
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep"), ("cargo", "ripgrep")]


async def test_rollback_refuses_target_removal_when_simulation_fails(tmp_path):
    """If simulating destination removal fails during undo, the destination is left in place."""
    svc, log, _ = make(tmp_path)
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert done.entry.state == "done"

    svc.adapter("cargo").sim_ok = False  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()
    undone = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep")]
    assert undone.entry.state == "failed"
    assert "conflicts" in (undone.entry.error or "")
    assert "remove it manually" in (undone.entry.error or "")
    assert managers((await svc.inventory()).packages) == [("apt", "ripgrep"), ("cargo", "ripgrep")]


async def test_rollback_leaves_replaced_destination_version_in_place(tmp_path):
    """If the user reinstalled the destination at a different version, undo must not delete it."""
    svc, log, _ = make(tmp_path)
    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert done.entry.state == "done"
    assert done.entry.to_version == "9.9"

    cargo = svc.adapter("cargo")
    cargo._pkgs[:] = [installed("cargo", "ripgrep", "14.2.0", tmp_path / "cargo-bin")]  # pyright: ignore[reportAttributeAccessIssue]
    log.clear()

    undone = await svc.rollback(done.entry.id)
    assert log == [("apt", "install", "ripgrep")]
    assert undone.entry.state == "failed"
    assert "9.9" in (undone.entry.error or "")
    assert "14.2.0" in (undone.entry.error or "")
    assert "left in place" in (undone.entry.error or "")
    inv = await svc.inventory()
    assert [(p.manager, p.name, p.version) for p in inv.packages] == [
        ("apt", "ripgrep", "13.0"),
        ("cargo", "ripgrep", "14.2.0"),
    ]


async def test_rollback_refuses_target_removal_for_upgraded_v3_non_done_entry(tmp_path):
    """A v3 running row with created_target=1 has its flag cleared on v4 upgrade so undo stops."""
    svc, log, _ = make(
        tmp_path,
        apt=[installed("apt", "ripgrep", "13.0", tmp_path / "usr-bin")],
        cargo=[installed("cargo", "ripgrep", "14.0", tmp_path / "cargo-bin")],
    )
    assert svc.store_path is not None
    raw = sqlite3.connect(svc.store_path)
    raw.execute("PRAGMA user_version=1")
    store._to_v2(raw)  # pyright: ignore[reportPrivateUsage]
    store._to_v3(raw)  # pyright: ignore[reportPrivateUsage]
    steps_json = store.steps_to_json(
        (Step("cargo", "install", "ripgrep", None, Scope.USER, False),)
    )
    raw.execute(
        "INSERT INTO journal(created, tool, from_manager, from_name, from_version, "
        "to_manager, to_name, state, steps_done, created_target) VALUES "
        "('2026-01-01T00:00:00+00:00', 'ripgrep', 'apt', 'ripgrep', '13.0', "
        "'cargo', 'ripgrep', 'running', ?, 1)",
        (steps_json,),
    )
    raw.execute("PRAGMA user_version=3")
    raw.commit()
    raw.close()

    undone = await svc.rollback(1)
    assert log == []
    assert undone.entry.created_target is None
    assert undone.entry.state == "failed"
    assert "cannot tell whether it created it" in (undone.entry.error or "")
    assert ("cargo", "ripgrep") in managers((await svc.inventory()).packages)


async def test_rollback_reinstalls_global_mise_when_only_project_source_present(
    tmp_path, monkeypatch
):
    """A project-configured mise copy differing only in `source` does not satisfy a global copy."""
    mise_dir = tmp_path / "mise-bin"
    proj_dir = tmp_path / "proj-bin"
    cargo_dir = tmp_path / "cargo-bin"
    mise_dir.mkdir()
    proj_dir.mkdir()
    monkeypatch.setenv("PATH", f"{cargo_dir}:{mise_dir}")

    log: list[tuple[str, ...]] = []
    global_src = Installed(
        "mise",
        "ripgrep",
        "14.0",
        Scope.USER,
        binaries=(exe(mise_dir / "rg"),),
        source=MiseLikeAdapter.global_config,
    )
    mise = MiseLikeAdapter("mise", [global_src], log, mise_dir)
    cargo = BinFakeAdapter("cargo", [], log, cargo_dir)
    svc = PlanningService([mise, cargo], SmokeRunner(log), store_path=tmp_path / "db")

    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    assert done.entry.state == "done"

    # A project-configured copy exists with the same name/version/scope, differing only in source.
    project_copy = Installed(
        "mise",
        "ripgrep",
        "14.0",
        Scope.USER,
        binaries=(exe(proj_dir / "rg"),),
        source="/work/project/mise.toml",
    )
    mise._pkgs.append(project_copy)
    log.clear()

    undone = await svc.rollback(done.entry.id)
    assert log == [("mise", "install", "ripgrep"), ("cargo", "remove", "ripgrep")]
    assert undone.entry.state == "rolled-back"
    sources = {p.source for p in (await svc.inventory()).packages if p.manager == "mise"}
    assert MiseLikeAdapter.global_config in sources
    assert ("cargo", "ripgrep") not in managers((await svc.inventory()).packages)


async def test_rollback_fails_when_global_mise_reinstall_fails_despite_project_copy(
    tmp_path, monkeypatch
):
    """If reinstalling the global mise copy fails while only a project copy exists, cargo stays."""
    mise_dir = tmp_path / "mise-bin"
    proj_dir = tmp_path / "proj-bin"
    cargo_dir = tmp_path / "cargo-bin"
    mise_dir.mkdir()
    proj_dir.mkdir()
    monkeypatch.setenv("PATH", f"{cargo_dir}:{mise_dir}")

    log: list[tuple[str, ...]] = []
    global_src = Installed(
        "mise",
        "ripgrep",
        "14.0",
        Scope.USER,
        binaries=(exe(mise_dir / "rg"),),
        source=MiseLikeAdapter.global_config,
    )
    mise = MiseLikeAdapter("mise", [global_src], log, mise_dir)
    cargo = BinFakeAdapter("cargo", [], log, cargo_dir)
    svc = PlanningService([mise, cargo], SmokeRunner(log), store_path=tmp_path / "db")

    done = await svc.migrate(await svc.plan_migration("ripgrep", "cargo"))
    mise._pkgs.append(
        Installed(
            "mise",
            "ripgrep",
            "14.0",
            Scope.USER,
            binaries=(exe(proj_dir / "rg"),),
            source="/work/project/mise.toml",
        )
    )
    mise.fail.add(("install", "ripgrep"))
    log.clear()

    undone = await svc.rollback(done.entry.id)
    assert log == [("mise", "install", "ripgrep")]
    assert undone.entry.state == "failed"
    assert ("cargo", "ripgrep") in managers((await svc.inventory()).packages)


async def test_migrate_accepts_shim_on_path_without_refusal_or_warning(tmp_path, monkeypatch):
    """For mise shim users, PATH only has the shims dir while smoke runs the real executable."""
    apt_dir = tmp_path / "usr-bin"
    install_dir = tmp_path / "mise-installs"
    shim_dir = tmp_path / "mise-shims"
    install_dir.mkdir()
    shim_dir.mkdir()
    monkeypatch.setenv("PATH", str(shim_dir))

    log: list[tuple[str, ...]] = []
    apt = BinFakeAdapter(
        "apt", [installed("apt", "ripgrep", "13.0", apt_dir)], log, apt_dir, needs_root=True
    )
    mise = ShimmedFakeAdapter("mise", [], log, install_dir, shim_dir=shim_dir)
    svc = PlanningService([apt, mise], SmokeRunner(log), store_path=tmp_path / "db")

    result = await svc.migrate(await svc.plan_migration("ripgrep", "mise"))
    assert result.entry.state == "done"
    assert result.warnings == ()
    assert log == [
        ("mise", "install", "ripgrep"),
        ("smoke", str(install_dir / "rg"), "--version"),
        ("apt", "remove", "ripgrep"),
    ]
    assert managers((await svc.inventory()).packages) == [("mise", "ripgrep")]


async def test_migrate_warns_when_other_copy_beats_shim_on_path(tmp_path, monkeypatch):
    """An unrelated executable ahead of the shim dir still triggers the post-remove warning."""
    apt_dir = tmp_path / "usr-bin"
    install_dir = tmp_path / "mise-installs"
    shim_dir = tmp_path / "mise-shims"
    other = exe(tmp_path / "local-bin" / "rg")
    install_dir.mkdir()
    shim_dir.mkdir()
    monkeypatch.setenv("PATH", f"{other.parent}:{shim_dir}")

    log: list[tuple[str, ...]] = []
    apt = BinFakeAdapter(
        "apt", [installed("apt", "ripgrep", "13.0", apt_dir)], log, apt_dir, needs_root=True
    )
    mise = ShimmedFakeAdapter("mise", [], log, install_dir, shim_dir=shim_dir)
    svc = PlanningService([apt, mise], SmokeRunner(log), store_path=tmp_path / "db")

    result = await svc.migrate(await svc.plan_migration("ripgrep", "mise"))
    assert result.entry.state == "done"
    assert result.warnings == (
        f"`rg` resolves to {other}, not to the new copy at {install_dir / 'rg'}",
    )
