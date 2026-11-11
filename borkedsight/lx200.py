"""A Meade LX200 emulator over TCP for star-chart apps (Stellarium Mobile Plus, SkySafari, etc.).

The phone sees an ordinary LX200 mount. Position queries return the solved
(true) pointing; gotos start the goto + plate-solve centering sequence.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from .coords import (alt_az, format_dec, format_ra, j2000_to_jnow, jnow_to_j2000,
                     parse_sexagesimal)

log = logging.getLogger(__name__)

ACK = 0x06


class Lx200Session:
    """Protocol state for one client connection. Pure: bytes in -> bytes out (+ side effects)."""

    def __init__(self, controller, epoch: str = "jnow"):
        self.ctl = controller
        self.epoch = epoch.lower()
        self.high_precision = True
        self.pending_ra: float | None = None
        self.pending_dec: float | None = None
        self._buf = bytearray()
        self._in_cmd = False
        self.actions: list = []   # coroutines produced by commands, awaited by the server

    # ---------------------------------------------------------- frame parsing

    def feed(self, data: bytes) -> bytes:
        out = bytearray()
        for byte in data:
            if not self._in_cmd:
                if byte == ACK:
                    out += b"P"            # German equatorial ("polar") mount
                elif byte == ord(":"):
                    self._in_cmd = True
                    self._buf.clear()
                continue                     # stray '#', whitespace, etc.
            if byte == ord("#"):
                self._in_cmd = False
                cmd = self._buf.decode("latin-1")   # Meade uses 0xDF as the degree sign
                reply = self.handle(cmd)
                log.debug("LX200 <- :%s#  -> %r", cmd, reply)
                if reply:
                    out += reply.encode("latin-1")
            elif len(self._buf) > 64:       # runaway garbage without a terminator
                self._in_cmd = False
            else:
                self._buf.append(byte)       # note: arguments contain ':' (e.g. Sr 10:08:22)
        return bytes(out)

    # ---------------------------------------------------------- coordinates

    def _to_client(self, pos):
        return jnow_to_j2000(*pos) if self.epoch == "j2000" else pos

    def _from_client(self, ra, dec):
        return j2000_to_jnow(ra, dec) if self.epoch == "j2000" else (ra, dec)

    def _pos(self):
        pos = self.ctl.reported_position()
        return self._to_client(pos) if pos else (0.0, 0.0)

    # ---------------------------------------------------------- commands

    def handle(self, cmd: str) -> str:
        cmd = cmd.strip()
        c2 = cmd[:2]
        arg = cmd[2:].strip()
        hp = self.high_precision

        if cmd == "GR":
            return format_ra(self._pos()[0], hp) + "#"
        if cmd == "GD":
            return format_dec(self._pos()[1], hp) + "#"
        if cmd in ("GA", "GZ"):
            site = self.ctl.mount.site()
            pos = self.ctl.reported_position()
            if not site or not pos:
                return ("+00*00'00#" if cmd == "GA" else "000*00'00#")
            alt, az = alt_az(pos[0], pos[1], site[0], site[1])
            if cmd == "GA":
                return format_dec(alt, hp) + "#"
            d, rem = divmod(round(az * 3600), 3600)
            return f"{d % 360:03d}*{rem // 60:02d}'{rem % 60:02d}#"
        if c2 == "Sr":
            try:
                self.pending_ra = parse_sexagesimal(arg)
                return "1" if 0 <= self.pending_ra < 24 else "0"
            except ValueError:
                return "0"
        if c2 == "Sd":
            try:
                self.pending_dec = parse_sexagesimal(arg)
                return "1" if -90 <= self.pending_dec <= 90 else "0"
            except ValueError:
                return "0"
        if cmd == "MS":
            if self.pending_ra is None or self.pending_dec is None:
                return "2No target#"
            ra, dec = self._from_client(self.pending_ra, self.pending_dec)
            err = self.ctl.goto(ra, dec, label="app target")
            return "0" if not err else f"1{err}#"
        if cmd == "CM" or cmd == "CS":
            if self.pending_ra is not None and self.pending_dec is not None:
                target = self._from_client(self.pending_ra, self.pending_dec)
                # Offset now, so a :GR# in the same packet already sees it; stopping tasks
                # and the calibration solve run after the reply (apps time out waiting).
                self.ctl.sync_to(*target)
                self.actions.append(self.ctl.app_sync(*target))
            return "" if cmd == "CS" else "Coordinates     matched.        #"
        if cmd == "Q":
            self.actions.append(self.ctl.abort())
            return ""
        if cmd in ("Qn", "Qs", "Qe", "Qw"):
            self.actions.append(self.ctl.manual_move(cmd[1], False))
            return ""
        if cmd in ("Mn", "Ms", "Me", "Mw"):
            self.actions.append(self.ctl.manual_move(cmd[1], True))   # also stops centering
            return ""
        if cmd in ("RG", "RC", "RM", "RS"):
            self.actions.append(self.ctl.mount.set_slew_rate({"RG": 0.0, "RC": 0.33, "RM": 0.66, "RS": 1.0}[cmd]))
            return ""
        if cmd == "U":
            self.high_precision = not self.high_precision
            return ""
        if cmd == "P":
            self.high_precision = not self.high_precision
            return "HIGH PRECISION" if self.high_precision else "LOW  PRECISION"
        if cmd == "D":
            return ("\x7f#" if self.ctl.moving or self.ctl.mount.is_slewing() else "#")
        if cmd == "GVP":
            return "Autostar#"
        if cmd == "GVN":
            return "43Eg#"
        if cmd == "GVD":
            return datetime.now().strftime("%b %d %Y#")
        if cmd == "GVT":
            return datetime.now().strftime("%H:%M:%S#")
        if cmd == "Gc":
            return "24#"
        if cmd == "GC":
            return datetime.now().strftime("%m/%d/%y#")
        if cmd in ("GL", "Ga"):
            return datetime.now().strftime("%H:%M:%S#")
        if cmd == "GG":
            off = -(datetime.now().astimezone().utcoffset().total_seconds() / 3600)
            return f"{off:+05.1f}#"
        if cmd in ("Gt", "Gg"):
            site = self.ctl.mount.site() or (0.0, 0.0)
            if cmd == "Gt":
                return format_dec(site[0], False) + "#"
            west = (-site[1]) % 360.0       # LX200 longitudes are positive west
            d, m = divmod(round(west * 60), 60)
            return f"{d:03d}*{m:02d}#"
        if cmd == "GW":
            return "GT1#"
        if cmd == "Gm":
            side = self.ctl.mount.pier_side()
            return {"east": "E#", "west": "W#"}.get(side, "N#")
        if c2 == "SC":
            return "1Updating Planetary Data#                              #"
        if c2 in ("St", "Sg", "SG", "SL", "Sw", "Sz", "Sa", "SM", "SN", "SO", "SP"):
            return "1"
        log.debug("LX200 unhandled command :%s#", cmd)
        return ""


class Lx200Server:
    def __init__(self, controller, host: str, port: int, epoch: str = "jnow"):
        self.ctl, self.host, self.port, self.epoch = controller, host, port, epoch
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port)
        log.info("LX200 server listening on %s:%s (epoch %s)", self.host, self.port, self.epoch)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        log.info("LX200 client connected: %s", peer)
        session = Lx200Session(self.ctl, self.epoch)
        try:
            while True:
                data = await reader.read(1024)
                if not data:
                    break
                reply = session.feed(data)
                if reply:
                    writer.write(reply)
                    await writer.drain()
                while session.actions:
                    action = session.actions.pop(0)
                    try:
                        await action
                    except Exception as e:
                        log.warning("LX200 action failed: %s", e)
        except (ConnectionError, OSError) as e:
            log.info("LX200 client %s dropped: %s", peer, e)
        finally:
            for action in session.actions:
                action.close()
            writer.close()
            log.info("LX200 client disconnected: %s", peer)
