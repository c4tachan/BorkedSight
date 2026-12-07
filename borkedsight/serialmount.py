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

from .coords import norm_hours, parse_sexagesimal
from .devices import DeviceError

log = logging.getLogger(__name__)

SLEW_RATES = ["GUIDE", "CENTERING", "FIND", "MAX"]          # slowest first, like INDI's list
RATE_COMMANDS = {"GUIDE": ":RG#", "CENTERING": ":RC#", "FIND": ":RM#", "MAX": ":RS#"}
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
        self._stops = 0                       # stops sent out of turn; cancels queued starts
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

    async def screen(self) -> tuple[str, str] | None:
        """The two 16-character lines on the handset's display (:ED#)."""
        await self.resolve()
        reply = await self._query(":ED#", HASH)
        if not reply:
            return None
        text = reply.rstrip("#")[1:]                         # 1st byte varies (cursor/state?)
        return text[:16].rstrip(), text[16:32].strip()

    async def press_key(self, code: int) -> None:
        """Press a handset key (:EK<code>#): 13 Enter, 9 Mode, 48-57 digits 0-9."""
        await self.resolve()
        log.info("Mount: pressing handset key %d", code)
        await self._query(f":EK{int(code)}#", NONE)


def make_mount(indi, cfg: dict):
    """The mount driver the config asks for: INDI (default) or a serial LX200 handset."""
    driver = str(cfg.get("driver") or "indi").lower()
    if driver == "indi":
        from .devices import Mount
        return Mount(indi, cfg)
    if driver in ("lx200-serial", "serial", "autostar"):
        return SerialLx200Mount(cfg)
    raise ValueError(f"unknown mount.driver {driver!r} (use \"indi\" or \"lx200-serial\")")
