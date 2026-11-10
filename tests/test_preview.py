"""Frame statistics (star count, HFR) and preview rendering on synthetic star fields."""

import asyncio
import random
import tempfile
import unittest
from pathlib import Path

from borkedsight import preview

W, H = 640, 480


def star_field(sigma: float, n: int = 25, seed: int = 1, hot_pixels: int = 0,
               bayer: bool = False, gradient: float = 0.0, top_down: bool = False) -> bytes:
    """16-bit FITS (BZERO 32768, like INDI cameras) with Gaussian stars of the given sigma.

    bayer: add a GRBG checkerboard of per-channel levels/noise, like a raw SV905C frame.
    gradient: background change across the frame, in ADU (light pollution, nebulosity).
    """
    import numpy as np
    rng = random.Random(seed)
    nrng = np.random.default_rng(seed)
    img = nrng.normal(500, 10, (H, W))
    yy, xx = np.mgrid[0:H, 0:W]
    img += gradient * xx / W
    for _ in range(n):
        x, y = rng.uniform(30, W - 30), rng.uniform(30, H - 30)
        amp = rng.uniform(800, 8000) * (1.5 / sigma) ** 2      # same total flux at any focus
        img += amp * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))
    if bayer:   # R and B sit at different levels from G and are noisier: a strong checkerboard
        img[0::2, 1::2] = img[0::2, 1::2] * 0.6 + 900 + nrng.normal(0, 30, (H // 2, W // 2))
        img[1::2, 0::2] = img[1::2, 0::2] * 0.5 + 1500 + nrng.normal(0, 30, (H // 2, W // 2))
    for _ in range(hot_pixels):
        img[rng.randrange(20, H - 20), rng.randrange(20, W - 20)] = 60000
    data = (np.clip(img, 0, 65535) - 32768).astype(">i2").tobytes()
    cards = ["SIMPLE  =                    T", "BITPIX  =                   16", "NAXIS   =                    2",
             f"NAXIS1  = {W:>20}", f"NAXIS2  = {H:>20}", "BZERO   =                32768",
             "BSCALE  =                    1"]
    if bayer:
        cards.append("BAYERPAT= 'GRBG    '")
    if top_down:
        cards.append("ROWORDER= 'TOP-DOWN'")
    header = "".join(c.ljust(80) for c in cards + ["END"]).ljust(2880).encode()
    return header + data + bytes(-len(data) % 2880)


@unittest.skipUnless(preview.AVAILABLE, "numpy/Pillow not installed")
class FrameStatsTests(unittest.TestCase):
    def stats(self, fits: bytes) -> dict:
        return preview.frame_stats(preview.load_frame(fits))

    def test_counts_stars_and_hfr_matches_gaussian(self):
        s = self.stats(star_field(1.5))
        self.assertGreaterEqual(s["stars"], 20)
        self.assertLessEqual(s["stars"], 25)
        # HFR of a 2-D Gaussian is sigma * sqrt(2 ln 2) ~= 1.177 sigma.
        self.assertAlmostEqual(s["hfr"], 1.177 * 1.5, delta=0.35)
        self.assertAlmostEqual(s["background"], 500, delta=5)

    def test_hfr_grows_with_defocus(self):
        hfrs = [self.stats(star_field(sig))["hfr"] for sig in (1.2, 2.0, 3.0, 5.0)]
        self.assertEqual(hfrs, sorted(hfrs))
        self.assertGreater(hfrs[-1], 2 * hfrs[0])

    def test_hot_pixels_are_not_stars(self):
        s = self.stats(star_field(1.5, n=0, hot_pixels=40))
        self.assertEqual(s["stars"], 0)
        self.assertIsNone(s["hfr"])
        with_stars = self.stats(star_field(1.5, hot_pixels=40))
        self.assertAlmostEqual(with_stars["hfr"], 1.177 * 1.5, delta=0.35)

    def test_blank_frame(self):
        s = self.stats(star_field(1.5, n=0))
        self.assertEqual((s["stars"], s["hfr"]), (0, None))

    def test_bayer_checkerboard_is_not_stars(self):
        s = self.stats(star_field(1.5, n=0, bayer=True))
        self.assertEqual(s["stars"], 0)
        s = self.stats(star_field(2.0, bayer=True))
        self.assertGreaterEqual(s["stars"], 18)
        # Reported in sensor pixels, so comparable with a mono camera.
        self.assertAlmostEqual(s["hfr"], 1.177 * 2.0, delta=0.8)

    def test_bayer_hfr_still_tracks_focus(self):
        hfrs = [self.stats(star_field(sig, bayer=True))["hfr"] for sig in (1.5, 3.0, 5.0)]
        self.assertEqual(hfrs, sorted(hfrs))

    def test_strong_gradient(self):
        s = self.stats(star_field(1.5, gradient=3000))
        self.assertGreaterEqual(s["stars"], 20)
        self.assertAlmostEqual(s["hfr"], 1.177 * 1.5, delta=0.35)
        self.assertEqual(self.stats(star_field(1.5, n=0, gradient=3000))["stars"], 0)

    def test_render_unsolved_and_zoomed(self):
        async def scenario(tmp):
            out = Path(tmp) / "preview.jpg"
            p = preview.Previewer(out, max_width=320)
            for kw in ({}, {"bayer": True, "top_down": True}):
                fits = star_field(2.0, **kw)
                stats = await p.render(fits, (W / 2, H / 2), wcs=None, target=(5.0, 20.0), zoom=True)
                self.assertGreater(stats["stars"], 10, kw)
                self.assertNotIn("zoom_star", stats)
                from PIL import Image
                with Image.open(out) as im:
                    self.assertEqual(im.size, (320, 240))
            # Redraw only: no statistics measured.
            self.assertEqual(await p.render(fits, (W / 2, H / 2), measure=False), {})
            # A broken file never raises; it just gives no statistics.
            self.assertIsNone(await p.render(b"garbage", None))
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(scenario(tmp))

    def test_concurrent_renders_do_not_collide(self):
        async def scenario(tmp):
            out = Path(tmp) / "preview.jpg"
            p = preview.Previewer(out, max_width=320)
            fits = star_field(2.0)
            results = await asyncio.gather(*(p.render(fits, (W / 2, H / 2)) for _ in range(6)))
            self.assertTrue(all(r and r["stars"] > 10 for r in results), results)
            self.assertEqual([f.name for f in Path(tmp).iterdir()], ["preview.jpg"])
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(scenario(tmp))


if __name__ == "__main__":
    unittest.main()
