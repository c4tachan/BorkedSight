#!/bin/sh
# Turn Raspberry Pi OS Lite (64-bit) into a standalone BorkedSight box: indiserver and
# BorkedSight start at boot, the GPS (GPIO serial) sets location and time, and a Wi-Fi
# hotspot comes up when no known network is in range. Safe to run again.
#
#   cd ~/BorkedSight && sh deploy/pi/setup-pi.sh
#
# Hotspot name and password: HOTSPOT_SSID=... HOTSPOT_PSK=... sh deploy/pi/setup-pi.sh
# (or later, borkedsight-hotspot.txt on the SD card's boot partition).
# BS_USER=... runs the services as another user. Also works inside an image being built
# (deploy/image/build-image.sh), where nothing is running: it only edits files then.
# ASTAP and its star database come from outside Debian: see install-thirdparty.sh.
# If INDI is already installed (build-indi.sh), Debian's older INDI packages aren't added.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
ME=${BS_USER:-$(id -un)}
HOTSPOT_SSID=${HOTSPOT_SSID:-BorkedSight}
HOTSPOT_PSK=${HOTSPOT_PSK:-borkedsight}
BOOT=/boot/firmware
LIVE=; [ -d /run/systemd/system ] && LIVE=1        # booted, not an image being built

say() { printf '\n== %s\n' "$*"; }

say "Packages"
INDI_PKGS="indi-bin indi-eqmod indi-gpsd"
command -v indiserver >/dev/null && INDI_PKGS=""       # already built from source
sudo apt-get update -qq
# shellcheck disable=SC2086
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
    $INDI_PKGS gpsd gpsd-clients chrony dnsmasq-base python3-numpy python3-pil curl unzip i2c-tools openssl

say "Boot config: headless, GPS on the GPIO serial port"
if ! grep -q "^# BorkedSight" "$BOOT/config.txt"; then
    sudo cp -n "$BOOT/config.txt" "$BOOT/config.txt.orig"
    sudo sed -i -e 's/^dtoverlay=vc4-kms-v3d/#dtoverlay=vc4-kms-v3d  # headless (BorkedSight)/' \
        -e 's/^dtparam=audio=on/#dtparam=audio=on/' \
        -e 's/^display_auto_detect=1/display_auto_detect=0/' "$BOOT/config.txt"
    printf '\n# BorkedSight: headless, GPS on GPIO 14/15 (PL011 UART)\ngpu_mem=16\nenable_uart=1\ndtoverlay=disable-bt\n' \
        | sudo tee -a "$BOOT/config.txt" >/dev/null
    echo "changed - reboot to apply"
fi
if grep -q "console=serial0" "$BOOT/cmdline.txt"; then
    sudo cp -n "$BOOT/cmdline.txt" "$BOOT/cmdline.txt.orig"
    sudo sed -i 's/console=serial0,[0-9]* //' "$BOOT/cmdline.txt"
    echo "serial console removed - reboot to apply"
fi
sudo systemctl disable hciuart 2>/dev/null || true
[ -z "$LIVE" ] || sudo systemctl stop hciuart 2>/dev/null || true

say "I2C and SPI, for status screens"
for param in i2c_arm spi; do
    if ! grep -q "^dtparam=$param=on" "$BOOT/config.txt"; then
        if grep -q "^#dtparam=$param=on" "$BOOT/config.txt"; then
            sudo sed -i "s/^#dtparam=$param=on/dtparam=$param=on/" "$BOOT/config.txt"
        else
            echo "dtparam=$param=on" | sudo tee -a "$BOOT/config.txt" >/dev/null
        fi
        echo "$param turned on - reboot to apply"
    fi
done
echo i2c-dev | sudo tee /etc/modules-load.d/borkedsight-i2c.conf >/dev/null
[ -z "$LIVE" ] || sudo modprobe i2c-dev || true

say "User $ME: serial ports, I2C, SPI, cameras, GPIO"
for g in dialout i2c spi video gpio plugdev; do
    if getent group "$g" >/dev/null; then sudo usermod -aG "$g" "$ME"; fi
done

