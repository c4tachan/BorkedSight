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
#   JOBS=N                parallel compile jobs (default: by CPU count and memory)
#   CLEAN=1               delete the source and build trees afterwards
#   REPLACE_DEBIAN_INDI=1 remove Debian's INDI packages first (needed if installed)
#
# On a Raspberry Pi Zero 2 W this takes well over an hour; the ready-made image
# (see README.md) has it all built already.
set -eu
INDI_VERSION=${INDI_VERSION:-v2.2.6}
INDI_DRIVERS=${INDI_DRIVERS:-svbony asi qhy playerone eqmod gpsd libcamera}
WORK=${WORK:-$HOME/src/indi-$INDI_VERSION}

say() { printf '\n== %s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
apt_install() { sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "$@"; }

if dpkg-query -W -f '${Status}\n' libindi1 indi-bin 2>/dev/null | grep -q "install ok installed"; then
    [ "${REPLACE_DEBIAN_INDI:-}" = 1 ] \
        || die "Debian's INDI packages are installed; run again with REPLACE_DEBIAN_INDI=1 to remove them"
    say "Removing Debian's INDI packages"
    sudo apt-get remove -y -q 'indi-*' 'libindi*'
fi

# Compile jobs: one per CPU, but each C++ job can take ~700 MB of memory.
if [ -z "${JOBS:-}" ]; then
    mem_mb=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo)
    JOBS=$(( mem_mb / 700 ))
    [ "$JOBS" -ge 1 ] || JOBS=1
    [ "$JOBS" -le "$(nproc)" ] || JOBS=$(nproc)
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

mkdir -p "$WORK"
cd "$WORK"

build() {   # $1 source dir, then extra cmake options
    src=$1; shift
    say "Building $(basename "$src") with $JOBS job(s)"
    mkdir -p "build-$(basename "$src")"
    (cd "build-$(basename "$src")" \
        && cmake -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release "$@" "../$src" >/dev/null \
        && make -j"$JOBS" \
        && sudo make install >/dev/null)
}

[ -d indi ] || git clone -q --depth 1 --branch "$INDI_VERSION" https://github.com/indilib/indi.git
build indi -DINDI_BUILD_UNITTESTS=OFF -DINDI_BUILD_INTEGTESTS=OFF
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
    case $d in indi-*) build "indi-3rdparty/$d" ;; esac
done
sudo ldconfig
command -v udevadm >/dev/null && sudo udevadm control --reload-rules 2>/dev/null || true

if [ "${CLEAN:-}" = 1 ]; then
    cd /
    rm -rf "$WORK"
fi
say "INDI $INDI_VERSION installed: $(indiserver --help 2>&1 | head -1 || true)"
ls /usr/bin/indi_*_ccd /usr/bin/indi_*_telescope /usr/bin/indi_gpsd 2>/dev/null | xargs -n1 basename | paste -sd' '
