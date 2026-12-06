#!/bin/sh
# Turn Raspberry Pi OS Lite (64-bit) into a standalone BorkedSight box: indiserver and
# BorkedSight start at boot, the GPS (GPIO serial) sets location and time, and a Wi-Fi
# hotspot comes up when no known network is in range. Safe to run again.
#
#   cd ~/BorkedSight && sh deploy/pi/setup-pi.sh
#
# Hotspot name and password: HOTSPOT_SSID=... HOTSPOT_PSK=... sh deploy/pi/setup-pi.sh
# ASTAP, its star database and the SVBONY camera driver come from outside Debian:
# see install-thirdparty.sh.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
ME=$(id -un)
HOTSPOT_SSID=${HOTSPOT_SSID:-BorkedSight}
HOTSPOT_PSK=${HOTSPOT_PSK:-borkedsight}
BOOT=/boot/firmware

say() { printf '\n== %s\n' "$*"; }

say "Packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
    indi-bin indi-eqmod indi-gpsd gpsd gpsd-clients chrony dnsmasq-base \
    python3-numpy python3-pil

say "Boot config: headless, GPS on the GPIO serial port"
if ! grep -q "^# BorkedSight" "$BOOT/config.txt"; then
    sudo cp -n "$BOOT/config.txt" "$BOOT/config.txt.orig"
    sudo sed -i -e 's/^dtoverlay=vc4-kms-v3d/#dtoverlay=vc4-kms-v3d  # headless (BorkedSight)/' \
        -e 's/^dtparam=audio=on/#dtparam=audio=on/' \
        -e 's/^camera_auto_detect=1/camera_auto_detect=0/' \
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
sudo systemctl disable --now hciuart 2>/dev/null || true

say "I2C, for the PiOLED status screen"
sudo raspi-config nonint do_i2c 0
sudo usermod -aG i2c "$ME"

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
sudo systemctl restart gpsd chrony

say "Clock helper: lets BorkedSight set the time from the star-chart app"
sudo install -m 755 "$HERE/borkedsight-settime" /usr/local/sbin/borkedsight-settime
echo "$ME ALL=(root) NOPASSWD: /usr/local/sbin/borkedsight-settime" > /tmp/borkedsight-sudoers
sudo visudo -cf /tmp/borkedsight-sudoers
sudo install -m 440 /tmp/borkedsight-sudoers /etc/sudoers.d/borkedsight-settime
rm /tmp/borkedsight-sudoers

say "Hotspot '$HOTSPOT_SSID' (used when no known Wi-Fi is in range)"
if ! nmcli -t -f NAME connection show | grep -qx BorkedSight-Hotspot; then
    sudo nmcli connection add type wifi ifname wlan0 con-name BorkedSight-Hotspot autoconnect no \
        ssid "$HOTSPOT_SSID" 802-11-wireless.mode ap 802-11-wireless.band bg \
        ipv4.method shared wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$HOTSPOT_PSK" >/dev/null
fi
# WPA2 only (NetworkManager's default also offers the old, weak WPA1)
sudo nmcli connection modify BorkedSight-Hotspot wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp
sudo install -m 755 "$HERE/borkedsight-wifi" /usr/local/sbin/borkedsight-wifi

say "Services"
[ -f /etc/default/borkedsight-indi ] || sudo install -m 644 "$HERE/borkedsight-indi.default" /etc/default/borkedsight-indi
for unit in indiserver.service borkedsight.service borkedsight-wifi.service; do
    sed -e "s/^User=borkedsight/User=$ME/" -e "s#/home/borkedsight/BorkedSight#$REPO#g" "$HERE/$unit" \
        | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable indiserver borkedsight borkedsight-wifi

[ -f "$REPO/config.json" ] || { cp "$HERE/config.example.json" "$REPO/config.json"; echo "created $REPO/config.json"; }

say "Missing pieces"
command -v astap_cli >/dev/null || echo "- ASTAP: run deploy/pi/install-thirdparty.sh"
ls /opt/astap/d05/*.1476 >/dev/null 2>&1 || ls /opt/astap/*.1476 >/dev/null 2>&1 \
    || echo "- ASTAP star database: run deploy/pi/install-thirdparty.sh"
command -v indi_svbony_ccd >/dev/null || echo "- SVBONY camera driver: run deploy/pi/install-thirdparty.sh"
echo "Done. Start now with: sudo systemctl restart indiserver borkedsight"
