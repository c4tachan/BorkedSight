"""Optional status screen: a small monochrome OLED on I2C or SPI.

Works with 128x32 and 128x64 screens driven by an SSD1306 (the Adafruit PiOLED, product 3527,
and most 0.91" and 0.96" modules), an SH1106 (most 1.3" modules) or an SSD1305 (the Waveshare
2.23" OLED HAT, which uses SPI).

One big status word (SLEWING, CENTERING...) and small lines of detail under it: two on a
32-pixel screen, six on a 64-pixel one. The box runs
headless, so when nothing is happening the screen shows where the scope points and the
address to open on the phone.

Needs nothing beyond the kernel's i2c-dev, spidev and GPIO devices: the font and the drivers are here. A screen
that is missing, unplugged or failing must never disturb the mount, so every bus access
happens off the event loop and any error only means trying again later.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import socket
import struct
import textwrap
import threading
import time
from dataclasses import dataclass

from .coords import _split_units, norm_hours, separation_deg

log = logging.getLogger(__name__)

WIDTH = 128
HEIGHTS = (32, 64)
COLUMNS = WIDTH // 6          # small characters per line
TITLE_H = 16                  # the big word's band at the top

TICK_S = 0.25
RETRY_S = 10.0                # after a bus error
REFRESH_S = 30.0              # re-initialise this often: a loose header can reset the chip unnoticed
PAGE_S = 3.0                  # long messages: time per pair of lines
NOTICE_S = 10.0               # how long the outcome of the last command stays up when idle
ADDRESS_S = 5.0               # how often to look up the box's IP address

WORKING = ("slewing", "centering", "solving", "calibrating", "focusing", "aligning")
DEGREE = "\N{DEGREE SIGN}"


# ------------------------------------------------------------------ font

# Classic 5x7 font, ASCII 32-126 then the degree sign: 5 column bytes each, top pixel = bit 0.
_FONT = bytes.fromhex(
    "0000000000 00005F0000 0007000700 147F147F14 242A7F2A12 2313086462 3649562050 0008070300"
    "001C224100 0041221C00 2A1C7F1C2A 08083E0808 0080703000 0808080808 0000606000 2010080402"
    "3E5149453E 00427F4000 7249494946 2141494D33 1814127F10 2745454539 3C4A494931 4121110907"
    "3649494936 464949291E 0000140000 0040340000 0008142241 1414141414 0041221408 0201590906"
    "3E415D594E 7C1211127C 7F49494936 3E41414122 7F4141413E 7F49494941 7F09090901 3E41415173"
    "7F0808087F 00417F4100 2040413F01 7F08142241 7F40404040 7F021C027F 7F0408107F 3E4141413E"
    "7F09090906 3E4151215E 7F09192946 2649494932 03017F0103 3F4040403F 1F2040201F 3F4038403F"
    "6314081463 0304780403 6159494D43 007F414141 0204081020 004141417F 0402010204 4040404040"
    "0003070800 2054547840 7F28444438 3844444428 384444287F 3854545418 00087E0902 18A4A49C78"
    "7F08040478 00447D4000 2040403D00 7F10284400 00417F4000 7C04780478 7C08040478 3844444438"
    "FC18242418 18242418FC 7C08040408 4854545424 04043F4424 3C4040207C 1C2040201C 3C4030403C"
    "4428102844 4C9090907C 4464544C44 0008364100 0000770000 0041360800 0201020402"
    "0006090906")


def _glyph(ch: str) -> bytes:
    i = 95 if ch == DEGREE else ord(ch) - 32
    if not 0 <= i <= 95:
        i = ord("?") - 32
    return _FONT[i * 5:i * 5 + 5]


class Frame:
    """A 1-bit image in the controllers' own layout: one byte is 8 pixels down, bit 0 on top."""

    def __init__(self, height: int = 32):
        self.height = height
        self.buf = bytearray(WIDTH * height // 8)

    def set(self, x: int, y: int) -> None:
        if 0 <= x < WIDTH and 0 <= y < self.height:
            self.buf[x + WIDTH * (y >> 3)] |= 1 << (y & 7)

    def block(self, x: int, y: int, size: int) -> None:
        for dx in range(size):
            for dy in range(size):
                self.set(x + dx, y + dy)

    def text(self, x: int, y: int, text: str, scale: int = 1, advance: int = 6) -> None:
        for n, ch in enumerate(text):
            for col, bits in enumerate(_glyph(ch)):
                for row in range(8):
                    if bits >> row & 1:
                        self.block(x + n * advance + col * scale, y + row * scale, scale)


@dataclass
class Screen:
    """What to show: a big word and up to two small lines (longer text pages through)."""
    title: str
    lines: list[str]
    working: bool = False

    def draw(self, now: float = 0.0, height: int = 32) -> bytes:
        """`now`: seconds since the screen's content last changed (drives paging and dots)."""
        f = Frame(height)
        # 12 px per big character, or 11 to squeeze CALIBRATING onto the line.
        advance = 12 if len(self.title) * 12 - 2 <= WIDTH else 11
        f.text(0, 0, self.title, scale=2, advance=advance)
        if self.working and len(self.title) * advance <= 110:     # a sign of life: 1-3 dots
            for n in range(1 + int(now / 0.5) % 3):
                f.block(112 + 6 * n, 11, 3)
        rows = [r for line in self.lines for r in textwrap.wrap(line, COLUMNS)]
        per_page = (height - TITLE_H) // 8
        pages = max(1, math.ceil(len(rows) / per_page))
        first = per_page * (int(now / PAGE_S) % pages)
        for i, row in enumerate(rows[first:first + per_page]):
            f.text(0, TITLE_H + 8 * i, row)
        return bytes(f.buf)


# ------------------------------------------------------- what to show

def format_angle(arcsec: float) -> str:
    if arcsec < 59.5:
        return f'{arcsec:.0f}"'
    if arcsec < 3597:
        return f"{arcsec / 60:.1f}'"
    return f"{arcsec / 3600:.1f}{DEGREE}"


def format_pos(pos: tuple[float, float] | None) -> str:
    """Position in one small line: 05h35m17s -05°23'."""
    if pos is None:
        return ""
    h, m, s = _split_units(norm_hours(pos[0]), 3600)
    d, dm, _ = _split_units(pos[1], 60)
    return f"{h % 24:02d}h{m:02d}m{s:02d}s {'-' if pos[1] < 0 else '+'}{d:02d}{DEGREE}{dm:02d}'"


def status_screen(ctl, indi, address: str, now: float) -> Screen:
    """The controller's state as a screen. `now` is time.monotonic()."""
    mount, camera = ctl.mount, ctl.camera
    if not indi.connected:
        return Screen("NO INDI", ["waiting for drivers", address])
    if not mount.is_connected():
        return Screen("NO MOUNT", ["check power and cable", address])

    state, where = ctl.state, format_pos(ctl.reported_position())
    if state in WORKING:
        return Screen(state.upper(), _working_lines(ctl), working=True)
    if ctl.jogging or mount.is_slewing():
        return Screen("MOVING", [where, address], working=True)

    # The result of the last command, until the scope is nudged and it no longer holds.
    if ctl.last_motion <= ctl.state_time:
        if state == "centered":
            off = f"{format_angle(ctl.error_arcsec)} off" if ctl.error_arcsec is not None else ""
            return Screen("CENTERED", [_with_name(ctl.target_name, off), where])
        if state == "aligned":
            return Screen("ALIGNED", [ctl.detail])
        if state == "calibrated":            # the pixel numbers are for the web page
            return Screen("CALIBRATED", ["boresight saved", where])
        if state == "failed":
            return Screen("FAILED", [ctl.detail])
    if state == "idle" and ctl.detail and now - ctl.state_time < NOTICE_S:
        return Screen("READY", [ctl.detail])

    if mount.parked():
        return Screen("PARKED", [where, address])
    if mount.position_unset():
        return Screen("UNALIGNED", ["align, or Solve here", address])
    if camera.device is None or camera.device not in indi.devices():
        return Screen("NO CAMERA", ["check its USB cable", address])
    return Screen("READY", [where, address])


def short_name(name: str, room: int) -> str:
    """As much of a target's name as fits in `room` characters, in whole words, or "".

    Never part of a word, nor a catalogue's prefix without its number: "NGC 70" or "M" for
    NGC 7000 or M 31 would name another object, or none.
    """
    words = name.split()
    kept = list(words)
    while kept and len(" ".join(kept)) > room:
        kept.pop()
    if len(kept) == 1 < len(words) and words[1][:1].isdigit():
        kept = []
    return " ".join(kept)


def _with_name(name: str, rest: str) -> str:
    """`name rest` on one line, the name shortened to fit: the line below stays in view."""
    short = short_name(name, COLUMNS - len(rest) - 1 if rest else COLUMNS)
    return f"{short} {rest}".strip() if short else rest


def _working_lines(ctl) -> list[str]:
    if ctl.state == "focusing":
        frame = ctl.frame or {}
        if frame.get("hfr") is None or frame.get("best_hfr") is None:
            return ["looking for stars"]
        return [f"HFR {frame['hfr']:.2f} best {frame['best_hfr']:.2f}", f"{frame.get('stars', '?')} stars"]
    name = ctl.target_name                # the planetarium's targets have one
    if ctl.state == "slewing":
        pos = ctl.reported_position()
        if ctl.phase:                        # arrived, and waiting for the mount to settle
            return [_with_name(name, ctl.phase), format_pos(pos)]
        togo = ""
        if pos and ctl.target:
            togo = f"{format_angle(separation_deg(*pos, *ctl.target) * 3600)} to go"
        to = f"to {short_name(name, COLUMNS - 3) or format_pos(ctl.target)}"
        return [to if ctl.target else "", togo]
    if ctl.state == "centering":
        n, of = ctl.step
        off = f"last solve {format_angle(ctl.error_arcsec)} off" if ctl.error_arcsec is not None else ""
        return [_with_name(name, f"{n}/{of} {ctl.phase}"), off]
    return [ctl.phase or ctl.detail]


def box_address() -> str:
    """The box's address on Wi-Fi or Ethernet. Works without a default route (hotspot)."""
    try:
        import fcntl
    except ImportError:
        return ""
    found = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            if name == "lo":
                continue
            try:
                reply = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))  # SIOCGIFADDR
                found[name] = socket.inet_ntoa(reply[20:24])
            except OSError:
                pass     # no IPv4 address on this interface
    if not found:
        return "no network yet"
    ip = found[min(found, key=lambda n: (not n.startswith("wl"), n))]
    # NetworkManager gives itself 10.42.x.1 on its own hotspot.
    return f"Hotspot {ip}" if ip.startswith("10.42.") and ip.endswith(".1") else f"IP {ip}"


