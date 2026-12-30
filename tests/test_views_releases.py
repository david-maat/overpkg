from __future__ import annotations

from dataclasses import replace

import pytest

from overpkg.core.models import Release, ReleaseReport, ReleaseUpdateResult
from overpkg.views.releases import (
    ReleaseRow,
    available_updates,
    changelog_markdown,
    is_web_url,
    overview_title,
    release_rows,
    update_summary,
    update_text,
    update_title,
)
from tests.fakes import release, release_status, release_update, sample_releases


def test_rows_put_new_releases_first_and_ignored_last() -> None:
    rows = release_rows(sample_releases(), ignored=True)
    assert [(r.repo, r.status, r.status_text) for r in rows] == [
        ("cli/cli", "new", "2 new"),
        ("junegunn/fzf", "new", "1 new"),
        ("sharkdp/fd", "ok", "Up to date"),
        ("sharkdp/bat", "ignored", "Ignored"),
    ]
    assert [r.editable for r in rows] == [True, True, False, False]
    assert [r.source for r in rows] == ["last recorded", "last recorded", "apt", "apt"]
    assert [r.detected for r in rows[:3]] == [False, False, True]
    assert len(release_rows(sample_releases())) == 3


def test_available_updates_skip_blocked_and_unknown() -> None:
    unknown = release_status("o/r", None, ["v2"])
    unknown = replace(unknown, update=release_update(unknown))
    rows = [*release_rows(sample_releases()), ReleaseRow.from_status(unknown)]
    assert [u.repo for u in available_updates(rows)] == ["cli/cli"]


def test_update_texts() -> None:
    [cli] = available_updates(release_rows(sample_releases()))
    assert update_title([cli]) == "Update cli to v2.82.0"
    assert update_title([cli, cli]) == "Update 2 programs"
    assert update_text([cli]) == (
        "cli: 2.80.0 -> v2.82.0  (cli/cli)\n  - download it\n  - replace the old one\n  ! careful"
    )
    ok, bad = ReleaseUpdateResult(cli), ReleaseUpdateResult(cli, "offline")
    assert update_summary([ok]) == "Updated cli to v2.82.0"
    assert update_summary([bad]) == "Could not update cli: offline"
    assert update_summary([ok, ok]) == "Updated 2 programs"
    assert update_summary([ok, bad]) == "Updated 1 of 2 programs; cli: offline"


@pytest.mark.parametrize(
    ("status", "state", "text", "title"),
    [
        (release_status("o/r", None, ["v2"]), "unknown", "Unknown", "Latest release: v2"),
        (release_status("o/r", "2", ["v2"]), "ok", "Up to date", "Up to date with v2"),
        (release_status("o/r", "1", []), "empty", "No releases", "No releases found"),
        (
            replace(release_status("o/r", "1", []), checked=None),
            "empty",
            "Not checked",
            "Not checked yet",
        ),
        (release_status("o/r", "1", ["v2", "v1"], 1), "new", "1 new", "1 new release since 1"),
        (
            release_status("o/r", None, ["v3", "v2"], 1),
            "new",
            "1 new",
            "1 new release since it was added",
        ),
        (
            replace(release_status("o/r", "1", ["v3", "v2"], 2), truncated=True),
            "new",
            "2+ new",
            "2+ new releases since 1",
        ),
    ],
)
def test_status_text(status, state: str, text: str, title: str) -> None:
    row = ReleaseRow.from_status(status)
    assert (row.status, row.status_text, overview_title(status)) == (state, text, title)


def test_changelog_shows_new_releases_or_the_latest() -> None:
    status = release_status("o/r", "1.0", ["v1.2", "v1.1", "v1.0"], 2)
    text = changelog_markdown(status)
    assert text.index("## v1.2") < text.index("Notes for v1.2") < text.index("## v1.1")
    assert "v1.0" not in text
    current = changelog_markdown(replace(status, new=()))
    assert "Notes for v1.2" in current and "v1.1" not in current
    assert changelog_markdown(release_status("o/r", None, [])) == ""


def test_changelog_lists_releases_over_the_limit() -> None:
    text = changelog_markdown(release_status("o/r", "0", ["v3", "v2", "v1"], 3), limit=1)
    assert "Notes for v3" in text and "Notes for v2" not in text
    assert "- v2 (2026-12-01)\n- v1 (2026-12-01)" in text


def notes(body: str, name: str = "v1") -> str:
    entry = Release("v1", name, body, "", False, "")
    return changelog_markdown(replace(release_status("o/r", None, []), releases=(entry,)))


def test_changelog_tidies_bodies() -> None:
    assert notes("") == "## v1\n\n*No release notes.*"
    assert notes("x", "1").startswith("## v1\n")
    assert notes("x", "Big one").startswith("## v1: Big one\n")
    assert notes("<!-- hidden\nlines -->\n# Top\n##### Deep\n#nope") == (
        "## v1\n\n### Top\n###### Deep\n#nope"
    )
    assert notes('a<br/>\n<img width="1" src="x">\n<T> `x`') == "## v1\n\na\n\n<T> `x`"
    # Code is left alone, and an unclosed fence cannot swallow the next release.
    assert notes("```sh\n# comment\n```\n# T") == "## v1\n\n```sh\n# comment\n```\n### T"
    assert notes("```\n# code").endswith("# code\n```")


def test_as_dict() -> None:
    row = release_rows(ReleaseReport((release_status("o/r", "1", ["v2"], 1),)))[0]
    [new] = row.as_dict()["new"]  # type: ignore[misc]
    assert new["tag"] == release("v2").tag and "body" not in new
    [new] = row.as_dict(notes=True)["new"]  # type: ignore[misc]
    assert "Notes for v2" in new["body"]


@pytest.mark.parametrize(
    ("url", "ok"),
    [("https://x.y", True), ("HTTP://x", True), ("file:///etc/passwd", False), ("#top", False)],
)
def test_is_web_url(url: str, ok: bool) -> None:
    assert is_web_url(url) is ok
