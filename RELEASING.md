# Releasing overpkg

Releases are built and published to GitHub automatically by [`.github/workflows/release.yml`](.github/workflows/release.yml) when a `v*` tag is pushed.

Releases are published to GitHub Releases only (no PyPI or apt repository for now). No
setup is needed: the workflow uses the built-in `GITHUB_TOKEN`. Each release carries the
sdist, the wheel and a Debian package. Users install a release with

```sh
sudo apt install ./overpkg_X.Y.Z_all.deb   # Debian 13+ / Ubuntu 25.04+
uv tool install https://github.com/david-maat/overpkg/releases/download/vX.Y.Z/overpkg-X.Y.Z-py3-none-any.whl
```

The `.deb` is built from `debian/` by `scripts/build-deb.sh` in a `debian:trixie` container;
its version comes from `__version__` (`debian/changelog` is generated, not committed), with
PEP 440 pre-releases mapped to Debian tildes (`1.0rc1` → `1.0~rc1`,
`1.0.dev0` → `1.0~~dev0`). Run `just deb` to build it locally into `dist/` (needs podman or docker).

## Cutting a release

1. **Bump the version** in `src/overpkg/__init__.py` (`__version__ = "X.Y.Z"`). This is the single source of truth; `pyproject.toml` reads it dynamically via hatchling.
2. **Update `CHANGELOG.md`**: move changes from `## [Unreleased]` into a dated `## [X.Y.Z] - YYYY-MM-DD` section (the release workflow extracts notes from this section, falling back to GitHub auto-generated notes if missing).
3. **Verify locally**:
   ```sh
   uv sync --locked
   uv run ruff format --check .
   uv run ruff check .
   uv run pyright
   uv run pytest -q
   ```
4. **Commit** the version and changelog changes:
   ```sh
   git commit -m "Release vX.Y.Z"
   ```
5. **Tag and push** using a signed (`-s`) or annotated (`-a`) tag whose version (without the leading `v`) matches `__version__`:
   ```sh
   git tag -s vX.Y.Z -m "vX.Y.Z"   # or: git tag -a vX.Y.Z -m "vX.Y.Z"
   git push origin main vX.Y.Z
   ```

The workflow runs the full check suite, verifies the tag matches `__version__`, builds and smoke-tests the wheel, builds the `.deb` and smoke-tests it in a clean Debian container (including the root helper's trust check), and creates the GitHub Release with `dist/*` and the `.deb` attached. Pre-release versions (`1.0a1`, `1.0rc1`, `1.0.dev0`) are automatically marked as prereleases on GitHub.

## Dry-run build

To test the build and wheel smoke test without creating a GitHub Release, trigger **Actions → Release → Run workflow** (`workflow_dispatch`).