# ------------------------------------------------------------------ drivers

class I2cDevice:
    """Raw writes to one I2C address through the kernel's i2c-dev."""

    def __init__(self, bus: int, address: int):
        import fcntl
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, 0x0703, address)     # I2C_SLAVE
        except OSError:
            os.close(self.fd)
            raise

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)

    def close(self) -> None:
        os.close(self.fd)


# Linux GPIO character device, uAPI v2 (linux/gpio.h).
_GPIO_GET_CHIPINFO = 0x8044B401           # _IOR(0xB4, 0x01, struct gpiochip_info), 68 bytes
_GPIO_V2_GET_LINE = 0xC250B407            # _IOWR(0xB4, 0x07, struct gpio_v2_line_request), 592 bytes
_GPIO_V2_LINE_SET_VALUES = 0xC010B40F     # _IOWR(0xB4, 0x0F, struct gpio_v2_line_values), 16 bytes
_GPIO_V2_LINE_FLAG_OUTPUT = 1 << 3
_GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES = 2


def _gpio_chip() -> str:
    """The Pi's own GPIO header chip (pinctrl-bcm2835/2711 or pinctrl-rp1 on a Pi 5)."""
    import fcntl
    chips = sorted((p for p in os.listdir("/dev") if p.startswith("gpiochip")), key=lambda p: int(p[8:] or 0))
    for name in chips:
        fd = os.open(f"/dev/{name}", os.O_RDWR)
        try:
            info = bytearray(68)
            fcntl.ioctl(fd, _GPIO_GET_CHIPINFO, info)
            if info[32:64].split(b"\0")[0].startswith(b"pinctrl-"):
                return f"/dev/{name}"
        except OSError:
            pass
        finally:
            os.close(fd)
    if not chips:
        raise OSError("no GPIO chip in /dev")
    return f"/dev/{chips[0]}"


