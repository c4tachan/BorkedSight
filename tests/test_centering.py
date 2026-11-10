"""End-to-end simulation: misaligned guide scope + mount pointing error, no hardware."""

import asyncio
import math
import tempfile
import unittest
from pathlib import Path

from stellarmatium.centering import Controller
from stellarmatium.config import load_config
from stellarmatium.coords import clamp_dec, jnow_to_j2000, norm_hours, separation_deg
from stellarmatium.solver import SolveResult
from stellarmatium.wcs import TanWcs

WIDTH, HEIGHT = 1280, 960
TRUE_BORESIGHT = (905.0, 212.0)   # main scope is ~ 0.4 deg off the guide-image center
SCALE = 3.87 / 3600
ROTATION = math.radians(23.0)


def fits_bytes(width=WIDTH, height=HEIGHT) -> bytes:
    cards = ["SIMPLE  =                    T", "BITPIX  =                   16", "NAXIS   =                    2",
             f"NAXIS1  = {width:>20}", f"NAXIS2  = {height:>20}", "END"]
    header = "".join(c.ljust(80) for c in cards).ljust(2880)
    return header.encode() + bytes(2880)


class SimMount:
    def __init__(self, error=(0.02, -0.4), pier="west"):
        self.belief = (3.0, 20.0)
        self.error = error          # truth - belief (RA hours, Dec degrees)
        self.pier = pier
        self.gotos = 0
        self.syncs = 0
        self.device = "Sim Mount"

    def truth(self):
        return norm_hours(self.belief[0] + self.error[0]), clamp_dec(self.belief[1] + self.error[1])

    def point_truly_at(self, ra, dec):
        self.belief = (norm_hours(ra - self.error[0]), dec - self.error[1])

    def position(self):
        return self.belief

    def pier_side(self):
        return self.pier

    def site(self):
        return None

    def is_slewing(self):
        return False

    async def goto(self, ra, dec):
        self.gotos += 1
        self.belief = (ra, dec)

    async def sync(self, ra, dec):
        self.syncs += 1
        truth = self.truth()
        self.belief = (ra, dec)
        self.error = (truth[0] - ra, truth[1] - dec)

    async def abort(self):
        pass


class SimCamera:
    device = "Sim SV905C"

    async def expose(self, seconds=None):
        return fits_bytes()


class SimSolver:
    """Returns a plate solution consistent with where the main scope truly points."""

    def __init__(self, mount):
        self.mount = mount
        self.calls = 0

    async def solve(self, path, hint):
        self.calls += 1
        ra2k, dec2k = jnow_to_j2000(*self.mount.truth())
        c, s = math.cos(ROTATION), math.sin(ROTATION)
        wcs = TanWcs(ra2k * 15, dec2k, *TRUE_BORESIGHT, -SCALE * c, SCALE * s, SCALE * s, SCALE * c)
        return SolveResult(wcs, 0.1)


class CenteringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(None)
        self.cfg["mount"]["settle_s"] = 0
        self.mount = SimMount()
        self.solver = SimSolver(self.mount)
        self.ctl = None

    def tearDown(self):
        self.tmp.cleanup()

    def make_controller(self):
        return Controller(self.mount, SimCamera(), self.solver, self.cfg, Path(self.tmp.name))

    async def finish(self, ctl):
        await ctl._task

    def test_calibrate_then_center(self):
        async def scenario():
            ctl = self.make_controller()
            self.assertIsNone(ctl.boresight)

            # 1. User has a bright star centered in the main scope; press Calibrate.
            star = (5.92, 7.41)  # Betelgeuse-ish, JNow
            self.mount.point_truly_at(*star)
            self.assertIsNone(ctl.calibrate(star, "Betelgeuse"))
            await self.finish(ctl)
            self.assertEqual(ctl.state, "calibrated", ctl.detail)
            self.assertAlmostEqual(ctl.boresight.x, TRUE_BORESIGHT[0], places=2)
            self.assertAlmostEqual(ctl.boresight.y, TRUE_BORESIGHT[1], places=2)

            # Calibration persists across restarts.
            self.assertAlmostEqual(self.make_controller().boresight.x, TRUE_BORESIGHT[0], places=2)

            # 2. Forget the pointing offset and goto something else; it must converge.
            ctl.clear_offsets()
            target = (10.14, 11.97)  # Regulus-ish
            self.assertIsNone(ctl.goto(*target, label="Regulus"))
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered", ctl.detail)
            self.assertLess(separation_deg(*self.mount.truth(), *target) * 3600, ctl.tolerance_arcsec)
            self.assertEqual(self.mount.syncs, 0)

            # What Stellarium is told matches the truth, not the mount's belief.
            rep = ctl.reported_position()
            self.assertLess(separation_deg(*rep, *self.mount.truth()) * 3600, 1)

            # 3. With a known offset, the next goto lands on the first try.
            gotos = self.mount.gotos
            ctl.goto(12.9, 55.9)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered")
            self.assertEqual(self.mount.gotos - gotos, 1)
        asyncio.run(scenario())

    def test_uncalibrated_misses_by_boresight_offset(self):
        async def scenario():
            ctl = self.make_controller()
            target = (10.14, 11.97)
            ctl.goto(*target)
            await self.finish(ctl)
            # It "centers" the guide-image center, so the main scope is off by the boresight shift.
            miss = separation_deg(*self.mount.truth(), *target) * 3600
            expected = math.hypot(TRUE_BORESIGHT[0] - 640.5, TRUE_BORESIGHT[1] - 480.5) * 3.87
            self.assertAlmostEqual(miss, expected, delta=30)
        asyncio.run(scenario())

    def test_sync_mode(self):
        async def scenario():
            self.cfg["mount"]["correction_mode"] = "sync"
            ctl = self.make_controller()
            ctl.goto(20.69, 45.28)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered", ctl.detail)
            self.assertGreaterEqual(self.mount.syncs, 1)
        asyncio.run(scenario())

    def test_solve_failure_is_reported_not_fatal(self):
        async def scenario():
            from stellarmatium.solver import SolveError

            async def bad(path, hint):
                raise SolveError("plate solve failed: clouds")
            self.solver.solve = bad
            ctl = self.make_controller()
            ctl.goto(1.0, 30.0)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "failed")
            self.assertIn("clouds", ctl.detail)
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
