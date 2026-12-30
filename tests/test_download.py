from __future__ import annotations

import hashlib
import io
import urllib.request
from pathlib import Path

import pytest

from overpkg.core import http
from overpkg.core.http import HttpError

DATA = bytes(600_000)


class Response(io.BytesIO):
    url = "https://objects.example/x"


@pytest.fixture
def response(monkeypatch: pytest.MonkeyPatch) -> Response:
    served = Response(DATA)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: served)
    return served


async def test_download(response: Response, tmp_path: Path) -> None:
    seen: list[int] = []
    dest = tmp_path / "f"
    sha256 = await http.download("https://x", dest, size=len(DATA), progress=seen.append)
    assert sha256 == hashlib.sha256(DATA).hexdigest()
    assert dest.read_bytes() == DATA
    assert len(seen) == 3 and seen[-1] == len(DATA)


@pytest.mark.parametrize("size", [len(DATA) - 1, len(DATA) + 1])
async def test_download_of_another_size_fails(
    response: Response, tmp_path: Path, size: int
) -> None:
    with pytest.raises(HttpError, match="bytes instead of"):
        await http.download("https://x", tmp_path / "f", size=size)
    assert (tmp_path / "f").stat().st_size <= len(DATA)


async def test_download_refuses_insecure_redirects(response: Response, tmp_path: Path) -> None:
    response.url = "http://objects.example/x"
    with pytest.raises(HttpError, match="insecure"):
        await http.download("https://x", tmp_path / "f", size=len(DATA))


async def test_download_reports_network_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(HttpError, match="offline"):
        await http.download("https://x", tmp_path / "f", size=1)