class GpioOutputs:
    """Some GPIO lines (BCM numbers) held as outputs, through /dev/gpiochipN."""

    def __init__(self, lines: list[int], high: list[int] = ()):
        import fcntl
        self.lines = list(lines)
        req = bytearray(592)
        struct.pack_into(f"{len(lines)}I", req, 0, *lines)            # offsets[64]
        req[256:256 + 11] = b"borkedsight"                             # consumer[32]
        cfg = 288                                                      # struct gpio_v2_line_config
        struct.pack_into("QI", req, cfg, _GPIO_V2_LINE_FLAG_OUTPUT, 1)  # flags, num_attrs
        struct.pack_into("IIQQ", req, cfg + 32, _GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES, 0,
                         self._bits(high), (1 << len(lines)) - 1)      # attrs[0]: initial values
        struct.pack_into("I", req, 560, len(lines))                    # num_lines
        chip = os.open(_gpio_chip(), os.O_RDWR)
        try:
            fcntl.ioctl(chip, _GPIO_V2_GET_LINE, req)
        finally:
            os.close(chip)
        self.fd = struct.unpack_from("i", req, 588)[0]

    def _bits(self, high) -> int:
        return sum(1 << self.lines.index(n) for n in high)

    def set(self, line: int, value: bool) -> None:
        import fcntl
        bit = 1 << self.lines.index(line)
        fcntl.ioctl(self.fd, _GPIO_V2_LINE_SET_VALUES, struct.pack("QQ", bit if value else 0, bit))

    def close(self) -> None:
        os.close(self.fd)


