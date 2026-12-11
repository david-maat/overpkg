from overpkg.core.service import Service
from tests.fakes import BrokenAdapter, FakeAdapter, RecordingRunner, pkg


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
