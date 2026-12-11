# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - unreleased

### Added

- Read-only core and CLI (`overpkg`) that inspects installed packages without ever changing what is installed.
- Built-in package manager adapters for `apt`, `cargo`, `pipx`, `uv tool`, `npm -g`, and unowned executables in `~/.local/bin`, registered via the `overpkg.adapters` entry-point group.
- `adapters`, `list`, `dupes`, and `outdated` CLI commands, each supporting `--json` machine-readable output.

[Unreleased]: https://github.com/david-maat/overpkg/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/david-maat/overpkg/releases/tag/v0.1.0
