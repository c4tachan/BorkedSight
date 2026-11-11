"""The goto -> expose -> solve -> correct loop, plus guide-scope boresight calibration.

Boresight calibration
---------------------
The guide scope and main scope are never perfectly parallel. Instead of an RA/Dec
offset (which rotates with the sky and flips at the meridian) we store the *pixel*
in the guide-camera image that the main scope is looking at. Every solve then
answers "where is the main scope pointing?" by evaluating the plate solution at
that pixel.

That pixel would be the same on both sides of the meridian if the scopes were
perfectly rigid, but they aren't: after a meridian flip gravity pulls the other way,
so guide-scope rings, the focuser/diagonal or a moving primary mirror shift the main
scope relative to the guide scope (by arcminutes on light hardware). So we keep one
calibration per pier side. A side that hasn't been calibrated yet borrows the most
recent calibration from the other side, which is close but not exact.

Pointing offsets
----------------
In the default "offset" mode we never sync the mount. We remember, per pier side,
the difference between where the mount *thinks* it points and where the solve
says the main scope *actually* points, and apply it to gotos and to the position
reported to the star-chart app. That keeps EQMod's alignment model clean.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from .coords import (alt_az, clamp_dec, format_dec, format_ra, j2000_to_jnow, jnow_to_j2000,
                     norm_hours, separation_deg, wrap_hours)
from .solver import SolveError
from .wcs import TanWcs, read_fits_header_bytes

log = logging.getLogger(__name__)

# How long Stop/Abort/a new command waits for the previous task to clean up (it aborts
# its own camera exposure on the way out, which can take a second or two).
CLEANUP_TIMEOUT_S = 10.0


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


class Controller:
    def __init__(self, mount, camera, solver, cfg: dict, data_dir: Path, previewer=None):
        self.mount, self.camera, self.solver = mount, camera, solver
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.previewer = previewer
        self.state = "idle"
        self.detail = ""
        self.target: tuple[float, float] | None = None   # JNow
        self.target_label = ""
        self.offsets: dict[str, tuple[float, float]] = {}  # pier side -> (dRA h, dDec deg)
        self.last: dict | None = None
        self.frame: dict | None = None     # last guide frame (solved or not): stats for the page
        self.events: deque = deque(maxlen=200)
        self._task: asyncio.Task | None = None
        self._goto_in_flight = False      # a goto sent by us that may not show as Busy yet
        self._last_motion = 0.0           # monotonic time of the last manual move / aborted slew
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

    def _set(self, state: str, detail: str = "") -> None:
        self.state, self.detail = state, detail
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
    def moving(self) -> bool:
        """A goto or centering is under way: what the app's "slewing?" query (:D#) reports.
        Calibrating, solving and focusing don't move the mount, so they don't count."""
        return self.busy and self.state in ("slewing", "centering")

    def status(self) -> dict:
        rep = self.reported_position()
        mpos = self.mount.position()
        return {
            "state": self.state,
            "detail": self.detail,
            "busy": self.busy,
            "mode": self.mode,
            "target": _fmt(self.target) | {"label": self.target_label} if self.target else None,
            "pointing": _fmt(rep) if rep else None,
            "mount_raw": _fmt(mpos) if mpos and mpos[0] is not None else None,
            "pier_side": self.mount.pier_side(),
            "offsets_arcmin": {k: [round(v[0] * 15 * 60, 2), round(v[1] * 60, 2)]
                               for k, v in self.offsets.items()},
            "boresight": self._boresight_status(),
            "boresights": {k: asdict(v) for k, v in self.boresights.items()},
            "last": self.last,
            "frame": self.frame,
            "preview": self.previewer is not None,
            "events": list(self.events)[-40:],
        }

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

    def goto(self, ra: float, dec: float, label: str = "", center: bool | None = None) -> str | None:
        """Start goto (+ centering). Returns an error string, or None if started."""
        pos = self.mount.position()
        if pos is None or pos[0] is None:
            return "Mount not connected"
        err = self.check_reachable(ra, dec)
        if err:
            self.event(f"Goto refused: {err}", logging.WARNING)
            return err
        self.target = (norm_hours(ra), clamp_dec(dec))
        self.target_label = label
        if center is None:
            center = bool(self.cfg["centering"].get("auto_center", True))
        self._start(self._goto_and_center(self.target, center))
        return None

    def center(self) -> str | None:
        if not self.target:
            return "no target set"
        self._start(self._center_loop(self.target))
        return None

    def solve_here(self) -> None:
        self._start(self._solve_here())

    def focus(self, exposure_s: float | None = None) -> str | None:
        """Loop short exposures (no solving, no mount moves) with a live preview until stop()."""
        if self.previewer is None:
            return "Focus mode needs numpy and Pillow on the StellarMate (see README)"
        exp = float(self.cfg["focus"].get("exposure_s", 1.0) if exposure_s is None else exposure_s)
        if not 0 < exp <= 60:      # also rejects NaN
            return "exposure must be more than 0 and at most 60 s"
        self._start(self._focus_loop(exp))
        return None

    async def stop(self) -> None:
        """Stop the current task (focus loop, centering...) without touching the mount."""
        task = self._task
        if task is None or task.done():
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
        self.offsets[self.pier_key()] = (wrap_hours(ra - pos[0]), dec - pos[1])
        if announce:
            self.event(f"Manual sync to {format_ra(ra)} {format_dec(dec)}")

    def clear_offsets(self) -> None:
        self.offsets.clear()
        self.event("Pointing offsets cleared")

    def clear_calibration(self) -> None:
        self.boresights.clear()
        self._calib_path.unlink(missing_ok=True)
        self.event("Boresight calibrations cleared, both pier sides (using image center)")

    async def abort(self) -> None:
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
            self._set("calibrating", "letting the mount settle after moving")
            await asyncio.sleep(wait)
        try:
            await self._calibrate(ref, "synced star")
        except SolveError as e:
            self._set("failed", f"synced, but boresight not calibrated: {e}")

    def _start(self, coro) -> None:
        prev = self._task if self.busy else None
        _cancel(prev)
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
        err = None
        for i in range(1, max_iter + 1):
            await asyncio.sleep(settle)
            self._set("centering", f"iteration {i}/{max_iter}: exposing")
            m = await self._measure()
            err = separation_deg(*m.actual, *target) * 3600.0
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
            self._set("centering", f"iteration {i}: off by {err:.0f}\", correcting")
            await self._mount_goto(*cmd)
        self._set("failed", f"still {err:.0f}\" off after {max_iter} iterations "
                            f"(tolerance {self.tolerance_arcsec:.0f}\")")

    async def _solve_here(self) -> None:
        self._set("solving", "where am I?")
        m = await self._measure()
        err = separation_deg(*m.actual, *self.target) * 3600.0 if self.target else None
        self._record(m, self.target, err, 0)
        self._set("idle", f"solved: {format_ra(m.actual[0])} {format_dec(m.actual[1])}")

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
            msg += "; calibrate once on the other side of the meridian too"
        if off_image:
            msg += " - outside the guide frame; works, but check the guide scope is roughly aligned"
        self._set("calibrated", msg)
        # _measure() used the previous boresight; report and draw the new one.
        m.boresight_px, m.actual = (x, y), ref
        self._record(m, ref, 0.0, 0)
        await self._show_frame(m.fits, m.exposure_s, m.wcs, ref, boresight_px=(x, y), keep_stats=True)

    async def _measure(self) -> Measurement:
        mount_pos = self.mount.position()
        if mount_pos is None or mount_pos[0] is None:
            raise RuntimeError("mount position unknown (is the mount connected?)")
        exposure = float(self.cfg["camera"].get("exposure_s", 2.0))
        attempts = [exposure, exposure * float(self.cfg["centering"].get("retry_exposure_factor", 2.5))]
        last_err: Exception | None = None
        for n, exp in enumerate(attempts):
            fits = await self.camera.expose(exp)
            path = self.data_dir / "last.fits"
            path.write_bytes(fits)
            header, _ = read_fits_header_bytes(fits)
            width, height = int(header["NAXIS1"]), int(header["NAXIS2"])
            hint = jnow_to_j2000(*self._believed(mount_pos))
            self._set(self.state, f"solving ({width}x{height}, {exp:g} s)")
            try:
                res = await self.solver.solve(path, hint)
            except SolveError as e:
                last_err = e
                stats = await self._show_frame(fits, exp)
                if "stars" in stats:
                    e = SolveError(f"{e} ({stats['stars']} stars detected)")
                    last_err = e
                if n + 1 < len(attempts):
                    self.event(f"{e}; retrying with a longer exposure", logging.WARNING)
                continue
            bx, by = self._boresight_px(width, height)
            actual = j2000_to_jnow(*res.wcs.pix_to_world(bx, by))
            # Offset = truth - mount belief; this is what corrects future gotos/reports.
            self.offsets[self.pier_key()] = (wrap_hours(actual[0] - mount_pos[0]), actual[1] - mount_pos[1])
            m = Measurement(actual, mount_pos, res.wcs, width, height, (bx, by), res.elapsed_s, path, fits, exp)
            await self._show_frame(fits, exp, res.wcs, self.target, boresight_px=(bx, by))
            return m
        raise SolveError(str(last_err))

    def _believed(self, mount_pos: tuple[float, float]) -> tuple[float, float]:
        dra, ddec = self.current_offset()
        return norm_hours(mount_pos[0] + dra), clamp_dec(mount_pos[1] + ddec)

    def _record(self, m: Measurement, target, err: float | None, iteration: int) -> None:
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
