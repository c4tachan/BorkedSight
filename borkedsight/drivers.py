"""Starting the guide camera's INDI driver: the Settings page's Camera choice.

indiserver.service runs indiserver with a control FIFO (indiserver -f): writing the line
"start indi_x" to it starts a driver, "stop indi_x" stops one. BorkedSight starts the chosen
camera's driver that way, so one card works with any of the cameras listed here, chosen on
the Settings page. Without the FIFO (an INDI server run by something else, such as Ekos)
the driver has to be running already; the choice then only says which camera to use.

indiserver runs a second copy of a driver it's told to start again, with the same device
names as the first. So a driver is only started while none of its devices shows, and a
"stop" goes first: a copy running without a device (no camera plugged in) is replaced, not
doubled. USB camera drivers look for cameras only when they start, so while the driver shows
no camera it's restarted now and then, to find one plugged in later.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import shutil
import time

from .config import CAMERA_DRIVERS
from .devices import driver_of

log = logging.getLogger(__name__)

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
SETTLE_S = 8.0              # after connecting, for running drivers to define their devices
RETRY_S = (30, 60, 120, 300)   # restarting a driver that shows no camera: 30 s, then longer
POLL_S = 2.0
# What goes into a FIFO line: an INDI driver's program name, nothing that could add an
# option or another command (the Settings page only offers CAMERA_DRIVERS; this is for a
# hand-edited config file).
DRIVER_NAME = re.compile(r"indi_[A-Za-z0-9_.-]+")


class DriverManager:
    def __init__(self, indi, driver: str | None, fifo: str | None):
        self.indi = indi
        self.driver = driver or None
        # Only a local INDI server's FIFO is that server's
        self.fifo = fifo if fifo and str(indi.host).lower() in LOCAL_HOSTS else None
        self.state = "not started by BorkedSight" if self.driver is None else "waiting for the INDI server"
        self.starts = 0             # times started since its camera was last seen
        self.valid = self.driver is None or bool(DRIVER_NAME.fullmatch(self.driver))
        if not self.valid:
            self.state = f"not started: {self.driver!r} isn't an INDI driver's name (indi_...)"
            log.warning("Camera driver: %s", self.state)

    def status(self) -> dict:
        return {"driver": self.driver, "label": CAMERA_DRIVERS.get(self.driver or ""),
                "state": self.state}

    def _set(self, state: str, level: int = logging.INFO) -> None:
        if state != self.state:
            log.log(level, "Camera driver %s: %s", self.driver, state)
            self.state = state

    def can_start(self) -> bool:
        return self.fifo is not None and os.path.exists(self.fifo)

    async def run(self) -> None:
        """Keep the chosen camera's driver running on the INDI server."""
        if self.driver is None or not self.valid:
            return
        connection = None
        settled_at = next_try = 0.0
        others_stopped = False
        while True:
            if not self.indi.connected:
                self._set("waiting for the INDI server")
                await self.indi.wait_for(lambda: self.indi.connected, None)
            now = time.monotonic()
            if self.indi.connections != connection:     # a new connection: maybe a new server
                connection = self.indi.connections
                settled_at = next_try = now + SETTLE_S
                self.starts, others_stopped = 0, False
            if now >= settled_at:
                if not others_stopped:
                    # First, so a Pi camera the old driver holds is free for the new one
                    others_stopped = True
                    self._stop_others()
                mine = self.devices()
                if mine:
                    self._set(f"running ({', '.join(mine)})")
                    self.starts = 0             # if it goes, start again from the shortest wait
                    next_try = now + RETRY_S[0]
                elif now >= next_try:
                    self._start()
                    next_try = now + RETRY_S[min(max(self.starts, 1), len(RETRY_S)) - 1]
            await asyncio.sleep(POLL_S)

    def devices(self) -> list[str]:
        return [d for d in self.indi.devices() if driver_of(self.indi, d) == self.driver]

    def _start(self) -> None:
        # First: on another box's INDI server (or Ekos's) the program needn't be on this one
        if not self.can_start():
            self._set("not running, and BorkedSight can't start drivers on this INDI server: "
                      "add it to the INDI server's drivers", logging.WARNING)
            return
        if shutil.which(self.driver) is None:
            self._set(f"not installed on this box (no {self.driver} program)", logging.WARNING)
            return
        first = self.starts == 0
        if self._write(f"stop {self.driver}\nstart {self.driver}\n"):
            self.starts += 1
            # Only the first few restarts of a driver that finds no camera are worth reading
            log.log(logging.INFO if self.starts <= 3 else logging.DEBUG,
                    "Camera driver %s: %s", self.driver,
                    "starting it" if first else "no camera yet: restarting it to look again")
            self.state = "starting" if first else "no camera found yet (is it plugged in?)"

    def _stop_others(self) -> None:
        """The other cameras' drivers, if they're running: they'd only use memory, and the Pi
        camera can't be opened by two at once. Not if the chosen one can't be started."""
        if not self.can_start() or shutil.which(self.driver) is None:
            return
        running = {driver_of(self.indi, d) for d in self.indi.devices()}
        others = sorted((running & set(CAMERA_DRIVERS)) - {self.driver})
        for other in others:
            log.info("Stopping the camera driver %s: the camera chosen is %s", other, self.driver)
            self._write(f"stop {other}\n")

    def _write(self, text: str) -> bool:
        try:
            # Non-blocking: with nobody reading (no indiserver), this fails rather than hangs
            fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            why = "the INDI server isn't running" if e.errno == errno.ENXIO else str(e)
            self._set(f"can't reach the INDI server's driver control ({why})", logging.WARNING)
            return False
        try:
            os.write(fd, text.encode())
        except OSError as e:
            self._set(f"can't write to the INDI server's driver control ({e})", logging.WARNING)
            return False
        finally:
            os.close(fd)
        return True
