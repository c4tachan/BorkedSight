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

if ! grep -q "^# BorkedSight" "$CFG"; then
    backup "$CFG"
    sed -i -e 's/^dtoverlay=vc4-kms-v3d/#dtoverlay=vc4-kms-v3d  # headless (BorkedSight)/' \
        -e 's/^dtparam=audio=on/#dtparam=audio=on/' \
        -e 's/^display_auto_detect=1/display_auto_detect=0/' "$CFG"
    printf '\n# BorkedSight: headless, GPS on GPIO 14/15 (PL011 UART)\nenable_uart=1\ndtoverlay=disable-bt\n' >> "$CFG"
    echo "headless and GPS serial port set up - reboot to apply"
fi

# Earlier versions set gpu_mem=16, which loads the cut-down GPU firmware. It has no image
# processor, so a Raspberry Pi camera is detected but can't take pictures.
if grep -q "^gpu_mem=16$" "$CFG"; then
    sed -i 's/^gpu_mem=16$/#gpu_mem=16  # cut-down firmware has no camera ISP/' "$CFG"
    echo "gpu_mem=16 removed (the Raspberry Pi camera needs the full firmware) - reboot to apply"
fi

# Raspberry Pi OS detects cameras by default, but some cards have it switched off.
if ! grep -q "^camera_auto_detect=1" "$CFG"; then
    if grep -q "^camera_auto_detect=" "$CFG"; then
        sed -i 's/^camera_auto_detect=.*/camera_auto_detect=1/' "$CFG"
    else
        echo "camera_auto_detect=1" >> "$CFG"
    fi
    echo "Raspberry Pi camera detection turned on - reboot to apply"
fi

for param in i2c_arm spi; do
    if ! grep -q "^dtparam=$param=on" "$CFG"; then
        if grep -q "^#dtparam=$param=on" "$CFG"; then
            sed -i "s/^#dtparam=$param=on/dtparam=$param=on/" "$CFG"
        else
            echo "dtparam=$param=on" >> "$CFG"
        fi
        echo "$param turned on - reboot to apply"
    fi
done

if grep -q "console=serial0" "$CMDLINE"; then
    backup "$CMDLINE"
    sed -i 's/console=serial0,[0-9]* //' "$CMDLINE"
    echo "serial console removed - reboot to apply"
fi
