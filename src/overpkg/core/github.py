"""GitHub releases: repository names, the releases API and release version ordering."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from typing import cast
from urllib.parse import quote, unquote, urlsplit

from overpkg.core import http
from overpkg.core.assets import usable
from overpkg.core.http import HttpError
from overpkg.core.models import Release, ReleaseAsset

API = "https://api.github.com"
PAGE_SIZE = 50
_MAX_BODY = 64 * 1024

_REPO_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_URL_RE = re.compile(
    r"(?:^|(?<=[\s@+/]))(?:(?:https?|ssh|git)://)?(?:[^\s/@]+@)?(?:www\.)?github\.com[/:]"
    r"(?P<owner>[A-Za-z0-9-]+)/(?P<name>[A-Za-z0-9._-]+)"
)
# Not repositories: github.com/<these>/... are pages of the site itself.
_RESERVED_OWNERS = frozenset({"orgs", "sponsors", "topics", "marketplace", "features", "apps"})

_ASSET_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+~@()-]{0,199}")
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def parse_repo(text: str) -> str | None:
    """ "owner/name" from a repository name or any GitHub URL inside `text`, else None."""
    text = text.strip()
    match = _URL_RE.search(text)
    if match is not None:
        if match.group("owner").lower() in _RESERVED_OWNERS:
            return None
        repo = f"{match.group('owner')}/{match.group('name')}"
    else:
        repo = text.removeprefix("github:")
    repo = repo.removesuffix(".git").rstrip(".")
    if _REPO_RE.fullmatch(repo) is None or repo.rpartition("/")[2] in ("", ".", ".."):
        return None
    return repo


# --- API ---------------------------------------------------------------------------------


def _token() -> str | None:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or None


async def fetch_releases(repo: str) -> list[Release]:
    """The newest page of published releases of `repo`, in GitHub's order (newest first)."""
    headers = {"Accept": "application/vnd.github+json"}
    token = _token()
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        data: object = await http.get_json(
            f"{API}/repos/{repo}/releases?per_page={PAGE_SIZE}", headers=headers, same_origin=True
        )
    except HttpError as exc:
        raise HttpError(_explain(repo, exc, token is not None), status=exc.status) from exc
    return parse_releases(repo, data)


def _explain(repo: str, exc: HttpError, authenticated: bool) -> str:
    match exc.status:
        case 404:
            return f"{repo}: repository not found (or private)"
        case 401:
            return f"{repo}: GitHub rejected the token in GH_TOKEN / GITHUB_TOKEN"
        case 403 | 429:
            hint = "" if authenticated else "; set GITHUB_TOKEN for a higher limit"
            return f"{repo}: GitHub refused the request, probably its rate limit{hint}"
        case _:
            return f"{repo}: {exc}"


def parse_releases(repo: str, data: object) -> list[Release]:
    """Validate a GitHub releases response. Drafts are dropped, text is sanitized."""
    if not isinstance(data, list):
        raise ValueError(f"{repo}: unexpected GitHub releases response")
    releases: list[Release] = []
    for item in cast(list[object], data):
        if not isinstance(item, dict):
            raise ValueError(f"{repo}: unexpected GitHub release entry")
        entry = cast(dict[str, object], item)
        tag = _text(entry.get("tag_name"))
        if entry.get("draft") is True or not tag:
            continue
        canonical = _canonical_repo(entry, tag) or repo
        releases.append(
            Release(
                tag=tag,
                name=_text(entry.get("name")) or tag,
                body=clean(entry.get("body"))[:_MAX_BODY].strip(),
                published=_text(entry.get("published_at")),
                prerelease=entry.get("prerelease") is True,
                url=f"https://github.com/{canonical}/releases/tag/{quote(tag)}",
                assets=_assets(canonical, tag, entry.get("assets")),
            )
        )
    return releases


def _url_path(url: str, host: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != host or parts.query or parts.fragment:
        return ""
    return unquote(parts.path)


def _canonical_repo(entry: dict[str, object], tag: str) -> str | None:
    """Use GitHub's release API and web URLs to identify a moved repository."""
    api, web, release_id = entry.get("url"), entry.get("html_url"), entry.get("id")
    if not isinstance(api, str) or not isinstance(web, str) or type(release_id) is not int:
        return None
    path = _url_path(api, "api.github.com")
    match = re.fullmatch(rf"/repos/(?P<repo>{_REPO_RE.pattern})/releases/{release_id}", path)
    if match is None:
        return None
    repo = match.group("repo")
    if parse_repo(repo) != repo:
        return None
    if not _repo_path_matches(_url_path(web, "github.com"), repo, f"releases/tag/{tag}"):
        return None
    return repo


def _assets(repo: str, tag: str, data: object) -> tuple[ReleaseAsset, ...]:
    """The files worth installing. Only downloads of the repository itself are accepted."""
    if not isinstance(data, list):
        return ()
    assets: list[ReleaseAsset] = []
    for item in cast(list[object], data):
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, object], item)
        name, url, size = (
            _text(entry.get("name")),
            entry.get("browser_download_url"),
            entry.get("size"),
        )
        digest = entry.get("digest")
        if (
            isinstance(url, str)
            and _repo_path_matches(
                _url_path(url, "github.com"), repo, f"releases/download/{tag}/{name}"
            )
            and type(size) is int
            and size >= 0
            and entry.get("state", "uploaded") == "uploaded"
            and _ASSET_NAME_RE.fullmatch(name)
            and usable(name)
        ):
            sha256 = isinstance(digest, str) and _SHA256_RE.fullmatch(digest) is not None
            assets.append(ReleaseAsset(name, url, size, cast(str, digest) if sha256 else ""))
    return tuple(assets)


