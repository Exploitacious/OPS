#!/usr/bin/env bash
# Build our TailRemote package: the official .deb with only its binary replaced by one built from our fork, on Debian 13
# because the result runs on it and on Ubuntu 26.04 (the newer glibc of the two would lock the older out).
# The fork (github.com/Exploitacious/tailremote, branch `patched`) is the release tag plus our commits, with tests:
#   - a diagonal scroll made wlroots abort, and every program on the desktop died with Sway. Upstream says its own fix ships
#     in the release after 2.5.1 (LewisOrton/tailremote issue 386): drop ours then;
#   - /api/status says how long ago the viewer last used mouse or keyboard, which `adesk` needs for turns;
#   - TAILREMOTE_TAILNET_ONLY=1. Without it TailRemote announces the box on the LAN (mDNS), and on a box with no Tailscale
#     it opens its "Direct Network" on every interface by itself.
# Needs docker and gh. For a new release: rebase `patched` onto its tag and push it, set VERSION, UPSTREAM_SHA256 and COMMIT
# here and VERSION in bin/adesk, run this, commit the .deb and package.sha256. TailRemote is AGPL-3.0; the fork is the source.
set -euo pipefail
VERSION=2.5.1
REVISION=umb2
UPSTREAM_SHA256=3871de4dea3298e91add0e17f57a0635723a5a5f4e811bd1fe73d32c5af3fec8
REPO=LewisOrton/tailremote
FORK=Exploitacious/tailremote
COMMIT=1e3c47a745ac056059351a812ad3511e3f7e2500
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

gh release download "v$VERSION" -R "$REPO" -p "tailremote_${VERSION}_amd64.deb" -D "$WORK"
DEB="$WORK/tailremote_${VERSION}_amd64.deb"
echo "$UPSTREAM_SHA256  $DEB" | sha256sum -c -
gh attestation verify "$DEB" -R "$REPO" >/dev/null
git clone -q "https://github.com/$FORK.git" "$WORK/src"
git -C "$WORK/src" fetch -q "https://github.com/$REPO.git" "refs/tags/v$VERSION:refs/tags/upstream"
git -C "$WORK/src" checkout -q "$COMMIT"
git -C "$WORK/src" merge-base --is-ancestor upstream "$COMMIT" || { echo "$COMMIT is not built on v$VERSION"; exit 1; }
git -C "$WORK/src" log --oneline upstream.."$COMMIT"
docker build -q -t tailremote-build:13 - < "$HERE/Dockerfile" >/dev/null
mkdir "$WORK/out"
docker run --rm --cpus "${BUILD_CPUS:-8}" -v "$WORK/src:/src:ro" -v "$WORK/out:/out" tailremote-build:13 bash -c "
  set -e; cp -r /src /b; cd /b
  cmake -S linux -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DTAILREMOTE_VERSION=$VERSION >/dev/null
  cmake --build build --parallel ${BUILD_CPUS:-8} >/out/build.log 2>&1 || { tail -30 /out/build.log; exit 1; }
  ctest --test-dir build -j 6 --timeout 60 >/out/ctest.log 2>&1 || true
  strip -o /out/tailremote build/tailremote; chown -R $(id -u):$(id -g) /out"
grep -E 'tests passed|\(Failed\)|\(Timeout\)' "$WORK/out/ctest.log" || true
dpkg-deb -R "$DEB" "$WORK/pkg"
install -m 755 "$WORK/out/tailremote" "$WORK/pkg/usr/bin/tailremote"
sed -i "s/^Version: .*/Version: $VERSION+$REVISION/" "$WORK/pkg/DEBIAN/control"
OUT="$HERE/tailremote_${VERSION}+${REVISION}_amd64.deb"
rm -f "$HERE"/tailremote_*.deb
dpkg-deb --root-owner-group -Zxz -b "$WORK/pkg" "$OUT" >/dev/null
(cd "$HERE" && sha256sum "$(basename "$OUT")" > package.sha256 && cat package.sha256)
