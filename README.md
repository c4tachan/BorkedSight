# BorkedSight

*Spend less time searching and more time looking,*
*bringing easy plate solving to visual observations.*

Pick a target on the built-in sky chart in your phone's browser, or in your star-chart app;
the mount slews there, the **guide camera** takes a frame, it's plate-solved, and the mount
corrects until the target is centered in the **main scope**. That works even with only an
eyepiece in the main scope.

The guide scope doesn't need to be aligned with the main scope (your finder's sight can be
thoroughly borked). A one-time calibration learns where the main scope points within the
guide-camera image.

* **Built-in sky chart.** The box's web page is a [planetarium](#planetarium): search or
  tap a target and press GoTo. It works offline, in any phone's browser, so there's no app
  to buy or install.
* **Or any LX200 star-chart app.** BorkedSight looks like an ordinary Meade LX200 mount over
  Wi-Fi, so Stellarium Mobile Plus, SkySafari Plus/Pro and similar apps can drive it too.
  Their reticle shows where the main scope *actually* points, according to the last solve.
* **Plain INDI.** It's an ordinary INDI client: StellarMate, Astroberry, or any computer
  running `indiserver`. Ekos and other clients can stay connected alongside it.
* **Pure Python 3.10+ standard library.** Nothing to compile. Plate solving uses ASTAP
  (or astrometry.net). The Raspberry Pi image comes with all of it installed.

[HARDWARE.md](HARDWARE.md) lists the tested hardware with part numbers.

<p>
  <img src="docs/screenshots/sky-phone-m42.png" width="200" alt="Sky chart on a phone, M42 selected, with GoTo, Sync and Calibrate buttons">
  <img src="docs/screenshots/control-phone.png" width="200" alt="Control page: M33 centered to 231 arcseconds after 2 solves">
  <img src="docs/screenshots/camera-phone.png" width="200" alt="Camera page: the last guide-camera frame, 62 stars, solved">
  <img src="docs/screenshots/joystick-phone.png" width="200" alt="The pop-up joystick">
</p>

*The sky chart, a centered goto, the guide camera's last frame and the joystick, in night
mode. More in [docs/screenshots](docs/screenshots).*

```
Star-chart app ─────LX200 / Wi-Fi :4030────▶ BorkedSight ──INDI :7624──▶ indiserver
                                              │                            ├─ mount (e.g. EQMod)
Browser (phone) ─────http(s) :80/:443───────▶ │ control page, planetarium  └─ guide camera
                                              └─ ASTAP plate solver
```

## Requirements

