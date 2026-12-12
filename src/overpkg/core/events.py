"""Progress events: plain data, so a future JSON-RPC `serve` mode can stream them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class Event:
    kind: Literal[
        "adapter-start",
        "adapter-done",
        "adapter-failed",
        "step-start",
        "step-output",  # detail: one line of the step's output
        "step-done",  # detail: "ok" or "failed: <reason>"
        "smoke-start",
        "smoke-done",
        "rollback-start",
        "rollback-done",
    ]
    manager: str
    detail: str = ""


type EventSink = Callable[[Event], None]


def null_sink(_: Event) -> None:
    pass
