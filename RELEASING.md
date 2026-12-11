# Releasing overpkg

Releases are built and published automatically by [`.github/workflows/release.yml`](.github/workflows/release.yml) when a `v*` tag is pushed.

## One-time setup

Before the first release, configure GitHub and PyPI trusted publishing (OIDC — no API tokens needed):

1. **Create the `pypi` environment on GitHub**
   - In `david-maat/overpkg` → **Settings → Environments**, create an environment named `pypi`.
   - Optionally add deployment protection rules (e.g., required reviewers or restricting deployments to `v*` tags).

2. **Add a PyPI pending trusted publisher**
   - Because `overpkg` does not exist on PyPI yet, use PyPI's **pending publisher** flow at <https://pypi.org/manage/account/publishing/> (**Account settings → Publishing → Add a new pending publisher**):
     - **PyPI Project Name**: `overpkg`
     - **Owner**: `david-maat`
     - **Repository name**: `overpkg`
     - **Workflow name**: `release.yml`
     - **Environment name**: `pypi`
   - On the first successful publish, PyPI creates the `overpkg` project and automatically converts the pending publisher into a project-level trusted publisher.

## Cutting a release

1. **Bump the version** in `src/overpkg/__init__.py` (`__version__ = "X.Y.Z"`). This is the single source of truth; `pyproject.toml` reads it dynamically via hatchling.
2. **Update `CHANGELOG.md`**: move changes from `## [Unreleased]` into a dated `## [X.Y.Z] - YYYY-MM-DD` section (the release workflow extracts notes from this section, falling back to GitHub auto-generated notes if missing).
3. **Verify locally**:
   ```sh
   uv sync --locked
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

The workflow runs the full check suite, verifies the tag matches `__version__`, builds and smoke-tests the wheel, publishes to PyPI, and creates the GitHub Release with `dist/*` attached. Versions containing `a`, `b`, `rc`, or `dev` are automatically marked as prereleases on GitHub.

## Dry-run build

To test the build and wheel smoke test without publishing to PyPI or creating a GitHub Release, trigger **Actions → Release → Run workflow** (`workflow_dispatch`).
