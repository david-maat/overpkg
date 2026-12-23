set shell := ["bash", "-euo", "pipefail", "-c"]

# Show available recipes
default:
    @just --list

# Sync project dependencies with uv
sync:
    uv sync

# Format code and apply lint autofixes
fmt:
    uv run ruff check --fix .
    uv run ruff format .

# Check formatting and lint rules
lint:
    uv run ruff format --check .
    uv run ruff check .

# Run static type checks
typecheck:
    uv run pyright

# Run the test suite
test *args:
    uv run pytest {{args}}

# Run lint, typecheck, and tests
check: lint typecheck test

# Run the overpkg CLI
run *args:
    uv run overpkg {{args}}

# Build wheel and sdist into dist/
build:
    uv build

# Build the .deb into dist/ in a debian:trixie container (podman or docker)
deb:
    scripts/build-deb.sh --container

# Remove build artifacts and caches (preserves .venv)
clean:
    rm -rf dist build .pytest_cache .ruff_cache
    find . -path './.venv' -prune -o -path './.git' -prune -o -type d -name '__pycache__' -prune -exec rm -rf {} +

# Install git hooks via lefthook
hooks:
    lefthook install