The [ready-made Raspberry Pi image](#ready-made-raspberry-pi-image) has everything
BorkedSight needs: INDI and its drivers, ASTAP with a star database, numpy and Pillow for
the image preview, and the [planetarium](#planetarium). There's nothing else to install:
flash it, pick the mount and camera, and set the guide scope's focal length. Only the
planetarium's sky photos are left out, and phones with internet load them online. You
don't need a star-chart app either: a phone's browser is enough, for the sky chart and
the control page.

On another machine, you provide these (the [Linux PC](#install-on-a-linux-pc-ubuntu-debian-mint)
and [Pi OS Lite](#setting-up-a-pi-yourself) setup scripts install all but the planetarium):

* `indiserver` running with the mount's driver. BorkedSight starts the camera's (see
  [Choosing the guide camera](#choosing-the-guide-camera)); under Ekos, your equipment
  profile starts both
* ASTAP with a star database (see [Plate solver](#plate-solver))
* optionally numpy and Pillow, for the image preview on the web page
* optionally the [planetarium](#planetarium) (`tools/install-planetarium.sh`), to pick
  targets without a star-chart app

Either way, the mount needs its site location and time: on a standalone box from a GPS,
the phone that opens the planetarium, or a star-chart app; under Ekos, from Ekos when it
connects the mount.

BorkedSight connects the mount at startup, again whenever it drops off (a driver restart or
a power cycle), and unparks it each time. A mount you disconnect on purpose (Disconnect in
Ekos) is left alone until it's connected again or BorkedSight restarts. Set `standalone.connect_mount` or `standalone.unpark` to
`false` to leave that to Ekos; if the mount is then still parked, the web page shows an
**Unpark mount** button. It connects the guide camera itself too, and reconnects it if the
driver hangs or crashes.

## Safety

BorkedSight moves the telescope by itself. It slews and makes correction moves after a goto
from your app, connects and unparks the mount at startup, and during **Align handset** the
handset picks its own stars and slews to them. Before you start it:

* **Make sure the scope can swing freely** in every direction. Check cables, the tripod
  legs, the pier and anything nearby. An Autostar can't tell when the tube hits something:
  its motors slip and it still reports reaching the target.
* **Stay with the scope** while it's moving. To stop it, press **Stop** at the bottom of the
  web page (or **Abort / stop mount** on its Control tab), Stop in your app, or switch off
  the mount's power.
* **It doesn't avoid the Sun.** Never use it in daylight unless every optic, including the
  finder and guide scope, has a proper solar filter. A daytime slew can cross the Sun,
  which can blind you and damage the cameras.
* The only pointing limit is `mount.min_altitude_deg` (5° above the horizon by default).
  Gotos and Center both check it, and it's only as good as the site location the mount has.

You use it at your own risk (see [LICENSE](LICENSE)).

## Install (example: StellarMate)

This is for a computer you already have. On a Raspberry Pi, the
[ready-made image](#ready-made-raspberry-pi-image) needs none of it.

```bash
# from your PC (StellarMate OS's SSH may listen on port 5624 rather than 22)
git archive --format=tar HEAD | ssh -p 5624 stellarmate@stellarmate.local \
    "mkdir -p ~/BorkedSight && tar -x -C ~/BorkedSight"

# on the StellarMate
cd ~/BorkedSight
cp config.example.json config.json
nano config.json                     # set optics.focal_length_mm to your guide scope
```

Optional image preview on the web page needs numpy and Pillow. StellarMate OS (Arch-based)
only has StellarMate's own package repo, which doesn't include them, so use pip as the
`stellarmate` user:

```bash
python3 -m pip install --user --break-system-packages numpy pillow
```

On Debian-based systems use `sudo apt install python3-numpy python3-pil` (the Linux PC and
Pi setup scripts already do).

### Plate solver

BorkedSight uses ASTAP's command-line solver. StellarMate ships the program
(`/opt/astap/astap`) but **no star database**. Install one from the ASTAP website
(hnsky.org/astap.htm) into `/opt/astap`. D50 works for fields from about 0.2° up, which
covers guide scopes and most main-camera setups. On StellarMate OS (Arch-based), use the
D50 `.pkg.tar.zst` package:

```bash
sudo pacman -U d50_star_database.pkg.tar.zst     # remove later with: sudo pacman -R D50
```

SourceForge throttles single downloads to a few hundred KB/s, so this 900 MB file can take
a while.

**Set `optics.focal_length_mm`.** ASTAP needs to know the field of view. In testing, a
0.25° image solved in 3 s with the hint and not at all without it. If the focal length
isn't set, BorkedSight falls back to the scale learned from the last successful solve, but
the first solve may fail. If the configured value disagrees with the sky, the log says so
and suggests the right one.

Alternatively set `"solver": {"type": "astrometry", "index_dir": "/opt/astrometry"}`
to use astrometry.net with the index files StellarMate already has. That requires the
`solve-field` program, which StellarMate OS doesn't include.

### Run it

1. Start your equipment profile as usual (mount + guide camera drivers running).
2. `python3 -m borkedsight -c config.json` (add `-v` to see every LX200/INDI message).
3. Open `http://<stellarmate-ip>/` on the phone. On the StellarMate hotspot that's
   usually `10.250.250.1`. Started by hand like this, BorkedSight may not use port 80 (see
   [Web page ports and HTTPS](#web-page-ports-and-https)); the log then says it's on
   `http://<stellarmate-ip>:8095/` instead.

The page has tabs: **Control** (status, Center target, Solve here, Unpark, Align handset),
**Goto** (manual coordinates), **Calibrate**, **Camera** (the guide-camera preview and focus
loop) and **Log**. The current tab is kept in the address (`/#camera` and so on), so a
bookmark or a reload opens it. Whichever tab is showing:

* the bar at the bottom shows the state and the newest log line (tap it for the Log tab),
  and its **Stop** button stops the mount, like Abort;
* the round button at the bottom right opens the **joystick** over the page. Put your thumb
  anywhere on the pad and drag: further is faster, and letting go stops. Closing the panel
  also stops a move.

To start automatically at boot:

```bash
sudo cp deploy/borkedsight.service /etc/systemd/system/
sudo systemctl enable --now borkedsight
journalctl -u borkedsight -f
```

## Install on a Linux PC (Ubuntu, Debian, Mint)

`deploy/linux/setup-linux.sh` installs INDI (on Ubuntu from the INDI project's PPA,
including third-party drivers such as SVBONY), the current ASTAP and its D05 star
database, and services that start indiserver and BorkedSight at boot:

```bash
git clone https://github.com/c4tachan/BorkedSight.git ~/BorkedSight
cd ~/BorkedSight
sh deploy/linux/setup-linux.sh       # SKIP_INDISERVER=1 if KStars/Ekos runs the drivers
nano config.json                     # created from deploy/linux/config.example.json
sudo nano /etc/default/borkedsight-indi   # the INDI driver for your mount (the camera's: see below)
sudo systemctl restart indiserver borkedsight
```

It needs Ubuntu 22.04, 24.04 or 26.04, Debian 12 or newer, or a derivative such as Linux
Mint. The script adds you to the `dialout` group for serial mounts; log out and back in
for that to take effect.

**Setting up with an AI agent:** [AGENTS.md](AGENTS.md) tells coding agents (Claude Code,
GitHub Copilot, Codex and others) how to set up and check a machine, and the safety rules
they must follow, such as never moving the scope without your OK. Open the repo on the
Linux machine, for example through VS Code Remote-SSH, and ask the agent to set it up.

## Standalone box (Raspberry Pi, no StellarMate)

A Raspberry Pi Zero 2 W (or any Pi) with Raspberry Pi OS Lite (64-bit) can run BorkedSight
on its own: indiserver and BorkedSight start at boot, and with no Ekos around, BorkedSight
connects and unparks the mount itself. Location and time come from a GPS and/or the
star-chart app.

The parts for a Pi Zero 2 W box are on two Amazon shopping lists (see
[Buying the parts](HARDWARE.md#buying-the-parts-for-a-standalone-box)), and
[3D-printed cases](#3d-printed-cases) fit them.

### Ready-made Raspberry Pi image

Each [release](https://github.com/c4tachan/BorkedSight/releases) has a ready-to-flash
image for 64-bit Raspberry Pis (Zero 2 W, 3, 4, 5). It's Raspberry Pi OS Lite with
everything below already installed:

* INDI 2.2 built from source, with all of INDI's own mount drivers (Meade LX200/Autostar,
  Celestron NexStar handsets, Sky-Watcher SynScan, AZ-GTi and Star Adventurer GTi, iOptron,
  Losmandy Gemini, OnStep, ZWO AM5 and more), EQMod, GPSD, and the SVBONY, ZWO ASI, QHY,
  Player One and Raspberry Pi camera drivers. Not included: other cameras' drivers (DSLRs,
  ToupTek-based cameras such as Altair and Omegon, Starlight Xpress, Atik and so on) and
  Celestron's AUX-port driver (a NexStar handset on its serial port works). Tested with
  BorkedSight: see [HARDWARE.md](HARDWARE.md)
* ASTAP with the D05 star database
* BorkedSight in `/opt/borkedsight`, running as the `_borkedsight` system user, plus the
  GPS, status screen and hotspot setup from `setup-pi.sh`
* The web page's [planetarium](#planetarium), without its offline sky photos (phones with
  internet load them online; see that section to keep a copy on the box)

1. Download the release's `.rpi-imager-manifest` file and double-click it to open it in
   [Raspberry Pi Imager](https://www.raspberrypi.com/software/) 2.x (or in Imager: App
   Options → Content Repository → Edit → Use custom file). Choose your board, then
   **BorkedSight** on the OS page; Imager downloads the image itself. In its customisation
   settings, set a username and password, turn on SSH, and add your home Wi-Fi.

   Picking the `.img.xz` with **Use custom** also writes it, but Imager then offers no
   customisation: it can't tell what kind of setup a local image takes. For a `.img.xz`
   you already have, `python3 deploy/image/make-manifest.py path/to/the.img.xz` writes a
   manifest that points at it.
2. Before ejecting the card, you can change the hotspot's name and password in
   `borkedsight-hotspot.txt` on the card's boot partition (any PC can open it).
3. Boot the Pi and open its [settings page](#settings-page-and-profiles), `http://<pi>/config`
   (`http://10.42.0.1/config` on the Pi's own hotspot), to set the mount and guide scope
   focal length and pick the camera ([Choosing the guide camera](#choosing-the-guide-camera)),
   or SSH in and edit `/opt/borkedsight/config.json`. The mount's INDI driver is in
   `/etc/default/borkedsight-indi`; after changing it, `sudo systemctl restart indiserver borkedsight`.

The image is built by GitHub Actions ([image.yml](.github/workflows/image.yml) and
[deploy/image/build-image.sh](deploy/image/build-image.sh)). To build your own, fork the
repository and run the "Raspberry Pi image" workflow.

### Setting up a Pi yourself

```bash
# from your PC, after flashing Pi OS Lite with SSH enabled
git archive --format=tar HEAD | ssh pi-user@<pi>.local "mkdir -p ~/BorkedSight && tar -x -C ~/BorkedSight"

# on the Pi
cd ~/BorkedSight
sh deploy/pi/setup-pi.sh            # packages, GPS, services, hotspot (HOTSPOT_PSK=... to set its password)
sh deploy/pi/install-thirdparty.sh  # current ASTAP, D05 star database, SVBONY camera driver
# optional, instead of Debian's 2022 INDI (well over an hour on a Zero 2 W):
# REPLACE_DEBIAN_INDI=1 sh deploy/pi/build-indi.sh
nano config.json                    # created from deploy/pi/config.example.json
sudo reboot
```

* **Drivers** for the mount and GPS are listed in `/etc/default/borkedsight-indi` (EQMod
  and GPSD by default). BorkedSight starts the camera's (see
  [Choosing the guide camera](#choosing-the-guide-camera)). A Meade Autostar can skip INDI
  (see [Meade Autostar on a serial port](#meade-autostar-on-a-serial-port)).
* **Wi-Fi:** at boot the Pi joins a known network if one is in range (home, for SSH and
  updates). Otherwise, after a minute, it starts the **BorkedSight** hotspot (default
  password `borkedsight`; change it in `borkedsight-hotspot.txt` on the SD card's boot
  partition). The Pi is then `10.42.0.1`: LX200 on port 4030, the web page on
  `http://10.42.0.1/`.
* **GPS:** a GPS module on the GPIO serial pins (`/dev/serial0`) or a USB GPS goes through
  gpsd. The mount follows the INDI GPSD driver for location and time, and chrony sets the
  system clock from it. Pis have no battery-backed clock.
* **Without a GPS,** `standalone.app_site_time` passes the location and time the app sends
  on connecting to the mount, and sets the system clock when it's more than a minute off.
  Opening the [planetarium](#planetarium) page on a phone does the same with the phone's
  clock, and its location on the https page. A phone's time is only used when the box's
  clock hasn't been synchronised (a synchronised clock is kept even if a phone disagrees),
  and not again for each page load (each new date costs an Autostar ~20 s); its location
  only when none was given yet or it moved more than about 1 km.
  `standalone.system_time` sends the Pi's clock and time zone to the mount whenever it's
  set up, as long as NTP (home Wi-Fi) or the GPS has synchronised it, and
  `standalone.site` gives the mount a fixed location. On Autostar handsets turn Daylight
  Saving off: the handset adds an hour to the UTC offset it's given.
* **ASTAP:** use the current build (`install-thirdparty.sh`). Debian's `astap-cli` 2024.05
  failed to solve SV905C colour frames that current versions solve. On a Zero 2 W a solve
  takes about 0.35-0.7 s with D05, and everything together peaks around 230 MB, of the
  about 415 MB Linux gets (the GPU keeps 64 MB; boxes set up before December 2026 gave it
  only 16, which left no room for the camera's image processor).
* **Boot settings** (`/boot/firmware/config.txt`, changed by `deploy/pi/boot-config.sh`,
  which `setup-pi.sh` runs): no desktop graphics or audio, the GPIO serial port for the GPS
  instead of a serial console or Bluetooth, I2C and SPI on for status screens, and
  Raspberry Pi camera detection on (unless a camera overlay such as Arducam's is set by
  hand). The originals are kept as `config.txt.orig` and `cmdline.txt.orig`. Reboot after a
  change.

The `standalone` settings (`connect_mount` and `unpark` are on by default, the rest off
unless set in `config.json`):

| Key | Meaning |
|---|---|
| `connect_mount` | Connect the mount at startup and again after a power cycle |
| `unpark` | Unpark it each time it's connected |
| `gps_device` | INDI GPS device the mount takes location and time from (`"GPSD"`) |
| `app_site_time` | Pass the app's location and time to the mount (and a phone's, from the planetarium page) |
| `system_time` | Send the Pi's clock and time zone to the mount when it's set up, if the clock is synchronised |
| `site` | Fixed location for the mount, `{"lat": 45.0, "lon": -93.0}` (degrees, east positive) |
| `set_clock_command` | Command that sets the system clock to a UTC epoch (see `deploy/pi/borkedsight-settime`) |

### Status screen

A small OLED screen shows what BorkedSight is doing: slewing, centering (which iteration and
step, and how far off the last solve was), solving, calibrating, focusing, centered, or failed
and why. A target picked on the [planetarium](#planetarium) shows by name while slewing,
centering and once centered (a star-chart app sends only coordinates, so those show
instead). When idle it shows where the scope points and the box's IP address. It also says
when the drivers, mount or camera are missing, or the mount is parked or unaligned.

It works with monochrome 128x32 and 128x64 screens:

* the Adafruit PiOLED (product 3527), on I2C
* the Waveshare 2.23" OLED HAT (SSD1305), on SPI as it comes
* most cheap I2C modules, which use an SSD1306 (0.91" and 0.96" screens) or an SH1106 (1.3"
  screens)

A 64-pixel-tall screen shows six lines of detail instead of two. Colour screens don't work.

With the power off, plug the PiOLED onto header pins 1-6. It covers the 3.3 V on pin 1, so a
GPS module takes its 3.3 V from pin 17 instead. The Waveshare HAT covers the whole header; it
uses SPI0 (GPIO 8, 10, 11) plus GPIO 24 and 25. Wire a 4-pin module's VCC to pin 1 (3.3 V,
not 5 V: the module's pull-up resistors connect to it, and the Pi's pins take only 3.3 V), GND
to pin 6, SDA to pin 3 and SCL to pin 5. Check the labels: some modules swap VCC and GND.
`setup-pi.sh` turns on I2C and SPI (reboot after), and no extra packages are needed.
`i2cdetect -y 1` shows an I2C screen's address. If the screen stays dark, `journalctl -u
borkedsight` says why. It goes dark when BorkedSight stops.

The `display` settings:

| Key | Meaning |
|---|---|
| `type` | `"pioled"`, `"waveshare-2.23"`, `"ssd1306"`, `"sh1106"`, `"ssd1305"`, or `null` (the default) for no screen. If a 1.3" screen shows garbage, try the other of `"ssd1306"` and `"sh1106"` |
| `height` | 32 or 64 pixels. Default: 32 for `"pioled"`, `"waveshare-2.23"` and `"ssd1305"`, 64 for the others (so set 32 for a 0.91" module) |
| `brightness` | 0-255, default 40; lower is kinder to dark-adapted eyes |
| `rotate` | `true` turns the picture upside down |
| `interface` | `"i2c"` or `"spi"`. Default: SPI for `"waveshare-2.23"`, I2C for the others |
| `bus`, `address` | I2C bus and address, default 1 and `"0x3c"` (some modules use `"0x3d"`) |
| `spi_device` | SPI device, default `"/dev/spidev0.0"` |
| `dc_gpio`, `reset_gpio` | For SPI: the BCM GPIO numbers of the data/command and reset lines. Default 24 and 25 for `"waveshare-2.23"`; another SPI screen needs at least `dc_gpio` |

### 3D-printed cases

[Cases/](Cases) has printable cases for the Pi Zero 2 W box, as `.3mf` files that open in any
slicer. Pick the one for your status screen, and whether the box holds the Innomaker
Raspberry Pi camera ("With Camera"). The parts are on two Amazon shopping lists: see
[Buying the parts](HARDWARE.md#buying-the-parts-for-a-standalone-box).

| Folder | Parts |
|---|---|
| `Cases/No Camera/PiOled Screen` | `Case.3mf`, `Lid.3mf` |
| `Cases/No Camera/Waveshare OLED Screen` | `Case.3mf`, `Lid.3mf` |
| `Cases/With Camera/PiOled Screen` | `Main Case.3mf`, `Front Cover - Small Screen.3mf` |
| `Cases/With Camera/Waveshare OLED Screen` | `Main Case.3mf`, `Front Cover.3mf` |

Each [release](https://github.com/c4tachan/BorkedSight/releases) also has them as separate
downloads, named after their folders (`case-With-Camera-PiOled-Screen-Main-Case.3mf`), and
all together in `BorkedSight-cases-<version>.zip`.

### Lost mounts and mount type

An Autostar that hasn't been aligned can report RA 0, Dec 0. **Solve here** then searches the
whole sky instead of around that position (it also does if a normal solve fails), and stores
no pointing offset. These `mount` settings go with it:

| Key | Meaning |
|---|---|
| `sync_when_lost` | Off by default. After such a solve, sync the mount to it (a rough one-point alignment) if the image scale fits the optics and the position is above the horizon, then check the mount took it. Set the mount's time and site first |
| `type` | What apps are told: `"altaz"`, `"equatorial"` or `"auto"` (from the INDI driver, else equatorial) |

### Meade Autostar on a serial port

BorkedSight can talk to a Meade Autostar (or other LX200-protocol) handset directly, without
INDI's mount driver. It does everything the INDI route does, and it can also read the
handset's screen, press its keys and slew to an altitude and azimuth. Tested on an Autostar
#497 with 43Eg firmware, through a #505 cable and a USB serial adapter.

```json
"mount": { "driver": "lx200-serial", "serial_port": "/dev/serial/by-id/usb-FTDI_..." }
```

Take the mount driver (`indi_lx200autostar`) out of `/etc/default/borkedsight-indi`, since
only one program can use the port. INDI still runs the camera.

| Key | Meaning |
|---|---|
| `driver` | `"indi"` (default) or `"lx200-serial"` |
| `serial_port` | The handset's serial port, default `/dev/ttyUSB0`. A `/dev/serial/by-id/` name survives replugging |
| `serial_baud` | Default 9600 (the Autostar's rate) |
| `poll_interval_s` | How often the position and slew state are read (3 queries), default 1.5 s. Autostars can answer with garbage when polled much faster than once or twice a second |
| `serial_gap_s` | Minimum time between commands, default 0.25 s |

A GPS can't feed the handset directly the way it feeds INDI mounts. It sets the Pi's clock
through chrony, and `standalone.system_time` passes that on. The handset has no park, so
`unpark` does nothing. Stop and the app's arrow keys work as usual.

#### Aligning the handset from the web page

An unaligned Autostar reports RA 0, Dec 0 and won't take syncs. **Align handset (Easy)** on
the web page runs the handset's own Easy alignment: it backs the handset out to its main
menu (pressing MODE until the screen stops changing, which also gets it past "Press 0 to
Align"), starts Setup > Align > Easy and waits out each slew. Switch on with the tube level
and pointing north: it answers the home-position prompt with ENTER. At each "center the
star" prompt it plate-solves and nudges the scope with timed arrow moves (`:Mn/s/e/w#`; a
goto would end the alignment) until the star is on the boresight, within
`centering.tolerance_arcsec`, then presses ENTER. Where the handset thinks it points after
its slew is taken as the star's position, so no star catalogue is needed. Each axis's speed
and direction at each rate are learned from the handset's own alt/az after every nudge
(until then, a big nudge aims for 60% of the way, so a wrong guess can't throw the scope
past the star). If the solve fails (trees, a house, cloud), also after a nudge, or solves
at an image scale more than 25% off the configured optics (a false match), it presses
Scroll Down (`:EK68#`) so the handset picks another star. Each star gets one picture,
solved only near where the handset points: no longer exposure and no whole-sky search,
which take minutes on a Pi Zero. With numpy installed, a picture showing fewer than 5
stars isn't solved at all (without numpy, ASTAP's "Only N stars found" means the same).
An empty picture may only mean that the rough start position left the scope short of the
star, under a roofline the star is above. So (alt-az, with `align_center_stars`) it climbs
and looks again, only upwards (obstructions and the ground are below), in steps that double
from about a field of view (1° if the field is unknown), up to 20° in all and not above 80°
altitude, until a picture solves. That solve says how far the handset's idea of where it
points is off. Less than half a field: the star was in the empty picture, behind something,
so another star is asked for. More: the star should be elsewhere, and it's centered from
there (if that leads back into the obstruction, the solve fails and another star is asked
for). Nothing needs setting up for the site. After a nudge that fails it
solves again to see where the scope went. A star that can't be centered (within
`align_center_iterations` solves, or the handset won't nudge, or the site is unknown) is
given to the handset only if it's within 1°; otherwise another star is asked for too. It centers on the guide scope's boresight: calibrate it first
(Sync on a star centered in the eyepiece) for the best alignment; uncalibrated, it centers
on the image center and plate solving corrects the difference later. One more solve after
the alignment starts the corrections. The handset picks the stars and slews to them on its
own, so make sure the scope can move freely.

The menu is found with two undocumented commands that the Windows program MyScope uses:
`:EQ<address>#` describes the menu item stored there (next item, first sub-item, name;
`:EQ0#` is the top) and `:ES<address>#` runs it. Addresses differ between firmware
versions, so BorkedSight looks them up each time.

| Key (in `mount`) | Meaning |
|---|---|
| `align_method` | Which Setup > Align item to run, default `"Easy"` |
| `align_solve_stars` | Solve at each alignment star (and ask for another star when that fails), default on |
| `align_center_stars` | Nudge each alignment star onto the boresight before ENTER, default on |
| `align_center_iterations` | Solves per star before taking it as it is (if within 1°; else another star), default 5 |
| `align_prompt_s` | How long the scope must be still (no slew, no ENTER) before a prompt on the screen is answered, default 3 s |
| `align_timeout_s` | Give up after this long, default 600 s |

## Settings page and profiles

**Settings** at the top of the web page (`http://<box>/config`) edits everything in
`config.json`: guide scope focal length, camera, mount connection and type (alt-az or
equatorial), solver, centering, the standalone options and so on. Read the hint
under each setting; settings that differ from the default say what the default is.

<img src="docs/screenshots/settings-desktop.png" width="600" alt="The settings page: saved profiles, guide scope and main scope">

* **Save** writes `config.json`. Settings take effect when BorkedSight restarts: **Save +
  restart** does both, and a banner offers a restart when the saved settings differ from the
  running ones. Restarting doesn't move the mount, and it's refused while a goto, centering,
  alignment, focus loop or joystick move is under way.
* Values are checked before anything is saved (numbers must be in a sensible range, ports
  1-65535). Only settings that differ from the defaults are added to the file, settings already in it
  stay, and anything the page doesn't know about is kept.
* **Profiles** are whole saved configurations, so the box can move between telescopes:
  set the form up for one, type a name and **Save form as profile**. **Activate + restart**
  makes a profile the running configuration; **Load into form** lets you look at or change
  one first. Profiles are JSON files in `<data_dir>/profiles/` (`~/.local/share/borkedsight/profiles`
  by default), so they can be copied between boxes.
* Settings that name a program to run or a place to write to (`solver.executable`,
  `solver.extra_args`, `standalone.set_clock_command`, `indi.driver_fifo`, `data_dir`) are shown greyed out and
  can only be changed in `config.json`, because anyone who can open the page could change
  them. Activating a profile keeps the ones in `config.json`.
* The service user must be able to write `config.json`. `setup-pi.sh` sees to that; on a Pi
  image from before the settings page, run `sudo chown _borkedsight /opt/borkedsight/config.json`.
  Started without `-c`, BorkedSight has no file to save to, but profiles still work.
* If BorkedSight doesn't come back after a restart (a port already in use, say), the reason
  is in `journalctl -u borkedsight`; fix `config.json` by hand.

## Web page ports and HTTPS

The web page is on the standard ports, so the address needs no port number:
`http://<box>/` (port 80) and `https://<box>/` (port 443).

* **Ports below 1024 need permission.** The `borkedsight` service has it
  (`AmbientCapabilities=CAP_NET_BIND_SERVICE` in its unit file; no other root powers). Started
  by hand, or if another web server already has port 80 or 443, the page uses **8095** (http)
  and **8443** (https) instead, and the log says why. A box set up before this release keeps
  its old service unit: run the setup script again, or add that line to
  `/etc/systemd/system/borkedsight.service` and `sudo systemctl daemon-reload`. A
  `config.json` that sets `web.port` to 8095 keeps using 8095.
* **HTTPS** is there because phones only let secure pages use the compass and tilt sensors
  (the planetarium's **Motion** button). At its first start BorkedSight makes a
  **self-signed certificate** with the `openssl` program, kept in `<data_dir>/tls/`. No
  certificate authority vouches for it, so the browser warns the first time: choose
  Advanced, then Proceed (Chrome) or Show Details, then Visit this website (Safari).
  Everything else works over plain http. Without `openssl`, HTTPS is off and the log says so.
* The certificate names the box's hostname, `localhost`, the hotspot address `10.42.0.1` and
  the address it had when the certificate was made. To make a new one (a new address,
  say), delete `<data_dir>/tls/` and restart.

| Key (in `web`) | Meaning |
|---|---|
| `port` | Plain http, default 80 (8095 if it can't be used) |
| `https_port` | HTTPS, default 443 (8443 if it can't be used); `null` for no HTTPS |
| `cert_file`, `key_file` | Your own certificate and key instead of the self-signed one (PEM files) |
| `host` | Listen address, default every interface |

## Planetarium

The box's address, `http://<box>/`, opens the planetarium: a full-screen star chart, drawn
by [Stellarium Web Engine](https://github.com/Stellarium/stellarium-web-engine). It's also
at `http://<box>/sky` (**Sky** on the other pages). The control page, with its Goto,
Calibrate, Camera and Log tabs, is at `http://<box>/control` (**◀ Control**). On a box
without the planetarium installed, the box's address opens the control page.

<img src="docs/screenshots/sky-desktop-m31.png" width="600" alt="The planetarium on a desktop browser, M31 selected">

* Drag to look around, pinch to zoom, tap a star, planet or deep-sky object to select it.
  **Search** finds objects by name (Vega, Jupiter, M31, NGC 7000), offline.
* For the selected object: **GoTo** (slew and center), **Sync** (it's centered in the main
  scope: the same as Sync in a star-chart app, so it also calibrates unless
  `lx200.sync_calibrates` is off) and **Calibrate**. Each asks first. GoTo and Center refuse when the
  Sun is less than 6° below the horizon or the target is below `mount.min_altitude_deg` (worked
  out for the chart's location, so it works even when the mount's driver has no site).
* A red cross shows where the main scope points, with a circle for each eyepiece's true
  field (from the `main_scope` settings below), and a blue box (dark orange at night) shows
  the guide camera's field (after the first solve).
* The sky is drawn as seen from **the phone's location** when the browser gives it, which
  it only does on the [HTTPS](#web-page-ports-and-https) page, after asking; otherwise from
  the mount's site (or `standalone.site`). The page says which. With
  `standalone.app_site_time` on, the box and the mount also get the phone's location and
  clock, as from a star-chart app: so a box without internet or GPS needs nothing else
  (see [Standalone box](#standalone-box-raspberry-pi-no-stellarmate)).
* **Sky photos:** zoom in on a nebula or galaxy and the real colour photo fades in (the
  Digitized Sky Survey, STScI/NASA, colored by CDS), as on Stellarium Web. The install script
  keeps a copy on the box, so they work at the scope; a phone with internet loads finer
  detail online from `planetarium.dss_url`. **🖼** turns the photos and the Milky Way off
  (each phone remembers).
* **☀ / 🌙** switches between the normal view and red **night vision** (panels and sky red
  and dimmed), remembered on each phone.
* Search finds stars by name, planets, and Messier, NGC and IC objects anywhere in the sky
  (not catalogue numbers such as HIP).
* **◀ Control** goes back to the control page, on the tab you left it on; tap the state
  line for its Log tab. **⚙** opens the settings page.
* **Scope** keeps the view on the telescope; **Stop** stops the mount.
* The round button at the bottom right opens the same **joystick** as on the control page
  (with the same top speed and N/S, E/W flips), for centering a star before Sync or
  Calibrate. While it's open the panels below keep only their buttons, the target's name and
  the state line, so it fits on a small phone such as an iPhone mini.
* **Motion** looks around by pointing the phone at the sky. It needs the
  [HTTPS](#web-page-ports-and-https) page; over http the button offers to switch.

The engine isn't part of BorkedSight: it's licensed under the GNU AGPL v3, and it's built
from C into WebAssembly. Install it, with about 5 MB of sky data (stars to magnitude 7,
deep-sky objects, planets, constellations; everything comes from the box, no internet
needed at the scope):

```bash
sh tools/install-planetarium.sh            # builds it with Docker, into ~/.local/share/borkedsight/planetarium
```

The [ready-made Raspberry Pi image](#ready-made-raspberry-pi-image) already has it, so
there's nothing to install there.

Building needs Docker and the internet, and is too much for a Pi Zero. Instead, download
`planetarium.tar.gz` from a [release](https://github.com/c4tachan/BorkedSight/releases) (or
build it on a PC), copy it to the box, and there run
`TARBALL=planetarium.tar.gz sh tools/install-planetarium.sh <data_dir>/planetarium` as the
user BorkedSight runs as. Until it's installed, the Sky page says how. The script also downloads the
sky photos from Stellarium's server (about 50 MB; `DSS_ORDER=3` for 12 MB and less detail,
`5` for 200 MB and more, `0` for none). They aren't in the tarball or the Pi image: they're the
survey's, not ours to pass on. Run it again to finish an interrupted download.

To add the sky photos to a box that has the planetarium but not the photos (such as the Pi
image), with the box on the internet:

```bash
sudo -u _borkedsight env PHOTOS_ONLY=1 sh /opt/borkedsight/tools/install-planetarium.sh \
    /var/lib/borkedsight/.local/share/borkedsight/planetarium
```

The tarball is built by GitHub Actions ([planetarium.yml](.github/workflows/planetarium.yml)):
for each Raspberry Pi image (which installs it), so for each version tag, and on demand
(Actions > Planetarium > Run workflow, which can also build another engine commit).

The main scope's settings (Settings → Main scope) set up the field circles. Each eyepiece's
true field is its apparent field × its focal length ÷ the telescope's focal length:

| Key (in `main_scope`) | Meaning |
|---|---|
| `focal_length_mm` | The telescope you look through |
| `eyepieces` | `[{"name": "25 mm", "focal_length_mm": 25, "afov_deg": 52}, ...]`: focal length and apparent field of each (the name is optional) |

| Key (in `planetarium`) | Meaning |
|---|---|
| `fov_circles_arcmin` | More circles around the scope's cross besides the eyepieces' fields, as diameters in arcminutes, e.g. a finder's: `[300]` |
| `crosshair_arcmin` | The cross's size; default as wide as the widest circle (30′ without any) |
| `guide_fov` | Outline the guide camera's field, default on (after the first solve on each side of the pier). On an alt-az mount it turns with the field rotation as the sky moves and the scope slews |
| `dss_url` | Where phones with internet load sky photos when the box has no copy, default Stellarium's. Empty: only the box's copy |
| `dir` | Where the engine and sky data are, default `<data_dir>/planetarium` |

## Connect your star-chart app

This is optional: the [planetarium](#planetarium) on the box's web page picks targets
without an app. To use an app as well, add a telescope in the app's telescope-control
settings:

* Mount type / protocol: **Meade LX200** (classic or Autostar)
* Connection: **Wi-Fi / network**, host = the INDI computer's IP, port **4030**

Examples:

* **Stellarium Mobile Plus:** Settings → Telescope control → add an LX200 telescope over
  Wi-Fi. Long-press a target → *Slew telescope to*.
* **SkySafari Plus/Pro:** Settings → Telescope → Meade LX200 Classic or Autostar, Wi-Fi,
  the IP and port above.

## Network security

Neither the web page (ports 80 and 443) nor the LX200 port (4030) needs a password, and both
listen on every network interface. Anyone who can reach them can move the telescope.
That's normal for LX200 equipment, and fine on your own Wi-Fi or the box's hotspot, but:

* **Never forward these ports to the internet** or open them on a public network.
* **Change the hotspot password** on the standalone box. It defaults to `borkedsight` on
  every box. Set your own in `borkedsight-hotspot.txt` on the SD card's boot partition, or
  run `setup-pi.sh` with `HOTSPOT_PSK=...`.
* The settings page can change the configuration (but not the programs BorkedSight runs),
  so the same goes for it.
* To limit a service to one interface, set `web.host` or `lx200.host` to that interface's
  address (`127.0.0.1` for the box itself only).
* HTTPS encrypts the page, but it adds no password: anyone who can reach the box can still
  use it.

## Calibrate the boresight

1. From your star-chart app, slew to a bright star.
2. Center it in the **main** scope (eyepiece or camera) using the app's arrow buttons, the
   web page's joystick or the hand pad.
3. Press **Sync** in the app (with the star still selected), or **Calibrate on target** on
   the web page's Calibrate tab.

Sync from the app updates the reported position immediately, then waits `mount.settle_s`,
solves a guide frame and calibrates. Set `lx200.sync_calibrates` to `false` if you want the
app's Sync to only correct the pointing offset (no solve). If the solve fails, the sync is
kept and the web page says the boresight wasn't calibrated.

This stores the guide-image pixel the main scope looks through, in
`~/.local/share/borkedsight/calibration.json`. One calibration serves both sides of the
meridian; the web page notes when a side is using the other side's.

On a German equatorial mount, flexure can still move the main scope relative to the guide
scope after a meridian flip, since gravity pulls the other way (loose guide-scope rings, the
focuser or diagonal, a shifting SCT/Mak primary mirror). If gotos on the second side miss
by a few arcminutes, calibrate there too: each pier side keeps its own calibration, and
calibrating the second side reports how far apart the two are.

A miss of tens of arcminutes after a flip is not flexure. It means the calibration's
reference was off on the sky, almost always because the app sends J2000 coordinates while
`lx200.epoch` says `"jnow"` or the other way round (about 20′ in 2026). On the calibrated
side the error cancels out; after a flip the guide camera is turned 180° on the sky and
it doubles. Fix the epoch and calibrate again.

Recalibrate only if you move or remount the guide scope, or change its camera rotation.
Changing binning is handled automatically.

## How correction works

* **offset mode (default):** the mount is never synced. BorkedSight remembers the difference
  between where the mount *thinks* it points and where the solve says it *really* points,
  separately for each pier side. It applies that difference to gotos and to the position
  reported to the app. This keeps the mount's own alignment model (e.g. EQMod's) clean.
* **sync mode:** after each solve, an INDI sync is sent to the mount. Use this if you want the
  mount's own pointing model to learn.

Each goto is: slew, then up to `max_iterations` × (settle → expose → solve → correct),
stopping when the error is below `tolerance_arcsec`. If a solve fails, it retries once with a
longer exposure. Colour frames are solved with ASTAP downsampling 2× (`-z 2`), falling back to
no downsampling, which dense Milky Way fields sometimes need. When ASTAP finds too few stars
to try ("Only 2 stars found"), the wider search radii at that downsampling are skipped: they
can't find more stars in the same picture.

Pressing an arrow button in the app stops the goto or centering in progress, so the loop
doesn't fight you. Focus mode keeps running while you nudge.

## Choosing the guide camera

On a box with its own INDI server (the Pi image, `setup-pi.sh`, `setup-linux.sh`), pick the
camera under **Settings → Guide camera → Camera** and press **Save + restart**. There's
nothing else to change:

* BorkedSight starts that camera's INDI driver and uses its camera, found without a device
  name. When you change the camera, it stops the driver it started for the old one. A
  camera driver in the INDI server's own list (an imaging camera Ekos uses through this
  server) is left running, except a second Raspberry Pi camera driver, since only one can
  open the camera.
* The choices are SVBONY, ZWO ASI, QHY, Player One, the Raspberry Pi camera
  (`indi_libcamera_ccd`, which the Pi image includes; `indi_pylibcamera` if you've installed it)
  and the CCD simulator. The driver must be installed: `ls /usr/bin/indi_*` lists them.
* While the driver finds no camera, BorkedSight restarts it now and then (after a minute,
  then less often, up to every 5 minutes), because USB camera drivers only look for cameras
  when they start.
  A camera plugged in later is found that way.
* **Camera device** is only needed to pick one of several cameras of the same kind. Choosing
  another camera clears it (but not choosing **Started by the INDI server**, where it may be
  what picks the guide camera).
* The pixel size comes from the camera (the image's FITS header), so leave
  `optics.pixel_size_um` empty unless the camera doesn't give one.

The driver is started through indiserver's control FIFO, `/run/borkedsight-indi/fifo`
(`indiserver -f`), which `indiserver.service` creates. Boxes set up before December 2026
don't have it: run the setup script again, which also keeps your `/etc/default/borkedsight-indi`.
A camera driver listed there (like `indi_svbony_ccd` on older boxes) can stay: BorkedSight
uses it if it's the camera chosen and otherwise ignores it. Take it out of the list to save
the memory it uses when another camera is chosen.

**Started by the INDI server** (what a config without `camera.driver` means; the Pi image and
setup scripts choose SVBONY instead) is the choice for an INDI server BorkedSight didn't start,
such as Ekos's: the camera's driver must already be running,
and BorkedSight takes the only camera, or the one matching **Camera device**. On its own INDI
server, BorkedSight stops the driver it started for the camera chosen before. The control
page's status line says when the chosen camera's driver isn't running or isn't installed.

## Camera robustness

Every exposure has a timeout. A hung exposure is aborted and retried. If it hangs again, the
camera's INDI connection is disconnected and reconnected (which resets drivers like the
SVBony SDK) before a final try. If indiserver restarts a crashed driver, BorkedSight notices
immediately, reconnects it and re-applies its settings. Stop Ekos/PHD2 guiding before a goto:
they use the same camera.

Gain and similar settings use the driver's property names. List them with
`indi_getprop "<camera name>.*"`, then add them to `camera.numbers`, e.g.
`{"CCD_CONTROLS": {"Gain": 40}}`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| After centering, the app's reticle is consistently ~0.3° off the target, mostly in RA | The app is sending J2000: set `lx200.epoch` to `"j2000"` (then calibrate again) |
| Centered on one side of the meridian, but tens of arcminutes off after a flip | Same cause: the app's epoch doesn't match `lx200.epoch`. Compare a synced star's coordinates in the log ("Manual sync to ...") with its catalogue J2000 position |
| "several cameras found" | Pick the camera on the Settings page, or set `camera.device` to part of the guide camera's INDI name. Before December 2026 `camera.device` defaulted to `SV905`, so a config without it now takes the only camera instead |
| Handset alignment asks for star after star: "the image scale is N% off the configured optics" | Every solve disagrees with `optics.focal_length_mm` (or `optics.pixel_size_um`, if set): fix them. One star saying so is a false match, and is skipped on purpose |
| Status line: "camera: ? (…: not installed on this box)" | That camera's INDI driver isn't installed (`ls /usr/bin/indi_*`). The Pi image has them all; `deploy/pi/install-thirdparty.sh` adds SVBONY's, `deploy/pi/build-indi.sh` the rest |
| Status line: "camera: ? (…: BorkedSight can't start drivers on this INDI server)" | The INDI server has no control FIFO: it's Ekos's, or it was set up before December 2026 (run the setup script again). Or add the driver to `/etc/default/borkedsight-indi` |
| Status line: "camera: ? (…: no camera found yet)" | The driver is running but sees no camera: check the cable (USB cameras: plug in and wait up to 5 minutes, or `sudo systemctl restart indiserver borkedsight`) |
| Raspberry Pi camera: `rpicam-hello --list-cameras` says "No cameras available" | Power off and check the ribbon cable: contacts facing the board at both ends, latches closed. Then check `camera_auto_detect=1` in `/boot/firmware/config.txt` (`setup-pi.sh` sets it; other makers' cameras need their own `dtoverlay=` line instead) and reboot |
| Raspberry Pi camera found, but pictures fail ("rpicam-apps currently only supports the Raspberry Pi platforms") | The Pi runs the cut-down GPU firmware, which has no camera image processor. Boxes set up before December 2026, including the v0.1.0-alpha.1 image, have `gpu_mem=16` in `/boot/firmware/config.txt`: put a `#` in front of it and reboot. (A current `setup-pi.sh` does this) |
| Solves slow or fail | Set `optics.focal_length_mm`; try a longer `camera.exposure_s`; check the ASTAP database |
| Centering stops at about the same error each time | Raise `tolerance_arcsec` slightly, or check backlash / balance |
| Goto or Center refused "below horizon limit" | Adjust `mount.min_altitude_deg` (uses the site location from the mount driver) |
| Goto refused "Mount not connected" | Check the mount is powered and plugged in; the log's "Standalone: mount not ready" line says why connecting failed. With `standalone.connect_mount` off, connect it in Ekos |
| Web page loads on the PC but not the phone (even the router's page fails) | Give the phone's browser local-network access: iPhone Settings → *browser* → **Local Network**; Android: the browser's Nearby devices / local network permission. Also check for a VPN or private DNS |
| Phone can't join the BorkedSight hotspot: "check password" or "incorrect password", though it's right | Boxes set up before December 2026, including the v0.1.0-alpha.1 image, offer protected management frames, which the Pi's Wi-Fi chip can't handle in hotspot mode. Run `setup-pi.sh` again, or `sudo nmcli connection modify BorkedSight-Hotspot 802-11-wireless-security.pmf disable`, then reboot. On the phone, forget the network before trying again |
| Settings page: "can't be written by the user BorkedSight runs as" | `sudo chown <service user> config.json` (`_borkedsight` on the Pi image) |
| The web page isn't at `http://<box>/` | Port 80 couldn't be used: the log ("the web page uses port 8095 instead") says why, and the page is at `http://<box>:8095/` |
| Planetarium: "isn't installed on this box" | Run `tools/install-planetarium.sh` (see [Planetarium](#planetarium)). The v0.1.0-alpha.1 Pi image doesn't have it built in |
| `stellarmate.local` doesn't resolve on the phone | Phones often don't support `.local` names; use the IP address (`stellarmate.lan` also works if the phone uses the router's DNS) |

## Development

```bash
python -m unittest discover -s tests -t .
```

The tests cover coordinate and plate-solution math, the LX200 protocol, the INDI stream
parser, an end-to-end calibration and centering simulation, and the INDI client against a
fake indiserver over TCP (stale-status races, stuck-exposure and driver-crash recovery,
disconnected devices), and the settings page's config file and profile handling. GitHub
Actions runs them on every push.

Run the tests on Linux (WSL works). Some serial-mount tests depend on 10 ms timing, which
fails on Windows with Python older than 3.13 because its clock only advances in 15.6 ms
steps there.

## License

[MIT](LICENSE).
