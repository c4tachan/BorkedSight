"""The camera chosen on the Settings page: finding it by its driver, and starting that
driver through indiserver's control FIFO (drivers.py)."""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from borkedsight import drivers
from borkedsight.config import CAMERA_DRIVERS, DEFAULTS
from borkedsight.devices import Camera, DeviceError, driver_of
from borkedsight.drivers import DriverManager
from borkedsight.indi import IndiClient, Property
from borkedsight.web import WebServer

REPO = Path(__file__).resolve().parent.parent
REAL_PROCESS_AGE = drivers.process_age      # the tests below replace it


def add_device(client, device, exe, interface=2):
    """A device as INDI defines it: its DRIVER_INFO (2: a camera)."""
    client.properties[(device, "DRIVER_INFO")] = Property(
        device, "DRIVER_INFO", "text",
        elements={"DRIVER_NAME": device, "DRIVER_EXEC": exe, "DRIVER_INTERFACE": str(interface)})


def remove_device(client, device):
    for key in [k for k in client.properties if k[0] == device]:
        del client.properties[key]


class CameraByDriverTest(unittest.TestCase):
    def setUp(self):
        self.client = IndiClient()
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")
        add_device(self.client, "pylibcamera Main", "/opt/indi_pylibcamera/bin/indi_pylibcamera")
        add_device(self.client, "EQMod Mount", "indi_eqmod_telescope", 5)

    def pick(self, **cfg):
        return Camera(self.client, cfg).identify()

    def test_driver_picks_its_camera_without_a_name(self):
        self.assertEqual(self.pick(driver="indi_svbony_ccd"), "SVBONY SV905C")
        # indi_pylibcamera gives its full path
        self.assertEqual(self.pick(driver="indi_pylibcamera"), "pylibcamera Main")
        self.assertEqual(driver_of(self.client, "pylibcamera Main"), "indi_pylibcamera")

    def test_driver_without_a_camera(self):
        with self.assertRaisesRegex(DeviceError, "no camera from indi_libcamera_ccd"):
            self.pick(driver="indi_libcamera_ccd")

    def test_name_picks_one_of_the_drivers_cameras(self):
        add_device(self.client, "SVBONY SV305", "indi_svbony_ccd")
        with self.assertRaisesRegex(DeviceError, "several cameras"):
            self.pick(driver="indi_svbony_ccd")
        self.assertEqual(self.pick(driver="indi_svbony_ccd", device="305"), "SVBONY SV305")
        with self.assertRaisesRegex(DeviceError, "no camera matching"):
            self.pick(driver="indi_svbony_ccd", device="pylibcamera")    # another driver's

    def test_driver_that_isnt_an_indi_name_says_so(self):
        for bad in ("svbony", ["indi_svbony_ccd"]):
            with self.assertRaisesRegex(DeviceError, "isn't an INDI driver's name"):
                self.pick(driver=bad)

    def test_without_a_driver_names_pick_as_before(self):
        self.assertEqual(self.pick(device="SV905"), "SVBONY SV905C")
        with self.assertRaisesRegex(DeviceError, "several cameras"):
            self.pick()
        remove_device(self.client, "pylibcamera Main")
        with self.assertLogs("borkedsight.devices", "WARNING") as logs:
            self.assertEqual(self.pick(), "SVBONY SV905C")      # the only camera...
        self.assertIn("the only one", logs.output[0])          # ...maybe not the guide camera


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs (Linux)")
class DriverManagerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fifo = os.path.join(tmp.name, "fifo")
        os.mkfifo(self.fifo, 0o600)
        self.reader = None
        self.client = IndiClient()
        self.client.connected, self.client.connections = True, 1
        for name, value in (("SETTLE_S", 0.05), ("POLL_S", 0.01), ("RETRY_S", (0.2, 0.4)),
                            ("STARTUP_S", 0.3)):
            p = mock.patch.object(drivers, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(drivers.shutil, "which", lambda name: "/usr/bin/" + name)
        p.start()
        self.addCleanup(p.stop)
        self.since = {}                 # driver -> when its process started (none: not running)
        p = mock.patch.object(drivers, "process_age", lambda name, server=None: (
            time.monotonic() - self.since[name] if name in self.since else None))
        p.start()
        self.addCleanup(p.stop)
        self.own = {}                   # the INDI server's own DRIVERS (None: can't be told)
        p = mock.patch.object(drivers, "server_drivers", lambda fifo: self.own)
        p.start()
        self.addCleanup(p.stop)

    def started_file(self) -> Path:
        return Path(self.fifo).with_name("started")

    def listen(self):
        """Be indiserver: read the FIFO."""
        self.reader = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, self.reader)

    def written(self) -> str:
        try:
            return os.read(self.reader, 65536).decode()
        except BlockingIOError:
            return ""

    def run_manager(self, manager, steps):
        """Run the manager while `steps` (an async function) checks on it."""
        async def go():
            task = asyncio.create_task(manager.run())
            try:
                await steps()
            finally:
                task.cancel()
        asyncio.run(asyncio.wait_for(go(), 10))

    def test_starts_the_driver_once_and_finds_its_camera(self):
        self.listen()
        add_device(self.client, "pylibcamera Main", "/opt/indi_pylibcamera/bin/indi_pylibcamera")
        add_device(self.client, "EQMod Mount", "indi_eqmod_telescope", 5)
        m = DriverManager(self.client, "indi_libcamera_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.1)
            # The other Pi camera driver is stopped first, so the camera is free; the mount's
            # driver is left alone. Then "stop" before "start": a copy running without a
            # camera is replaced, never doubled.
            self.assertEqual(self.written(), "stop indi_pylibcamera\n"
                             "stop indi_libcamera_ccd\nstart indi_libcamera_ccd\n")
            self.assertEqual(m.status()["state"], "starting")
            self.assertEqual(m.status()["label"], "Raspberry Pi camera")
            remove_device(self.client, "pylibcamera Main")
            add_device(self.client, "libcamera Camera", "indi_libcamera_ccd")
            await asyncio.sleep(0.6)
            self.assertEqual(m.status()["state"], "running (libcamera Camera)")
            self.assertEqual(self.written(), "")       # once is enough
        self.run_manager(m, steps)

    def test_imaging_camera_in_the_servers_own_list_is_left_running(self):
        # DRIVERS lists the imaging camera that Ekos uses through this indiserver
        self.listen()
        add_device(self.client, "ZWO CCD ASI2600MC", "indi_asi_ccd")
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_svbony_ccd\nstart indi_svbony_ccd\n")
        self.run_manager(m, steps)
        self.assertEqual(Path(self.fifo).with_name("started").read_text(), "indi_svbony_ccd\n")

    def test_driver_started_for_the_camera_chosen_before_is_stopped(self):
        self.listen()
        self.started_file().write_text("indi_svbony_ccd\n")
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_svbony_ccd\n"
                             "stop indi_asi_ccd\nstart indi_asi_ccd\n")
        self.run_manager(m, steps)
        self.assertEqual(self.started_file().read_text(), "indi_asi_ccd\n")

    def test_pi_camera_driver_that_shows_up_late_is_stopped(self):
        # indi_pylibcamera can take longer than SETTLE_S to define its device
        self.listen()
        m = DriverManager(self.client, "indi_libcamera_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_libcamera_ccd\nstart indi_libcamera_ccd\n")
            add_device(self.client, "pylibcamera Main", "/opt/indi_pylibcamera/bin/indi_pylibcamera")
            await asyncio.sleep(0.1)
            self.assertEqual(self.written(), "stop indi_pylibcamera\n")
            await asyncio.sleep(0.1)
            self.assertNotIn("indi_pylibcamera", self.written())    # once
        self.run_manager(m, steps)

    def test_driver_still_starting_up_is_not_restarted(self):
        # From the INDI server's own list, slow to define its device (indi_pylibcamera)
        self.listen()
        self.own = {"indi_gpsd": "indi_gpsd", "indi_pylibcamera": "indi_pylibcamera"}
        self.since["indi_pylibcamera"] = time.monotonic() - drivers.STARTUP_S + 0.2
        m = DriverManager(self.client, "indi_pylibcamera", self.fifo)

        async def steps():
            await asyncio.sleep(0.1)
            self.assertEqual(self.written(), "")
            self.assertEqual(m.status()["state"], "starting")
            await asyncio.sleep(0.3)        # still no device after its first minute: restarted,
            self.assertEqual(self.written(), "stop indi_pylibcamera\n")    # once it lets go
            del self.since["indi_pylibcamera"]
            await asyncio.sleep(0.1)
            self.assertEqual(self.written(), "stop indi_pylibcamera\nstart indi_pylibcamera\n")
        self.run_manager(m, steps)
        # ...but it's the INDI server's, so a later camera choice doesn't stop it
        self.assertFalse(self.started_file().exists())

    def test_driver_is_noted_as_borkedsights_only_when_the_servers_list_is_known(self):
        self.listen()
        self.own = None                 # /proc hides indiserver
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)
        self.run_manager(m, lambda: asyncio.sleep(0.1))
        self.assertIn("start indi_asi_ccd", self.written())
        self.assertFalse(self.started_file().exists())

    def test_driver_started_earlier_without_a_camera_is_stopped(self):
        # It found no camera, so it shows no device, but it still runs
        self.listen()
        self.started_file().write_text("indi_asi_ccd\n")
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_asi_ccd\n")
        self.run_manager(m, steps)
        self.assertEqual(self.started_file().read_text(), "")

    def test_noted_driver_now_in_the_servers_list_is_left_running(self):
        self.listen()
        self.started_file().write_text("indi_asi_ccd\n")
        self.own = {"indi_asi_ccd": "indi_asi_ccd"}
        add_device(self.client, "ZWO CCD ASI2600MC", "indi_asi_ccd")
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)
        self.run_manager(m, lambda: asyncio.sleep(0.15))
        self.assertEqual(self.written(), "")

    def test_none_chosen_stops_what_borkedsight_started(self):
        self.listen()
        Path(self.fifo).with_name("started").write_text("indi_asi_ccd\n")
        add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")    # the server's own
        m = DriverManager(self.client, None, self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_asi_ccd\n")
            self.assertEqual(m.status()["state"], "not started by BorkedSight")
        self.run_manager(m, steps)

    def test_none_chosen_keeps_its_state_when_the_fifo_fails(self):
        self.started_file().write_text("indi_asi_ccd\n")
        add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
        m = DriverManager(self.client, None, self.fifo)          # nobody reads the FIFO
        self.run_manager(m, lambda: asyncio.sleep(0.15))
        self.assertEqual(m.status()["state"], "not started by BorkedSight")

    def test_driver_listed_by_a_path_off_the_path_is_installed(self):
        self.listen()
        exe = Path(self.fifo).with_name("indi_pylibcamera")
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        self.own = {"indi_pylibcamera": str(exe)}
        self.started_file().write_text("indi_libcamera_ccd\n")
        add_device(self.client, "libcamera Camera", "indi_libcamera_ccd")
        m = DriverManager(self.client, "indi_pylibcamera", self.fifo)
        with mock.patch.object(drivers.shutil, "which", lambda name: None):
            async def steps():
                await asyncio.sleep(0.1)
                self.assertEqual(self.written(), f"stop indi_libcamera_ccd\nstop {exe}\nstart {exe}\n")
            self.run_manager(m, steps)

    def test_failed_stop_is_tried_again(self):
        Path(self.fifo).with_name("started").write_text("indi_asi_ccd\n")
        add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.1)        # indiserver not reading yet: the stop fails
            self.listen()
            await asyncio.sleep(0.1)
            self.assertIn("stop indi_asi_ccd\n", self.written())
        self.run_manager(m, steps)

    def test_running_driver_slow_to_show_after_a_reconnect_is_left_alone(self):
        # BorkedSight restarted: the driver has run for hours but is slow to answer
        self.listen()
        self.since["indi_asi_ccd"] = time.monotonic() - 3600
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.2)                    # settled, inside STARTUP_S of connecting
            self.assertEqual(self.written(), "")
            add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
            await asyncio.sleep(0.3)
            self.assertEqual(self.written(), "")
            self.assertEqual(m.status()["state"], "running (ZWO CCD ASI120MM)")
        self.run_manager(m, steps)

    def test_none_chosen_waits_for_the_fifo(self):
        fifo = self.fifo + ".later"
        self.started_file().write_text("indi_asi_ccd\n")
        add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
        m = DriverManager(self.client, None, fifo)

        async def steps():
            await asyncio.sleep(0.1)
            os.mkfifo(fifo, 0o600)                      # indiserver (re)started
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                await asyncio.sleep(0.1)
                self.assertEqual(os.read(reader, 1000), b"stop indi_asi_ccd\n")
            finally:
                os.close(reader)
        self.run_manager(m, steps)

    def test_status_while_the_drivers_settle(self):
        with mock.patch.object(drivers, "SETTLE_S", 5.0):
            m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)

            async def steps():
                await asyncio.sleep(0.05)
                self.assertIn("connected", m.status()["state"])
            self.run_manager(m, steps)

    def test_box_named_by_its_own_address_is_local(self):
        for host in ("127.0.1.1", drivers.socket.gethostname()):
            self.client.host = host
            self.assertEqual(DriverManager(self.client, "indi_svbony_ccd", self.fifo).fifo, self.fifo, host)
        self.client.host = "192.0.2.1"
        self.assertIsNone(DriverManager(self.client, "indi_svbony_ccd", self.fifo).fifo)

    def test_other_camera_kept_while_the_chosen_one_cant_start(self):
        self.listen()
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")
        m = DriverManager(self.client, "indi_qhy_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "")
        with mock.patch.object(drivers.shutil, "which", lambda name: None):
            self.run_manager(m, steps)

    def test_running_driver_is_left_alone(self):
        self.listen()
        add_device(self.client, "SVBONY SV905C", "indi_svbony_ccd")
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.5)
            self.assertEqual(self.written(), "")
            self.assertEqual(m.status()["state"], "running (SVBONY SV905C)")
        self.run_manager(m, steps)

    def test_driver_without_a_camera_is_restarted_now_and_then(self):
        self.listen()
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.1)
            self.assertEqual(self.written().count("start indi_asi_ccd"), 1)
            await asyncio.sleep(0.3)        # RETRY_S[0]: a camera plugged in since is found
            self.assertEqual(self.written().count("start indi_asi_ccd"), 1)
            self.assertIn("no camera found", m.status()["state"])
        self.run_manager(m, steps)

    def test_new_indi_server_gets_the_driver_again(self):
        self.listen()
        add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.2)
            self.assertEqual(self.written(), "")
            # indiserver restarted: its drivers are only the ones in DRIVERS
            remove_device(self.client, "ZWO CCD ASI120MM")
            self.client.connections += 1
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_asi_ccd\nstart indi_asi_ccd\n")
        self.run_manager(m, steps)

    def test_driver_not_installed(self):
        self.listen()
        m = DriverManager(self.client, "indi_qhy_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "")       # indiserver would retry it 10 times
            self.assertIn("not installed", m.status()["state"])
        with mock.patch.object(drivers.shutil, "which", lambda name: None):
            self.run_manager(m, steps)

    def test_without_the_fifo_it_only_says_so(self):
        for host, fifo in (("localhost", self.fifo + ".missing"),   # Ekos's indiserver
                           ("192.0.2.1", self.fifo)):               # another box's
            self.client.host = host
            m = DriverManager(self.client, "indi_svbony_ccd", fifo)

            async def steps():
                await asyncio.sleep(0.15)
                self.assertIn("can't start drivers", m.status()["state"])
            self.run_manager(m, steps)

    def test_other_box_without_the_program_here_says_it_cant_start(self):
        # The driver runs on the INDI server's box, so not being installed here means nothing
        self.client.host = "192.0.2.1"
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertIn("can't start drivers", m.status()["state"])
        with mock.patch.object(drivers.shutil, "which", lambda name: None):
            self.run_manager(m, steps)

    def test_odd_driver_name_from_a_hand_edited_config_is_never_written(self):
        self.listen()
        for name in ("indi_svbony_ccd\nstart indi_x", "indi_asi_ccd -n x", "rm", "../indi_x",
                     True, 5, ["indi_asi_ccd"], {"a": 1}):
            m = DriverManager(self.client, name, self.fifo)
            self.run_manager(m, lambda: asyncio.sleep(0.15))
            self.assertEqual(self.written(), "", name)
            self.assertIn("isn't an INDI driver's name", m.status()["state"])
            self.assertIsNone(m.status()["label"])

    def test_odd_driver_name_still_stops_an_earlier_choice(self):
        self.listen()
        self.started_file().write_text("indi_asi_ccd\n")
        add_device(self.client, "ZWO CCD ASI120MM", "indi_asi_ccd")
        m = DriverManager(self.client, "svbony", self.fifo)
        self.run_manager(m, lambda: asyncio.sleep(0.15))
        self.assertEqual(self.written(), "stop indi_asi_ccd\n")
        self.assertEqual(m.status()["driver"], "svbony")
        self.assertIn("isn't an INDI driver's name", m.status()["state"])

    def test_indiserver_not_reading(self):
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)    # nobody listens

        async def steps():
            await asyncio.sleep(0.15)
            self.assertIn("isn't running", m.status()["state"])
        self.run_manager(m, steps)

    def test_indiserver_command_line(self):
        self.assertEqual(drivers.indiserver_drivers(
            ["/usr/bin/indiserver", "-v", "-f", "/run/borkedsight-indi/fifo", "-p", "7624",
             "indi_eqmod_telescope", "/usr/bin/indi_gpsd", "-r", "5"]),
            {"indi_eqmod_telescope": "indi_eqmod_telescope", "indi_gpsd": "/usr/bin/indi_gpsd"})

    def test_restart_spells_the_driver_as_the_servers_list_does(self):
        # indiserver matches "stop" against the name as given: a bare name would leave the
        # first copy running and start a second
        self.listen()
        self.own = {"indi_svbony_ccd": "/usr/bin/indi_svbony_ccd"}
        self.since["indi_svbony_ccd"] = time.monotonic() - drivers.STARTUP_S - 1
        m = DriverManager(self.client, "indi_svbony_ccd", self.fifo)
        self.run_manager(m, lambda: asyncio.sleep(0.45))
        self.assertEqual(self.written(), "stop /usr/bin/indi_svbony_ccd\nstart /usr/bin/indi_svbony_ccd\n")
        self.assertFalse(self.started_file().exists())

    def test_pi_camera_driver_is_restarted_only_once_it_has_let_go(self):
        self.listen()
        self.since["indi_libcamera_ccd"] = time.monotonic() - 300     # running, no camera
        m = DriverManager(self.client, "indi_libcamera_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.45)
            self.assertEqual(self.written(), "stop indi_libcamera_ccd\n")
            self.assertIn("let go of the camera", m.status()["state"])
            del self.since["indi_libcamera_ccd"]                       # gone
            await asyncio.sleep(0.1)
            self.assertEqual(self.written(), "stop indi_libcamera_ccd\nstart indi_libcamera_ccd\n")
        self.run_manager(m, steps)

    def test_slow_driver_gets_longer_after_each_restart(self):
        self.listen()
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)

        async def steps():                              # STARTUP_S is 0.3 s here
            await asyncio.sleep(0.1)                    # not running: started
            self.assertEqual(self.written().count("start"), 1)
            self.since["indi_asi_ccd"] = time.monotonic()
            await asyncio.sleep(0.45)                   # 0.3 s old, no device: restarted
            self.assertEqual(self.written().count("start"), 1)
            self.since["indi_asi_ccd"] = time.monotonic()
            await asyncio.sleep(0.45)                   # now given 0.6 s
            self.assertEqual(self.written(), "")
            self.assertIn("no camera found yet", m.status()["state"])     # not "starting"
            await asyncio.sleep(0.3)
            self.assertEqual(self.written().count("start"), 1)
        self.run_manager(m, steps)

    def test_new_pi_camera_driver_waits_for_the_old_one_to_let_go(self):
        self.listen()
        self.since["indi_pylibcamera"] = time.monotonic() - 300      # ignores SIGTERM a while
        add_device(self.client, "pylibcamera Main", "/opt/indi_pylibcamera/bin/indi_pylibcamera")
        m = DriverManager(self.client, "indi_libcamera_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.15)
            self.assertEqual(self.written(), "stop indi_pylibcamera\n")
            self.assertIn("let go of the camera", m.status()["state"])
            del self.since["indi_pylibcamera"]                         # gone
            remove_device(self.client, "pylibcamera Main")
            await asyncio.sleep(0.1)
            self.assertEqual(self.written(), "stop indi_libcamera_ccd\nstart indi_libcamera_ccd\n")
        self.run_manager(m, steps)

    def test_process_age_counts_only_the_servers_children(self):
        if not os.path.exists("/proc/self/status"):
            self.skipTest("needs /proc (Linux)")
        with open("/proc/self/cmdline", "rb") as f:
            me = os.path.basename(f.read().split(b"\0")[0].decode())
        self.assertIsNotNone(REAL_PROCESS_AGE(me, str(os.getppid())))
        self.assertIsNone(REAL_PROCESS_AGE(me, "999999999"))    # another server's copy

    def test_usb_camera_does_not_wait_for_a_pi_camera_driver(self):
        self.listen()
        self.started_file().write_text("indi_pylibcamera\n")
        self.since["indi_pylibcamera"] = time.monotonic() - 300      # slow to go
        add_device(self.client, "pylibcamera Main", "/opt/indi_pylibcamera/bin/indi_pylibcamera")
        m = DriverManager(self.client, "indi_asi_ccd", self.fifo)

        async def steps():
            await asyncio.sleep(0.1)
            self.assertEqual(self.written(), "stop indi_pylibcamera\nstop indi_asi_ccd\nstart indi_asi_ccd\n")
        self.run_manager(m, steps)

    def test_process_age_finds_this_process(self):
        if not os.path.exists("/proc/self/cmdline"):
            self.skipTest("needs /proc (Linux)")
        with open("/proc/self/cmdline", "rb") as f:
            me = os.path.basename(f.read().split(b"\0")[0].decode())
        age = REAL_PROCESS_AGE(me)
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, -1.0)
        self.assertIsNone(REAL_PROCESS_AGE("indi_no_such_driver"))

    def test_no_driver_chosen_does_nothing(self):
        self.listen()
        m = DriverManager(self.client, None, self.fifo)
        self.run_manager(m, lambda: asyncio.sleep(0.15))
        self.assertEqual(self.written(), "")
        self.assertEqual(m.status(), {"driver": None, "label": None, "state": "not started by BorkedSight"})


