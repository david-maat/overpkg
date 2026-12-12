"""`overpkg migrate`, `overpkg undo`, `overpkg journal` (v0.3). Registered by overpkg.cli.app."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Annotated

import typer

from overpkg.core.events import Event
from overpkg.core.models import (
    ExecutionReport,
    Installed,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    Plan,
    SimResult,
    Step,
    StepResult,
)
from overpkg.core.service import Service

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
YesOpt = Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompt.")]


def _service() -> Service:
    return Service(on_event=_echo_event)


def _echo_event(ev: Event) -> None:
    prefix = f"[{ev.manager}] " if ev.manager else ""
    detail = f" {ev.detail}" if ev.detail else ""
    match ev.kind:
        case "step-start":
            typer.echo(f"  {prefix}{ev.detail} ...".rstrip(), err=True)
        case "step-done":
            typer.echo(f"  {prefix}{ev.detail}".rstrip(), err=True)
        case "smoke-start":
            typer.echo(f"  {prefix}smoke:{detail} ...", err=True)
        case "smoke-done":
            typer.echo(f"  {prefix}smoke:{detail or ' done'}", err=True)
        case "rollback-start":
            typer.echo(f"  {prefix}rollback:{detail} ...", err=True)
        case "rollback-done":
            typer.echo(f"  {prefix}rollback:{detail or ' done'}", err=True)
        case "step-output" if ev.detail.startswith("warning:"):
            typer.echo(f"  {prefix}{ev.detail}", err=True)
        case _:
            return


def _echo_json(data: object) -> None:
    typer.echo(json.dumps(data, indent=2))


def _format_step(step: Step) -> str:
    ver = f" {step.version}" if step.version else ""
    meta = f"{step.manager}, root" if step.needs_root else step.manager
    return f"  {step.op} {step.name}{ver} ({meta})"


def _echo_plan_section(title: str, plan: Plan, *, is_remove: bool = False) -> None:
    typer.echo(title)
    for step in plan.steps:
        typer.echo(_format_step(step))
    for mgr, sim in plan.simulations:
        status = "ok" if sim.ok else "FAILED"
        suffix = f" {sim.summary}" if sim.summary else ""
        typer.echo(f"  simulate {mgr}: {status}{suffix}")
        if sim.extra_changes:
            # Entries carry their own verb, e.g. "remove elpa-rg" or "install libfoo 1.2".
            typer.echo(f"  side effects: {', '.join(sim.extra_changes)}")
            if is_remove:
                typer.echo("  warning: these are not reinstalled by undo")
    for warning in plan.warnings:
        typer.echo(f"  warning: {warning}")


def _echo_migration_plan(mplan: MigrationPlan) -> None:
    src = mplan.source
    src_desc = " ".join(part for part in (src.manager, src.name, src.version) if part)
    typer.echo(f"Migrate {mplan.tool}: {src_desc} -> {mplan.to_manager} {mplan.to_name}")
    _echo_plan_section("Install:", mplan.install)
    _echo_plan_section("Remove:", mplan.remove, is_remove=True)
    typer.echo(f"Smoke test: {' '.join(mplan.smoke)}")
    typer.echo("Rollback:")
    for step in mplan.rollback_steps:
        typer.echo(_format_step(step))


def _remove_extra_changes(mplan: MigrationPlan) -> list[str]:
    return list(
        dict.fromkeys(pkg for _, sim in mplan.remove.simulations for pkg in sim.extra_changes)
    )


def _installed_dict(pkg: Installed) -> dict[str, object]:
    return {
        "manager": pkg.manager,
        "name": pkg.name,
        "version": pkg.version,
        "scope": pkg.scope.value,
        "binaries": [str(b) for b in pkg.binaries],
        "explicit": pkg.explicit,
        "source": pkg.source,
        "arch": pkg.arch,
    }


def _step_dict(step: Step) -> dict[str, object]:
    return {
        "manager": step.manager,
        "op": step.op,
        "name": step.name,
        "version": step.version,
        "scope": step.scope.value,
        "needs_root": step.needs_root,
        "reversible": step.reversible,
    }


def _sim_dict(sim: SimResult) -> dict[str, object]:
    return {
        "ok": sim.ok,
        "summary": sim.summary,
        "extra_changes": list(sim.extra_changes),
    }


def _plan_dict(plan: Plan) -> dict[str, object]:
    return {
        "steps": [_step_dict(s) for s in plan.steps],
        "simulations": {mgr: _sim_dict(sim) for mgr, sim in plan.simulations},
        "warnings": list(plan.warnings),
        "needs_root": plan.needs_root,
        "ok": plan.ok,
    }


def _mplan_dict(mplan: MigrationPlan) -> dict[str, object]:
    return {
        "tool": mplan.tool,
        "source": _installed_dict(mplan.source),
        "to_manager": mplan.to_manager,
        "to_name": mplan.to_name,
        "install": _plan_dict(mplan.install),
        "remove": _plan_dict(mplan.remove),
        "smoke": list(mplan.smoke),
        "rollback_steps": [_step_dict(s) for s in mplan.rollback_steps],
        "allow_extra_changes": mplan.allow_extra_changes,
        "allow_off_path": mplan.allow_off_path,
    }


def _entry_dict(entry: JournalEntry) -> dict[str, object]:
    return {
        "id": entry.id,
        "created": entry.created,
        "tool": entry.tool,
        "from_manager": entry.from_manager,
        "from_name": entry.from_name,
        "from_version": entry.from_version,
        "to_manager": entry.to_manager,
        "to_name": entry.to_name,
        "state": entry.state,
        "steps_done": [_step_dict(s) for s in entry.steps_done],
        "error": entry.error,
        "pending": _step_dict(entry.pending) if entry.pending is not None else None,
        "created_target": entry.created_target,
    }


def _step_result_dict(res: StepResult) -> dict[str, object]:
    return {
        "step": _step_dict(res.step),
        "ok": res.ok,
        "returncode": res.returncode,
        "stdout": res.stdout,
        "stderr": res.stderr,
    }


def _report_dict(report: ExecutionReport) -> dict[str, object]:
    return {
        "ok": report.ok,
        "results": [_step_result_dict(r) for r in report.results],
        "skipped": [_step_dict(s) for s in report.skipped],
    }


def _result_dict(result: MigrationResult) -> dict[str, object]:
    return {
        "entry": _entry_dict(result.entry),
        "report": _report_dict(result.report),
        "smoke_ok": result.smoke_ok,
        "warnings": list(result.warnings),
    }


def register(app: typer.Typer) -> None:
    """Add the migration commands to `app`."""

    @app.command("migrate")
    def migrate_cmd(
        tool: Annotated[str, typer.Argument(help="Canonical tool name to migrate.")],
        to: Annotated[str, typer.Option("--to", help="Target package manager.")],
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="Show the migration plan without making changes.")
        ] = False,
        allow_removing_dependents: Annotated[
            bool,
            typer.Option(
                "--allow-removing-dependents",
                help=(
                    "Also remove packages that the source's removal takes with it "
                    "(they are not restored by undo)."
                ),
            ),
        ] = False,
        allow_off_path: Annotated[
            bool,
            typer.Option(
                "--allow-off-path",
                help="Remove the old copy even if the new one is not on PATH.",
            ),
        ] = False,
        yes: YesOpt = False,
        as_json: JsonOpt = False,
    ) -> None:
        """Migrate a curated tool from its current package manager to another."""
        svc = _service()
        known = sorted(a.id for a in svc.adapters)
        if to not in known:
            typer.echo(f"error: unknown manager {to!r} (known: {', '.join(known)})", err=True)
            raise typer.Exit(2)

        if as_json and not (yes or dry_run):
            typer.echo("error: --json requires --yes or --dry-run", err=True)
            raise typer.Exit(2)

        try:
            mplan = asyncio.run(svc.plan_migration(tool, to))
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from None

        mplan = dataclasses.replace(
            mplan,
            allow_extra_changes=allow_removing_dependents,
            allow_off_path=allow_off_path,
        )

        if not as_json:
            _echo_migration_plan(mplan)

        if not (mplan.install.ok and mplan.remove.ok):
            if as_json:
                _echo_json({"plan": _mplan_dict(mplan), "result": None})
            typer.echo("error: simulation failed; nothing was changed", err=True)
            raise typer.Exit(1)

        remove_extras = _remove_extra_changes(mplan)

        if dry_run:
            if as_json:
                _echo_json({"plan": _mplan_dict(mplan), "result": None})
            elif remove_extras and not allow_removing_dependents:
                typer.echo("note: --allow-removing-dependents is required to run this migration")
            return

        if remove_extras and not allow_removing_dependents:
            msg = (
                f"removing {mplan.source.manager} {mplan.source.name} would also change: "
                f"{', '.join(remove_extras)}; rerun with --allow-removing-dependents to accept"
            )
            if as_json:
                _echo_json({"plan": _mplan_dict(mplan), "result": None, "error": msg})
            typer.echo(f"error: {msg}", err=True)
            raise typer.Exit(1)

        if not yes and not typer.confirm("Proceed?", default=False):
            typer.echo("Aborted; nothing was changed.")
            raise typer.Exit(1)

        try:
            result = asyncio.run(svc.migrate(mplan))
        except ValueError as exc:
            msg = str(exc)
            if as_json:
                _echo_json({"plan": _mplan_dict(mplan), "result": None, "error": msg})
            typer.echo(f"error: {msg}", err=True)
            raise typer.Exit(1) from None

        if as_json:
            _echo_json({"plan": _mplan_dict(mplan), "result": _result_dict(result)})
        else:
            entry = result.entry
            typer.echo(f"Migration #{entry.id}: {entry.state}")
            if result.smoke_ok is not None:
                typer.echo(f"Smoke test: {'ok' if result.smoke_ok else 'FAILED'}")
            for warning in result.warnings:
                typer.echo(f"warning: {warning}", err=True)
            if entry.error:
                typer.echo(f"error: {entry.error}", err=True)

        if result.entry.state != "done":
            raise typer.Exit(1)

    @app.command("undo")
    def undo_cmd(
        journal_id: Annotated[
            int | None,
            typer.Argument(
                metavar="ID",
                help="Journal id to undo (defaults to newest completed migration).",
            ),
        ] = None,
        yes: YesOpt = False,
        as_json: JsonOpt = False,
    ) -> None:
        """Roll back a completed migration."""
        if as_json and not yes:
            typer.echo("error: --json requires --yes", err=True)
            raise typer.Exit(2)

        svc = _service()
        entries = svc.journal(limit=200)
        if journal_id is None:
            entry = next((e for e in entries if e.state == "done"), None)
            if entry is None:
                typer.echo("error: no completed migration to undo", err=True)
                raise typer.Exit(1)
            target_id = entry.id
        else:
            target_id = journal_id
            entry = next((e for e in entries if e.id == journal_id), None)

        if not as_json:
            if entry is not None:
                from_desc = " ".join(
                    part
                    for part in (entry.from_manager, entry.from_name, entry.from_version)
                    if part
                )
                typer.echo(
                    f"Undo migration #{entry.id}: {entry.tool} {entry.to_manager} -> "
                    f"back to {from_desc} (state {entry.state})"
                )
            else:
                typer.echo(f"Undo migration #{target_id}")

            if not yes and not typer.confirm("Proceed?", default=False):
                typer.echo("Aborted; nothing was changed.")
                raise typer.Exit(1)

        try:
            result = asyncio.run(svc.rollback(target_id))
        except KeyError as exc:
            raw = exc.args[0] if exc.args else exc
            msg = f"unknown migration #{raw}" if isinstance(raw, int) else str(raw)
            typer.echo(f"error: {msg}", err=True)
            raise typer.Exit(1) from None
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from None

        if as_json:
            _echo_json({"result": _result_dict(result)})
        else:
            typer.echo(f"Migration #{result.entry.id}: {result.entry.state}")
            for warning in result.warnings:
                typer.echo(f"warning: {warning}", err=True)
            if result.entry.error:
                typer.echo(f"error: {result.entry.error}", err=True)

        if result.entry.state != "rolled-back":
            raise typer.Exit(1)

    @app.command("journal")
    def journal_cmd(
        limit: Annotated[
            int, typer.Option("--limit", help="Maximum number of entries to show.")
        ] = 20,
        as_json: JsonOpt = False,
    ) -> None:
        """Show past migrations."""
        svc = _service()
        entries = svc.journal(limit=limit)
        if as_json:
            _echo_json({"journal": [_entry_dict(e) for e in entries]})
            return
        if not entries:
            typer.echo("No migrations yet.")
            return
        for e in entries:
            typer.echo(
                f"#{e.id}  {e.created}  {e.tool:<12}  {e.from_manager} -> {e.to_manager}  {e.state}"
            )
            if e.pending is not None:
                p = e.pending
                typer.echo(
                    f"  pending: {p.op} {p.name} ({p.manager}) — "
                    f"effect unknown; run overpkg undo {e.id} to reconcile"
                )
            if e.error:
                typer.echo(f"  error: {e.error}")
