"""Coordinate helpers: sexagesimal parsing/formatting, precession, sidereal time.

Conventions used throughout the project:
  * RA is in hours [0, 24), Dec in degrees [-90, 90].
  * "J2000" is the catalog frame plate solvers report.
  * "JNow" is the equinox of date, which LX200 clients and INDI mounts
    (EQUATORIAL_EOD_COORD) use. Only precession is applied; nutation and
    aberration are below 30", and the centering loop removes them anyway
    because it compares like-for-like.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

J2000_JD = 2451545.0


def julian_date(dt: datetime | None = None) -> float:
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() / 86400.0 + 2440587.5


def norm_hours(h: float) -> float:
    return h % 24.0


def wrap_hours(h: float) -> float:
    """Wrap an RA difference into [-12, 12)."""
    return (h + 12.0) % 24.0 - 12.0


def clamp_dec(d: float) -> float:
    return max(-90.0, min(90.0, d))


# --------------------------------------------------------------------------
# Precession (Meeus, Astronomical Algorithms ch. 21, IAU 1976)
# --------------------------------------------------------------------------

def _precession_angles(jd: float) -> tuple[float, float, float]:
    t = (jd - J2000_JD) / 36525.0
    zeta = (2306.2181 * t + 0.30188 * t * t + 0.017998 * t ** 3) / 3600.0
    z = (2306.2181 * t + 1.09468 * t * t + 0.018203 * t ** 3) / 3600.0
    theta = (2004.3109 * t - 0.42665 * t * t - 0.041833 * t ** 3) / 3600.0
    return math.radians(zeta), math.radians(z), math.radians(theta)


def j2000_to_jnow(ra_h: float, dec_deg: float, jd: float | None = None) -> tuple[float, float]:
    jd = julian_date() if jd is None else jd
    zeta, z, theta = _precession_angles(jd)
    a0 = math.radians(ra_h * 15.0) + zeta
    d0 = math.radians(dec_deg)
    a = math.cos(d0) * math.sin(a0)
    b = math.cos(theta) * math.cos(d0) * math.cos(a0) - math.sin(theta) * math.sin(d0)
    c = math.sin(theta) * math.cos(d0) * math.cos(a0) + math.cos(theta) * math.sin(d0)
    ra = math.degrees(math.atan2(a, b) + z) / 15.0
    dec = math.degrees(math.asin(max(-1.0, min(1.0, c))))
    return norm_hours(ra), dec


def jnow_to_j2000(ra_h: float, dec_deg: float, jd: float | None = None) -> tuple[float, float]:
    jd = julian_date() if jd is None else jd
    zeta, z, theta = _precession_angles(jd)
    a1 = math.radians(ra_h * 15.0) - z
    d1 = math.radians(dec_deg)
    a = math.cos(d1) * math.sin(a1)
    b = math.cos(theta) * math.cos(d1) * math.cos(a1) + math.sin(theta) * math.sin(d1)
    c = -math.sin(theta) * math.cos(d1) * math.cos(a1) + math.cos(theta) * math.sin(d1)
    ra = math.degrees(math.atan2(a, b) - zeta) / 15.0
    dec = math.degrees(math.asin(max(-1.0, min(1.0, c))))
    return norm_hours(ra), dec


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------

def separation_deg(ra1_h: float, dec1: float, ra2_h: float, dec2: float) -> float:
    """Great-circle separation (haversine), degrees."""
    r1, d1 = math.radians(ra1_h * 15), math.radians(dec1)
    r2, d2 = math.radians(ra2_h * 15), math.radians(dec2)
    s = math.sin((d2 - d1) / 2) ** 2 + math.cos(d1) * math.cos(d2) * math.sin((r2 - r1) / 2) ** 2
    return math.degrees(2 * math.asin(min(1.0, math.sqrt(s))))


def lst_hours(lon_east_deg: float, jd: float | None = None) -> float:
    jd = julian_date() if jd is None else jd
    gmst = 280.46061837 + 360.98564736629 * (jd - J2000_JD)
    return norm_hours((gmst + lon_east_deg) / 15.0)


def alt_az(ra_h: float, dec_deg: float, lat_deg: float, lon_east_deg: float,
           jd: float | None = None) -> tuple[float, float]:
    """Altitude and azimuth (deg, azimuth from north through east) of JNow coords."""
    ha = math.radians((lst_hours(lon_east_deg, jd) - ra_h) * 15.0)
    dec, lat = math.radians(dec_deg), math.radians(lat_deg)
    sin_alt = math.sin(dec) * math.sin(lat) + math.cos(dec) * math.cos(lat) * math.cos(ha)
    alt = math.asin(max(-1.0, min(1.0, sin_alt)))
    az = math.atan2(-math.sin(ha) * math.cos(dec),
                    math.cos(lat) * math.sin(dec) - math.sin(lat) * math.cos(dec) * math.cos(ha))
    return math.degrees(alt), math.degrees(az) % 360.0


def zenith_position_angle(ra_h: float, dec_deg: float, lat_deg: float, lon_east_deg: float,
                          jd: float | None = None) -> float:
    """Which way is up at JNow coords: the zenith's position angle (deg, north through east),
    the parallactic angle. A camera on an alt-az mount keeps its angle to it, so its field
    turns on the sky by as much as this changes (field rotation)."""
    ha = math.radians((lst_hours(lon_east_deg, jd) - ra_h) * 15.0)    # zenith's RA is the LST
    dec, lat = math.radians(dec_deg), math.radians(lat_deg)
    return math.degrees(math.atan2(math.sin(ha) * math.cos(lat),
                                   math.cos(dec) * math.sin(lat) - math.sin(dec) * math.cos(lat) * math.cos(ha)))


# --------------------------------------------------------------------------
# Sexagesimal
# --------------------------------------------------------------------------

# Separators: ':', '*', quotes, the degree sign, Meade's 0xDF degree sign, h/m/s/d letters.
_SPLIT = re.compile(r"[:*'\"°ßhmsd\s]+")


def parse_sexagesimal(text: str) -> float:
    """Parse '12:34:56', '12:34.5', '-05*12', '+45*30:15', '12.5' etc. into a float."""
    s = text.strip()
    if not s:
        raise ValueError("empty angle")
    sign = -1.0 if s[0] == "-" else 1.0
    if s[0] in "+-":
        s = s[1:]
    parts = [p for p in _SPLIT.split(s) if p]
    if not parts or len(parts) > 3:
        raise ValueError(f"bad angle {text!r}")
    value = 0.0
    for i, p in enumerate(parts):
        value += float(p) / (60.0 ** i)
    if not math.isfinite(value):
        raise ValueError(f"bad angle {text!r}")
    return sign * value


def _split_units(value: float, unit_divisions: int) -> tuple[int, int, int]:
    """Round |value| to 1/unit_divisions and split into (whole, minutes, rest)."""
    total = int(round(abs(value) * unit_divisions))
    per_min = unit_divisions // 60
    whole, rem = divmod(total, unit_divisions)
    minutes, rest = divmod(rem, per_min)
    return whole, minutes, rest


def format_ra(ra_h: float, high_precision: bool = True) -> str:
    ra_h = norm_hours(ra_h)
    if high_precision:
        h, m, s = _split_units(ra_h, 3600)
        return f"{h % 24:02d}:{m:02d}:{s:02d}"
    h, m, tenths = _split_units(ra_h, 600)
    return f"{h % 24:02d}:{m:02d}.{tenths}"


def format_dec(dec_deg: float, high_precision: bool = True) -> str:
    sign = "-" if dec_deg < 0 else "+"
    if high_precision:
        d, m, s = _split_units(dec_deg, 3600)
        return f"{sign}{d:02d}*{m:02d}'{s:02d}"
    d, m, _ = _split_units(dec_deg, 60)
    return f"{sign}{d:02d}*{m:02d}"
