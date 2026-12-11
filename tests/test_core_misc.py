from overpkg.core import identity, pathres, store


def test_search_path_dedupes_and_keeps_order():
    assert pathres.search_path({"PATH": "/a:/b::/a:/c"}) == ["/a", "/b", "/c"]


def test_curated_identity_map_loads():
    assert "ripgrep" in identity.load_curated()


def test_store_creates_schema(tmp_path):
    conn = store.connect(tmp_path / "db.sqlite3")
    assert conn.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
