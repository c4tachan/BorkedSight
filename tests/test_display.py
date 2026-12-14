"""Status screen: what it says, how it's drawn, and the SSD1306 and SH1106 drivers against fake chips."""

import asyncio
import os
import struct
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from borkedsight import centering, display
from borkedsight.centering import Controller
from borkedsight.config import load_config
from borkedsight.display import (Frame, Oled, Screen, StatusDisplay, WIDTH, _FONT, format_angle, format_pos,
                                 make_display, status_screen)
from borkedsight.solver import SolveError
from tests.test_centering import SimCamera, SimMount, SimSolver

ADDRESS = "IP 192.168.1.229"


class FakeBus:
    """Acts like an SSD1306: keeps the RAM and the few registers we care about."""

    def __init__(self, height=32):
        self.ram = bytearray(b"\xAA" * (WIDTH * height // 8))     # noise, as after power-up
        self.on = False
        self.page = 0
        self.writes = 0
        self.opens = 0
        self.broken = False
        self.on_with = None
        self.commands = []

    def open(self):
        self.opens += 1
        if self.broken:
            raise OSError("no such device")
        return self

    def write(self, data):
        if self.broken:
            raise OSError(121, "Remote I/O error")
        self.writes += 1
        if data[0] == 0x40:
            self.data(data[1:])
            return
        self.commands.append(bytes(data[1:]))
        if data[1] in (0xAE, 0xAF):
            self.on = data[1] == 0xAF
            if self.on:
                self.on_with = bytes(self.visible())
        else:
            self.command(data[1:])

    def command(self, cmd):
        if cmd[0] == 0x21:
            self.page = cmd[4]

    def data(self, data):
        self.ram[self.page * WIDTH:self.page * WIDTH + len(data)] = data

    def visible(self):
        return self.ram

    def close(self):
        pass


class FakeSh1106(FakeBus):
    """Acts like an SH1106 module: 132 columns of RAM, of which columns 2-129 are on the glass."""

    RAM_W = 132

    def __init__(self, height=64):
        super().__init__(height)
        self.ram = bytearray(b"\xAA" * (self.RAM_W * height // 8))
        self.column = 0

    def command(self, cmd):
        assert cmd[0] not in (0x20, 0x21, 0x22, 0x8D), "SSD1306-only command"
        if cmd[0] & 0xF0 == 0xB0 and len(cmd) == 3:
            self.page, self.column = cmd[0] & 0x0F, (cmd[1] & 0x0F) | (cmd[2] & 0x0F) << 4

    def data(self, data):
        at = self.page * self.RAM_W + self.column
        assert self.column + len(data) <= self.RAM_W, "wrote past the end of the page"
        self.ram[at:at + len(data)] = data

    def visible(self):
        return b"".join(self.ram[p * self.RAM_W + 2:p * self.RAM_W + 2 + WIDTH]
                        for p in range(len(self.ram) // self.RAM_W))


class FakeSsd1305(FakeSh1106):
    """The Waveshare 2.23" HAT: SSD1305 with 132 columns of RAM, columns 4-131 on the glass."""

    def __init__(self):
        super().__init__(32)

    def visible(self):
        return b"".join(self.ram[p * self.RAM_W + 4:(p + 1) * self.RAM_W] for p in range(4))


class FakeGpio:
    def __init__(self, lines, high=()):
        self.lines, self.values, self.log = lines, {n: n in high for n in lines}, []
        FakeGpio.last = self

    def set(self, line, value):
        self.values[line] = value
        self.log.append((line, value))

    def close(self):
        self.closed = True


class DrawingTests(unittest.TestCase):
    def test_font_is_complete(self):
        self.assertEqual(len(_FONT), 96 * 5)

    def test_every_title_fits(self):
        for title in ("SLEWING", "CENTERING", "SOLVING", "CALIBRATING", "FOCUSING", "MOVING", "CENTERED",
                      "CALIBRATED", "FAILED", "PARKED", "UNALIGNED", "NO CAMERA", "NO MOUNT", "NO INDI", "READY"):
            advance = 12 if len(title) * 12 - 2 <= WIDTH else 11
            self.assertLessEqual(len(title) * advance - 1, WIDTH, title)

    def test_drawing_off_the_edge_is_clipped(self):
        for height in (32, 64):
            f = Frame(height)
            f.text(120, height - 4, "WWW")
            self.assertEqual(len(f.buf), WIDTH * height // 8)

    def test_unknown_characters_dont_crash(self):
        self.assertEqual(Screen("A", ["—\x07"]).draw(), Screen("A", ["??"]).draw())

    def test_long_messages_page_through(self):
        s = Screen("FAILED", ["one two three four five six seven eight nine ten eleven twelve thirteen"])
        first, second = s.draw(0), s.draw(display.PAGE_S)
        self.assertNotEqual(first, second)
        self.assertEqual(s.draw(2 * display.PAGE_S), first)      # two pages, then round again
        tall = s.draw(0, height=64)                                 # a taller screen fits it all
        self.assertEqual(len(tall), WIDTH * 8)
        self.assertEqual(s.draw(display.PAGE_S, height=64), tall)
        self.assertEqual(tall[:WIDTH * 4], first)                   # same layout, more lines

    def test_working_screens_move(self):
        s = Screen("SLEWING", [], working=True)
        self.assertNotEqual(s.draw(0), s.draw(0.5))
        self.assertEqual(Screen("READY", []).draw(0), Screen("READY", []).draw(0.5))

    def test_formats(self):
        self.assertEqual(format_angle(23.4), '23"')
        self.assertEqual(format_angle(59.9), "1.0'")
        self.assertEqual(format_angle(192), "3.2'")
        self.assertEqual(format_angle(3599), "1.0\N{DEGREE SIGN}")
        self.assertEqual(format_angle(12.44 * 3600), "12.4\N{DEGREE SIGN}")
        self.assertEqual(format_pos((5 + 35 / 60 + 17 / 3600, -0.25)), "05h35m17s -00\N{DEGREE SIGN}15'")
        self.assertEqual(format_pos((23.99999, 5.9999)), "00h00m00s +06\N{DEGREE SIGN}00'")
        self.assertEqual(format_pos(None), "")
        self.assertLessEqual(len("to " + format_pos((5, -5))), display.COLUMNS)


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = load_config(None)
        cfg["mount"]["settle_s"] = 0
        self.cfg = cfg
        self.mount = SimMount()
        self.camera = SimCamera()
        self.indi = SimpleNamespace(connected=True, devices=lambda: ["Sim Mount", "Sim SV905C"])
        self.ctl = Controller(self.mount, self.camera, SimSolver(self.mount), cfg, Path(self.tmp.name))

    def screen(self, later=0.0):
        return status_screen(self.ctl, self.indi, ADDRESS, time.monotonic() + later)

    def test_ready_shows_pointing_and_address(self):
        s = self.screen()
        self.assertEqual((s.title, s.lines), ("READY", [format_pos(self.mount.belief), ADDRESS]))
        self.assertFalse(s.working)

    def test_problems_come_first(self):
        self.camera.device = None
        self.assertEqual(self.screen().title, "NO CAMERA")
        self.camera.device = "Unplugged since"
        self.assertEqual(self.screen().title, "NO CAMERA")
        self.mount.belief = (0.0, 0.0)
        self.assertEqual(self.screen().title, "UNALIGNED")
        self.mount.park = True
        self.assertEqual(self.screen().title, "PARKED")
        self.mount.connected = False
        self.assertEqual(self.screen().title, "NO MOUNT")
        self.indi.connected = False
        self.assertEqual(self.screen().title, "NO INDI")

    def test_position_not_known_yet(self):
        self.mount.position = lambda: (None, None)
        self.assertEqual(self.screen().title, "READY")
        for state in display.WORKING:
            self.ctl.state = state
            self.assertEqual(self.screen().title, state.upper())
            self.screen().draw()

    def test_goto_goes_through_every_step(self):
        seen = []

        def note():
            s = self.screen()
            entry = (s.title, s.lines[0].split(" ")[-1] if s.title == "CENTERING" else "")
            if not seen or seen[-1] != entry:
                seen.append(entry)

        async def scenario():
            self.mount.goto_delay = 0.05
            self.camera.delay = 0.05
            solve = self.ctl.solver.solve

            async def slow_solve(path, hint):
                await asyncio.sleep(0.05)
                return await solve(path, hint)
            self.ctl.solver.solve = slow_solve
            self.cfg["mount"]["settle_s"] = 0.05
            self.ctl.goto(5.0, 10.0)
            while self.ctl.busy:
                await asyncio.sleep(0.005)
                note()
        asyncio.run(scenario())
        steps = ["exposing", "solving", "correcting", "settling", "exposing", "solving"]
        self.assertEqual(seen, [("SLEWING", "")] + [("CENTERING", s) for s in steps] + [("CENTERED", "")])
        self.assertIn('off', self.screen().lines[0])

    def test_center_command_shows_at_once(self):
        async def scenario():
            self.cfg["mount"]["settle_s"] = 5
            self.ctl.target = (5.0, 10.0)
            self.ctl.center()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            s = self.screen()
            self.assertEqual((s.title, s.lines[0]), ("CENTERING", "1/5 settling"))
            await self.ctl.stop()
            self.assertEqual(self.screen().title, "READY")
        asyncio.run(scenario())

    def test_slewing_shows_distance_to_go(self):
        self.ctl.state, self.ctl.target = "slewing", (3.0, 30.0)     # the mount is at 3 h, +20
        s = self.screen()
        self.assertEqual(s.lines, [f"to {format_pos((3.0, 30.0))}", "10.0\N{DEGREE SIGN} to go"])
        self.assertTrue(s.working)

    def test_named_target_shows_by_name(self):
        # The planetarium's gotos carry the object's name (issue #15)
        self.ctl.state, self.ctl.target, self.ctl.target_label = "slewing", (3.0, 30.0), "Vega"
        self.assertEqual(self.screen().lines, ["to Vega", "10.0\N{DEGREE SIGN} to go"])
        self.ctl.phase = "settling"
        self.assertEqual(self.screen().lines[0], "Vega settling")
        self.ctl.state, self.ctl.step, self.ctl.phase = "centering", (2, 5), "exposing"
        self.assertEqual(self.screen().lines[0], "Vega 2/5 exposing")
        self.ctl.state, self.ctl.error_arcsec = "centered", 12.0
        self.assertEqual(self.screen().lines[0], 'Vega 12" off')

    def test_long_names_are_shortened_to_keep_the_next_line_in_view(self):
        self.ctl.target, self.ctl.target_label = (3.0, 30.0), "NGC 7000 North America Nebula"
        expect = {("slewing", ""): "to NGC 7000 North",
                  ("slewing", "settling"): "NGC 7000 settling",
                  ("centering", "correcting"): "3/5 correcting",      # "NGC" alone would mislead
                  ("centered", ""): "NGC 7000 1.6' off"}
        for (state, phase), first in expect.items():
            self.ctl.state, self.ctl.phase, self.ctl.step, self.ctl.error_arcsec = state, phase, (3, 5), 95.0
            s = self.screen()
            self.assertEqual(s.lines[0], first, state)
            self.assertEqual(len([r for line in s.lines for r in textwrap.wrap(line, display.COLUMNS)]),
                             len([line for line in s.lines if line]))       # one row each

    def test_short_name_keeps_whole_words(self):
        self.assertEqual(display.short_name("Vega", 21), "Vega")
        self.assertEqual(display.short_name("Andromeda Galaxy", 10), "Andromeda")
        self.assertEqual(display.short_name("Andromeda Galaxy", 8), "")       # not "Andromed"
        self.assertEqual(display.short_name("NGC 7000", 7), "")              # not "NGC 70", nor "NGC"
        self.assertEqual(display.short_name("M 31", 3), "")
        self.assertEqual(display.short_name("M 31", 4), "M 31")

    def test_unnamed_targets_show_coordinates(self):
        # Star-chart apps and the control page's Goto send coordinates only
        for label in ("", centering.APP_TARGET, centering.MANUAL_TARGET):
            self.ctl.state, self.ctl.target, self.ctl.target_label = "slewing", (3.0, 30.0), label
            self.assertEqual(self.ctl.target_name, "")
            self.assertEqual(self.screen().lines[0], f"to {format_pos((3.0, 30.0))}")
            self.ctl.state, self.ctl.error_arcsec = "centered", 12.0
            self.assertEqual(self.screen().lines[0], '12" off')

    def test_solve_here(self):
        async def scenario():
            self.camera.delay = 0.05
            self.ctl.solve_here()
            await asyncio.sleep(0.02)
            s = self.screen()
            self.assertEqual((s.title, s.lines), ("SOLVING", ["exposing"]))
            await self.ctl._task
            s = self.screen()
            self.assertEqual(s.title, "READY")
            self.assertIn("solved:", s.lines[0])
            self.assertEqual(self.screen(later=display.NOTICE_S + 1).lines[1], ADDRESS)
        asyncio.run(scenario())

    def test_failure_stays_until_the_scope_moves(self):
        async def scenario():
            async def fail(path, hint):
                raise SolveError("no solution found")
            self.ctl.solver.solve = fail
            self.ctl.solve_here()
            await self.ctl._task
            s = self.screen(later=600)
            self.assertEqual(s.title, "FAILED")
            self.assertIn("no solution found", s.lines[0])
            await asyncio.sleep(0.02)
            await self.ctl.manual_move("n", True)
            self.assertEqual(self.screen().title, "READY")
        asyncio.run(scenario())

    def test_centered_doesnt_survive_a_nudge(self):
        async def scenario():
            self.ctl.goto(5.0, 10.0)
            await self.ctl._task
            self.assertEqual(self.screen().title, "CENTERED")
            await asyncio.sleep(0.02)
            await self.ctl.manual_move("n", True)
            self.mount.slewing = True
            self.assertEqual(self.screen().title, "MOVING")
            self.mount.slewing = False
            self.assertEqual(self.screen().title, "READY")
        asyncio.run(scenario())

    def test_joystick_shows_moving(self):
        async def scenario():
            await self.ctl.joystick(1.0, 0.0)
            self.assertEqual(self.screen().title, "MOVING")
            await self.ctl.joystick(0.0, 0.0)
            self.assertEqual(self.screen().title, "READY")
        asyncio.run(scenario())

    def test_focusing(self):
        self.ctl.state = "focusing"
        self.ctl.frame = {"stars": 12, "hfr": 3.0}         # from a solve, before this focus run
        self.assertEqual(self.screen().lines, ["looking for stars"])
        self.ctl.frame = {"stars": 12, "hfr": 3.0, "best_hfr": 2.51}
        self.assertEqual(self.screen().lines, ["HFR 3.00 best 2.51", "12 stars"])


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus()
        self.oled = Oled(self.bus.open)

    def test_turns_on_only_once_drawn(self):
        frame = Screen("READY", ["hello"]).draw()
        self.oled.show(frame)
        self.assertEqual(self.bus.on_with, frame)

    def test_sends_only_what_changed(self):
        self.oled.show(Screen("READY", ["one", "two"]).draw())
        n = self.bus.writes
        self.oled.show(Screen("READY", ["one", "two"]).draw())
        self.assertEqual(self.bus.writes, n)
        new = Screen("READY", ["one", "three"]).draw()
        self.oled.show(new)
        self.assertEqual(self.bus.writes, n + 2)          # one page: its address, then its data
        self.assertEqual(bytes(self.bus.ram), new)

    def test_ssd1306_128x64(self):
        bus = FakeBus(64)
        oled = Oled(bus.open, "ssd1306", 64)
        frame = Screen("FAILED", ["a long reason " * 6]).draw(height=64)
        oled.show(frame)
        self.assertEqual(bus.on_with, frame)
        init = bus.commands[0]
        self.assertEqual(init[init.index(0xA8) + 1], 63)            # 64 rows
        self.assertEqual(init[init.index(0xDA) + 1], 0x12)          # wired as on 64-row modules
        self.assertEqual(self.bus.commands, [])                     # (the 32-row one wasn't touched)
        Oled(self.bus.open).show(Screen("READY", []).draw())
        init = self.bus.commands[0]
        self.assertEqual((init[init.index(0xA8) + 1], init[init.index(0xDA) + 1]), (31, 0x02))

    def test_sh1106(self):
        bus = FakeSh1106()
        oled = Oled(bus.open, "sh1106", 64)
        frame = Screen("READY", ["one", "two", "three"]).draw(height=64)
        oled.show(frame)
        self.assertEqual(bus.on_with, frame)
        self.assertNotIn(0xAA, bus.ram[:2] + bus.ram[130:132])     # no power-up noise at the edges
        n = bus.writes
        new = Screen("READY", ["one", "two", "four"]).draw(height=64)
        oled.show(new)
        self.assertEqual(bus.writes, n + 2)                         # one page: its address, then its data
        self.assertEqual(bytes(bus.visible()), new)
        oled.off()
        self.assertFalse(bus.on)

    def test_ssd1305(self):
        bus = FakeSsd1305()
        oled = Oled(bus.open, "ssd1305", 32)
        frame = Screen("READY", ["one", "two"]).draw()
        oled.show(frame)
        self.assertEqual(bus.on_with, frame)
        self.assertEqual(bytes(bus.ram[:4]), bytes(4))                  # hidden columns blanked
        init = bus.commands[0]
        self.assertEqual((init[init.index(0xA8) + 1], init[init.index(0xDA) + 1]), (31, 0x12))
        new = Screen("READY", ["one", "three"]).draw()
        n = bus.writes
        oled.show(new)
        self.assertEqual(bus.writes, n + 2)
        self.assertEqual(bytes(bus.visible()), new)

    def test_bad_geometry(self):
        with self.assertRaises(ValueError):
            Oled(self.bus.open, "ssd1306", 48)
        with self.assertRaises(ValueError):
            Oled(self.bus.open, "st7735", 64)

    def test_redraws_after_a_glitch(self):
        frame = Screen("READY", []).draw()
        self.oled.show(frame)
        self.bus.ram[:] = bytes(len(self.bus.ram))        # the chip lost power for a moment
        self.bus.on = False
        self.oled.init_t -= display.REFRESH_S + 1
        self.oled.show(frame)
        self.assertTrue(self.bus.on)
        self.assertEqual(bytes(self.bus.ram), frame)

    def test_reopens_after_being_unplugged(self):
        frame = Screen("READY", []).draw()
        self.oled.show(frame)
        self.bus.broken = True
        with self.assertRaises(OSError):
            self.oled.show(Screen("FAILED", []).draw())
        self.bus.broken = False
        self.oled.show(frame)
        self.assertEqual(self.bus.opens, 2)
        self.assertEqual(bytes(self.bus.ram), frame)

    def test_off_is_final(self):
        self.oled.show(Screen("READY", []).draw())
        self.oled.off()
        self.assertFalse(self.bus.on)
        self.oled.show(Screen("FAILED", []).draw())       # a late update from the worker thread
        self.assertFalse(self.bus.on)

    def test_run_survives_errors_and_blanks_on_exit(self):
        async def scenario():
            d = StatusDisplay(SimpleNamespace(state_time=0.0), None, self.oled)
            self.bus.broken = True
            with mock.patch.object(display, "TICK_S", 0.01), mock.patch.object(display, "RETRY_S", 0.01), \
                    mock.patch.object(display, "status_screen", lambda *a: Screen("READY", [])), \
                    self.assertLogs("borkedsight.display", "INFO") as logs:
                task = asyncio.create_task(d.run())
                await asyncio.sleep(0.2)
                self.bus.broken = False
                await asyncio.sleep(0.2)
                self.assertTrue(self.bus.on)
                with mock.patch.object(display, "status_screen", side_effect=KeyError("bug")):
                    await asyncio.sleep(0.1)
                self.assertFalse(task.done())
                task.cancel()
                await asyncio.wait({task})
            self.assertFalse(self.bus.on)
            self.assertLessEqual(len(logs.output), 5)      # says so once, not on every retry
        asyncio.run(scenario())

    @unittest.skipUnless(os.name == "posix", "fcntl")
    def test_spi_device(self):
        with tempfile.NamedTemporaryFile() as spidev, mock.patch("fcntl.ioctl") as ioctl:
            dev = display.SpiDevice(spidev.name, dc=24, reset=25, gpio=FakeGpio)
            gpio = FakeGpio.last
            self.assertEqual(gpio.lines, [24, 25])
            self.assertEqual(gpio.log, [(25, False), (25, True)])           # reset pulse
            self.assertEqual([c.args[1] for c in ioctl.call_args_list], [0x40016B01, 0x40046B04])
            dev.write(bytes((0x00, 0xAF)))
            self.assertFalse(gpio.values[24])                               # command
            dev.write(bytes((0x40, 0x01, 0x02)))
            self.assertTrue(gpio.values[24])                                # data
            dev.close()
            self.assertTrue(gpio.closed)
            self.assertEqual(Path(spidev.name).read_bytes(), bytes((0xAF, 0x01, 0x02)))   # control bytes not sent

    @unittest.skipUnless(os.name == "posix", "fcntl")
    def test_gpio_request_layout(self):
        seen = {}

        def ioctl(fd, request, arg):
            if request == display._GPIO_V2_GET_LINE:
                seen["req"] = bytes(arg)
                struct.pack_into("i", arg, 588, 99)
            else:
                seen.setdefault("set", []).append((request, arg))
        with tempfile.NamedTemporaryFile() as chip, mock.patch("fcntl.ioctl", ioctl),                 mock.patch.object(display, "_gpio_chip", lambda: chip.name), mock.patch.object(display.os, "close"):
            g = display.GpioOutputs([24, 25], high=[25])
            self.assertEqual(g.fd, 99)
            req = seen["req"]
            self.assertEqual(len(req), 592)
            self.assertEqual(struct.unpack_from("2I", req, 0), (24, 25))
            self.assertEqual(req[256:268], b"borkedsight\0")
            self.assertEqual(struct.unpack_from("QI", req, 288), (display._GPIO_V2_LINE_FLAG_OUTPUT, 1))
            self.assertEqual(struct.unpack_from("IIQQ", req, 320), (2, 0, 0b10, 0b11))   # 25 starts high
            self.assertEqual(struct.unpack_from("I", req, 560), (2,))
            g.set(25, False)
            self.assertEqual(seen["set"], [(display._GPIO_V2_LINE_SET_VALUES, struct.pack("QQ", 0, 0b10))])

    def test_config(self):
        cfg = load_config(None)["display"]
        self.assertIsNone(make_display(None, None, cfg))                      # off by default
        with mock.patch.object(display.os, "name", "posix"):
            self.assertIsNotNone(make_display(None, None, cfg | {"type": "pioled"}))
            with self.assertLogs("borkedsight.display", "WARNING"):
                self.assertIsNone(make_display(None, None, cfg | {"type": "nixie"}))
            with self.assertLogs("borkedsight.display", "WARNING"):
                self.assertIsNone(make_display(None, None, cfg | {"type": "pioled", "address": "x"}))
            with self.assertLogs("borkedsight.display", "WARNING"):
                self.assertIsNone(make_display(None, None, cfg | {"type": "ssd1306", "height": 48}))
            for kind, height, want in (("pioled", None, ("ssd1306", 32)), ("SSD1306", None, ("ssd1306", 64)),
                                       ("ssd1306", 32, ("ssd1306", 32)), ("sh1106", None, ("sh1106", 64)),
                                       ("waveshare-2.23", None, ("ssd1305", 32))):
                screen = make_display(None, None, cfg | {"type": kind, "height": height}).screen
                self.assertEqual((screen.controller, screen.height), want, kind)
            with mock.patch.object(display, "SpiDevice") as spi:
                make_display(None, None, cfg | {"type": "waveshare-2.23"}).screen.open_device()
                spi.assert_called_once_with("/dev/spidev0.0", 24, 25)
            with self.assertLogs("borkedsight.display", "WARNING"):       # SPI without a D/C line
                self.assertIsNone(make_display(None, None, cfg | {"type": "ssd1305", "interface": "spi"}))
            with self.assertLogs("borkedsight.display", "WARNING"):
                self.assertIsNone(make_display(None, None, cfg | {"type": "ssd1305", "interface": "usb"}))


if __name__ == "__main__":
    unittest.main()
