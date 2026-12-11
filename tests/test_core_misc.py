import os

from overpkg.core import identity, pathres, store


def test_search_path_dedupes_and_keeps_order():
    assert pathres.search_path({"PATH": "/a:/b::/a:/c:"}) == ["/a", "/b", ".", "/c"]
    assert pathres.search_path({}) == pathres.search_path({"PATH": os.defpath})


def test_curated_identity_map_loads():
    assert "ripgrep" in identity.load_curated()


def test_store_creates_schema(tmp_path):
    conn = store.connect(tmp_path / "db.sqlite3")
    assert conn.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)


def test_identify_curated_then_binary_name():
    from dataclasses import replace
    from pathlib import Path

    from tests.fakes import pkg

    curated = identity.identify(pkg("fd-find", "apt"))
    assert curated is not None
    assert (curated.canonical, curated.evidence) == ("fd", "curated")
    guess = identity.identify(replace(pkg("whatever", "npm"), binaries=(Path("/x/rg"),)))
    assert guess is not None
    assert (guess.canonical, guess.evidence) == ("ripgrep", "binary-name")
    assert identity.identify(pkg("nothing", "npm")) is None
