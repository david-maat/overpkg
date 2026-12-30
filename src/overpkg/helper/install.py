"""The commands that install a downloaded release as root.

They are fixed `/bin/sh` scripts that get every value as an argument. Root first copies the
download out of the user's reach and checks the copy, so nothing can swap the file between
the check and its use.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from overpkg.core.adapter import FileInstall

_SETUP = """\
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive
export PATH LC_ALL DEBIAN_FRONTEND
umask 022
check() {
    if [ "$(sha256sum <"$1")" != "$2  -" ]; then
        echo "the downloaded file was changed; nothing was installed" >&2
        return 1
    fi
}
"""

# --no-remove: an update must never uninstall something else. The conffile options keep
# the user's edited configuration, since dpkg cannot ask.
_DEB_SCRIPT = (
    _SETUP
    + """\
dir=$(mktemp -d /var/tmp/overpkg-XXXXXXXX)
trap 'rm -rf "$dir"' EXIT
chmod 755 "$dir"
cp -- "$1" "$dir/package.deb"
check "$dir/package.deb" "$2" || exit 1
apt-get install -y --no-remove \\
    -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$dir/package.deb"
"""
)

# Per file: source, SHA-256, old path, new path. All are checked before any is replaced.
_FILES_SCRIPT = (
    _SETUP
    + """\
trap 'for f in "$@"; do case $f in *.overpkg-new) rm -f -- "$f" ;; esac; done' EXIT
n=$#
i=0
while [ "$i" -lt "$n" ]; do
    new=$4.overpkg-new
    set -- "$@" "$new" "$3" "$4"
    rm -f -- "$new"
    cp -- "$1" "$new"
    check "$new" "$2" || exit 1
    chown --reference="$3" -- "$new"
    chmod --reference="$3" -- "$new"
    shift 4
    i=$((i + 4))
done
while [ $# -gt 0 ]; do
    mv -f -- "$1" "$3"
    [ "$2" = "$3" ] || rm -f -- "$2"
    shift 3
done
"""
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def deb_argv(path: Path, sha256: str) -> list[str]:
    return _argv(_DEB_SCRIPT, str(_absolute(path)), _digest(sha256))


def files_argv(files: Sequence[FileInstall]) -> list[str]:
    if not files:
        raise ValueError("no files to install")
    args = [
        value
        for f in files
        for value in (
            str(_absolute(f.source)),
            _digest(f.sha256),
            str(_absolute(f.old)),
            str(_absolute(f.target)),
        )
    ]
    return _argv(_FILES_SCRIPT, *args)


def _argv(script: str, *args: str) -> list[str]:
    return ["/bin/sh", "-c", script, "overpkg", *args]


def _absolute(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError(f"path must be absolute: {path}")
    return path


def _digest(sha256: str) -> str:
    if _SHA256_RE.fullmatch(sha256) is None:
        raise ValueError(f"not a SHA-256 digest: {sha256!r}")
    return sha256
