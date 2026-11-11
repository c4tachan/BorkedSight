# BorkedSight

*Bringing easy plate solving to visual observations.*

Pick a target in your star-chart app; the mount slews there, the **guide camera** takes a
frame, it's plate-solved, and the mount corrects until the target is centered in the **main
scope**. That works even with only an eyepiece in the main scope.

The guide scope doesn't need to be aligned with the main scope (your finder's sight can be
thoroughly borked). A one-time calibration learns where the main scope points within the
guide-camera image.

* **Any LX200 star-chart app.** BorkedSight looks like an ordinary Meade LX200 mount over
  Wi-Fi, so Stellarium Mobile Plus, SkySafari Plus/Pro and similar apps can drive it. Their
  reticle shows where the main scope *actually* points, according to the last solve.
* **Plain INDI.** It's an ordinary INDI client: StellarMate, Astroberry, or any computer
  running `indiserver`. Ekos and other clients can stay connected alongside it.
* **Pure Python 3.10+ standard library.** Nothing to compile. Plate solving uses ASTAP
  (or astrometry.net).

```
Star-chart app ─────LX200 / Wi-Fi :4030────▶ BorkedSight ──INDI :7624──▶ indiserver
                                              │                            ├─ mount (e.g. EQMod)
Browser (phone) ───────http :8095───────────▶ │ control page               └─ guide camera
                                              └─ ASTAP plate solver
```

## Requirements

BorkedSight drives an INDI setup that something else has started. Today that's typically
your StellarMate/Ekos equipment profile:

* `indiserver` running with the mount and guide-camera drivers
* the mount connected and unparked, with site location and time set (Ekos does this when it
  connects)
* ASTAP with a star database (see below)

BorkedSight connects the guide camera itself and reconnects it if the driver hangs or
crashes.

## Install (example: StellarMate)

```bash
# from your PC (StellarMate Pro's SSH listens on port 5624; older units use 22)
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

On Debian-based systems use `sudo apt install python3-numpy python3-pil`.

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
3. Open `http://<stellarmate-ip>:8095/` on the phone. On the StellarMate hotspot that's
   usually `10.250.250.1`.

To start automatically at boot:

```bash
sudo cp deploy/borkedsight.service /etc/systemd/system/
sudo systemctl enable --now borkedsight
journalctl -u borkedsight -f
```

## Connect your star-chart app

Add a telescope in the app's telescope-control settings:

* Mount type / protocol: **Meade LX200** (classic or Autostar)
* Connection: **Wi-Fi / network**, host = the INDI computer's IP, port **4030**

Examples:

* **Stellarium Mobile Plus:** Settings → Telescope control → add an LX200 telescope over
  Wi-Fi. Long-press a target → *Slew telescope to*.
* **SkySafari Plus/Pro:** Settings → Telescope → Meade LX200 Classic or Autostar, Wi-Fi,
  the IP and port above.

## Calibrate once per side of the meridian

1. From your star-chart app, slew to a bright star.
2. Center it in the **main** scope (eyepiece or camera) using the app's arrow buttons or the
   hand pad.
3. Press **Sync** in the app (with the star still selected), or **Calibrate on target** on
   the web page.

Sync from the app updates the reported position immediately, then waits `mount.settle_s`,
solves a guide frame and calibrates. Set `lx200.sync_calibrates` to `false` if you want the
app's Sync to only correct the pointing offset (no solve). If the solve fails, the sync is
kept and the web page says the boresight wasn't calibrated.

This stores the guide-image pixel the main scope looks through, in
`~/.local/share/borkedsight/calibration.json`. Do it once with the scope pointing east and
once pointing west: after a meridian flip gravity pulls the other way, and flexure in the
guide-scope rings, the focuser or diagonal, or a shifting primary mirror (SCTs, Maks) moves
the main scope relative to the guide scope, often by a few arcminutes. Each pier side keeps
its own calibration. Until a side has been calibrated it borrows the other side's, and the
web page says so. Calibrating the second side reports how far apart the two are.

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
no downsampling, which dense Milky Way fields sometimes need.

Pressing an arrow button in the app stops the goto or centering in progress, so the loop
doesn't fight you. Focus mode keeps running while you nudge.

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
| After centering, the app's reticle is consistently ~0.3° off the target, mostly in RA | The app is sending J2000: set `lx200.epoch` to `"j2000"` |
| "several cameras found" | Set `camera.device` to part of the guide camera's INDI name |
| Solves slow or fail | Set `optics.focal_length_mm`; try a longer `camera.exposure_s`; check the ASTAP database |
| Centering stops at about the same error each time | Raise `tolerance_arcsec` slightly, or check backlash / balance |
| Goto refused "below horizon limit" | Adjust `mount.min_altitude_deg` (uses the site location from the mount driver) |
| Goto refused "Mount not connected" | Connect the mount in your equipment profile / Ekos first |
| Web page loads on the PC but not the phone (even the router's page fails) | Give the phone's browser local-network access: iPhone Settings → *browser* → **Local Network**; Android: the browser's Nearby devices / local network permission. Also check for a VPN or private DNS |
| `stellarmate.local` doesn't resolve on the phone | Phones often don't support `.local` names; use the IP address (`stellarmate.lan` also works if the phone uses the router's DNS) |

## Development

```bash
python -m unittest discover -s tests -t .
```

The tests cover coordinate and plate-solution math, the LX200 protocol, the INDI stream
parser, an end-to-end calibration and centering simulation, and the INDI client against a
fake indiserver over TCP (stale-status races, stuck-exposure and driver-crash recovery,
disconnected devices).
