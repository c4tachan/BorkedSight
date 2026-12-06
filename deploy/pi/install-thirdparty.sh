#!/bin/sh
# Download and install what Debian doesn't package (or packages too old):
#   - ASTAP command-line solver, current aarch64 build (Debian's 2024.05 astap-cli fails
#     to solve some colour guide-camera frames that current versions solve)
#   - ASTAP D05 star database (guide-scope fields of 0.6-6 degrees)
#   - INDI SVBONY camera driver, built from indi-3rdparty at the tag matching Debian's
#     libindi (the SVBONY SDK itself ships as a binary in that repository)
#
#   cd ~/BorkedSight && sh deploy/pi/install-thirdparty.sh
set -eu
SF=https://sourceforge.net/projects/astap-program/files
WORK=$HOME/src
mkdir -p "$WORK"

if [ "${SKIP_ASTAP:-}" != 1 ]; then
    echo "== ASTAP command-line solver"
    curl -fsSL --retry 3 -o "$WORK/astap_cli.zip" "$SF/linux_installer/astap_command-line_version_Linux_aarch64.zip/download"
    unzip -o -q "$WORK/astap_cli.zip" -d "$WORK/astap_cli"
    sudo install -m 755 "$WORK/astap_cli/astap_cli" /usr/local/bin/astap_cli
    /usr/local/bin/astap_cli -h 2>&1 | head -1
fi

if [ ! -e /opt/astap/d05/d05_0101.1476 ]; then
    echo "== ASTAP D05 star database (~100 MB)"
    sudo mkdir -p /opt/astap/d05
    sudo chown "$(id -un):" /opt/astap/d05
    curl -fsSL --retry 3 -o "$WORK/d05.zip" "$SF/star_databases/d05_star_database.zip/download"
    unzip -o -q "$WORK/d05.zip" -d /opt/astap/d05
    rm "$WORK/d05.zip"
fi

if ! command -v indi_svbony_ccd >/dev/null; then
    echo "== INDI SVBONY driver"
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
        git cmake build-essential pkg-config libindi-dev libcfitsio-dev libusb-1.0-0-dev zlib1g-dev libnova-dev
    tag=v$(dpkg-query -W -f '${Version}' libindi-dev | sed 's/[+~-].*//')
    cd "$WORK"
    [ -d indi-3rdparty ] || git clone -q --depth 1 --branch "$tag" --filter=blob:none --sparse \
        https://github.com/indilib/indi-3rdparty.git
    cd indi-3rdparty
    git sparse-checkout set libsvbony indi-svbony cmake_modules
    for p in libsvbony indi-svbony; do
        mkdir -p "build-$p"
        (cd "build-$p" && cmake -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release "../$p" >/dev/null \
            && make -j2 && sudo make install)
    done
    sudo udevadm control --reload-rules
fi
echo "Done. Restart with: sudo systemctl restart indiserver borkedsight"