class SpiDevice:
    """A 4-wire SPI screen: /dev/spidevB.C plus a data/command GPIO and maybe a reset GPIO.

    write() takes the same bytes as I2cDevice: a control byte (0x00: commands, 0x40: pixel
    data), then the payload. Here the control byte only sets the data/command line.
    """

    SPEED_HZ = 1_000_000
    MODE = 3

    def __init__(self, path: str, dc: int, reset: int | None = None, gpio=GpioOutputs):
        import fcntl
        self.fd = os.open(path, os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, 0x40016B01, struct.pack("B", self.MODE))           # SPI_IOC_WR_MODE
            fcntl.ioctl(self.fd, 0x40046B04, struct.pack("I", self.SPEED_HZ))       # SPI_IOC_WR_MAX_SPEED_HZ
            self.dc, self.reset = dc, reset
            self.gpio = gpio([dc] if reset is None else [dc, reset],
                             high=[] if reset is None else [reset])
        except BaseException:
            os.close(self.fd)
            raise
        if reset is not None:                # a clean start, as after power-up
            try:
                self.gpio.set(reset, False)
                time.sleep(0.01)
                self.gpio.set(reset, True)
                time.sleep(0.01)
            except BaseException:
                self.close()
                raise

    def write(self, data: bytes) -> None:
        self.gpio.set(self.dc, data[0] == 0x40)
        os.write(self.fd, data[1:])

    def close(self) -> None:
        try:
            self.gpio.close()
        finally:
            os.close(self.fd)


CONTROLLERS = ("ssd1306", "sh1106", "ssd1305")


