from overpkg.core import registry


def test_builtin_adapters_are_registered():
    ids = {a.id for a in registry.discover()}
    assert {"apt", "cargo", "pipx", "uv-tool", "npm", "localbin"} <= ids
