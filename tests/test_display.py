"""Status screen: what it says, how it's drawn, and the SSD1306 driver against a fake bus."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from borkedsight import display
from borkedsight.centering import Controller
from borkedsight.config import load_config
from borkedsight.display import (Frame, HEIGHT, Screen, Ssd1306, StatusDisplay, WIDTH, _FONT, format_angle,
                                 format_pos, make_display, status_screen)
from borkedsight.solver import SolveError
from tests.test_centering import SimCamera, SimMount, SimSolver

ADDRESS = "IP 192.168.1.229"


class FakeBus:
    """Acts like the SSD1306: keeps the RAM and the few registers we care about."""

    def __init__(self):
        self.ram = bytearray(b"\xAA" * (WIDTH * 4))     # noise, as after power-up
        self.on = False
        self.page = 0
        self.writes = 0
        self.opens = 0
        self.broken = False
        self.on_with = None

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
            self.ram[self.page * WIDTH:self.page * WIDTH + len(data) - 1] = data[1:]
        elif data[1] == 0x21:
            self.page = data[5]
        elif data[1] in (0xAE, 0xAF):
            self.on = data[1] == 0xAF
            if self.on:
                self.on_with = bytes(self.ram)

    def close(self):
        pass


class DrawingTests(unittest.TestCase):
    def test_font_is_complete(self):
        self.assertEqual(len(_FONT), 96 * 5)

    def test_every_title_fits(self):
        for title in ("SLEWING", "CENTERING", "SOLVING", "CALIBRATING", "FOCUSING", "MOVING", "CENTERED",
                      "CALIBRATED", "FAILED", "PARKED", "UNALIGNED", "NO CAMERA", "NO MOUNT", "NO INDI", "READY"):
            advance = 12 if len(title) * 12 - 2 <= WIDTH else 11
            self.assertLessEqual(len(title) * advance - 1, WIDTH, title)

    def test_drawing_off_the_edge_is_clipped(self):
        f = Frame()
        f.text(120, 28, "WWW")
        self.assertEqual(len(f.buf), WIDTH * HEIGHT // 8)

    def test_unknown_characters_dont_crash(self):
        self.assertEqual(Screen("A", ["—\x07"]).draw(), Screen("A", ["??"]).draw())

    def test_long_messages_page_through(self):
        s = Screen("FAILED", ["one two three four five six seven eight nine ten eleven twelve thirteen"])
        first, second = s.draw(0), s.draw(display.PAGE_S)
        self.assertNotEqual(first, second)
        self.assertEqual(s.draw(2 * display.PAGE_S), first)      # two pages, then round again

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
        self.oled = Ssd1306(self.bus.open)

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

    def test_config(self):
        cfg = load_config(None)["display"]
        self.assertIsNone(make_display(None, None, cfg))                      # off by default
        with mock.patch.object(display.os, "name", "posix"):
            self.assertIsNotNone(make_display(None, None, cfg | {"type": "pioled"}))
            with self.assertLogs("borkedsight.display", "WARNING"):
                self.assertIsNone(make_display(None, None, cfg | {"type": "nixie"}))
            with self.assertLogs("borkedsight.display", "WARNING"):
                self.assertIsNone(make_display(None, None, cfg | {"type": "pioled", "address": "x"}))


if __name__ == "__main__":
    unittest.main()
