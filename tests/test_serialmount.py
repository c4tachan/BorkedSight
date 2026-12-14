import asyncio
import time
import unittest
from datetime import datetime, timezone

from borkedsight.coords import alt_az, lst_hours, norm_hours
from borkedsight.devices import DeviceError
from borkedsight.serialmount import (SC, SerialLx200Mount, Transport, _reply_length, format_dec,
                                     format_dm, format_ra, make_mount)

DEG = "\xdf"     # the Autostar's degree sign

# Part of the real 43Eg menu, from MyScope's :EQ walk (some sibling lists cut short).
# address: (next sibling, first child, name); :EQ0# answers like the first top-level item.
MENU_43EG = {
    0: (9242, 9274, "Object"), 9226: (9242, 9274, "Object"), 9242: (10202, 10218, "Event"),
    10202: (10490, 0, "Guided Tour"), 10490: (10506, 0, "Glossary"),
    10506: (9258, 10522, "Utilities"), 9258: (9226, 10858, "Setup"),
    10218: (10234, 0, "Sunrise"), 10234: (10266, 0, "Sunset"), 10266: (10282, 0, "Moonrise"),
    10282: (10218, 0, "Moonset"),
    10858: (10874, 10906, "Align"), 10874: (10858, 0, "Date"),
    10906: (10954, 0, "Easy"), 10954: (10970, 0, "One Star"), 10970: (10906, 0, "Two Star"),
}
STARTUP_PROMPT = "Press 0 to Align"
STARTUP_SCREEN = "\x80Press 0 to Alignor MODE for Menu#"
MAIN_MENU_SCREEN = "\x96Select Item:    Object          #"
ES_SCREENS = {10282: "\x98Moon Sets At    03:47 PM        #"}
CENTER_ARCTURUS = "\x96Center Arcturus Press ENTER     #"
CENTER_VEGA = "\x96Center Vega     Press ENTER     #"
ALIGNED_SCREEN = "\x96Alignment       Successful      #"


