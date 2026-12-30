"""Read where a binary came from without running it.

Two kinds of ELF files name their project: AppImages carry update information in the
`.upd_info` section, and Go programs embed their main module in `.go.buildinfo`.
"""

from __future__ import annotations

import os
import re
import stat
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from overpkg.core.github import parse_repo

_MAX_SECTION = 4 * 1024 * 1024
_MAX_SECTIONS = 4096
_GO_MAGIC = b"\xff Go buildinf:"
_GO_INLINE_STRINGS = 2  # flag bit: go >= 1.18 stores the strings right after the header
_GO_PSEUDO_VERSION_RE = re.compile(r"\d{14}-[0-9a-f]{12}")
_GO_LDFLAGS_VERSION_RE = re.compile(r"-X[ =]['\"]?\S*?version=v?(\d[^\s'\"]*)", re.IGNORECASE)
_FILE_VERSION_RE = re.compile(r"[-_ ]v?(\d+(?:\.\d+)+)")


def file_identity(info: os.stat_result) -> str:
    """Identify a particular revision of a local file, without reading its contents."""
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"


def ordinary_executable(info: os.stat_result) -> bool:
    mode = info.st_mode
    return (
        stat.S_ISREG(mode)
        and bool(mode & 0o111)
        and not mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
    )


@dataclass(frozen=True, slots=True)
class Origin:
    repo: str
    version: str  # "" when the file does not say
    evidence: str


def inspect(path: Path) -> Origin | None:
    """The GitHub project `path` says it was built from, or None."""
    try:
        with path.open("rb") as f:
            sections = _elf_sections(f, frozenset({b".upd_info", b".go.buildinfo"}))
    except (OSError, struct.error, ValueError):
        return None
    if (update_info := sections.get(b".upd_info")) is not None:
        origin = _from_appimage(update_info, path.name)
        if origin is not None:
            return origin
    if (build_info := sections.get(b".go.buildinfo")) is not None:
        return _from_go(build_info)
    return None


@dataclass(frozen=True, slots=True)
class Program:
    """What kind of executable a file is. `machine` is None for a script or anything else."""

    machine: int | None
    appimage: bool = False
    script: bool = False


def program(path: Path) -> Program:
    """Read the first bytes of `path`. Raises OSError when it is unreadable."""
    with path.open("rb") as f:
        head = f.read(20)
    if head[:2] == b"#!":
        return Program(None, script=True)
    if len(head) < 20 or head[:4] != b"\x7fELF" or head[5] != 1:
        return Program(None)
    return Program(int.from_bytes(head[18:20], "little"), appimage=head[8:10] == b"AI")


def _elf_sections(f: BinaryIO, wanted: frozenset[bytes]) -> dict[bytes, bytes]:
    """Contents of the `wanted` sections of a little-endian ELF file ({} for other files)."""
    ident = f.read(16)
    if len(ident) < 16 or ident[:4] != b"\x7fELF" or ident[5] != 1:
        return {}
    wide = ident[4] == 2
    header = "<HHIQQQIHHHHHH" if wide else "<HHIIIIIHHHHHH"
    fields: tuple[int, ...] = struct.unpack(header, _read(f, struct.calcsize(header)))
    table_offset, entry_size, count, names_index = fields[5], fields[10], fields[11], fields[12]
    entry = "<IIQQQQIIQQ" if wide else "<IIIIIIIIII"
    if not table_offset or count > _MAX_SECTIONS or entry_size < struct.calcsize(entry):
        return {}
    if names_index >= count:
        return {}
    f.seek(table_offset)
    table = _read(f, entry_size * count)
    # (name offset, file offset, size) of every section
    headers: list[tuple[int, int, int]] = []
    for i in range(count):
        h: tuple[int, ...] = struct.unpack_from(entry, table, i * entry_size)
        headers.append((h[0], h[4], h[5]))

    def content(offset: int, size: int) -> bytes:
        if size > _MAX_SECTION:
            raise ValueError("ELF section too large")
        f.seek(offset)
        return _read(f, size)

    _, names_offset, names_size = headers[names_index]
    names = content(names_offset, names_size)
    found: dict[bytes, bytes] = {}
    for name_offset, offset, size in headers:
        name = names[name_offset : names.find(b"\0", name_offset)]
        if name in wanted:
            found[name] = content(offset, size)
    return found


def _read(f: BinaryIO, size: int) -> bytes:
    data = f.read(size)
    if len(data) != size:
        raise ValueError("truncated ELF file")
    return data


def file_version(filename: str) -> str:
    """The version in a file name such as "App-1.2.3-x86_64.AppImage", or ""."""
    match = _FILE_VERSION_RE.search(filename)
    return match.group(1) if match else ""


def _from_appimage(info: bytes, filename: str) -> Origin | None:
    """Parse e.g. `gh-releases-zsync|owner|repo|latest|App-*x86_64.AppImage.zsync`."""
    parts = info.split(b"\0", 1)[0].decode("utf-8", "replace").strip().split("|")
    if len(parts) < 3 or not parts[0].startswith("gh-releases"):
        return None
    repo = parse_repo(f"{parts[1]}/{parts[2]}")
    if repo is None:
        return None
    return Origin(repo, file_version(filename), "AppImage update information")


def _from_go(data: bytes) -> Origin | None:
    start = data.find(_GO_MAGIC)
    if start < 0 or len(data) < start + 32 or not data[start + 15] & _GO_INLINE_STRINGS:
        return None
    _, pos = _go_string(data, start + 32)  # the Go toolchain version
    raw, _ = _go_string(data, pos)
    # The module info is wrapped in two 16-byte markers.
    lines = raw[16:-16].decode("utf-8", "replace").splitlines()
    module = next((ln.split("\t") for ln in lines if ln.startswith("mod\t")), None)
    if module is None or len(module) < 3 or not module[1].startswith("github.com/"):
        return None
    repo = parse_repo(module[1])
    if repo is None:
        return None
    version = module[2]
    if not version.startswith("v") or _GO_PSEUDO_VERSION_RE.search(version):
        flags = next((ln for ln in lines if ln.startswith("build\t-ldflags=")), "")
        match = _GO_LDFLAGS_VERSION_RE.search(flags)
        version = match.group(1) if match else ""
    return Origin(repo, version.removeprefix("v").split("+")[0], "Go build information")


def _go_string(data: bytes, pos: int) -> tuple[bytes, int]:
    """A varint-length-prefixed string at `pos`, and the position after it."""
    length = shift = 0
    while True:
        if pos >= len(data) or shift > 35:
            return b"", len(data)
        byte = data[pos]
        pos += 1
        length |= (byte & 0x7F) << shift
        if byte < 0x80:
            return data[pos : pos + length], pos + length
        shift += 7
