from dataclasses import replace

from overpkg.core.adapter import PartialFailure
from overpkg.core.service import Service
from tests.fakes import (
    BrokenAdapter,
    BrokenOutdatedAdapter,
    FakeAdapter,
    OutdatedFakeAdapter,
    RecordingRunner,
    pkg,
)


async def test_inventory_merges_and_sorts_across_adapters():
    svc = Service(
        [FakeAdapter("b", [pkg("zoxide", "b")]), FakeAdapter("a", [pkg("Bat", "a")])],
        RecordingRunner(),
    )
    inv = await svc.inventory()
    assert [p.name for p in inv.packages] == ["Bat", "zoxide"]
    assert inv.failures == ()


async def test_unavailable_adapter_is_skipped():
    svc = Service([FakeAdapter("x", [pkg("rg")], available=False)], RecordingRunner())
    assert (await svc.inventory()).packages == ()


async def test_broken_adapter_is_reported_not_fatal():
    svc = Service(
        [FakeAdapter("ok", [pkg("rg", "ok")]), BrokenAdapter("bad", [])], RecordingRunner()
    )
    inv = await svc.inventory()
    assert [p.name for p in inv.packages] == ["rg"]
    assert [f.manager for f in inv.failures] == ["bad"]


async def test_outdated_routes_packages_to_their_own_adapter():
    a = OutdatedFakeAdapter("a", [pkg("x", "a"), pkg("y", "a")], {"x": "2.0"})
    b = OutdatedFakeAdapter("b", [pkg("z", "b")], {})
    report = await Service([a, b], RecordingRunner()).outdated()
    assert [(u.package.name, u.latest) for u in report.updates] == [("x", "2.0")]
    assert a.asked == ["x", "y"]
    assert b.asked == ["z"]


async def test_outdated_failure_is_reported():
    ok = OutdatedFakeAdapter("ok", [pkg("x", "ok")], {"x": "2"})
    bad = BrokenOutdatedAdapter("bad", [pkg("y", "bad")], {})
    report = await Service([ok, bad], RecordingRunner()).outdated()
    assert [u.package.name for u in report.updates] == ["x"]
    assert [f.manager for f in report.failures] == ["bad"]


async def test_localbin_entry_claimed_by_another_manager_is_dropped(tmp_path):
    real = tmp_path / "cargo-bin" / "rg"
    real.parent.mkdir()
    real.write_text("")
    link = tmp_path / "local-bin" / "rg"
    link.parent.mkdir()
    link.symlink_to(real)
    orphan = tmp_path / "local-bin" / "mytool"
    cargo = FakeAdapter("cargo", [replace(pkg("ripgrep", "cargo"), binaries=(real,))])
    local = FakeAdapter(
        "localbin",
        [
            replace(pkg("rg", "localbin"), binaries=(link,)),
            replace(pkg("mytool", "localbin"), binaries=(orphan,)),
        ],
    )
    inv = await Service([cargo, local], RecordingRunner()).inventory()
    assert [(p.manager, p.name) for p in inv.packages] == [
        ("localbin", "mytool"),
        ("cargo", "ripgrep"),
    ]


class _ProbeExplodes(FakeAdapter):
    async def available(self) -> bool:
        raise PermissionError("no access")


class _PartialLister(FakeAdapter):
    async def list_installed(self, runner):
        raise PartialFailure(["venv broken"], packages=self._pkgs)


async def test_failed_probe_is_reported_and_others_still_listed():
    svc = Service(
        [_ProbeExplodes("bad", []), FakeAdapter("ok", [pkg("rg", "ok")])], RecordingRunner()
    )
    inv = await svc.inventory()
    assert [p.name for p in inv.packages] == ["rg"]
    assert [f.manager for f in inv.failures] == ["bad"]
    assert "no access" in inv.failures[0].error


async def test_partial_failure_keeps_results_and_reports_errors():
    svc = Service([_PartialLister("pipx", [pkg("ansible", "pipx")])], RecordingRunner())
    inv = await svc.inventory()
    assert [p.name for p in inv.packages] == ["ansible"]
    assert [(f.manager, f.error) for f in inv.failures] == [("pipx", "venv broken")]
