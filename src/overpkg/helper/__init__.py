"""Privileged root helper (`python3 -I -m overpkg.helper`).

Launched by pkexec (GUI) or sudo (terminal) in isolated mode. Reads one versioned JSON
request of `Step`s from stdin, re-validates every step against built-in adapters only
(apt, snap, system flatpak), runs them with a fixed clean environment, and streams
JSON-line events to stdout. Never loads user plugins or entry points.

Threat model. The attacker is any code running as the invoking user. It must not gain
root through the helper:
- Steps are untrusted input: strict wire parsing, a safety floor on every argument, a
  round-trip through the built-in adapter's own `plan()`, and for apt an exact-name check
  (`apt.resolve_target`) so apt-get's regex and `+`/`-` suffix rules can never widen a step.
- The helper's own code must be root-controlled. `python -I` drops user site-packages,
  `PYTHON*` variables and the working directory, but root still imports from the
  interpreter's prefix (a user-owned venv, its `.pth` files, an editable checkout). The
  client therefore refuses to launch unless all of those are root-owned and not
  group/other-writable (`overpkg.helper.trust`); `OVERPKG_ALLOW_UNTRUSTED_HELPER=1` is a
  loud development-only opt-out.
- The helper imports only the standard library and the few overpkg modules it needs, so
  no third-party package is ever imported as root.
- Output is bounded per step and every child is reaped, also on cancellation.
Out of scope: an attacker who already controls the client process can simply wait for the
user to authenticate; the helper does not try to defend against that.
"""
