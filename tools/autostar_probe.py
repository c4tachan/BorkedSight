#!/usr/bin/env python3
"""Talk to a Meade Autostar (#497) handset directly over serial, one command at a time.

For a supervised bench test of alt/az control. Stop indiserver first: it holds the port.
Standard library only.

  python3 autostar_probe.py                  interactive prompt (type 'help')
  python3 autostar_probe.py status           version, alt/az, RA/Dec, slew state, screen
  python3 autostar_probe.py altaz            read altitude and azimuth
  python3 autostar_probe.py screen           read the handset screen (:ED#)
  python3 autostar_probe.py goto ALT AZ --yes   slew to alt/az (degrees), wait for it
  python3 autostar_probe.py watch SECONDS    print alt/az every 2 s (is it tracking?)
  python3 autostar_probe.py stop             stop all motion (:Q#)
  python3 autostar_probe.py key CODE         press a key (:EK<code>#; 13 Enter, 9 Mode, 48-57 = 0-9)
  python3 autostar_probe.py menu             press MODE until the screen stops changing (main menu)
  python3 autostar_probe.py tree             print the handset's menu tree (:EQ<addr>#; no key presses)
  python3 autostar_probe.py run ADDR         run a menu item by its tree address (:ES<addr>#)
  python3 autostar_probe.py raw ':GW#'       send any command and print the reply

The handset gives bad answers if polled much faster than once or twice a second,
so every command waits at least MIN_GAP_S after the previous one.
"""

import os
import re
import select
import shlex
import sys
import termios
import time

PORT = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_ABB8PB3I-if00-port0"
MIN_GAP_S = 0.6
ALT_LIMITS = (0.0, 80.0)
SLEW_TIMEOUT_S = 120.0


class Autostar:
    def __init__(self, port: str = PORT):
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0                                                  # iflag: raw
        attrs[1] = 0                                                  # oflag: raw
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL       # 8N1, no flow control
        attrs[3] = 0                                                  # lflag: raw
        attrs[4] = attrs[5] = termios.B9600
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self.last = 0.0

    def query(self, cmd: str, timeout: float = 2.0, quiet: float = 0.4) -> bytes:
        """Send cmd; return the reply (up to and including '#', or whatever arrived before
        the line went quiet, or b'' if nothing came back)."""
        wait = self.last + MIN_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        os.write(self.fd, cmd.encode("latin-1"))
        buf = b""
        deadline = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            limit = deadline - now if not buf else min(quiet, deadline - now)
            if limit <= 0:
                break
            r, _, _ = select.select([self.fd], [], [], limit)
            if not r:
                break
            chunk = os.read(self.fd, 256)
            if not chunk:
                break
            buf += chunk
            if buf.endswith(b"#"):
                break
        self.last = time.monotonic()
        return buf

    def close(self) -> None:
        os.close(self.fd)


def show(raw: bytes) -> str:
    """Printable form of a reply: Autostar uses 0xDF for the degree sign."""
    if not raw:
        return "(no reply)"
    text = raw.decode("latin-1").replace("\xdf", "*")
    return repr(text)


def parse_angle(raw: bytes) -> float | None:
    m = re.match(rb"\s*([+-]?)(\d+)\D(\d+)(?:\D(\d+))?", raw)
    if not m:
        return None
    sign = -1.0 if m.group(1) == b"-" else 1.0
    return sign * (int(m.group(2)) + int(m.group(3)) / 60.0 + int(m.group(4) or 0) / 3600.0)


def read_altaz(s: Autostar) -> tuple[float | None, float | None, bytes, bytes]:
    a, z = s.query(":GA#"), s.query(":GZ#")
    return parse_angle(a), parse_angle(z), a, z


def fmt_altaz(s: Autostar) -> str:
    alt, az, a, z = read_altaz(s)
    alt_s = f"{alt:6.2f}" if alt is not None else "  ?   "
    az_s = f"{az:6.2f}" if az is not None else "  ?   "
    return f"alt {alt_s}  az {az_s}   (raw {show(a)} {show(z)})"


def cmd_status(s: Autostar) -> None:
    for label, cmd in [("product", ":GVP#"), ("firmware", ":GVN#"), ("fw date", ":GVD#"),
                       ("altitude", ":GA#"), ("azimuth", ":GZ#"), ("RA", ":GR#"), ("Dec", ":GD#"),
                       ("align status", ":GW#"), ("slewing (:D#)", ":D#"), ("screen", ":ED#")]:
        print(f"  {label:14s} {cmd:6s} -> {show(s.query(cmd))}")


def cmd_goto(s: Autostar, alt: float, az: float, confirmed: bool) -> None:
    if not ALT_LIMITS[0] <= alt <= ALT_LIMITS[1]:
        print(f"refusing: altitude must be {ALT_LIMITS[0]:g}..{ALT_LIMITS[1]:g} deg")
        return
    az %= 360.0
    print("now:    " + fmt_altaz(s))
    if not confirmed:
        if not sys.stdin.isatty() or input(f"slew to alt {alt:.2f} az {az:.2f}? [y/N] ").strip().lower() != "y":
            print("not slewing (pass --yes, or answer y)")
            return
    sign = "-" if alt < 0 else "+"
    am = round(abs(alt) * 60)
    zm = round(az * 60) % (360 * 60)
    sa = f":Sa{sign}{am // 60:02d}*{am % 60:02d}#"
    sz = f":Sz{zm // 60:03d}*{zm % 60:02d}#"
    print(f"  {sa:16s} -> {show(s.query(sa))}   (1 = accepted)")
    print(f"  {sz:16s} -> {show(s.query(sz))}   (1 = accepted)")
    reply = s.query(":MA#")
    print(f"  {':MA#':16s} -> {show(reply)}   (0 = slewing, 1 = fault)")
    start = time.monotonic()
    try:
        n = 0
        while time.monotonic() - start < SLEW_TIMEOUT_S:
            d = s.query(":D#")
            moving = len(d.rstrip(b"#")) > 0
            line = f"  {time.monotonic() - start:5.1f} s  :D# -> {show(d)}"
            if n % 3 == 0 or not moving:
                line += "   " + fmt_altaz(s)
            print(line, flush=True)
            if not moving and n > 0:
                print("slew finished (per :D#)")
                break
            n += 1
            time.sleep(0.4)
        else:
            print(f"no 'finished' after {SLEW_TIMEOUT_S:.0f} s: stopping")
            s.query(":Q#", timeout=0.5)
    except KeyboardInterrupt:
        s.query(":Q#", timeout=0.5)
        print("\ninterrupted: sent :Q# (stop)")
        return
    time.sleep(1.0)
    print("after:  " + fmt_altaz(s))
    print("screen: " + show(s.query(":ED#")))


