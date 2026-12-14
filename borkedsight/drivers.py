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
no camera it's restarted now and then, to find one plugged in later; never in its first
minute, while it may still be starting up, and longer after each restart that brought no
device. A Raspberry Pi camera driver is stopped, and started again once it has let go of the
camera.

Other cameras' drivers are stopped only if BorkedSight started them (an earlier choice,
listed in a file next to the FIFO, which goes when indiserver stops), or if they'd hold the
Raspberry Pi camera the chosen driver needs. A camera driver in the INDI server's own list
(an imaging camera that Ekos uses through this server) is left running. With "Started by the
INDI server" chosen, the drivers BorkedSight started earlier are stopped.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import shutil
import socket
import time

from .config import CAMERA_DRIVERS, DRIVER_NAME
from .devices import driver_of

log = logging.getLogger(__name__)

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
SETTLE_S = 8.0              # after connecting, for running drivers to define their devices
RETRY_S = (30, 60, 120, 300)   # restarting a driver that shows no camera: 30 s, then longer
POLL_S = 2.0
STARTUP_S = 60.0            # a driver process this young may still be defining its devices
STARTUP_MAX_S = 300.0       # ...doubled after each restart that brought no device, up to this
HANDOVER_S = 15.0           # the longest wait for a stopped Pi camera driver to let the camera go
# A driver as the INDI server's own list spells it, maybe with its path ("stop" must match it)
DRIVER_PATH = re.compile(r"[A-Za-z0-9_./-]*indi_[A-Za-z0-9_.-]+")
# Drivers for the Raspberry Pi camera: only one of them can open it at a time
PI_CAMERA_DRIVERS = frozenset({"indi_libcamera_ccd", "indi_pylibcamera"})
STARTED_FILE = "started"    # next to the FIFO: the drivers BorkedSight started there


def is_local(host) -> bool:
    """Whether an INDI server at `host` runs on this box (Debian names it 127.0.1.1)."""
    host = str(host).lower()
    return host in LOCAL_HOSTS or host.startswith("127.") or host == socket.gethostname().lower()


def _processes():
    """(pid, its arguments) of each process this user may see; none without /proc."""
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue                    # gone meanwhile, or not ours to read
        if raw:
            yield pid, [a.decode(errors="replace") for a in raw.rstrip(b"\0").split(b"\0")]


def _parent(pid: str) -> str | None:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("PPid:"):
                    return line.split()[1]
    except (OSError, IndexError):
        pass
    return None


def process_age(driver: str, server: str | None = None) -> float | None:
    """Seconds since the youngest process running `driver` started (only the INDI server's,
    if its process id `server` is known: not another server's copy, or `strace indi_x`);
    None if none runs, or there's no /proc to tell. indi_pylibcamera runs as
    "python3 .../indi_pylibcamera"."""
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            uptime = float(f.read().split()[0])
        tick = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, AttributeError):
        return None
    ages = []
    for pid, args in _processes():
        # [python3, (-u,) .../indi_pylibcamera]: a script's interpreter may come first
        if not any(os.path.basename(a) == driver for a in args[:3]):
            continue
        if server is not None and _parent(pid) != server:
            continue                    # indiserver runs its drivers as its children
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            ages.append(uptime - int(fields[19]) / tick)    # field 22: its start, in ticks
        except (OSError, ValueError, IndexError):
            continue
    return min(ages) if ages else None


# indiserver's options that take a value: -l dir, -m MB, -d MB, -p port, -u socket, -f fifo, -r n
INDISERVER_VALUE_OPTIONS = frozenset("lmdpufr")


def indiserver_drivers(args: list[str]) -> dict[str, str]:
    """The drivers on an indiserver command line (its DRIVERS list, for indiserver.service):
    program name -> as the command line spells it (maybe with its path)."""
    out, i = {}, 1
    while i < len(args):
        a = args[i]
        if a.startswith("-") and len(a) > 1:
            if len(a) == 2 and a[1] in INDISERVER_VALUE_OPTIONS:
                i += 1                  # and its value
        else:
            out[os.path.basename(a)] = a
        i += 1
    return out


def server_process(fifo: str) -> tuple[str, list[str]] | None:
    """The process id and arguments of the INDI server using `fifo`; None if that can't be
    told (no /proc, or the server's process can't be seen)."""
    for pid, args in _processes():
        if os.path.basename(args[0]) == "indiserver" and fifo in args:
            return pid, args
    return None


def server_drivers(fifo: str) -> dict[str, str] | None:
    """The drivers the INDI server using `fifo` was started with (not through the FIFO), as
    indiserver_drivers gives them; None if that can't be told."""
    server = server_process(fifo)
    return indiserver_drivers(server[1]) if server else None


