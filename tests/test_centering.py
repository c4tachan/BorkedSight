"""End-to-end simulation: misaligned guide scope + mount pointing error, no hardware."""

import asyncio
import math
import tempfile
import unittest
from pathlib import Path

from borkedsight.centering import Controller
from borkedsight.config import load_config
from borkedsight.coords import clamp_dec, jnow_to_j2000, norm_hours, separation_deg
from borkedsight.solver import SolveResult
from borkedsight.wcs import TanWcs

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
        self.aborts = 0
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
        self.aborts += 1


class SimCamera:
    """Like devices.Camera: a cancelled exposure aborts itself, which takes a moment."""
    device = "Sim SV905C"

    def __init__(self, delay=0.0, abort_s=0.02):
        self.exposures = []
        self.log = []            # ("start" | "done" | "aborted", seconds)
        self.delay, self.abort_s = delay, abort_s

    async def expose(self, seconds=None):
        self.log.append(("start", seconds))
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            await asyncio.sleep(self.abort_s)
            self.log.append(("aborted", seconds))
            raise
        self.log.append(("done", seconds))
        self.exposures.append(seconds)
        return fits_bytes()


class FakePreviewer:
    """Records what would be drawn; returns canned frame statistics."""

    def __init__(self, stars=12, hfrs=(3.0, 2.0, 2.5)):
        self.calls = []
        self.stars, self.hfrs = stars, list(hfrs)

    async def render(self, fits, boresight_px=None, wcs=None, target=None, zoom=False, measure=True):
        self.calls.append({"boresight": boresight_px, "wcs": wcs, "target": target, "zoom": zoom,
                           "measure": measure})
        if not measure:
            return {}
        hfr = self.hfrs[(len(self.calls) - 1) % len(self.hfrs)] if self.stars else None
        return {"stars": self.stars, "hfr": hfr, "peak": 4000, "background": 300}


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

    def make_controller(self, previewer=None, camera=None):
        self.camera = camera or SimCamera()
        return Controller(self.mount, self.camera, self.solver, self.cfg, Path(self.tmp.name), previewer)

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

            # What the star-chart app is told matches the truth, not the mount's belief.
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
            from borkedsight.solver import SolveError

            async def bad(path, hint):
                raise SolveError("plate solve failed: clouds")
            self.solver.solve = bad
            ctl = self.make_controller()
            ctl.goto(1.0, 30.0)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "failed")
            self.assertIn("clouds", ctl.detail)
        asyncio.run(scenario())


    def test_failed_solve_still_previews_and_reports_star_count(self):
        async def scenario():
            from borkedsight.solver import SolveError

            async def bad(path, hint):
                raise SolveError("No solution found")
            self.solver.solve = bad
            prev = FakePreviewer(stars=0)
            ctl = self.make_controller(prev)
            ctl.solve_here()
            await self.finish(ctl)
            self.assertEqual(ctl.state, "failed")
            self.assertIn("0 stars", ctl.detail)
            self.assertEqual(len(prev.calls), 2)              # normal + longer retry exposure
            self.assertTrue(all(c["wcs"] is None for c in prev.calls))
            self.assertEqual(prev.calls[0]["boresight"], ((WIDTH + 1) / 2, (HEIGHT + 1) / 2))
            self.assertFalse(ctl.frame["solved"])
            self.assertEqual(ctl.status()["frame"]["stars"], 0)
        asyncio.run(scenario())

    def test_solved_frame_preview_has_target(self):
        async def scenario():
            prev = FakePreviewer()
            ctl = self.make_controller(prev)
            ctl.goto(10.14, 11.97)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered", ctl.detail)
            self.assertIsNotNone(prev.calls[-1]["wcs"])
            self.assertEqual(prev.calls[-1]["target"], ctl.target)
            self.assertTrue(ctl.frame["solved"])
        asyncio.run(scenario())

    def test_focus_loop_runs_until_stopped_without_touching_mount(self):
        async def scenario():
            prev = FakePreviewer(hfrs=(3.0, 2.0, 2.5))
            ctl = self.make_controller(prev)
            self.assertIsNone(ctl.focus(0.5))
            while len(self.camera.exposures) < 4:
                await asyncio.sleep(0)
            self.assertEqual(ctl.state, "focusing")
            self.assertTrue(ctl.busy)
            await ctl.stop()
            await asyncio.sleep(0)
            self.assertFalse(ctl.busy)
            self.assertEqual(ctl.state, "idle")
            self.assertEqual(set(self.camera.exposures), {0.5})
            self.assertEqual((self.mount.gotos, self.mount.aborts, self.solver.calls), (0, 0, 0))
            self.assertTrue(all(c["zoom"] and c["wcs"] is None for c in prev.calls))
            self.assertEqual(ctl.frame["best_hfr"], 2.0)
            self.assertGreaterEqual(ctl.frame["n"], 3)
        asyncio.run(scenario())

    def test_focus_loop_works_without_mount_and_has_time_limit(self):
        async def scenario():
            self.mount.position = lambda: None       # mount off / not connected
            self.cfg["focus"]["max_minutes"] = 0.0002   # ~12 ms
            ctl = self.make_controller(FakePreviewer())
            ctl.focus()
            await self.finish(ctl)
            self.assertGreaterEqual(len(self.camera.exposures), 1)
            self.assertEqual(self.camera.exposures[0], 1.0)  # config default
            self.assertEqual(ctl.state, "idle")
            self.assertIn("limit", ctl.detail)
        asyncio.run(scenario())

    def test_focus_rejects_silly_exposure(self):
        ctl = self.make_controller(FakePreviewer())
        for bad in (0, 0.0, -1, 600, float("nan")):
            self.assertIsNotNone(ctl.focus(bad), bad)
        self.assertFalse(ctl.busy)

    def test_focus_needs_previewer(self):
        ctl = self.make_controller(previewer=None)
        self.assertIn("numpy", ctl.focus(1.0))
        self.assertFalse(ctl.busy)

    def test_stop_when_idle_is_harmless(self):
        async def scenario():
            ctl = self.make_controller()
            await ctl.stop()
            self.assertEqual(ctl.state, "idle")
            self.assertEqual(self.camera.log, [])
        asyncio.run(scenario())

    def test_stop_then_immediate_solve(self):
        """Stop, then Solve before Stop has finished: the solve must win and must not
        start exposing until the focus frame's abort is done."""
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=0.05, abort_s=0.05))
            ctl.focus(0.5)
            while ("start", 0.5) not in self.camera.log:
                await asyncio.sleep(0.01)
            stopper = asyncio.create_task(ctl.stop())
            await asyncio.sleep(0)              # stop() has cancelled the loop, awaits cleanup
            ctl.solve_here()
            await stopper
            await ctl._task
            self.assertEqual(ctl.state, "idle")
            self.assertTrue(ctl.detail.startswith("solved"), ctl.detail)
            log = self.camera.log
            aborted = log.index(("aborted", 0.5))
            solve_start = next(i for i, e in enumerate(log) if e[0] == "start" and e[1] != 0.5)
            self.assertLess(aborted, solve_start, log)
        asyncio.run(scenario())

    def test_stop_waits_for_cleanup_before_reporting(self):
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=1.0, abort_s=0.05))
            ctl.focus(0.5)
            while ("start", 0.5) not in self.camera.log:
                await asyncio.sleep(0.01)
            await ctl.stop()
            self.assertIn(("aborted", 0.5), self.camera.log)
            self.assertEqual((ctl.state, ctl.detail), ("idle", "stopped"))
            self.assertFalse(ctl.busy)
        asyncio.run(scenario())

    def test_abort_stops_mount_and_task(self):
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=1.0))
            ctl.focus(0.5)
            while ("start", 0.5) not in self.camera.log:
                await asyncio.sleep(0.01)
            await ctl.abort()
            self.assertEqual(self.mount.aborts, 1)
            self.assertEqual((ctl.state, ctl.detail), ("idle", "aborted"))
            self.assertFalse(ctl.busy)
        asyncio.run(scenario())

    def test_calibrate_redraws_without_remeasuring(self):
        async def scenario():
            prev = FakePreviewer()
            ctl = self.make_controller(prev)
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "Betelgeuse")
            await self.finish(ctl)
            self.assertEqual(ctl.state, "calibrated", ctl.detail)
            self.assertEqual([c["measure"] for c in prev.calls], [True, False])
            self.assertAlmostEqual(prev.calls[-1]["boresight"][0], TRUE_BORESIGHT[0], places=2)
            self.assertEqual(ctl.frame["stars"], 12)      # stats kept from the measuring render
            self.assertEqual(ctl.frame["exposure_s"], 2.0)
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
