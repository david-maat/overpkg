from __future__ import annotations

import urllib.request
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError
from urllib.response import addinfourl

import pytest

from overpkg.core import github, http
from overpkg.core.http import HttpError
from overpkg.core.models import Release


def rel(tag: str, *, pre: bool = False) -> Release:
    return Release(tag, tag, "", "2026-01-01T00:00:00Z", pre, "")


def tags(releases: list[Release]) -> list[str]:
    return [r.tag for r in releases]


@pytest.mark.parametrize(
    ("text", "repo"),
    [
        ("cli/cli", "cli/cli"),
        (" github:cli/cli ", "cli/cli"),
        ("https://github.com/cli/cli", "cli/cli"),
        ("https://github.com/cli/cli.git", "cli/cli"),
        ("git@github.com:cli/cli.git", "cli/cli"),
        ("git+https://github.com/cli/cli.git?tag=v1#abc", "cli/cli"),
        ("ssh://git@github.com/cli/cli", "cli/cli"),
        ("github.com/cli/cli/v2", "cli/cli"),
        ("https://github.com/o/r.x/releases/tag/v1", "o/r.x"),
        ("pkg @ https://github.com/o/r/releases/download/v1/x.whl", "o/r"),
        ("", None),
        ("ripgrep", None),
        ("a/b/c", None),
        ("-bad/name", None),
        ("owner/..", None),
        ("https://gitlab.com/o/r", None),
        ("https://notgithub.com/o/r", None),
        ("https://github.com/sponsors/someone", None),
        ("o/r?x=1", None),
    ],
)
def test_parse_repo(text: str, repo: str | None) -> None:
    assert github.parse_repo(text) == repo


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("0.4.0", "v0.5.0"),
        ("v1.9", "v1.10"),
        ("jq-1.7.1", "jq-1.8"),
        ("k9s-v0.9", "k9s-v0.32"),
        ("1:0.4.0-1ubuntu2", "v0.4.1"),
        ("2026.1.2", "2026.12.12"),
        ("2024-12-01", "2024-12-15"),
        ("v2.0.0-alpha.2", "v2.0.0-beta.1"),
        ("v2.0.0-rc.1", "v2.0.0"),
        ("1.0rc1", "1.0rc2"),
        ("1.0~rc1", "1.0"),
    ],
)
def test_version_order(older: str, newer: str) -> None:
    a, b = github.version_key(older), github.version_key(newer)
    assert a is not None and b is not None and a < b


@pytest.mark.parametrize(
    ("a", "b"), [("0.4.0-1", "v0.4.0"), ("1.2", "v1.2.0"), ("1:7.0", "7"), ("1.0+git5", "1.0")]
)
def test_equal_versions(a: str, b: str) -> None:
    assert github.version_key(a) == github.version_key(b)


def test_version_key_without_a_number() -> None:
    assert github.version_key("nightly") is None


def test_comparable_orders_by_version_and_ignores_moving_tags() -> None:
    # neovim's real list: "nightly" and "stable" move, and v0.12.7 was published after v0.13.0.
    releases = [rel("nightly"), rel("v0.12.7"), rel("stable"), rel("v0.13.0"), rel("v0.12.6")]
    pool = github.comparable("neovim/neovim", releases, "0.12.6", prereleases=False)
    assert tags(pool) == ["v0.13.0", "v0.12.7", "v0.12.6"]
    assert tags(github.newer_than(pool, "0.12.6")) == ["v0.13.0", "v0.12.7"]
    assert github.newer_than(pool, "v0.13.0") == []


def test_comparable_keeps_components_apart() -> None:
    releases = [rel("v7.1.2"), rel("vscode-typescript/v9.0.0"), rel("v7.1.0")]
    repo = "microsoft/TypeScript"
    assert tags(github.comparable(repo, releases, None, prereleases=False)) == ["v7.1.2", "v7.1.0"]
    pool = github.comparable(repo, releases, "vscode-typescript/v1.0", prereleases=False)
    assert tags(pool) == ["vscode-typescript/v9.0.0"]


def test_comparable_falls_back_when_every_tag_names_a_component() -> None:
    pool = github.comparable("o/mono", [rel("app-v2.0"), rel("app-v1.0")], "1.0", prereleases=False)
    assert tags(github.newer_than(pool, "1.0")) == ["app-v2.0"]


def test_prereleases_are_opt_in() -> None:
    releases = [rel("v2.0-rc1", pre=True), rel("v1.0")]
    assert tags(github.comparable("o/r", releases, "1.0", prereleases=False)) == ["v1.0"]
    pool = github.comparable("o/r", releases, "1.0", prereleases=True)
    assert tags(github.newer_than(pool, "1.0")) == ["v2.0-rc1"]


def test_unversioned_tags_use_publication_order() -> None:
    pool = github.comparable(
        "o/r", [rel("gamma"), rel("beta"), rel("alpha")], "alpha", prereleases=False
    )
    assert tags(github.newer_than(pool, "alpha")) == ["gamma", "beta"]
    assert github.newer_than(pool, "omega") == []