class Oled:
    """Blocking SSD1306, SH1106 or SSD1305 driver; show() and off() may be called from different threads.

    The SH1106 and SSD1305 have 132 columns of memory for 128 pixels. SH1106 modules differ in
    which 128 they show (most start at column 2); the Waveshare SSD1305 shows 4-131. Each page
    is written whole with blank columns either side, so the picture is right or at worst a few
    pixels off, never with noise at an edge.
    """

    def __init__(self, open_device, controller: str = "ssd1306", height: int = 32,
                 brightness: int = 40, rotate: bool = False):
        if controller not in CONTROLLERS:
            raise ValueError(f"unknown controller {controller!r}")
        if height not in HEIGHTS:
            raise ValueError(f"height must be 32 or 64, not {height!r}")
        self.open_device = open_device
        self.controller = controller
        self.height = height
        self.pages = height // 8
        self.brightness = max(0, min(255, brightness))
        self.rotate = rotate
        self.dev = None
        self.shown: bytes | None = None      # what's on the glass; None: unknown
        self.init_t = 0.0
        self.closed = False
        self.lock = threading.Lock()

    def _command(self, *cmd: int) -> None:
        self.dev.write(bytes((0x00, *cmd)))

    def _init(self) -> None:
        flip = (0xA0, 0xC0) if self.rotate else (0xA1, 0xC8)          # column and row order
        if self.controller == "ssd1306":
            self._command(0xD5, 0x80, 0xA8, self.height - 1, 0xD3, 0x00, 0x40,  # clock, height, offset, start line
                          0x8D, 0x14, 0x20, 0x00, *flip,                        # charge pump, horizontal addressing
                          0xDA, 0x02 if self.height == 32 else 0x12,            # how the rows are wired
                          0x81, self.brightness, 0xD9, 0xF1, 0xDB, 0x40,
                          0xA4, 0xA6, 0x2E)                                     # show RAM, not inverted, no scrolling
        elif self.controller == "sh1106":
            self._command(0xD5, 0x80, 0xA8, self.height - 1, 0xD3, 0x00, 0x40,
                          0xAD, 0x8B, *flip, 0xDA, 0x12,                        # DC-DC converter on
                          0x81, self.brightness, 0xD9, 0x22, 0xDB, 0x35,
                          0xA4, 0xA6)
        else:                                # SSD1305, as Waveshare's demo sets it up
            self._command(0xD5, 0xF0, 0xA8, self.height - 1, 0xD3, 0x00, 0x40,
                          *flip, 0xD8, 0x05, 0xDA, 0x12,                        # low-power mode off
                          0x81, self.brightness, 0xD9, 0xC2, 0xDB, 0x08,
                          0xA4, 0xA6, 0x2E)
        self.shown = None
        self.init_t = time.monotonic()

    def _write_page(self, page: int, data: bytes) -> None:
        if self.controller == "ssd1306":
            self._command(0x21, 0, WIDTH - 1, 0x22, page, page)
            self.dev.write(b"\x40" + data)
        else:                                # page, then column 0 (low and high nibble)
            self._command(0xB0 | page, 0x00, 0x10)
            if self.controller == "sh1106":
                self.dev.write(b"\x40\x00\x00" + data + b"\x00\x00")
            elif self.rotate:                # SSD1305: the glass shows columns 4-131, mirrored
                self.dev.write(b"\x40" + data + bytes(4))
            else:
                self.dev.write(b"\x40" + bytes(4) + data)

    def show(self, frame: bytes) -> None:
        """Update the parts that changed. Raises OSError if the screen doesn't answer."""
        with self.lock:
            if self.closed:
                return
            try:
                if self.dev is None:
                    self.dev = self.open_device()
                    self._init()
                elif time.monotonic() - self.init_t > REFRESH_S:
                    self._init()
                old, self.shown = self.shown, None
                for page in range(self.pages):
                    span = slice(page * WIDTH, (page + 1) * WIDTH)
                    if old is None or frame[span] != old[span]:
                        self._write_page(page, frame[span])
                if old is None:
                    self._command(0xAF)      # on, now that its memory no longer holds noise
                self.shown = frame
            except OSError:
                self._drop()
                raise

    def off(self) -> None:
        """Blank the screen for good: it would otherwise keep its last image."""
        with self.lock:
            self.closed = True
            if self.dev is not None:
                try:
                    self._command(0xAE)
                except OSError:
                    pass
                self._drop()

    def _drop(self) -> None:
        dev, self.dev, self.shown = self.dev, None, None
        if dev is not None:
            try:
                dev.close()
            except OSError:
                pass


