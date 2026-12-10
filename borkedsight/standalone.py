"""Standalone operation: set the mount up ourselves when no Ekos is running.

On StellarMate, Ekos connects the mount, gives it the site and time and unparks it. A
small box running only indiserver and BorkedSight has nobody to do that, so this does,
for an INDI mount or a handset on a serial port (serialmount.py), using a GPS (through the
INDI GPS driver, which INDI mounts can follow directly), the
location and time that star-chart apps send over LX200 when they connect (and phones, from
the web page), and/or the box's own synchronised clock and a configured site.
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
APP_SETTLE_S = 1.0       # an app sends site and time in a burst on connecting: send them once
SITE_MOVED_DEG = 0.01    # ~1 km: a phone's new location closer than this isn't sent to the mount again


class Standalone:
    def __init__(self, mount, indi, cfg: dict):
        self.mount, self.indi, self.cfg = mount, indi, cfg
        self.site: tuple[float, float] | None = None              # (lat, east long) from the app
        self.time: tuple[datetime, float, float] | None = None    # (UTC, offset h, monotonic at receipt)
        self.ready = False
        self._setup_connection = None     # mount.connections when it was last set up
        self._site_pending = self._time_pending = False
        self._push_task: asyncio.Task | None = None

    @property
    def manages_mount(self) -> bool:
        return bool(self.cfg.get("connect_mount"))

    def _mount_connection(self):
        """Which connection the mount is on. A serial handset reconnects by itself (counted
        in its .connections), so a handset that was power-cycled is set up again; INDI
        mounts show the reconnect as is_connected() going false instead."""
        return getattr(self.mount, "connections", None)

    # ------------------------------------------------------------ mount setup

    async def run(self) -> None:
        """Keep the mount connected and set up, retrying while it's off or unplugged."""
        last = None
        delay = RETRY_S
        held = False        # a client switched the mount off on purpose: leave it off
        while True:
            if self.ready and self._mount_connection() != self._setup_connection:
                log.info("Standalone: the mount reconnected; setting it up again")
                self.ready = False
            if (self.ready and not self.mount.is_connected()
                    and getattr(self.mount, "disconnected_by_client", lambda: False)()):
                # E.g. Disconnect in Ekos at the end of the night: reconnecting and unparking
                # it would undo that.
                log.info("Standalone: %s was disconnected by another program; not reconnecting "
                         "it until it's connected again or BorkedSight restarts", self.mount.device)
                self.ready, held, last = False, True, None
            if held and self.mount.is_connected():
                held = False                    # connected again (Ekos): set it up, unpark it
            if not held and self.mount.reachable() and not (self.ready and self.mount.is_connected()):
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
        self._setup_connection = self._mount_connection()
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
        self._site_pending = True
        self._push_soon()

    async def app_time(self, utc: datetime, offset_h: float) -> None:
        if not self.cfg.get("app_site_time"):
            return
        self.time = (utc, offset_h, time.monotonic())
        self._time_pending = True
        await self._set_clock(utc)
        self._push_soon()

    async def phone_site_time(self, utc: datetime, offset_h: float,
                              lat: float | None = None, lon_east: float | None = None) -> dict:
        """The location and time from a phone's browser (the web page opens with them), used
        like an app's (app_site_time). Every page load sends them, so only what's needed goes
        on: the time when this box's clock isn't synchronised (no internet, no GPS, no clock
        battery), or can't tell and is a minute or more off, and it isn't the time an app or
        phone already gave (each new date costs an Autostar ~20 s); the location when none
        was given yet or it moved. A synchronised clock is kept: a phone a minute off it is
        the one that's wrong (set by hand), and would otherwise reset the box's clock and the
        mount's. Returns what was done with each, for the log and the tests."""
        if not self.cfg.get("app_site_time"):
            return {"time": "off", "site": "off"}
        done = {"time": "not needed", "site": "not given"}
        if lat is not None and lon_east is not None:
            moved = self.site is None or max(abs(lat - self.site[0]),
                                             abs((lon_east - self.site[1] + 180) % 360 - 180)) >= SITE_MOVED_DEG
            if moved:
                log.info("Location from a phone: %.3f %+.3f", lat, lon_east)
                await self.app_site(lat, lon_east)
            done["site"] = "sent" if moved else "not needed"
        synced = system_clock_synced()
        if synced is False or (synced is None and abs(utc.timestamp() - time.time()) >= 60):
            known = None
            if self.time:
                given, _, received = self.time
                known = given + timedelta(seconds=time.monotonic() - received)
            if known is None or abs((utc - known).total_seconds()) >= 60:
                log.info("Time from a phone: %s (UTC%+.1f)", utc.isoformat(timespec="seconds"), offset_h)
                await self.app_time(utc, offset_h)
                done["time"] = "sent"
        return done

    def _push_soon(self) -> None:
        """Pass the app's site and time on to the mount in the background. The LX200 session
        waits for its actions, and an Autostar can take 20 s over a new date ("Updating
        Planetary Data"): the app's next commands mustn't wait that long."""
        if self.mount.is_connected() and (self._push_task is None or self._push_task.done()):
            self._push_task = asyncio.create_task(self._push_app_values())

    async def _push_app_values(self) -> None:
        await asyncio.sleep(APP_SETTLE_S)      # :SL and :SC can each complete the time
        try:
            while self.mount.is_connected() and (self._site_pending or self._time_pending):
                if self._site_pending:
                    self._site_pending = False
                    await self.mount.set_site(*self.site)
                if self._time_pending:
                    self._time_pending = False
                    utc, offset_h, received = self.time
                    await self.mount.set_time(utc + timedelta(seconds=time.monotonic() - received), offset_h)
        except Exception as e:
            log.warning("Passing the app's site/time to the mount failed: %s", e)

    async def _send_app_values(self) -> None:
        """Values the app sent before the mount was up. A GPS fix overrides them later."""
        self._site_pending = self._time_pending = False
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
