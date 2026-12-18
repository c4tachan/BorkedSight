"""End-to-end simulation: misaligned guide scope + mount pointing error, no hardware."""

import asyncio
import json
import math
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from borkedsight.centering import ALIGN_MIN_STARS, ALIGN_WHOLE_SKY_MIN_STARS, Controller
from borkedsight.config import load_config
from borkedsight.devices import DeviceError
from borkedsight.coords import (alt_az, clamp_dec, j2000_to_jnow, jnow_to_j2000, lst_hours, norm_hours,
                                separation_deg)
from borkedsight.solver import SolveError, SolveResult
from borkedsight.wcs import TanWcs
from borkedsight.web import WebServer

WIDTH, HEIGHT = 1280, 960
TRUE_BORESIGHT = (905.0, 212.0)   # main scope is ~ 0.4 deg off the guide-image center
SCALE = 3.87 / 3600
ROTATION = math.radians(23.0)


def fits_bytes(width=WIDTH, height=HEIGHT, extra=()) -> bytes:
    cards = ["SIMPLE  =                    T", "BITPIX  =                   16", "NAXIS   =                    2",
             f"NAXIS1  = {width:>20}", f"NAXIS2  = {height:>20}", *extra, "END"]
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
        self.moves = []
        self.tracking = []
        self.slewing = False
        self.goto_delay = 0.0
        self.device = "Sim Mount"
        self.park = False           # None: not connected / no park control
        self.unparks = 0
        self.rates = []             # slew rates set by name
        self.connected = True
        self.observer = None        # (lat, east long)
        self.ignores_sync = False
        self.altaz = True           # False: equatorial (on a wedge)

    def truth(self):
        return norm_hours(self.belief[0] + self.error[0]), clamp_dec(self.belief[1] + self.error[1])

    def point_truly_at(self, ra, dec):
        self.belief = (norm_hours(ra - self.error[0]), dec - self.error[1])

    def position(self):
        return self.belief

    def pier_side(self):
        return self.pier

    def is_altaz(self):
        return self.altaz

    def site(self):
        return self.observer

    def is_connected(self):
        return self.connected

    def position_unset(self):
        return self.connected and self.belief == (0.0, 0.0)

    def is_slewing(self):
        return self.slewing

    async def move(self, direction, start):
        self.moves.append((direction, start))

    async def set_tracking(self, on):
        self.tracking.append(on)

    async def goto(self, ra, dec):
        self.gotos += 1
        await asyncio.sleep(self.goto_delay)
        self.belief = (ra, dec)

    async def sync(self, ra, dec):
        self.syncs += 1
        if self.ignores_sync:
            return
        truth = self.truth()
        self.belief = (ra, dec)
        self.error = (truth[0] - ra, truth[1] - dec)

    async def abort(self):
        self.aborts += 1

    def parked(self):
        return self.park

    async def unpark(self):
        self.unparks += 1
        self.park = False

    def slew_rates(self):
        return ["1x", "2x", "3x", "4x", "SLEW_MAX", "SLEWCUSTOM"]

    async def set_slew_rate_name(self, name):
        self.rates.append(name)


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
    """Returns a plate solution consistent with where the main scope truly points.

    Like ASTAP, the solution's reference pixel (CRPIX) is the image center, not the
    boresight, so the frame's rotation decides where on the sky the boresight pixel lands.
    """

    def __init__(self, mount):
        self.mount = mount
        self.calls = 0
        self.boresight_by_pier = {}
        self.rotation = lambda: ROTATION    # radians; tests can vary it by pier side or per frame
        self.last_wcs = None

    async def solve(self, path, hint):
        self.calls += 1
        ra2k, dec2k = jnow_to_j2000(*self.mount.truth())
        rot = self.rotation()
        c, s = math.cos(rot), math.sin(rot)
        cd = (-SCALE * c, SCALE * s, SCALE * s, SCALE * c)
        # Flexure: the main scope's pixel in the guide image can differ per pier side.
        bore = self.boresight_by_pier.get(self.mount.pier, TRUE_BORESIGHT)
        center = ((WIDTH + 1) / 2, (HEIGHT + 1) / 2)
        # Find the guide-image center's sky position that puts the main scope's true
        # position exactly on the boresight pixel.
        crval = [ra2k * 15, dec2k]
        for _ in range(50):
            wcs = TanWcs(*crval, *center, *cd)
            ra_h, dec = wcs.pix_to_world(*bore)
            dra_deg = ((ra2k - ra_h + 12) % 24 - 12) * 15
            if abs(dra_deg) < 1e-12 and abs(dec2k - dec) < 1e-12:
                break
            crval = [crval[0] + dra_deg, crval[1] + dec2k - dec]
        self.last_wcs = wcs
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

    def test_unpark(self):
        async def scenario():
            ctl = self.make_controller()
            self.mount.park = True
            self.assertTrue(ctl.status()["parked"])
            self.assertIsNone(await ctl.unpark())
            self.assertEqual(self.mount.unparks, 1)
            self.assertFalse(ctl.status()["parked"])
            self.assertIsNone(await ctl.unpark())         # already unparked: nothing sent
            self.assertEqual(self.mount.unparks, 1)
            self.mount.park = None
            self.assertIn("not connected", await ctl.unpark())
        asyncio.run(scenario())

    def test_center_refuses_a_target_below_the_horizon_limit(self):
        async def scenario():
            ctl = self.make_controller()
            self.cfg["mount"]["min_altitude_deg"] = 10
            self.mount.observer = (50.0, 0.0)
            ctl.target = (3.0, -80.0)        # chosen earlier; never rises at latitude 50
            gotos = self.mount.gotos
            self.assertIn("below horizon limit", ctl.center())
            self.assertIsNone(ctl._task)
            self.assertEqual(self.mount.gotos, gotos)
            self.assertIn("Centering refused", ctl.events[-1]["msg"])
        asyncio.run(scenario())

    def test_joystick(self):
        async def scenario():
            ctl = self.make_controller()
            mock.patch("borkedsight.centering.JOG_RATE_MIN_S", 0).start()
            self.addCleanup(mock.patch.stopall)
            self.assertEqual(ctl.status()["slew_rates"], ["1x", "2x", "3x", "4x", "SLEW_MAX"])
            # Small push north: slowest rate, north only.
            res = await ctl.joystick(0.0, 0.2)
            self.assertEqual((res["moving"], res["rate"]), ("n", "1x"))
            self.assertEqual(self.mount.moves, [("n", True)])
            # Same again (heartbeat): nothing re-sent.
            await ctl.joystick(0.0, 0.2)
            self.assertEqual(self.mount.moves, [("n", True)])
            # Full deflection north-west: top rate (custom excluded), both axes; N is stopped and
            # restarted, as EQMod ignores rate changes (and repeated moves) while moving.
            res = await ctl.joystick(-0.7, 0.7)
            self.assertEqual((res["moving"], res["rate"]), ("nw", "SLEW_MAX"))
            self.assertEqual(self.mount.moves[1:], [("n", False), ("n", True), ("w", True)])
            # Capped top speed.
            res = await ctl.joystick(-0.7, 0.7, top="2x")
            self.assertEqual(res["rate"], "2x")
            # Swing to due south: N/S axis reverses, W/E stops.
            self.mount.moves.clear()
            res = await ctl.joystick(0.0, -1.0, top="2x")
            self.assertEqual(res["moving"], "s")
            self.assertEqual(self.mount.moves, [("s", True), ("w", False)])
            # Let go.
            self.mount.moves.clear()
            res = await ctl.joystick(0, 0)
            self.assertEqual((res["moving"], res["ok"]), ("", True))
            self.assertEqual(self.mount.moves, [("s", False)])
            self.assertEqual(self.mount.rates, ["1x", "SLEW_MAX", "2x"])
            with self.assertRaises(ValueError):
                await ctl.joystick(float("nan"), 0)
        asyncio.run(scenario())

    def test_joystick_rate_changes_are_spaced_out(self):
        async def scenario():
            ctl = self.make_controller()
            with mock.patch("borkedsight.centering.JOG_RATE_MIN_S", 0.2):
                self.assertEqual((await ctl.joystick(0.2, 0))["rate"], "1x")
                self.assertEqual((await ctl.joystick(1.0, 0))["rate"], "1x")    # too soon: held
                self.assertEqual(self.mount.moves, [("e", True)])
                await asyncio.sleep(0.25)
                self.assertEqual((await ctl.joystick(1.0, 0))["rate"], "SLEW_MAX")  # heartbeat
                self.assertEqual(self.mount.moves, [("e", True), ("e", False), ("e", True)])
                await ctl.joystick(0, 0)
        asyncio.run(scenario())

    def test_joystick_stops_when_the_page_goes_quiet(self):
        async def scenario():
            ctl = self.make_controller()
            with mock.patch("borkedsight.centering.JOG_TIMEOUT_S", 0.2):
                await ctl.joystick(1.0, 0.0)
                self.assertEqual(self.mount.moves, [("e", True)])
                await asyncio.sleep(0.5)
            self.assertEqual(self.mount.moves, [("e", True), ("e", False)])
            self.assertIn("lost contact", ctl.events[-1]["msg"])
            self.assertEqual(ctl._jog_dirs, {})
        asyncio.run(scenario())

    def test_joystick_takes_over_from_centering(self):
        async def scenario():
            ctl = self.make_controller()
            self.mount.goto_delay = 5
            self.assertIsNone(ctl.goto(5.0, 20.0))
            await asyncio.sleep(0.05)
            await ctl.joystick(0.0, 1.0)
            await asyncio.sleep(0.05)
            self.assertFalse(ctl.busy)
            self.assertIn("stopped: joystick", ctl.detail)
            await ctl.joystick(0, 0)
        asyncio.run(scenario())

    def test_planetarium_status(self):
        async def scenario():
            ctl = self.make_controller()
            st = ctl.status()
            self.assertIsNone(st["guide_frame"])
            self.assertIsNone(st["site"])
            self.cfg["standalone"]["site"] = {"lat": 45.0, "lon": 267.0}   # east longitude, wrapped
            self.assertEqual(ctl.status()["site"], [45.0, -93.0])
            self.mount.observer = (50.0, 10.0)                           # the mount's own wins
            self.assertEqual(ctl.status()["site"], [50.0, 10.0])
            self.mount.observer = None

            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            self.assertIsNone(ctl.calibrate(star, "Betelgeuse"))   # the boresight is off-center
            await self.finish(ctl)
            self.assertIsNone(ctl.goto(4.0, 25.0))
            await self.finish(ctl)
            st = ctl.status()
            # Pointing in J2000 for the sky chart: what the app is told, precessed back.
            ra2k, dec2k = jnow_to_j2000(*ctl.reported_position())
            self.assertAlmostEqual(st["pointing_j2000"][0], ra2k, places=6)
            self.assertAlmostEqual(st["pointing_j2000"][1], dec2k, places=6)
            self.assertGreater(abs(st["pointing_j2000"][0] - st["pointing"]["ra"]), 0.01)   # precessed
            # The guide frame around the main scope: [east, north] arcminutes per corner.
            corners = st["guide_frame"]
            self.assertEqual(len(corners), 4)
            side = lambda a, b: math.dist(corners[a], corners[b])
            self.assertAlmostEqual(side(0, 1), WIDTH * 3.87 / 60, delta=0.2)
            self.assertAlmostEqual(side(1, 2), HEIGHT * 3.87 / 60, delta=0.2)
            # The guide image's center is where the boresight's offset says, turned by the
            # frame's rotation: (905, 212) is right of and above center in pixels.
            cx = sum(c[0] for c in corners) / 4
            cy = sum(c[1] for c in corners) / 4
            dx, dy = (WIDTH + 1) / 2 - TRUE_BORESIGHT[0], (HEIGHT + 1) / 2 - TRUE_BORESIGHT[1]
            c, s = math.cos(ROTATION), math.sin(ROTATION)
            # Sky offsets from the simulated CD matrix (degrees -> arcmin; xi points east). A
            # linear estimate, and the corners' mean isn't exactly the center on the sphere.
            want = ((-c * dx + s * dy) * 3.87 / 60, (s * dx + c * dy) * 3.87 / 60)
            self.assertAlmostEqual(cx, want[0], delta=0.15)
            self.assertAlmostEqual(cy, want[1], delta=0.15)
        asyncio.run(scenario())

    def test_guide_frame_turns_with_field_rotation_and_waits_for_a_new_pier_side(self):
        async def scenario():
            ctl = self.make_controller()
            self.cfg["standalone"]["site"] = {"lat": 35.0, "lon": -80.0}
            up = [10.0]                              # the zenith's position angle, as time goes on
            with mock.patch("borkedsight.centering.zenith_position_angle", lambda *a: up[0]):
                self.mount.point_truly_at(5.92, 7.41)
                self.assertIsNone(ctl.calibrate((5.92, 7.41), "Betelgeuse"))
                await self.finish(ctl)
                solved = ctl.status()["guide_frame"]
                up[0] = 40.0                         # later or elsewhere: up has turned 30 deg
                turned = ctl.status()["guide_frame"]
                self.mount.altaz = False             # an equatorial mount's camera doesn't turn
                self.assertEqual(ctl.status()["guide_frame"], solved)
                self.mount.altaz = True
                self.mount.pier = "east"             # flipped: the west side's frame is upside down
                self.assertIsNone(ctl.status()["guide_frame"])
                self.mount.pier = "west"
                ctl.clear_calibration()              # drawn around the old boresight: gone too
                self.assertIsNone(ctl.status()["guide_frame"])
            # Each corner turned 30 deg about the main scope (towards east from north), same size.
            for (e0, n0), (e1, n1) in zip(solved, turned):
                self.assertAlmostEqual(math.hypot(e1, n1), math.hypot(e0, n0), delta=0.01)
                d = math.degrees(math.atan2(e1, n1) - math.atan2(e0, n0))
                self.assertAlmostEqual((d + 180) % 360 - 180, 30, delta=0.1)
        asyncio.run(scenario())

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

    # ---- lost mount

    def lose_mount(self, belief=(0.0, 0.0)):
        """The mount believes `belief` but really points straight up at 45 N, 93 W."""
        self.mount.observer = (45.0, -93.0)
        up = (lst_hours(-93.0), 45.0)
        self.mount.belief = belief
        self.mount.error = (up[0] - belief[0], up[1] - belief[1])
        self.hints = []

        async def solve(path, hint):      # like ASTAP: a hint only finds what's near it
            self.hints.append(hint)
            if hint and separation_deg(*hint, *jnow_to_j2000(*self.mount.truth())) > 30:
                raise SolveError("No solution found")
            return await SimSolver.solve(self.solver, path, hint)
        self.solver.solve = solve

    def solve_lost(self):
        async def scenario():
            ctl = self.make_controller()
            ctl.solve_here()
            await self.finish(ctl)
            return ctl
        with mock.patch("borkedsight.centering.SYNC_VERIFY_S", 0.05):
            return asyncio.run(scenario())

    # ---- handset alignment

    def test_align_runs_the_handset_alignment_then_measures_the_offset(self):
        self.lose_mount()
        mount = self.mount
        calls = []

        async def align(method, progress, at_star):
            calls.append(method)
            progress("Center Vega Press ENTER")
            await at_star("Center Vega Press ENTER")
            progress("Alignment Successful")
            # Aligned, but only as well as the start position: 0.4 deg off in Dec.
            truth = mount.truth()
            mount.belief, mount.error = (truth[0], truth[1] + 0.4), (0.0, -0.4)
            return "Alignment Successful"
        mount.align = align

        async def scenario():
            ctl = self.make_controller()
            self.assertTrue(ctl.status()["can_align"])
            ctl.offsets["west"] = (1.0, 1.0)              # from before: meaningless afterwards
            self.assertIsNone(ctl.align())
            await self.finish(ctl)
            return ctl
        ctl = asyncio.run(scenario())
        self.assertEqual(calls, ["Easy"])
        self.assertEqual(ctl.state, "aligned")
        # 0.4 deg, plus the uncalibrated guide scope's own misalignment (TRUE_BORESIGHT)
        self.assertRegex(ctl.detail, r"handset aligned; 0\.[34]\d deg off")
        self.assertIn("west", ctl.offsets)
        self.assertNotEqual(ctl.offsets["west"], (1.0, 1.0))
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("handset: Center Vega" in m for m in msgs))
        self.assertTrue(any(m.startswith("Alignment star 1: scope at") for m in msgs))

    def _nudgeable_mount(self):
        """The handset has just slewed to where it thinks an alignment star is; nudges move
        the scope in alt/az like the real nudge_altaz. Returns (star, nudges)."""
        mount = self.mount
        mount.observer = (45.0, -93.0)
        star = (norm_hours(lst_hours(-93.0) + 1.0), 40.0)
        mount.belief = star
        mount.error = (0.15, -1.5)                           # a rough start position
        nudges = []

        async def nudge_altaz(d_alt, d_az):
            nudges.append((d_alt, d_az))
            alt, az = alt_az(*mount.truth(), *mount.observer)
            alt, az, lat = math.radians(alt + d_alt), math.radians(az + d_az), math.radians(45.0)
            dec = math.asin(math.sin(alt) * math.sin(lat) + math.cos(alt) * math.cos(lat) * math.cos(az))
            ha = math.atan2(-math.sin(az) * math.cos(alt),
                            math.cos(lat) * math.sin(alt) - math.sin(lat) * math.cos(alt) * math.cos(az))
            mount.point_truly_at(norm_hours(lst_hours(-93.0) - math.degrees(ha) / 15.0), math.degrees(dec))
            return d_alt, d_az
        mount.nudge_altaz = nudge_altaz
        return star, nudges

    def test_align_centers_each_star_with_nudges(self):
        star, nudges = self._nudgeable_mount()
        answers = []

        async def align(method, progress, at_star):
            answers.append(await at_star("Ctr. VEGA Press ENTER"))
            return "Alignment Successful"
        self.mount.align = align

        async def scenario():
            ctl = self.make_controller()
            self.assertIsNone(ctl.align())
            await self.finish(ctl)
            return ctl
        ctl = asyncio.run(scenario())
        self.assertEqual(answers, [True])                     # ENTER, not another star
        self.assertGreaterEqual(len(nudges), 1)
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any(m.startswith("Alignment star 1: the scope is 2.5") for m in msgs), msgs)
        self.assertTrue(any(m.startswith("Alignment star 1: centered") for m in msgs), msgs)

    def test_align_asks_for_another_star_when_the_solve_fails(self):
        self._nudgeable_mount()
        answers = []

        first_star = []                               # (exposures, solves) spent on it

        async def align(method, progress, at_star):
            answers.append(await at_star("Ctr. CAPELLA Press ENTER"))     # behind a tree
            first_star.append((len(self.camera.exposures), len(calls)))
            answers.append(await at_star("Ctr. VEGA Press ENTER"))
            return "Alignment Successful"
        self.mount.align = align
        real_solve, calls = self.solver.solve, []

        async def solve(path, hint):
            calls.append(hint)
            if len(calls) == 1:
                raise SolveError("No solution found!")
            return await real_solve(path, hint)
        self.solver.solve = solve

        async def scenario():
            ctl = self.make_controller()
            self.assertIsNone(ctl.align())
            await self.finish(ctl)
            return ctl
        ctl = asyncio.run(scenario())
        self.assertEqual(answers, [False, True])
        # One picture, solved near the handset's position only: no longer exposure, no
        # whole-sky search (minutes on a Pi Zero) - the handset has other stars.
        self.assertEqual(first_star, [(1, 1)])
        self.assertNotIn(None, calls[:1])
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("not solved" in m and "another star" in m for m in msgs), msgs)

    def _count_solves(self):
        real_solve, calls = self.solver.solve, []

        async def solve(path, hint):
            calls.append(hint)
            return await real_solve(path, hint)
        self.solver.solve = solve
        return calls

    def test_align_star_with_too_few_stars_is_not_solved_but_looked_for_higher(self):
        # 2026-12: the handset picked stars behind trees and houses, and each one took
        # minutes of exposures and whole-sky solves before the next star.
        star, nudges = self._nudgeable_mount()
        calls = self._count_solves()
        with mock.patch("borkedsight.centering.ALIGN_LOOK_UP_MAX_ALT", 100.0):   # the budget alone
            answers, ctl = self._align_one_star(FakePreviewer(stars=ALIGN_MIN_STARS - 1))
        self.assertEqual(answers, [False])
        # Up 1 deg first (field unknown), doubling, at most 20 deg in all: 1 + 2 + 4 + 8.
        self.assertEqual(nudges, [(1.0, 0.0), (2.0, 0.0), (4.0, 0.0), (8.0, 0.0)])
        self.assertEqual(len(calls), 1)               # only the check solve after the alignment
        self.assertEqual(len(self.camera.exposures), 5 + 1)
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any(f"only {ALIGN_MIN_STARS - 1} stars in the picture" in m
                            and "also up to 15.0 deg higher" in m and "another star" in m for m in msgs), msgs)
        # Not above 80 deg, where alt-az nudges misbehave: this star is at about 77.5, so 1 deg
        # up, but not 2 more.
        alt = alt_az(*star, *self.mount.observer)[0]
        self.assertTrue(77 < alt <= 79, alt)
        _, nudges = self._nudgeable_mount()
        self._align_one_star(FakePreviewer(stars=0))
        self.assertEqual(nudges, [(1.0, 0.0)])

    def _roof(self, scope_below_star: float, roof_below_star: float):
        """The handset thinks it's on the star, but the scope points scope_below_star deg
        lower; pictures below the roofline (roof_below_star deg under the star) are empty.
        Returns (previewer, nudges)."""
        star, nudges = self._nudgeable_mount()
        site = self.mount.observer
        self.mount.error = (0.0, 0.0)
        if scope_below_star:
            asyncio.run(self.mount.nudge_altaz(-scope_below_star, 0.0))
        truth = self.mount.truth()
        self.mount.belief = star                       # the handset still thinks it's on the star
        self.mount.error = ((truth[0] - star[0] + 12) % 24 - 12, truth[1] - star[1])
        nudges.clear()
        roof = alt_az(*star, *site)[0] - roof_below_star
        previewer = FakePreviewer()
        render = previewer.render

        async def roofed(*args, **kwargs):
            previewer.stars = 0 if alt_az(*self.mount.truth(), *site)[0] < roof else 12
            return await render(*args, **kwargs)
        previewer.render = roofed
        self.cfg["optics"].update(focal_length_mm=200, pixel_size_um=3.75)   # a 1.03 deg high field
        return previewer, nudges

    def test_align_takes_another_star_when_the_star_itself_is_behind_the_roof(self):
        # The handset points where it thinks, but the star is just under the roofline: the
        # climb finds sky, and the solve there says the star was in the empty picture.
        previewer, nudges = self._roof(0.0, -0.5)
        answers, ctl = self._align_one_star(previewer)
        self.assertEqual(answers, [False])
        self.assertEqual(len(nudges), 1)              # up once, and not back down into the roof
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("star was in the empty picture, behind something" in m for m in msgs), msgs)

    def test_align_looks_higher_when_the_scope_stopped_under_a_roof(self):
        # The rough start position left the scope 2 deg under the star, below a roofline the
        # star itself is just above.
        previewer, nudges = self._roof(2.0, 1.2)
        calls = self._count_solves()
        answers, ctl = self._align_one_star(previewer)
        self.assertEqual(answers, [True])
        self.assertAlmostEqual(nudges[0][0], 0.8 * 960 * 3.87 / 3600, places=2)   # 0.8 of the field
        self.assertEqual(nudges[0][1], 0.0)
        self.assertEqual(len(calls) - 1, len(self.camera.exposures) - 2)   # the empty picture isn't solved
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("looking 0.8 deg higher" in m for m in msgs), msgs)
        self.assertTrue(any("should be elsewhere; centering it from here" in m for m in msgs), msgs)
        self.assertTrue(any(m.startswith("Alignment star 1: centered") for m in msgs), msgs)

    def test_align_searches_the_whole_sky_only_on_a_picture_with_plenty_of_stars(self):
        # 2026-12-15: the start position was 50 deg off, beyond the hinted radii, and only the
        # whole-sky search found the scope; a 3-star picture "solved" 70 deg away.
        real_solve = self.solver.solve
        for stars, whole_sky in ((ALIGN_WHOLE_SKY_MIN_STARS - 1, False), (ALIGN_WHOLE_SKY_MIN_STARS, True)):
            self._nudgeable_mount()
            calls = []

            async def solve(path, hint):
                calls.append(hint)
                if hint is not None and len(calls) == 1:        # not near the handset's position
                    raise SolveError("No solution found!")
                return await real_solve(path, hint)
            self.solver.solve = solve
            answers, ctl = self._align_one_star(FakePreviewer(stars=stars))
            self.assertEqual(answers, [whole_sky], stars)
            self.assertEqual(calls[1] is None, whole_sky, (stars, calls))

    def test_align_distrusts_a_solve_that_jumps_away_after_a_nudge(self):
        _, nudges = self._nudgeable_mount()
        real_solve, calls = self.solver.solve, []

        async def solve(path, hint):
            calls.append(hint)
            if len(calls) == 2:                        # after the first nudge: a false match
                truth = self.mount.truth()
                self.mount.error = (self.mount.error[0] + 4.0, self.mount.error[1])
                try:
                    return await real_solve(path, hint)
                finally:
                    self.mount.point_truly_at(*truth)
            return await real_solve(path, hint)
        self.solver.solve = solve
        answers, ctl = self._align_one_star()
        self.assertEqual(answers, [False])
        self.assertEqual(len(nudges), 1)
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("a false match, so not nudging" in m for m in msgs), msgs)

    def test_align_looks_higher_by_the_field_when_astap_finds_too_few_stars(self):
        # Without numpy the stars aren't counted, and ASTAP's "Only N stars found" is the
        # empty picture: the climb still starts at about a field (from the optics), not 1 deg.
        _, nudges = self._nudgeable_mount()
        self.cfg["optics"].update(focal_length_mm=200, pixel_size_um=3.75)   # a 1.03 deg high field
        real_solve, calls = self.solver.solve, []

        async def solve(path, hint):
            calls.append(hint)
            if len(calls) <= 2:
                raise SolveError("Only 2 stars found")
            return await real_solve(path, hint)
        self.solver.solve = solve
        with mock.patch("borkedsight.centering.ALIGN_LOOK_UP_MAX_ALT", 100.0):
            self._align_one_star()
        fov = 960 * 3.75 / 200 * 206.265 / 3600
        self.assertAlmostEqual(nudges[0][0], 0.8 * fov, places=2)
        self.assertAlmostEqual(nudges[1][0], 1.6 * fov, places=2)
        self.assertNotIn(None, calls[:2])              # no whole-sky search on an empty picture

    def test_align_does_not_look_higher_without_centering(self):
        _, nudges = self._nudgeable_mount()
        self.cfg["mount"]["align_center_stars"] = False
        answers, ctl = self._align_one_star(FakePreviewer(stars=0))
        self.assertEqual(answers, [False])
        self.assertEqual(nudges, [])
        self.assertEqual(len(self.camera.exposures), 1 + 1)

    def test_align_star_with_enough_stars_is_counted_once_per_picture(self):
        _, nudges = self._nudgeable_mount()
        previewer = FakePreviewer(stars=ALIGN_MIN_STARS)
        answers, ctl = self._align_one_star(previewer)
        self.assertEqual(answers, [True])
        self.assertGreaterEqual(len(nudges), 1)
        measured = [c for c in previewer.calls if c["measure"]]
        self.assertEqual(len(measured), len(self.camera.exposures))
        self.assertIsNotNone(previewer.calls[-1]["wcs"])           # the solved frame is drawn
        self.assertEqual(ctl.frame["stars"], ALIGN_MIN_STARS)

    def _align_one_star(self, previewer=None):
        """Runs an alignment that offers one star; returns (the answer for it, controller)."""
        answers = []

        async def align(method, progress, at_star):
            answers.append(await at_star("Ctr. CAPELLA Press ENTER"))
            return "Alignment Successful"
        self.mount.align = align

        async def scenario():
            ctl = self.make_controller(previewer)
            self.assertIsNone(ctl.align())
            await self.finish(ctl)
            return ctl
        ctl = asyncio.run(scenario())
        return answers, ctl

    def test_align_does_not_take_a_star_that_stops_solving_after_a_nudge(self):
        # 2026-12-11: a nudge overshot into the trees, the next solves found no stars, and
        # ENTER taught the handset a star ~15 deg from where the scope pointed.
        _, nudges = self._nudgeable_mount()
        real_solve, calls = self.solver.solve, []

        async def solve(path, hint):
            calls.append(hint)
            if len(calls) == 1:
                return await real_solve(path, hint)
            raise SolveError("No solution found!")
        self.solver.solve = solve
        answers, ctl = self._align_one_star()
        self.assertEqual(len(nudges), 1)
        self.assertEqual(answers, [False])                    # another star, not ENTER
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("not solved after the nudge" in m and "another star" in m for m in msgs), msgs)

    def test_align_ignores_a_solve_at_the_wrong_image_scale(self):
        # ASTAP once matched an SV905C frame at half its real scale and the nudges went astray.
        _, nudges = self._nudgeable_mount()
        self.cfg["optics"].update(focal_length_mm=100, pixel_size_um=3.75)   # really ~200 mm
        answers, ctl = self._align_one_star()
        self.assertEqual(answers, [False])
        self.assertEqual(nudges, [])
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("false match" in m for m in msgs), msgs)

    def test_align_scale_check_needs_the_guide_scopes_focal_length(self):
        # Ekos fills FOCALLEN with the main scope's: no "false match" against that
        _, nudges = self._nudgeable_mount()
        self.cfg["optics"].update(focal_length_mm=None, pixel_size_um=None)
        header = (f"FOCALLEN= {1000.0:>20}", f"PIXSIZE2= {3.75:>20}")
        real = fits_bytes
        with mock.patch(f"{__name__}.fits_bytes", lambda: real(extra=header)):
            answers, ctl = self._align_one_star()
        self.assertEqual(answers, [True])
        self.assertFalse(any("false match" in e["msg"] for e in ctl.events))

    def test_align_takes_a_star_at_the_right_image_scale(self):
        _, nudges = self._nudgeable_mount()
        self.cfg["optics"].update(focal_length_mm=200, pixel_size_um=3.75)   # 3.87"/px, as solved
        answers, _ = self._align_one_star()
        self.assertEqual(answers, [True])
        self.assertGreaterEqual(len(nudges), 1)

    def test_align_asks_for_another_star_when_centering_stops_far_off(self):
        _, nudges = self._nudgeable_mount()

        async def stuck(d_alt, d_az):                         # the handset won't move
            nudges.append((d_alt, d_az))
            return 0.0, 0.0
        self.mount.nudge_altaz = stuck
        answers, ctl = self._align_one_star()
        self.assertEqual(answers, [False])                    # 2.5 deg off: not given to the handset
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("too far to tell the handset" in m for m in msgs), msgs)

    def test_align_takes_a_star_close_enough_when_centering_stops(self):
        star, _ = self._nudgeable_mount()
        self.mount.error = (0.0, -0.3)                         # 0.3 deg off; tolerance much tighter

        async def stuck(d_alt, d_az):
            return 0.0, 0.0
        self.mount.nudge_altaz = stuck
        answers, ctl = self._align_one_star()
        self.assertEqual(answers, [True])
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("taking it as it is" in m for m in msgs), msgs)

    def test_align_asks_for_another_star_when_nudges_keep_failing_far_off(self):
        self._nudgeable_mount()
        tries = []

        async def broken(d_alt, d_az):
            tries.append((d_alt, d_az))
            raise DeviceError("the handset didn't move for a nudge at MAX")
        self.mount.nudge_altaz = broken
        answers, ctl = self._align_one_star()
        self.assertEqual(answers, [False])                    # still 2.5 deg off
        self.assertEqual(len(tries), 2)                       # solved again between, then gave up
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("solving again to see where it points" in m for m in msgs), msgs)
        self.assertTrue(any("couldn't nudge" in m and "another star" in m for m in msgs), msgs)

    def test_align_judges_a_second_failed_nudge_by_where_the_scope_stopped(self):
        # A nudge that times out may have moved the scope all the same: the star close
        # before it isn't given to the handset without solving where the scope went.
        self._nudgeable_mount()
        self.mount.error = (0.0, -0.3)                         # close enough to take as it is
        working, tries = self.mount.nudge_altaz, []

        async def runaway(d_alt, d_az):
            tries.append((d_alt, d_az))
            if len(tries) == 2:                                # moved 5 deg, then no reply
                await working(0.0, 5.0)
            raise asyncio.TimeoutError()
        self.mount.nudge_altaz = runaway
        answers, ctl = self._align_one_star()
        self.assertEqual(len(tries), 2)
        self.assertEqual(answers, [False])
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any("couldn't nudge" in m and "too far" in m for m in msgs), msgs)

    def test_align_solves_again_after_a_failed_nudge_and_carries_on(self):
        star, nudges = self._nudgeable_mount()
        working = self.mount.nudge_altaz

        async def flaky(d_alt, d_az):                         # a missed reply, once
            if not nudges:
                nudges.append(None)
                raise asyncio.TimeoutError()
            return await working(d_alt, d_az)
        self.mount.nudge_altaz = flaky
        answers, ctl = self._align_one_star()
        self.assertEqual(answers, [True])
        msgs = [e["msg"] for e in ctl.events]
        self.assertTrue(any(m.startswith("Alignment star 1: centered") for m in msgs), msgs)

    def test_align_without_a_site_takes_only_a_close_star(self):
        for error, answer in (((0.15, -1.5), False), ((0.0, -0.3), True)):
            self._nudgeable_mount()
            self.mount.error = error
            self.mount.site = lambda: None
            answers, ctl = self._align_one_star()
            self.assertEqual(answers, [answer], error)
            msgs = [e["msg"] for e in ctl.events]
            self.assertTrue(any("site is unknown" in m for m in msgs), msgs)

    def test_align_does_not_nudge_an_equatorial_mount(self):
        _, nudges = self._nudgeable_mount()
        self.mount.altaz = False
        answers = []

        async def align(method, progress, at_star):
            answers.append(await at_star("Ctr. VEGA Press ENTER"))
            return "Alignment Successful"
        self.mount.align = align

        async def scenario():
            ctl = self.make_controller()
            self.assertIsNone(ctl.align())
            await self.finish(ctl)
            return ctl
        ctl = asyncio.run(scenario())
        self.assertEqual(answers, [True])
        self.assertEqual(nudges, [])
        self.assertTrue(any("equatorial" in e["msg"] for e in ctl.events))

    def test_align_that_never_starts_keeps_the_offsets(self):
        async def align(method, progress, at_star):
            raise DeviceError("no 'Two Star' in the handset menu Setup > Align")
        self.mount.align = align

        async def scenario():
            ctl = self.make_controller()
            ctl.offsets["west"] = (0.01, 0.2)
            self.assertIsNone(ctl.align("Two Star"))
            await asyncio.wait({ctl._task}, timeout=5)
            return ctl
        ctl = asyncio.run(scenario())
        self.assertEqual(ctl.offsets, {"west": (0.01, 0.2)})

    def test_arrow_press_during_an_alignment_solve_leaves_it_idle(self):
        self._nudgeable_mount()

        async def align(method, progress, at_star):
            progress("Ctr. VEGA Press ENTER")
            await at_star("Ctr. VEGA Press ENTER")
            return "Alignment Successful"
        self.mount.align = align

        async def scenario():
            ctl = self.make_controller(camera=SimCamera(delay=1.0))
            self.assertIsNone(ctl.align())
            await self._wait_exposing(ctl, "aligning")
            await ctl.manual_move("e", True)
            await ctl.manual_move("e", False)
            await asyncio.wait({ctl._task}, timeout=5)
            return ctl
        ctl = asyncio.run(scenario())
        self.assertEqual(ctl.state, "idle")
        self.assertIn("manual move", ctl.detail)

    def test_align_needs_a_serial_handset(self):
        ctl = self.make_controller()
        self.assertFalse(ctl.status()["can_align"])
        self.assertIn("lx200-serial", ctl.align())

    def test_unset_mount_is_solved_without_a_hint_and_stores_no_offset(self):
        self.lose_mount()
        ctl = self.solve_lost()
        self.assertEqual(self.hints, [None])
        self.assertEqual(ctl.offsets, {})
        self.assertEqual(self.mount.syncs, 0)            # off unless asked for
        self.assertEqual(ctl.state, "idle")
        self.assertIn("lost", ctl.detail)
        self.assertTrue(ctl.status()["position_unset"])

    def test_unset_mount_is_synced_when_enabled(self):
        self.cfg["mount"]["sync_when_lost"] = True
        self.lose_mount()
        ctl = self.solve_lost()
        self.assertIn("mount synced", ctl.detail)
        self.assertEqual(self.mount.syncs, 1)
        self.assertEqual(ctl.offsets, {})
        self.assertLess(separation_deg(*self.mount.position(), *self.mount.truth()), 1)
        self.assertEqual(self.mount.gotos, 0)

    def test_far_off_mount_falls_back_to_whole_sky_and_syncs(self):
        self.cfg["mount"]["sync_when_lost"] = True
        self.lose_mount(belief=(norm_hours(lst_hours(-93.0) + 8), 10.0))
        ctl = self.solve_lost()
        self.assertEqual([h is None for h in self.hints], [False, False, True])
        self.assertIn("mount synced", ctl.detail)
        self.assertEqual(ctl.offsets, {})

    def test_mount_that_is_only_a_bit_off_is_never_synced(self):
        self.cfg["mount"]["sync_when_lost"] = True
        ctl = self.solve_lost()
        self.assertEqual(self.mount.syncs, 0)
        self.assertIn("west", ctl.offsets)

    def test_ignored_sync_is_reported(self):
        self.cfg["mount"]["sync_when_lost"] = True
        self.lose_mount()
        self.mount.ignores_sync = True
        ctl = self.solve_lost()
        self.assertIn("ignored the sync", ctl.detail)
        self.assertEqual(ctl.offsets, {})

    def test_unbelievable_solves_are_not_synced(self):
        self.cfg["mount"]["sync_when_lost"] = True
        for why, setup in (("below the horizon", lambda: setattr(self.mount, "observer", (-45.0, 87.0))),
                           ("image scale", lambda: self.cfg["optics"].update(focal_length_mm=128, pixel_size_um=3.75)),
                           ("site is unknown", lambda: setattr(self.mount, "observer", None))):
            with self.subTest(why):
                self.cfg["optics"].update(focal_length_mm=None, pixel_size_um=None)
                self.lose_mount()
                setup()
                ctl = self.solve_lost()
                self.assertIn(why, ctl.detail)
                self.assertEqual(self.mount.syncs, 0)

    def test_unset_mount_cannot_center_or_take_an_offset_sync(self):
        self.lose_mount()

        async def scenario():
            ctl = self.make_controller()
            # On the meridian, so the horizon limit never refuses it whatever the time of day.
            target = (lst_hours(-93.0), 30.0)
            ctl.target = target
            self.assertIsNone(ctl.center())
            await self.finish(ctl)
            self.assertEqual(ctl.state, "failed")
            self.assertIn("no position", ctl.detail)
            ctl.sync_to(*target)
            self.assertEqual(ctl.offsets, {})
            self.assertEqual(self.hints, [])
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

    def test_stop_with_a_task_number_stops_only_that_task(self):
        """The web page's focus button names the loop it started: if a solve (or a goto from
        the app) has replaced that loop meanwhile, the stop mustn't cancel the new task."""
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=1.0, abort_s=0.01))
            self.assertIsNone(ctl.focus(0.5))
            loop_task = ctl.task_id
            await asyncio.sleep(0.01)                 # let each task get going
            ctl.solve_here()
            solve_task = ctl.task_id
            await asyncio.sleep(0.01)
            self.assertEqual(solve_task, loop_task + 1)
            self.assertEqual(ctl.status()["task"], solve_task)
            await ctl.stop(loop_task)                 # the loop is gone: nothing to stop
            self.assertTrue(ctl.busy)
            self.assertNotEqual(ctl.detail, "stopped")
            await ctl.stop(solve_task)
            self.assertFalse(ctl.busy)
            self.assertEqual((ctl.state, ctl.detail), ("idle", "stopped"))
        asyncio.run(scenario())

    def test_task_numbers_differ_between_runs(self):
        # A page left open across a restart mustn't be able to stop a task of the new run.
        a, b = self.make_controller(), self.make_controller()
        self.assertNotEqual(a.task_id, b.task_id)
        self.assertLess(max(a.task_id, b.task_id), 2**53)    # exact in JavaScript
        self.assertIsNone(a.status()["focus_task"])

    def test_status_names_the_focus_loop_task_only_while_it_is_current(self):
        """A task replacing a running loop shows "focusing" until the loop has cleaned up; the
        status mustn't call it the focus loop then, or the page's Stop would cancel it."""
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=1.0, abort_s=0.3))
            self.assertIsNone(ctl.status()["focus_task"])
            ctl.focus(0.5)
            loop_task = ctl.task_id
            self.assertEqual(ctl.status()["focus_task"], loop_task)   # before it even says "focusing"
            while ("start", 0.5) not in self.camera.log:
                await asyncio.sleep(0.01)
            self.assertEqual((ctl.state, ctl.status()["focus_task"]), ("focusing", loop_task))
            ctl.solve_here()                          # the loop's exposure now takes 0.3 s to abort
            await asyncio.sleep(0.05)
            st = ctl.status()
            self.assertEqual((st["state"], st["busy"]), ("focusing", True))   # the cleanup window
            self.assertEqual(st["task"], loop_task + 1)
            self.assertIsNone(st["focus_task"])
            await ctl.stop(loop_task)                 # what the page's button would send
            self.assertTrue(ctl.busy)                 # the solve goes on
            await ctl.stop()
            self.assertIsNone(ctl.status()["focus_task"])
        asyncio.run(scenario())

    def test_web_focus_reply_names_its_task_and_stop_passes_it_on(self):
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=1.0, abort_s=0.01))
            web = WebServer(ctl, mock.Mock(connected=True, messages=[], devices=lambda: []),
                            "127.0.0.1", 0, Path(self.tmp.name) / "p.jpg")

            async def call(method, path, body=None):
                status, _, payload = await web._route(method, path, json.dumps(body or {}).encode())
                return status, json.loads(payload)
            status, j = await call("POST", "/api/focus", {"exposure_s": 0.5})
            self.assertEqual((status, j["ok"], j["task"]), (200, True, ctl.task_id))
            self.assertEqual((await call("GET", "/api/status"))[1]["task"], j["task"])
            await asyncio.sleep(0.01)
            ctl.solve_here()                          # replaces the loop
            await asyncio.sleep(0.01)
            status, k = await call("POST", "/api/stop", {"task": j["task"]})
            self.assertEqual((status, k["ok"]), (200, True))
            self.assertTrue(ctl.busy)                 # the solve goes on
            await call("POST", "/api/stop", {})       # no task named: stops whatever runs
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


    # ------------------------------------------------- star-chart app arrows and Sync

    async def _wait_exposing(self, ctl, state):
        async def wait():
            while not (ctl.state == state and self.camera.log and self.camera.log[-1][0] == "start"):
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(), timeout=5)

    def test_arrow_press_stops_centering_and_goto_slew(self):
        async def scenario():
            ctl = self.make_controller(camera=SimCamera(delay=1.0))
            ctl.goto(10.14, 11.97)
            await self._wait_exposing(ctl, "centering")
            self.mount.slewing = True           # e.g. a correcting goto still under way
            gotos = self.mount.gotos
            await ctl.manual_move("e", True)
            # The mount moves at once; the exposure's cleanup doesn't hold up the arrow.
            self.assertEqual(self.mount.moves, [("e", True)])
            self.assertEqual(self.mount.aborts, 1)
            self.assertEqual(self.mount.tracking, [True])     # EQMod's abort stops tracking
            self.assertEqual(ctl.state, "idle")
            self.assertIn("manual move", ctl.detail)
            await ctl.manual_move("e", False)
            await asyncio.wait({ctl._task}, timeout=2)
            self.assertIn(("aborted", 2.0), self.camera.log)
            self.assertEqual(self.mount.gotos, gotos)   # no correction after the user took over
            self.assertEqual(self.mount.moves, [("e", True), ("e", False)])
        asyncio.run(scenario())

    def test_arrow_press_while_idle_or_focusing_just_moves(self):
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=0.05))
            await ctl.manual_move("n", True)
            await ctl.manual_move("n", False)
            self.assertEqual(ctl.state, "idle")
            ctl.focus(0.5)
            await self._wait_exposing(ctl, "focusing")
            await ctl.manual_move("w", True)
            self.assertEqual(ctl.state, "focusing")
            self.assertTrue(ctl.busy)
            self.assertEqual(self.mount.aborts, 0)
            self.assertEqual(self.mount.moves, [("n", True), ("n", False), ("w", True)])
            await ctl.stop()
        asyncio.run(scenario())

    def test_app_sync_calibrates_boresight(self):
        async def scenario():
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            await ctl.app_sync(*star)
            # The offset is applied before any solve, so the app's reticle jumps at once.
            self.assertLess(separation_deg(*ctl.reported_position(), *star) * 3600, 1)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "calibrated", ctl.detail)
            self.assertAlmostEqual(ctl.boresight.x, TRUE_BORESIGHT[0], places=2)
            self.assertAlmostEqual(ctl.boresight.y, TRUE_BORESIGHT[1], places=2)
            self.assertEqual(self.mount.syncs, 0)          # the mount's own model is untouched
        asyncio.run(scenario())

    def test_app_sync_without_calibration_is_instant(self):
        async def scenario():
            self.cfg["lx200"]["sync_calibrates"] = False
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            await ctl.app_sync(*star)
            self.assertFalse(ctl.busy)
            self.assertEqual(self.camera.log, [])
            self.assertIsNone(ctl.boresight)
            self.assertLess(separation_deg(*ctl.reported_position(), *star) * 3600, 1)
        asyncio.run(scenario())

    def test_app_sync_keeps_offset_when_solve_fails(self):
        async def scenario():
            from borkedsight.solver import SolveError

            async def bad(path, hint):
                raise SolveError("plate solve failed: clouds")
            self.solver.solve = bad
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            await ctl.app_sync(*star)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "failed")
            self.assertIn("synced, but boresight not calibrated", ctl.detail)
            self.assertIn("clouds", ctl.detail)
            self.assertIsNone(ctl.boresight)
            self.assertLess(separation_deg(*ctl.reported_position(), *star) * 3600, 1)
        asyncio.run(scenario())

    def test_app_sync_interrupts_a_goto(self):
        async def scenario():
            ctl = self.make_controller(camera=SimCamera(delay=0.2))
            ctl.goto(10.14, 11.97)
            await self._wait_exposing(ctl, "centering")
            star = (10.2, 12.3)
            self.mount.point_truly_at(*star)
            await ctl.app_sync(*star)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "calibrated", ctl.detail)
            self.assertEqual(ctl.boresight.reference, "synced star")
            self.assertAlmostEqual(ctl.boresight.x, TRUE_BORESIGHT[0], places=2)
        asyncio.run(scenario())

    def test_arrow_press_aborts_a_goto_not_yet_reported_busy(self):
        async def scenario():
            self.mount.goto_delay = 1.0          # driver hasn't set Busy yet: is_slewing() False
            ctl = self.make_controller()
            ctl.goto(10.14, 11.97)
            await asyncio.sleep(0.05)
            self.assertEqual(ctl.state, "slewing")
            self.assertTrue(ctl._goto_in_flight)
            await ctl.manual_move("n", True)
            self.assertEqual(self.mount.aborts, 1)
            self.assertEqual(self.mount.tracking, [True])
            self.assertEqual(self.mount.moves, [("n", True)])
            await asyncio.wait({ctl._task}, timeout=2)
            self.assertFalse(ctl._goto_in_flight)
            self.assertEqual(ctl.state, "idle")
        asyncio.run(scenario())

    def test_arrow_press_during_calibration_says_so(self):
        async def scenario():
            ctl = self.make_controller(camera=SimCamera(delay=1.0))
            ctl.calibrate((5.92, 7.41), "Betelgeuse")
            await self._wait_exposing(ctl, "calibrating")
            await ctl.manual_move("s", True)
            self.assertEqual(self.mount.aborts, 0)            # calibrating doesn't move the mount
            self.assertIn("calibration cancelled", ctl.detail)
            self.assertIn("Sync again", ctl.detail)
            await asyncio.wait({ctl._task}, timeout=2)
            self.assertIsNone(ctl.boresight)
        asyncio.run(scenario())

    def test_moving_only_while_goto_or_centering(self):
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=0.5))
            self.assertFalse(ctl.moving)
            ctl.goto(10.14, 11.97)
            await self._wait_exposing(ctl, "centering")
            self.assertTrue(ctl.moving)
            await ctl.stop()
            ctl.calibrate((5.92, 7.41))
            await self._wait_exposing(ctl, "calibrating")
            self.assertTrue(ctl.busy)
            self.assertFalse(ctl.moving)
            await ctl.stop()
        asyncio.run(scenario())

    def test_app_sync_during_focus_calibrates_and_says_so(self):
        async def scenario():
            ctl = self.make_controller(FakePreviewer(), SimCamera(delay=0.05))
            ctl.focus(0.5)
            await self._wait_exposing(ctl, "focusing")
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            await ctl.app_sync(*star)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "calibrated", ctl.detail)
            self.assertTrue(any("Focus loop stopped" in e["msg"] for e in ctl.events))
        asyncio.run(scenario())

    def test_recalibration_keeps_previous_and_reports_shift(self):
        async def scenario():
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "first")
            await self.finish(ctl)
            self.assertNotIn("previous", ctl.detail)
            ctl.calibrate(star, "second")
            await self.finish(ctl)
            self.assertIn("moved 0.0' from the previous calibration", ctl.detail)
            prev = Path(self.tmp.name) / "calibration.prev.json"
            self.assertIn('"reference": "first"', prev.read_text())
        asyncio.run(scenario())

    def test_calibration_per_pier_side(self):
        """Flexure moves the main scope's pixel across a meridian flip: each side keeps its own."""
        flexed = (TRUE_BORESIGHT[0] + 40, TRUE_BORESIGHT[1] - 25)   # ~3' shift on pier east
        self.solver.boresight_by_pier["east"] = flexed

        async def scenario():
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "west star")
            await self.finish(ctl)
            self.assertIn("for pier west", ctl.detail)
            self.assertIn("serves the other side of the meridian too", ctl.detail)

            # Flip: the east side borrows the west calibration until calibrated itself...
            self.mount.pier = "east"
            self.assertEqual(ctl.boresight.pier, "west")
            self.assertTrue(ctl.status()["boresight"]["borrowed"])
            # ...which misses by the flexure.
            target = (10.14, 11.97)
            ctl.goto(*target)
            await self.finish(ctl)
            miss = separation_deg(*self.mount.truth(), *target) * 3600
            self.assertAlmostEqual(miss, math.hypot(40, 25) * 3.87, delta=30)

            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "east star")
            await self.finish(ctl)
            self.assertEqual(ctl.state, "calibrated", ctl.detail)
            self.assertNotIn("previous", ctl.detail)
            self.assertRegex(ctl.detail, r"\d+\.\d' from the other pier side's")
            self.assertAlmostEqual(ctl.boresight.x, flexed[0], places=2)
            self.assertFalse(ctl.status()["boresight"]["borrowed"])

            ctl.goto(*target)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered", ctl.detail)
            self.assertLess(separation_deg(*self.mount.truth(), *target) * 3600, ctl.tolerance_arcsec)

            # Back on the west side, its own calibration is untouched.
            self.mount.pier = "west"
            self.assertAlmostEqual(ctl.boresight.x, TRUE_BORESIGHT[0], places=2)
            # Both survive a restart.
            again = self.make_controller()
            self.assertEqual(sorted(again.boresights), ["east", "west"])

            ctl.clear_calibration()
            self.assertIsNone(ctl.boresight)
            self.assertFalse((Path(self.tmp.name) / "calibration.json").exists())
        asyncio.run(scenario())

    def _main_scope_from_guide_center(self) -> tuple[float, float]:
        """Where the main scope points relative to the last guide image's center, as
        (east, north) arcminutes on the sky."""
        w = self.solver.last_wcs
        ra_h, dec = self.mount.truth()
        ra0, dec0 = j2000_to_jnow(*w.pix_to_world(w.crpix1, w.crpix2))   # JNow, like truth()
        east = ((ra_h - ra0 + 12) % 24 - 12) * 15 * math.cos(math.radians(dec)) * 60
        return east, (dec - dec0) * 60

    def test_frame_rotation_across_a_meridian_flip(self):
        """Rigid scopes: one calibration serves both pier sides, but after the flip the frame
        is turned 180 deg, so the main scope sits on the opposite side of the guide-image
        center on the sky. Centering must still converge."""
        self.solver.rotation = lambda: ROTATION + (math.pi if self.mount.pier == "east" else 0.0)

        async def scenario():
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "west star")
            await self.finish(ctl)
            self.assertAlmostEqual(ctl.boresight.x, TRUE_BORESIGHT[0], places=2)
            self.assertAlmostEqual(ctl.boresight.y, TRUE_BORESIGHT[1], places=2)
            west = self._main_scope_from_guide_center()

            # Flip. The mount's pointing error differs on the other side too.
            self.mount.pier = "east"
            self.mount.error = (-0.03, 0.5)
            self.assertTrue(ctl.status()["boresight"]["borrowed"])
            target = (10.14, 11.97)
            ctl.goto(*target)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered", ctl.detail)
            self.assertLess(separation_deg(*self.mount.truth(), *target) * 3600, ctl.tolerance_arcsec)

            # The simulation really turned the sky: the main scope's direction from the guide
            # center reversed (about 0.4 deg each way).
            east = self._main_scope_from_guide_center()
            cos = (west[0] * east[0] + west[1] * east[1]) / (math.hypot(*west) * math.hypot(*east))
            self.assertLess(cos, -0.99)
            self.assertGreater(math.hypot(*east), 20)
        asyncio.run(scenario())

    def test_field_rotation_between_frames(self):
        """Alt/az: the field turns a little in every frame; each solve carries its own rotation."""
        frames = iter(range(1000))
        self.solver.rotation = lambda: ROTATION + math.radians(25.0 * next(frames))

        async def scenario():
            ctl = self.make_controller()
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "star")
            await self.finish(ctl)
            target = (10.14, 11.97)
            self.mount.error = (0.04, -0.6)
            ctl.goto(*target)
            await self.finish(ctl)
            self.assertEqual(ctl.state, "centered", ctl.detail)
            self.assertLess(separation_deg(*self.mount.truth(), *target) * 3600, ctl.tolerance_arcsec)
            self.assertGreaterEqual(self.solver.calls, 3)     # several frames, each turned further
        asyncio.run(scenario())

    def test_legacy_single_calibration_file_is_used_on_both_sides(self):
        (Path(self.tmp.name) / "calibration.json").write_text(
            '{"x": 534.2, "y": 1014.9, "width": 1280, "height": 960, "created": 1.0, "reference": "old"}')
        ctl = self.make_controller()
        self.assertEqual(ctl.boresight.reference, "old")
        self.mount.pier = "east"
        self.assertEqual(ctl.boresight.reference, "old")

        async def scenario():
            star = (5.92, 7.41)
            self.mount.point_truly_at(*star)
            ctl.calibrate(star, "new east")
            await self.finish(ctl)
            self.assertEqual(ctl.boresight.reference, "new east")
            self.mount.pier = "west"           # borrows the newest calibration, not the old one
            self.assertEqual(ctl.boresight.reference, "new east")
            prev = (Path(self.tmp.name) / "calibration.prev.json").read_text()
            self.assertIn('"reference": "old"', prev)
        asyncio.run(scenario())

if __name__ == "__main__":
    unittest.main()
