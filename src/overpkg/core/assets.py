"""Choose the release asset that fits an installed copy, from file names alone.

Projects name their files freely, so this recognises operating systems, architectures and
file types, drops what cannot fit and ranks the rest. Nothing here decides that a file is
right: the caller checks the downloaded program itself before using it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from overpkg.core.models import ReleaseAsset

_FOREIGN_RE = re.compile(
    r"darwin|mac-?os|(?<![a-z])(?:mac|osx|apple|ios|universal)(?![a-z])"
    r"|(?<![a-z])win(?:dows)?(?:[-_]?(?:32|64|x64|x86|arm64))?(?![a-z])"
    r"|msvc|mingw|cygwin|freebsd|openbsd|netbsd|dragonfly|android|solaris|illumos|sunos|plan9"
    r"|wasm|wasi|emscripten",
    re.IGNORECASE,
)
_USELESS_RE = re.compile(
    r"\.(?:sha\d+(?:sums?)?|md5|b3|sig|sign|asc|minisig|gpg|pem|crt|cert|cer|pub|sigstore|sbom"
    r"|spdx|cdx|json|jsonl|txt|md|ya?ml|toml|xml|zsync|digest|exe|msi|msix|dmg|pkg|sh|ps1|bash"
    r"|fish|zsh|bat|vsix|jar|patch|diff|nupkg|rb|1|html|pdf)$"
    r"|(?:sha\d+(?:-\d+)?|md5|check)[-_]?sums?|(?<![a-z])(?:debug|dbg|dbgsym|symbols|debuginfo)"
    r"(?![a-z])|(?<![a-z])(?:src|sources?)(?![a-z])|attestation|completions?|manpages?",
    re.IGNORECASE,
)
_PACKAGE_RE = re.compile(
    r"\.(?:deb|rpm|apk|whl|snap|flatpak|gem|crx|xpi|zst|7z|rar)$", re.IGNORECASE
)
_ARCHIVE_RE = re.compile(r"\.(?:tar\.(?:gz|xz|bz2)|tgz|txz|tbz2?|zip|gz|xz|bz2)$", re.IGNORECASE)
_APPIMAGE_RE = re.compile(r"\.appimage$", re.IGNORECASE)
_LINUX_RE = re.compile(r"linux|appimage", re.IGNORECASE)
_VERSION_RE = re.compile(
    r"\d+(?:\.\d+)+(?:[-._]?(?:alpha|beta|rc|dev|post|a|b)[-.]?\d*(?![a-z0-9]))?", re.IGNORECASE
)
# The part of a file name before its version, platform or type.
_STEM_END_RE = re.compile(
    r"[-_. ]v?\d|[-_. ](?:linux|musl|gnu|x86|x64|amd64|arm|aarch64|i[3-6]86|appimage)",
    re.IGNORECASE,
)

# Tokens per architecture, matched between characters that are not letters or digits.
_ARCHES: dict[str, str] = {
    "x86_64": r"x86[-_]64|amd64|x64|64[-_]?bit|linux64",
    "aarch64": r"aarch64|arm64|armv8l?",
    "i386": r"i[3-6]86|386|x86(?![-_]64)|32[-_]?bit|linux32",
    "riscv64": r"riscv64(?:gc)?",
    "ppc64le": r"ppc64le|powerpc64le|ppc64el",
    "s390x": r"s390x",
    "other": r"arm(?:v[5-7])?(?:l|el|hf|eabi|eabihf|hfp?)?|mips\w*|loong\w+|ppc(?:64)?"
    r"|powerpc(?:64)?|sparc\w*|(?:x86[-_]64|amd64)[-_.]?v[2-4]",
}
_ARCH_RES = {
    arch: re.compile(rf"(?<![a-z0-9])(?:{tokens})(?![a-z0-9])", re.IGNORECASE)
    for arch, tokens in _ARCHES.items()
}
_DEB_ARCHES = {
    "amd64": "x86_64",
    "arm64": "aarch64",
    "i386": "i386",
    "riscv64": "riscv64",
    "ppc64el": "ppc64le",
    "s390x": "s390x",
}


def usable(name: str) -> bool:
    """False for checksums, signatures, sources and files for other operating systems."""
    return _FOREIGN_RE.search(name) is None and _USELESS_RE.search(name) is None


def shape(name: str) -> str:
    """`name` with its version blanked out, equal for the same file of two releases."""
    return _VERSION_RE.sub("*", name).lower()


def program_name(filename: str) -> str:
    """The program in a file name: "jq" for "jq-linux-amd64", "KeePassXC-2.7-x86_64.AppImage"."""
    match = _STEM_END_RE.search(filename)
    return filename[: match.start()] if match is not None and match.start() else filename


def is_archive(name: str) -> bool:
    return _ARCHIVE_RE.search(name) is not None


def same_file(name: str, assets: Sequence[ReleaseAsset]) -> ReleaseAsset | None:
    """The asset that is a newer version of the file called `name`."""
    found = [a for a in assets if shape(a.name) == shape(name)]
    return found[0] if len(found) == 1 else None


def _arches(name: str) -> set[str]:
    found = {arch for arch, pattern in _ARCH_RES.items() if pattern.search(name)}
    return {"other"} if "other" in found else found


def _affinity(name: str, program: str, repo: str) -> int:
    """0 when a file is named after the program, 1 after the project, 2 otherwise."""
    for rank, prefix in enumerate((program, repo.rpartition("/")[2])):
        if re.match(rf"{re.escape(prefix)}(?![a-z0-9])", name, re.IGNORECASE):
            return rank
    return 2


def _libc(name: str) -> int:
    """Static builds run everywhere; glibc builds may need a newer system; musl wheels never."""
    name = name.lower()
    if "musllinux" in name:
        return 3
    return 0 if "musl" in name else 2 if "gnu" in name else 1


def pick_program(
    assets: Sequence[ReleaseAsset], *, filename: str, repo: str, arch: str, appimage: bool
) -> ReleaseAsset | None:
    """The best replacement for the program installed as `filename`."""
    program = program_name(filename)

    def rank(asset: ReleaseAsset) -> tuple[Any, ...] | None:
        name = asset.name
        if not usable(name) or _PACKAGE_RE.search(name):
            return None
        if appimage != (_APPIMAGE_RE.search(name) is not None):
            return None
        arches = _arches(name)
        linux = _LINUX_RE.search(name) is not None
        if arches and arch not in arches:
            return None
        if not arches and arch != "x86_64" and name != filename:
            return None  # an unnamed architecture is nearly always x86_64
        affinity = _affinity(name, program, repo)
        archive = is_archive(name)
        if affinity == 2 and not (archive and (arches or linux)):
            return None
        if not arches and not linux and archive:
            return None  # a source archive more often than not
        return (
            affinity,
            not (arches or linux),
            shape(name) != shape(filename),
            _libc(name),
            archive,
            not linux,
            len(name),
            name,
        )

    return _best(assets, rank)


def pick_script(assets: Sequence[ReleaseAsset], filename: str) -> ReleaseAsset | None:
    """The asset published under exactly the name of an installed script."""
    return next((a for a in assets if a.name == filename), None)


def pick_deb(assets: Sequence[ReleaseAsset], package: str, arch: str) -> list[ReleaseAsset]:
    """The .deb files that fit equally well: one when it is clear, several when it is not."""

    def rank(asset: ReleaseAsset) -> tuple[Any, ...] | None:
        name = asset.name
        if not usable(name) or not name.lower().endswith(".deb"):
            return None
        exact = re.search(rf"[-_.]{re.escape(arch)}\.deb$", name, re.IGNORECASE) is not None
        arches = _arches(name)
        if not exact and arches and _DEB_ARCHES.get(arch) not in arches:
            return None
        # "bat_1.0_amd64.deb" is the package bat, "bat-musl_1.0_amd64.deb" is not.
        named = re.match(
            rf"{re.escape(package)}[-_.](?:v?\d|linux|x86|amd64|arm|aarch64|i\d86)",
            name,
            re.IGNORECASE,
        )
        return (named is None, not exact and not arches)

    ranked = [(r, a) for a in assets if (r := rank(a)) is not None]
    best = min((r for r, _ in ranked), default=None)
    return [a for r, a in ranked if r == best]


def _best(
    assets: Sequence[ReleaseAsset], rank: Callable[[ReleaseAsset], tuple[Any, ...] | None]
) -> ReleaseAsset | None:
    ranked = [(r, a) for a in assets if (r := rank(a)) is not None]
    return min(ranked, key=lambda ra: ra[0])[1] if ranked else None
