import asyncio
import time
import unittest
from datetime import datetime, timezone

from borkedsight.devices import DeviceError
from borkedsight.serialmount import (SC, SerialLx200Mount, Transport, _reply_length, format_dec,
                                     format_dm, format_ra, make_mount)

DEG = "\xdf"     # the Autostar's degree sign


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
        self.keys: list[int] = []
        self.gr_replies: list[str | None] = []   # canned :GR# replies (None: silent) before the real ones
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
            return "A" + ("T" if self.tracking else "N") + ("2" if self.aligned else "0")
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
            return self.screen
        if c2 == "EK":
            self.keys.append(int(arg))
            return None
        return None                              # Q, Mn.., Qn.., RG.., and the unknown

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
