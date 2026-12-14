"""Configuration: built-in defaults deep-merged with an optional JSON file."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

# What camera.driver may be: an INDI driver's program name, nothing that could add an option
# or another command to indiserver's FIFO (drivers.py). The Settings page only offers
# CAMERA_DRIVERS; others come from a hand-edited config file.
DRIVER_NAME = re.compile(r"indi_[A-Za-z0-9_.-]+")

# The guide cameras BorkedSight can start the INDI driver of (drivers.py), for the Settings
# page's Camera choice: driver -> what the page shows.
CAMERA_DRIVERS: dict[str, str] = {
    "indi_svbony_ccd": "SVBONY",
    "indi_asi_ccd": "ZWO ASI",
    "indi_qhy_ccd": "QHY",
    "indi_playerone_ccd": "Player One",
    "indi_libcamera_ccd": "Raspberry Pi camera",
    "indi_pylibcamera": "Raspberry Pi camera (indi_pylibcamera)",
    "indi_simulator_ccd": "Simulator (no camera)",
}

DEFAULTS: dict = {
    "indi": {
        "host": "localhost", "port": 7624,
        # indiserver's control FIFO (indiserver -f, made by indiserver.service), through which
        # BorkedSight starts the camera's driver. Missing: the drivers are someone else's job.
        "driver_fifo": "/run/borkedsight-indi/fifo",
    },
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
        # most align_center_iterations solves) before pressing ENTER; if a solve fails (also
        # after a nudge) or the star is still over 1 deg off, it asks the handset for another
        # star. Without solving, it presses ENTER where the handset stops.
        "align_method": "Easy",
        "align_solve_stars": True,
        "align_center_stars": True,
        "align_center_iterations": 5,
        "align_prompt_s": 3.0,      # no slew or ENTER for this long before a prompt on the screen is answered
        "align_timeout_s": 600,
    },
    # The main (visual) scope, for the planetarium's cross and field circles. Each eyepiece's
    # true field is its apparent field x its focal length / the scope's focal length.
    "main_scope": {
        "focal_length_mm": None,
        "eyepieces": [],            # e.g. [{"name": "25 mm Plossl", "focal_length_mm": 25, "afov_deg": 52}]
    },
    "camera": {
        # The camera's INDI driver (one of CAMERA_DRIVERS), which BorkedSight starts on its
        # own INDI server; the camera is that driver's. None: the INDI server's driver list
        # (or Ekos) starts it, and the camera is found by device name alone.
        "driver": None,
        "device": None,             # part of the INDI device name; None: the only camera
                                    # (of the driver, if one is set)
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
    # The web page, on the standard ports so a browser needs no port number. Ports below 1024
    # need the service's permission (CAP_NET_BIND_SERVICE in borkedsight.service); without
    # it, or if another web server has them, the page uses 8095 and 8443 instead.
    "web": {
        "host": "0.0.0.0",
        "port": 80,
        "https_port": 443,          # None: no HTTPS. Phones need it for the planetarium's Motion button
        "cert_file": None,          # None: a self-signed certificate made in <data_dir>/tls
        "key_file": None,
    },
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
    # The planetarium page (/sky): Stellarium Web Engine, installed separately (see README).
    "planetarium": {
        "dir": None,                # the engine and its sky data; None: <data_dir>/planetarium
        "fov_circles_arcmin": [],   # more circles around the cross (diameters), besides the eyepieces'
        "crosshair_arcmin": None,   # the cross's size; None: the widest circle, or 30' without any
        "guide_fov": True,          # outline the guide camera's field (known after a solve)
        # Colour sky photos (the Digitized Sky Survey, as Stellarium Web shows them), from a copy
        # on the box if tools/install-planetarium.sh made one, else from here when the phone
        # has internet. None: only the copy on the box.
        "dss_url": "https://data.stellarium.org/surveys/dss",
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


# ------------------------------------------------------------------ settings page schema
# Every setting in DEFAULTS, for the web page's settings form (tests check none is missing).
# kind: "str", "int", "float", "bool", "choice" (one of `choices`), or "json" (a list or
# object, typed as JSON). null: the setting may be empty (None).
# locked: shown but not editable on the web page, because it names a program to run or a
# directory to write to. Anyone on the network can open the page, so only the file sets them.

def _field(path, kind, label, hint="", *, choices=None, labels=None, null=False, locked=False,
           file_values=False) -> dict:
    f = {"path": path, "kind": kind, "label": label, "hint": hint, "null": null, "locked": locked}
    if file_values:                 # a choice the config file may set outside `choices`: the
        f["file_values"] = True     # page shows it and saves it unchanged, but can't pick one
    if choices is not None:
        f["choices"] = choices
    if labels is not None:          # what the page shows for each choice
        f["labels"] = labels
    return f


SECTIONS: list[tuple[str, str]] = [
    ("optics", "Guide scope"),
    ("main_scope", "Main scope"),
    ("camera", "Guide camera"),
    ("mount", "Mount"),
    ("solver", "Plate solver"),
    ("centering", "Centering"),
    ("focus", "Focus loop"),
    ("standalone", "Standalone box"),
    ("lx200", "Star-chart app (LX200)"),
    ("web", "Web page"),
    ("indi", "INDI server"),
    ("display", "Status screen"),
    ("planetarium", "Planetarium"),
    ("", "Other"),
]

FIELDS: list[dict] = [
    _field("optics.focal_length_mm", "float", "Guide scope focal length (mm)",
           "The guide scope's, not the main scope's. Needed for reliable solving.", null=True),
    _field("optics.pixel_size_um", "float", "Pixel size (µm)",
           "Normally read from the camera's FITS header; set it if the header has none.", null=True),

    _field("main_scope.focal_length_mm", "float", "Main scope focal length (mm)",
           "The telescope you look through. With the eyepieces below, the planetarium draws "
           "each eyepiece's field around the scope's cross.", null=True),
    _field("main_scope.eyepieces", "json", "Eyepieces",
           'Each with its focal length and apparent field: [{"name": "25 mm", "focal_length_mm": 25, '
           '"afov_deg": 52}, {"name": "10 mm", "focal_length_mm": 10, "afov_deg": 68}]'),

    _field("camera.driver", "choice", "Camera",
           "BorkedSight starts this camera's INDI driver on the box's own INDI server, and stops "
           "the one it started for the camera chosen before. \"Started by the INDI server\": its driver list "
           "(/etc/default/borkedsight-indi) or Ekos starts it.",
           choices=[None, *CAMERA_DRIVERS], labels=["Started by the INDI server", *CAMERA_DRIVERS.values()],
           file_values=True),
    _field("camera.device", "str", "Camera device",
           "Part of the camera's INDI device name, to pick one of several. Empty: the only camera "
           "(of the kind chosen above)", null=True),
    _field("camera.exposure_s", "float", "Exposure (s)"),
    _field("camera.binning", "int", "Binning"),
    _field("camera.timeout_margin_s", "float", "Exposure timeout margin (s)",
           "How long past the exposure time to wait for a frame"),
    _field("camera.retries", "int", "Retries", "Exposures retried after a stuck or failed frame"),
    _field("camera.numbers", "json", "INDI number properties",
           'Set at connect, e.g. {"CCD_CONTROLS": {"Gain": 40}}'),
    _field("camera.switches", "json", "INDI switch properties",
           'Set at connect: the switch to turn on, e.g. {"CCD_VIDEO_FORMAT": "FORMAT_RAW16"}'),

    _field("mount.driver", "choice", "Mount connection",
           '"indi": an INDI telescope driver. "lx200-serial": a Meade Autostar/LX200 handset '
           "on a serial port (take its driver out of indiserver).",
           choices=["indi", "lx200-serial"]),
    _field("mount.device", "str", "INDI mount device", "The mount's full INDI device name"),
    _field("mount.type", "choice", "Mount type",
           'What star-chart apps are told. "auto": the INDI driver\'s alignment setting, '
           "else equatorial.", choices=["auto", "altaz", "equatorial"]),
    _field("mount.serial_port", "str", "Serial port", "lx200-serial only"),
    _field("mount.serial_baud", "int", "Serial baud rate", "lx200-serial only"),
    _field("mount.poll_interval_s", "float", "Position poll interval (s)", "lx200-serial only"),
    _field("mount.serial_gap_s", "float", "Gap between serial commands (s)", "lx200-serial only"),
    _field("mount.correction_mode", "choice", "Correction mode",
           '"offset": never sync the mount; correct gotos ourselves. "sync": sync the mount '
           "after each solve.", choices=["offset", "sync"]),
    _field("mount.slew_timeout_s", "float", "Slew timeout (s)"),
    _field("mount.settle_s", "float", "Settle time after a slew (s)"),
    _field("mount.min_altitude_deg", "float", "Horizon limit (°)", "Gotos and centering below this are refused"),
    _field("mount.sync_when_lost", "bool", "Sync when lost",
           '"Solve here" syncs a mount that reports no position (a rough one-point alignment)'),
    _field("mount.align_method", "str", "Handset alignment method",
           'The handset\'s Setup > Align menu item, e.g. "Easy" (serial handsets only)'),
    _field("mount.align_solve_stars", "bool", "Plate-solve alignment stars"),
    _field("mount.align_center_stars", "bool", "Center alignment stars"),
    _field("mount.align_center_iterations", "int", "Alignment centering solves (max)"),
    _field("mount.align_prompt_s", "float", "Alignment prompt wait (s)"),
    _field("mount.align_timeout_s", "float", "Alignment timeout (s)"),

    _field("solver.type", "choice", "Solver", choices=["astap", "astrometry"]),
    _field("solver.executable", "str", "Solver program", "Empty: found automatically",
           null=True, locked=True),
    _field("solver.database_dir", "str", "ASTAP star database directory", "Empty: ASTAP's default",
           null=True),
    _field("solver.index_dir", "str", "astrometry.net index directory", "astrometry.net only",
           null=True),
    _field("solver.search_radius_deg", "json", "Search radius (°)",
           "A list: the first is tried first, the next ones if it fails, e.g. [8, 30]"),
    _field("solver.downsample", "int", "Downsample", "ASTAP -z; 0 = automatic"),
    _field("solver.timeout_s", "float", "Solve timeout (s)"),
    _field("solver.extra_args", "json", "Extra solver arguments", locked=True),

    _field("centering.auto_center", "bool", "Center after each goto"),
    _field("centering.tolerance_arcsec", "float", "Tolerance (″)"),
    _field("centering.max_iterations", "int", "Maximum iterations"),
    _field("centering.retry_exposure_factor", "float", "Retry exposure factor",
           "Exposure multiplier when a solve fails"),

    _field("focus.exposure_s", "float", "Default exposure (s)"),
    _field("focus.max_minutes", "float", "Stop the loop after (minutes)"),

    _field("standalone.connect_mount", "bool", "Connect the mount",
           "At startup, and again after a power cycle"),
    _field("standalone.unpark", "bool", "Unpark the mount", "Each time it's connected"),
    _field("standalone.gps_device", "str", "GPS device",
           'INDI GPS device the mount takes location and time from, e.g. "GPSD"', null=True),
    _field("standalone.app_site_time", "bool", "Use the app's location and time",
           "From a star-chart app, and from a phone opening the planetarium page: the box's "
           "clock and the mount's site and time"),
    _field("standalone.system_time", "bool", "Send this box's clock to the mount",
           "Only when the clock is synchronised"),
    _field("standalone.site", "json", "Fixed site",
           '{"lat": 45.0, "lon": -93.0} (degrees, east positive). Empty: none.', null=True),
    _field("standalone.set_clock_command", "json", "Set-clock command", null=True, locked=True),

    _field("lx200.epoch", "choice", "Coordinates the app sends",
           "Most apps send JNow; recalibrate after changing it", choices=["jnow", "j2000"]),
    _field("lx200.sync_calibrates", "bool", "App's Sync calibrates the boresight"),
    _field("lx200.host", "str", "Listen address", '"0.0.0.0": every network interface'),
    _field("lx200.port", "int", "Port"),

    _field("web.host", "str", "Listen address", '"0.0.0.0": every network interface'),
    _field("web.port", "int", "Port", "80: no port in the address. The page moves to this port "
           "after a restart"),
    _field("web.https_port", "int", "HTTPS port",
           "443: no port in the address. Phones need HTTPS for the planetarium's Motion button. "
           "Empty: no HTTPS", null=True),
    _field("web.cert_file", "str", "HTTPS certificate file",
           "Empty: a self-signed one, made at the first start", null=True, locked=True),
    _field("web.key_file", "str", "HTTPS key file", null=True, locked=True),

    _field("indi.host", "str", "Host"),
    _field("indi.port", "int", "Port"),
    _field("indi.driver_fifo", "str", "Driver control FIFO",
           "indiserver's -f FIFO, through which BorkedSight starts the camera's driver",
           null=True, locked=True),

    _field("display.type", "choice", "Screen",
           '"pioled": Adafruit PiOLED; "ssd1306", "sh1106", "ssd1305": other 128-pixel-wide '
           'OLEDs; "waveshare-2.23": the Waveshare 2.23" OLED HAT',
           choices=[None, "pioled", "ssd1306", "sh1106", "ssd1305", "waveshare-2.23"]),
    _field("display.height", "choice", "Height (pixels)", "Empty: what the screen type usually is",
           choices=[None, 32, 64]),
    _field("display.interface", "choice", "Interface", "Empty: what the screen type usually uses",
           choices=[None, "i2c", "spi"]),
    _field("display.bus", "int", "I2C bus", "I2C only"),
    _field("display.address", "str", "I2C address", "I2C only"),
    _field("display.spi_device", "str", "SPI device", "SPI only"),
    _field("display.dc_gpio", "int", "Data/command GPIO (BCM)",
           "SPI only. Empty: the screen type's (Waveshare: 24)", null=True),
    _field("display.reset_gpio", "int", "Reset GPIO (BCM)",
           "SPI only. Empty: the screen type's (Waveshare: 25)", null=True),
    _field("display.brightness", "int", "Brightness (0-255)"),
    _field("display.rotate", "bool", "Rotate 180°"),

    _field("planetarium.fov_circles_arcmin", "json", "More field circles (′)",
           "Diameters in arcminutes, drawn around the scope's cross besides the eyepieces' fields, "
           "e.g. a finder's: [300]"),
    _field("planetarium.crosshair_arcmin", "float", "Cross size (′)",
           "Empty: as wide as the widest circle (30′ without any)", null=True),
    _field("planetarium.guide_fov", "bool", "Show the guide camera's field",
           "Outlined after the first solve"),
    _field("planetarium.dss_url", "str", "Online sky photos",
           "Where phones with internet load the colour sky photos (DSS) from, when the box has "
           "no copy of its own. Empty: only the box's copy. Each phone can turn the photos off "
           "(Images button).", null=True),
    _field("planetarium.dir", "str", "Planetarium directory",
           "Stellarium Web Engine and its sky data. Empty: <data directory>/planetarium",
           null=True, locked=True),

    _field("data_dir", "str", "Data directory", locked=True),
]

# Allowed ranges (inclusive) of the number settings, so the page can't save one that stops
# BorkedSight from starting or makes no sense.
RANGES: dict[str, tuple[float, float]] = {
    "optics.focal_length_mm": (1, 10000), "optics.pixel_size_um": (0.1, 100),
    "main_scope.focal_length_mm": (1, 30000), "planetarium.crosshair_arcmin": (0.1, 1200),
    "camera.exposure_s": (0.001, 3600), "camera.binning": (1, 8),
    "camera.timeout_margin_s": (0, 3600), "camera.retries": (0, 20),
    "mount.serial_baud": (300, 1000000), "mount.poll_interval_s": (0.1, 60),
    "mount.serial_gap_s": (0, 10), "mount.slew_timeout_s": (1, 7200), "mount.settle_s": (0, 600),
    "mount.min_altitude_deg": (-90, 90), "mount.align_center_iterations": (0, 50),
    "mount.align_prompt_s": (0, 600), "mount.align_timeout_s": (1, 7200),
    "solver.downsample": (0, 8), "solver.timeout_s": (1, 3600),
    "centering.tolerance_arcsec": (1, 36000), "centering.max_iterations": (0, 50),
    "centering.retry_exposure_factor": (1, 20),
    "focus.exposure_s": (0.001, 3600), "focus.max_minutes": (0.1, 1440),
    "lx200.port": (1, 65535), "web.port": (1, 65535), "web.https_port": (1, 65535),
    "indi.port": (1, 65535),
    "display.bus": (0, 99), "display.brightness": (0, 255),
    "display.dc_gpio": (0, 63), "display.reset_gpio": (0, 63),
}
for _f in FIELDS:
    if _f["path"] in RANGES:
        _f["min"], _f["max"] = RANGES[_f["path"]]

FIELD_BY_PATH: dict[str, dict] = {f["path"]: f for f in FIELDS}


def get_path(cfg: dict, path: str, default=None):
    node = cfg
    for k in path.split("."):
        if not isinstance(node, dict) or k not in node:
            return default
        node = node[k]
    return node


def set_path(cfg: dict, path: str, value) -> None:
    *parents, last = path.split(".")
    node = cfg
    for k in parents:
        if not isinstance(node.get(k), dict):
            node[k] = {}
        node = node[k]
    node[last] = value


def check_value(field: dict, value):
    """The value for `field`, checked and normalised; ValueError if it doesn't fit."""
    kind, label = field["kind"], field["label"]
    if value is None or (value == "" and kind != "str"):
        if field["null"] or (kind == "choice" and None in field["choices"]):
            return None
        raise ValueError(f"{label}: a value is needed")
    if kind == "str":
        if not isinstance(value, str):
            raise ValueError(f"{label}: text expected")
        value = value.strip()
        if not value:
            if field["null"]:
                return None
            raise ValueError(f"{label}: a value is needed")
        if field["path"] == "display.address":
            try:
                if not 0 <= int(value, 0) <= 0x7F:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{label}: an I2C address such as 0x3c") from None
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{label}: true or false expected")
        return value
    if kind in ("int", "float"):
        if isinstance(value, str):
            try:
                value = float(value.strip())
            except ValueError:
                raise ValueError(f"{label}: a number expected") from None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
                or value in (float("inf"), float("-inf")):
            raise ValueError(f"{label}: a number expected")
        if kind == "int":
            if value != int(value):
                raise ValueError(f"{label}: a whole number expected")
            value = int(value)
        if "min" in field and not field["min"] <= value <= field["max"]:
            raise ValueError(f"{label}: between {field['min']:g} and {field['max']:g}")
        return value
    if kind == "choice":
        if value not in field["choices"]:
            raise ValueError(f"{label}: one of {', '.join(str(c) for c in field['choices'])}")
        return value
    if kind == "json":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as e:
                raise ValueError(f"{label}: not valid JSON ({e})") from None
        if value is None and field["null"]:
            return None
        default = get_path(DEFAULTS, field["path"])
        want = type(default) if isinstance(default, (dict, list)) else (dict, list)
        if not isinstance(value, want):
            raise ValueError(f"{label}: {'a list' if want is list else 'an object'} expected")
        _check_json_shape(field, value)
        return value
    raise ValueError(f"{label}: unknown kind {kind}")


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v \
        and v not in (float("inf"), float("-inf"))


