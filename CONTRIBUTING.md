# Contributing to overpkg

## Prerequisites

- [uv](https://docs.astral.sh/uv/) (Python 3.13+)
- [just](https://just.systems/)
- [lefthook](https://lefthook.dev/) (optional, for local git hooks)

## Setup

```sh
just sync
just hooks   # optional: installs pre-commit and pre-push hooks
```

## Daily commands

```sh
just --list        # show all available recipes
just check         # run lint, typecheck, and tests (matches CI)
just fmt           # apply formatting and lint autofixes
just test          # run pytest (extra args forwarded, e.g. just test -k apt)
just run adapters  # run the overpkg CLI
```

## Tests and fixtures

Tests must never hit the network or depend on package managers installed on the host.
Adapter tests replay recorded command output stored under `tests/fixtures/<manager>/`
through fake runners.

When adding or updating a fixture:

- Record realistic output from the package manager under `tests/fixtures/<manager>/`.
- Sanitize any local home paths to `/home/user` (and remove usernames or tokens).
- Keep recorded whitespace intact (`.editorconfig` and `.gitattributes` preserve fixture formatting).

## Adding an adapter

See the [Writing an adapter](README.md#writing-an-adapter) section in `README.md` for
the `AdapterBase` / `Adapter` contract, entry-point registration, and constraints.

## Licence

overpkg is licensed under **GPL-3.0-or-later**. By contributing, you agree that your
contributions will be licensed under the same licence.