class StatusDisplay:
    """Keeps the screen up to date with the controller."""

    def __init__(self, ctl, indi, screen: Oled):
        self.ctl, self.indi, self.screen = ctl, indi, screen
        self._address = ""
        self._address_t = -math.inf
        self._title = ""
        self._title_t = 0.0

    async def run(self) -> None:
        failing = None
        try:
            while True:
                try:
                    await asyncio.to_thread(self.screen.show, self.render(time.monotonic()))
                    if failing:
                        log.info("Status screen working again")
                    failing, delay = None, TICK_S
                except Exception as e:      # whatever it is, the screen must not disturb the mount
                    if str(e) != failing:
                        log.warning("Status screen failed (%s: %s); retrying every %g s",
                                    type(e).__name__, e, RETRY_S, exc_info=not isinstance(e, OSError))
                    failing, delay = str(e), RETRY_S
                await asyncio.sleep(delay)
        finally:
            self.screen.off()

    def render(self, now: float) -> bytes:
        if now - self._address_t > ADDRESS_S:
            self._address, self._address_t = box_address(), now
        screen = status_screen(self.ctl, self.indi, self._address, now)
        # Page long messages from their start, but don't restart on every change of a number.
        if screen.title != self._title or not screen.working and self.ctl.state_time > self._title_t:
            self._title, self._title_t = screen.title, now
        return screen.draw(now - self._title_t, self.screen.height)


TYPES = {               # controller, height, interface, data/command GPIO, reset GPIO
    "pioled": ("ssd1306", 32, "i2c", None, None),
    "ssd1306": ("ssd1306", 64, "i2c", None, None),
    "sh1106": ("sh1106", 64, "i2c", None, None),
    "ssd1305": ("ssd1305", 32, "i2c", None, None),
    "waveshare-2.23": ("ssd1305", 32, "spi", 24, 25),
}


def make_display(ctl, indi, cfg: dict) -> StatusDisplay | None:
    """The configured screen, or None if there isn't one."""
    kind = cfg.get("type")
    if not kind:
        return None
    if str(kind).lower() not in TYPES:
        log.warning("Unknown display.type %r (expected one of %s); no status screen",
                    kind, ", ".join(f'"{t}"' for t in TYPES))
        return None
    controller, height, interface, dc, reset = TYPES[str(kind).lower()]

    def setting(key, default, convert=int):
        return default if cfg.get(key) is None else convert(cfg[key])
    try:
        height = setting("height", height)
        interface = setting("interface", interface, lambda v: str(v).lower())
        dc, reset = setting("dc_gpio", dc), setting("reset_gpio", reset)
        brightness = int(cfg["brightness"])
        if interface == "i2c":
            bus, address = int(cfg["bus"]), int(str(cfg["address"]), 0)
            open_device = lambda: I2cDevice(bus, address)              # noqa: E731
        elif interface == "spi":
            if dc is None:
                raise ValueError("an SPI screen needs dc_gpio")
            path = str(cfg.get("spi_device") or "/dev/spidev0.0")
            open_device = lambda: SpiDevice(path, dc, reset)           # noqa: E731
        else:
            raise ValueError(f'interface must be "i2c" or "spi", not {interface!r}')
        screen = Oled(open_device, controller, height, brightness, bool(cfg.get("rotate")))
    except (KeyError, TypeError, ValueError) as e:
        log.warning("Bad display settings (%s); no status screen", e)
        return None
    if os.name != "posix":
        log.warning("The status screen needs Linux; not using it")
        return None
    return StatusDisplay(ctl, indi, screen)
