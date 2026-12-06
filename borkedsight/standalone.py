"""Standalone operation: set the mount up ourselves when no Ekos is running.

On StellarMate, Ekos connects the mount, gives it the site and time and unparks it. A
small box running only indiserver and BorkedSight has nobody to do that, so this does,
using a GPS (through the INDI GPS driver, which INDI mounts can follow directly), the
location and time that star-chart apps send over LX200 when they connect, and/or the
box's own synchronised clock and a configured site.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import shlex
import sys
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

RETRY_S = 5.0
MAX_RETRY_S = 30.0


class Standalone:
    def __init__(self, mount, indi, cfg: dict):
        self.mount, self.indi, self.cfg = mount, indi, cfg
        self.site: tuple[float, float] | None = None              # (lat, east long) from the app
        self.time: tuple[datetime, float, float] | None = None    # (UTC, offset h, monotonic at receipt)
        self.ready = False

    @property
    def manages_mount(self) -> bool:
        return bool(self.cfg.get("connect_mount"))

    # ------------------------------------------------------------ mount setup

    async def run(self) -> None:
        """Keep the mount connected and set up, retrying while it's off or unplugged."""
        last = None
        delay = RETRY_S
        while True:
            if self.indi.connected and not (self.ready and self.mount.is_connected()):
                try:
                    await self.setup_mount()
                    msg = f"{self.mount.device} ready"
                    delay = RETRY_S
                except Exception as e:
                    self.ready = False
                    msg = f"mount not ready: {e}"
                    # Back off while it stays off: each attempt logs a driver error.
                    delay = min(delay * 2, MAX_RETRY_S) if msg == last else RETRY_S
                if msg != last:
                    log.info("Standalone: %s", msg)
                    last = msg
            await asyncio.sleep(delay if not self.ready else RETRY_S)

    async def setup_mount(self) -> None:
        await self.mount.prepare(self.cfg.get("gps_device"), bool(self.cfg.get("unpark")))
        await self._send_box_values()
        await self._send_app_values()
        self.ready = True

    async def _send_box_values(self) -> None:
        """The configured site and the system clock. The app's values and a GPS fix override them."""
        site = self.cfg.get("site")
        if site:
            await self.mount.set_site(float(site["lat"]), float(site["lon"]))
        if self.cfg.get("system_time"):
            if system_clock_synced() is False:
                log.info("System clock not synchronised yet; not sending it to the mount")
                return
            now = datetime.now().astimezone()
            await self.mount.set_time(now.astimezone(timezone.utc).replace(microsecond=0),
                                      now.utcoffset().total_seconds() / 3600.0)

    # ------------------------------------------------- site and time from the app

    async def app_site(self, lat: float, lon_east: float) -> None:
        if not self.cfg.get("app_site_time"):
            return
        self.site = (lat, lon_east)
        if self.mount.is_connected():
            await self.mount.set_site(lat, lon_east)

    async def app_time(self, utc: datetime, offset_h: float) -> None:
        if not self.cfg.get("app_site_time"):
            return
        self.time = (utc, offset_h, time.monotonic())
        await self._set_clock(utc)
        if self.mount.is_connected():
            await self.mount.set_time(utc, offset_h)

    async def _send_app_values(self) -> None:
        """Values the app sent before the mount was up. A GPS fix overrides them later."""
        if self.site:
            await self.mount.set_site(*self.site)
        if self.time:
            utc, offset_h, received = self.time
            await self.mount.set_time(utc + timedelta(seconds=time.monotonic() - received), offset_h)

    async def _set_clock(self, utc: datetime) -> None:
        cmd = self.cfg.get("set_clock_command")
        if not cmd:
            return
        drift = utc.timestamp() - time.time()
        if abs(drift) < 60:
            return
        argv = (shlex.split(cmd) if isinstance(cmd, str) else [str(a) for a in cmd]) + [str(int(utc.timestamp()))]
        log.info("System clock is %+.0f s off the app's time; setting it", drift)
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), 15)
        except (OSError, asyncio.TimeoutError) as e:
            log.warning("set_clock_command failed: %s", e)
            return
        if proc.returncode:
            log.warning("set_clock_command exited %s: %s", proc.returncode, out.decode(errors="replace").strip())


def system_clock_synced() -> bool | None:
    """Whether the kernel says the clock is synchronised (what timedatectl shows); None if unknown.

    chrony/timesyncd clear STA_UNSYNC once they've synced to NTP or a GPS refclock, and
    adjtimex() then stops returning TIME_ERROR.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        buf = ctypes.create_string_buffer(512)     # struct timex, modes = 0: read only
        state = libc.adjtimex(buf)
    except (OSError, AttributeError):
        return None
    if state < 0:
        return None
    return state != 5                              # TIME_ERROR


def lx200_local_to_utc(date_mdy: str, local_s: float, utc_offset_lx: float) -> tuple[datetime, float]:
    """LX200 :SC date (MM/DD/YY), :SL time (seconds) and :SG offset -> (UTC, hours east of UTC).

    The LX200 offset is what you add to local time to get UTC, e.g. +05.0 for US Central
    daylight time; INDI's TIME_UTC OFFSET is the opposite sign.
    """
    month, day, year = (int(p) for p in date_mdy.strip().split("/"))
    year += 2000 if year < 100 else 0
    local = datetime(year, month, day) + timedelta(seconds=local_s)
    utc = (local + timedelta(hours=utc_offset_lx)).replace(tzinfo=timezone.utc)
    return utc, -utc_offset_lx