def _repo_path_matches(path: str, repo: str, suffix: str) -> bool:
    prefix = f"/{repo}/"
    return path[: len(prefix)].lower() == prefix.lower() and path[len(prefix) :] == suffix


def clean(value: object) -> str:
    """`value` if it is text, without terminal escapes, bidi overrides or CR line ends."""
    if not isinstance(value, str):
        return ""
    return _CONTROL_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))


def _text(value: object) -> str:
    return " ".join(clean(value).split())


# --- versions ----------------------------------------------------------------------------

_EPOCH_RE = re.compile(r"^\d+:")
_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_NUMBERS_RE = re.compile(r"(?:^|(?<=[^A-Za-z0-9]))[vV]?(?P<numbers>\d+(?:[._]\d+)*)")
_ANY_NUMBERS_RE = re.compile(r"(?P<numbers>\d+(?:[._]\d+)*)")
_PRE_RE = re.compile(
    r"^[-._~+]?(?P<label>alpha|beta|preview|nightly|canary|next|pre|dev|rc|a|b|c)"
    r"(?![A-Za-z])[-._]?(?P<number>\d*)",
    re.IGNORECASE,
)
_PRE_RANK = {
    **dict.fromkeys(("dev", "nightly", "canary", "next"), 0),
    **dict.fromkeys(("a", "alpha"), 1),
    **dict.fromkeys(("b", "beta"), 2),
    **dict.fromkeys(("rc", "c", "pre", "preview"), 3),
}
_FINAL = 9

type VersionKey = tuple[tuple[int, ...], int, int]


def _split(version: str) -> tuple[str, VersionKey] | None:
    """The text before the version number, and the version's ordering key."""
    version = _EPOCH_RE.sub("", version.strip())
    date = _DATE_RE.search(version)
    if date is not None:
        return version[: date.start()], (tuple(int(g) for g in date.groups()), _FINAL, 0)
    match = _NUMBERS_RE.search(version) or _ANY_NUMBERS_RE.search(version)
    if match is None:
        return None
    numbers = [int(n) for n in re.split(r"[._]", match.group("numbers"))]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    pre = _PRE_RE.match(version[match.end() :])
    if pre is None:  # anything else after the numbers is a build or a distro revision
        return version[: match.start()], (tuple(numbers), _FINAL, 0)
    rank = _PRE_RANK[pre.group("label").lower()]
    return version[: match.start()], (tuple(numbers), rank, int(pre.group("number") or 0))


def version_key(version: str) -> VersionKey | None:
    """An ordering key for a tag or an installed version ("jq-1.7.1", "1:0.4.0-1"), or None.

    Tags and package versions only loosely follow any scheme, so this compares the first
    dotted number and a pre-release suffix, and ignores distro revisions.
    """
    split = _split(version)
    return split[1] if split is not None else None


def _series(version: str, repo: str) -> str:
    """Which component a tag belongs to: "" for the project itself, "sdk" for "sdk/v1.0"."""
    split = _split(version)
    prefix = split[0].lower().strip("-_/.@ ") if split is not None else ""
    return (
        ""
        if prefix in ("v", "release", "releases", "version", repo.split("/")[1].lower())
        else prefix
    )


def comparable(
    repo: str, releases: Sequence[Release], base: str | None, *, prereleases: bool
) -> list[Release]:
    """The releases to compare `base` with, newest first.

    Drops pre-releases unless wanted, tags of other components in the same repository, and
    moving tags such as "nightly" when the repository has versioned releases too.
    """
    pool = [r for r in releases if prereleases or not r.prerelease]
    if base is not None and version_key(base) is None:
        return pool  # a moving tag is compared by publication order
    series = {_series(r.tag, repo) for r in releases if version_key(r.tag) is not None}
    wanted = _series(base, repo) if base is not None else ""
    if not series:
        return [] if wanted else pool
    if not wanted and wanted not in series and len(series) == 1:
        wanted = next(iter(series))
    same = [
        (key, r)
        for r in pool
        if _series(r.tag, repo) == wanted and (key := version_key(r.tag)) is not None
    ]
    # Stable sort: releases with an equal version stay in publication order.
    return [r for _, r in sorted(same, key=lambda kr: kr[0], reverse=True)]


def newer_than(releases: Sequence[Release], base: str) -> list[Release]:
    """The entries of `comparable(...)` that are newer than `base`, newest first."""
    base_key = version_key(base)
    if base_key is not None:
        return [r for r in releases if (k := version_key(r.tag)) is not None and k > base_key]
    tags = [r.tag for r in releases]
    return list(releases[: tags.index(base)]) if base in tags else []
