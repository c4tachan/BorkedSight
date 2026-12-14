#!/bin/sh
# Edit a Raspberry Pi's boot partition for a BorkedSight box. setup-pi.sh runs it as root:
#
#   sudo sh deploy/pi/boot-config.sh [/boot/firmware]
#
# Headless, the GPS on the GPIO serial port (no serial console, no Bluetooth on that UART),
# I2C and SPI for status screens, and a Raspberry Pi camera detected at boot. Safe to run
# again: it says what it changed, and the changes need a reboot.
set -eu
BOOT=${1:-/boot/firmware}
CFG=$BOOT/config.txt
CMDLINE=$BOOT/cmdline.txt

backup() { [ -e "$1.orig" ] || cp "$1" "$1.orig"; }
# Add a line at the end of config.txt. Lines there belong to its last [section]: on
# Raspberry Pi OS that's [all], but a card edited by hand may end in [pi4] or the like.
append() {
    [ -z "$(tail -c 1 "$CFG")" ] || echo >> "$CFG"      # it may not end with a newline
    last=$(grep '^\[' "$CFG" | tail -n 1 | sed 's/[[:space:]]*$//')
    [ -z "$last" ] || [ "$last" = "[all]" ] || printf '[all]\n' >> "$CFG"
    printf '%s\n' "$1" >> "$CFG"
}

if ! grep -q "^# BorkedSight" "$CFG"; then
    backup "$CFG"
    sed -i -e 's/^dtoverlay=vc4-kms-v3d/#dtoverlay=vc4-kms-v3d  # headless (BorkedSight)/' \
        -e 's/^dtparam=audio=on/#dtparam=audio=on/' \
        -e 's/^display_auto_detect=1/display_auto_detect=0/' "$CFG"
    append ""
    append "# BorkedSight: headless, GPS on GPIO 14/15 (PL011 UART)"
    append "enable_uart=1"
    append "dtoverlay=disable-bt"
    echo "headless and GPS serial port set up - reboot to apply"
fi

# Earlier versions set gpu_mem=16, which loads the cut-down GPU firmware. It has no image
# processor, so a Raspberry Pi camera is detected but can't take pictures.
if grep -q "^gpu_mem=16$" "$CFG"; then
    sed -i 's/^gpu_mem=16$/#gpu_mem=16  # cut-down firmware has no camera ISP/' "$CFG"
    echo "gpu_mem=16 removed (the Raspberry Pi camera needs the full firmware) - reboot to apply"
fi

# Raspberry Pi OS detects Raspberry Pi cameras by default, but some cards have it switched
# off. Leave it alone if a camera overlay is set by hand: other makers' cameras (Arducam...)
# need camera_auto_detect=0 and their own dtoverlay= line.
if grep -qE "^dtoverlay=(imx[0-9]|ov[0-9]|arducam)" "$CFG"; then
    :
elif grep "^camera_auto_detect=" "$CFG" | grep -qvx "camera_auto_detect=1"; then    # a later =0 wins
    sed -i 's/^camera_auto_detect=.*/camera_auto_detect=1/' "$CFG"
    echo "Raspberry Pi camera detection turned on - reboot to apply"
elif ! grep -q "^camera_auto_detect=1" "$CFG"; then
    append "camera_auto_detect=1"
    echo "Raspberry Pi camera detection turned on - reboot to apply"
fi

for param in i2c_arm spi; do
    if ! grep -q "^dtparam=$param=on" "$CFG"; then
        if grep -q "^#dtparam=$param=on" "$CFG"; then
            sed -i "s/^#dtparam=$param=on/dtparam=$param=on/" "$CFG"
        else
            append "dtparam=$param=on"
        fi
        echo "$param turned on - reboot to apply"
    fi
done

if grep -q "console=serial0" "$CMDLINE"; then
    backup "$CMDLINE"
    sed -i 's/console=serial0,[0-9]* //' "$CMDLINE"
    echo "serial console removed - reboot to apply"
fi