class FakeHandset(Transport):
    """An Autostar #497 (43Eg) as seen in bench tests: answers LX200 commands."""

    def __init__(self, high_precision=True, aligned=False):
        super().__init__()
        self.sent: list[tuple[float, str]] = []
        self.silent = False
        self.high_precision = high_precision
        self.aligned = aligned
        self.ra, self.dec = (6.9, 55.0) if aligned else (0.0, 0.0)
        self.alt, self.az = 0.0, 0.0
        self.tracking = False
        self.slew_polls = 0          # :D# answers "moving" this many more times
        self.pending = None          # where a slew ends up
        self.target_ra = self.target_dec = self.target_alt = self.target_az = None
        self.lat, self.west = "+35*00", "080*52"
        self.lx_offset = "+05.0"
        self.dst = False             # handset adds an hour to what it reports
        self.goto_reply = "0"
        self.screen = "\x96Setup:           Align          #"
        self.mode_screens: list[str] = []         # what each MODE press shows next (then: no change)
        self.ran: list[int] = []                  # :ES addresses the handset acted on
        # Running an Align item shows these screens one per ENTER, slewing before each;
        # None: aligned and straight back to the main menu (no "Successful" screen).
        self.align_script: list[str | None] = []
        self.aligning = False
        self.count_stars = False                  # :GW# counts the stars accepted so far
        self.stars = 0
        self.es_delay = 0.0                       # seconds before :ES changes the screen
        self.keys: list[int] = []
        self.gr_replies: list[str | None] = []   # canned :GR# replies (None: silent) before the real ones
        self.ed_drops = 0                        # :ED# requests to leave unanswered
        self.d_drops = 0                         # :D# requests to leave unanswered
        self.drops_per_slew = (0, 0)             # (ed_drops, d_drops) set at each alignment slew
        self.rate = "RS"
        self.move_speeds = {"RG": 0.016, "RC": 0.14, "RM": 1.0, "RS": 9.0}   # deg/s: twice the guesses
        self.ignore_moves = False
        self._moving: dict[str, tuple[float, float]] = {}
        self._pending = ""

    def write(self, data: bytes) -> None:
        self._pending += data.decode("latin-1")
        while "#" in self._pending:
            cmd, self._pending = self._pending.split("#", 1)
            cmd = cmd[cmd.index(":") + 1:] if ":" in cmd else cmd
            self.sent.append((time.monotonic(), cmd))
            reply = None if self.silent else self.answer(cmd)
            if reply:
                asyncio.get_running_loop().call_later(0.002, self.feed, reply.encode("latin-1"))

    @staticmethod
    def _hms(h):
        t = round(h * 3600) % 86400
        return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"

    def _dms(self, d, width=2):
        t = round(abs(d) * 3600)
        sign = "-" if d < 0 else "+"
        if not self.high_precision:
            return f"{sign}{t // 3600:0{width}d}{DEG}{t // 60 % 60:02d}"
        return f"{sign}{t // 3600:0{width}d}{DEG}{t // 60 % 60:02d}:{t % 60:02d}"

    def answer(self, cmd: str) -> str | None:
        c2, arg = cmd[:2], cmd[2:]
        if cmd == "GVP":
            return "Autostar#"
        if cmd == "GVN":
            return "43Eg#"
        if cmd == "GR":
            if self.gr_replies:
                return self.gr_replies.pop(0)
            if not self.high_precision:
                return f"{int(self.ra):02d}:{(self.ra % 1) * 60:04.1f}#"
            return self._hms(self.ra) + "#"
        if cmd == "GD":
            return self._dms(self.dec) + "#"
        if cmd == "GA":
            return self._dms(self.alt) + "#"
        if cmd == "GZ":
            return self._dms(self.az, 3)[1:] + "#"
        if cmd == "U":
            self.high_precision = not self.high_precision
            return None
        if cmd == "GW":
            stars = "2" if self.aligned else str(self.stars) if self.count_stars else "0"
            return "A" + ("T" if self.tracking else "N") + stars
        if cmd == "Gt":
            return f"{self.lat}#".replace("*", DEG)
        if cmd == "Gg":
            return f"{self.west}#".replace("*", DEG)
        if cmd == "GG":
            if self.dst:
                return f"{float(self.lx_offset) - 1:+05.1f}#"
            return self.lx_offset + "#"
        if c2 in ("St", "Sg"):
            setattr(self, "lat" if c2 == "St" else "west", arg)
            return "1"
        if c2 == "SG":
            self.lx_offset = arg
            return "1"
        if c2 == "SL":
            return "1"
        if c2 == "SC":
            return "1Updating Planetary Data#                                #"
        if c2 == "Sr":
            self.target_ra = arg
            return "1"
        if c2 == "Sd":
            self.target_dec = arg
            return "1"
        if c2 == "Sa":
            self.target_alt = arg
            return "1"
        if c2 == "Sz":
            self.target_az = arg
            return "1"
        if cmd == "MS":
            if self.goto_reply == "0":
                self.slew_polls = 2
                self.pending = ("radec", self.target_ra, self.target_dec)
                return "0"
            return self.goto_reply
        if cmd == "MA":
            self.slew_polls = 2
            self.tracking = False                # as seen on the real handset
            self.pending = ("altaz", self.target_alt, self.target_az)
            return "0"
        if cmd == "D":
            if self.d_drops:
                self.d_drops -= 1
                return None
            if self.slew_polls > 0:
                self.slew_polls -= 1
                return "\x7f#"
            if self.pending:
                kind, a, b = self.pending
                if kind == "radec":
                    from borkedsight.coords import parse_sexagesimal
                    self.ra, self.dec = parse_sexagesimal(a), parse_sexagesimal(b)
                self.pending = None
            return "#"
        if cmd == "CM":
            if self.aligned:                     # an unaligned Autostar ignores syncs
                from borkedsight.coords import parse_sexagesimal
                self.ra, self.dec = parse_sexagesimal(self.target_ra), parse_sexagesimal(self.target_dec)
            return " M31 EX GAL MAG 3.5 SZ178.0'#"
        if cmd == "AA":
            self.tracking = True
            return None
        if cmd == "ED":
            if self.ed_drops:                    # the real 43Eg sometimes misses one mid-slew
                self.ed_drops -= 1
                return None
            return self.screen
        if c2 == "EK":
            self.keys.append(int(arg))
            if int(arg) == 9 and self.mode_screens:
                self.screen = self.mode_screens.pop(0)
            if int(arg) == 13 and self.aligning and "Center" in self.screen:
                self.stars += 1
            if int(arg) in (13, 68) and self.aligning:     # ENTER, or Scroll Down: another star
                self._next_align_screen()
            return None
        if c2 == "EQ":
            item = MENU_43EG.get(int(arg))
            return f"{item[0]} {item[1]} {item[2]}#" if item else None
        if c2 == "ES":
            if STARTUP_PROMPT not in self.screen:         # ignored at the startup prompt
                self.ran.append(int(arg))
                shown = ES_SCREENS.get(int(arg), f"\x98Ran {arg:<12}                #")
                if self.es_delay:
                    asyncio.get_running_loop().call_later(self.es_delay, setattr, self, "screen", shown)
                else:
                    self.screen = shown
                if int(arg) in (10906, 10954, 10970) and self.align_script:
                    self.aligning = True
                    self._next_align_screen()
            return None
        if cmd in ("RG", "RC", "RM", "RS"):
            self.rate = cmd
            return None
        if cmd in ("Mn", "Ms", "Me", "Mw"):
            if not self.ignore_moves:
                axis = "alt" if cmd[1] in "ns" else "az"
                sign = {"n": 1, "s": -1, "e": -1, "w": 1}[cmd[1]]   # :Me# lowers az, as on the bench
                self._moving[axis] = (time.monotonic(), sign * self.move_speeds[self.rate])
            return None
        if cmd in ("Q", "Qn", "Qs", "Qe", "Qw"):
            for axis in (("alt", "az") if cmd == "Q" else ("alt" if cmd[1] in "ns" else "az",)):
                if axis in self._moving:
                    t0, speed = self._moving.pop(axis)
                    moved = (time.monotonic() - t0) * speed
                    if axis == "alt":
                        self.alt += moved
                    else:
                        self.az = (self.az + moved) % 360.0
            return None
        return None                              # the unknown

    def _next_align_screen(self) -> None:
        if not self.align_script:
            return
        nxt = self.align_script.pop(0)
        if nxt is None or "Successful" in nxt:
            self.aligned, self.aligning = True, False
            self.ra, self.dec = 6.9, 55.0
            self.screen = MAIN_MENU_SCREEN if nxt is None else nxt
        else:
            self.screen = nxt
            self.slew_polls = 2
            self.ed_drops, self.d_drops = self.drops_per_slew

    def commands(self, prefix: str = "") -> list[str]:
        return [c for _, c in self.sent if c.startswith(prefix)]

    def actions(self) -> list[str]:
        """Commands other than the background polls."""
        return [c for c in self.commands() if c not in ("GR", "GD", "GW", "D")]


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def make(handset=None, **cfg):
    h = handset or FakeHandset()
    m = SerialLx200Mount({"poll_interval_s": 0.02, "serial_gap_s": 0.0, "serial_retry_s": 0.02,
                          "serial_timeout_s": 0.1,
                          "connect_timeout_s": 2, **cfg}, transport_factory=lambda: h)
    return m, h


class FormatTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(format_ra(5.5 + 1 / 3600), "05:30:01")
        self.assertEqual(format_ra(23.99999), "00:00:00")
        self.assertEqual(format_dec(-5.25), "-05*15:00")
        self.assertEqual(format_dec(91), "+90*00:00")
        self.assertEqual(format_dm(35.0, 2, True), "+35*00")
        self.assertEqual(format_dm(80.8667, 3, False), "080*52")
        self.assertEqual(format_dm(359.995, 3, False), "000*00")     # not 360*00

    def test_reply_lengths(self):
        self.assertIsNone(_reply_length(SC, bytearray(b"1Updating Planetary Data#   ")))
        self.assertEqual(_reply_length(SC, bytearray(b"1Updating#  #extra")), 13)
        self.assertEqual(_reply_length(SC, bytearray(b"0")), 1)
        self.assertEqual(_reply_length(3, bytearray(b"AT0")), 3)


class SerialMountTests(unittest.TestCase):
    def test_connects_and_reads_handset(self):
        async def go():
            m, h = make()
            await m.resolve()
            self.assertTrue(m.is_connected())
            self.assertEqual(m.device, "Autostar 43Eg")
            lat, lon = m.site()
            self.assertAlmostEqual(lat, 35.0)
            self.assertAlmostEqual(lon, -80.8667, places=3)
            self.assertTrue(m.is_altaz())
            self.assertEqual(m.position(), (0.0, 0.0))
            self.assertTrue(m.position_unset())       # unaligned Autostar
            self.assertIsNone(m.parked())
            await m.close()
        run(go())

    def test_low_precision_handset_is_switched(self):
        async def go():
            m, h = make(FakeHandset(high_precision=False))
            await m.resolve()
            self.assertIn("U", h.commands())
            self.assertTrue(h.high_precision)
            await m.close()
        run(go())

    def test_goto_waits_for_the_slew(self):
        async def go():
            m, h = make()
            await m.resolve()
            task = asyncio.create_task(m.goto(5.5, -5.25))
            for _ in range(100):
                if m.is_slewing():
                    break
                await asyncio.sleep(0.005)
            self.assertTrue(m.is_slewing())
            await task
            self.assertFalse(m.is_slewing())
            self.assertIn("Sr05:30:00", h.commands())
            self.assertIn("Sd-05*15:00", h.commands())
            ra, dec = m.position()
            self.assertAlmostEqual(ra, 5.5)
            self.assertAlmostEqual(dec, -5.25)
            await m.close()
        run(go())

    def test_refused_goto_raises_with_the_handset_message(self):
        async def go():
            m, h = make()
            h.goto_reply = "1Object Below Horizon#"
            await m.resolve()
            with self.assertRaisesRegex(DeviceError, "Below Horizon"):
                await m.goto(1, -80)
            self.assertFalse(m.is_slewing())
            await m.close()
        run(go())

    def test_ignored_sync_shows_the_real_position(self):
        # INDI's driver echoed synced coordinates, so a sync the handset ignored looked
        # like it worked. Here position() is what the handset reports afterwards.
        async def go():
            m, h = make()
            await m.resolve()
            await m.sync(10.0, 20.0)
            self.assertEqual(m.position(), (0.0, 0.0))
            self.assertIn("CM", h.commands())
            await m.close()
        run(go())

    def test_accepted_sync(self):
        async def go():
            m, h = make(FakeHandset(aligned=True))
            await m.resolve()
            await m.sync(10.0, 20.0)
            ra, dec = m.position()
            self.assertAlmostEqual(ra, 10.0)
            self.assertAlmostEqual(dec, 20.0)
            await m.close()
        run(go())

    def test_set_site_and_time(self):
        async def go():
            m, h = make()
            await m.resolve()
            self.assertTrue(await m.set_site(35.0, -80.8667))
            self.assertIn("St+35*00", h.commands())
            self.assertIn("Sg080*52", h.commands())
            utc = datetime(2026, 12, 6, 23, 50, 54, tzinfo=timezone.utc)
            self.assertTrue(await m.set_time(utc, -5.0))
            self.assertEqual(h.actions()[-4:], ["SG+05.0", "SL18:50:54", "SC12/06/26", "GG"])
            await m.close()
        run(go())

    def test_daylight_saving_on_the_handset_is_reported(self):
        async def go():
            m, h = make()
            h.dst = True
            await m.resolve()
            with self.assertLogs("borkedsight.serialmount", "WARNING") as logs:
                await m.set_time(datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), -5.0)
            self.assertIn("Daylight Saving", logs.output[0])
            await m.close()
        run(go())

    def test_abort_does_not_wait_for_the_queue(self):
        async def go():
            m, h = make()
            await m.resolve()
            h.silent = True                          # a query now waits out its timeout
            slow = asyncio.create_task(m._query(":GR#", "hash", timeout=1.0))
            await asyncio.sleep(0.05)
            await m.abort()
            self.assertEqual(h.commands()[-1], "Q")
            self.assertFalse(slow.done())
            slow.cancel()
            await m.close()
        run(go())

    def test_silent_handset_disconnects_and_reconnects(self):
        async def go():
            m, h = make()
            await m.resolve()
            h.silent = True
            for _ in range(200):
                if not m.is_connected():
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(m.is_connected())
            self.assertIsNone(m.position())
            with self.assertRaises(DeviceError):
                await m.move("n", True)
            await m.move("n", False)                  # stops never raise (still sent, in case)
            self.assertEqual(h.commands()[-1], "Qn")
            h.silent = False
            m.connect_timeout_s = 3
            await m.resolve()
            self.assertTrue(m.is_connected())
            await m.close()
        run(go())

    def test_commands_are_spaced(self):
        async def go():
            m, h = make(serial_gap_s=0.05)
            await m.resolve()
            times = [t for t, _ in h.sent]
            gaps = [b - a for a, b in zip(times, times[1:])]
            self.assertGreaterEqual(min(gaps), 0.045)
            await m.close()
        run(go())

    def test_tracking_is_started_only_when_off(self):
        async def go():
            m, h = make()
            await m.resolve()
            await m.set_tracking(True)
            self.assertEqual(h.commands().count("AA"), 1)
            self.assertTrue(h.tracking)
            await m.set_tracking(True)
            self.assertEqual(h.commands().count("AA"), 1)
            await m.close()
        run(go())

    def test_altaz_goto_restarts_tracking(self):
        async def go():
            m, h = make()
            await m.resolve()
            h.tracking = True
            await m.goto_altaz(20, 90)
            self.assertIn("Sa+20*00", h.commands())
            self.assertIn("Sz090*00", h.commands())
            self.assertIn("MA", h.commands())
            self.assertTrue(h.tracking)               # :MA# stopped it; :AA# restarted it
            with self.assertRaises(ValueError):
                await m.goto_altaz(-5, 90)
            await m.close()
        run(go())

    def test_screen_and_keys(self):
        async def go():
            m, h = make()
            await m.resolve()
            self.assertEqual(await m.screen(), ("Setup:", "Align"))
            await m.press_key(13)
            self.assertEqual(h.keys, [13])
            await m.close()
        run(go())

    def test_main_menu_from_the_startup_prompt(self):
        async def go():
            m, h = make()
            h.screen, h.mode_screens = STARTUP_SCREEN, [MAIN_MENU_SCREEN]
            self.assertEqual(await m.main_menu(), ("Select Item:", "Object"))
            self.assertEqual(h.keys, [9, 9, 9, 9])     # one to get there, three that change nothing
            await m.close()
        run(go())

    def test_main_menu_from_deep_in_the_menus(self):
        async def go():
            m, h = make()
            h.mode_screens = ["\x96Align:          Easy            #", "\x96Setup:          Align           #",
                              MAIN_MENU_SCREEN]
            self.assertEqual(await m.main_menu(confirm=2), ("Select Item:", "Object"))
            self.assertEqual(len(h.keys), 3 + 2)
            await m.close()
        run(go())

    def test_main_menu_gives_up_on_a_screen_that_keeps_changing(self):
        async def go():
            m, h = make()
            h.mode_screens = [f"\x96Screen {i:<9}                #" for i in range(50)]
            with self.assertRaisesRegex(DeviceError, "never settled"):
                await m.main_menu(max_presses=6)
            self.assertEqual(len(h.keys), 6)
            await m.close()
        run(go())

    def test_find_menu(self):
        async def go():
            m, h = make()
            self.assertEqual(await m.find_menu("Setup", "Align", "One Star"), 10954)
            self.assertEqual(await m.find_menu("setup", "ALIGN"), 10858)
            self.assertEqual(await m.find_menu("Object"), 9226)      # its real address, not 0
            self.assertEqual([a for a, _, _ in await m.menu_children()],
                             [9226, 9242, 10202, 10490, 10506, 9258])
            with self.assertRaisesRegex(DeviceError, "no 'Three Star'.*Easy, One Star, Two Star"):
                await m.find_menu("Setup", "Align", "Three Star")
            with self.assertRaisesRegex(DeviceError, "no sub-menu"):
                await m.find_menu("Glossary", "Anything")
            self.assertEqual(h.keys, [])                               # reading the menu presses nothing
            await m.close()
        run(go())

    def test_run_menu_gets_past_the_startup_prompt_first(self):
        async def go():
            m, h = make()
            h.screen, h.mode_screens = STARTUP_SCREEN, [MAIN_MENU_SCREEN]
            self.assertEqual(await m.run_menu("Event", "Moonset"), ("Moon Sets At", "03:47 PM"))
            self.assertEqual(h.ran, [10282])
            self.assertLess(h.commands().index("EK9"), h.commands().index("ES10282"))
            await m.close()
        run(go())

    def test_run_menu_reports_an_ignored_request(self):
        async def go():
            m, h = make()
            h.screen = STARTUP_SCREEN                    # MODE doesn't get it past the prompt
            with self.assertRaisesRegex(DeviceError, "ignored the request to run Event > Sunset"):
                await m.run_menu("Event", "Sunset")
            self.assertEqual(h.ran, [])
            await m.close()
        run(go())

    def test_run_menu_waits_for_a_slow_handset(self):
        async def go():
            m, h = make()
            h.screen, h.mode_screens, h.es_delay = STARTUP_SCREEN, [MAIN_MENU_SCREEN], 0.3
            self.assertEqual(await m.run_menu("Event", "Moonset"), ("Moon Sets At", "03:47 PM"))
            await m.close()
        run(go())

    def _aligning_handset(self, script):
        h = FakeHandset()
        h.screen, h.mode_screens, h.align_script = STARTUP_SCREEN, [MAIN_MENU_SCREEN], script
        return make(h, align_prompt_s=0.0)

    def test_align_presses_enter_at_each_star(self):
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, ALIGNED_SCREEN])
            shown, stars = [], []

            async def at_star(text):
                stars.append(text)

            self.assertEqual(await m.align("Easy", shown.append, at_star), "Alignment Successful")
            self.assertEqual(h.ran, [10906])
            self.assertEqual(h.keys.count(13), 2)
            self.assertEqual(stars, ["Center Arcturus Press ENTER", "Center Vega Press ENTER"])
            self.assertIn("Center Vega Press ENTER", shown)
            self.assertNotEqual(m.position(), (0.0, 0.0))        # position read again afterwards
            # ENTER only once the slew to each star had finished
            cmds = h.commands()
            first_enter = cmds.index("EK13")
            self.assertGreaterEqual(cmds[:first_enter].count("D"), 3)
            await m.close()
        run(go())

    def test_align_finishing_between_two_looks(self):
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, None])
            self.assertEqual(await m.align(), "Select Item: Object")
            self.assertEqual(h.keys.count(13), 2)
            await m.close()
        run(go())

    def test_align_does_not_stop_at_the_second_star_when_one_is_aligned(self):
        # :GW# counts the stars aligned so far: "1" after the first isn't done yet.
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, ALIGNED_SCREEN])
            h.count_stars = True
            stars = []

            async def at_star(text):
                stars.append(text)

            try:
                return await m.align("Easy", None, at_star), h.keys.count(13), stars
            finally:
                await m.close()

        result, enters, stars = run(go())
        self.assertEqual(result, "Alignment Successful")
        self.assertEqual(enters, 2)
        self.assertEqual(stars, ["Center Arcturus Press ENTER", "Center Vega Press ENTER"])

    def test_align_cancelled_on_the_handset_is_not_a_success(self):
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, ALIGNED_SCREEN])
            h.count_stars = True

            async def at_star(text):
                if "Vega" in text:                       # MODE pressed on the keypad
                    h.screen, h.aligning = MAIN_MENU_SCREEN, False

            try:
                with self.assertRaisesRegex(DeviceError, "without finishing the alignment"):
                    await m.align("Easy", None, at_star)
            finally:
                await m.close()

        run(go())

    def test_align_cancelled_before_the_first_enter_does_not_wait_out_the_timeout(self):
        async def go():
            h = FakeHandset()
            h.screen, h.mode_screens = STARTUP_SCREEN, [MAIN_MENU_SCREEN]
            h.align_script = ["\x96Set Home pos.   Press ENTER     #", CENTER_VEGA, ALIGNED_SCREEN]
            m, h = make(h, align_prompt_s=30.0, align_timeout_s=60)
            loop = asyncio.get_running_loop()
            started = []

            def progress(text):                      # MODE on the keypad at the home prompt
                if not started:
                    started.append(text)
                    loop.call_later(0.2, setattr, h, "screen", MAIN_MENU_SCREEN)

            try:
                with self.assertRaisesRegex(DeviceError, "without finishing the alignment"):
                    await m.align("Easy", progress)
                self.assertNotIn(13, h.keys)
            finally:
                await m.close()

        run(go())

    def test_nudge_learning_leaves_out_sidereal_tracking(self):
        m, _ = make()
        m._site, m._mount_type = (45.0, -93.0), "A"
        pos, jd0 = (norm_hours(lst_hours(-93.0) + 1.0), 40.0), 2461000.0
        jd1 = jd0 + 6.0 / 86400.0
        m._tracking = False
        self.assertEqual(m._tracking_drift(pos, jd0, jd1), (0.0, 0.0))
        m._tracking = True
        self.assertEqual(m._tracking_drift((0.0, 0.0), jd0, jd1), (0.0, 0.0))   # unaligned: unknown
        d_alt, d_az = m._tracking_drift(pos, jd0, jd1)
        alt0, az0 = alt_az(*pos, 45.0, -93.0, jd0)
        alt1, az1 = alt_az(*pos, 45.0, -93.0, jd1)
        self.assertAlmostEqual(d_alt, alt1 - alt0, places=9)
        self.assertAlmostEqual(d_az, az1 - az0, places=9)
        self.assertGreater(abs(d_alt) + abs(d_az), 0.005)   # about a guide-rate nudge's worth

    def test_align_reports_a_failure(self):
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, "\x96Alignment       Failed          #"])
            with self.assertRaisesRegex(DeviceError, "alignment failed: Alignment Failed"):
                await m.align()
            await m.close()
        run(go())

    def test_align_home_prompt(self):
        home = "\x96Set Home pos.   Press ENTER     #"

        async def go(alt):
            m, h = self._aligning_handset([home, CENTER_VEGA, ALIGNED_SCREEN])
            h.alt = alt
            try:
                return await m.align(), h.keys.count(13)
            finally:
                await m.close()

        self.assertEqual(run(go(0.0)), ("Alignment Successful", 2))     # still at home: fine
        with self.assertRaisesRegex(DeviceError, "home position"):
            run(go(20.0))

    def test_align_asks_for_another_star_when_at_star_says_no(self):
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, ALIGNED_SCREEN])
            seen = []

            async def at_star(text):
                seen.append(text)
                return "Arcturus" not in text            # behind the house

            try:
                return await m.align("Easy", None, at_star), h.keys, seen
            finally:
                await m.close()

        result, keys, seen = run(go())
        self.assertEqual(result, "Alignment Successful")
        self.assertEqual([k for k in keys if k in (13, 68)], [68, 13])
        self.assertEqual(seen, ["Center Arcturus Press ENTER", "Center Vega Press ENTER"])

    def test_nudge_learns_each_axis_speed_and_direction(self):
        async def go():
            m, h = make()
            try:
                first = await m.nudge_altaz(0.1, 0.1)       # the guesses are half the real speed
                after_first = (h.alt, h.az)
                await m.nudge_altaz(-0.1, -0.1)
                return first, after_first, (h.alt, h.az), dict(m._nudge_rate), h.commands("R")
            finally:
                await m.close()

        first, after_first, end, rates, rate_cmds = run(go())
        self.assertAlmostEqual(after_first[0], 0.2, delta=0.04)   # overshot: guessed too slow
        self.assertAlmostEqual(after_first[1], 0.2, delta=0.04)   # and :Mw# raised the azimuth
        self.assertAlmostEqual(end[0], 0.1, delta=0.04)           # learned: right the second time
        self.assertAlmostEqual(end[1], 0.1, delta=0.04)
        self.assertAlmostEqual(rates[("alt", "CENTERING")], 0.14, delta=0.03)
        self.assertAlmostEqual(rates[("az", "CENTERING")], -0.14, delta=0.03)
        self.assertIn("RC", rate_cmds)

    def test_nudge_moves_both_axes_when_a_short_pulse_stops_first(self):
        # The alt pulse (0.36 s) ends before the serial gap lets the az start out.
        async def go():
            m, h = make()
            m._nudge_rate.update({("alt", "CENTERING"): 0.14, ("az", "CENTERING"): -0.14})
            try:
                await m.resolve()
                await m.set_slew_rate_name("GUIDE")
                m.gap_s = 0.5                              # after the quick handshake
                await m.nudge_altaz(0.05, 0.14)
                return h.alt, h.az, h.rate
            finally:
                await m.close()

        alt, az, rate = run(go())
        self.assertAlmostEqual(alt, 0.05, delta=0.03)
        self.assertAlmostEqual(az, 0.14, delta=0.05)
        self.assertEqual(rate, "RG")                       # the rate from before, back again

    def test_nudge_leaves_a_usable_rate_when_it_was_unknown(self):
        async def go():
            m, h = make()
            try:
                await m.nudge_altaz(0.1, 0.0)
                return h.rate
            finally:
                await m.close()

        self.assertEqual(run(go()), "RM")

    def test_first_big_nudge_at_a_guessed_speed_stops_short(self):
        # 2026-12-11: a 14 deg nudge at a guessed MAX speed went 29 deg, into the trees.
        async def go():
            m, h = make()
            try:
                await m.nudge_altaz(1.5, 0.0)          # FIND, speed still a guess (half the real)
                first = h.alt
                await m.nudge_altaz(-1.5, 0.0)         # learned now: the whole way
                return first, first - h.alt
            finally:
                await m.close()

        first, second = run(go())
        self.assertAlmostEqual(first, 1.8, delta=0.3)      # aimed at 60%: 1.8 s at 1 deg/s, not 3 s
        self.assertAlmostEqual(second, 1.5, delta=0.3)

    def test_nudge_at_a_guessed_speed_takes_a_slow_handset(self):
        # Weak batteries: FIND at a sixth of the guess is slow, not stuck
        async def go():
            m, h = make()
            h.move_speeds["RM"] = 0.08
            try:
                moved = await m.nudge_altaz(1.5, 0.0)
                return moved[0], m._nudge_rate.get(("alt", "FIND"))
            finally:
                await m.close()

        moved, learned = run(go())
        self.assertAlmostEqual(moved, 0.144, delta=0.05)          # 1.8 s at 0.08 deg/s
        self.assertAlmostEqual(learned, 0.08, delta=0.02)

    def test_nudge_reports_a_handset_that_does_not_move(self):
        async def go():
            m, h = make()
            h.ignore_moves = True
            try:
                with self.assertRaisesRegex(DeviceError, "didn't move"):
                    await m.nudge_altaz(0.1, 0.0)
            finally:
                await m.close()

        run(go())

    def test_align_rides_out_missed_replies_while_slewing(self):
        # Tonight's 43Eg missed an :ED# on the way to its second star.
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, ALIGNED_SCREEN])
            h.drops_per_slew = (3, 2)
            try:
                return await m.align(), h.keys.count(13)
            finally:
                await m.close()

        self.assertEqual(run(go()), ("Alignment Successful", 2))

    def test_align_gives_up_when_the_screen_stays_silent(self):
        async def go():
            m, h = self._aligning_handset([CENTER_ARCTURUS, CENTER_VEGA, ALIGNED_SCREEN])
            h.drops_per_slew = (50, 0)
            try:
                with self.assertRaisesRegex(DeviceError, "show(ing)? its screen"):
                    await m.align()
            finally:
                await m.close()

        run(go())

    def test_align_home_prompt_cut_off(self):
        # What the real 43Eg shows over :ED#: no "home" and no "ENTER" in its 16 characters.
        home = "\x96AltAz Align     Put the telescop#"

        async def go():
            m, h = self._aligning_handset([home, CENTER_VEGA, ALIGNED_SCREEN])
            try:
                return await m.align(), h.keys.count(13)
            finally:
                await m.close()

        self.assertEqual(run(go()), ("Alignment Successful", 2))

    def test_moves_and_rates(self):
        async def go():
            m, h = make()
            await m.resolve()
            await m.set_slew_rate(1.0)
            await m.set_slew_rate_name("GUIDE")
            await m.move("e", True)
            await m.move("e", False)
            self.assertEqual(h.actions()[-4:], ["RS", "RG", "Me", "Qe"])
            self.assertEqual(m.slew_rates()[0], "GUIDE")
            await m.close()
        run(go())

    def test_site_just_east_of_greenwich(self):
        async def go():
            m, h = make()
            await m.resolve()
            await m.set_site(51.48, 0.004)                # west 359.996 rounds to a full turn
            self.assertIn("Sg000*00", h.commands())
            await m.goto_altaz(30, 359.996)
            self.assertIn("Sz000*00", h.commands())
            await m.close()
        run(go())

    def test_garbled_reply_does_not_switch_precision(self):
        async def go():
            h = FakeHandset()
            h.gr_replies = ["#", "12:3#"]                 # garbage, then truncated
            m, h = make(h)
            await m.resolve()
            self.assertNotIn("U", h.commands())
            self.assertTrue(h.high_precision)
            await m.close()
        run(go())

    def test_low_precision_switch_is_confirmed(self):
        async def go():
            m, h = make(FakeHandset(high_precision=False))
            await m.resolve()
            gr = h.commands().index("U")
            self.assertIn("GR", h.commands()[gr + 1:])    # read again after toggling
            self.assertEqual(h.commands().count("U"), 1)
            await m.close()
        run(go())

    def test_abort_keeps_the_gap_before_the_next_command(self):
        async def go():
            m, h = make(serial_gap_s=0.05)
            await m.resolve()
            await m.abort()
            await m.set_tracking(True)
            i = max(i for i, (_, c) in enumerate(h.sent) if c == "Q")
            self.assertGreaterEqual(h.sent[i + 1][0] - h.sent[i][0], 0.045)
            await m.close()
        run(go())

    def test_stop_skips_the_queue_and_drops_a_queued_start(self):
        async def go():
            m, h = make()
            await m.resolve()
            h.silent = True                          # a query now waits out its timeout
            slow = asyncio.create_task(m._query(":GR#", "hash", timeout=0.3))
            await asyncio.sleep(0.02)
            start = asyncio.create_task(m.move("n", True))    # queued behind the slow query
            await asyncio.sleep(0.02)
            await m.move("n", False)
            self.assertEqual(h.commands()[-1], "Qn")          # out at once
            await slow
            await start
            self.assertNotIn("Mn", h.commands())               # never started after its stop
            await m.close()
        run(go())

    def test_stop_when_disconnected_is_quiet(self):
        async def go():
            m, h = make()
            await m.move("n", False)                  # never connected: nothing to stop
            self.assertEqual(h.commands(), [])
        run(go())

    def test_slew_from_the_keypad_shows_as_slewing(self):
        async def go():
            m, h = make()
            await m.resolve()
            h.slew_polls = 3                          # someone pressed GO TO on the handset
            for _ in range(100):
                if m.is_slewing():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(m.is_slewing())
            for _ in range(100):
                if not m.is_slewing():
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(m.is_slewing())
            await m.close()
        run(go())

    def test_handset_answering_again_after_silence_reconnects(self):
        async def go():
            m, h = make()
            await m.resolve()
            self.assertEqual(m.connections, 1)
            h.gr_replies = [None, None]               # rebooting: two polls unanswered
            for _ in range(200):
                if m.connections == 2:
                    break
                self.assertTrue(m.is_connected())    # fewer misses than a disconnect takes
                await asyncio.sleep(0.01)
            self.assertEqual(m.connections, 2)
            self.assertEqual(h.commands().count("GVP"), 2)
            await m.close()
        run(go())

    def test_unexpected_error_opening_the_port_is_retried(self):
        async def go():
            h = FakeHandset()
            attempts = []

            def factory():
                attempts.append(1)
                if len(attempts) == 1:
                    raise RuntimeError("something odd")
                return h
            m = SerialLx200Mount({"poll_interval_s": 0.02, "serial_gap_s": 0.0, "serial_retry_s": 0.02,
                                  "serial_timeout_s": 0.1, "connect_timeout_s": 2},
                                 transport_factory=factory)
            with self.assertLogs("borkedsight.serialmount", "ERROR"):
                await m.resolve()
            self.assertTrue(m.is_connected())
            self.assertEqual(len(attempts), 2)
            await m.close()
        run(go())

    def test_make_mount(self):
        self.assertIsInstance(make_mount(None, {"driver": "lx200-serial"}), SerialLx200Mount)
        with self.assertRaises(ValueError):
            make_mount(None, {"driver": "telepathy"})


if __name__ == "__main__":
    unittest.main()
