#!/bin/sh
# Install Stellarium Web Engine and its offline sky data for BorkedSight's planetarium page (/sky).
#
#   sh tools/install-planetarium.sh [DEST]
#
# DEST is planetarium.dir in config.json, by default <data_dir>/planetarium
# (~/.local/share/borkedsight/planetarium; /var/lib/borkedsight/planetarium for the Pi's
# _borkedsight user). Run it as the user that can write there.
#
# The engine is C compiled to WebAssembly with Emscripten. It's built in the emscripten/emsdk
# Docker image the engine's own project uses, so this needs Docker and the internet once.
# Building on a Pi Zero takes too long and too much memory: build on a PC and copy the
# planetarium.tar.gz this leaves in the current directory, then on the box:
#
#   TARBALL=planetarium.tar.gz sh tools/install-planetarium.sh [DEST]
#
# Stellarium Web Engine is licensed under the GNU AGPL v3 (BorkedSight is MIT). It runs
# unmodified, in the browser, as a separate program; its licence and the exact source it was
# built from are installed next to it, in DEST/LICENSE-AGPL-3.0.txt and DEST/SOURCE.
set -eu

SWE_REPO=${SWE_REPO:-https://github.com/Stellarium/stellarium-web-engine.git}
SWE_COMMIT=${SWE_COMMIT:-e7ed3c82f3deefc22fc9ad830c0b03f18cfb7c10}   # tested with BorkedSight
EMSDK_IMAGE=${EMSDK_IMAGE:-emscripten/emsdk:1.39.17}                   # what the engine's Dockerfile uses
DEST=${1:-$HOME/.local/share/borkedsight/planetarium}
TARBALL=${TARBALL:-}

if [ -z "$TARBALL" ]; then
    command -v docker >/dev/null || { echo "Docker is needed to build the engine (or set TARBALL=...)"; exit 1; }
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    git clone --quiet "$SWE_REPO" "$work/swe"
    git -C "$work/swe" checkout --quiet "$SWE_COMMIT"
    # As the engine's own Dockerfile.jsbuild does: scons from apt, then "make js". The image is
    # Debian 10 (buster), whose packages have moved to archive.debian.org.
    docker run --rm -v "$work/swe:/src" -w /src "$EMSDK_IMAGE" bash -c \
        "sed -i -e 's#deb.debian.org#archive.debian.org#; s#security.debian.org#archive.debian.org#' \
                -e '/buster-updates/d' /etc/apt/sources.list \
         && apt-get -o Acquire::Check-Valid-Until=false update -qq \
         && apt-get install -y -qq scons >/dev/null \
         && source /emsdk/emsdk_env.sh && emscons scons -j4 mode=release \
         && chown -R $(id -u):$(id -g) /src"
    pkg="$work/pkg"
    mkdir -p "$pkg/fonts"
    cp "$work/swe/build/stellarium-web-engine.js" "$work/swe/build/stellarium-web-engine.wasm" "$pkg/"
    # The engine's test sky data: stars to magnitude 7, the base DSO catalogue, constellations,
    # the planets, the Milky Way, about 5 MB. It all comes from the box: no internet at the scope.
    cp -r "$work/swe/apps/test-skydata" "$pkg/skydata"
    cp "$work/swe/apps/simple-html/static/fonts/Roboto-Regular.ttf" \
       "$work/swe/apps/simple-html/static/fonts/Roboto-Bold.ttf" "$pkg/fonts/"
    cp "$work/swe/LICENSE-AGPL-3.0.txt" "$pkg/"
    printf 'Stellarium Web Engine, unmodified\n%s\ncommit %s\nbuilt with %s\n' \
        "$SWE_REPO" "$SWE_COMMIT" "$EMSDK_IMAGE" > "$pkg/SOURCE"
    TARBALL=$PWD/planetarium.tar.gz
    tar -czf "$TARBALL" -C "$pkg" .
    echo "Built $TARBALL"
fi

mkdir -p "$DEST"
tar -xzf "$TARBALL" -C "$DEST"
for f in stellarium-web-engine.js stellarium-web-engine.wasm skydata/stars/properties; do
    [ -e "$DEST/$f" ] || { echo "Missing $DEST/$f: is $TARBALL a planetarium build?"; exit 1; }
done
echo "Installed the planetarium in $DEST. If that isn't <data_dir>/planetarium, set"
echo "planetarium.dir in config.json, then restart BorkedSight and open http://<box>/sky"
