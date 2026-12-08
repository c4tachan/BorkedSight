#!/bin/sh
# Build a current INDI (library, indiserver, core drivers such as LX200/Autostar) and
# chosen third-party drivers from source, and install them in /usr. Debian's own INDI
# packages are years old (1.9.9) and lack newer cameras and the Raspberry Pi camera.
#
#   cd ~/BorkedSight && sh deploy/pi/build-indi.sh
#
# Options (environment variables):
#   INDI_VERSION=v2.2.6   release tag of indilib/indi and indilib/indi-3rdparty
#   INDI_DRIVERS="..."    third-party drivers to build, from: svbony asi qhy playerone
#                         eqmod gpsd libcamera (default: all of them)
#   INDI_CACHE=file.tar.gz  reuse an earlier build saved there, if it's for the same
#                         version, drivers, Debian release and CPU and its libraries are
#                         all present; otherwise build and save the result there
#   JOBS=N                parallel compile jobs (default: by CPU count and memory)
#   CLEAN=1               delete the source and build trees afterwards
#   REPLACE_DEBIAN_INDI=1 remove Debian's INDI packages first (needed if installed)
#
# On a Raspberry Pi Zero 2 W building takes well over an hour; the ready-made image
# (see README.md) has it all built already.
set -eu
INDI_VERSION=${INDI_VERSION:-v2.2.6}
INDI_DRIVERS=${INDI_DRIVERS:-svbony asi qhy playerone eqmod gpsd libcamera}
WORK=${WORK:-$HOME/src/indi-$INDI_VERSION}
MARKER=usr/share/indi/borkedsight-indi-build

say() { printf '\n== %s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
apt_install() { sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "$@"; }

debian_indi=$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 2>/dev/null \
    | awk '$1 ~ /^.i/ && $2 ~ /^(libindi|indi-)/ {print $2}')
if [ -n "$debian_indi" ]; then
    [ "${REPLACE_DEBIAN_INDI:-}" = 1 ] \
        || die "Debian's INDI packages are installed ($(echo $debian_indi)); run again with REPLACE_DEBIAN_INDI=1 to remove them"
    say "Removing Debian's INDI packages"
    # shellcheck disable=SC2086
    sudo apt-get remove -y -q $debian_indi
fi

say "Build dependencies"
sudo apt-get update -qq
apt_install git cmake build-essential pkgconf \
    libcfitsio-dev libnova-dev libusb-1.0-0-dev zlib1g-dev libjpeg-dev libgsl-dev \
    liberfa-dev libcurl4-gnutls-dev libtheora-dev libogg-dev libfftw3-dev libev-dev \
    librtlsdr-dev libxisf-dev libudev-dev libgps-dev
case " $INDI_DRIVERS " in *" libcamera "*)
    if apt-cache show librpicam-app-dev >/dev/null 2>&1; then
        apt_install libcamera-dev librpicam-app-dev libraw-dev libexif-dev libboost-program-options-dev
    else
        echo "librpicam-app-dev isn't available (not Raspberry Pi OS?): skipping the libcamera driver"
        INDI_DRIVERS=$(echo " $INDI_DRIVERS " | sed 's/ libcamera / /')
    fi ;;
esac
INDI_DRIVERS=$(echo $INDI_DRIVERS)                  # tidy spaces, for the marker
. /etc/os-release
WANT="$INDI_VERSION | $INDI_DRIVERS | ${VERSION_CODENAME:-?} | $(uname -m)"

missing_libs() {   # installed INDI programs whose shared libraries aren't all present
    for f in /usr/bin/indiserver /usr/bin/indi_*; do
        [ -f "$f" ] && ldd "$f" 2>/dev/null | grep -q "not found" && echo "${f##*/}"
    done
    return 0
}

if [ -n "${INDI_CACHE:-}" ] && [ -s "$INDI_CACHE" ]; then
    have=$(tar -xzOf "$INDI_CACHE" "./$MARKER" 2>/dev/null || :)
    if [ "$have" = "$WANT" ]; then
        say "Installing the cached build ($WANT)"
        # keep-directory-symlink: /lib is a symlink to /usr/lib and must stay one
        sudo tar -xzf "$INDI_CACHE" -C / --keep-directory-symlink --no-overwrite-dir
        sudo ldconfig
        broken=$(missing_libs)
        if [ -z "$broken" ]; then
            say "INDI $INDI_VERSION installed from $INDI_CACHE"
            exit 0
        fi
        echo "The cached build needs libraries this system doesn't have ($(echo $broken)); building afresh"
    else
        echo "The cached build is for '${have:-unknown}', not '$WANT'; building afresh"
    fi
