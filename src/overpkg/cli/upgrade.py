"""`overpkg upgrade` (v0.2). Registered on the main app by overpkg.cli.app."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Annotated

import typer

from overpkg.core.events import Event, EventSink, null_sink
from overpkg.core.models import AdapterFailure, ExecutionReport, Plan, Update
from overpkg.core.service import Service
from overpkg.helper import wire


def register(app: typer.Typer) -> None:
    """Add the `upgrade` command to `app`."""

    @app.command()
    def upgrade(
        names: Annotated[list[str] | None, typer.Argument(help="Package names to upgrade.")] = None,
        manager: Annotated[
            str | None,
            typer.Option("--manager", "-m", help="Only upgrade packages from this manager."),
        ] = None,
        all_: Annotated[
            bool, typer.Option("--all", help="Upgrade every outdated package.")
        ] = False,
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="Show the plan without making changes.")
        ] = False,
        yes: Annotated[
            bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")
        ] = False,
        as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
    ) -> None:
        """Plan, simulate and run package upgrades."""
        requested = list(names or ())
        if not requested and not all_:
            typer.echo("error: name packages to upgrade or pass --all", err=True)
            raise typer.Exit(2)
        if requested and all_:
            typer.echo("error: name packages or pass --all, not both", err=True)
            raise typer.Exit(2)
        if as_json and not yes and not dry_run:
            typer.echo("error: --json needs --yes (or --dry-run)", err=True)
            raise typer.Exit(2)

        svc = Service(on_event=_make_printer(as_json))
        _narrow_manager(svc, manager)

        outdated = asyncio.run(svc.outdated())
        if not as_json:
            for failure in outdated.failures:
                typer.echo(f"warning: {failure.manager}: {failure.error}", err=True)

        selected, missing = _select(outdated.updates, requested)
        if not as_json:
            for name in missing:
                typer.echo(f"note: {name}: no update available", err=True)

        if not selected:
            if as_json:
                _echo_json(_output_json(Plan(()), None, outdated.failures))
            else:
                typer.echo("Everything is up to date.")
            raise typer.Exit(1 if outdated.failures else 0)

        plan = svc.plan_upgrades(selected)
        plan = asyncio.run(svc.simulate(plan))
        if not as_json:
            _print_plan(plan, selected)

        if not plan.steps:
            if as_json:
                _echo_json(_output_json(plan, None, outdated.failures))
            raise typer.Exit(1)

        if not plan.ok:
            if as_json:
                _echo_json(_output_json(plan, None, outdated.failures))
            typer.echo("error: simulation failed; nothing was changed", err=True)
            raise typer.Exit(1)

        if dry_run:
            if as_json:
                _echo_json(_output_json(plan, None, outdated.failures))
            return

        if not yes and not typer.confirm("Proceed?", default=False):
            typer.echo("Aborted.")
            raise typer.Exit(1)

        report = asyncio.run(svc.execute(plan))
        if as_json:
            _echo_json(_output_json(plan, report, outdated.failures))
        else:
            _print_report(report)
        if not report.ok or outdated.failures:
            raise typer.Exit(1)


def _make_printer(as_json: bool) -> EventSink:
    """Return an event sink that echoes step progress to stderr, or a no-op for JSON mode."""
    if as_json:
        return null_sink

    def _print(event: Event) -> None:
        if event.kind == "step-start":
            typer.echo(f"→ {event.manager}: {event.detail}", err=True)
        elif event.kind == "step-output":
            typer.echo(f"    {event.detail}", err=True)
        elif event.kind == "step-done":
            typer.echo(f"  {event.detail}", err=True)

    return _print


def _narrow_manager(svc: Service, manager: str | None) -> None:
    """Narrow `svc.adapters` to one manager id, or exit 2 when the id is unknown."""
    if manager is None:
        return
    known = sorted(a.id for a in svc.adapters)
    if manager not in known:
        typer.echo(f"error: unknown manager {manager!r} (known: {', '.join(known)})", err=True)
        raise typer.Exit(2)
    svc.adapters = [a for a in svc.adapters if a.id == manager]


def _select(updates: Sequence[Update], names: Sequence[str]) -> tuple[list[Update], list[str]]:
    """Keep updates matching `names` (case-insensitively) and list unmatched requested names."""
    if not names:
        return list(updates), []
    wanted = {n.lower() for n in names}
    selected = [u for u in updates if u.package.name.lower() in wanted]
    matched = {u.package.name.lower() for u in selected}
    missing: list[str] = []
    seen_missing: set[str] = set()
    for name in names:
        key = name.lower()
        if key not in matched and key not in seen_missing:
            seen_missing.add(key)
            missing.append(name)
    return selected, missing


def _print_plan(plan: Plan, updates: Sequence[Update] = ()) -> None:
    """Render steps, simulations (with every side-effect change), warnings and root notice.

    Steps whose manager treats the new version as display-only (flatpak, snap) carry no
    version; it is shown from the matching `Update` instead.
    """
    latest = _latest_by_target(updates)
    typer.echo("Plan:")
    for step in plan.steps:
        shown = step.version or latest.get((step.manager, _base_name(step.name)))
        ver = f" {shown}" if shown else ""
        root = " (root)" if step.needs_root else ""
        typer.echo(f"  {step.manager:<8} {step.op} {step.name}{ver}{root}")
    for mgr, sim in plan.simulations:
        prefix = "" if sim.ok else "✗ "
        typer.echo(f"  {prefix}{mgr}: {sim.summary}")
        for change in sim.extra_changes:
            typer.echo(f"      also: {change}")
    for warning in plan.warnings:
        typer.echo(f"warning: {warning}", err=True)
    if plan.needs_root:
        typer.echo("Some steps need root: you will be asked for your password.")


def _base_name(target: str) -> str:
    """Package name without an apt `:arch` or flatpak `/arch/branch` qualifier."""
    return target.split("/", 1)[0].split(":", 1)[0]


def _latest_by_target(updates: Sequence[Update]) -> dict[tuple[str, str], str]:
    """(manager, name) -> latest version, only where that name has one unambiguous latest."""
    seen: dict[tuple[str, str], set[str]] = {}
    for u in updates:
        seen.setdefault((u.package.manager, u.package.name), set()).add(u.latest)
    return {key: next(iter(v)) for key, v in seen.items() if len(v) == 1}


def _plan_json(plan: Plan) -> dict[str, object]:
    """Convert a `Plan` to its JSON-serializable dict representation."""
    return {
        "steps": [wire.step_to_dict(s) for s in plan.steps],
        "simulations": [
            {
                "manager": mgr,
                "ok": sim.ok,
                "summary": sim.summary,
                "extra_changes": list(sim.extra_changes),
            }
            for mgr, sim in plan.simulations
        ],
        "warnings": list(plan.warnings),
    }


def _report_json(report: ExecutionReport) -> dict[str, object]:
    """Convert an `ExecutionReport` to its JSON-serializable dict representation."""
    return {
        "results": [
            {
                "step": wire.step_to_dict(r.step),
                "ok": r.ok,
                "returncode": r.returncode,
                "stderr": r.stderr,
            }
            for r in report.results
        ],
        "skipped": [wire.step_to_dict(s) for s in report.skipped],
    }


def _output_json(
    plan: Plan, report: ExecutionReport | None, failures: Sequence[AdapterFailure]
) -> dict[str, object]:
    """Assemble the single top-level JSON document emitted by `--json`."""
    return {
        "plan": _plan_json(plan),
        "report": _report_json(report) if report is not None else None,
        "failures": [{"manager": f.manager, "error": f.error} for f in failures],
    }


def _print_report(report: ExecutionReport) -> None:
    """Print per-step execution results and any skipped steps."""
    for res in report.results:
        step = res.step
        if res.ok:
            typer.echo(f"✓ {step.manager} {step.op} {step.name}")
        else:
            detail = _last_line(res.stderr) or f"exit {res.returncode}"
            typer.echo(f"✗ {step.manager} {step.op} {step.name}: {detail}")
    for step in report.skipped:
        typer.echo(f"skipped: {step.manager} {step.name}")


def _last_line(text: str) -> str:
    """Return the last non-empty stripped line of `text`, or '' when empty."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _echo_json(data: object) -> None:
    """Serialize `data` as formatted JSON to stdout."""
    typer.echo(json.dumps(data, indent=2))
