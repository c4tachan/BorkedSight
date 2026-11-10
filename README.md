# StellarMatium

Pick a target in **Stellarium Mobile Plus** on your phone; the telescope slews there, takes a
frame with the **guide camera**, plate-solves it, and corrects until the **main scope** is
centered. A one-time calibration learns where the main scope points inside the guide-camera
image, so the guide scope never needs careful mechanical alignment.

It runs on the StellarMate computer next to the existing INDI server and is just another
INDI client. Ekos and the StellarMate app can stay installed and can still be used.

```
Stellarium Mobile Plus ──LX200 / WiFi :4030──▶ StellarMatium ──INDI :7624──▶ indiserver
                                                │                              ├─ EQMod Mount
Browser (phone) ──────────http :8095──────────▶ │ control page                  └─ SVBONY SV905C
                                                └─ ASTAP plate solver
```

The core is pure Python 3.10+ standard library — nothing to compile.

## Install on the StellarMate

```bash
# from your PC (StellarMate Pro's SSH listens on port 5624; older units use 22)
git archive --format=tar HEAD | ssh -p 5624 stellarmate@stellarmate.local \
    "mkdir -p ~/StellarMatium && tar -x -C ~/StellarMatium"

# on the StellarMate
cd ~/StellarMatium
cp config.example.json config.json
nano config.json                     # set optics.focal_length_mm to your guide scope
```

Optional image preview on the web page needs numpy and Pillow: `python-numpy python-pillow`
on Arch-based StellarMate OS, or `python3-numpy python3-pil` on Debian-based images.

### Plate solver

StellarMatium uses ASTAP's command-line solver. StellarMate ships the program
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
isn't set, StellarMatium falls back to the scale learned from the last successful solve,
but the first solve may fail.

Alternatively set `"solver": {"type": "astrometry", "index_dir": "/opt/astrometry"}`
to use astrometry.net with the index files StellarMate already has. That requires the
`solve-field` program, which StellarMate OS doesn't include.

### Run it

1. Start your StellarMate equipment profile as usual (EQMod + SVBony drivers running).
2. `python3 -m stellarmatium -c config.json` (add `-v` to see every LX200/INDI message).
3. Open `http://<stellarmate-ip>:8095/` on the phone. On the StellarMate hotspot that's usually `10.250.250.1`.

To start automatically at boot:

```bash
sudo cp deploy/stellarmatium.service /etc/systemd/system/
sudo systemctl enable --now stellarmatium
journalctl -u stellarmatium -f
```

## Stellarium Mobile Plus setup

Settings → Telescope control → add a telescope:

* Protocol/model: **LX200** (Meade)
* Connection: **WiFi / Network**, host = StellarMate's IP, port **4030**

Long-press a target → *Slew telescope to*. Stellarium's reticle shows where the **main
scope** actually points, according to the last solve.

## Calibrate once

1. From Stellarium, slew to a bright star.
2. Center it in the **main** scope (eyepiece or camera) using the arrow buttons in Stellarium or the hand pad.
3. Press **Calibrate on target** on the web page.

This stores the guide-image pixel the main scope looks through, in
`~/.local/share/stellarmatium/calibration.json`. Recalibrate only if you move or remount the
guide scope, or change its camera rotation. Changing binning is handled automatically.

## How correction works

* **offset mode (default):** EQMod is never synced. StellarMatium remembers the difference
  between where the mount *thinks* it points and where the solve says it *really* points,
  separately for each pier side. It applies that difference to gotos and to the position
  reported to Stellarium. This keeps EQMod's alignment model clean.
* **sync mode:** after each solve, an INDI sync is sent to EQMod. Use this if you want EQMod's
  own pointing model to learn. Set EQMod's sync behaviour in its INDI panel as you prefer.

Each goto is: slew, then up to `max_iterations` × (settle → expose → solve → correct),
stopping when the error is below `tolerance_arcsec`. If a solve fails, it retries once with a
longer exposure.

## Camera robustness (SV905C)

Every exposure has a timeout. A hung exposure is aborted and retried. If it hangs again, the
camera's INDI connection is disconnected and reconnected (which resets the SVBony SDK) before
a final try. Stop Ekos/PHD2 guiding before a goto: they use the same camera.

Gain and similar settings use the driver's property names. List them with
`indi_getprop "SVBONY SV905C.*"`, then add them to `camera.numbers`, e.g.
`{"CCD_CONTROLS": {"Gain": 40}}`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| After centering, Stellarium's reticle is consistently ~0.3° off the target, mostly in RA | Stellarium is sending J2000: set `lx200.epoch` to `"j2000"` |
| "several cameras found" | Set `camera.device` to part of the guide camera's INDI name |
| Solves slow or fail | Set `optics.focal_length_mm`; try a longer `camera.exposure_s`; check the ASTAP database |
| Centering stops at about the same error each time | Raise `tolerance_arcsec` slightly, or check backlash / balance |
| Goto refused "below horizon limit" | Adjust `mount.min_altitude_deg` (uses the site location from EQMod) |

## Development

```bash
python -m unittest discover -s tests -t .
```

The tests cover coordinate and plate-solution math, the LX200 protocol, the INDI stream
parser, an end-to-end calibration and centering simulation, and the INDI client against a
fake indiserver over TCP (stale-status races, stuck-exposure recovery).
