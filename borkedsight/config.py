"""Configuration: built-in defaults deep-merged with an optional JSON file."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

DEFAULTS: dict = {
    "indi": {"host": "localhost", "port": 7624},
    "mount": {
        # "indi": any INDI telescope driver (EQMod...). "lx200-serial": talk to a Meade
        # Autostar/LX200 handset directly on serial_port (take its driver out of indiserver).
        "driver": "indi",
        "device": "EQMod Mount",    # INDI device name (driver "indi")
        "serial_port": "/dev/ttyUSB0",
        "serial_baud": 9600,
        "poll_interval_s": 1.5,     # serial: position polls (Autostars garble fast polling)
        "serial_gap_s": 0.25,       # serial: minimum time between commands
        # "offset": never sync EQMod; correct gotos and reported position ourselves.
        # "sync":   send INDI syncs after each solve (adds points to EQMod's model).
        "correction_mode": "offset",
        "slew_timeout_s": 300,
        "settle_s": 2.0,
        "min_altitude_deg": 5,
        # What star-chart apps are told: "altaz", "equatorial", or "auto" (the INDI driver's
        # Alignment setting, which LX200/Autostar drivers have; equatorial if there's none).
        "type": "auto",
        # When the mount is lost (it reports exactly 0,0, or only a whole-sky search solved),
        # "Solve here" syncs the mount to the solved position: a rough one-point alignment.
        # The mount still needs the right time and site. Otherwise the mount isn't synced.
        "sync_when_lost": False,
        # "Align handset" on the web page (serial handsets only): runs the handset's own
        # Setup > Align > align_method. At each star it plate-solves (align_solve_stars) and, with
        # align_center_stars, nudges the star onto the boresight (centering.tolerance_arcsec, at
        # most align_center_iterations solves) before pressing ENTER; if a solve fails it asks
        # the handset for another star. Without solving, it presses ENTER where the handset stops.
        "align_method": "Easy",
        "align_solve_stars": True,
        "align_center_stars": True,
        "align_center_iterations": 5,
        "align_prompt_s": 3.0,      # no slew or ENTER for this long before a prompt on the screen is answered
        "align_timeout_s": 600,
    },
    "camera": {
        "device": "SV905",          # substring of the INDI device name
        "exposure_s": 2.0,
        "binning": 1,
        "timeout_margin_s": 20,
        "retries": 2,
        "numbers": {},              # e.g. {"CCD_CONTROLS": {"Gain": 40}}
        "switches": {},
    },
    "optics": {
        "focal_length_mm": None,    # guide scope focal length - needed for reliable solving
        "pixel_size_um": None,      # normally read from the FITS header (3.75 for SV905C)
    },
    "solver": {
        "type": "astap",            # or "astrometry"
        "executable": None,         # auto-detect astap_cli / astap
        "database_dir": None,
        "index_dir": None,          # astrometry.net only
        "search_radius_deg": [8, 30],
        "downsample": 0,            # ASTAP -z; 0 = auto (2 for raw colour frames)
        "timeout_s": 60,
        "extra_args": [],
    },
    "centering": {
        "auto_center": True,
        "tolerance_arcsec": 45,
        "max_iterations": 5,
        "retry_exposure_factor": 2.5,
    },
    "focus": {
        "exposure_s": 1.0,          # default for the web page's focus loop
        "max_minutes": 15,          # the loop stops itself so it can't hog the camera forever
    },
    "lx200": {
        "host": "0.0.0.0", "port": 4030, "epoch": "jnow",
        # The app's Sync also calibrates the boresight (a guide-camera solve, a few seconds).
        # Off: Sync only corrects the pointing offset, instantly.
        "sync_calibrates": True,
    },
    "web": {"host": "0.0.0.0", "port": 8095},
    # Setting the mount up. Ekos does some of this when its profile starts, but nothing
    # guarantees the mount gets connected, and a standalone box has no Ekos at all.
    "standalone": {
        "connect_mount": True,      # connect the mount at startup (and again after a power cycle)
        "unpark": True,             # unpark it each time it's connected
        # The rest is for a box running BorkedSight on its own, with no Ekos.
        "gps_device": None,         # INDI GPS device the mount takes location and time from, e.g. "GPSD"
        "app_site_time": False,     # pass the star-chart app's location and time to the mount
        # Send this box's clock and time zone to the mount whenever it's set up, if the clock
        # is synchronised (NTP or GPS); a stale clock after a boot without either is never sent.
        "system_time": False,
        "site": None,               # fixed site for the mount, {"lat": 45.0, "lon": -93.0} (east +)
        # Command that sets the system clock to a UTC epoch (seconds, appended as the last
        # argument), run when the app's time is more than a minute off. A box without an RTC
        # or internet boots with a stale clock, and the mount driver and altitude limits use it.
        "set_clock_command": None,  # e.g. ["sudo", "-n", "/usr/local/sbin/borkedsight-settime"]
    },
    # Small status screen on the box itself (see display.py).
    "display": {
        "type": None,               # "pioled", "ssd1306", "sh1106", "ssd1305" or "waveshare-2.23"
        "height": None,             # 32 or 64 pixels; None: what the type usually is
        "interface": None,          # "i2c" or "spi"; None: what the type usually uses
        "bus": 1, "address": "0x3c",            # I2C
        "spi_device": "/dev/spidev0.0",         # SPI, with these BCM GPIO numbers
        "dc_gpio": None, "reset_gpio": None,    # None: the type's (Waveshare: 24 and 25)
        "brightness": 40,           # 0-255; low values are kinder to dark-adapted eyes
        "rotate": False,            # turn the picture 180 degrees
    },
    "data_dir": "~/.local/share/borkedsight",
}


def _merge(base: dict, override: dict) -> dict:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        with open(path, encoding="utf-8") as f:
            _merge(cfg, json.load(f))
    cfg["data_dir"] = str(Path(os.path.expanduser(cfg["data_dir"])))
    return cfg
