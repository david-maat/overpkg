# overpkg

One view over every package manager on a Linux machine: list packages and binaries
across apt, npm, pip, cargo, flatpak and more, check them for updates, see which
duplicate wins on `$PATH`, and migrate a tool from one manager to another with rollback.

Status: v0.1 in progress: read-only CLI.

## Usage

```sh
overpkg adapters            # which managers were found
overpkg list [NAME] [-m apt]   # installed packages across managers
overpkg dupes               # commands on PATH more than once, and which copy wins
overpkg outdated [-m npm]   # newer versions available (queries the network)
```

Every command takes `--json`. Supported in v0.1: apt, cargo, pipx, uv tool, npm -g, and
unowned executables in `~/.local/bin`. apt update info is as fresh as your last `apt update`.
Commands exit 1 when a manager could not be read, since the results are then incomplete.

"Read-only" means overpkg never changes what is installed. The package managers it calls
(npm, pipx, uv) may still write their own logs and caches when they start.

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
    store.py       SQLite in XDG dirs: snapshots, update cache, journal
    runner.py      subprocess runner (never root)
    events.py      serializable progress events
  views/           shared view-models for all frontends
  cli/             Typer (v0.1)
  tui/             Textual (v0.2)
  gui/             PySide6 (v0.3)
  helper/          pkexec/sudo root helper (v0.2)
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
Plugins load in-process, so they must be GPL-3.0-compatible.

## Licence

GPL-3.0-or-later.
