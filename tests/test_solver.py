import asyncio
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from borkedsight import solver as solver_mod
from borkedsight.solver import FOV_HELP, AstapSolver, SolveError, _astap_message, image_fov_deg
from borkedsight.wcs import TanWcs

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
        with self.assertLogs("borkedsight.solver", "WARNING") as logs:
            s._learn(header, TanWcs(10, 20, 640, 480, -scale, 0, 0, scale), s._fov(header))
        self.assertIn("about 240 mm", logs.output[0])
        # A correct setting stays quiet.
        s.optics["focal_length_mm"] = 240
        with self.assertNoLogs("borkedsight.solver", "WARNING"):
            s._learn(header, TanWcs(10, 20, 640, 480, -scale, 0, 0, scale), s._fov(header))

    def test_failure_message_explains_missing_fov(self):
        self.assertIn(FOV_HELP, str(AstapSolver._fail("No solution", None)))
        self.assertNotIn(FOV_HELP, str(AstapSolver._fail("No solution", 1.2)))



def _fits_with(*cards: str) -> bytes:
    base = ["SIMPLE  =                    T", "BITPIX  =                   16", "NAXIS   =                    2",
            "NAXIS1  =                 1280", "NAXIS2  =                  960"]
    return "".join(c.ljust(80) for c in base + list(cards) + ["END"]).ljust(2880).encode()


class AstapMessageTests(unittest.TestCase):
    def test_progress_is_left_out_of_the_failure(self):
        out = "astap_cli\n1THREAD,4THREADS,2d,5d,7d,9d,11d,14d,No solution found!  :(\n"
        self.assertEqual(_astap_message(out), "No solution found!  :(")

    def test_other_messages_are_kept(self):
        self.assertEqual(_astap_message("Only 2 stars found\n"), "Only 2 stars found")
        self.assertEqual(_astap_message(""), "")


class AstapCommandTests(unittest.TestCase):
    def astap_args(self, fits: bytes, cfg=None) -> list[str]:
        return self.astap_calls(fits, cfg)[0]

    def astap_calls(self, fits: bytes, cfg=None, output=lambda cmd: "No solution found!") -> list[list[str]]:
        calls = []

        async def fake_run(cmd, timeout):
            calls.append(cmd)
            return 1, output(cmd)

        async def scenario(tmp):
            path = Path(tmp) / "f.fits"
            path.write_bytes(fits)
            s = AstapSolver({"executable": "astap", **(cfg or {})}, {"focal_length_mm": 120, "pixel_size_um": 3.75})
            with mock.patch.object(solver_mod, "_run", fake_run), self.assertRaises(SolveError):
                await s.solve(path, (14.96, 76.7))
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(scenario(tmp))
        return calls

    @staticmethod
    def attempts(calls) -> list[tuple[str, str]]:
        return [(c[c.index("-r") + 1], c[c.index("-z") + 1]) for c in calls]

    def test_colour_frames_are_binned_for_astap(self):
        cmd = self.astap_args(_fits_with("BAYERPAT= 'GRBG    '"))
        self.assertEqual(cmd[cmd.index("-z") + 1], "2")

    def test_colour_frames_fall_back_to_no_binning(self):
        calls = self.astap_calls(_fits_with("BAYERPAT= 'GRBG    '"))
        self.assertEqual(self.attempts(calls), [("8", "2"), ("8", "1"), ("30", "2"), ("30", "1")])

    def test_mono_and_configured_downsample_have_no_fallback(self):
        self.assertEqual(self.attempts(self.astap_calls(_fits_with())), [("8", "0"), ("30", "0")])
        calls = self.astap_calls(_fits_with("BAYERPAT= 'GRBG    '"), {"downsample": 3})
        self.assertEqual(self.attempts(calls), [("8", "3"), ("30", "3")])

    def test_too_few_stars_skips_the_wider_searches_at_that_downsample(self):
        # Trees or a roof in the picture: a 30 deg search finds no more stars than an 8 deg one.
        def output(cmd):
            z = cmd[cmd.index("-z") + 1]
            return "Only 2 stars found" if z == "1" else "No solution found!  :("
        calls = self.astap_calls(_fits_with("BAYERPAT= 'GRBG    '"), output=output)
        self.assertEqual(self.attempts(calls), [("8", "2"), ("8", "1"), ("30", "2")])
        calls = self.astap_calls(_fits_with(), output=lambda cmd: "1THREAD,Only 0 stars found")
        self.assertEqual(self.attempts(calls), [("8", "0")])

    def test_mono_frames_use_astap_auto(self):
        cmd = self.astap_args(_fits_with())
        self.assertEqual(cmd[cmd.index("-z") + 1], "0")

    def test_configured_downsample_wins(self):
        cmd = self.astap_args(_fits_with("BAYERPAT= 'GRBG    '"), {"downsample": 3})
        self.assertEqual(cmd[cmd.index("-z") + 1], "3")


if __name__ == "__main__":
    unittest.main()
