"""JSON wire format shared by the helper client and the helper. Plain dicts, versioned.

Protocol (one helper session):
- client -> helper stdin: one JSON object `{"version": 1, "steps": [<step>, ...]}`, then EOF.
- helper -> stdout, one JSON object per line:
  `{"event": "step-start", "step": <step>}`, `{"event": "result", "result": <result>}`,
  finally `{"event": "done"}`; or `{"event": "error", "message": "..."}` on refusal.

Parsing is strict in both directions: unknown keys, missing keys, wrong types, or a bad
op/scope raise ValueError. The helper trusts nothing it reads.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Literal, cast, get_args

from overpkg.core.models import Op, Scope, Step, StepResult

WIRE_VERSION = 1
MAX_REQUEST_BYTES = 1 << 20  # a request is a short list of steps; refuse anything huge
MAX_OUTPUT_CHARS = 32 * 1024
MAX_EVENT_LINE_BYTES = 1 << 20  # client StreamReader per-line limit (1 MiB)

type EventKind = Literal["step-start", "result", "done", "error"]

_OPS: frozenset[str] = frozenset(get_args(Op.__value__))
_SCOPES: frozenset[str] = frozenset(s.value for s in Scope)
_EVENT_KINDS: frozenset[str] = frozenset(get_args(EventKind.__value__))

_STEP_KEYS = frozenset({"manager", "op", "name", "version", "scope", "needs_root", "reversible"})
_RESULT_KEYS = frozenset({"step", "ok", "returncode", "stdout", "stderr"})


def step_to_dict(step: Step) -> dict[str, Any]:
    return {
        "manager": step.manager,
        "op": step.op,
        "name": step.name,
        "version": step.version,
        "scope": step.scope.value,
        "needs_root": step.needs_root,
        "reversible": step.reversible,
    }


def step_from_dict(data: object) -> Step:
    """Strict: unknown keys, wrong types or a bad op raise ValueError."""
    d = _exact_keys(data, _STEP_KEYS, "step")
    op = _get(d, "op", str)
    if op not in _OPS:
        raise ValueError(f"step: bad op {op!r}")
    scope = _get(d, "scope", str)
    if scope not in _SCOPES:
        raise ValueError(f"step: bad scope {scope!r}")
    version = d["version"]
    if version is not None and not isinstance(version, str):
        raise ValueError("step: 'version' must be a string or null")
    return Step(
        manager=_get(d, "manager", str),
        op=cast(Op, op),
        name=_get(d, "name", str),
        version=version,
        scope=Scope(scope),
        needs_root=_get(d, "needs_root", bool),
        reversible=_get(d, "reversible", bool),
    )


def truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Keep at most the last `limit` characters of `text`, prefixed with a marker if truncated."""
    if len(text) <= limit:
        return text
    tail = text[-limit:] if limit > 0 else ""
    return f"[overpkg: output truncated, showing last {limit} of {len(text)} characters]\n{tail}"


def truncate_result(result: StepResult) -> StepResult:
    """Return a copy of `result` with stdout and stderr truncated to `MAX_OUTPUT_CHARS`."""
    return dataclasses.replace(
        result,
        stdout=truncate_output(result.stdout),
        stderr=truncate_output(result.stderr),
    )


def result_to_dict(result: StepResult) -> dict[str, Any]:
    return {
        "step": step_to_dict(result.step),
        "ok": result.ok,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def result_from_dict(data: object) -> StepResult:
    """Strict, like `step_from_dict`."""
    d = _exact_keys(data, _RESULT_KEYS, "result")
    returncode = d["returncode"]
    if not isinstance(returncode, int) or isinstance(returncode, bool):
        raise ValueError("result: 'returncode' must be an integer")
    return StepResult(
        step=step_from_dict(d["step"]),
        ok=_get(d, "ok", bool),
        returncode=returncode,
        stdout=_get(d, "stdout", str),
        stderr=_get(d, "stderr", str),
    )


def encode_request(steps: list[Step]) -> bytes:
    """The single JSON document the client writes to the helper's stdin."""
    doc = {"version": WIRE_VERSION, "steps": [step_to_dict(s) for s in steps]}
    return json.dumps(doc).encode()


def decode_request(raw: bytes) -> list[Step]:
    """Parse and validate a request. Raises ValueError on anything unexpected."""
    if len(raw) > MAX_REQUEST_BYTES:
        raise ValueError("request too large")
    d = _exact_keys(_loads(raw), frozenset({"version", "steps"}), "request")
    if d["version"] != WIRE_VERSION or isinstance(d["version"], bool):
        raise ValueError(f"request: unsupported wire version {d['version']!r}")
    steps = d["steps"]
    if not isinstance(steps, list):
        raise ValueError("request: 'steps' must be a list")
    return [step_from_dict(s) for s in cast(list[object], steps)]


def encode_event(kind: EventKind, **fields: Any) -> str:
    """One JSON line (with trailing newline) of the helper's output stream."""
    return json.dumps({"event": kind, **fields}) + "\n"


def decode_event(line: str | bytes) -> dict[str, Any]:
    """Parse one output line. Checks shape per event kind; payloads are parsed by callers
    with `step_from_dict` / `result_from_dict`."""
    d = _dict(_loads(line), "event")
    kind = d.get("event")
    if not isinstance(kind, str) or kind not in _EVENT_KINDS:
        raise ValueError(f"event: unknown kind {kind!r}")
    expected = {
        "step-start": {"event", "step"},
        "result": {"event", "result"},
        "done": {"event"},
        "error": {"event", "message"},
    }[kind]
    _exact_keys(d, frozenset(expected), f"{kind} event")
    if kind == "error" and not isinstance(d["message"], str):
        raise ValueError("error event: 'message' must be a string")
    return d


def _loads(raw: str | bytes) -> object:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def _dict(data: object, what: str) -> dict[str, object]:
    if not isinstance(data, dict):
        raise ValueError(f"{what}: expected a JSON object")
    return cast(dict[str, object], data)


def _exact_keys(data: object, keys: frozenset[str], what: str) -> dict[str, object]:
    d = _dict(data, what)
    if set(d) != keys:
        unknown = sorted(set(d) - keys)
        missing = sorted(keys - set(d))
        raise ValueError(f"{what}: unknown keys {unknown}, missing keys {missing}")
    return d


def _get[T](d: dict[str, object], key: str, typ: type[T]) -> T:
    value = d[key]
    # bool is an int subclass; never accept one for the other
    if not isinstance(value, typ) or (typ is not bool and isinstance(value, bool)):
        raise ValueError(f"'{key}' must be {typ.__name__}")
    return value
