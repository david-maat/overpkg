"""Unit tests for overpkg.helper.wire strict JSON serialization and validation."""

from __future__ import annotations

import json
from typing import Any

import pytest

from overpkg.core.models import Op, Scope, Step, StepResult
from overpkg.helper import wire


def _valid_step_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "manager": "apt",
        "op": "install",
        "name": "ripgrep",
        "version": None,
        "scope": "system",
        "needs_root": True,
        "reversible": True,
    }
    data.update(overrides)
    return data


def _valid_result_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "step": _valid_step_dict(),
        "ok": True,
        "returncode": 0,
        "stdout": "done\n",
        "stderr": "",
    }
    data.update(overrides)
    return data


# --- step and result round-trips -----------------------------------------------------


@pytest.mark.parametrize("op", ["install", "remove", "upgrade"])
@pytest.mark.parametrize("scope", [Scope.SYSTEM, Scope.USER])
@pytest.mark.parametrize("version", [None, "1.2.3-1ubuntu1"])
def test_step_round_trip(op: Op, scope: Scope, version: str | None) -> None:
    step = Step(
        manager="apt" if scope is Scope.SYSTEM else "flatpak",
        op=op,
        name="ripgrep",
        version=version,
        scope=scope,
        needs_root=scope is Scope.SYSTEM,
        reversible=op != "remove",
    )
    encoded = wire.step_to_dict(step)
    assert wire.step_from_dict(encoded) == step


@pytest.mark.parametrize(
    ("ok", "returncode", "stdout", "stderr"),
    [
        (True, 0, "installed\n", ""),
        (False, 100, "", "E: Unable to locate package foo\n"),
    ],
)
def test_result_round_trip(ok: bool, returncode: int, stdout: str, stderr: str) -> None:
    step = Step("apt", "install", "ripgrep", "14.1.0", Scope.SYSTEM, needs_root=True)
    result = StepResult(step=step, ok=ok, returncode=returncode, stdout=stdout, stderr=stderr)
    assert wire.result_from_dict(wire.result_to_dict(result)) == result


# --- strictness: step_from_dict and result_from_dict ---------------------------------


def test_step_from_dict_rejects_unknown_and_missing_keys() -> None:
    extra = _valid_step_dict(extra="nope")
    with pytest.raises(ValueError, match="unknown"):
        wire.step_from_dict(extra)

    missing = _valid_step_dict()
    del missing["reversible"]
    with pytest.raises(ValueError, match="missing"):
        wire.step_from_dict(missing)


@pytest.mark.parametrize(
    "overrides",
    [
        {"needs_root": "yes"},
        {"needs_root": 1},
        {"reversible": "true"},
        {"name": 5},
        {"manager": 42},
        {"version": 1},
        {"op": "purge"},
        {"scope": "root"},
    ],
)
def test_step_from_dict_rejects_bad_types_and_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        wire.step_from_dict(_valid_step_dict(**overrides))


@pytest.mark.parametrize("bad_input", [[], "step", 123, None, True])
def test_step_and_result_reject_non_dict(bad_input: object) -> None:
    with pytest.raises(ValueError):
        wire.step_from_dict(bad_input)
    with pytest.raises(ValueError):
        wire.result_from_dict(bad_input)


def test_result_from_dict_rejects_unknown_missing_and_bad_types() -> None:
    with pytest.raises(ValueError, match="unknown"):
        wire.result_from_dict(_valid_result_dict(extra=1))

    missing = _valid_result_dict()
    del missing["stderr"]
    with pytest.raises(ValueError, match="missing"):
        wire.result_from_dict(missing)

    for bad in [
        {"returncode": True},
        {"returncode": False},
        {"returncode": "0"},
        {"ok": 1},
        {"stdout": 5},
        {"stderr": None},
        {"step": "not-a-step"},
    ]:
        with pytest.raises(ValueError):
            wire.result_from_dict(_valid_result_dict(**bad))


# --- encode_request / decode_request -------------------------------------------------


def test_request_round_trip() -> None:
    steps = [
        Step("apt", "install", "ripgrep", None, Scope.SYSTEM, needs_root=True),
        Step("snap", "upgrade", "firefox", "128", Scope.SYSTEM, needs_root=True, reversible=False),
    ]
    assert wire.decode_request(wire.encode_request(steps)) == steps
    assert wire.decode_request(wire.encode_request([])) == []


@pytest.mark.parametrize("bad_version", [2, True, "1", 0, None])
def test_decode_request_rejects_wrong_version(bad_version: Any) -> None:
    raw = json.dumps({"version": bad_version, "steps": []}).encode()
    with pytest.raises(ValueError, match="version"):
        wire.decode_request(raw)


def test_decode_request_rejects_extra_key() -> None:
    raw = json.dumps({"version": 1, "steps": [], "extra": True}).encode()
    with pytest.raises(ValueError, match="unknown"):
        wire.decode_request(raw)