fi

# Compile jobs: one per CPU, but each C++ job can take ~700 MB of memory.
if [ -z "${JOBS:-}" ]; then
    mem_mb=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo)
    JOBS=$(( mem_mb / 700 ))
    [ "$JOBS" -ge 1 ] || JOBS=1
    [ "$JOBS" -le "$(nproc)" ] || JOBS=$(nproc)
fi

mkdir -p "$WORK"
cd "$WORK"
STAGE=$WORK/stage                  # a second copy of everything installed, for INDI_CACHE
rm -rf "$STAGE"

build() {   # $1 source dir, then extra cmake options
    src=$1; shift
    say "Building $(basename "$src") with $JOBS job(s)"
    mkdir -p "build-$(basename "$src")"
    # FIX_WARNINGS=OFF: INDI turns compiler warnings into errors by default, and newer
    # compilers than INDI was tested with warn about harmless code (GCC 14 on Trixie).
    (cd "build-$(basename "$src")" \
        && cmake -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release -DFIX_WARNINGS=OFF \
            "$@" "../$src" >/dev/null \
        && make -j"$JOBS" \
        && sudo make install >/dev/null \
        && { [ -z "${INDI_CACHE:-}" ] || sudo make install DESTDIR="$STAGE" >/dev/null; })
}

[ -d indi ] || git clone -q --depth 1 --branch "$INDI_VERSION" https://github.com/indilib/indi.git
build indi -DINDI_BUILD_UNITTESTS=OFF -DINDI_BUILD_INTEGTESTS=OFF \
    -DINDI_BUILD_STATIC=OFF -DINDI_BUILD_EXAMPLES=OFF
sudo ldconfig

# Each driver and the vendor SDK library it needs, which is built and installed first.
dirs=cmake_modules
for d in $INDI_DRIVERS; do
    case $d in
        svbony|asi|qhy|playerone) dirs="$dirs lib$d indi-$d" ;;
        eqmod|gpsd|libcamera)     dirs="$dirs indi-$d" ;;
        *) die "unknown driver '$d' (choose from: svbony asi qhy playerone eqmod gpsd libcamera)" ;;
    esac
done
if [ ! -d indi-3rdparty ]; then
    git clone -q --depth 1 --branch "$INDI_VERSION" --filter=blob:none --sparse \
        https://github.com/indilib/indi-3rdparty.git
fi
# shellcheck disable=SC2086
(cd indi-3rdparty && git sparse-checkout set $dirs)
for d in $dirs; do
    case $d in lib*) build "indi-3rdparty/$d" ;; esac
done
sudo ldconfig
for d in $dirs; do
    case $d in
        indi-libcamera)
            # INDI 2.2.6 tests for libcamera's renamed PixelArrayArea property by
            # compiling *and linking* a test without libcamera, so the test always fails
            # and the build then uses the old name. Answer the test from the header.
            # Reported: https://github.com/indilib/indi-3rdparty/issues/1437
            if grep -qs PixelArrayArea /usr/include/libcamera/libcamera/property_ids.h; then
                build "indi-3rdparty/$d" -DHAVE_LIBCAMERA_PIXEL_ARRAY_AREA=ON
            else
                build "indi-3rdparty/$d"
            fi ;;
        indi-*) build "indi-3rdparty/$d" ;;
    esac
done
sudo ldconfig
command -v udevadm >/dev/null && sudo udevadm control --reload-rules 2>/dev/null || true

if [ -n "${INDI_CACHE:-}" ]; then
    say "Saving the build to $INDI_CACHE"
    echo "$WANT" | sudo tee "/$MARKER" "$STAGE/$MARKER" >/dev/null
    mkdir -p "$(dirname "$INDI_CACHE")"
    sudo tar -czf "$INDI_CACHE" -C "$STAGE" .
    ls -l "$INDI_CACHE"
fi
if [ "${CLEAN:-}" = 1 ]; then
    cd /
    sudo rm -rf "$WORK"
fi
say "INDI $INDI_VERSION installed"
ls /usr/bin/indi_*_ccd /usr/bin/indi_*_telescope /usr/bin/indi_gpsd 2>/dev/null | xargs -n1 basename | paste -sd' '
