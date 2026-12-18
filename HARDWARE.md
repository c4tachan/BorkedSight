# Tested hardware

These are the parts BorkedSight has actually been run with, so you can buy the same ones or
pick close equivalents. Anything INDI supports should work in principle, but the items
below are the ones known to work, along with a few known not to.

## Buying the parts for a standalone box

Two Amazon shopping lists have the parts for a Raspberry Pi Zero 2 W box:

* **[BorkedSight Zero base shopping list](https://www.amazon.com/hz/wishlist/ls/2ZAE9EKWPKIS)**:
  everything a box always needs. It has two status screens: buy **one**, not both
  (see [Status screen](README.md#status-screen) in the README):
  * the **Adafruit PiOLED**: small, on I2C, plugs onto header pins 1-6 and leaves the rest
    of the header free (for a GPS module, say)
  * the **Waveshare 2.23" OLED HAT**: bigger, on SPI, covers the whole header
* **[Camera list](https://www.amazon.com/hz/wishlist/ls/1SCDNWX8N5EBB)**: only if you want
  the **Innomaker Raspberry Pi camera** in the box. It solves and centers with 2 s
  exposures (see Setup 3 below)

Then print a case for your screen, with or without the camera: see
[3D-printed cases](README.md#3d-printed-cases) in the README.

## Setup 1: StellarMate + EQMod mount

| Part | What was used | Notes |
|---|---|---|
| Computer | **StellarMate OS** on a self-built x86_64 PC (not a Raspberry Pi or StellarMate's own hardware) | INDI and KStars come from StellarMate's Flatpak. SSH is on port 5624 |
| Telescope | **Meade LX80** optical tube: 8" f/10 SCT, 2032 mm | Gotos put objects in a 4.5 mm eyepiece (about 450×) |
| Mount | **Bresser EXOS-2**, converted to EQMod control with an **EQStarPro** | INDI driver `indi_eqmod_telescope` ("EQMod Mount"). Any EQMod-compatible mount (Sky-Watcher EQ5/HEQ5/EQ6 GoTo, AZ-EQ6, and so on) uses the same driver |
| Guide camera | **SVBONY SV905C** (colour, 1280×960, 3.75 µm pixels, USB 2.0) | INDI driver `indi_svbony_ccd` ("SVBONY CCD SV905C") |
| Guide scope | **SVBONY SV165** (30 mm, nominal 120 mm focal length) | Plate solving measured about 128 mm. Use the solved value for `optics.focal_length_mm` |
| Plate solver | ASTAP with the **D50** star database | See the README for installing the database on StellarMate OS |

## Setup 2: Standalone Raspberry Pi box + Meade Autostar

| Part | What was used | Notes |
|---|---|---|
| Computer | **Raspberry Pi Zero 2 W** | Raspberry Pi OS Lite 64-bit (Debian 13 "trixie", Python 3.13). A solve takes 0.35-0.7 s, and everything together peaks around 230 of 460 MB RAM |
| USB | A small USB hub on the Zero's data port (micro-USB OTG) | The Zero 2 W has only one USB data port, and the camera and serial adapter need one each |
| Telescope | **Meade DS-2114** (DS-2000 series: 114 mm, 1000 mm, single-arm alt-az) | |
| Handset | **Meade Autostar #497**, firmware **43Eg** (reports "ETX Autostar") | Driven directly with `mount.driver: "lx200-serial"`. See the Autostar section of the README |
| Handset cable | **Meade #505 Connector Cable Set** | From the handset's serial jack to a DB-9 RS-232 plug |
| Serial adapter | USB to RS-232 (DB-9) adapter with an **FTDI FT232R** chip | Shows up as `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_...`. FTDI adapters have reliable Linux drivers |
| Guide camera | **SVBONY SV905C** | INDI driver built by `deploy/pi/install-thirdparty.sh`. Also works with the ready-made Pi image's driver (INDI 2.2), which finds it when it's plugged in while running |
| Guide scope | **SVBONY SV165** | |
| Status screen | **Adafruit PiOLED, product 3527** (128×32 SSD1306, I2C address 0x3c) | Plugs onto header pins 1-6. Also works on the ready-made Pi image, whose default settings expect it. Generic 128×64 I2C modules (SSD1306 or SH1106) are supported but not yet tested on hardware |
| Plate solver | Current **ASTAP command-line** build (aarch64), **D05** database | Installed by `deploy/pi/install-thirdparty.sh` |
| Star-chart app | **Stellarium Mobile Plus** | Sends J2000 coordinates: set `lx200.epoch` to `"j2000"` |

### GPS wiring (optional)

`setup-pi.sh` configures gpsd and chrony for a GPS module on the Pi's serial pins. Use a
module that runs on 3.3 V and outputs NMEA at 9600 baud (most u-blox NEO-6M/7M/8M boards
do), or a USB GPS. With the PiOLED fitted, its pins 1-6 are covered, so wire the GPS like
this:

| GPS pin | Pi header pin |
|---|---|
| VCC (3.3 V) | 17 (3.3 V) |
| GND | 14 |
| TX | 10 (GPIO15, RXD) |
| RX | 8 (GPIO14, TXD) |

## Setup 3: Standalone Raspberry Pi box + EQMod mount + Raspberry Pi camera

| Part | What was used | Notes |
|---|---|---|
| Computer | **Raspberry Pi Zero 2 W** | Raspberry Pi OS Lite 64-bit with Debian's INDI 1.9.9, set up with `deploy/pi/setup-pi.sh` |
| Mount controller | **EQStarPro** (speaks the EQMod protocol) on a **Bresser EXOS-2** | Through its USB-serial adapter (CP2102 chip) on `/dev/ttyUSB0` at 9600 baud. INDI driver `indi_eqmod_telescope` ("EQMod Mount") connected first time and reports an EQ6 mount. Gotos and centering work: one evening it centered Saturn, the Pleiades, Uranus, the Double Cluster and M33, each in 2 solves |
| Guide camera | **Raspberry Pi Camera Module v1** (OV5647, 5 MP, 1.4 µm pixels) or a clone, on the camera ribbon connector | Driver `indi_pylibcamera` 3.3.0, installed by hand from PyPI in a Python venv (no setup script installs it). Set `optics.pixel_size_um` to 1.4. Pictures and the focus loop work (about 6 s a frame at full size). The longest exposure is about 3 s, but 2 s is enough: full-size frames showed 60-140 stars and solved in about 3.5 s. The driver froze once, on its very first run. Boxes set up before December 2026 need the boot fix in the README's troubleshooting table |
| Guide optics | A **25 mm** focal length lens on the camera | 11.6″ per pixel, a field of about 8.4° × 6.3°. Solves with the **D05** database. Set `optics.focal_length_mm` to 25 and `camera.exposure_s` to 2 |
| Status screen | **Waveshare 2.23" OLED HAT** (128×32 SSD1305, SPI) | `display.type: "waveshare-2.23"`. Covers the whole header |

## Choosing a guide camera and scope

The guide camera's field of view decides which ASTAP star database you need. The SV905C on
the SV165 sees about 2.1° × 1.6° at 6.0″ per pixel:

* field of view in degrees ≈ 0.0573 × pixel size (µm) × pixel count / focal length (mm)
* D05 (about 100 MB) covers fields of 0.6-6°, which suits most mini guide scopes
* D50 (about 900 MB) covers fields from about 0.2° up, for longer focal lengths

Colour and mono guide cameras both work.

## Known not to work

| Part | Problem |
|---|---|
| **Meade Autostar #494** (the basic handset sold with the DS-2000, ETX-60/70/80) | It has no serial port, so nothing can drive it. Replace it with a #497 Autostar. On the DS-2000 and ETX series the #497 plugs into the same HBX port |
| **SVBONY SV905C2** | Wouldn't open with the SVBONY SDK 1.9.8 driver that `install-thirdparty.sh` builds against Debian's INDI 1.9.9 ("get camera pixel size failed"). Probably needs a newer SDK; the ready-made Pi image (INDI 2.2) has one, but that hasn't been tested yet |
| **Debian's `astap-cli` package** (2024.05) | Failed to solve SV905C colour frames that current ASTAP builds solve. Use `install-thirdparty.sh` |
| Handsets from other brands (such as the Bresser EXOS-2 GoTo) on a Meade mount | They can't drive Meade motors. Use a Meade handset |

## Untested, but expected to work

* **SkySafari Plus/Pro** and other apps that drive a Meade LX200 over Wi-Fi
* **Classic Meade LX200** handsets, with the Meade #507 cable
* Other Raspberry Pi models (3, 4, 5) running Raspberry Pi OS Lite 64-bit
* Astroberry and other INDI computers in place of StellarMate
* **ZWO ASI, QHY and Player One** guide cameras, and the **Raspberry Pi camera** with
  `indi_libcamera_ccd` (Setup 3 used `indi_pylibcamera`). Their INDI drivers are in the
  ready-made Pi image

If you get BorkedSight working on other hardware, please open an issue or pull request
to add it here.
