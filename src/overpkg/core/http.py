"""Minimal async HTTP for update checks (stdlib only, run in a thread)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from overpkg import __version__

USER_AGENT = f"overpkg/{__version__}"

type FetchText = Callable[[str], Awaitable[str]]
type FetchJson = Callable[[str], Awaitable[Any]]


class HttpError(Exception):
    """A failed request. `status` is the HTTP status, or None when no response arrived."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _get(url: str, timeout: float, headers: Mapping[str, str], same_origin: bool) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for name, value in headers.items():
        # Unredirected: a token must never follow a redirect to another host.
        req.add_unredirected_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if same_origin and urlsplit(resp.geturl())[:2] != urlsplit(url)[:2]:
                raise HttpError(f"GET {url}: redirected outside its origin")
            return resp.read().decode("utf-8")
    except OSError as exc:  # URLError and HTTPError are OSError subclasses
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        raise HttpError(f"GET {url}: {exc}", status=status) from exc


async def get_text(
    url: str,
    *,
    socket_timeout: float = 10.0,
    headers: Mapping[str, str] | None = None,
    same_origin: bool = False,
) -> str:
    return await asyncio.to_thread(_get, url, socket_timeout, headers or {}, same_origin)


async def get_json(
    url: str,
    *,
    socket_timeout: float = 10.0,
    headers: Mapping[str, str] | None = None,
    same_origin: bool = False,
) -> Any:
    return json.loads(
        await get_text(url, socket_timeout=socket_timeout, headers=headers, same_origin=same_origin)
    )


# --- files -------------------------------------------------------------------------------

_CHUNK = 256 * 1024

type Progress = Callable[[int], None]  # bytes received so far, called from a worker thread


async def download(
    url: str,
    dest: Path,
    *,
    size: int,
    progress: Progress | None = None,
    socket_timeout: float = 30.0,
) -> str:
    """Fetch exactly `size` bytes from an https URL into `dest`; returns their SHA-256."""
    stop = threading.Event()
    try:
        return await asyncio.to_thread(_download, url, dest, size, progress, socket_timeout, stop)
    finally:
        stop.set()  # a cancelled await does not stop its thread


def _download(
    url: str,
    dest: Path,
    size: int,
    progress: Progress | None,
    timeout: float,
    stop: threading.Event,
) -> str:
    digest = hashlib.sha256()
    received = 0
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("xb") as out:
            if not resp.url.startswith("https://"):
                raise HttpError(f"GET {url}: redirected to an insecure address")
            while chunk := resp.read(_CHUNK):
                received += len(chunk)
                if stop.is_set() or received > size:
                    break
                out.write(chunk)
                digest.update(chunk)
                if progress is not None:
                    progress(received)
    except OSError as exc:
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        raise HttpError(f"GET {url}: {exc}", status=status) from exc
    if received != size:
        raise HttpError(f"GET {url}: received {received} bytes instead of {size}")
    return digest.hexdigest()
