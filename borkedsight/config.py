"""Configuration: built-in defaults deep-merged with an optional JSON file."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

DEFAULTS: dict = {
    "indi": {"host": "localhost", "port": 7624},
    "mount": {
        "device": "EQMod Mount",
        # "offset": never sync EQMod; correct gotos and reported position ourselves.
        # "sync":   send INDI syncs after each solve (adds points to EQMod's model).
        "correction_mode": "offset",
        "slew_timeout_s": 300,
        "settle_s": 2.0,
        "min_altitude_deg": 5,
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
