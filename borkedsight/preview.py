"""Optional JPEG preview of the last guide frame, plus simple star/focus statistics.

Needs numpy and Pillow; silently disabled if they are missing.

Every frame gets a preview, solved or not: the boresight cross is always drawn, the
target circle only when there is a plate solution. Frame statistics (star count,
median half-flux radius, peak value) are measured on every frame; they drive focusing
and explain failed solves ("0 stars" = clouds / lens cap / far out of focus).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path

from .coords import jnow_to_j2000
from .wcs import read_fits_header_bytes

log = logging.getLogger(__name__)

try:
    import numpy as np
    from PIL import Image, ImageDraw
    AVAILABLE = True
except ImportError:  # pragma: no cover - depends on environment
    AVAILABLE = False

MAX_STARS = 30          # brightest stars used for the HFR median
DETECT_SIGMA = 5.0      # detection threshold above background, in noise sigmas


class Previewer:
    def __init__(self, out_path: Path, max_width: int = 960):
        self.out_path = Path(out_path)
        self.max_width = max_width
        # Renders run in executor threads, and cancelling a task doesn't stop its thread:
        # without this, a stopped focus frame and the next command's frame could both write
        # the JPEG at once.
        self._lock = threading.Lock()

    async def render(self, fits: bytes, boresight_px=None, wcs=None, target=None,
                     zoom: bool = False, measure: bool = True) -> dict | None:
        """Write the preview JPEG for raw FITS bytes; return frame statistics (None if it failed).

        `target` is JNow and is only drawn when `wcs` (a plate solution) is given.
        `zoom` adds an enlarged inset of one star, for focusing.
        `measure=False` skips the star statistics (just redraws; returns {}).
        """
        if not AVAILABLE:
            return None
        target_px = None
        if wcs is not None and target:
            try:
                target_px = wcs.world_to_pix(*jnow_to_j2000(*target))
            except ValueError:
                pass
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None, self._render, fits, boresight_px, target_px, zoom, measure)
        except Exception as e:
            log.warning("preview failed: %s", e)
            return None

    def _render(self, fits: bytes, boresight, target_px, zoom: bool, measure: bool) -> dict:
        with self._lock:
            return self._render_locked(fits, boresight, target_px, zoom, measure)

    def _render_locked(self, fits: bytes, boresight, target_px, zoom: bool, measure: bool) -> dict:
        frame = load_frame(fits)
        img, f = frame.img, frame.factor
        hgt, w = img.shape
        stats = frame_stats(frame) if measure else {"zoom_star": None}

        lo, hi = np.percentile(img, [5, 99.7])
        disp = np.clip((img - lo) / max(hi - lo, 1e-6), 0, 1) ** 0.5
        if not frame.top_down:
            disp = disp[::-1]      # FITS default: row 1 is the bottom row
        pic = Image.fromarray((disp * 255).astype(np.uint8), "L").convert("RGB")
        draw = ImageDraw.Draw(pic)

        def to_screen(px):         # FITS 1-based sensor pixel -> screen position
            col, row = (px[0] - 0.5) / f - 0.5, (px[1] - 0.5) / f - 0.5
            return col, (row if frame.top_down else hgt - 1 - row)

        r = max(8, w // 60)
        if boresight:
            bx, by = to_screen(boresight)
            for seg in (((bx - 3 * r, by), (bx - r, by)), ((bx + r, by), (bx + 3 * r, by)),
                        ((bx, by - 3 * r), (bx, by - r)), ((bx, by + r), (bx, by + 3 * r))):
                draw.line(seg, fill=(255, 40, 40), width=2)
        if target_px:
            tx, ty = to_screen(target_px)
            draw.ellipse([tx - 2 * r, ty - 2 * r, tx + 2 * r, ty + 2 * r], outline=(255, 160, 0), width=2)
        if w > self.max_width:
            pic = pic.resize((self.max_width, round(hgt * self.max_width / w)))
        if zoom and stats.get("zoom_star"):
            _draw_inset(pic, frame, stats["zoom_star"])
        tmp = self.out_path.with_suffix(".tmp.jpg")
        pic.save(tmp, quality=80)
        tmp.replace(self.out_path)
        return {k: v for k, v in stats.items() if k != "zoom_star"}


class Frame:
    """A frame ready for measuring. Colour (Bayer) frames are 2x2 binned to luminance."""

    def __init__(self, img, factor: int, top_down: bool, peak: float):
        self.img, self.factor, self.top_down, self.peak = img, factor, top_down, peak


def load_frame(data: bytes) -> Frame:
    h, offset = read_fits_header_bytes(data)
    bitpix, w, hgt = int(h["BITPIX"]), int(h["NAXIS1"]), int(h["NAXIS2"])
    dtype = {8: ">u1", 16: ">i2", 32: ">i4", -32: ">f4", -64: ">f8"}[bitpix]
    img = np.frombuffer(data, dtype=dtype, count=w * hgt, offset=offset).astype(np.float32)
    img = (img * float(h.get("BSCALE", 1)) + float(h.get("BZERO", 0))).reshape(hgt, w)
    peak = float(img.max())
    factor = 1
    # Raw one-shot-colour frames (e.g. SV905C, BAYERPAT=GRBG) are a checkerboard of
    # R/G/B pixels; summing each 2x2 cell gives a clean luminance "superpixel" image.
    if h.get("BAYERPAT") and w >= 4 and hgt >= 4:
        img = img[:hgt - hgt % 2, :w - w % 2]
        img = img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2]
        factor = 2
    return Frame(img, factor, str(h.get("ROWORDER", "")).upper() == "TOP-DOWN", peak)


def frame_stats(frame: Frame) -> dict:
    """measure_stars() on a Frame, with sizes/levels reported in sensor pixels/ADU."""
    s = measure_stars(frame.img)
    f = frame.factor
    s["peak"] = round(frame.peak)
    s["background"] = round(s["background"] / (f * f))
    if s["hfr"] is not None:
        s["hfr"] = round(s["hfr"] * f, 2)
    return s


def background_map(img, block: int = 32):
    """Smooth background: medians of block x block tiles, bilinearly interpolated."""
    hgt, w = img.shape
    nby, nbx = max(1, hgt // block), max(1, w // block)
    bh, bw = hgt // nby, w // nbx
    tiles = img[:nby * bh, :nbx * bw].reshape(nby, bh, nbx, bw).transpose(0, 2, 1, 3)
    med = np.median(tiles.reshape(nby, nbx, bh * bw), axis=2)
    cy, cx = (np.arange(nby) + 0.5) * bh - 0.5, (np.arange(nbx) + 0.5) * bw - 0.5
    rows, cols = np.arange(hgt), np.arange(w)
    by_row = np.stack([np.interp(rows, cy, med[:, j]) for j in range(nbx)], axis=1)
    return np.stack([np.interp(cols, cx, by_row[i]) for i in range(hgt)]).astype(np.float32)


def measure_stars(img) -> dict:
    """Count stars and measure their median half-flux radius (HFR, pixels; lower = sharper).

    Deliberately simple and dependency-free beyond numpy: subtract a smooth background
    (copes with gradients and nebulosity), find local maxima above a noise threshold,
    reject hot pixels, and measure HFR in a fixed box around each star.
    """
    hgt, w = img.shape
    bg_map = background_map(img)
    res = img - bg_map
    sample = res[::2, ::2]
    noise = float(np.median(np.abs(sample - np.median(sample)))) * 1.4826 or float(np.std(sample)) or 1.0
    result = {"stars": 0, "hfr": None, "peak": round(float(img.max())),
              "background": round(float(np.median(bg_map))), "zoom_star": None}

    box = max(6, min(w, hgt) // 40)        # half-size of the measuring box
    core = res[1:-1, 1:-1]
    is_max = core > DETECT_SIGMA * noise
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy or dx:
                is_max &= core >= res[1 + dy:hgt - 1 + dy, 1 + dx:w - 1 + dx]
    ys, xs = np.nonzero(is_max)
    ys, xs = ys + 1, xs + 1
    inside = (ys >= box) & (ys < hgt - box) & (xs >= box) & (xs < w - box)
    ys, xs = ys[inside], xs[inside]
    if len(ys) == 0:
        return result
    order = np.argsort(res[ys, xs])[::-1][:400]

    # Greedy: brightest first, skip maxima inside an already accepted star's box.
    stars: list[tuple[int, int]] = []
    for i in order:
        y, x = int(ys[i]), int(xs[i])
        if any(abs(y - sy) <= box and abs(x - sx) <= box for sy, sx in stars):
            continue
        # A real star lights up several neighbours; a hot pixel doesn't.
        if np.count_nonzero(res[y - 1:y + 2, x - 1:x + 2] > 3 * noise) < 4:
            continue
        stars.append((y, x))
    result["stars"] = len(stars)
    if not stars:
        return result

    yy, xx = np.mgrid[-box:box + 1, -box:box + 1]
    hfrs = []
    for y, x in stars[:MAX_STARS]:
        cut = res[y - box:y + box + 1, x - box:x + box + 1]
        # Only clearly-lit pixels count: at 1 sigma, a bright sky's noise far from the star
        # dominated faint stars and tripled their HFR; 3 sigma stays within ~5% on Gaussians.
        cut = np.where(cut > 3 * noise, cut, 0)
        flux = float(cut.sum())
        if flux <= 0:
            continue
        cy, cx = float((cut * yy).sum() / flux), float((cut * xx).sum() / flux)
        hfrs.append(float((cut * np.hypot(yy - cy, xx - cx)).sum() / flux))
    if hfrs:
        result["hfr"] = round(float(np.median(hfrs)), 2)
    # Zoom on a star that isn't clipped, if there is one: saturated cores hide focus changes.
    top = float(img.max())
    unsat = [s for s in stars[:MAX_STARS] if img[s] < 0.9 * top]
    y, x = (unsat or stars)[0]
    result["zoom_star"] = (y, x, box)          # working-image row, column, box half-size
    return result


def _draw_inset(pic, frame: Frame, star) -> None:
    """Paste an enlarged, separately stretched crop around `star` into the top-right corner."""
    y, x, box = star
    img = frame.img
    hgt, w = img.shape
    cut = img[max(0, y - box):min(hgt, y + box + 1), max(0, x - box):min(w, x + box + 1)]
    if not frame.top_down:
        cut = cut[::-1]
    lo, hi = float(np.median(cut)), float(cut.max())
    norm = np.clip((cut - lo) / max(hi - lo, 1e-6), 0, 1)
    size = max(96, pic.width // 4)
    inset = Image.fromarray((norm * 255).astype(np.uint8), "L").convert("RGB")
    inset = inset.resize((size, round(size * cut.shape[0] / max(cut.shape[1], 1))), Image.NEAREST)
    pic.paste(inset, (pic.width - inset.width - 4, 4))
    ImageDraw.Draw(pic).rectangle([pic.width - inset.width - 5, 3, pic.width - 4, inset.height + 4],
                                  outline=(255, 40, 40), width=1)
