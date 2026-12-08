"""Minimal FITS header reading and gnomonic (TAN) WCS math.

Pixel coordinates follow the FITS convention: 1-based, (x, y) = (column, row).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

CARD = 80
BLOCK = 2880


def _parse_value(raw: str):
    raw = raw.strip()
    if raw.startswith("'"):
        end = raw.find("'", 1)
        while end != -1 and end + 1 < len(raw) and raw[end + 1] == "'":
            end = raw.find("'", end + 2)
        return raw[1:end if end != -1 else None].replace("''", "'").rstrip()
    value = raw.split("/", 1)[0].strip()
    if value == "T":
        return True
    if value == "F":
        return False
    try:
        if any(c in value for c in ".EeDd"):
            return float(value.replace("D", "E").replace("d", "e"))
        return int(value)
    except ValueError:
        return value


def parse_header_cards(cards: list[str]) -> dict:
    header: dict = {}
    for card in cards:
        key = card[:8].strip()
        if key == "END":
            break
        if not key or card[8:10] != "= ":
            continue
        header[key] = _parse_value(card[10:])
    return header


def read_fits_header_bytes(data: bytes) -> tuple[dict, int]:
    """Parse the primary header from raw FITS bytes. Returns (header, data_offset)."""
    cards: list[str] = []
    offset = 0
    while offset + BLOCK <= len(data):
        block = data[offset:offset + BLOCK].decode("ascii", errors="replace")
        offset += BLOCK
        for i in range(0, BLOCK, CARD):
            card = block[i:i + CARD]
            cards.append(card)
            if card[:8].strip() == "END":
                return parse_header_cards(cards), offset
    raise ValueError("FITS header has no END card")


def read_fits_header(path: str | Path) -> dict:
    with open(path, "rb") as f:
        data = f.read(BLOCK * 16)
    return read_fits_header_bytes(data)[0]


def read_header_text(path: str | Path) -> dict:
    """Read a header stored as text: 80-char cards with or without newlines (.wcs files)."""
    raw = Path(path).read_bytes().decode("ascii", errors="replace")
    if "\n" in raw:
        cards = [line.ljust(CARD) for line in raw.splitlines()]
    else:
        cards = [raw[i:i + CARD] for i in range(0, len(raw), CARD)]
    return parse_header_cards(cards)


@dataclass
class TanWcs:
    crval1: float  # RA of reference pixel, degrees (J2000)
    crval2: float  # Dec of reference pixel, degrees
    crpix1: float
    crpix2: float
    cd11: float
    cd12: float
    cd21: float
    cd22: float

    @classmethod
    def from_header(cls, h: dict) -> "TanWcs":
        if "CD1_1" in h:
            cd = (float(h["CD1_1"]), float(h.get("CD1_2", 0.0)),
                  float(h.get("CD2_1", 0.0)), float(h["CD2_2"]))
        elif "CDELT1" in h:
            c1, c2 = float(h["CDELT1"]), float(h["CDELT2"])
            rot = math.radians(float(h.get("CROTA2", 0.0)))
            cd = (c1 * math.cos(rot), -c2 * math.sin(rot),
                  c1 * math.sin(rot), c2 * math.cos(rot))
        else:
            raise ValueError("header has no CD matrix or CDELT")
        return cls(float(h["CRVAL1"]), float(h["CRVAL2"]),
                   float(h["CRPIX1"]), float(h["CRPIX2"]), *cd)

    @property
    def pixel_scale_arcsec(self) -> float:
        return math.sqrt(abs(self.cd11 * self.cd22 - self.cd12 * self.cd21)) * 3600.0

    def pix_to_world(self, x: float, y: float) -> tuple[float, float]:
        """Pixel -> (RA hours, Dec degrees)."""
        dx, dy = x - self.crpix1, y - self.crpix2
        xi = math.radians(self.cd11 * dx + self.cd12 * dy)
        eta = math.radians(self.cd21 * dx + self.cd22 * dy)
        ra0, dec0 = math.radians(self.crval1), math.radians(self.crval2)
        denom = math.cos(dec0) - eta * math.sin(dec0)
        ra = ra0 + math.atan2(xi, denom)
        dec = math.atan2(math.sin(dec0) + eta * math.cos(dec0), math.hypot(xi, denom))
        return (math.degrees(ra) / 15.0) % 24.0, math.degrees(dec)

    def world_to_pix(self, ra_h: float, dec_deg: float) -> tuple[float, float]:
        """(RA hours, Dec degrees) -> pixel. Raises if the point is >= 90 deg away."""
        ra, dec = math.radians(ra_h * 15.0), math.radians(dec_deg)
        ra0, dec0 = math.radians(self.crval1), math.radians(self.crval2)
        cos_c = math.sin(dec0) * math.sin(dec) + math.cos(dec0) * math.cos(dec) * math.cos(ra - ra0)
        if cos_c <= 1e-6:
            raise ValueError("point is not on the visible hemisphere of this projection")
        xi = math.degrees(math.cos(dec) * math.sin(ra - ra0) / cos_c)
        eta = math.degrees((math.cos(dec0) * math.sin(dec)
                            - math.sin(dec0) * math.cos(dec) * math.cos(ra - ra0)) / cos_c)
        det = self.cd11 * self.cd22 - self.cd12 * self.cd21
        dx = (self.cd22 * xi - self.cd12 * eta) / det
        dy = (-self.cd21 * xi + self.cd11 * eta) / det
        return self.crpix1 + dx, self.crpix2 + dy

    def offsets_arcmin(self, points, center_px: tuple[float, float]) -> list[list[float]]:
        """Where pixels lie on the sky relative to center_px: [east, north] arcminutes each,
        in the tangent plane at center_px's sky position (so the shape can be drawn around
        any pointing, e.g. the guide frame around where the main scope points)."""
        ra0, dec0 = (math.radians(v) for v in self._deg(*self.pix_to_world(*center_px)))
        out = []
        for x, y in points:
            ra, dec = (math.radians(v) for v in self._deg(*self.pix_to_world(x, y)))
            cos_c = math.sin(dec0) * math.sin(dec) + math.cos(dec0) * math.cos(dec) * math.cos(ra - ra0)
            xi = math.cos(dec) * math.sin(ra - ra0) / cos_c
            eta = (math.cos(dec0) * math.sin(dec) - math.sin(dec0) * math.cos(dec) * math.cos(ra - ra0)) / cos_c
            out.append([round(math.degrees(xi) * 60, 3), round(math.degrees(eta) * 60, 3)])
        return out

    @staticmethod
    def _deg(ra_h: float, dec_deg: float) -> tuple[float, float]:
        return ra_h * 15.0, dec_deg