class WiringTest(unittest.TestCase):
    def test_waiting_for_a_connection_to_a_server_without_drivers(self):
        """It sends no properties, so only the connection itself can wake the waiter."""
        async def go():
            async def silent(reader, writer):
                await reader.read()
            server = await asyncio.start_server(silent, "127.0.0.1", 0)
            client = IndiClient("127.0.0.1", server.sockets[0].getsockname()[1])
            waiter = asyncio.create_task(client.wait_for(lambda: client.connected, 5))
            await asyncio.sleep(0.05)        # waiting before the client even connects
            client.start()
            try:
                self.assertTrue(await waiter)
                self.assertEqual(client.connections, 1)
            finally:
                await client.stop()
                server.close()
        asyncio.run(go())

    def test_status_says_how_the_driver_is_doing(self):
        client = IndiClient()
        client.connected = True
        ctl = mock.Mock(status=lambda: {})
        ctl.mount.device, ctl.camera.device = "EQMod Mount", None
        web = WebServer(ctl, client, "127.0.0.1", 0, Path(tempfile.gettempdir()) / "none.jpg",
                        drivers=DriverManager(client, "indi_libcamera_ccd", None))
        status, _, body = asyncio.run(web._route("GET", "/api/status", b""))
        self.assertEqual(json.loads(body)["indi"]["camera_driver"],
                         {"driver": "indi_libcamera_ccd", "label": "Raspberry Pi camera",
                          "state": "waiting for the INDI server"})

    def test_indiserver_unit_makes_the_fifo_borkedsight_writes_to(self):
        unit = (REPO / "deploy/pi/indiserver.service").read_text(encoding="utf-8")
        fifo = DEFAULTS["indi"]["driver_fifo"]
        self.assertIn(f"-f {fifo} $DRIVERS", unit)
        self.assertIn(f"mkfifo -m 600 {fifo}", unit)
        self.assertIn(f"RuntimeDirectory={Path(fifo).parent.name}\n", unit)
        self.assertEqual(str(Path("/run") / Path(fifo).parent.name), str(Path(fifo).parent))

    def test_default_driver_lists_leave_the_camera_to_borkedsight(self):
        for path in ("deploy/pi/borkedsight-indi.default", "deploy/linux/setup-linux.sh"):
            text = (REPO / path).read_text(encoding="utf-8")
            line = next(ln for ln in text.splitlines() if ln.startswith("DRIVERS="))
            self.assertFalse(set(line.split("=", 1)[1].strip('"').split()) & set(CAMERA_DRIVERS), path)
        for path in ("deploy/pi/config.example.json", "deploy/linux/config.example.json"):
            camera = json.loads((REPO / path).read_text(encoding="utf-8"))["camera"]
            self.assertIn(camera["driver"], CAMERA_DRIVERS, path)


if __name__ == "__main__":
    unittest.main()
