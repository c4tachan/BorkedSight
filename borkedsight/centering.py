"""The goto -> expose -> solve -> correct loop, plus guide-scope boresight calibration.

Boresight calibration
---------------------
The guide scope and main scope are never perfectly parallel. Instead of an RA/Dec
offset (which rotates with the sky and flips at the meridian) we store the *pixel*
in the guide-camera image that the main scope is looking at. Every solve then
answers "where is the main scope pointing?" by evaluating the plate solution at
that pixel.

For rigid scopes that pixel is the same on both sides of the meridian, so one
calibration does. Flexure can move it: after a flip gravity pulls the other way, so
guide-scope rings, the focuser/diagonal or a moving primary mirror can shift the main
scope relative to the guide scope. So each pier side can keep its own calibration, and
a side that hasn't been calibrated borrows the most recent one from the other side.

A sky-fixed error in the calibration's reference, such as the app's coordinates read in
the wrong epoch (lx200.epoch), cancels out on the side it was made on but doubles after
a flip, because the guide camera turns 180 degrees on the sky. A large miss after a flip
(tens of arcminutes) is that, not flexure.

Pointing offsets
----------------
In the default "offset" mode we never sync the mount. We remember, per pier side,
the difference between where the mount *thinks* it points and where the solve
says the main scope *actually* points, and apply it to gotos and to the position
reported to the star-chart app. That keeps EQMod's alignment model clean.

The exception is a lost mount: one reporting exactly 0,0 (an unaligned Autostar), or so far
off that only a whole-sky search solves. An offset of tens of degrees would be nonsense for
gotos, so "solve here" never stores one; with mount.sync_when_lost it syncs the mount instead.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from .coords import (alt_az, clamp_dec, format_dec, format_ra, j2000_to_jnow, jnow_to_j2000,
                     norm_hours, separation_deg, wrap_hours, zenith_position_angle)
from .solver import SolveError, image_fov_deg, says_too_few_stars
from .wcs import TanWcs, read_fits_header_bytes

log = logging.getLogger(__name__)

# How long Stop/Abort/a new command waits for the previous task to clean up (it aborts
# its own camera exposure on the way out, which can take a second or two).
CLEANUP_TIMEOUT_S = 10.0

# Web joystick. The page resends its position every 250 ms while a thumb is down; if that
# stops (Wi-Fi drop, phone locked) the mount is stopped after JOG_TIMEOUT_S.
JOG_TIMEOUT_S = 1.5
JOG_DEAD_ZONE = 0.15      # stick deflection (0..1) below which nothing moves
JOG_AXIS_SHARE = 0.4      # an axis moves if its share of the deflection is at least this (diagonals)
# EQMod ignores a new slew rate (and a repeated "move") while an axis is moving, so a rate
# change means stopping and restarting the axis; don't do that more often than this.
JOG_RATE_MIN_S = 0.4

# Syncing a lost mount: how long it may take to show the new position, how close that must
# be, and how far the solved image scale may be from the configured optics.
SYNC_VERIFY_S = 6.0
SYNC_VERIFY_DEG = 1.0
SYNC_SCALE_TOLERANCE = 0.1
# Handset alignment: a solve whose image scale is this far off the configured optics is a
# false match (ASTAP once matched at half scale), and a star still this far off when the
# centering gives up isn't given to the handset: another star is asked for instead.
ALIGN_SCALE_TOLERANCE = 0.25
ALIGN_ACCEPT_DEG = 1.0
# An alignment star costs one picture: if it shows fewer stars than this (counted with numpy,
# before solving), the scope is looking at trees, a roof or cloud and the handset is asked for
# another star at once. Nor does a failed solve there get a longer exposure or a whole-sky
# search (minutes on a Pi Zero): the handset has other stars.
ALIGN_MIN_STARS = 5
# A whole-sky search finds the scope when the start position was far off (2026-12-15: 50 deg,
# beyond the hinted radii), but on a sparse picture it can "solve" anywhere (that night a
# 3-star frame gave a match 70 deg off, and the scope was nudged 81 deg). At an alignment star
# it's tried only on a picture with at least this many stars (counted with numpy).
ALIGN_WHOLE_SKY_MIN_STARS = 15
# A nudge brings the star closer: a solve after it that has the scope this much further off
# (deg, and twice as far as before) is a false match, not where the scope went.
ALIGN_JUMP_DEG = 5.0
# A rough start position (tube not quite level, not quite facing north) can leave the scope
# short of the star, under a roofline the star itself is above. So an empty picture isn't the
# end of a star: the scope climbs (only up: obstructions and the ground are below) in steps
# that double, starting at about a field of view (1 deg if the field is unknown, clamped to
# ALIGN_LOOK_UP_STEP_DEG), up to ALIGN_LOOK_UP_DEG in all, until a picture solves. That solve
# says how far the handset's idea of where it points is off. If less than half a field, the star
# was in the empty picture, so it's behind something: another star. Otherwise it's centered
# from there.
ALIGN_LOOK_UP_DEG = 20.0
ALIGN_LOOK_UP_STEP_DEG = (0.5, 2.0)
ALIGN_LOOK_UP_MAX_ALT = 80.0        # no higher than this: near the zenith alt-az nudges misbehave
ALIGN_HIDDEN_DEG = 0.5              # "half a field" when the field is unknown


class TooFewStars(SolveError):
    """The picture shows (almost) no stars: something is in the way, or cloud."""

    def __init__(self, message: str, fov_deg: float | None = None):
        super().__init__(message)
        self.fov_deg = fov_deg


UNSET_HELP = "the mount reports no position (RA 0, Dec 0): align it, or use Solve here"

# Goto labels that say where a target came from, not what it is: star-chart apps send only
# coordinates, and so does the control page's Goto. The planetarium sends the object's name.
APP_TARGET = "app target"
MANUAL_TARGET = "manual"
UNNAMED_TARGETS = ("", APP_TARGET, MANUAL_TARGET)


@dataclass
class Boresight:
    x: float
    y: float
    width: int
    height: int
    created: float
    reference: str = ""
    pier: str = ""        # pier side it was measured on ("east"/"west"; "" if unknown)

    def scaled(self, width: int, height: int) -> tuple[float, float]:
        """Boresight pixel for an image of a different size (e.g. binning changed)."""
        if (width, height) == (self.width, self.height):
            return self.x, self.y
        sx, sy = width / self.width, height / self.height
        return (self.x - 0.5) * sx + 0.5, (self.y - 0.5) * sy + 0.5


@dataclass
class Measurement:
    actual: tuple[float, float]      # main-scope pointing, JNow
    mount: tuple[float, float]       # mount's own belief at exposure time, JNow
    wcs: TanWcs
    width: int
    height: int
    boresight_px: tuple[float, float]
    solve_s: float
    path: Path
    fits: bytes = b""
    exposure_s: float = 0.0
    lost: bool = False               # solved without the mount's help; no offset stored


class Controller:
    def __init__(self, mount, camera, solver, cfg: dict, data_dir: Path, previewer=None):
        self.mount, self.camera, self.solver = mount, camera, solver
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.previewer = previewer
        self.state = "idle"
        self.detail = ""
        self.state_time = time.monotonic()  # when state and detail were last set
        self.phase = ""                     # step within the state, e.g. "exposing" (status screen)
        self.step = (0, 0)                  # centering iteration: (current, maximum)
        self.error_arcsec: float | None = None   # distance from the target at the last centering solve
        self.target: tuple[float, float] | None = None   # JNow
        self.target_label = ""          # its name, or where it came from (APP_TARGET...)
        self.offsets: dict[str, tuple[float, float]] = {}  # pier side -> (dRA h, dDec deg)
        self.last: dict | None = None
        # pier key -> (guide frame corners around the boresight, zenith position angle then)
        self.guide_frames: dict[str, tuple[list, float | None]] = {}
        self.frame: dict | None = None     # last guide frame (solved or not): stats for the page
        self.events: deque = deque(maxlen=200)
        self._task: asyncio.Task | None = None
        # Number of the latest task started (web page: which one runs). Each run starts from a
        # random point, so a page left open across a restart can't name a task of the new run
        # (the clock is no use: a Pi without RTC can come back earlier than it went down).
        self.task_id = random.randrange(1, 2**40)
        self._focus_task_id = 0           # task_id of the latest focus loop
        self._goto_in_flight = False      # a goto sent by us that may not show as Busy yet
        self._last_motion = 0.0           # monotonic time of the last manual move / aborted slew
        self._jog_dirs: dict[str, str] = {}   # web joystick: axis ("ns"/"we") -> direction moving
        self._jog_rate: str | None = None     # slew rate the joystick last set
        self._jog_rate_t = 0.0                # ... and when
        self._jog_deadline = 0.0
        self._jog_lock = asyncio.Lock()
        self._jog_task: asyncio.Task | None = None
        self._calib_path = self.data_dir / "calibration.json"
        self.boresights: dict[str, Boresight] = self._load_boresights()   # pier key -> calibration

    # ------------------------------------------------------------- settings

    @property
    def mode(self) -> str:
        return self.cfg["mount"].get("correction_mode", "offset")

    @property
    def tolerance_arcsec(self) -> float:
        return float(self.cfg["centering"].get("tolerance_arcsec", 45))

    # ------------------------------------------------------------- reporting

    def event(self, msg: str, level=logging.INFO) -> None:
        log.log(level, msg)
        self.events.append({"t": time.time(), "msg": msg})

    def _set(self, state: str, detail: str = "", phase: str = "") -> None:
        self.state, self.detail, self.phase = state, detail, phase
        self.state_time = time.monotonic()
        self.event(f"[{state}] {detail}" if detail else f"[{state}]")

    def pier_key(self) -> str:
        return self.mount.pier_side() or "any"

    def current_offset(self) -> tuple[float, float]:
        return self.offsets.get(self.pier_key(), (0.0, 0.0))

    @property
    def boresight(self) -> Boresight | None:
        """The calibration in use on the current pier side: its own if it has one, else
        the most recent one from the other side (better than the image center)."""
        own = self.boresights.get(self.pier_key())
        if own is not None:
            return own
        return max(self.boresights.values(), key=lambda b: b.created, default=None)

    def _boresight_status(self) -> dict | None:
        b = self.boresight
        if b is None:
            return None
        return asdict(b) | {"borrowed": self.boresights.get(self.pier_key()) is not b}

    def reported_position(self) -> tuple[float, float] | None:
        """Best estimate of where the main scope points (JNow) - what the star-chart app shows."""
        pos = self.mount.position()
        if pos is None or pos[0] is None:
            return None
        dra, ddec = self.current_offset()
        return norm_hours(pos[0] + dra), clamp_dec(pos[1] + ddec)

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def jogging(self) -> bool:
        """The web joystick is moving the mount."""
        return bool(self._jog_dirs)

    @property
    def last_motion(self) -> float:
        """Monotonic time of the last manual move (or of a goto stopped by one)."""
        return self._last_motion

    @property
    def moving(self) -> bool:
        """A goto or centering is under way: what the app's "slewing?" query (:D#) reports.
        Calibrating, solving and focusing don't move the mount, so they don't count."""
        return self.busy and self.state in ("slewing", "centering", "aligning")

    def status(self) -> dict:
        rep = self.reported_position()
        mpos = self.mount.position()
        return {
            "state": self.state,
            "detail": self.detail,
            "busy": self.busy,
            "task": self.task_id,
            # The focus loop's task number while the current task is one. Not from the state:
            # a task that replaces a running loop shows "focusing" until the loop has cleaned up.
            "focus_task": self.task_id if self.busy and self._focus_task_id == self.task_id else None,
            "mode": self.mode,
            "target": _fmt(self.target) | {"label": self.target_label} if self.target else None,
            "pointing": _fmt(rep) if rep else None,
            "mount_raw": _fmt(mpos) if mpos and mpos[0] is not None else None,
            "pier_side": self.mount.pier_side(),
            "position_unset": self.mount.position_unset(),
            "sync_when_lost": bool(self.cfg["mount"].get("sync_when_lost")),
            "can_align": self.can_align,
            "align_method": self.cfg["mount"].get("align_method", "Easy"),
            "parked": self.mount.parked(),
            "slew_rates": [n for n in self.mount.slew_rates() if "CUSTOM" not in n.upper()],
            "offsets_arcmin": {k: [round(v[0] * 15 * 60, 2), round(v[1] * 60, 2)]
                               for k, v in self.offsets.items()},
            "boresight": self._boresight_status(),
            "boresights": {k: asdict(v) for k, v in self.boresights.items()},
            "last": self.last,
            "pointing_j2000": list(jnow_to_j2000(*rep)) if rep else None,
            "site": self.site(),
            "guide_frame": self._guide_frame(rep),
            "frame": self.frame,
            "preview": self.previewer is not None,
            "events": list(self.events)[-40:],
        }

    def _guide_frame(self, pointing) -> list | None:
        """The guide camera's field around the main scope, [east, north] arcminutes per corner,
        from the last solve on this pier side. None until there's been one on it: after a
        meridian flip the other side's is turned half round. On an alt-az mount the camera
        keeps its angle to the vertical, so the field turns on the sky (field rotation) by as
        much as the zenith's direction has moved since that solve, here or after a slew."""
        frame = self.guide_frames.get(self.pier_key())
        if not frame:
            return None
        corners, up = frame
        site = self.site()
        if up is None or not pointing or not site or not self.mount.is_altaz():
            return corners
        turn = math.radians(zenith_position_angle(*pointing, *site) - up)
        c, s = math.cos(turn), math.sin(turn)
        return [[round(e * c + n * s, 3), round(n * c - e * s, 3)] for e, n in corners]

    def site(self) -> list[float] | None:
        """[latitude, east longitude] in degrees: the mount's, else standalone.site."""
        site = self.mount.site()
        if site is None:
            fixed = self.cfg["standalone"].get("site")
            if isinstance(fixed, dict) and "lat" in fixed and "lon" in fixed:
                site = (float(fixed["lat"]), (float(fixed["lon"]) + 180.0) % 360.0 - 180.0)
        return list(site) if site else None

    # ------------------------------------------------------------- commands

    def check_reachable(self, ra: float, dec: float) -> str | None:
        min_alt = self.cfg["mount"].get("min_altitude_deg")
        site = self.mount.site()
        if min_alt is None or site is None:
            return None
        alt, _ = alt_az(ra, dec, site[0], site[1])
        if alt < float(min_alt):
            return f"Object below horizon limit (alt {alt:.1f} deg)"
        return None

    @property
    def target_name(self) -> str:
        """The target's name if it has one (from the planetarium), else ""."""
        return "" if self.target is None or self.target_label in UNNAMED_TARGETS else self.target_label

    def goto(self, ra: float, dec: float, label: str = "", center: bool | None = None) -> str | None:
        """Start goto (+ centering). Returns an error string, or None if started."""
        pos = self.mount.position()
        if pos is None or pos[0] is None:
            return "Mount not connected"
        err = self.check_reachable(ra, dec)
        if err:
            self.event(f"Goto refused: {err}", logging.WARNING)
            return err
        if self.mount.position_unset():
            self.event(f"Goto may miss: {UNSET_HELP}", logging.WARNING)
        self.target = (norm_hours(ra), clamp_dec(dec))
        self.target_label = label
        if center is None:
            center = bool(self.cfg["centering"].get("auto_center", True))
        self._start(self._goto_and_center(self.target, center))
        return None

    def center(self) -> str | None:
        if not self.target:
            return "no target set"
        # The target may have been chosen long ago and be below the horizon limit by now,
        # and centering makes correction slews to it.
        err = self.check_reachable(*self.target)
        if err:
            self.event(f"Centering refused: {err}", logging.WARNING)
            return err
        self._start(self._center_loop(self.target))
        return None

    def solve_here(self) -> None:
        self._start(self._solve_here())

    @property
    def can_align(self) -> bool:
        """The mount can run the handset's own alignment (a handset on a serial port)."""
        return callable(getattr(self.mount, "align", None))

    def align(self, method: str | None = None) -> str | None:
        """Run the handset's alignment (it picks the stars and slews to them), then solve once
        so our corrections start from where the scope really points. Returns an error string,
        or None if started."""
        if not self.can_align:
            return "automatic alignment needs the handset on a serial port (mount.driver \"lx200-serial\")"
        if not self.mount.is_connected():
            return "Mount not connected"
        self._start(self._align(method or self.cfg["mount"].get("align_method", "Easy")))
        return None

    def focus(self, exposure_s: float | None = None) -> str | None:
        """Loop short exposures (no solving, no mount moves) with a live preview until stop()."""
        if self.previewer is None:
            return "Focus mode needs numpy and Pillow on the StellarMate (see README)"
        exp = float(self.cfg["focus"].get("exposure_s", 1.0) if exposure_s is None else exposure_s)
        if not 0 < exp <= 60:      # also rejects NaN
            return "exposure must be more than 0 and at most 60 s"
        self._start(self._focus_loop(exp))
        self._focus_task_id = self.task_id
        return None

    async def stop(self, task_id: int | None = None) -> None:
        """Stop the current task (focus loop, centering...) without touching the mount.
        With task_id, only if that task is still the current one: a page that meant to stop
        its focus loop mustn't stop a goto that has replaced it."""
        task = self._task
        if task is None or task.done() or (task_id is not None and task_id != self.task_id):
            return
        _cancel(task)
        await asyncio.wait({task}, timeout=CLEANUP_TIMEOUT_S)   # it aborts its own exposure
        if self._task is task:     # don't clobber a command started in the meantime
            self._set("idle", "stopped")

    def calibrate(self, ref: tuple[float, float] | None = None, label: str = "") -> str | None:
        """Main scope is centered on `ref` (JNow) - or on the current target if not given."""
        ref = ref or self.target
        if not ref:
            return "nothing to calibrate against: goto a star first, or pass coordinates"
        self._start(self._calibrate(ref, label or self.target_label))
        return None

    async def manual_move(self, direction: str, start: bool) -> None:
        """The app's arrow buttons (LX200 :Mn# .. :Qw#).

        Pressing one means the user has taken over, so it stops any goto, centering,
        calibration or solve in progress: a loop correcting toward the target (or an
        exposure taken while the mount moves) would only fight them. The focus loop keeps
        running; nudging a star into view while focusing is normal.
        """
        if start:
            await self._take_over("manual move")
        self._last_motion = time.monotonic()
        await self.mount.move(direction, start)

    async def joystick(self, x: float, y: float, top: str | None = None) -> dict:
        """The web page's analog stick: x east(+)/west(-), y north(+)/south(-), each -1..1.

        Deflection picks the slew rate from the driver's list (slowest near the centre, up to
        `top`); direction picks which axes move, so diagonals move both. (0, 0) stops. Call it
        repeatedly while the thumb is down: if calls stop for JOG_TIMEOUT_S, the mount stops.
        Returns {"ok", "error", "moving", "rate"}.
        """
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("joystick x/y must be numbers")
        x, y = max(-1.0, min(1.0, x)), max(-1.0, min(1.0, y))
        r = min(1.0, math.hypot(x, y))
        want: dict[str, str] = {}
        if r >= JOG_DEAD_ZONE:
            if abs(y) >= JOG_AXIS_SHARE * r:
                want["ns"] = "n" if y > 0 else "s"
            if abs(x) >= JOG_AXIS_SHARE * r:
                want["we"] = "e" if x > 0 else "w"
        async with self._jog_lock:
            if want and (self.mount.position() is None or self.mount.position()[0] is None):
                want = {}
                err = "Mount not connected"
            else:
                err = None
            rate = None
            rates = [n for n in self.mount.slew_rates() if "CUSTOM" not in n.upper()]
            if want and rates:
                hi = rates.index(top) if top in rates else len(rates) - 1
                band = (r - JOG_DEAD_ZONE) / (1.0 - JOG_DEAD_ZONE)
                rate = rates[min(hi, int(band * (hi + 1)))]
            if want and not self._jog_dirs:
                await self._take_over("joystick")
            now = time.monotonic()
            rate_changed = rate is not None and rate != self._jog_rate
            if rate_changed and self._jog_dirs and now - self._jog_rate_t < JOG_RATE_MIN_S:
                rate, rate_changed = self._jog_rate, False   # later: the heartbeat brings it back
            if rate_changed:
                await self.mount.set_slew_rate_name(rate)
                self._jog_rate, self._jog_rate_t = rate, now
            for axis in ("ns", "we"):
                old, new = self._jog_dirs.get(axis), want.get(axis)
                if new and new == old and rate_changed:
                    await self.mount.move(old, False)      # restart to pick up the new rate
                    await self.mount.move(new, True)
                elif new and new != old:
                    await self.mount.move(new, True)
                elif old and not new:
                    await self.mount.move(old, False)
            if self._jog_dirs or want:
                self._last_motion = time.monotonic()
            self._jog_dirs = want
            if not want:
                self._jog_rate = None      # re-send next time, in case something else changed it
            self._jog_deadline = time.monotonic() + JOG_TIMEOUT_S
            if want and (self._jog_task is None or self._jog_task.done()):
                self._jog_task = asyncio.create_task(self._jog_watchdog())
        return {"ok": err is None, "error": err, "rate": rate,
                "moving": "".join(want.get(a, "") for a in ("ns", "we"))}

    async def _jog_watchdog(self) -> None:
        while self._jog_dirs:
            await asyncio.sleep(0.1)
            if self._jog_dirs and time.monotonic() > self._jog_deadline:
                self.event("Joystick: lost contact with the web page; stopping the mount", logging.WARNING)
                await self.jog_stop()

    async def jog_stop(self) -> None:
        async with self._jog_lock:
            dirs, self._jog_dirs, self._jog_rate = self._jog_dirs, {}, None
            try:
                for d in dirs.values():
                    await self.mount.move(d, False)
            except Exception as e:
                log.warning("Joystick stop failed (%s); aborting", e)
                await self.mount.abort()
            if dirs:
                self._last_motion = time.monotonic()

    async def app_sync(self, ra: float, dec: float) -> None:
        """The app's Sync (LX200 :CM#): the user has (ra, dec) JNow centered in the main scope.

        The LX200 session also calls sync_to() before replying, so a position query in the
        same packet already sees the new offset. This stops any goto/centering, (re)applies
        the sync (a stopped task may have moved the mount since) and, unless
        lx200.sync_calibrates is off, solves a guide frame to calibrate the boresight
        against the same star. If that solve fails, the sync still stands.
        """
        await self._take_over("sync")
        self.sync_to(ra, dec, announce=False)
        if self.cfg["lx200"].get("sync_calibrates", True):
            if self.busy and self.state == "focusing":
                self.event("Focus loop stopped to calibrate on the synced star")
            self._start(self._sync_calibrate((ra, dec)))

    def sync_to(self, ra: float, dec: float, announce: bool = True) -> None:
        """Declare that the main scope points at (ra, dec) JNow, without a solve."""
        pos = self.mount.position()
        if pos is None or pos[0] is None:
            return
        if self.mount.position_unset():
            if announce:
                self.event(f"Sync ignored: {UNSET_HELP}", logging.WARNING)
            return
        self.offsets[self.pier_key()] = (wrap_hours(ra - pos[0]), dec - pos[1])
        if announce:
            self.event(f"Manual sync to {format_ra(ra)} {format_dec(dec)}")

    def clear_offsets(self) -> None:
        self.offsets.clear()
        self.event("Pointing offsets cleared")

    def clear_calibration(self) -> None:
        self.boresights.clear()
        self.guide_frames.clear()       # drawn around the old boresight: none until the next solve
        self._calib_path.unlink(missing_ok=True)
        self.event("Boresight calibrations cleared, both pier sides (using image center)")

    async def unpark(self) -> str | None:
        """Unpark the mount (normally Ekos's job). Returns an error string, or None."""
        parked = self.mount.parked()
        if parked is None:
            return "Mount not connected (or its driver can't park)"
        if not parked:
            self.event("Mount is already unparked")
            return None
        try:
            await self.mount.unpark()
        except Exception as e:         # DeviceError, or the INDI connection dropping
            self.event(f"Unpark failed: {e}", logging.WARNING)
            return str(e)
        self.event("Mount unparked")
        return None

    async def abort(self) -> None:
        self._jog_dirs, self._jog_rate = {}, None    # the mount abort below stops it too
        task = self._task
        _cancel(task)
        try:
            await self.mount.abort()       # first: stopping the mount must never wait
        finally:
            if task is not None:
                await asyncio.wait({task}, timeout=CLEANUP_TIMEOUT_S)
            if self._task is task:
                self._set("idle", "aborted")

    # ------------------------------------------------------------- tasks

    async def _take_over(self, why: str) -> bool:
        """Hand control to the user: stop the current task (except focusing) and any goto
        it started. Returns True if a task was stopped.

        Doesn't wait for the task's camera cleanup: the LX200 link handles commands one at
        a time, and the arrow's release (:Qn#) must not queue behind a camera abort.
        """
        task = self._task
        if task is None or task.done() or self.state == "focusing":
            return False
        was, goto_sent = self.state, self._goto_in_flight
        _cancel(task)
        # A goto we just sent may not show as Busy yet, so don't rely on is_slewing() alone.
        if goto_sent or self.mount.is_slewing():
            await self.mount.abort()
            await self.mount.set_tracking(True)    # EQMod's abort stops tracking too
            self._last_motion = time.monotonic()
        if self._task is task:
            if was == "calibrating":
                self._set("idle", f"calibration cancelled ({why}): center the star, then Sync again")
            else:
                self._set("idle", f"{was} stopped: {why}")
        return True

    async def _mount_goto(self, ra: float, dec: float) -> None:
        self._goto_in_flight = True
        try:
            await self.mount.goto(ra, dec)
        finally:
            self._goto_in_flight = False

    async def _sync_calibrate(self, ref: tuple[float, float]) -> None:
        # Settle only if the mount moved recently (arrow nudges just before Sync).
        wait = float(self.cfg["mount"].get("settle_s", 2.0)) - (time.monotonic() - self._last_motion)
        if wait > 0:
            self._set("calibrating", "letting the mount settle after moving", "settling")
            await asyncio.sleep(wait)
        try:
            await self._calibrate(ref, "synced star")
        except SolveError as e:
            self._set("failed", f"synced, but boresight not calibrated: {e}")

    def _start(self, coro) -> None:
        prev = self._task if self.busy else None
        _cancel(prev)
        self.task_id += 1
        self._task = asyncio.create_task(self._guard(coro, prev))

    async def _guard(self, coro, prev: asyncio.Task | None = None) -> None:
        if prev is not None:
            # Let the cancelled task finish cleaning up first, so its camera abort can't
            # hit this task's exposure.
            try:
                await asyncio.wait({prev}, timeout=CLEANUP_TIMEOUT_S)
            except asyncio.CancelledError:
                coro.close()
                return
        try:
            await coro
        except asyncio.CancelledError:
            pass
        except (SolveError, RuntimeError, OSError, ValueError, asyncio.TimeoutError) as e:
            self._set("failed", str(e) or type(e).__name__)
        except Exception as e:  # keep the daemon alive no matter what
            log.exception("task crashed")
            self._set("failed", f"internal error: {e}")

    async def _goto_and_center(self, target: tuple[float, float], center: bool) -> None:
        dra, ddec = self.current_offset()
        cmd = (norm_hours(target[0] - dra), clamp_dec(target[1] - ddec))
        self._set("slewing", f"to {self.target_label or 'target'} {format_ra(target[0])} {format_dec(target[1])}")
        await self._mount_goto(*cmd)
        if not center:
            self._set("idle", "slew complete (centering off)")
            return
        await self._center_loop(target)

    async def _center_loop(self, target: tuple[float, float]) -> None:
        max_iter = int(self.cfg["centering"].get("max_iterations", 5))
        settle = float(self.cfg["mount"].get("settle_s", 2.0))
        err = self.error_arcsec = None
        self.step = (1, max_iter)
        if self.state != "slewing":       # "center" without a goto: don't keep showing the old state
            self._set("centering", "letting the mount settle")
        for i in range(1, max_iter + 1):
            self.phase = "settling"
            await asyncio.sleep(settle)
            self.step = (i, max_iter)
            self._set("centering", f"iteration {i}/{max_iter}: exposing", "exposing")
            m = await self._measure()
            err = self.error_arcsec = separation_deg(*m.actual, *target) * 3600.0
            self._record(m, target, err, i)
            if err <= self.tolerance_arcsec:
                self._set("centered", f"error {err:.0f}\" after {i} solve(s)")
                return
            if i == max_iter:
                break
            if self.mode == "sync":
                await self.mount.sync(*m.actual)
                self.offsets[self.pier_key()] = (0.0, 0.0)
                cmd = target
            else:
                dra, ddec = self.current_offset()
                cmd = (norm_hours(target[0] - dra), clamp_dec(target[1] - ddec))
            self._set("centering", f"iteration {i}: off by {err:.0f}\", correcting", "correcting")
            await self._mount_goto(*cmd)
        self._set("failed", f"still {err:.0f}\" off after {max_iter} iterations "
                            f"(tolerance {self.tolerance_arcsec:.0f}\")")

    async def _solve_here(self) -> None:
        self._set("solving", "where am I?")
        m = await self._measure(allow_lost=True)
        err = separation_deg(*m.actual, *self.target) * 3600.0 if self.target else None
        self._record(m, self.target, err, 0)
        where = f"solved: {format_ra(m.actual[0])} {format_dec(m.actual[1])}"
        if not m.lost:
            self._set("idle", where)
            return
        if not self.cfg["mount"].get("sync_when_lost"):
            self._set("idle", f"{where}; the mount is lost, so align it or sync it there")
            return
        why_not = self._sync_blocker(m)
        if why_not:
            self._set("idle", f"{where}; mount not synced: {why_not}")
            return
        self._set("solving", f"{where}; syncing the mount", "syncing the mount")
        self._set("idle", f"{where}; {await self._sync_lost_mount(m)}")

    async def _align(self, method: str) -> None:
        self._set("aligning", f"starting the handset's {method} alignment - keep clear of the scope")
        stars = 0

        def progress(text: str) -> None:
            # The handset has taken the align item (or the alignment is under way), so the
            # offsets measured against its old model mean nothing any more.
            self.offsets.clear()
            self._set("aligning", f"handset: {text}")

        mcfg = self.cfg["mount"]
        solve_stars = bool(mcfg.get("align_solve_stars", True))
        center = (solve_stars and bool(mcfg.get("align_center_stars", True))
                  and callable(getattr(self.mount, "nudge_altaz", None)))
        if center and not self.mount.is_altaz():
            # On a wedge the arrow keys move RA/Dec, not the alt/az the nudges are worked out in.
            self.event("The mount is equatorial, so alignment stars are solved but not centered")
            center = False
        max_iter = max(1, int(mcfg.get("align_center_iterations", 5))) if center else 1
        settle = float(mcfg.get("settle_s", 2.0))

        async def at_star(text: str) -> bool:
            """Solve at an alignment star and nudge it onto the boresight (the handset's own
            idea of the star is where it slewed to). False: ask the handset for another star
            (no solve, or still too far off to give the handset)."""
            nonlocal stars
            stars += 1
            try:
                ok = await center_star(text)
            finally:
                self.offsets.clear()           # measured against a half-made model
            # Not in the finally: after a takeover cancels this, the state is the takeover's.
            self._set("aligning", f"star {stars}: " + ("telling the handset" if ok
                                                       else "asking the handset for another star"))
            return ok

        def accept(off: float, why: str) -> bool:
            """Centering stopped short: ENTER only if the star is close enough that the
            handset learns little error; otherwise ask it for another star."""
            if off <= ALIGN_ACCEPT_DEG:
                self.event(f"Alignment star {stars}: {why}; taking it as it is", logging.WARNING)
                return True
            self.event(f"Alignment star {stars}: {why}; {off:.1f} deg off is too far to tell the "
                       f"handset, so asking it for another star", logging.WARNING)
            return False

        async def look() -> Measurement:
            m = await self._measure(allow_lost=True, quick=True)
            # Only against a configured guide scope: a FITS FOCALLEN is often the
            # main scope's (Ekos), which every solve would disagree with
            scale = self._scale_error(m) if self.cfg["optics"].get("focal_length_mm") else None
            if scale is not None and scale > ALIGN_SCALE_TOLERANCE:
                raise SolveError(f"the image scale is {scale * 100:.0f}% off the configured "
                                 f"optics, so it's a false match (if every star says so, "
                                 f"check optics.focal_length_mm)")
            return m

        async def first_look(star) -> tuple[Measurement, float, float | None]:
            """look(), and while the picture is (almost) empty, climb and look again: the
            handset may have stopped short, under a roofline. Returns the measurement, how far
            it climbed (deg) and the field's height (deg, None if unknown)."""
            climbed, step, fov = 0.0, None, None
            site = self.mount.site()
            alt = alt_az(*star, *site)[0] if site and star and star[0] is not None else None
            while True:
                try:
                    return await look(), climbed, fov
                except SolveError as e:
                    if not center or not (isinstance(e, TooFewStars) or says_too_few_stars(str(e))):
                        raise
                    fov = getattr(e, "fov_deg", None) or fov
                    if step is None:
                        step = min(max(0.8 * fov, ALIGN_LOOK_UP_STEP_DEG[0]),
                                   ALIGN_LOOK_UP_STEP_DEG[1]) if fov else 1.0
                    else:
                        step *= 2
                    if climbed + step > ALIGN_LOOK_UP_DEG + 1e-6 \
                            or (alt is not None and alt + climbed + step > ALIGN_LOOK_UP_MAX_ALT):
                        if climbed:
                            raise SolveError(f"{e}, also up to {climbed:.1f} deg higher") from None
                        raise
                    self.event(f"Alignment star {stars}: {e}; looking {step:.1f} deg higher for "
                               f"stars to solve")
                self._set("aligning", f"star {stars}: nothing in view; looking higher", "moving")
                moved = await self.mount.nudge_altaz(step, 0.0)
                # A first big nudge at an unlearned rate aims short on purpose: count what it did.
                climbed += moved[0] if moved and moved[0] else step     # 0: the handset didn't say
                self._last_motion = time.monotonic()
                await asyncio.sleep(settle)

        async def center_star(text: str) -> bool:
            star = self.mount.position()
            nudge_failed = 0                   # failed nudges in a row
            nudge_error = None
            prev_off = None                    # deg off at the last solve
            for i in range(1, max_iter + 1):
                self._set("aligning", f"star {stars}: solving" + (f" ({i}/{max_iter})" if center else ""),
                          "solving")
                climbed = 0.0
                try:
                    if i == 1:
                        m, climbed, fov = await first_look(star)
                    else:
                        m = await look()
                except (SolveError, RuntimeError, OSError, asyncio.TimeoutError) as e:
                    if i > 1:
                        # After a nudge nobody knows where the scope points (into the trees?):
                        # ENTER here would give the handset a star far from where it is.
                        self.event(f"Alignment star {stars}: not solved after the nudge ({e}); "
                                   f"asking the handset for another star", logging.WARNING)
                        return False
                    self.event(f"Alignment star {stars}: not solved ({e}); asking the handset for "
                               f"another star", logging.WARNING)
                    return False
                if star is None or star[0] is None or self.mount.position_unset():
                    self.event(f"Alignment star {stars}: scope at {format_ra(m.actual[0])} "
                               f"{format_dec(m.actual[1])}; the handset didn't say where the star is")
                    return True
                off = separation_deg(*m.actual, *star)
                if i > 1 and prev_off is not None and off > max(2 * prev_off, prev_off + ALIGN_JUMP_DEG):
                    self.event(f"Alignment star {stars}: a solve after the nudge has the scope "
                               f"{off:.1f} deg off, after {prev_off:.1f} before it: a false match, "
                               f"so not nudging; asking the handset for another star", logging.WARNING)
                    return False
                prev_off = off
                if i == 1 and climbed:
                    # How far the handset's idea of where it points is off; the climb doesn't
                    # change that, as the handset counts the nudges too. Its position as of
                    # now, after the exposure and solve: a serial handset's is polled, and may
                    # not have caught up with the nudge when the exposure started. Tracking
                    # keeps it on the same RA/Dec meanwhile.
                    now = self.mount.position()
                    error = separation_deg(*m.actual, *(now if now and now[0] is not None else m.mount))
                    hidden = fov / 2 if fov else ALIGN_HIDDEN_DEG
                    if error < hidden:
                        self.event(f"Alignment star {stars}: stars {climbed:.1f} deg higher, and the "
                                   f"handset points within {error:.2f} deg of where it thinks, so the "
                                   f"star was in the empty picture, behind something; asking the "
                                   f"handset for another star", logging.WARNING)
                        return False
                    self.event(f"Alignment star {stars}: stars {climbed:.1f} deg higher; the handset "
                               f"points {error:.2f} deg off where it thinks, so the star should be "
                               f"elsewhere; centering it from here ({text})")
                elif i == 1:
                    self.event(f"Alignment star {stars}: the scope is {off:.2f} deg from where the "
                               f"handset thinks ({text})")
                if not center:
                    return True
                if off * 3600.0 <= self.tolerance_arcsec:
                    self.event(f"Alignment star {stars}: centered, {off * 3600:.0f}\" off")
                    return True
                if nudge_failed >= 2:          # it won't move from here: judged where it is now
                    return accept(off, f"couldn't nudge the scope ({nudge_error})")
                if i == max_iter:
                    break
                site = self.mount.site()
                if site is None:
                    return accept(off, "the site is unknown, so it can't be centered")
                a_alt, a_az = alt_az(*m.actual, *site)
                t_alt, t_az = alt_az(*star, *site)
                self._set("aligning", f"star {stars}: {off * 60:.1f}' off; nudging it to the center", "moving")
                try:
                    await self.mount.nudge_altaz(t_alt - a_alt, (t_az - a_az + 180.0) % 360.0 - 180.0)
                except (RuntimeError, OSError, asyncio.TimeoutError) as e:
                    self._last_motion = time.monotonic()
                    # It may have moved some way all the same: solve again to see where it is
                    # before deciding anything, also after a second failure in a row.
                    nudge_failed += 1
                    nudge_error = e
                    self.event(f"Alignment star {stars}: couldn't nudge the scope ({e}); solving "
                               f"again to see where it points", logging.WARNING)
                    await asyncio.sleep(settle)
                    continue
                nudge_failed = 0
                self._last_motion = time.monotonic()
                await asyncio.sleep(settle)
            return accept(off, f"still {off * 3600:.0f}\" off after {max_iter} solves")

        final = await self.mount.align(method, progress, at_star if solve_stars else None)
        self.offsets.clear()
        self._set("aligning", f"handset aligned ({final}); solving to check", "solving")
        try:
            m = await self._measure(allow_lost=True)
        except SolveError as e:
            self._set("aligned", f"handset aligned; the check solve failed ({e})")
            return
        self._record(m, None, None, 0)
        if m.lost:
            self._set("aligned", f"handset aligned, but it is far off: the scope is at "
                                 f"{format_ra(m.actual[0])} {format_dec(m.actual[1])}")
            return
        off = separation_deg(*m.actual, *m.mount)
        self._set("aligned", f"handset aligned; {off:.2f} deg off where it thinks it points (corrected from now on)")

    def _scale_error(self, m: Measurement) -> float | None:
        """How far the solve's field of view is from the configured optics' (0.5 = 50%),
        or None if the optics don't say."""
        header, _ = read_fits_header_bytes(m.fits)
        fov = image_fov_deg(header, self.cfg["optics"])
        if not fov or not m.height:
            return None
        return abs(m.wcs.pixel_scale_arcsec * m.height / 3600.0 / fov - 1)

    def _sync_blocker(self, m: Measurement) -> str | None:
        """Why a lost mount shouldn't be synced to this solve, or None if it's believable."""
        if not self.mount.is_connected():
            return "it isn't connected"
        if self.mount.is_slewing():
            return "it is moving"
        scale = self._scale_error(m)
        if scale is not None and scale > SYNC_SCALE_TOLERANCE:
            return f"the image scale is {scale * 100:.0f}% off the configured optics"
        site = self.mount.site()
        if site is None:
            return "its site is unknown"
        alt, _ = alt_az(*m.actual, *site)
        if alt < 0:
            return f"that's {-alt:.0f} deg below the horizon; check the time and site"
        return None

    async def _sync_lost_mount(self, m: Measurement) -> str:
        """Sync, then check the mount really took it: a handset may ignore one until aligned."""
        self.offsets.pop(self.pier_key(), None)
        try:
            await self.mount.sync(*m.actual)
        except (RuntimeError, OSError, asyncio.TimeoutError) as e:
            return f"mount sync failed ({e}); align it on the handset"
        deadline = time.monotonic() + SYNC_VERIFY_S
        while True:
            pos = self.mount.position()
            if pos and pos[0] is not None and separation_deg(*pos, *m.actual) <= SYNC_VERIFY_DEG:
                return "mount synced (rough alignment)"
            if time.monotonic() >= deadline:
                return "the mount ignored the sync; align it on the handset"
            await asyncio.sleep(0.2)

    async def _focus_loop(self, exposure: float) -> None:
        max_s = float(self.cfg["focus"].get("max_minutes", 15)) * 60
        start = time.monotonic()
        best = None
        n = 0
        self._set("focusing", f"{exposure:g} s frames, no solving - press Stop when done")
        while time.monotonic() - start < max_s:
            fits = await self.camera.expose(exposure)
            n += 1
            stats = await self._show_frame(fits, exposure, zoom=True)   # not saved: spare the SD card
            hfr = stats.get("hfr")
            if hfr is not None and (best is None or hfr < best):
                best = hfr
            self.frame["best_hfr"] = best
            self.frame["n"] = n
            # Update the detail line without logging every frame.
            self.detail = (f"frame {n}: " + (f"HFR {hfr:.2f} px (best {best:.2f}), " if hfr is not None else "")
                           + f"{stats.get('stars', '?')} stars")
        self._set("idle", f"focus loop stopped after {max_s / 60:g} min (limit)")

    def _boresight_px(self, width: int, height: int) -> tuple[float, float]:
        """Guide-image pixel the main scope looks through (image center if uncalibrated)."""
        b = self.boresight
        if b:
            return b.scaled(width, height)
        return (width + 1) / 2, (height + 1) / 2

    async def _show_frame(self, fits: bytes, exposure: float, wcs=None, target=None,
                          boresight_px=None, zoom: bool = False, keep_stats: bool = False) -> dict:
        """Render the preview for any frame and record its statistics in self.frame.

        keep_stats: only redraw the markers (same frame as last time), don't re-measure.
        """
        header, _ = read_fits_header_bytes(fits)
        width, height = int(header["NAXIS1"]), int(header["NAXIS2"])
        if boresight_px is None:
            boresight_px = self._boresight_px(width, height)
        stats = {}
        if keep_stats and self.frame:
            stats = {k: v for k, v in self.frame.items() if k in _STAT_KEYS}
        if self.previewer:
            new = await self.previewer.render(fits, boresight_px, wcs, target, zoom=zoom,
                                              measure=not keep_stats)
            if not keep_stats:
                stats = new or {}
        self.frame = {"time": time.time(), "exposure_s": exposure, "image": [width, height],
                      "solved": wcs is not None, **stats}
        return stats

    async def _calibrate(self, ref: tuple[float, float], label: str) -> None:
        self._set("calibrating", f"main scope on {label or 'reference'}: exposing")
        m = await self._measure()
        side = self.pier_key()
        ref2k = jnow_to_j2000(*ref)
        x, y = m.wcs.world_to_pix(*ref2k)
        off_image = not (0.5 <= x <= m.width + 0.5 and 0.5 <= y <= m.height + 0.5)
        prev = self.boresights.get(side)
        other = self.boresights.get({"east": "west", "west": "east"}.get(side, ""))
        if self._calib_path.exists():   # one step of undo: a sync on the wrong star overwrites this
            self._calib_path.with_name("calibration.prev.json").write_text(self._calib_path.read_text())
        self.boresights[side] = Boresight(x, y, m.width, m.height, time.time(), label,
                                          "" if side == "any" else side)
        self._save_boresights()
        # The mount's belief vs the known truth gives us the pointing offset for free.
        self.offsets[side] = (wrap_hours(ref[0] - m.mount[0]), ref[1] - m.mount[1])
        arcmin_per_px = m.wcs.pixel_scale_arcsec / 60

        def dist(b: Boresight) -> float:
            bx, by = b.scaled(m.width, m.height)
            return ((x - bx) ** 2 + (y - by) ** 2) ** 0.5 * arcmin_per_px

        cx, cy = (m.width + 1) / 2, (m.height + 1) / 2
        shift = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 * arcmin_per_px
        where = "" if side == "any" else f" for pier {side}"
        msg = f"boresight pixel ({x:.1f}, {y:.1f}){where}, {shift:.1f}' from guide-image center"
        if prev is not None:
            msg += f", moved {dist(prev):.1f}' from the previous calibration"
        if other is not None:
            # How far the main scope shifts relative to the guide scope across a meridian flip.
            msg += f", {dist(other):.1f}' from the other pier side's"
        elif side != "any":
            msg += ("; it serves the other side of the meridian too (calibrate there as well only "
                    "if gotos miss after a flip)")
        if off_image:
            msg += " - outside the guide frame; works, but check the guide scope is roughly aligned"
        self._set("calibrated", msg)
        # _measure() used the previous boresight; report and draw the new one.
        m.boresight_px, m.actual = (x, y), ref
        self._record(m, ref, 0.0, 0)
        await self._show_frame(m.fits, m.exposure_s, m.wcs, ref, boresight_px=(x, y), keep_stats=True)

    async def _measure(self, allow_lost: bool = False, quick: bool = False) -> Measurement:
        """Expose and solve. allow_lost: search the whole sky if the mount's position is unset
        or no help, returning a Measurement marked lost (and storing no pointing offset).

        quick (alignment stars): one picture, given up on at once if it shows fewer than
        ALIGN_MIN_STARS stars, with no longer exposure, and searched over the whole sky only
        if it shows at least ALIGN_WHOLE_SKY_MIN_STARS."""
        mount_pos = self.mount.position()
        if mount_pos is None or mount_pos[0] is None:
            raise RuntimeError("mount position unknown (is the mount connected?)")
        unset = self.mount.position_unset()
        if unset and not allow_lost:
            raise RuntimeError(UNSET_HELP)
        exposure = float(self.cfg["camera"].get("exposure_s", 2.0))
        attempts = [exposure]
        if not quick:
            attempts.append(exposure * float(self.cfg["centering"].get("retry_exposure_factor", 2.5)))
        last_err: Exception | None = None
        for n, exp in enumerate(attempts):
            self.phase = "exposing"
            fits = await self.camera.expose(exp)
            path = self.data_dir / "last.fits"
            path.write_bytes(fits)
            header, _ = read_fits_header_bytes(fits)
            width, height = int(header["NAXIS1"]), int(header["NAXIS2"])
            counted = None                  # stars counted before solving
            if quick and self.previewer:
                counted = (await self._show_frame(fits, exp)).get("stars")
                if counted is not None and counted < ALIGN_MIN_STARS:
                    raise TooFewStars(f"only {counted} stars in the picture, too few to solve (trees, "
                                      f"a roof, cloud, dew or far out of focus?)",
                                      image_fov_deg(header, self.cfg["optics"]))
            hint = None if unset else jnow_to_j2000(*self._believed(mount_pos))
            lost = unset
            self._set(self.state, f"solving ({width}x{height}, {exp:g} s{', whole sky' if unset else ''})",
                      "solving whole sky" if unset else "solving")
            try:
                try:
                    res = await self.solver.solve(path, hint)
                except SolveError:
                    sparse = quick and (counted is None or counted < ALIGN_WHOLE_SKY_MIN_STARS)
                    if unset or not allow_lost or sparse or n + 1 < len(attempts):
                        raise
                    self._set(self.state, "not near the mount's position; searching the whole sky",
                              "solving whole sky")
                    res = await self.solver.solve(path, None)
                    lost = True
            except SolveError as e:
                last_err = e
                stats = {"stars": counted} if counted is not None else await self._show_frame(fits, exp)
                if "stars" in stats:
                    e = SolveError(f"{e} ({stats['stars']} stars detected)")
                    last_err = e
                if n + 1 < len(attempts):
                    self.event(f"{e}; retrying with a longer exposure", logging.WARNING)
                continue
            bx, by = self._boresight_px(width, height)
            actual = j2000_to_jnow(*res.wcs.pix_to_world(bx, by))
            # Offset = truth - mount belief; this is what corrects future gotos/reports.
            if not lost:
                self.offsets[self.pier_key()] = (wrap_hours(actual[0] - mount_pos[0]), actual[1] - mount_pos[1])
            m = Measurement(actual, mount_pos, res.wcs, width, height, (bx, by), res.elapsed_s, path, fits, exp,
                            lost)
            await self._show_frame(fits, exp, res.wcs, self.target, boresight_px=(bx, by),
                                   keep_stats=counted is not None)
            return m
        if quick and says_too_few_stars(str(last_err)):
            # Stars not counted (no numpy), but ASTAP says the same: the field goes with it,
            # for how far to look higher.
            raise TooFewStars(str(last_err), image_fov_deg(header, self.cfg["optics"]))
        raise SolveError(str(last_err))

    def _believed(self, mount_pos: tuple[float, float]) -> tuple[float, float]:
        dra, ddec = self.current_offset()
        return norm_hours(mount_pos[0] + dra), clamp_dec(mount_pos[1] + ddec)

    def _record(self, m: Measurement, target, err: float | None, iteration: int) -> None:
        # The guide frame's corners on the sky around the main scope, for the planetarium,
        # and which way was up then (see _guide_frame). Kept per pier side: a meridian flip
        # turns it half round.
        try:
            corners = m.wcs.offsets_arcmin(
                [(0.5, 0.5), (m.width + 0.5, 0.5), (m.width + 0.5, m.height + 0.5), (0.5, m.height + 0.5)],
                m.boresight_px)
            site = self.site()
            self.guide_frames[self.pier_key()] = (
                corners, zenith_position_angle(*m.actual, *site) if site else None)
        except (ValueError, ZeroDivisionError):
            pass
        self.last = {
            "time": time.time(),
            "iteration": iteration,
            "pointing": _fmt(m.actual),
            "error_arcsec": round(err, 1) if err is not None else None,
            "pixel_scale_arcsec": round(m.wcs.pixel_scale_arcsec, 2),
            "solve_s": round(m.solve_s, 1),
            "image": [m.width, m.height],
            "boresight_px": [round(m.boresight_px[0], 1), round(m.boresight_px[1], 1)],
        }

    def _save_boresights(self) -> None:
        self._calib_path.write_text(json.dumps({k: asdict(v) for k, v in self.boresights.items()}, indent=2))

    def _load_boresights(self) -> dict[str, Boresight]:
        """calibration.json maps pier side -> calibration. Older versions stored a single
        calibration; it becomes "any", which stands in on a side until that side is calibrated."""
        try:
            data = json.loads(self._calib_path.read_text())
            if "x" in data:
                return {"any": Boresight(**data)}
            return {k: Boresight(**v) for k, v in data.items()}
        except FileNotFoundError:
            return {}
        except Exception as e:
            log.warning("Ignoring unreadable calibration file: %s", e)
            return {}


_STAT_KEYS = ("stars", "hfr", "peak", "background")


def _cancel(task: asyncio.Task | None) -> None:
    """Cancel a running task once. A second cancel() would interrupt its cleanup (the
    camera abort), so leave it alone if it's already being cancelled."""
    if task is None or task.done():
        return
    cancelling = getattr(task, "cancelling", None)   # Python 3.11+
    if cancelling and cancelling():
        return
    task.cancel()


def _fmt(pos) -> dict:
    return {"ra": pos[0], "dec": pos[1], "ra_str": format_ra(pos[0]), "dec_str": format_dec(pos[1])}