class DriverManager:
    def __init__(self, indi, driver: str | None, fifo: str | None):
        self.indi = indi
        self.driver = driver or None
        # Only a local INDI server's FIFO is that server's
        self.fifo = fifo if fifo and is_local(indi.host) else None
        self.state = "not started by BorkedSight" if self.driver is None else "waiting for the INDI server"
        self.starts = 0             # times started since its camera was last seen
        self.stopped: set[str] = set()     # other drivers stopped on this connection
        self.handover: tuple[str, float] | None = None   # (Pi camera driver stopped, wait until)
        self.handed_over = False    # the chosen Pi camera driver was stopped before its restart
        self.last_note = None       # with no driver chosen: the last thing logged
        self.connected_at = 0.0
        self.installed: dict[str, bool] = {}   # _installed's answers on this connection
        self.configured = self.driver           # as the config says, for status()
        self.valid = self.driver is None or (isinstance(self.driver, str)
                                             and bool(DRIVER_NAME.fullmatch(self.driver)))
        if not self.valid:
            self.state = f"not started: {self.driver!r} isn't an INDI driver's name (indi_...)"
            log.warning("Camera driver: %s", self.state)
            self.driver = None      # as if none were chosen: earlier choices' drivers still stop

    def status(self) -> dict:
        return {"driver": self.configured,
                "label": CAMERA_DRIVERS.get(self.driver) if self.driver else None,
                "state": self.state}

    def _set(self, state: str, level: int = logging.INFO) -> None:
        if self.driver is None:     # only stopping earlier choices' drivers: the state stays
            if state != self.last_note:
                log.log(level, "Camera drivers: %s", state)
                self.last_note = state
        elif state != self.state:
            log.log(level, "Camera driver %s: %s", self.driver, state)
            self.state = state

    def _age(self, driver: str) -> float | None:
        """How long the INDI server's copy of `driver` has run (process_age)."""
        server = server_process(self.fifo) if self.fifo else None
        return process_age(driver, server[0] if server else None)

    def _installed(self, driver: str) -> bool:
        """Whether this box has the driver's program: on the PATH, or where the INDI server's
        own list says (/opt/indi_pylibcamera/bin/indi_pylibcamera). Asked once a connection:
        the second way reads /proc."""
        if driver not in self.installed:
            path = self._spelling(driver) if shutil.which(driver) is None else None
            self.installed[driver] = path is None or ("/" in path and os.access(path, os.X_OK))
        return self.installed[driver]

    def can_start(self) -> bool:
        return self.fifo is not None and os.path.exists(self.fifo)

    async def run(self) -> None:
        """Keep the chosen camera's driver running on the INDI server. With none chosen,
        only stop the ones BorkedSight started for an earlier choice."""
        # With none chosen, only BorkedSight's own INDI server matters; its FIFO may come later
        if self.driver is None and self.fifo is None:
            return
        connection = None
        settled_at = next_try = 0.0
        while True:
            if not self.indi.connected:
                if self.driver is not None:
                    self._set("waiting for the INDI server")
                await self.indi.wait_for(lambda: self.indi.connected, None)
            now = time.monotonic()
            if self.indi.connections != connection:     # a new connection: maybe a new server
                connection = self.indi.connections
                settled_at = next_try = now + SETTLE_S
                self.connected_at = now
                self.starts, self.stopped, self.installed = 0, set(), {}
                self.handover, self.handed_over = None, False
                if self.driver is not None:
                    self._set("connected; looking at the INDI server's drivers")
            if now >= settled_at:
                # First, so a Pi camera the old driver holds is free for the new one. Every
                # time: a slow driver may define its devices after the first look.
                self._stop_others()
                if self.driver is not None:
                    next_try = self._keep_running(now, next_try)
            await asyncio.sleep(POLL_S)

    def _keep_running(self, now: float, next_try: float) -> float:
        """Start the chosen driver if its camera doesn't show; returns when to look next."""
        mine = self.devices()
        if mine:
            self._set(f"running ({', '.join(mine)})")
            self.starts = 0                     # if it goes, start again from the shortest wait
            return now + RETRY_S[0]
        if now < next_try:
            return next_try
        if self.handover:
            other, until = self.handover
            if now < until and self._age(other) is not None:
                # Still holding the Pi camera: started now, the new driver couldn't open it
                self._set(f"waiting for {other} to let go of the camera")
                return now
            self.handover = None
        age = self._age(self.driver) if self.can_start() else None
        # Longer after each restart that brought no device: some drivers are just slow
        startup = min(STARTUP_S * 2 ** max(self.starts - 1, 0), STARTUP_MAX_S)
        # Running but still starting up (indi_pylibcamera can take a while, also from the
        # INDI server's own list), or just reconnected to and slow to define its devices
        # again: a restart now would only kill it
        wait = 0.0 if age is None else max(startup - age, STARTUP_S - (now - self.connected_at))
        if wait > 0:
            if self.starts == 0:        # after a restart the state says no camera was found
                self._set("starting")
            return now + wait
        if age is not None and self.driver in PI_CAMERA_DRIVERS and not self.handed_over \
                and self._installed(self.driver):
            # Stop it first and start it once it has let go of the camera, or the new copy
            # couldn't open it (indi_pylibcamera ignores SIGTERM for a while)
            if self._write(f"stop {self._spelling(self.driver)}\n"):
                self.handed_over = True
                self.handover = (self.driver, now + HANDOVER_S)
            return now
        self.handed_over = False
        self._start()
        return now + RETRY_S[min(max(self.starts, 1), len(RETRY_S)) - 1]

    def devices(self) -> list[str]:
        return [d for d in self.indi.devices() if driver_of(self.indi, d) == self.driver]

    def _start(self) -> None:
        """Start the driver, or restart it if it's running without a camera."""
        # First: on another box's INDI server (or Ekos's) the program needn't be on this one
        if not self.can_start():
            self._set("not running, and BorkedSight can't start drivers on this INDI server: "
                      "add it to the INDI server's drivers", logging.WARNING)
            return
        if not self._installed(self.driver):
            self._set(f"not installed on this box (no {self.driver} program)", logging.WARNING)
            return
        first = self.starts == 0
        name = self._spelling(self.driver)
        if self._write(f"stop {name}\nstart {name}\n"):
            self.starts += 1
            self._remember_started()
            # Only the first few restarts of a driver that finds no camera are worth reading
            log.log(logging.INFO if self.starts <= 3 else logging.DEBUG,
                    "Camera driver %s: %s", self.driver,
                    "starting it" if first else "no camera yet: restarting it to look again")
            self.state = "starting" if first else "no camera found yet (is it plugged in?)"

    def _stop_others(self) -> None:
        """The other cameras' drivers BorkedSight started (an earlier choice; also one that
        found no camera, so shows no device), and any that would hold the Pi camera the
        chosen one needs. Not if the chosen one can't be started."""
        if not self.can_start():
            return
        running = {driver_of(self.indi, d) for d in self.indi.devices()} & set(CAMERA_DRIVERS)
        started = self._started()
        others = (running | started) - {self.driver} - self.stopped
        if not others or (self.driver is not None and not self._installed(self.driver)):
            return
        own = server_drivers(self.fifo) if others & started else None
        for other in sorted(others):
            if other in started and other not in (own or ()):
                why = "BorkedSight started it for the camera chosen before"
            elif other in running and other in PI_CAMERA_DRIVERS and self.driver in PI_CAMERA_DRIVERS:
                why = "only one driver can open the Raspberry Pi camera"
            else:
                continue                # the INDI server's own: maybe the imaging camera
            if self._write(f"stop {self._spelling(other)}\n"):
                log.info("Stopped the camera driver %s (the camera chosen is %s): %s",
                         other, self.driver or "the INDI server's", why)
                self.stopped.add(other)         # otherwise tried again on the next look
                if other in started:
                    self._forget_started(other)
                if other in PI_CAMERA_DRIVERS and self.driver in PI_CAMERA_DRIVERS:
                    self.handover = (other, time.monotonic() + HANDOVER_S)

    def _spelling(self, driver: str) -> str:
        """`driver` as the INDI server's own list spells it, for a "stop" that matches it
        (indiserver compares names as given); just the name if it isn't in that list."""
        own = (server_drivers(self.fifo) or {}).get(driver, driver)
        return own if DRIVER_PATH.fullmatch(own) else driver

    def _started_path(self) -> str:
        return os.path.join(os.path.dirname(self.fifo), STARTED_FILE)

    def _started(self) -> set[str]:
        """The drivers BorkedSight started on this run of indiserver."""
        try:
            with open(self._started_path(), encoding="utf-8") as f:
                return {line.strip() for line in f if DRIVER_NAME.fullmatch(line.strip())}
        except OSError:
            return set()

    def _remember_started(self) -> None:
        """Note the driver as BorkedSight's, to stop if another camera is chosen later; only
        if it's sure not to be in the INDI server's own list (/proc shows the list)."""
        own = server_drivers(self.fifo)
        if own is None or self.driver in own or self.driver in self._started():
            return
        try:
            with open(self._started_path(), "a", encoding="utf-8") as f:
                f.write(self.driver + "\n")
        except OSError as e:
            # Only matters if the camera is changed later: this driver would keep running
            log.warning("Camera driver %s: can't note that BorkedSight started it (%s)", self.driver, e)

    def _forget_started(self, driver: str) -> None:
        rest = sorted(self._started() - {driver})
        try:
            with open(self._started_path(), "w", encoding="utf-8") as f:
                f.write("".join(d + "\n" for d in rest))
        except OSError as e:
            log.warning("Camera driver %s: can't update %s (%s)", driver, self._started_path(), e)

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
