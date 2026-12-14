"""Talk to a Meade Autostar (or LX200-protocol) handset directly over its serial port.

An alternative to INDI's lx200autostar driver for the standalone box (config
mount.driver = "lx200-serial"). It offers the same operations as devices.Mount, plus what
INDI can't: alt/az slews, the handset's screen text (:ED#) and key presses (:EK).
Standard library only (termios), like the rest of the box.

Autostar quirks this works around (Seymour and Johansen on weasner.com, and our own tests
on a #497 with 43Eg firmware):

- Polled much faster than once or twice a second, the handset can answer with garbage, so
  every command goes through one queue with a minimum gap, and position and slew state
  (:GR#, :GD#, :D#) are polled every poll_interval_s (1.5 s: about 2 queries a second).
  Only stops (:Q#, :Qn#) skip the queue, and the next queued command still waits its gap.
- :GW# answers three characters with no '#', e.g. "AT0": alt-az, tracking, not aligned.
- An alt/az slew (:MA#) stops tracking; :AA# starts it again.
- :D# answers "\\x7f#" while slewing and "#" when done.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta

from .coords import alt_az, julian_date, norm_hours, parse_sexagesimal
from .devices import DeviceError

log = logging.getLogger(__name__)

SLEW_RATES = ["GUIDE", "CENTERING", "FIND", "MAX"]          # slowest first, like INDI's list
RATE_COMMANDS = {"GUIDE": ":RG#", "CENTERING": ":RC#", "FIND": ":RM#", "MAX": ":RS#"}
# Handset alignment (align()): screen words that mean it waits for ENTER, words that mean
# it asks for the home position, and how many ENTERs an alignment may take.
PROMPT_WORDS = ("enter", "center", "centre")     # not "select": the main menu says "Select Item"
HOME_WORDS = ("home", "level", "north", "put the telescop")   # 43Eg: "AltAz Align" / "Put the telescop"
# (:ED# shows only the first 16 characters, so its "...in home position, press ENTER" is never seen)
MAX_ALIGN_ENTERS = 6
SCREEN_TRIES = 5             # :ED# replies missed in a row before giving up on the handset
SCROLL_DOWN = 68             # :EK68# (MyScope's "Scroll list" sends it): at an alignment star, pick another
MAX_ALIGN_SKIPS = 4          # alignment stars in a row that may be passed over before giving up
# Stars each Setup > Align method aligns on, to tell "done" from "one star of two" by :GW#.
ALIGN_STARS = {"easy": 2, "one star": 1, "two star": 2}
MENU_START_S = 1.5           # how long :ES may take to leave the main menu before it counts as ignored
# Nudges (nudge_altaz): first guesses of each rate's speed in axis degrees per second, for
# :Mn# (altitude) and :Me# (azimuth; a bench test saw :Me# lower the azimuth). Learned from
# the handset's own alt/az after every nudge, sign included. (A DS-2114 moved 4.8 deg/s at MAX.)
NUDGE_GUESS = {"GUIDE": 0.008, "CENTERING": 0.07, "FIND": 0.5, "MAX": 4.5}
NUDGE_MAX_S = 6.0            # pick the slowest rate that gets there within this
NUDGE_MIN_S = 0.3            # shorter pulses than this are too ragged to bother with
# A big move at a rate whose speed is still a guess aims this far, so a wrong guess
# undershoots (the next solve finishes the job) rather than throwing the scope past the
# star, maybe into the trees.
NUDGE_CAUTIOUS_DEG = 1.0
NUDGE_FIRST_FRACTION = 0.6
NUDGE_RESTORE_RATE = "FIND"  # the rate left after a nudge when the one before it is unknown
FAILURES_TO_DISCONNECT = 3
REBOOT_FAILURES = 2          # missed polls in a row, then answers: maybe power-cycled
HIGH_PRECISION_RA = re.compile(r"\d\d:\d\d:\d\d")
LOW_PRECISION_RA = re.compile(r"\d\d:\d\d\.\d")

# Reply kinds: how to tell a reply is complete.
NONE = None        # no reply
CHAR = "char"      # one character: "1"/"0"
HASH = "hash"      # up to and including '#'
MS = "ms"          # "0", or "1<message>#" / "2<message>#" (goto refused)
SC = "sc"          # "0", or "1" + "Updating Planetary Data#" + "<blanks>#"


def _reply_length(kind, buf: bytearray) -> int | None:
    """Length of the complete reply at the start of buf, or None if not complete yet."""
    if not buf:
        return None
    if isinstance(kind, int):                    # fixed length, e.g. :GW# -> "AT0"
        return kind if len(buf) >= kind else None
    if kind == CHAR:
        return 1
    if kind == HASH:
        i = buf.find(b"#")
        return i + 1 if i >= 0 else None
    if kind == MS:
        if buf[0:1] == b"0":
            return 1
        i = buf.find(b"#")
        return i + 1 if i >= 0 else None
    if kind == SC:
        if buf[0:1] != b"1":
            return 1
        first = buf.find(b"#")
        second = buf.find(b"#", first + 1) if first >= 0 else -1
        return second + 1 if second >= 0 else None
    raise ValueError(f"unknown reply kind {kind!r}")


class Transport:
    """Bytes from the handset, buffered; subclasses write to it."""

    def __init__(self):
        self.buf = bytearray()
        self.closed = False
        self._event = asyncio.Event()

    def feed(self, data: bytes) -> None:
        self.buf += data
        self._event.set()

    def lost(self) -> None:
        self.closed = True
        self._event.set()

    def discard_input(self) -> None:
        self.buf.clear()

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def close(self) -> None:
        self.closed = True

    async def read_reply(self, kind, timeout: float, partial_ok: bool = False) -> bytes | None:
        """The next complete reply; None on timeout (or what arrived, with partial_ok)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            n = _reply_length(kind, self.buf)
            if n is not None:
                out = bytes(self.buf[:n])
                del self.buf[:n]
                return out
            if self.closed:
                raise OSError("serial port closed")
            remaining = deadline - loop.time()
            if remaining <= 0:
                if partial_ok and self.buf:
                    out = bytes(self.buf)
                    self.buf.clear()
                    return out
                return None
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), remaining)
            except asyncio.TimeoutError:
                pass


