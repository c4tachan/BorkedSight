import asyncio
import base64
import unittest
from datetime import datetime, timezone

from borkedsight.coords import parse_sexagesimal
from borkedsight.indi import IndiClient, IndiStreamParser
from borkedsight.lx200 import Lx200Session

STREAM = (
    b'<defNumberVector device="EQMod Mount" name="EQUATORIAL_EOD_COORD" state="Ok" perm="rw">'
    b'<defNumber name="RA" format="%010.6m">5.5</defNumber><defNumber name="DEC">-5.25</defNumber>'
    b'</defNumberVector>\n'
    b'<defSwitchVector device="EQMod Mount" name="ON_COORD_SET" rule="OneOfMany" state="Ok">'
    b'<defSwitch name="SLEW">Off</defSwitch><defSwitch name="TRACK">On</defSwitch>'
    b'<defSwitch name="SYNC">Off</defSwitch></defSwitchVector>\n'
    b'<message device="EQMod Mount" message="hello &amp; welcome"/>\n'
    b'<setNumberVector device="EQMod Mount" name="EQUATORIAL_EOD_COORD" state="Busy">'
    b'<oneNumber name="RA">6:30:00</oneNumber><oneNumber name="DEC">10</oneNumber></setNumberVector>\n'
    b'<defBLOBVector device="SV905C" name="CCD1"><defBLOB name="CCD1"/></defBLOBVector>\n'
    b'<setBLOBVector device="SV905C" name="CCD1" state="Ok"><oneBLOB name="CCD1" size="5" format=".fits">'
    + base64.encodebytes(b"SIMPLE") +
    b'</oneBLOB></setBLOBVector>\n'
)


class IndiParserTests(unittest.TestCase):
    def feed_in_chunks(self, size):
        client = IndiClient()
        parser = IndiStreamParser(client._handle)
        for i in range(0, len(STREAM), size):
            parser.feed(STREAM[i:i + size])
        return client

    def test_parses_any_chunking(self):
        for size in (1, 7, 64, len(STREAM)):
            c = self.feed_in_chunks(size)
            p = c.get("EQMod Mount", "EQUATORIAL_EOD_COORD")
            self.assertEqual(p.state, "Busy")
            self.assertAlmostEqual(p["RA"], 6.5)
            self.assertEqual(p["DEC"], 10.0)
            self.assertEqual(p.generation, 1)
            sw = c.get("EQMod Mount", "ON_COORD_SET")
            self.assertEqual(sw.on_switches(), ["TRACK"])
            self.assertEqual(sw.element_order, ["SLEW", "TRACK", "SYNC"])
            self.assertEqual(c.get("SV905C", "CCD1")["CCD1"].data, b"SIMPLE")
            self.assertIn("EQMod Mount: hello & welcome", c.messages)


class FakeMount:
    device = "Fake"

    def __init__(self):
        self.moves = []

    def site(self):
        return (45.0, -93.0)

    def pier_side(self):
        return "west"

    def is_slewing(self):
        return False

    async def move(self, d, start):
        self.moves.append((d, start))

    async def set_slew_rate(self, f):
        self.moves.append(("rate", f))

    altaz = unset = False

    def is_altaz(self):
        return self.altaz

    def position_unset(self):
        return self.unset


class FakeController:
    def __init__(self):
        self.mount = FakeMount()
        self.gotos = []
        self.syncs = []
        self.immediate_syncs = []
        self.moving = False

    def reported_position(self):
        return (5 + 35 / 60 + 17 / 3600, -(5 + 23 / 60 + 28 / 3600))

    def goto(self, ra, dec, label=""):
        self.gotos.append((ra, dec))
        return None if dec > -80 else "Object below horizon limit"

    def sync_to(self, ra, dec, announce=True):
        self.immediate_syncs.append((ra, dec))

    async def app_sync(self, ra, dec):
        self.syncs.append((ra, dec))

    async def manual_move(self, d, start):
        await self.mount.move(d, start)

    async def abort(self):
        self.gotos.append("abort")


