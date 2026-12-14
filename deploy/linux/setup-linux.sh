#!/bin/sh
# Set up BorkedSight on a Linux PC (Ubuntu 22.04+, Debian 12+ or a derivative such as
# Linux Mint): INDI, the ASTAP plate solver with its D05 star database, and systemd
# services that start indiserver and BorkedSight at boot. Safe to run again.
#
#   cd ~/BorkedSight && sh deploy/linux/setup-linux.sh
#
# Options (environment variables):
#   SKIP_INDISERVER=1  don't run our own indiserver (KStars/Ekos or another program
#                      already starts one on port 7624)
#   SKIP_ASTAP=1       keep the ASTAP that's already installed
#
# For a Raspberry Pi use deploy/pi/setup-pi.sh instead (GPS, status screen, hotspot).
# StellarMate OS needs none of this: see "Install (example: StellarMate)" in README.md.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
ME=$(id -un)

say() { printf '\n== %s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" != 0 ] || die "run this as the user BorkedSight should run as, not as root (it uses sudo itself)"
[ -r /etc/os-release ] || die "can't tell which Linux this is (no /etc/os-release)"
. /etc/os-release
command -v apt-get >/dev/null || die "only Debian and Ubuntu (apt) are supported; install INDI and ASTAP by hand (see README.md)"

say "Packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
    python3 python3-numpy python3-pil curl unzip ca-certificates openssl
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
    || die "BorkedSight needs Python 3.10 or newer; this system has $(python3 -V 2>&1)"

say "INDI"
if [ "${ID:-}" = ubuntu ] || [ -n "${UBUNTU_CODENAME:-}" ]; then
    # Ubuntu and derivatives: the INDI project's PPA, which includes the 3rd-party drivers
    # (SVBONY and others). Package names as given on indilib.org/download/ubuntu.html.
    case ${UBUNTU_CODENAME:-${VERSION_CODENAME:-}} in
        jammy|noble) INDI_PKGS="indi-full" ;;
        resolute)    INDI_PKGS="indi-3rdparty-drivers" ;;
        *) die "the INDI PPA has no packages for '${UBUNTU_CODENAME:-$VERSION_CODENAME}' (it has Ubuntu 22.04, 24.04 and 26.04)" ;;
    esac
    if ! grep -rqs mutlaqja /etc/apt/sources.list /etc/apt/sources.list.d/; then
        sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q software-properties-common
        sudo add-apt-repository -y ppa:mutlaqja/ppa
        sudo apt-get update -qq
    fi
    # shellcheck disable=SC2086
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q $INDI_PKGS
    SKIP_SVBONY=1
else
    # Debian: its own INDI packages; the SVBONY driver is built by install-thirdparty.sh.
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
        indi-bin indi-eqmod
    SKIP_SVBONY=
fi
command -v indiserver >/dev/null || die "indiserver didn't get installed"

say "Serial and USB access"
# Serial mounts (EQMod cables, Autostar handsets through a USB adapter) are owned by dialout.
if ! id -nG "$ME" | tr ' ' '\n' | grep -qx dialout; then
    sudo usermod -aG dialout "$ME"
    echo "added $ME to the dialout group (takes effect at the next login or reboot)"
fi

say "ASTAP plate solver and star database"
SKIP_SVBONY=$SKIP_SVBONY sh "$REPO/deploy/pi/install-thirdparty.sh"

say "Services"
if [ "${SKIP_INDISERVER:-}" = 1 ]; then
    echo "skipping indiserver.service: BorkedSight connects to the indiserver on localhost:7624"
    sed -e "s/^User=stellarmate/User=$ME/" -e "s#/home/stellarmate/BorkedSight#$REPO#g" \
        "$REPO/deploy/borkedsight.service" | sudo tee /etc/systemd/system/borkedsight.service >/dev/null
    sudo systemctl daemon-reload
    sudo systemctl enable borkedsight
else
    if [ ! -f /etc/default/borkedsight-indi ]; then
        sudo tee /etc/default/borkedsight-indi >/dev/null <<'EOF'
# INDI drivers started by indiserver.service (space-separated): the mount.
# Change these to match your mount, then:
#   sudo systemctl restart indiserver borkedsight
# The guide camera's driver isn't listed: BorkedSight starts the one for the camera chosen
# on its Settings page (Guide camera > Camera). List a camera here only if it isn't one of
# those, with that choice on "Started by the INDI server".
# List the installed drivers with: ls /usr/bin/indi_*
DRIVERS="indi_eqmod_telescope"
EOF
    fi
    for unit in indiserver.service borkedsight.service; do
        sed -e "s/^User=borkedsight/User=$ME/" -e "s#/home/borkedsight/BorkedSight#$REPO#g" \
            "$REPO/deploy/pi/$unit" | sudo tee "/etc/systemd/system/$unit" >/dev/null
    done
    sudo systemctl daemon-reload
    sudo systemctl enable indiserver borkedsight
fi

if [ ! -f "$REPO/config.json" ]; then
    cp "$HERE/config.example.json" "$REPO/config.json"
    # Ekos's INDI server starts the camera's driver: BorkedSight can't, so it mustn't
    # look only for SVBONY's camera
    [ "${SKIP_INDISERVER:-}" = 1 ] \
        && sed -i 's/"driver": "indi_svbony_ccd"/"driver": null/' "$REPO/config.json"
    echo "created $REPO/config.json"
fi

say "Firewall"
if command -v ufw >/dev/null && sudo ufw status 2>/dev/null | grep -q "Status: active"; then
    echo "ufw is on. To let phones on your network reach BorkedSight:"
    echo "  sudo ufw allow 4030/tcp   # star-chart apps (LX200)"
    echo "  sudo ufw allow 80,443/tcp # web page (8095,8443 if another web server has 80 and 443)"
else
    echo "no active ufw firewall"
fi

say "Next steps"
if [ "${SKIP_INDISERVER:-}" = 1 ]; then
    echo "1. Edit $REPO/config.json: mount.device, camera.device (and camera.driver null), optics.focal_length_mm."
else
    echo "1. Edit $REPO/config.json: mount.device, camera.driver, optics.focal_length_mm (or use the Settings page)."
    echo "2. Edit /etc/default/borkedsight-indi if your mount needs another driver."
fi
if [ "${SKIP_INDISERVER:-}" = 1 ]; then
    echo "3. Start your INDI drivers (Ekos profile), then: sudo systemctl restart borkedsight"
else
    echo "3. Start: sudo systemctl restart indiserver borkedsight"
fi
echo "4. Watch the log: journalctl -u borkedsight -f"
echo "5. Open http://$(hostname -I 2>/dev/null | cut -d' ' -f1)/ on your phone (if another web server"
echo "   has port 80, the log says BorkedSight moved to port 8095)."
