"""Plate solving by shelling out to ASTAP (preferred) or astrometry.net's solve-field."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .wcs import TanWcs, read_fits_header, read_header_text

log = logging.getLogger(__name__)


class SolveError(RuntimeError):
    pass


@dataclass
class SolveResult:
    wcs: TanWcs
    elapsed_s: float


def image_fov_deg(header: dict, optics: dict) -> float | None:
    """Image height in degrees from config optics, falling back to FITS header keys."""
    height = header.get("NAXIS2")
    if not height:
        return None
    focal = optics.get("focal_length_mm") or header.get("FOCALLEN")
    binning = float(header.get("YBINNING", 1) or 1)
    # Effective (binned) pixel size. Config and PIXSIZE2 are unbinned; YPIXSZ already includes binning.
    if optics.get("pixel_size_um"):
        pixel = float(optics["pixel_size_um"]) * binning
    elif header.get("PIXSIZE2"):
        pixel = float(header["PIXSIZE2"]) * binning
    elif header.get("YPIXSZ"):
        pixel = float(header["YPIXSZ"])
    else:
        return None
    if not focal:
        return None
    return math.degrees(float(height) * pixel / (float(focal) * 1000.0))


async def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    log.debug("Running %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode(errors="replace")


FOV_HELP = "field of view unknown - set optics.focal_length_mm (guide scope) in the config"


class _ScaleMemory:
    """Field-of-view hints for the solver.

    Solvers are far more reliable with a field-of-view hint: with ASTAP's "auto" a
    0.25 deg test image went from a 3 s solve to no solution at all. The hint comes from
    the configured optics, else FITS keywords, else the scale learned from the last
    successful solve (stored per unbinned pixel, so binning changes are handled).
    """

    optics: dict
    _learned_scale: float | None = None   # arcsec per unbinned pixel
    _warned = False

    def _fov(self, header: dict) -> float | None:
        fov = image_fov_deg(header, self.optics)
        if fov:
            return fov
        binning = float(header.get("YBINNING", 1) or 1)
        if self._learned_scale and header.get("NAXIS2"):
            return float(header["NAXIS2"]) * self._learned_scale * binning / 3600.0
        if not self._warned:
            log.warning("Plate solving without a field-of-view hint is slow and unreliable: %s", FOV_HELP)
            self._warned = True
        return None

    def _learn(self, header: dict, wcs: TanWcs, hinted_fov: float | None) -> None:
        binning = float(header.get("YBINNING", 1) or 1)
        self._learned_scale = wcs.pixel_scale_arcsec / binning
        # A wrong focal length (typo, or Ekos writing the main scope's FOCALLEN into guide
        # frames) beats the learned scale and makes solves fail, so call it out.
        if hinted_fov and header.get("NAXIS2"):
            actual = float(header["NAXIS2"]) * wcs.pixel_scale_arcsec / 3600.0
            if abs(actual / hinted_fov - 1) > 0.15:
                focal = self.optics.get("focal_length_mm") or header.get("FOCALLEN")
                implied = f" (about {float(focal) * hinted_fov / actual:.0f} mm)" if focal else ""
                log.warning("Field of view is %.2f deg but the optics settings say %.2f deg - check "
                            "optics.focal_length_mm%s", actual, hinted_fov, implied)

    @staticmethod
    def _fail(msg: str, fov: float | None) -> SolveError:
        return SolveError(f"plate solve failed: {msg}" + ("" if fov else f" ({FOV_HELP})"))


_ASTAP_PROGRESS = re.compile(r"(?<![^,\s])(?:\d*THREADS?|\d+d),")
# ASTAP found too few stars in the picture to try ("Only 2 stars found"): a wider search
# finds no more of them, only another downsample might.
_ASTAP_TOO_FEW_STARS = re.compile(r"\bonly \d+ stars? found|\bnot enough stars", re.IGNORECASE)


def says_too_few_stars(message: str) -> bool:
    """A solver failure that means "(almost) no stars in the picture", not "no match"."""
    return bool(_ASTAP_TOO_FEW_STARS.search(message))


def _astap_message(out: str) -> str:
    """ASTAP's last line, without the progress it prints in front of it
    ("1THREAD,4THREADS,2d,5d,...,No solution found!  :(")."""
    lines = out.strip().splitlines()
    return _ASTAP_PROGRESS.sub("", lines[-1]).strip() if lines else ""


class AstapSolver(_ScaleMemory):
    def __init__(self, cfg: dict, optics: dict):
        self.cfg, self.optics = cfg, optics
        exe = cfg.get("executable")
        if not exe:
            exe = next((e for e in ("astap_cli", "astap", "/opt/astap/astap_cli", "/opt/astap/astap")
                        if shutil.which(e)), "astap")
        self.exe = exe

    async def solve(self, fits_path: Path, hint: tuple[float, float] | None) -> SolveResult:
        header = read_fits_header(fits_path)
        fov = self._fov(header)
        radii = list(self.cfg.get("search_radius_deg", [8, 30])) if hint else [180]
        start = time.monotonic()
        last = ""
        steps = self._downsample_steps(header)
        if not hint:
            # A whole-sky miss is slow (20 s on a Pi Zero 2), so start with what worked there.
            steps = steps[::-1]
        attempts = [(r, z) for r in radii for z in steps]
        too_few = set()                     # downsample factors that left too few stars
        for radius, z in attempts:
            if z in too_few:
                continue
            ini = fits_path.with_suffix(".ini")
            wcs_file = fits_path.with_suffix(".wcs")
            for f in (ini, wcs_file):
                f.unlink(missing_ok=True)
            cmd = [self.exe, "-f", str(fits_path), "-r", str(radius),
                   "-fov", f"{fov:.3f}" if fov else "0", "-z", str(z), "-wcs"]
            if hint:
                cmd += ["-ra", f"{hint[0]:.6f}", "-spd", f"{hint[1] + 90.0:.6f}"]
            if self.cfg.get("database_dir"):
                cmd += ["-d", str(self.cfg["database_dir"])]
            cmd += [str(a) for a in self.cfg.get("extra_args", [])]
            try:
                code, out = await _run(cmd, float(self.cfg.get("timeout_s", 60)))
            except FileNotFoundError:
                raise SolveError(f"ASTAP not found ({self.exe}); install astap_cli and a star database") from None
            except asyncio.TimeoutError:
                last = f"timed out at radius {radius} deg"
                continue
            result = self._read_ini(ini)
            if result is not None:
                self._learn(header, result, fov)
                return SolveResult(result, time.monotonic() - start)
            last = _astap_message(out) or f"exit code {code}"
            log.info("ASTAP: no solution at radius %s deg, downsample %s (%s)", radius, z, last)
            if says_too_few_stars(last):
                too_few.add(z)
        raise self._fail(last, fov)

    def _downsample_steps(self, header: dict) -> list[int]:
        """ASTAP -z factors to try, in order.

        Raw colour frames usually need 2: at 1x1 ASTAP's star detection can trip over the
        Bayer checkerboard (an SV905C frame with 26 stars: "Only 2 stars found"). But 2x2
        sometimes loses the match in a dense Milky Way field (an SV905C frame in Cepheus
        with ~100 stars: no solution at 2, solved at 1), so fall back to 1.
        """
        configured = int(self.cfg.get("downsample", 0) or 0)
        if configured:
            return [configured]
        return [2, 1] if header.get("BAYERPAT") else [0]

    @staticmethod
    def _read_ini(ini: Path) -> TanWcs | None:
        if not ini.exists():
            return None
        values: dict = {}
        for line in ini.read_text(errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                v = v.strip()
                try:
                    values[k.strip()] = float(v)
                except ValueError:
                    values[k.strip()] = v
        if str(values.get("PLTSOLVD", "F")).upper() != "T":
            return None
        return TanWcs.from_header(values)


class AstrometryNetSolver(_ScaleMemory):
    """solve-field with locally installed index files (e.g. the ones Ekos downloads)."""

    def __init__(self, cfg: dict, optics: dict):
        self.cfg, self.optics = cfg, optics
        self.exe = cfg.get("executable") or "solve-field"

    async def solve(self, fits_path: Path, hint: tuple[float, float] | None) -> SolveResult:
        header = read_fits_header(fits_path)
        fov = self._fov(header)
        start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="smsolve-") as tmp:
            tmpd = Path(tmp)
            wcs_out = tmpd / "out.wcs"
            cmd = [self.exe, "--overwrite", "--no-plots", "--no-verify", "--dir", tmp,
                   "--new-fits", "none", "--corr", "none", "--match", "none", "--rdls", "none",
                   "--index-xyls", "none", "--solved", "none", "--wcs", str(wcs_out),
                   "--cpulimit", str(int(self.cfg.get("timeout_s", 60))), "--downsample", "2"]
            index_dir = self.cfg.get("index_dir")
            if index_dir:
                cfg_file = tmpd / "astrometry.cfg"
                cfg_file.write_text(f"inparallel\nadd_path {os.path.expanduser(index_dir)}\nautoindex\n")
                cmd += ["--config", str(cfg_file)]
            if fov:
                width = fov * float(header.get("NAXIS1", 1)) / float(header.get("NAXIS2", 1))
                cmd += ["--scale-units", "degwidth", "--scale-low", f"{width * 0.8:.3f}",
                        "--scale-high", f"{width * 1.2:.3f}"]
            if hint:
                radius = list(self.cfg.get("search_radius_deg", [8, 30]))[-1]
                cmd += ["--ra", f"{hint[0] * 15:.5f}", "--dec", f"{hint[1]:.5f}", "--radius", str(radius)]
            cmd.append(str(fits_path))
            try:
                code, out = await _run(cmd, float(self.cfg.get("timeout_s", 60)) + 15)
            except FileNotFoundError:
                raise SolveError(f"{self.exe} not found; install astrometry.net") from None
            except asyncio.TimeoutError:
                raise SolveError("solve-field timed out") from None
            if not wcs_out.exists():
                tail = out.strip().splitlines()[-1] if out.strip() else f"exit code {code}"
                raise self._fail(tail, fov)
            try:
                wcs = TanWcs.from_header(read_fits_header(wcs_out))
            except ValueError:
                wcs = TanWcs.from_header(read_header_text(wcs_out))
        self._learn(header, wcs, fov)
        return SolveResult(wcs, time.monotonic() - start)


def make_solver(cfg: dict, optics: dict):
    kind = (cfg.get("type") or "astap").lower()
    if kind == "astap":
        return AstapSolver(cfg, optics)
    if kind in ("astrometry", "astrometry.net", "solve-field"):
        return AstrometryNetSolver(cfg, optics)
    raise ValueError(f"unknown solver type {kind!r}")