def _check_json_shape(field: dict, value) -> None:
    """The shapes the code using these settings expects."""
    path, label = field["path"], field["label"]
    if path == "solver.search_radius_deg":
        if not value or not all(_is_number(r) and 0 < r <= 180 for r in value):
            raise ValueError(f"{label}: a list of radii in degrees (0-180), e.g. [8, 30]")
    elif path == "standalone.site":
        if not isinstance(value, dict) or set(value) != {"lat", "lon"} \
                or not all(_is_number(value[k]) for k in ("lat", "lon")) \
                or not -90 <= value["lat"] <= 90 or not -180 <= value["lon"] <= 360:
            raise ValueError(f'{label}: {{"lat": 45.0, "lon": -93.0}} (degrees, east positive)')
    elif path == "main_scope.eyepieces":
        ok = len(value) <= 20 and all(
            isinstance(e, dict) and set(e) <= {"name", "focal_length_mm", "afov_deg"}
            and _is_number(e.get("focal_length_mm")) and 0 < e["focal_length_mm"] <= 200
            and _is_number(e.get("afov_deg")) and 0 < e["afov_deg"] <= 130
            and isinstance(e.get("name", ""), str) for e in value)
        if not ok:
            raise ValueError(f'{label}: up to 20 like {{"name": "25 mm", "focal_length_mm": 25, '
                             f'"afov_deg": 52}} (the name is optional)')
    elif path == "planetarium.fov_circles_arcmin":
        if len(value) > 8 or not all(_is_number(r) and 0 < r <= 1200 for r in value):
            raise ValueError(f"{label}: up to 8 diameters in arcminutes (0-1200), e.g. [20, 52]")
    elif path == "camera.numbers":
        for members in value.values():
            if not isinstance(members, dict) or not all(_is_number(v) for v in members.values()):
                raise ValueError(f'{label}: e.g. {{"CCD_CONTROLS": {{"Gain": 40}}}}')
    elif path == "camera.switches":
        for on in value.values():
            ok = isinstance(on, str) \
                or isinstance(on, list) and all(isinstance(v, str) for v in on) \
                or isinstance(on, dict) and all(isinstance(v, bool) for v in on.values())
            if not ok:
                raise ValueError(f'{label}: each property gets the switch to turn on, a list of '
                                 f'them, or {{"SWITCH": true, ...}}')