def test_parse_releases_sanitizes_and_drops_drafts() -> None:
    data = [
        {"tag_name": "v2", "name": None, "body": "a\r\nb\x1b[31m\u202e", "published_at": "2026"},
        {"tag_name": "v3", "draft": True},
        {"tag_name": "v1", "name": "One\nline", "body": None, "prerelease": True},
    ]
    two, one = github.parse_releases("o/r", data)
    assert (two.tag, two.name, two.body, two.published) == ("v2", "v2", "a\nb[31m", "2026")
    assert two.url == "https://github.com/o/r/releases/tag/v2"
    assert (one.name, one.body, one.published, one.prerelease) == ("One line", "", "", True)


@pytest.mark.parametrize("data", [{"message": "x"}, ["x"]])
def test_parse_releases_rejects_other_shapes(data: object) -> None:
    with pytest.raises(ValueError, match="unexpected"):
        github.parse_releases("o/r", data)


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (404, "not found"),
        (401, "rejected the token"),
        (403, "rate limit; set GITHUB_TOKEN"),
        (429, "rate limit"),
        (500, "HTTP Error 500"),
    ],
)
async def test_fetch_errors_are_explained(
    monkeypatch: pytest.MonkeyPatch, status: int, message: str
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def fail(req: urllib.request.Request, timeout: float) -> object:
        raise HTTPError(req.full_url, status, "nope", Message(), BytesIO())

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(HttpError, match=message) as info:
        await github.fetch_releases("o/r")
    assert info.value.status == status


async def test_token_is_sent_but_never_on_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen: list[urllib.request.Request] = []

    def respond(req: urllib.request.Request, timeout: float) -> addinfourl:
        seen.append(req)
        return addinfourl(BytesIO(b"[]"), Message(), req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", respond)
    assert await github.fetch_releases("o/r") == []
    assert seen[0].full_url == "https://api.github.com/repos/o/r/releases?per_page=50"
    assert seen[0].unredirected_hdrs["Authorization"] == "Bearer secret"
    assert "Authorization" not in seen[0].headers


async def test_connection_errors_have_no_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(req: urllib.request.Request, timeout: float) -> object:
        raise OSError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(HttpError, match="offline") as info:
        await http.get_text("https://example.invalid/")
    assert info.value.status is None


def test_parse_releases_keeps_installable_assets() -> None:
    base = "https://github.com/O/R/releases/download/v1/"
    digest = "sha256:" + "a" * 64

    def asset(name: str, **more: object) -> dict[str, object]:
        return {"name": name, "browser_download_url": base + name, "size": 3, **more}

    data = [
        {
            "tag_name": "v1",
            "assets": [
                asset("tool-linux-amd64", digest=digest),
                asset("tool.deb", digest="md5:1"),
                asset("tool-windows.zip"),
                asset("tool-linux-amd64.sha256"),
                asset("uploading-linux", state="starter"),
                asset("../evil"),
                asset("elsewhere-linux", browser_download_url="https://example.com/x"),
                asset("no-size-linux", size=None),
                "junk",
            ],
        }
    ]
    [release] = github.parse_releases("o/r", data)
    assert [(a.name, a.digest, a.size) for a in release.assets] == [
        ("tool-linux-amd64", digest, 3),
        ("tool.deb", "", 3),
    ]


@pytest.mark.parametrize(
    ("base", "releases"),
    [
        ("sdk/v1.0", [rel("desktop/v2.0")]),
        ("sdk/v1.0", [rel("sdk/v2.0-rc1", pre=True), rel("desktop/v2.0")]),
        ("v1.0", [rel("sdk/v2.0"), rel("desktop/v2.0")]),
        ("v1.0", [rel("v2.0-rc1", pre=True), rel("desktop/v2.0")]),
    ],
)
def test_comparable_does_not_substitute_another_series(base: str, releases: list[Release]) -> None:
    assert github.comparable("o/r", releases, base, prereleases=False) == []


def test_assets_follow_a_repository_rename_confirmed_by_github() -> None:
    entry = {
        "id": 123,
        "tag_name": "v2",
        "url": "https://api.github.com/repos/new/project/releases/123",
        "html_url": "https://github.com/New/Project/releases/tag/v2",
        "assets": [
            {
                "name": "project-linux",
                "browser_download_url": "https://github.com/New/Project/releases/download/v2/project-linux",
                "size": 20,
            },
            {
                "name": "other-linux",
                "browser_download_url": "https://github.com/elsewhere/project/releases/download/v2/other-linux",
                "size": 20,
            },
            {
                "name": "wrong-tag-linux",
                "browser_download_url": "https://github.com/New/Project/releases/download/v1/wrong-tag-linux",
                "size": 20,
            },
        ],
    }
    [release] = github.parse_releases("old/repo", [entry])
    assert [a.name for a in release.assets] == ["project-linux"]
    assert release.url == "https://github.com/new/project/releases/tag/v2"
    [unverified] = github.parse_releases("old/repo", [{**entry, "url": ""}])
    assert not unverified.assets


async def test_release_api_refuses_a_response_from_another_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(_req: urllib.request.Request, timeout: float) -> addinfourl:
        return addinfourl(BytesIO(b"[]"), Message(), "https://elsewhere.invalid/releases")

    monkeypatch.setattr(urllib.request, "urlopen", respond)
    with pytest.raises(HttpError, match="redirected outside its origin"):
        await github.fetch_releases("o/r")