class SerialTransport(Transport):
    """A raw 8N1 serial port read through the event loop (Linux; termios)."""

    def __init__(self, port: str, baud: int):
        super().__init__()
        try:
            import fcntl
            import termios
        except ImportError:
            raise OSError("serial ports need Linux (no termios here)") from None
        self._termios = termios
        speed = getattr(termios, f"B{baud}", None)
        if speed is None:
            raise OSError(f"unsupported baud rate {baud}")
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(self.fd, termios.TIOCEXCL)           # keep other programs off the port
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0                                     # iflag: raw
            attrs[1] = 0                                     # oflag: raw
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0                                     # lflag: raw
            attrs[4] = attrs[5] = speed
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
            asyncio.get_running_loop().add_reader(self.fd, self._readable)
        except termios.error as e:                           # not a tty: not an OSError
            os.close(self.fd)
            code = e.args[0] if e.args and isinstance(e.args[0], int) else None
            raise OSError(code, f"not a serial port ({e.args[-1] if e.args else e})") from None
        except BaseException:
            os.close(self.fd)
            raise

    def _readable(self) -> None:
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self.feed(data)
        else:                                                # unplugged
            self.close()
            self.lost()

    def write(self, data: bytes) -> None:
        if self.closed:
            raise OSError("serial port closed")
        while data:
            try:
                n = os.write(self.fd, data)
            except BlockingIOError:
                time.sleep(0.005)                            # a few bytes at 9600 baud
                continue
            data = data[n:]

    def discard_input(self) -> None:
        super().discard_input()
        if not self.closed:
            try:
                self._termios.tcflush(self.fd, self._termios.TCIFLUSH)
            except OSError:
                pass

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            asyncio.get_running_loop().remove_reader(self.fd)
        except (RuntimeError, ValueError):
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass


def format_ra(ra_h: float) -> str:
    total = round(norm_hours(ra_h) * 3600) % 86400
    return f"{total // 3600:02d}:{total // 60 % 60:02d}:{total % 60:02d}"


def format_dec(dec: float) -> str:
    """sDD*MM:SS, for :Sd (high precision)."""
    dec = max(-90.0, min(90.0, dec))
    total = round(abs(dec) * 3600)
    return f"{'-' if dec < 0 else '+'}{total // 3600:02d}*{total // 60 % 60:02d}:{total % 60:02d}"


def format_dm(value: float, width: int, signed: bool) -> str:
    """sDD*MM / DDD*MM, for :St, :Sg, :Sa, :Sz. Unsigned values are angles: 359.995 -> 000*00."""
    total = round(abs(value) * 60)
    if not signed:
        total %= 360 * 60
    sign = ("-" if value < 0 else "+") if signed else ""
    return f"{sign}{total // 60:0{width}d}*{total % 60:02d}"


def _slew_state(reply: str | None) -> bool | None:
    """A :D# reply: True slewing ("\\x7f..#"), False done ("#"), None garbled or missing."""
    if reply is None or not reply.endswith("#"):
        return None
    bar = reply[:-1]
    if bar == "":
        return False
    return True if set(bar) == {"\x7f"} else None


def _parse(reply: str | None) -> float | None:
    if not reply:
        return None
    try:
        return parse_sexagesimal(reply.rstrip("#"))
    except ValueError:
        return None


