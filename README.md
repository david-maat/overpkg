# overpkg

List, update and migrate packages across every package manager on a Linux machine.

Supported: apt, snap, flatpak (user and system), cargo, pipx, uv tool, npm -g, go install,
mise, and unowned executables in `~/.local/bin` (read-only).

## Install

Debian 13+ / Ubuntu 25.04+: grab the `.deb` from the
[latest release](https://github.com/david-maat/overpkg/releases/latest). It uses the
system Python, and the TUI and GUI dependencies come in as recommends.

```sh
sudo apt install ./overpkg_X.Y.Z_all.deb
```

Elsewhere (Python 3.13+), use the wheel from the same release:

```sh
uv tool install 'overpkg[tui,gui] @ https://github.com/david-maat/overpkg/releases/download/vX.Y.Z/overpkg-X.Y.Z-py3-none-any.whl'
```

## Usage

```sh
overpkg adapters                  # managers found
overpkg list [NAME] [-m apt]      # installed packages
overpkg dupes                     # commands on PATH more than once, and which wins
overpkg outdated [-m npm]         # available updates

overpkg upgrade [NAME...] [-m apt] [--all] [--dry-run] [--yes]
overpkg migrate ripgrep --to cargo [--dry-run] [--yes]
overpkg journal                   # past migrations
overpkg undo [ID]                 # roll back a migration

overpkg tui                       # needs python3-textual or overpkg[tui]
overpkg gui                       # needs PySide6 or overpkg[gui]
```

- Every command takes `--json`; mutating commands then also need `--yes` or `--dry-run`.
- Exit code 1 means a manager couldn't be read or a step failed.
- apt update info is only as fresh as your last `apt update`.
- Changes are shown as a plan, simulated where possible, and run only after confirmation.

## Root

Steps for apt, snap and system flatpak run through a helper started with `sudo` (terminal)
or `pkexec` (GUI). It only accepts typed steps for those managers and re-validates them.

The helper runs with the same interpreter and `overpkg` code you started, so overpkg
refuses to use it unless the interpreter, its import path, `.pth` files and the package are
all root-owned and not group/world-writable. The `.deb` satisfies this; otherwise install
system-wide:

```sh
sudo pip install --prefix /usr/local overpkg
```

In a dev checkout, `OVERPKG_ALLOW_UNTRUSTED_HELPER=1` bypasses the check (with a warning).

## Migration

Only tools in `src/overpkg/data/identity.toml` can be migrated. overpkg installs the new
copy, smoke-tests it, then removes the old one, undoing finished steps on failure. Steps
are journaled in `~/.local/share/overpkg/`, so `overpkg undo` works later or after a crash.

## Development

```sh
just sync
just run adapters
just check        # lint, typecheck, tests
just fmt
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Writing an adapter

Subclass `overpkg.core.adapter.AdapterBase` (or implement the `Adapter` protocol), declare
`caps`, and register it under the `overpkg.adapters` entry-point group. Adapters return
`Step`s and use the given `Runner`; they never prompt or call sudo. Plugins can't use root
and must be GPL-3.0-compatible.

## Licence

GPL-3.0-or-later.