say "GPS: gpsd reads /dev/serial0; chrony takes time from it"
sudo tee /etc/default/gpsd >/dev/null <<'EOF'
# BorkedSight: GPS module on the GPIO serial port (USB GPS dongles are found automatically)
DEVICES="/dev/serial0"
GPSD_OPTIONS="-n"
USBAUTO="true"
EOF
sudo install -m 644 "$HERE/chrony-gps.conf" /etc/chrony/conf.d/borkedsight-gps.conf
sudo sed -i 's/^makestep 1 3$/makestep 1 -1/' /etc/chrony/chrony.conf
sudo systemctl enable gpsd chrony
[ -z "$LIVE" ] || sudo systemctl restart gpsd chrony

say "Clock helper: lets BorkedSight set the time from the star-chart app"
sudo install -m 755 "$HERE/borkedsight-settime" /usr/local/sbin/borkedsight-settime
TMPF=$(mktemp)
echo "$ME ALL=(root) NOPASSWD: /usr/local/sbin/borkedsight-settime" > "$TMPF"
sudo visudo -cf "$TMPF"
sudo install -m 440 "$TMPF" /etc/sudoers.d/borkedsight-settime
rm -f "$TMPF"

say "Hotspot '$HOTSPOT_SSID' (used when no known Wi-Fi is in range)"
NMFILE=/etc/NetworkManager/system-connections/BorkedSight-Hotspot.nmconnection
if ! sudo test -e "$NMFILE"; then
    # A keyfile rather than "nmcli connection add", so it also works in an image being built.
    # WPA2 only (NetworkManager's default also offers the old, weak WPA1).
    # umask 077: the file holds the password, so it's never readable by others.
    (umask 077 && sudo tee "$NMFILE" >/dev/null) <<EOF
[connection]
id=BorkedSight-Hotspot
uuid=$(cat /proc/sys/kernel/random/uuid)
type=wifi
interface-name=wlan0
autoconnect=false

[wifi]
mode=ap
band=bg
ssid=$HOTSPOT_SSID

[wifi-security]
key-mgmt=wpa-psk
proto=rsn
pairwise=ccmp
group=ccmp
psk=$HOTSPOT_PSK

[ipv4]
method=shared

[ipv6]
method=auto
EOF
    sudo chmod 600 "$NMFILE"
    [ -z "$LIVE" ] || sudo nmcli connection reload
fi
if [ ! -e "$BOOT/borkedsight-hotspot.txt" ]; then
    sudo install -m 644 "$HERE/borkedsight-hotspot.txt" "$BOOT/borkedsight-hotspot.txt"
fi
sudo install -m 755 "$HERE/borkedsight-wifi" /usr/local/sbin/borkedsight-wifi

say "Services"
[ -f /etc/default/borkedsight-indi ] || sudo install -m 644 "$HERE/borkedsight-indi.default" /etc/default/borkedsight-indi
for unit in indiserver.service borkedsight.service borkedsight-wifi.service; do
    sed -e "s/^User=borkedsight/User=$ME/" -e "s#/home/borkedsight/BorkedSight#$REPO#g" "$HERE/$unit" \
        | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
[ -z "$LIVE" ] || sudo systemctl daemon-reload
sudo systemctl enable indiserver borkedsight borkedsight-wifi

if [ ! -f "$REPO/config.json" ]; then
    if [ -w "$REPO" ]; then cp "$HERE/config.example.json" "$REPO/config.json"
    else sudo cp "$HERE/config.example.json" "$REPO/config.json"; fi
    echo "created $REPO/config.json"
fi
# The web page's Settings save to it, as the service user.
[ "$(stat -c %U "$REPO/config.json")" = "$ME" ] || sudo chown "$ME" "$REPO/config.json"

say "Missing pieces"
command -v indiserver >/dev/null || echo "- INDI: install failed?"
command -v astap_cli >/dev/null || echo "- ASTAP: run deploy/pi/install-thirdparty.sh"
ls /opt/astap/d05/*.1476 >/dev/null 2>&1 || ls /opt/astap/*.1476 >/dev/null 2>&1 \
    || echo "- ASTAP star database: run deploy/pi/install-thirdparty.sh"
command -v indi_svbony_ccd >/dev/null || echo "- SVBONY camera driver: run deploy/pi/install-thirdparty.sh"
echo "Done. Start now with: sudo systemctl restart indiserver borkedsight"