class SerialLx200Mount:
    """An Autostar/LX200 handset on a serial port; the same interface as devices.Mount."""

    def __init__(self, cfg: dict, transport_factory=None):
        self.cfg = cfg
        self.port = cfg.get("serial_port") or "/dev/ttyUSB0"
        self.baud = int(cfg.get("serial_baud", 9600))
        self.poll_s = float(cfg.get("poll_interval_s", 1.5))
        self.gap_s = float(cfg.get("serial_gap_s", 0.25))
        self.retry_s = float(cfg.get("serial_retry_s", 5.0))
        self.connect_timeout_s = float(cfg.get("connect_timeout_s", 10.0))
        self.timeout_s = float(cfg.get("serial_timeout_s", 1.5))   # wait for a reply
        self._factory = transport_factory or (lambda: SerialTransport(self.port, self.baud))
        self.device = "LX200 serial"
        self.product: str | None = None
        self.firmware: str | None = None
        self.t: Transport | None = None
        self._lock = asyncio.Lock()           # one command/reply exchange at a time
        self._target_lock = asyncio.Lock()    # set target + act, without another target between
        self._last_cmd = 0.0
        self._connected = False
        self._connected_event = asyncio.Event()
        self._last_error = "not started"
        self._failures = 0
        self._pos: tuple[float, float] | None = None
        self._site: tuple[float, float] | None = None
        self._mount_type: str | None = None   # :GW# 1st char: A alt-az, P polar, G German
        self._tracking: bool | None = None
        self._aligned: str | None = None
        self._status_time = 0.0
        self._slewing = False                 # a goto of ours is under way
        self._handset_slewing = False         # :D# says it's slewing (e.g. a goto from the keypad)
        # Learned nudge speeds, axis degrees per second of :Mn# ("alt") / :Me# ("az") per rate.
        self._nudge_rate: dict[tuple[str, str], float] = {}
        self._stops = 0                       # stops sent out of turn; cancels queued starts
        self._rate_name: str | None = None    # the slew rate last set (the handset can't be asked)
        self.connections = 0                  # handshakes so far: a change means set it up again
        self._gps_warned = False
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        """Open the port and keep talking to the handset, in the background."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=2)
        if self.t:
            self.t.close()
        self._set_disconnected("closed")

    async def _run(self) -> None:
        last = None
        while True:
            try:
                if self.t is None or self.t.closed:
                    self._open()
                if not self._connected:
                    await self._handshake()
                    msg = f"{self.device} connected on {self.port}"
                else:
                    await self._poll()
                    msg = last
            except OSError as e:
                if self.t:
                    self.t.close()
                self.t = None
                busy = " (is INDI's lx200autostar driver using it?)" if getattr(e, "errno", None) == 16 else ""
                msg = f"can't use {self.port}: {e.strerror or e}{busy}"
                self._set_disconnected(msg)
            except DeviceError as e:
                msg = str(e)
                self._set_disconnected(msg)
            except Exception as e:                           # keep the loop alive, whatever happens
                log.exception("Mount: unexpected error talking to %s", self.port)
                if self.t:
                    self.t.close()
                self.t = None
                msg = f"error on {self.port}: {e}"
                self._set_disconnected(msg)
            if msg != last:
                log.info("Mount: %s", msg)
                last = msg
            await asyncio.sleep(self.poll_s if self._connected else self.retry_s)

    def _open(self) -> None:
        if self.t:
            self.t.close()
        self.t = self._factory()

    def _set_disconnected(self, why: str) -> None:
        if self._connected:
            log.warning("Mount disconnected: %s", why)
        self._connected = False
        self._connected_event.clear()
        self._last_error = why
        self._slewing = False
        self._handset_slewing = False

    async def _handshake(self) -> None:
        product = await self._query(":GVP#", HASH)
        if not product:
            raise DeviceError(f"no reply from the handset on {self.port} (is it switched on?)")
        self.product = product.rstrip("#").strip() or "LX200"
        self.firmware = ((await self._query(":GVN#", HASH)) or "").rstrip("#").strip() or None
        await self._ensure_high_precision()
        await self._read_site()
        await self._read_status()
        self.device = f"{self.product} {self.firmware}" if self.firmware else self.product
        self._failures = 0
        await self._refresh_position()        # so a position is there as soon as we're connected
        self._rate_name = None                # maybe power-cycled: back at its own default
        self.connections += 1
        self._connected = True
        self._connected_event.set()

    async def _ensure_high_precision(self) -> None:
        """Switch the handset to high precision (:U# toggles it) if a clean :GR# reply shows
        it's in low precision, then check. A garbled reply mustn't trigger the toggle."""
        toggled = False
        for _ in range(4):
            text = ((await self._query(":GR#", HASH)) or "").rstrip("#")
            if HIGH_PRECISION_RA.fullmatch(text):
                return
            if LOW_PRECISION_RA.fullmatch(text) and not toggled:
                log.info("Mount: switching the handset to high precision")
                await self._query(":U#", NONE)
                toggled = True
        log.warning("Mount: couldn't confirm the handset is in high precision; positions may be coarse")

    async def _poll(self) -> None:
        failures = self._failures
        await self._refresh_position()
        if failures >= REBOOT_FAILURES and self._failures == 0:
            # Silent for a few seconds, then answering again: the handset may have been
            # power-cycled, back at its boot-time date, time and site. Start afresh, so
            # whoever set it up (standalone) sees connections change and does so again.
            log.info("Mount: the handset is answering again after %d missed polls; reconnecting", failures)
            await self._handshake()
            return
        if not self._slewing:                 # our own gotos poll :D# themselves
            moving = _slew_state(await self._query(":D#", HASH))
            if moving is not None:
                self._handset_slewing = moving
        if time.monotonic() - self._status_time > 10:
            await self._read_status()

    async def _refresh_position(self) -> None:
        ra = _parse(await self._query(":GR#", HASH))
        dec = _parse(await self._query(":GD#", HASH)) if ra is not None else None
        if ra is None or dec is None:
            self._failures += 1
            if self._failures >= FAILURES_TO_DISCONNECT:
                raise DeviceError("the handset stopped answering")
            return
        self._failures = 0
        self._pos = (norm_hours(ra), dec)

    async def _read_site(self) -> None:
        lat = _parse(await self._query(":Gt#", HASH))
        west = _parse(await self._query(":Gg#", HASH))        # LX200 longitudes are positive west
        if lat is not None and west is not None:
            self._site = (lat, (-west + 180.0) % 360.0 - 180.0)

    async def _read_status(self) -> None:
        reply = await self._query(":GW#", 3, partial_ok=True)
        self._status_time = time.monotonic()
        if reply and len(reply) >= 2 and reply[0] in "APG":
            self._mount_type = reply[0]
            self._tracking = reply[1] == "T"
            self._aligned = reply[2:3] or None

    # ------------------------------------------------------------- serial I/O

    async def _query(self, cmd: str, kind, timeout: float | None = None, partial_ok: bool = False,
                     cancelled=None) -> str | None:
        """Send one command and return its reply (None: no reply in time, or none expected).
        cancelled(): checked when its turn comes; if true, nothing is sent."""
        async with self._lock:
            t = self.t
            if t is None or t.closed:
                raise DeviceError("mount not connected")
            wait = self._last_cmd + self.gap_s - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if cancelled is not None and cancelled():
                log.debug("Mount -- %s (cancelled)", cmd)
                return None
            t.discard_input()
            log.debug("Mount -> %s", cmd)
            try:
                t.write(cmd.encode("latin-1"))
                reply = None if kind is NONE else await t.read_reply(kind, timeout or self.timeout_s, partial_ok)
            finally:
                self._last_cmd = time.monotonic()
            log.debug("Mount <- %r", reply)
            return reply.decode("latin-1") if reply is not None else None

    async def _expect_one(self, cmd: str, what: str) -> None:
        reply = await self._query(cmd, CHAR)
        if reply != "1":
            raise DeviceError(f"the handset rejected the {what} ({cmd} -> {reply!r})")

    async def _wait_slew(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            await asyncio.sleep(self.poll_s)
            reply = await self._query(":D#", HASH)
            if reply is not None and reply.rstrip("#") == "":
                return
            if time.monotonic() > deadline:
                raise DeviceError(f"mount did not finish within {timeout:.0f} s")

    # ------------------------------------------------------------- devices.Mount interface

    def identify(self) -> str:
        return self.device

    def reachable(self) -> bool:
        """Worth trying to set up (INDI mounts: the INDI server is up). Always, for a port."""
        return True

    async def resolve(self) -> str:
        """Wait until the handset answers (starting the connection if needed)."""
        self.start()
        if not self._connected:
            try:
                await asyncio.wait_for(self._connected_event.wait(), self.connect_timeout_s)
            except asyncio.TimeoutError:
                raise DeviceError(f"mount not connected: {self._last_error}") from None
        return self.device

    def is_connected(self) -> bool:
        return self._connected

    async def prepare(self, gps_device: str | None = None, unpark: bool = False) -> None:
        if gps_device and not self._gps_warned:
            log.info("Mount: gps_device is for INDI mounts; with a serial mount the GPS reaches "
                     "it through the box's clock (standalone.system_time)")
            self._gps_warned = True
        await self.resolve()

    def parked(self) -> bool | None:
        return None                                          # Autostar: no park over LX200

    async def unpark(self) -> None:
        return None

    async def set_site(self, lat: float, lon_east: float) -> bool:
        if not self._connected:
            return False
        west = (-lon_east) % 360.0
        log.info("Mount site: lat %+.4f, long %.4f E", lat, (lon_east + 180.0) % 360.0 - 180.0)
        await self._expect_one(f":St{format_dm(lat, 2, True)}#", "latitude")
        await self._expect_one(f":Sg{format_dm(west, 3, False)}#", "longitude")
        await self._read_site()
        return True

    async def set_time(self, utc: datetime, offset_h: float) -> bool:
        """UTC (a datetime) and the local offset (hours east of UTC)."""
        if not self._connected:
            return False
        local = utc + timedelta(hours=offset_h)
        lx_offset = -offset_h                                # LX200: hours added to local time to get UTC
        log.info("Mount time: %s UTC (offset %+.2f h)", utc.strftime("%Y-%m-%dT%H:%M:%S"), offset_h)
        await self._expect_one(f":SG{lx_offset:+05.1f}#", "UTC offset")
        await self._expect_one(f":SL{local:%H:%M:%S}#", "local time")
        reply = await self._query(f":SC{local:%m/%d/%y}#", SC, timeout=20, partial_ok=True)
        if not reply or reply[0] != "1":
            raise DeviceError(f"the handset rejected the date ({reply!r})")
        back = _parse(await self._query(":GG#", HASH))
        if back is not None and abs(back - lx_offset) > 0.01:
            log.warning("Mount: the handset reports UTC offset %+.1f after being sent %+.1f; its "
                        "Daylight Saving setting is probably on (turn it off on the handset)",
                        -back, offset_h)
        return True

    def position(self) -> tuple[float, float] | None:
        """The handset's own belief of where it points, JNow (RA h, Dec deg)."""
        return self._pos if self._connected else None

    def position_unset(self) -> bool:
        return self._connected and self._pos == (0.0, 0.0)

    def is_altaz(self) -> bool:
        kind = str(self.cfg.get("type") or "auto").lower()
        if kind != "auto":
            return kind.startswith("alt")
        return self._mount_type == "A"

    def is_slewing(self) -> bool:
        """A goto of ours, or a slew the handset reported at the last poll (from its keypad,
        or one still finishing after a cancelled goto)."""
        return self._connected and (self._slewing or self._handset_slewing)

    def pier_side(self) -> str | None:
        return None

    def site(self) -> tuple[float, float] | None:
        return self._site

    async def goto(self, ra_h: float, dec: float) -> None:
        await self.resolve()
        async with self._target_lock:
            log.info("Mount goto RA %.5fh Dec %+.4f", ra_h, dec)
            await self._expect_one(f":Sr{format_ra(ra_h)}#", "target RA")
            await self._expect_one(f":Sd{format_dec(dec)}#", "target Dec")
            reply = await self._query(":MS#", MS, timeout=3)
            if reply is None:
                raise DeviceError("no reply to the goto")
            if reply != "0":
                why = reply[1:].rstrip("#").strip() or {"1": "below the horizon",
                                                        "2": "above the upper limit"}.get(reply[0], reply)
                raise DeviceError(f"the handset refused the goto: {why}")
            self._slewing = True
        try:
            await self._wait_slew(float(self.cfg.get("slew_timeout_s", 300)))
        finally:
            self._slewing = False
        await self._refresh_position()

    async def sync(self, ra_h: float, dec: float) -> None:
        """Tell the handset it points at (ra, dec). position() then shows what the handset
        really reports afterwards (an unaligned Autostar may ignore a sync), not an echo."""
        await self.resolve()
        async with self._target_lock:
            log.info("Mount sync RA %.5fh Dec %+.4f", ra_h, dec)
            await self._expect_one(f":Sr{format_ra(ra_h)}#", "target RA")
            await self._expect_one(f":Sd{format_dec(dec)}#", "target Dec")
            if await self._query(":CM#", HASH, timeout=3) is None:
                raise DeviceError("no reply to the sync")
        await self._refresh_position()

    def _send_now(self, cmd: str) -> bool:
        """Write a stop at once, without waiting its turn in the queue (it has no reply, so
        it can't take another command's). Starts still queued are dropped, and the next
        queued command waits out the gap after this one."""
        t = self.t
        if t is None or t.closed:
            return False
        self._stops += 1
        log.debug("Mount -> %s (out of turn)", cmd)
        try:
            t.write(cmd.encode("latin-1"))
        except OSError as e:
            log.warning("Mount: %s failed: %s", cmd, e)
            return False
        finally:
            self._last_cmd = time.monotonic()
        return True

    async def abort(self) -> None:
        """Stop all motion at once."""
        if self.t is not None and not self.t.closed:
            log.info("Mount abort")
            self._send_now(":Q#")

    async def set_tracking(self, on: bool) -> None:
        """Start tracking if the handset says it isn't (alt-az only: :AA#). Turning tracking
        off isn't supported (Land mode would do it, and stick)."""
        if not on or not self._connected:
            return
        await self._read_status()
        if self._tracking is False and self._mount_type == "A":
            log.info("Mount: starting tracking (:AA#)")
            await self._query(":AA#", NONE)
            await self._read_status()

    async def move(self, direction: str, start: bool) -> None:
        """direction in n/s/e/w; start=False stops that axis. Alt-az: n/s is altitude.

        Stops go out at once (even if the handset stopped answering polls, and quietly if
        there's no port, like devices.Mount); a start still waiting for its turn when a stop
        goes out is dropped, so it can't start the mount after its own stop."""
        if direction not in ("n", "s", "e", "w"):
            raise ValueError(f"bad direction {direction!r}")
        if not start:
            self._send_now(f":Q{direction}#")
            return
        if not self._connected:
            raise DeviceError("mount not connected")
        stops = self._stops
        await self._query(f":M{direction}#", NONE, cancelled=lambda: self._stops != stops)

    def slew_rates(self) -> list[str]:
        return list(SLEW_RATES)

    async def set_slew_rate_name(self, name: str) -> None:
        if name in RATE_COMMANDS and self._connected:
            await self._query(RATE_COMMANDS[name], NONE)
            self._rate_name = name

    async def set_slew_rate(self, fraction: float) -> None:
        idx = round(max(0.0, min(1.0, fraction)) * (len(SLEW_RATES) - 1))
        await self.set_slew_rate_name(SLEW_RATES[idx])

    # ------------------------------------------------------------- Autostar extras

    async def altaz(self) -> tuple[float, float] | None:
        """The handset's altitude and azimuth (degrees, azimuth from north through east)."""
        await self.resolve()
        alt = _parse(await self._query(":GA#", HASH))
        az = _parse(await self._query(":GZ#", HASH))
        return None if alt is None or az is None else (alt, az % 360.0)

    async def goto_altaz(self, alt: float, az: float) -> None:
        """Slew to an altitude/azimuth (no alignment needed: the handset counts from its
        level, north-facing start), then restart tracking, which :MA# stops."""
        if not 0.0 <= alt <= 90.0:
            raise ValueError(f"altitude {alt} out of range")
        await self.resolve()
        async with self._target_lock:
            log.info("Mount goto alt %.2f az %.2f", alt, az % 360.0)
            await self._expect_one(f":Sa{format_dm(alt, 2, True)}#", "target altitude")
            await self._expect_one(f":Sz{format_dm(az % 360.0, 3, False)}#", "target azimuth")
            reply = await self._query(":MA#", CHAR, timeout=3)
            if reply != "0":
                raise DeviceError(f"the handset refused the alt/az goto ({reply!r})")
            self._slewing = True
        try:
            await self._wait_slew(float(self.cfg.get("slew_timeout_s", 300)))
        finally:
            self._slewing = False
        if self._mount_type == "A":
            await self._query(":AA#", NONE)
        await self._read_status()
        await self._refresh_position()

    def _nudge_speed(self, axis: str, rate: str) -> float:
        """Axis degrees per second that :Mn# (alt) or :Me# (az) moves at this rate."""
        learned = self._nudge_rate.get((axis, rate))
        return learned if learned else NUDGE_GUESS[rate] * (-1.0 if axis == "az" else 1.0)

    def _tracking_drift(self, pos: tuple[float, float] | None, jd0: float, jd1: float) -> tuple[float, float]:
        """How far sidereal tracking alone turns the alt and az axes of an alt-az mount that
        tracks pos (RA h, Dec deg) from jd0 to jd1; (0, 0) if it isn't tracking or that's unknown.
        At the guide rate tracking is as fast as a nudge, so it mustn't count as the nudge's."""
        if not (self._tracking and self.is_altaz()) or self._site is None or pos is None or pos == (0.0, 0.0):
            return 0.0, 0.0
        alt0, az0 = alt_az(*pos, *self._site, jd0)
        alt1, az1 = alt_az(*pos, *self._site, jd1)
        return alt1 - alt0, (az1 - az0 + 180.0) % 360.0 - 180.0

    async def nudge_altaz(self, d_alt: float, d_az: float) -> tuple[float, float]:
        """Move about d_alt / d_az axis degrees (azimuth from north through east) with timed
        :Mn/s/e/w# pulses, as the arrow keys would - so it also works at a handset alignment
        prompt, where a goto would end the alignment. Returns how far the handset says it
        moved, and learns each axis's speed and direction at the rate used from that.

        Raises DeviceError if the handset didn't move at all."""
        await self.resolve()
        rate = SLEW_RATES[-1]
        for r in SLEW_RATES:                       # the slowest that gets there in NUDGE_MAX_S
            if max(abs(d_alt) / abs(self._nudge_speed("alt", r)),
                   abs(d_az) / abs(self._nudge_speed("az", r))) <= NUDGE_MAX_S:
                rate = r
                break
        plan: dict[str, tuple[str, float, float]] = {}       # axis -> (direction, seconds, sign)
        for axis, delta in (("alt", d_alt), ("az", d_az)):
            speed = self._nudge_speed(axis, rate)
            aim = abs(delta)
            if (axis, rate) not in self._nudge_rate and aim > NUDGE_CAUTIOUS_DEG:
                aim *= NUDGE_FIRST_FRACTION
            secs = min(aim / abs(speed), NUDGE_MAX_S)
            if secs < NUDGE_MIN_S:
                continue
            plus, minus = ("n", "s") if axis == "alt" else ("e", "w")
            forward = (delta > 0) == (speed > 0)
            plan[axis] = (plus if forward else minus, secs, 1.0 if forward else -1.0)
        if not plan:
            return 0.0, 0.0
        before = await self.altaz()
        jd_before, tracked = julian_date(), self._pos
        restore = self._rate_name or NUDGE_RESTORE_RATE
        await self.set_slew_rate_name(rate)
        log.info("Mount: nudging alt %+.3f az %+.3f deg at %s (%s)", d_alt, d_az, rate,
                 ", ".join(f":M{d}# {s:.1f} s" for d, s, _ in plan.values()))
        # A stop drops the starts still queued (see move()), but this nudge's own stops mustn't:
        # a short pulse's stop can go out while the other axis's start waits behind a poll.
        # A stop from elsewhere (an app arrow, an abort) still drops them.
        stops, own = self._stops, 0

        async def pulse(direction: str, secs: float) -> None:
            nonlocal own
            if not self._connected:
                raise DeviceError("mount not connected")
            await self._query(f":M{direction}#", NONE, cancelled=lambda: self._stops - own != stops)
            try:
                await asyncio.sleep(secs)
            finally:
                sent = self._stops
                self._send_now(f":Q{direction}#")
                own += self._stops - sent

        await asyncio.gather(*(pulse(d, s) for d, s, _ in plan.values()))
        await asyncio.sleep(0.5)                   # let the motors run down
        if restore != rate:                        # leave the keypad arrows at a usable speed
            await self.set_slew_rate_name(restore)
        after = await self.altaz()
        if before is None or after is None:
            return 0.0, 0.0
        drift_alt, drift_az = self._tracking_drift(tracked, jd_before, julian_date())
        moved = {"alt": after[0] - before[0] - drift_alt,
                 "az": (after[1] - before[1] - drift_az + 180.0) % 360.0 - 180.0}
        expected = sum(abs(self._nudge_speed(a, rate)) * s for a, (_, s, _) in plan.items())
        # A speed still guessed may be far off (a slower handset, weak batteries): only well
        # under it is a stall. A tenth is also the slowest the learning below believes.
        stall = 0.2 if all((a, rate) in self._nudge_rate for a in plan) else 0.1
        if expected > 0.02 and sum(abs(moved[a]) for a in plan) < stall * expected:
            raise DeviceError(f"the handset didn't move for a nudge at {rate} "
                              f"(alt {moved['alt']:+.3f}, az {moved['az']:+.3f} deg)")
        for axis, (_, secs, sign) in plan.items():
            speed = moved[axis] / (secs * sign)
            guess = NUDGE_GUESS[rate]
            if guess / 10 <= abs(speed) <= guess * 10:
                self._nudge_rate[(axis, rate)] = speed
        log.info("Mount: the nudge moved alt %+.3f az %+.3f deg", moved["alt"], moved["az"])
        return moved["alt"], moved["az"]

    async def screen(self) -> tuple[str, str] | None:
        """The two 16-character lines on the handset's display (:ED#)."""
        await self.resolve()
        reply = await self._query(":ED#", HASH)
        if not reply:
            return None
        text = reply.rstrip("#")[1:]                         # 1st byte varies (cursor/state?)
        return text[:16].rstrip(), text[16:32].strip()

    async def _screen_patiently(self, tries: int = SCREEN_TRIES) -> tuple[str, str] | None:
        """screen(), asking again after a missed reply: the 43Eg sometimes doesn't answer
        :ED# while it slews. None only if it misses `tries` in a row."""
        for attempt in range(tries):
            if attempt:
                log.info("Mount: the handset didn't show its screen; asking again (%d/%d)", attempt + 1, tries)
                await asyncio.sleep(self.poll_s)
            screen = await self.screen()
            if screen is not None:
                return screen
        return None

    async def press_key(self, code: int) -> None:
        """Press a handset key (:EK<code>#): 13 Enter, 9 Mode, 48-57 digits 0-9."""
        await self.resolve()
        log.info("Mount: pressing handset key %d", code)
        await self._query(f":EK{int(code)}#", NONE)

    # The handset's menu, as MyScope reads it. :EQ<addr># is undocumented: it returns
    # "<next sibling> <first child or 0> <name>#" for the menu item stored at addr (sibling
    # lists are circular; :EQ0# is the first top-level item). :ES<addr># runs that item, as if
    # it had been picked from the menu; the handset ignores it until it is past its startup
    # prompt. Addresses differ between firmware versions, so look them up, never hard-code them.

    async def main_menu(self, confirm: int = 3, max_presses: int = 15) -> tuple[str, str]:
        """Press MODE until the screen stops changing: that is the main menu. Returns the
        screen. MODE also cancels whatever the handset was doing (an alignment, a goto)."""
        await self.resolve()
        log.info("Mount: backing the handset out to its main menu")
        before = await self._screen_patiently()
        same = 0
        for _ in range(max_presses):
            if before is None:
                break
            await self._query(":EK9#", NONE)
            after = await self._screen_patiently()
            same = same + 1 if after == before else 0
            if same >= confirm:
                return after
            before = after
        raise DeviceError("the handset's screen never settled on its main menu"
                          if before is not None else "the handset didn't show its screen")

    async def menu_item(self, address: int) -> tuple[int, int, str]:
        """(next sibling, first child or 0, name) of the menu item at address."""
        await self.resolve()
        reply = await self._query(f":EQ{int(address)}#", HASH)
        m = re.match(r"\s*(\d+) (\d+) (.*)#$", reply or "", re.S)
        if not m:
            raise DeviceError(f"the handset didn't describe menu item {address} ({reply!r})")
        return int(m.group(1)), int(m.group(2)), m.group(3).strip()

    async def menu_children(self, first: int = 0) -> list[tuple[int, int, str]]:
        """The items of one menu level as (address, first child, name), starting from its
        first item (0: the top level)."""
        items: list[tuple[int, int, str]] = []
        first_reply = None
        seen, address = set(), first
        while address not in seen and len(items) < 100:
            seen.add(address)
            reply = await self.menu_item(address)
            if reply == first_reply:                   # :EQ0#'s item again, at its real address
                items[0] = (address, reply[1], reply[2])
                break
            first_reply = first_reply or reply
            items.append((address, reply[1], reply[2]))
            address = reply[0]
        return items

    async def find_menu(self, *path: str) -> int:
        """The address of a menu item by its names from the top, e.g. ("Setup", "Align",
        "One Star"); names are matched ignoring case."""
        first = 0
        address = None
        for depth, want in enumerate(path):
            if depth and not first:
                raise DeviceError(f"handset menu {' > '.join(path[:depth])} has no sub-menu")
            items = await self.menu_children(first)
            match = [it for it in items if it[2].lower() == want.lower()]
            if not match:
                names = ", ".join(it[2] for it in items)
                raise DeviceError(f"no {want!r} in the handset menu {' > '.join(path[:depth]) or '(top)'}"
                                  f" (it has {names})")
            address, first, _ = match[0]
        if address is None:
            raise ValueError("no menu path given")
        return address

    async def run_menu(self, *path: str) -> tuple[str, str]:
        """Run a handset menu item, e.g. run_menu("Event", "Moonset"), and return the screen
        it leaves. Backs the handset out to its main menu first (which cancels what it was
        doing). Items that move the scope (Align, Park, ...) move it."""
        address = await self.find_menu(*path)
        menu = await self.main_menu()
        log.info("Mount: running handset menu %s (%d)", " > ".join(path), address)
        await self._query(f":ES{address}#", NONE)
        deadline = time.monotonic() + MENU_START_S
        while True:
            screen = await self._screen_patiently()
            if screen is None:
                raise DeviceError("the handset didn't show its screen")
            if screen != menu:
                return screen
            if time.monotonic() >= deadline:           # it may just be slow to redraw; then not
                raise DeviceError(f"the handset ignored the request to run {' > '.join(path)}")
            await asyncio.sleep(self.poll_s)

    async def _aligned_stars(self) -> int:
        """:GW#'s third character: 0 = not aligned, 1/2/3 = stars aligned on so far."""
        await self._read_status()
        # isdecimal, not isdigit: a garbled reply's latin-1 "²" is a digit that int() refuses
        return int(self._aligned) if self._aligned and self._aligned.isdecimal() else 0

    async def align(self, method: str = "Easy", progress=None, at_star=None) -> str:
        """Run the handset's own alignment (Setup > Align > method) and answer its prompts.

        The handset picks the stars (Easy) and slews to each. The screens are read by
        keywords and every new one is reported through progress(text). At each star prompt
        at_star(text), if given, is awaited first (to solve, and center the star with
        nudge_altaz); if it returns False (no solve there, or too far off), Scroll Down asks the
        handset for another star, otherwise ENTER accepts this one. Without at_star, ENTER
        is pressed where the handset stopped, so the alignment is only as good as the start
        position (level, facing north).

        Returns the final screen. Raises DeviceError if the handset reports a failure, asks
        for something this can't answer, or doesn't finish within align_timeout_s.
        """
        say = progress or (lambda text: None)
        settle = float(self.cfg.get("align_prompt_s", 3.0))
        timeout = float(self.cfg.get("align_timeout_s", 600))
        await self.resolve()
        needed = ALIGN_STARS.get(method.strip().lower())       # None: a method not known here
        screen = await self.run_menu("Setup", "Align", method)
        # Starting an alignment should drop the old one; if :GW# still counts stars from it,
        # it can't tell this alignment's progress, so only "Successful" will do.
        base = await self._aligned_stars()

        async def finished() -> bool:
            stars = await self._aligned_stars()
            return stars > base and (needed is None or stars >= needed)

        async def done(text: str) -> str:
            await self._read_status()
            await self._refresh_position()
            return text

        deadline = time.monotonic() + timeout
        enters = skips = 0
        last = None
        words = ""                   # everything shown since the last ENTER or motion
        still_since = time.monotonic()
        while True:
            text = " ".join(t for t in screen if t)
            if text != last:
                say(text)
                last = text
            low = text.lower()
            if "success" in low:
                return await done(text)
            if "fail" in low or "error" in low:
                raise DeviceError(f"the handset's alignment failed: {text}")
            if time.monotonic() > deadline:
                raise DeviceError(f"the alignment didn't finish within {timeout:.0f} s; the handset shows {text!r}")
            moving = _slew_state(await self._query(":D#", HASH))
            if moving or "slewing" in low:
                words, still_since = "", time.monotonic()
            elif moving is None:
                pass                 # no answer to :D#: don't take that for "stopped"; look again
            elif "select item" in low:
                # Back at the menu: it may have shown "Successful" between two of our looks -
                # but MODE on the keypad (or a dropped alignment) lands here too, even before
                # the first ENTER (otherwise that would wait out align_timeout_s).
                if await finished():
                    return await done(text)
                raise DeviceError(f"the handset went back to its menu ({text!r}) without finishing the "
                                  f"alignment (cancelled on the handset?)")
            elif enters and not base and needed and await finished():
                return await done(text)     # aligned on every star by its own account
            else:
                words += " " + low
                if time.monotonic() - still_since >= settle and any(w in words for w in PROMPT_WORDS + HOME_WORDS):
                    if any(w in words for w in HOME_WORDS):
                        where = await self.altaz()
                        if where is None or abs(where[0]) > 0.5 or min(where[1], 360 - where[1]) > 0.5:
                            raise DeviceError(f"the handset asks for its home position ({text!r}) but the "
                                              f"scope has moved since power-up; answer it on the handset")
                    elif at_star is not None and await at_star(text) is False:
                        skips += 1
                        if skips > MAX_ALIGN_SKIPS:
                            raise DeviceError(f"couldn't use {MAX_ALIGN_SKIPS + 1} alignment stars in a row "
                                              f"({text!r}: not solved, or too far off to tell the handset; "
                                              f"the log says which); finish it on the handset")
                        log.info("Mount: alignment prompt %r: asking the handset for another star", text)
                        await self._query(f":EK{SCROLL_DOWN}#", NONE)
                        words, still_since = "", time.monotonic()
                        await asyncio.sleep(self.poll_s)
                        screen = await self._screen_patiently()
                        if screen is None:
                            raise DeviceError("the handset stopped showing its screen during the alignment")
                        continue
                    skips = 0
                    enters += 1
                    if enters > MAX_ALIGN_ENTERS:
                        raise DeviceError(f"the alignment is still asking after {MAX_ALIGN_ENTERS} ENTERs "
                                          f"({text!r}); finish it on the handset")
                    log.info("Mount: alignment prompt %r: pressing ENTER", text)
                    await self._query(":EK13#", NONE)
                    words, still_since = "", time.monotonic()
            await asyncio.sleep(self.poll_s)
            screen = await self._screen_patiently()
            if screen is None:
                raise DeviceError(f"the handset stopped showing its screen during the alignment "
                                  f"(no reply {SCREEN_TRIES} times running; it last showed {text!r})")


def make_mount(indi, cfg: dict):
    """The mount driver the config asks for: INDI (default) or a serial LX200 handset."""
    driver = str(cfg.get("driver") or "indi").lower()
    if driver == "indi":
        from .devices import Mount
        return Mount(indi, cfg)
    if driver in ("lx200-serial", "serial", "autostar"):
        return SerialLx200Mount(cfg)
    raise ValueError(f"unknown mount.driver {driver!r} (use \"indi\" or \"lx200-serial\")")
