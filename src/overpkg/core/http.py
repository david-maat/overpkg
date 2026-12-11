"""Minimal async HTTP for update checks (stdlib only, run in a thread)."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any

from overpkg import __version__

USER_AGENT = f"overpkg/{__version__}"

type FetchText = Callable[[str], Awaitable[str]]
type FetchJson = Callable[[str], Awaitable[Any]]


class HttpError(Exception):
    pass


def _get(url: str, timeout: float) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except OSError as exc:  # URLError and HTTPError are OSError subclasses
        raise HttpError(f"GET {url}: {exc}") from exc


async def get_text(url: str, *, socket_timeout: float = 10.0) -> str:
    return await asyncio.to_thread(_get, url, socket_timeout)


async def get_json(url: str, *, socket_timeout: float = 10.0) -> Any:
    return json.loads(await get_text(url, socket_timeout=socket_timeout))