def test_decode_request_rejects_steps_not_a_list() -> None:
    for bad_steps in [{}, "apt", 123, None]:
        raw = json.dumps({"version": 1, "steps": bad_steps}).encode()
        with pytest.raises(ValueError, match="list"):
            wire.decode_request(raw)


def test_decode_request_rejects_oversized() -> None:
    oversized = b" " * (wire.MAX_REQUEST_BYTES + 1)
    with pytest.raises(ValueError, match="large"):
        wire.decode_request(oversized)


def test_decode_request_rejects_invalid_json() -> None:
    with pytest.raises(ValueError, match="JSON"):
        wire.decode_request(b"{not json")
    with pytest.raises(ValueError, match="JSON"):
        wire.decode_request(b"\xff\xfe")


# --- encode_event / decode_event -----------------------------------------------------


def test_encode_and_decode_event_round_trip() -> None:
    step_d = _valid_step_dict()
    result_d = _valid_result_dict()

    cases: list[tuple[wire.EventKind, dict[str, Any]]] = [
        ("step-start", {"step": step_d}),
        ("result", {"result": result_d}),
        ("done", {}),
        ("error", {"message": "bad request"}),
    ]
    for kind, fields in cases:
        encoded = wire.encode_event(kind, **fields)
        assert encoded.endswith("\n")
        assert "\n" not in encoded[:-1]
        assert wire.decode_event(encoded) == {"event": kind, **fields}
        assert wire.decode_event(encoded.rstrip("\n")) == {"event": kind, **fields}


def test_decode_event_rejects_bad_events() -> None:
    bad_lines = [
        json.dumps({"event": "unknown"}),
        json.dumps({"event": 123}),
        json.dumps({"event": "done", "extra": 1}),
        json.dumps({"event": "step-start", "step": _valid_step_dict(), "extra": 1}),
        json.dumps({"event": "step-start"}),
        json.dumps({"event": "result", "result": _valid_result_dict(), "extra": 1}),
        json.dumps({"event": "error"}),
        json.dumps({"event": "error", "message": 42}),
        json.dumps({"event": "error", "message": None}),
        json.dumps({"event": "error", "message": "oops", "extra": True}),
        "not json",
        "[]",
    ]
    for line in bad_lines:
        with pytest.raises(ValueError):
            wire.decode_event(line)


# --- truncate_output / truncate_result / line-size budget ----------------------------


def test_truncate_output_leaves_short_text_unchanged() -> None:
    assert wire.truncate_output("") == ""
    assert wire.truncate_output("hello\n", limit=10) == "hello\n"
    exact = "x" * 16
    assert wire.truncate_output(exact, limit=16) == exact


def test_truncate_output_keeps_tail_with_marker() -> None:
    text = "HEAD" + ("m" * 100) + "TAIL1234"
    truncated = wire.truncate_output(text, limit=12)
    expected_marker = f"[overpkg: output truncated, showing last 12 of {len(text)} characters]\n"
    assert truncated == expected_marker + text[-12:]
    assert truncated.endswith("TAIL1234")


def test_truncate_result_truncates_stdout_and_stderr() -> None:
    step = Step("apt", "install", "ripgrep", None, Scope.SYSTEM, needs_root=True)
    long_out = "o" * (wire.MAX_OUTPUT_CHARS + 500) + "OUT_END"
    long_err = "e" * (wire.MAX_OUTPUT_CHARS + 200) + "ERR_END"
    res = StepResult(step=step, ok=False, returncode=100, stdout=long_out, stderr=long_err)

    truncated = wire.truncate_result(res)

    assert truncated.step == step
    assert truncated.ok is False
    assert truncated.returncode == 100
    assert truncated.stdout.startswith(
        f"[overpkg: output truncated, showing last {wire.MAX_OUTPUT_CHARS} "
        f"of {len(long_out)} characters]\n"
    )
    assert truncated.stdout.endswith("OUT_END")
    assert truncated.stderr.startswith(
        f"[overpkg: output truncated, showing last {wire.MAX_OUTPUT_CHARS} "
        f"of {len(long_err)} characters]\n"
    )
    assert truncated.stderr.endswith("ERR_END")


def test_worst_case_escaped_truncated_result_fits_under_event_line_limit() -> None:
    step = Step("apt", "install", "ripgrep", "14.1.0-1", Scope.SYSTEM, needs_root=True)
    # Control chars expand 6x in JSON ("\x01" -> "\\u0001"); both streams at/above MAX_OUTPUT_CHARS.
    for size in (wire.MAX_OUTPUT_CHARS, wire.MAX_OUTPUT_CHARS + 1024):
        payload = "\x01" * size
        res = StepResult(step=step, ok=True, returncode=0, stdout=payload, stderr=payload)
        truncated = wire.truncate_result(res)
        encoded = wire.encode_event("result", result=wire.result_to_dict(truncated)).encode()
        assert len(encoded) < wire.MAX_EVENT_LINE_BYTES