def cmd_watch(s: Autostar, seconds: float) -> None:
    start = time.monotonic()
    first = None
    try:
        while time.monotonic() - start < seconds:
            alt, az, a, z = read_altaz(s)
            if first is None and alt is not None and az is not None:
                first = (alt, az)
            delta = ""
            if first and alt is not None and az is not None:
                delta = f"   change since start: alt {(alt - first[0]) * 60:+6.1f}'  az {(az - first[1]) * 60:+6.1f}'"
            print(f"  {time.monotonic() - start:5.1f} s  alt {alt}  az {az}{delta}", flush=True)
            time.sleep(1.4)
    except KeyboardInterrupt:
        print()


def screen_text(s: Autostar) -> str:
    """The screen without its first byte, which varies."""
    return s.query(":ED#").decode("latin-1").rstrip("#")[1:]


def cmd_menu(s: Autostar, confirm: int = 3, max_presses: int = 15) -> None:
    before = screen_text(s)
    print(f"  start     {before!r}")
    same = 0
    for n in range(1, max_presses + 1):
        s.query(":EK9#", timeout=0.3)
        after = screen_text(s)
        same = same + 1 if after == before else 0
        print(f"  MODE {n:2d}   {after!r}" + ("   (unchanged)" if same else ""))
        if same >= confirm:
            print("main menu reached")
            return
        before = after
    print(f"screen never settled after {max_presses} presses")


def cmd_tree(s: Autostar) -> None:
    def item(addr: int):
        raw = s.query(f":EQ{addr}#").decode("latin-1")
        m = re.match(r"\s*(\d+) (\d+) (.*)#$", raw, re.S)
        if not m:
            raise ValueError(f":EQ{addr}# -> {raw!r}")
        return int(m.group(1)), int(m.group(2)), m.group(3).strip()

    def level(first: int, depth: int) -> None:
        seen, addr, first_reply = set(), first, None
        while addr not in seen and len(seen) < 100:
            seen.add(addr)
            reply = item(addr)
            if reply == first_reply:
                print(f"  (first top-level item is at {addr})")
                break
            first_reply = first_reply or reply
            nxt, child, name = reply
            print(f"  {addr:6d}  {'  ' * depth}{name}")
            if child:
                level(child, depth + 1)
            addr = nxt

    try:
        level(0, 0)
    except ValueError as e:              # not "bad arguments": the handset's reply was
        print(f"menu walk stopped: {e}")


def run(s: Autostar, args: list[str]) -> bool:
    """Run one command; False means quit."""
    if not args:
        return True
    name, rest = args[0].lower(), args[1:]
    confirmed = "--yes" in rest
    rest = [a for a in rest if a != "--yes"]
    try:
        if name in ("quit", "exit", "q"):
            return False
        elif name == "help":
            print(__doc__)
        elif name == "status":
            cmd_status(s)
        elif name == "altaz":
            print(fmt_altaz(s))
        elif name == "screen":
            print(show(s.query(":ED#")))
        elif name == "goto":
            cmd_goto(s, float(rest[0]), float(rest[1]), confirmed)
        elif name == "watch":
            cmd_watch(s, float(rest[0]) if rest else 30.0)
        elif name == "stop":
            print(show(s.query(":Q#", timeout=0.5)))
            print("sent :Q# (no reply expected)")
        elif name == "key":
            print(show(s.query(f":EK{int(rest[0])}#", timeout=0.8)))
            print("screen: " + show(s.query(":ED#")))
        elif name == "menu":
            cmd_menu(s)
        elif name == "tree":
            cmd_tree(s)
        elif name == "run":
            s.query(f":ES{int(rest[0])}#", timeout=0.3)
            print("screen: " + show(s.query(":ED#")))
        elif name == "raw":
            print(show(s.query(rest[0])))
        else:
            print(f"unknown command {name!r}; try 'help'")
    except (IndexError, ValueError):
        print("bad arguments; try 'help'")
    return True


def main() -> None:
    if sys.argv[1:2] == ["help"]:
        print(__doc__)
        return
    try:
        s = Autostar()
    except OSError as e:
        hint = " (indiserver has it: sudo systemctl stop borkedsight indiserver)" if e.errno == 16 else ""
        sys.exit(f"can't open {PORT}: {e.strerror}{hint}")
    try:
        if len(sys.argv) > 1:
            run(s, sys.argv[1:])
            return
        print("Autostar probe. 'help' for commands, 'quit' to exit. Ctrl-C during a slew stops it.")
        while True:
            try:
                line = input("autostar> ")
            except EOFError:
                break
            if not run(s, shlex.split(line)):
                break
    finally:
        s.close()


if __name__ == "__main__":
    main()
