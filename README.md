# overpkg

One view over every package manager on a Linux machine: list packages and binaries
across apt, npm, pip, cargo, flatpak and more, check them for updates, see which
duplicate wins on `$PATH`, and migrate a tool from one manager to another with rollback.

Status: v0.3 in development: upgrades, migration with rollback, TUI and GUI.

## Usage

```sh
overpkg adapters            # which managers were found
overpkg list [NAME] [-m apt]   # installed packages across managers
overpkg dupes               # commands on PATH more than once, and which copy wins
overpkg outdated [-m npm]   # newer versions available (queries the network)
```

Changing things (v0.2, v0.3):

```sh
overpkg upgrade [NAME...] [-m apt] [--all] [--dry-run] [--yes]   # plan, simulate, confirm, run
overpkg migrate ripgrep --to cargo [--dry-run] [--yes]           # install, smoke-test, remove
overpkg journal             # past migrations
overpkg undo [ID]           # roll a migration back
overpkg tui                 # Textual UI   (pip install 'overpkg[tui]')
overpkg gui                 # Qt desktop UI (pip install 'overpkg[gui]')
```

Every command takes `--json` (mutating commands then also need `--yes` or `--dry-run`).
Supported managers: apt, snap, flatpak (user and system), cargo, pipx, uv tool, npm -g,
go install, mise, and unowned executables in `~/.local/bin` (read-only). apt update info is
as fresh as your last `apt update`. Commands exit 1 when a manager could not be read or a
step failed, since the results are then incomplete.

The read commands (`list`, `dupes`, `outdated`) never change what is installed. The package
managers they call (npm, pipx, uv) may still write their own logs and caches when they start.

Every change is shown as a plan first, simulated where the manager supports it, and runs only
after confirmation. Steps that need root (apt, snap, system flatpak) are sent in one batch to
a small helper started with `sudo` (terminal) or `pkexec` (GUI). The helper runs
`python -I -m overpkg.helper`, loads no plugins, accepts only typed steps for those three
managers, re-checks each against the built-in adapter's own plan, and runs fixed argument
lists with a clean environment.

### The root helper and where overpkg is installed

Root runs the helper with the same Python interpreter and the same `overpkg` code you
started. `python -I` ignores your user site-packages and `PYTHON*` variables, but not the
interpreter's own prefix: a virtualenv, its `.pth` files, or an editable checkout. If any
of that is writable by you (or anyone but root), any program running as you could change
it and be run as root the next time you type your password. So before asking for a
password, overpkg checks that the interpreter, every directory on its import path, every
`.pth` file there and the `overpkg` package itself are owned by root and not writable by
group or others, all the way up to `/`. If not, it refuses and explains why.

For upgrades and migrations that need root, install overpkg system-wide and root-owned
(`sudo pip install --prefix /usr/local overpkg`, or a distribution package; a `.deb` with a
polkit policy is planned for v0.4). Inside a development checkout,
`OVERPKG_ALLOW_UNTRUSTED_HELPER=1` skips the refusal and prints a warning each time; use it
only on a machine where you accept that risk.

Before running anything, the helper also checks that each apt package exists under exactly
the given name (apt-get otherwise falls back to regex matching and reads a trailing `+` or
`-` as "install"/"remove"), and qualifies it with its architecture.

Migration works only for tools in the curated map (`src/overpkg/data/identity.toml`). It
installs the new copy, runs a smoke test, then removes the old one; on any failure it undoes
the finished steps. Each step is recorded in a journal (`~/.local/share/overpkg/`), so a
migration can be undone later, or after a crash, with `overpkg undo`.

## Layout

```
src/overpkg/
  core/            library every frontend imports
    models.py      frozen dataclasses: Installed, Step, PathResolution, ...
    adapter.py     Adapter and Runner protocols
    adapters/      one module per manager, registered as entry points
    registry.py    discovery via the `overpkg.adapters` entry-point group
    service.py     async facade: inventory(), outdated(), path_report(), plan/execute
    pathres.py     PATH winner and shadowed copies
    identity.py    curated map -> Repology -> binary-name guesses
    migration.py   plan, run and roll back migrations between managers
    store.py       SQLite in XDG dirs: migration journal
    runner.py      subprocess runner (never root)
    events.py      serializable progress events
  views/           shared view-models for all frontends
  cli/             Typer
  tui/             Textual
  gui/             PySide6
  helper/          pkexec/sudo root helper: client, wire format, validating helper
  data/            curated identity map
```

## Roadmap

- **v0.1** read-only core and CLI: `list`, `dupes`, `outdated`, `--json`; apt, cargo, pipx, uv tool, npm -g, `~/.local/bin`.
- **v0.2** upgrades with plans and the root helper; Textual TUI; flatpak, snap, go, mise.
- **v0.3** migration with journal and rollback (curated tools only); PySide6 GUI.
- **v0.4+** .deb with polkit policy, Repology, GitHub-release updates, systemd timer, JSON-RPC `serve`, macOS.

## Development

```sh
just sync
just run adapters
just check        # lint, typecheck, and tests
just fmt          # format and autofix lint issues
just --list       # show all recipes
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, test fixtures, and contribution guidelines.

## Writing an adapter

Subclass `overpkg.core.adapter.AdapterBase` (or satisfy the `Adapter` protocol), declare
`caps`, and register it under the `overpkg.adapters` entry-point group. Adapters never
prompt, render UI or call sudo; they return `Step`s and use the `Runner` they are given.
`plan()` takes an optional `scope` for managers with more than one installation. Root steps
only ever run for the built-in apt, snap and flatpak adapters; plugins cannot need root.
Plugins load in-process, so they must be GPL-3.0-compatible.

## Licence

GPL-3.0-or-later.
