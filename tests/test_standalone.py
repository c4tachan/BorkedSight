import asyncio
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from borkedsight.config import load_config
from borkedsight.standalone import Standalone, lx200_local_to_utc


class FakeMount:
    device = "Fake Mount"

    def __init__(self, connected=True, time_delay=0.0):
        self.connected = connected
        self.time_delay = time_delay
        self.calls = []
        self.prepared = 0

    def is_connected(self):
        return self.connected

    def reachable(self):
        return True

    async def prepare(self, gps, unpark):
        self.prepared += 1
        self.calls.append(("prepare", gps, unpark))

    async def set_site(self, lat, lon):
        self.calls.append(("site", lat, lon))
        return True

    async def set_time(self, utc, offset_h):
        self.calls.append(("time", utc, offset_h))
        await asyncio.sleep(self.time_delay)     # an Autostar "Updating Planetary Data"
        return True


class StandaloneTests(unittest.TestCase):
    def test_local_to_utc(self):
        utc, off = lx200_local_to_utc("12/31/26", 23.5 * 3600, 5.0)    # 11:30 pm CDT
        self.assertEqual(utc, datetime(2027, 1, 1, 4, 30, tzinfo=timezone.utc))
        self.assertEqual(off, -5.0)

    def test_mount_connected_and_unparked_by_default(self):
        # Ekos doesn't always connect the mount, so BorkedSight does unless told not to.
        cfg = load_config(None)["standalone"]
        m = FakeMount()
        s = Standalone(m, None, cfg)
        self.assertTrue(s.manages_mount)
        asyncio.run(s.setup_mount())
        self.assertEqual(m.calls, [("prepare", None, True)])   # no site/time unless configured
        self.assertFalse(Standalone(m, None, {**cfg, "connect_mount": False}).manages_mount)

    def test_app_values_are_opt_in(self):
        m = FakeMount()
        s = Standalone(m, None, {"app_site_time": False})
        asyncio.run(s.app_site(45, -93))
        asyncio.run(s.app_time(datetime.now(timezone.utc), -5))
        self.assertEqual(m.calls, [])

    def test_values_sent_before_the_mount_is_up_are_replayed(self):
        m = FakeMount(connected=False)
        s = Standalone(m, None, {"app_site_time": True, "gps_device": "GPSD", "unpark": True})
        sent = datetime.now(timezone.utc).replace(microsecond=0)
        asyncio.run(s.app_site(45, -93))
        asyncio.run(s.app_time(sent, -5))
        self.assertEqual(m.calls, [])
        s.time = (sent, -5, time.monotonic() - 30)   # received 30 s ago
        m.connected = True
        asyncio.run(s.setup_mount())
        self.assertEqual(m.calls[0], ("prepare", "GPSD", True))
        self.assertEqual(m.calls[1], ("site", 45, -93))
        kind, utc, off = m.calls[2]
        self.assertAlmostEqual((utc - sent).total_seconds(), 30, delta=1)   # brought up to date
        self.assertTrue(s.ready)

    def test_box_site_and_clock_sent_then_app_values_override(self):
        m = FakeMount()
        s = Standalone(m, None, {"app_site_time": True, "system_time": True,
                                 "site": {"lat": 40.0, "lon": -105.0}})
        s.site = (45, -93)
        with mock.patch("borkedsight.standalone.system_clock_synced", return_value=True):
            asyncio.run(s.setup_mount())
        self.assertEqual(m.calls[1], ("site", 40.0, -105.0))
        kind, utc, off = m.calls[2]
        self.assertEqual(kind, "time")
        self.assertAlmostEqual(utc.timestamp(), time.time(), delta=2)
        self.assertEqual(off, datetime.now().astimezone().utcoffset().total_seconds() / 3600)
        self.assertEqual(m.calls[3], ("site", 45, -93))      # the app's site wins

    def test_unsynchronised_clock_not_sent(self):
        m = FakeMount()
        s = Standalone(m, None, {"system_time": True})
        with mock.patch("borkedsight.standalone.system_clock_synced", return_value=False):
            asyncio.run(s.setup_mount())
        self.assertEqual([c[0] for c in m.calls], ["prepare"])

    def test_app_values_sent_once_in_the_background(self):
        async def go():
            m = FakeMount(time_delay=0.5)
            s = Standalone(m, None, {"app_site_time": True})
            now = datetime.now(timezone.utc).replace(microsecond=0)
            with mock.patch("borkedsight.standalone.APP_SETTLE_S", 0.05):
                t0 = time.monotonic()
                await s.app_site(45, -93)
                await s.app_time(now, -5)             # :SL
                await s.app_time(now, -5)             # :SC: the same time, completed again
                self.assertLess(time.monotonic() - t0, 0.1)   # the app isn't kept waiting
                await s._push_task
            self.assertEqual([c[0] for c in m.calls], ["site", "time"])
        asyncio.run(go())

    def test_reconnected_handset_is_set_up_again(self):
        async def go():
            m = FakeMount()
            m.connections = 1
            s = Standalone(m, None, {})
            with mock.patch("borkedsight.standalone.RETRY_S", 0.01):
                task = asyncio.create_task(s.run())
                await asyncio.sleep(0.05)
                self.assertEqual(m.prepared, 1)
                m.connections = 2                     # power-cycled, reconnected by itself
                await asyncio.sleep(0.05)
                task.cancel()
            self.assertEqual(m.prepared, 2)
        asyncio.run(go())

    def test_mount_disconnected_on_purpose_is_left_alone_until_connected_again(self):
        async def go():
            m = FakeMount()
            m.by_client = False
            m.disconnected_by_client = lambda: m.by_client
            s = Standalone(m, None, {"connect_mount": True, "unpark": True})
            with mock.patch("borkedsight.standalone.RETRY_S", 0.01):
                task = asyncio.create_task(s.run())
                await asyncio.sleep(0.05)
                self.assertEqual(m.prepared, 1)
                m.connected, m.by_client = False, True    # Disconnect in Ekos
                await asyncio.sleep(0.05)
                self.assertEqual(m.prepared, 1)            # not reconnected, not unparked
                self.assertFalse(s.ready)
                m.connected = True                         # connected again in Ekos
                await asyncio.sleep(0.05)
                self.assertEqual(m.prepared, 2)            # set up (and unparked) again
                m.connected, m.by_client = False, False    # the driver restarted
                await asyncio.sleep(0.05)
                task.cancel()
            self.assertGreater(m.prepared, 2)              # that one is reconnected
        asyncio.run(go())

    def test_clock_set_only_when_far_off(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d, "epoch")
            cmd = [sys.executable, "-c", f"import sys; open({str(out)!r}, 'w').write(sys.argv[1])"]
            s = Standalone(FakeMount(connected=False), None, {"app_site_time": True, "set_clock_command": cmd})
            asyncio.run(s.app_time(datetime.now(timezone.utc) + timedelta(seconds=20), -5))
            self.assertFalse(out.exists())                     # 20 s off: leave the clock alone
            far = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
            asyncio.run(s.app_time(far, -5))
            self.assertEqual(out.read_text(), str(int(far.timestamp())))


if __name__ == "__main__":
    unittest.main()
