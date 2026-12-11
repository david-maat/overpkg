"""Runners execute argv lists. The core never runs as root itself."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence

from overpkg.core.adapter import CommandResult

# Stable, parseable output from every tool we call.
_CLEAN_ENV = {"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "NO_COLOR": "1"}


class CommandFailed(Exception):
    def __init__(self, result: CommandResult) -> None:
        super().__init__(f"{' '.join(result.argv)} exited {result.returncode}: {result.stderr}")
        self.result = result


class SubprocessRunner:
    """Runs user-level commands directly. Root steps go through the helper (v0.2)."""

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        if root:
            raise NotImplementedError("root steps go through overpkg.helper (planned for v0.2)")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **_CLEAN_ENV},
        )
        out, err = await proc.communicate()
        result = CommandResult(
            tuple(argv),
            proc.returncode or 0,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )
        if check and result.returncode != 0:
            raise CommandFailed(result)
        return result
