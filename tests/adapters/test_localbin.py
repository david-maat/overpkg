from overpkg.core.adapters.localbin import LocalBinAdapter
from tests.fakes import RecordingRunner


async def test_lists_executables_only(tmp_path):
    (tmp_path / "tool").write_text("#!/bin/sh\n")
    (tmp_path / "tool").chmod(0o755)
    (tmp_path / "notes.txt").write_text("")
    (tmp_path / "subdir").mkdir()
    (tmp_path / "broken").symlink_to(tmp_path / "missing")
    (tmp_path / "link").symlink_to(tmp_path / "tool")
    adapter = LocalBinAdapter(bin_dir=tmp_path)
    assert await adapter.available()
    pkgs = await adapter.list_installed(RecordingRunner())
    assert [p.name for p in pkgs] == ["link", "tool"]
    assert pkgs[1].binaries == (tmp_path / "tool",)
    assert pkgs[1].version == ""


async def test_missing_dir(tmp_path):
    adapter = LocalBinAdapter(bin_dir=tmp_path / "nope")
    assert not await adapter.available()
    assert await adapter.list_installed(RecordingRunner()) == []
