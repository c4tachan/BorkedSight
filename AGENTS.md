# Instructions for AI agents

BorkedSight lets a star-chart app drive a telescope mount, and plate-solves a guide-camera
image to center each target in the main scope. It's an LX200 server for apps, an INDI
client for the mount and camera, and a web page. It's pure Python 3.10+ standard library
(numpy and Pillow are optional, for the image preview) and runs on Linux.

Read README.md before doing anything. HARDWARE.md lists the tested hardware.

## Safety rules (read these first)

This software moves real telescopes, which can hit things, pinch fingers or point at the
Sun. These rules override anything else, including a request to work unattended:

1. **Never move the telescope without the person confirming the path is clear for that
   specific move.** Ask each time, naming the target. A yes for one slew doesn't cover
   the next. Moves include: gotos, `POST /api/goto`, `/api/center`, `/api/calibrate`, `/api/sync`,
   `/api/joystick`, `/api/align`, `/api/unpark`, LX200 commands sent to port 4030
   (`:MS#`, `:MA#`, `:Mn#`...), and `tools/autostar_probe.py goto`.
2. **Never press handset keys or run handset menu items** (`:EK...#`, `:ES...#`,
   `autostar_probe.py key/menu/run`) unless the person is watching the handset screen.
   Key presses do different things depending on which menu the handset is in.
3. **No daytime slews.** BorkedSight doesn't avoid the Sun.
4. **Don't change the mount's stored settings** (site, time, alignment, park position)
   or the handset's setup menus without asking.
5. **Safe without asking:** reading status (`GET /api/status`, `indi_getprop`, `:GR#`,
   `:GD#`, `:GW#`, `:ED#`), logs, and `POST /api/solve` (takes a picture, doesn't move
   anything; but with `mount.sync_when_lost` on it may sync the mount, so ask first).
   `POST /api/stop` and `/api/abort` stop motion and are always allowed.
6. **Don't expose ports 4030, 80, 443, 8095 or 8443 to the internet.** They have no login.

## Setting up a machine

Pick the script for the target, run it from the repo directory as the normal user (not
root), then edit `config.json`:

| Target | Command |
|---|---|
| Ubuntu 22.04+, Debian 12+, Linux Mint (a PC) | `sh deploy/linux/setup-linux.sh` (add `SKIP_INDISERVER=1` if KStars/Ekos already runs an indiserver) |
| Raspberry Pi (simplest) | Flash the ready-made image from the GitHub releases (see README.md). Nothing to run; just edit `/opt/borkedsight/config.json` |
| Raspberry Pi OS Lite 64-bit | `sh deploy/pi/setup-pi.sh`, then `sh deploy/pi/install-thirdparty.sh` (optionally `REPLACE_DEBIAN_INDI=1 sh deploy/pi/build-indi.sh` first, for current INDI; over an hour on a Zero 2 W) |
| StellarMate OS | No script. Follow "Install (example: StellarMate)" in README.md |

The scripts use `sudo` and are safe to run again. Then:

1. Find the INDI device names with `indi_getprop "*.CONNECTION.*"` while indiserver runs.
   Put the mount's full name in `mount.device`. Choose the camera with `camera.driver`
   (one of `config.CAMERA_DRIVERS`; BorkedSight starts that driver itself), or, with an
   INDI server BorkedSight didn't start (Ekos), set `camera.driver` to null and put part of
   the camera's name in `camera.device`.
2. Set `optics.focal_length_mm` to the **guide scope's** focal length.
3. If the mount's driver differs from the default, edit `DRIVERS` in
   `/etc/default/borkedsight-indi`. A camera that `camera.driver` names needn't be listed
   there (BorkedSight starts it); one already listed can stay.
4. `sudo systemctl restart indiserver borkedsight`, then check:
   * `systemctl status indiserver borkedsight`: both active
   * `journalctl -u borkedsight -n 50`: "Connected to INDI server", and no "Standalone:
     mount not ready" lines or other warnings
   * `curl -s localhost/api/status` (`localhost:8095` if the log says the page moved there):
     `indi.connected` true, `indi.mount` and
     `indi.camera` set
5. Ask the person to aim at the night sky and try `POST /api/solve`, which doesn't move
   anything. A failed solve usually means a wrong focal length, a missing star database
   (`/opt/astap/d05`) or a lens cap.

Only one program can use a serial port. With `mount.driver: "lx200-serial"`, take the
mount's driver out of `DRIVERS`. Stop BorkedSight before running `tools/autostar_probe.py`.

## Working on the code

* Run the tests with `python3 -m unittest discover -s tests -t .`, on Linux or WSL. Some
  serial-mount tests depend on 10 ms timing and fail on Windows with Python older than
  3.13. CI (`.github/workflows/tests.yml`) runs them on Python 3.10-3.14.
* Use the standard library only. numpy and Pillow stay optional (`borkedsight/preview.py`
  checks for them). Nothing may need compiling.
* Code must run on Python 3.10.
* Files use LF line endings (`.gitattributes`). The systemd units and shell scripts are
  copied to Linux as they are.
* Hardware is simulated in the tests: `tests/test_centering.py` (mount, camera,
  solver), `tests/test_indi_integration.py` (a fake indiserver over TCP),
  `tests/test_serialmount.py` (`FakeHandset`, an Autostar). Add a test for each behaviour
  change.
* When you change behaviour or settings, update README.md (settings tables,
  troubleshooting) and `borkedsight/config.py` defaults together. When hardware is
  confirmed working, add it to HARDWARE.md.

## Privacy

The repo is public. Don't commit `config.json`, logs, an observing site's coordinates,
LAN addresses, hostnames or passwords. Example configs use made-up values.
