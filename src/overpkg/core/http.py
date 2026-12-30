"""Minimal async HTTP for update checks (stdlib only, run in a thread)."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from overpkg import __version__

USER_AGENT = f"overpkg/{__version__}"

type FetchText = Callable[[str], Awaitable[str]]
type FetchJson = Callable[[str], Awaitable[Any]]


class HttpError(Exception):
    """A failed request. `status` is the HTTP status, or None when no response arrived."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _get(url: str, timeout: float, headers: Mapping[str, str]) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for name, value in headers.items():
        # Unredirected: a token must never follow a redirect to another host.
        req.add_unredirected_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except OSError as exc:  # URLError and HTTPError are OSError subclasses
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        raise HttpError(f"GET {url}: {exc}", status=status) from exc


async def get_text(
    url: str, *, socket_timeout: float = 10.0, headers: Mapping[str, str] | None = None
) -> str:
    return await asyncio.to_thread(_get, url, socket_timeout, headers or {})


async def get_json(
    url: str, *, socket_timeout: float = 10.0, headers: Mapping[str, str] | None = None
) -> Any:
    return json.loads(await get_text(url, socket_timeout=socket_timeout, headers=headers))
