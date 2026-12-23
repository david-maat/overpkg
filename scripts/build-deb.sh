#!/usr/bin/env bash
# Build the overpkg .deb into dist/.
#
#   scripts/build-deb.sh                       build on this Debian 13+ system (needs the
#                                              Build-Depends from debian/control)
#   scripts/build-deb.sh --container           build in a throwaway debian:trixie container
#                                              (podman or docker)
#   scripts/build-deb.sh --install-build-deps  as root: install Build-Depends, then build
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

case "${1:-}" in
    --container)
        engine="$(command -v podman || command -v docker || true)"
        [[ -n "$engine" ]] || { echo "error: podman or docker is required" >&2; exit 1; }
        exec "$engine" run --rm -v "$root:/src:Z" -w /src docker.io/library/debian:trixie \
            bash -euo pipefail -c \
            'scripts/build-deb.sh --install-build-deps && chown -R "$(stat -c %u:%g /src)" dist'
        ;;
    --install-build-deps)
        # As root on a throwaway Debian system (container, CI): install the build deps.
        apt-get update -qq
        apt-get install -y -qq --no-install-recommends build-essential devscripts equivs >/dev/null
        mk-build-deps -i -r -t "apt-get -y -qq --no-install-recommends" debian/control >/dev/null
        rm -f overpkg-build-deps_*
        ;;
    "") ;;
    *) echo "usage: $0 [--container | --install-build-deps]" >&2; exit 2 ;;
esac

version="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' src/overpkg/__init__.py)"
[[ -n "$version" ]] || { echo "error: could not read __version__" >&2; exit 1; }
# PEP 440 pre-releases (1.0a1, 1.0rc1, 1.0.dev0) sort before 1.0 in Debian with a tilde.
deb_version="$(sed -E 's/\.?(a|b|rc|dev)([0-9]*)$/~\1\2/' <<<"$version")"

cat > debian/changelog <<CHANGELOG
overpkg (${deb_version}) unstable; urgency=medium

  * Release ${version}. See CHANGELOG.md.

 -- $(sed -n 's/^Maintainer: //p' debian/control)  $(date -R -d "@${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}")
CHANGELOG

dpkg-buildpackage -b -us -uc
mkdir -p dist
mv "../overpkg_${deb_version}_all.deb" dist/
rm -f ../overpkg_"${deb_version}"_*.buildinfo ../overpkg_"${deb_version}"_*.changes
debian/rules clean >/dev/null
echo "Built dist/overpkg_${deb_version}_all.deb"
