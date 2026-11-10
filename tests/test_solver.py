import math
import unittest

from stellarmatium.solver import FOV_HELP, AstapSolver, image_fov_deg
from stellarmatium.wcs import TanWcs

# SV905C on a 120 mm guide scope: 960 px * 3.75 um / 120 mm
SV905C_FOV = math.degrees(960 * 3.75e-3 / 120)


class FovTests(unittest.TestCase):
    def test_from_config(self):
        h = {"NAXIS2": 960}
        self.assertAlmostEqual(image_fov_deg(h, {"focal_length_mm": 120, "pixel_size_um": 3.75}), SV905C_FOV)

    def test_binning_with_unbinned_pixel_sizes(self):
        h = {"NAXIS2": 480, "YBINNING": 2, "FOCALLEN": 120, "PIXSIZE2": 3.75}
        self.assertAlmostEqual(image_fov_deg(h, {}), SV905C_FOV)
        self.assertAlmostEqual(image_fov_deg(h, {"pixel_size_um": 3.75}), SV905C_FOV)

    def test_ypixsz_already_includes_binning(self):
        h = {"NAXIS2": 480, "YBINNING": 2, "YPIXSZ": 7.5}
        self.assertAlmostEqual(image_fov_deg(h, {"focal_length_mm": 120}), SV905C_FOV)

    def test_unknown_without_focal_length(self):
        self.assertIsNone(image_fov_deg({"NAXIS2": 960, "PIXSIZE2": 3.75}, {}))

    def test_learned_scale_used_when_optics_missing(self):
        s = AstapSolver({"executable": "astap"}, {})
        self.assertIsNone(s._fov({"NAXIS2": 960}))
        scale = 6.45 / 3600  # 6.45 "/px at bin 1
        s._learn({"NAXIS2": 960}, TanWcs(10, 20, 640, 480, -scale, 0, 0, scale), None)
        self.assertAlmostEqual(s._fov({"NAXIS2": 960}), 960 * 6.45 / 3600)
        # Same optics binned 2x2: half the pixels, double the scale -> same field.
        self.assertAlmostEqual(s._fov({"NAXIS2": 480, "YBINNING": 2}), 960 * 6.45 / 3600)

    def test_warns_when_configured_focal_length_is_wrong(self):
        # Configured 120 mm, but the sky says the scale is 2x finer -> really ~240 mm.
        s = AstapSolver({"executable": "astap"}, {"focal_length_mm": 120, "pixel_size_um": 3.75})
        header = {"NAXIS2": 960}
        scale = 3.75 / 240 * 206.265 / 3600
        with self.assertLogs("stellarmatium.solver", "WARNING") as logs:
            s._learn(header, TanWcs(10, 20, 640, 480, -scale, 0, 0, scale), s._fov(header))
        self.assertIn("about 240 mm", logs.output[0])
        # A correct setting stays quiet.
        s.optics["focal_length_mm"] = 240
        with self.assertNoLogs("stellarmatium.solver", "WARNING"):
            s._learn(header, TanWcs(10, 20, 640, 480, -scale, 0, 0, scale), s._fov(header))

    def test_failure_message_explains_missing_fov(self):
        self.assertIn(FOV_HELP, str(AstapSolver._fail("No solution", None)))
        self.assertNotIn(FOV_HELP, str(AstapSolver._fail("No solution", 1.2)))


if __name__ == "__main__":
    unittest.main()
