"""Optional JPEG preview of the last guide frame with boresight/target markers.

Needs numpy and Pillow; silently disabled if they are missing.
"""

from __future__ import annotations

import asyncio
import logging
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


class Previewer:
    def __init__(self, out_path: Path, max_width: int = 960):
        self.out_path = Path(out_path)
        self.max_width = max_width

    async def render(self, m, target) -> None:
        if not AVAILABLE:
            return
        target_px = None
        if target:
            try:
                target_px = m.wcs.world_to_pix(*jnow_to_j2000(*target))
            except ValueError:
                pass
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, self._render, m.path, m.boresight_px, target_px)
        except Exception as e:
            log.warning("preview failed: %s", e)

    def _render(self, fits_path: Path, boresight, target_px) -> None:
        data = Path(fits_path).read_bytes()
        h, offset = read_fits_header_bytes(data)
        bitpix, w, hgt = int(h["BITPIX"]), int(h["NAXIS1"]), int(h["NAXIS2"])
        dtype = {8: ">u1", 16: ">i2", 32: ">i4", -32: ">f4", -64: ">f8"}[bitpix]
        count = w * hgt
        img = np.frombuffer(data, dtype=dtype, count=count, offset=offset).astype(np.float32)
        img = img * float(h.get("BSCALE", 1)) + float(h.get("BZERO", 0))
        img = img.reshape(hgt, w)
        lo, hi = np.percentile(img, [5, 99.7])
        img = np.clip((img - lo) / max(hi - lo, 1e-6), 0, 1) ** 0.5
        # FITS row 1 is the bottom row; flip so the preview is the usual way up.
        pic = Image.fromarray((img[::-1] * 255).astype(np.uint8), "L").convert("RGB")
        draw = ImageDraw.Draw(pic)

        def to_screen(px):
            return px[0] - 1, hgt - px[1]

        r = max(8, w // 60)
        bx, by = to_screen(boresight)
        draw.line([(bx - 3 * r, by), (bx - r, by)], fill=(255, 40, 40), width=2)
        draw.line([(bx + r, by), (bx + 3 * r, by)], fill=(255, 40, 40), width=2)
        draw.line([(bx, by - 3 * r), (bx, by - r)], fill=(255, 40, 40), width=2)
        draw.line([(bx, by + r), (bx, by + 3 * r)], fill=(255, 40, 40), width=2)
        if target_px:
            tx, ty = to_screen(target_px)
            draw.ellipse([tx - 2 * r, ty - 2 * r, tx + 2 * r, ty + 2 * r], outline=(255, 160, 0), width=2)
        if w > self.max_width:
            pic = pic.resize((self.max_width, round(hgt * self.max_width / w)))
        tmp = self.out_path.with_suffix(".tmp.jpg")
        pic.save(tmp, quality=80)
        tmp.replace(self.out_path)
