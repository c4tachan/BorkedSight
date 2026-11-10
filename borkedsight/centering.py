"""The goto -> expose -> solve -> correct loop, plus guide-scope boresight calibration.

Boresight calibration
---------------------
The guide scope and main scope are never perfectly parallel. Instead of an RA/Dec
offset (which rotates with the sky and flips at the meridian) we store the *pixel*
in the guide-camera image that the main scope is looking at. Every solve then
answers "where is the main scope pointing?" by evaluating the plate solution at
that pixel. It stays valid as long as both scopes are rigidly attached.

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


@dataclass
class Boresight:
    x: float
    y: float
    width: int
    height: int
    created: float
    reference: str = ""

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
        self.events: deque = deque(maxlen=200)
        self._task: asyncio.Task | None = None
        self._calib_path = self.data_dir / "calibration.json"
        self.boresight = self._load_boresight()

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
            "boresight": asdict(self.boresight) if self.boresight else None,
            "last": self.last,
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

    def calibrate(self, ref: tuple[float, float] | None = None, label: str = "") -> str | None:
        """Main scope is centered on `ref` (JNow) - or on the current target if not given."""
        ref = ref or self.target
        if not ref:
            return "nothing to calibrate against: goto a star first, or pass coordinates"
        self._start(self._calibrate(ref, label or self.target_label))
        return None

    def sync_to(self, ra: float, dec: float) -> None:
        """Declare that the main scope points at (ra, dec) JNow, without a solve (LX200 :CM#)."""
        pos = self.mount.position()
        if pos is None or pos[0] is None:
            return
        self.offsets[self.pier_key()] = (wrap_hours(ra - pos[0]), dec - pos[1])
        self.event(f"Manual sync to {format_ra(ra)} {format_dec(dec)}")

    def clear_offsets(self) -> None:
        self.offsets.clear()
        self.event("Pointing offsets cleared")

    def clear_calibration(self) -> None:
        self.boresight = None
        self._calib_path.unlink(missing_ok=True)
        self.event("Boresight calibration cleared (using image center)")

    async def abort(self) -> None:
        if self.busy:
            self._task.cancel()
        try:
            await self.mount.abort()
        finally:
            self._set("idle", "aborted")

    # ------------------------------------------------------------- tasks

    def _start(self, coro) -> None:
        if self.busy:
            self._task.cancel()
        self._task = asyncio.create_task(self._guard(coro))

    async def _guard(self, coro) -> None:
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
        await self.mount.goto(*cmd)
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
            await self.mount.goto(*cmd)
        self._set("failed", f"still {err:.0f}\" off after {max_iter} iterations "
                            f"(tolerance {self.tolerance_arcsec:.0f}\")")

    async def _solve_here(self) -> None:
        self._set("solving", "where am I?")
        m = await self._measure()
        err = separation_deg(*m.actual, *self.target) * 3600.0 if self.target else None
        self._record(m, self.target, err, 0)
        self._set("idle", f"solved: {format_ra(m.actual[0])} {format_dec(m.actual[1])}")

    async def _calibrate(self, ref: tuple[float, float], label: str) -> None:
        self._set("calibrating", f"main scope on {label or 'reference'}: exposing")
        m = await self._measure()
        ref2k = jnow_to_j2000(*ref)
        x, y = m.wcs.world_to_pix(*ref2k)
        off_image = not (0.5 <= x <= m.width + 0.5 and 0.5 <= y <= m.height + 0.5)
        self.boresight = Boresight(x, y, m.width, m.height, time.time(), label)
        self._calib_path.write_text(json.dumps(asdict(self.boresight), indent=2))
        # The mount's belief vs the known truth gives us the pointing offset for free.
        self.offsets[self.pier_key()] = (wrap_hours(ref[0] - m.mount[0]), ref[1] - m.mount[1])
        cx, cy = (m.width + 1) / 2, (m.height + 1) / 2
        shift = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 * m.wcs.pixel_scale_arcsec / 60
        msg = f"boresight pixel ({x:.1f}, {y:.1f}), {shift:.1f}' from guide-image center"
        if off_image:
            msg += " - outside the guide frame; works, but check the guide scope is roughly aligned"
        self._set("calibrated", msg)
        # _measure() used the previous boresight; report and draw the new one.
        m.boresight_px, m.actual = (x, y), ref
        self._record(m, ref, 0.0, 0)
        if self.previewer:
            await self.previewer.render(m, ref)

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
                if n + 1 < len(attempts):
                    self.event(f"{e}; retrying with a longer exposure", logging.WARNING)
                continue
            bx, by = self.boresight.scaled(width, height) if self.boresight else \
                ((width + 1) / 2, (height + 1) / 2)
            actual = j2000_to_jnow(*res.wcs.pix_to_world(bx, by))
            # Offset = truth - mount belief; this is what corrects future gotos/reports.
            self.offsets[self.pier_key()] = (wrap_hours(actual[0] - mount_pos[0]), actual[1] - mount_pos[1])
            m = Measurement(actual, mount_pos, res.wcs, width, height, (bx, by), res.elapsed_s, path)
            if self.previewer:
                await self.previewer.render(m, self.target)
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

    def _load_boresight(self) -> Boresight | None:
        try:
            return Boresight(**json.loads(self._calib_path.read_text()))
        except FileNotFoundError:
            return None
        except Exception as e:
            log.warning("Ignoring unreadable calibration file: %s", e)
            return None


def _fmt(pos) -> dict:
    return {"ra": pos[0], "dec": pos[1], "ra_str": format_ra(pos[0]), "dec_str": format_dec(pos[1])}