class Lx200Tests(unittest.TestCase):
    def test_position_queries(self):
        s = Lx200Session(FakeController())
        self.assertEqual(s.feed(b"#:GR#"), b"05:35:17#")
        self.assertEqual(s.feed(b":GD#"), b"-05*23'28#")
        self.assertEqual(s.feed(b":U#:GR#:GD#"), b"05:35.3#-05*23#")
        self.assertEqual(s.feed(b"\x06"), b"P")
        self.assertEqual(s.feed(b":GW#"), b"GT1#")

    def test_altaz_mount_type_and_unaligned_status(self):
        ctl = FakeController()
        ctl.mount.altaz = True
        s = Lx200Session(ctl)
        self.assertEqual(s.feed(b"\x06:GW#"), b"AAT1#")
        ctl.mount.unset = True
        self.assertEqual(s.feed(b":GW#"), b"AN0#")

    def test_mount_type_from_indi_or_config(self):
        from borkedsight.devices import Mount

        class Prop:
            elements = {"Polar": False, "AltAz": True, "Land": False}

        class Client:
            def __init__(self, prop):
                self.prop = prop

            def get(self, device, name):
                return self.prop if name == "Alignment" else None
        for prop, kind, want in ((Prop, "auto", True), (None, "auto", False),
                                 (Prop, "equatorial", False), (None, "altaz", True)):
            m = Mount(Client(prop), {"type": kind})
            m.device = "Fake"
            self.assertEqual(m.is_altaz(), want)

    def test_goto_split_across_packets(self):
        ctl = FakeController()
        s = Lx200Session(ctl)
        out = s.feed(b":Sr 10:08:22#:Sd +11*58")
        out += s.feed(b":02#:MS#")
        self.assertEqual(out, b"110")
        ra, dec = ctl.gotos[0]
        self.assertAlmostEqual(ra, parse_sexagesimal("10:08:22"))
        self.assertAlmostEqual(dec, parse_sexagesimal("11:58:02"))

    def test_meade_degree_sign(self):
        ctl = FakeController()
        s = Lx200Session(ctl)
        self.assertEqual(s.feed(b":Sr10:08:22#:Sd+11\xdf58:02#:MS#"), b"110")
        self.assertAlmostEqual(ctl.gotos[0][1], parse_sexagesimal("11:58:02"))

    def test_goto_refused(self):
        ctl = FakeController()
        s = Lx200Session(ctl)
        self.assertEqual(s.feed(b":Sr 01:00:00#:Sd -85*00:00#:MS#"), b"111Object below horizon limit#")

    def test_sync_and_moves(self):
        ctl = FakeController()
        s = Lx200Session(ctl)
        self.assertEqual(s.feed(b":Sr 01:00:00#:Sd +10*00:00#:CM#"), b"11Coordinates     matched.        #")
        self.assertEqual(ctl.immediate_syncs, [(1.0, 10.0)])   # before any :GR# that follows
        asyncio.run(self._drain(s))       # replied before the sync (and its solve) ran
        self.assertEqual(ctl.syncs, [(1.0, 10.0)])
        s.feed(b":RS#:Mn#:Qn#")
        asyncio.run(self._drain(s))
        self.assertEqual(ctl.mount.moves, [("rate", 1.0), ("n", True), ("n", False)])

    def test_slewing_query(self):
        ctl = FakeController()
        s = Lx200Session(ctl)
        self.assertEqual(s.feed(b":D#"), b"#")
        ctl.moving = True
        self.assertEqual(s.feed(b":D#"), b"#")

    @staticmethod
    async def _drain(s):
        while s.actions:
            await s.actions.pop(0)

    # What SkySafari sends on connecting (US Central daylight time, Minneapolis).
    SITE_TIME = b":SG+05.0#:St+44*58#:Sg093*16#:SL21:15:30#:SC11/12/26#"

    def test_site_and_time_reach_standalone(self):
        got = []

        class FakeStandalone:
            async def app_site(self, lat, lon_east):
                got.append(("site", round(lat, 4), round(lon_east, 4)))

            async def app_time(self, utc, offset_h):
                got.append(("time", utc, offset_h))

        s = Lx200Session(FakeController(), standalone=FakeStandalone())
        self.assertEqual(s.feed(self.SITE_TIME), b"1111" + b"1Updating Planetary Data#" + b" " * 30 + b"#")
        asyncio.run(self._drain(s))
        self.assertEqual(got, [("site", 44.9667, -93.2667),
                               ("time", datetime(2026, 11, 13, 2, 15, 30, tzinfo=timezone.utc), -5.0)])

    def test_site_and_time_ignored_without_standalone(self):
        s = Lx200Session(FakeController())
        self.assertTrue(s.feed(self.SITE_TIME).startswith(b"1111"))
        self.assertEqual(s.actions, [])

    def test_bad_site_and_time_rejected(self):
        s = Lx200Session(FakeController())
        self.assertEqual(s.feed(b":St+95*00#:SL25:00:00#:SG+20#:SCxx/yy/zz#"), b"0000")

    def test_eastern_longitude_and_half_hour_offset(self):
        s = Lx200Session(FakeController())
        s.feed(b":Sg-077*35#:SG-05:30#")       # Delhi: 77.58 E, UTC+5:30
        self.assertAlmostEqual(s.app_lon_east, 77 + 35 / 60)
        self.assertAlmostEqual(s.app_utc_offset, -5.5)

    def test_j2000_epoch_converts(self):
        ctl = FakeController()
        s = Lx200Session(ctl, epoch="j2000")
        s.feed(b":Sr 05:35:17#:Sd -05*23'28#:MS#")
        ra, dec = ctl.gotos[0]
        # JNow in 2026 differs from J2000 by roughly 0.3 deg in RA*15 for Orion
        self.assertGreater(abs(ra - parse_sexagesimal("05:35:17")) * 15, 0.2)


if __name__ == "__main__":
    unittest.main()
