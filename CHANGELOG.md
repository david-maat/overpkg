# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- GitHub releases: a Releases page in the GUI, a Releases tab in the TUI and `overpkg releases`
  (`list`, `log`, `update`, `add`, `set`, `remove`). They follow software installed from GitHub,
  show the changelogs of every release newer than the installed version, and install the latest
  release the way the current copy was installed.
- Software installed from GitHub releases is found by itself: `.deb` files outside any apt
  repository, pipx/uv/cargo installs from GitHub URLs, Go binaries, AppImages and well-known
  tools in the usual binary folders. What a package manager keeps up to date is left out.

### Fixed

- GUI: the result of an operation that finished instantly could overtake its last progress
  lines, which were then missing from the log.

## [0.4.0] - 2026-12-29

### Added

- A Debian package (`overpkg_X.Y.Z_all.deb`, Debian 13+ / Ubuntu 25.04+) attached to each
  release. It installs into the system Python, root-owned, so the root helper's trust check
  passes, and adds a desktop entry for the GUI. Build it locally with `just deb`.
- `overpkg tui` / `overpkg gui` suggest the apt packages to install when overpkg came from
  the `.deb` and the frontend's dependencies are missing.

## [0.3.0] - 2026-12-12

### Changed

- The GUI follows the new overpkg design: a sidebar (machine card, Installed, Updates,
  Duplicates and Migrate with live counts, Settings) replaces the tab bar, menu and
  toolbar. Each page pairs its list with an inspector panel: package details, the update
  queue, a side-by-side comparison of duplicate copies, and a migration summary.
- Migrations are reviewed inline (execution plan, preflight checks, root approval notice)
  and applied with "Apply migration" instead of a confirmation dialog.

### Added

- GUI Settings page: dark, light or system theme; comfortable or compact table density;
  scan on launch. Settings are stored in `~/.config/overpkg/overpkg.ini`.
- GUI filters: package status (up to date, update, duplicate), update size (major, minor,
  patch), and a `/` shortcut to focus the search box.

## [0.2.0] - 2026-12-12

### Added

- `overpkg upgrade`: plan, simulate (apt), confirm and run upgrades across managers, with
  `--dry-run`, `--yes` and `--json`.
- Install, upgrade and remove support for apt, cargo, pipx, uv tool and npm -g.
- New adapters: flatpak (user and system installations), snap, go install and mise.
- Root helper (`python -I -m overpkg.helper`) started via sudo or pkexec. It accepts only
  validated steps for apt, snap and system flatpak, re-checks apt names against the exact
  installed or available package, and runs fixed commands with a clean environment. It
  refuses to start when any file it would import is writable by a non-root user
  (override for development: `OVERPKG_ALLOW_UNTRUSTED_HELPER=1`).
- Migration of curated tools between managers (`overpkg migrate`), with a smoke test of
  the new copy by absolute path, automatic rollback on failure, a SQLite journal that
  records each step before it runs, `overpkg journal` and `overpkg undo` (also for
  interrupted or failed migrations). Refuses when the new copy would be off PATH
  (`--allow-off-path`) or when removing the old copy would remove other packages
  (`--allow-removing-dependents`).
- Curated identity map expanded to 25 common CLI tools.
- Textual TUI (`overpkg tui`, `tui` extra) and PySide6 GUI (`overpkg gui`, `gui` extra).

### Changed

- The `gui` extra now depends on `pyside6-essentials` instead of the full `pyside6`.
- `Adapter.plan()` gained an optional keyword-only `scope` argument; adapters may define
  `target_for(pkg)` to name one exact installed instance (apt `name:arch`, flatpak ref).
- `Installed` gained an optional `branch` field (flatpak).

### Known limitations

- Root steps need overpkg installed system-wide and root-owned; a .deb with a polkit policy
  is planned.
- With pkexec (the GUI), cancelling a running root step is noticed by the helper only when
  it next writes output, because pkexec does not forward signals.
- Undo cannot tell a migration's install apart from an identical install made by another
  program in the moment between the final check and the install.
- Packages that apt removed as side effects (only with `--allow-removing-dependents`) are
  not restored by undo.

## [0.1.0] - 2026-12-11

### Added

- Read-only core and CLI (`overpkg`) that inspects installed packages without ever changing what is installed.
- Built-in package manager adapters for `apt`, `cargo`, `pipx`, `uv tool`, `npm -g`, and unowned executables in `~/.local/bin`, registered via the `overpkg.adapters` entry-point group.
- `adapters`, `list`, `dupes`, and `outdated` CLI commands, each supporting `--json` machine-readable output.

[Unreleased]: https://github.com/david-maat/overpkg/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/david-maat/overpkg/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/david-maat/overpkg/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/david-maat/overpkg/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/david-maat/overpkg/releases/tag/v0.1.0
