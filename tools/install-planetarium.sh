#!/bin/sh
# Install Stellarium Web Engine and its offline sky data for BorkedSight's planetarium page (/sky).
#
#   sh tools/install-planetarium.sh [DEST]
#
# DEST is planetarium.dir in config.json, by default <data_dir>/planetarium
# (~/.local/share/borkedsight/planetarium; for the Pi image's _borkedsight user, whose home
# is /var/lib/borkedsight, /var/lib/borkedsight/.local/share/borkedsight/planetarium).
# Run it as the user BorkedSight runs as.
#
# The engine is C compiled to WebAssembly with Emscripten. It's built in the emscripten/emsdk
# Docker image the engine's own project uses, so this needs Docker and the internet once.
# Building on a Pi Zero takes too long and too much memory: build on a PC and copy the
# planetarium.tar.gz this leaves in the current directory, then on the box:
#
#   TARBALL=planetarium.tar.gz sh tools/install-planetarium.sh [DEST]
#
# It also downloads colour sky photos for the planetarium (the Digitized Sky Survey, from
# Stellarium's copy) so they work at the scope without internet. DSS_ORDER says how detailed:
# 3 about 12 MB (52"/pixel), 4 about 50 MB (26"), 5 about 200 MB (13"); 0 none. Default 4.
# Phones with internet load finer detail online (planetarium.dss_url).
#
# The Raspberry Pi image has the planetarium but not the sky photos. PHOTOS_ONLY=1 downloads
# just those, into a DEST that already has the engine:
#
#   PHOTOS_ONLY=1 sh tools/install-planetarium.sh [DEST]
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
DSS_ORDER=${DSS_ORDER:-4}
DSS_URL=${DSS_URL:-https://data.stellarium.org/surveys/dss}
PHOTOS_ONLY=${PHOTOS_ONLY:-}

if [ -n "$PHOTOS_ONLY" ]; then
    [ -e "$DEST/stellarium-web-engine.wasm" ] \
        || { echo "No planetarium in $DEST to add sky photos to: install it first (without PHOTOS_ONLY)"; exit 1; }
elif [ -z "$TARBALL" ]; then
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

if [ -z "$PHOTOS_ONLY" ]; then
    mkdir -p "$DEST"
    tar -xzf "$TARBALL" -C "$DEST"
fi
for f in stellarium-web-engine.js stellarium-web-engine.wasm skydata/stars/properties; do
    [ -e "$DEST/$f" ] || { echo "Missing $DEST/$f: is $TARBALL a planetarium build?"; exit 1; }
done
# The sky photos are fetched here rather than shipped in the tarball: they're the Digitized
# Sky Survey's (STScI/NASA, colored by CDS), not ours to redistribute.
if [ "$DSS_ORDER" -ge 3 ] 2>/dev/null; then
    dss="$DEST/skydata/surveys/dss"
    echo "Downloading sky photos to level $DSS_ORDER (resumes if interrupted)..."
    mkdir -p "$dss/Norder3"
    if curl -fsS --retry 3 -o "$dss/properties.tmp" "$DSS_URL/properties" \
       && curl -fsS --retry 3 -o "$dss/Norder3/Allsky.webp.tmp" "$DSS_URL/Norder3/Allsky.webp" \
       && mv "$dss/Norder3/Allsky.webp.tmp" "$dss/Norder3/Allsky.webp"; then
        # Every tile from level 3 (the coarsest there is) down to DSS_ORDER, 8 at a time.
        awk -v max="$DSS_ORDER" 'BEGIN { for (o = 3; o <= max; o++) { n = 12 * 4 ^ o
            for (p = 0; p < n; p++) printf "Norder%d/Dir%d/Npix%d.webp\n", o, int(p / 10000) * 10000, p } }' |
        while read -r t; do [ -s "$dss/$t" ] || echo "$t"; done |
        xargs -P 8 -I{} sh -c 'mkdir -p "$(dirname "$1/$2")" && curl -fsS --retry 3 -o "$1/$2.tmp" "$3/$2" && mv "$1/$2.tmp" "$1/$2"' _ "$dss" {} "$DSS_URL" \
            || echo "Some sky photo tiles failed to download: run this again to fetch the rest"
        # Tell the engine how deep this copy goes, so it never asks the box for finer tiles.
        sed -e "s/^hips_order .*/hips_order           = $DSS_ORDER/" -e '/^hips_service_url/d' \
            "$dss/properties.tmp" > "$dss/properties" && rm -f "$dss/properties.tmp"
        echo "Sky photos: $(du -sh "$dss" | cut -f1) in $dss"
    else
        # Only this run's partial files: a copy from an earlier run stays as it was.
        rm -f "$dss/properties.tmp" "$dss/Norder3/Allsky.webp.tmp"
        if [ -s "$dss/properties" ]; then
            echo "Couldn't download the sky photos (no internet?): kept the copy already in $dss"
        else
            rmdir "$dss/Norder3" "$dss" 2>/dev/null || true
            echo "Couldn't download the sky photos (no internet?): phones with internet still load them online"
        fi
    fi
fi

echo "Installed the planetarium in $DEST. If that isn't <data_dir>/planetarium, set"
echo "planetarium.dir in config.json, then restart BorkedSight and open http://<box>/sky"
