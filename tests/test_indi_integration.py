"""IndiClient + Mount/Camera against a fake indiserver over a real TCP socket."""

import asyncio
import base64
import unittest
from datetime import datetime, timezone

from borkedsight.devices import Camera, Mount
from borkedsight.indi import IndiClient, IndiStreamParser

MOUNT, CAM, GPS = "EQMod Mount", "SVBONY SV905C", "GPSD"
FITS = ("SIMPLE  =                    T".ljust(80) + "END".ljust(80)).ljust(2880).encode()


def sw(dev, name, items, rule="OneOfMany"):
    body = "".join(f'<defSwitch name="{k}">{"On" if v else "Off"}</defSwitch>' for k, v in items.items())
    return f'<defSwitchVector device="{dev}" name="{name}" rule="{rule}" state="Ok" perm="rw">{body}</defSwitchVector>\n'


def num(dev, name, items, tag="def", state="Ok"):
    child = "defNumber" if tag == "def" else "oneNumber"
    body = "".join(f'<{child} name="{k}">{v}</{child}>' for k, v in items.items())
    return f'<{tag}NumberVector device="{dev}" name="{name}" state="{state}" perm="rw">{body}</{tag}NumberVector>\n'


def txt(dev, name, items, tag="def"):
    child = "defText" if tag == "def" else "oneText"
    body = "".join(f'<{child} name="{k}">{v}</{child}>' for k, v in items.items())
    return f'<{tag}TextVector device="{dev}" name="{name}" state="Ok" perm="rw">{body}</{tag}TextVector>\n'


def driver_info(dev, interface):
    return (f'<defTextVector device="{dev}" name="DRIVER_INFO" state="Idle" perm="ro">'
            f'<defText name="DRIVER_NAME">{dev}</defText><defText name="DRIVER_INTERFACE">{interface}</defText>'
            f'</defTextVector>\n')


class FakeIndiServer:
    def __init__(self, stuck_exposures=0, camera_connected=True):
        self.pos = {"RA": 3.0, "DEC": 20.0}
        self.mount_state = "Ok"
        self.coord_mode = "TRACK"
        self.stuck = stuck_exposures
        self.exposures = 0
        self.blob_enabled = False
        self.connected_cam = camera_connected
        self.crash_next = False
        self.aborts = 0
        self.abort_clears_busy = True    # False: like drivers that keep reporting Busy
        self.parked = True
        # >0: like EQMod on connecting, define TELESCOPE_PARK this long after the rest holding a
        # stale "unparked", then send the real state; None: the driver can't park.
        self.park_delay = 0.0
        self.gps_connected = False
        self.camera_connect_fails = False
        self.received = {}               # (device, property) -> last values a client sent
        self.writer = None

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    def send(self, xml):
        self.writer.write(xml.encode())

    async def _client(self, reader, writer):
        self.writer = writer
        ticker = asyncio.create_task(self._ticker())
        parser = IndiStreamParser(lambda e: asyncio.get_running_loop().create_task(self._on(e)))
        try:
            while data := await reader.read(4096):
                parser.feed(data)
        finally:
            ticker.cancel()

    def _define_camera(self):
        self.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 1}))
        self.send(sw(CAM, "CCD_ABORT_EXPOSURE", {"ABORT": False}, "AtMostOne"))
        self.send(sw(CAM, "UPLOAD_MODE", {"UPLOAD_CLIENT": False, "UPLOAD_LOCAL": True, "UPLOAD_BOTH": False}))
        self.send(num(CAM, "CCD_BINNING", {"HOR_BIN": 1, "VER_BIN": 1}))
        self.send(f'<defBLOBVector device="{CAM}" name="CCD1" state="Idle" perm="ro"><defBLOB name="CCD1"/></defBLOBVector>\n')

    async def _ticker(self):
        # Real mounts stream position updates constantly. An "Ok" one can land between our
        # goto request and the driver starting the slew, which is what fools a naive waiter.
        while True:
            await asyncio.sleep(0.02)
            self.send(num(MOUNT, "EQUATORIAL_EOD_COORD", self.pos, "set", self.mount_state))

    async def _on(self, e):
        a = e.attrib
        if e.tag == "getProperties":
            self.send(driver_info(MOUNT, 5))     # telescope | guider
            self.send(sw(MOUNT, "CONNECTION", {"CONNECT": True, "DISCONNECT": False}))
            self.send(num(MOUNT, "EQUATORIAL_EOD_COORD", self.pos))
            self.send(sw(MOUNT, "ON_COORD_SET", {"SLEW": False, "TRACK": True, "SYNC": False}))
            self.send(sw(MOUNT, "TELESCOPE_ABORT_MOTION", {"ABORT": False}, "AtMostOne"))
            self.send(sw(MOUNT, "TELESCOPE_PIER_SIDE", {"PIER_WEST": True, "PIER_EAST": False}))
            if self.park_delay == 0:
                self.send(sw(MOUNT, "TELESCOPE_PARK", {"PARK": self.parked, "UNPARK": not self.parked}))
            elif self.park_delay is not None:
                async def define_park_later():
                    await asyncio.sleep(self.park_delay)
                    self.send(sw(MOUNT, "TELESCOPE_PARK", {"PARK": False, "UNPARK": True}))   # placeholder
                    await asyncio.sleep(0.1)
                    self.send(f'<setSwitchVector device="{MOUNT}" name="TELESCOPE_PARK" state="Ok">'
                              f'<oneSwitch name="PARK">{"On" if self.parked else "Off"}</oneSwitch>'
                              f'<oneSwitch name="UNPARK">{"Off" if self.parked else "On"}</oneSwitch>'
                              '</setSwitchVector>\n')
                asyncio.get_running_loop().create_task(define_park_later())
            self.send(txt(MOUNT, "ACTIVE_DEVICES", {"ACTIVE_GPS": "GPS Simulator", "ACTIVE_DOME": "Dome Simulator"}))
            self.send(num(MOUNT, "GEOGRAPHIC_COORD", {"LAT": 0, "LONG": 0, "ELEV": 250}))
            self.send(txt(MOUNT, "TIME_UTC", {"UTC": "", "OFFSET": "0"}))
            self.send(sw(GPS, "CONNECTION", {"CONNECT": False, "DISCONNECT": True}))
            self.send(driver_info(CAM, 6))       # ccd | guider
            self.send(sw(CAM, "CONNECTION", {"CONNECT": self.connected_cam, "DISCONNECT": not self.connected_cam}))
            if self.connected_cam:
                self._define_camera()
        elif e.tag == "enableBLOB":
            self.blob_enabled = (e.text or "").strip() in ("Also", "Only")
        elif e.tag == "newSwitchVector":
            on = {c.attrib["name"]: (c.text or "").strip() == "On" for c in e}
            if a["name"] == "ON_COORD_SET":
                self.coord_mode = next(k for k, v in on.items() if v)
            if a["name"] == "CONNECTION" and a["device"] == CAM and on.get("CONNECT") and self.camera_connect_fails:
                # Like EQMod with the mount unplugged: Busy, then Alert and still disconnected.
                self.send(f'<setSwitchVector device="{CAM}" name="CONNECTION" state="Busy">'
                          '<oneSwitch name="CONNECT">On</oneSwitch><oneSwitch name="DISCONNECT">Off</oneSwitch>'
                          '</setSwitchVector>\n')
                await asyncio.sleep(0.05)
                self.send(f'<setSwitchVector device="{CAM}" name="CONNECTION" state="Alert">'
                          '<oneSwitch name="CONNECT">Off</oneSwitch><oneSwitch name="DISCONNECT">On</oneSwitch>'
                          '</setSwitchVector>\n')
                return
            if a["name"] == "CCD_ABORT_EXPOSURE" and on.get("ABORT"):
                self.aborts += 1
                if self.abort_clears_busy:
                    self.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 0}, "set", "Idle"))
            self.send(f'<setSwitchVector device="{a["device"]}" name="{a["name"]}" state="Ok">'
                      + "".join(f'<oneSwitch name="{k}">{"On" if v else "Off"}</oneSwitch>' for k, v in on.items())
                      + "</setSwitchVector>\n")
            if a["name"] == "TELESCOPE_PARK":
                self.parked = on.get("PARK", False)
            if a["name"] == "CONNECTION" and a["device"] == GPS:
                self.gps_connected = on.get("CONNECT", False)
            if a["name"] == "CONNECTION" and a["device"] == CAM:
                # Like real drivers: functional properties exist only while connected.
                now = on.get("CONNECT", False)
                if now and not self.connected_cam:
                    self._define_camera()
                elif not now and self.connected_cam:
                    for name in ("CCD_EXPOSURE", "CCD_ABORT_EXPOSURE", "UPLOAD_MODE", "CCD_BINNING", "CCD1"):
                        self.send(f'<delProperty device="{CAM}" name="{name}"/>\n')
                self.connected_cam = now
        elif e.tag == "newNumberVector" and a["name"] == "EQUATORIAL_EOD_COORD":
            target = {c.attrib["name"]: float(c.text) for c in e}
            if self.coord_mode != "SYNC":
                # Driver "thinks" for a moment before the slew starts (stale Ok updates continue).
                await asyncio.sleep(0.1)
                self.mount_state = "Busy"
                for _ in range(10):
                    self.send(num(MOUNT, "EQUATORIAL_EOD_COORD", self.pos, "set", "Busy"))
                    await asyncio.sleep(0.03)
            self.pos = target
            self.mount_state = "Ok"
            self.send(num(MOUNT, "EQUATORIAL_EOD_COORD", self.pos, "set", "Ok"))
        elif e.tag == "newNumberVector" and a["name"] == "CCD_EXPOSURE":
            self.exposures += 1
            self.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 1}, "set", "Busy"))
            if self.crash_next:
                # Driver process dies mid-exposure; indiserver deletes everything and restarts
                # it, and the fresh driver comes back disconnected.
                self.crash_next = False
                await asyncio.sleep(0.05)
                self.send(f'<delProperty device="{CAM}"/>\n')
                await asyncio.sleep(0.2)
                self.connected_cam = False
                self.send(driver_info(CAM, 6))
                self.send(sw(CAM, "CONNECTION", {"CONNECT": False, "DISCONNECT": True}))
                return
            if self.stuck > 0:
                self.stuck -= 1
                return  # never completes, like a hung SDK
            await asyncio.sleep(0.05)
            if self.blob_enabled:
                self.send(f'<setBLOBVector device="{CAM}" name="CCD1" state="Ok"><oneBLOB name="CCD1" '
                          f'size="{len(FITS)}" format=".fits">{base64.b64encode(FITS).decode()}</oneBLOB></setBLOBVector>\n')
            self.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 0}, "set", "Ok"))
        elif e.tag in ("newNumberVector", "newTextVector"):
            values = {c.attrib["name"]: (c.text or "").strip() for c in e}
            self.received[(a["device"], a["name"])] = values
            if e.tag == "newTextVector":
                self.send(txt(a["device"], a["name"], values, "set"))
            else:
                self.send(num(a["device"], a["name"], values, "set"))


class IndiIntegrationTests(unittest.TestCase):
    def run_scenario(self, stuck, fn, camera_connected=True):
        async def go():
            server = FakeIndiServer(stuck, camera_connected)
            port = await server.start()
            client = IndiClient("127.0.0.1", port)
            client.start()
            try:
                await client.wait_for(lambda: client.get(CAM, "CONNECTION") is not None, 5)
                await fn(server, client)
            finally:
                await client.stop()
                server.server.close()
        asyncio.run(asyncio.wait_for(go(), 30))

    def test_goto_waits_for_real_completion(self):
        async def fn(server, client):
            mount = Mount(client, {"device": "EQMod"})
            await mount.goto(10.5, -12.25)
            self.assertEqual(server.pos, {"RA": 10.5, "DEC": -12.25})
            self.assertAlmostEqual(mount.position()[0], 10.5)
            self.assertEqual(mount.pier_side(), "west")
            await mount.sync(10.6, -12.0)
            self.assertEqual(server.coord_mode, "TRACK")  # restored after sync
        self.run_scenario(0, fn)

    def test_tiny_correction_goto_is_not_fooled_by_stale_ok(self):
        async def fn(server, client):
            mount = Mount(client, {"device": "EQMod"})
            await mount.goto(3.0005, 20.004)   # ~30" correction move, like a centering step
            self.assertEqual(server.pos, {"RA": 3.0005, "DEC": 20.004})
        self.run_scenario(0, fn)

    def test_exposure_returns_fits_and_fixes_upload_mode(self):
        async def fn(server, client):
            cam = Camera(client, {"device": "SV905"})
            data = await cam.expose(0.01)
            self.assertTrue(data.startswith(b"SIMPLE"))
            self.assertTrue(client.get(CAM, "UPLOAD_MODE").elements["UPLOAD_CLIENT"])
        self.run_scenario(0, fn)

    def test_recovers_from_stuck_exposures(self):
        async def fn(server, client):
            cam = Camera(client, {"device": "SV905", "timeout_margin_s": 0.3, "retries": 2,
                                  "busy_wait_s": 0.3})
            data = await cam.expose(0.01)
            self.assertTrue(data.startswith(b"SIMPLE"))
            self.assertEqual(server.exposures, 3)
            self.assertTrue(server.connected_cam)  # reconnected after second failure
            # The reconnect re-created the driver's properties, so settings were re-applied.
            self.assertTrue(client.get(CAM, "UPLOAD_MODE").elements["UPLOAD_CLIENT"])
        self.run_scenario(2, fn)

    def test_recovers_from_driver_crash_mid_exposure(self):
        async def fn(server, client):
            cam = Camera(client, {"device": "SV905", "timeout_margin_s": 30})
            await cam.resolve()
            server.crash_next = True
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            data = await cam.expose(0.01)
            self.assertTrue(data.startswith(b"SIMPLE"))
            self.assertEqual(server.exposures, 2)
            # Noticed the crash right away instead of sitting out the 30 s exposure timeout.
            self.assertLess(loop.time() - t0, 10)
        self.run_scenario(0, fn)

    def test_cancelled_exposure_is_aborted_and_does_not_block_the_next(self):
        async def fn(server, client):
            server.abort_clears_busy = False      # worst case: driver still says Busy
            cam = Camera(client, {"device": "SV905", "busy_wait_s": 5})
            await cam.resolve()
            task = asyncio.create_task(cam.expose(0.01))   # hangs (stuck exposure)
            await asyncio.sleep(0.3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(server.aborts, 1)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            data = await cam.expose(0.01)
            self.assertTrue(data.startswith(b"SIMPLE"))
            # Knew the busy exposure was its own: aborted it instead of waiting busy_wait_s.
            self.assertLess(loop.time() - t0, 3)
            self.assertEqual(server.aborts, 2)
        self.run_scenario(1, fn)

    def test_finished_exposure_is_not_aborted_later(self):
        async def fn(server, client):
            cam = Camera(client, {"device": "SV905"})
            await cam.expose(0.01)
            # Someone else (e.g. guiding) now starts exposing; our next frame waits, no abort.
            server.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 1}, "set", "Busy"))
            await asyncio.sleep(0.1)
            waiter = asyncio.create_task(cam.expose(0.01))
            await asyncio.sleep(0.3)
            self.assertFalse(waiter.done())
            self.assertEqual(server.aborts, 0)
            server.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 0}, "set", "Ok"))
            self.assertTrue((await waiter).startswith(b"SIMPLE"))
            self.assertEqual(server.aborts, 0)
        self.run_scenario(0, fn)

    def test_finds_and_connects_a_disconnected_camera(self):
        async def fn(server, client):
            self.assertIsNone(client.get(CAM, "CCD_EXPOSURE"))   # only DRIVER_INFO/CONNECTION exist
            cam = Camera(client, {"device": "SV905"})
            self.assertEqual(cam.identify(), CAM)
            self.assertFalse(server.connected_cam)               # identify() must not connect
            data = await cam.expose(0.01)
            self.assertTrue(data.startswith(b"SIMPLE"))
            self.assertTrue(server.connected_cam)
        self.run_scenario(0, fn, camera_connected=False)

    def test_standalone_setup_follows_gps_and_unparks(self):
        async def fn(server, client):
            await client.wait_for(lambda: client.get(MOUNT, "TELESCOPE_PARK") is not None, 5)
            mount = Mount(client, {"device": "EQMod"})
            await mount.prepare(GPS, unpark=True)
            self.assertTrue(server.gps_connected)
            self.assertFalse(server.parked)
            self.assertEqual(server.received[(MOUNT, "ACTIVE_DEVICES")],
                             {"ACTIVE_GPS": GPS, "ACTIVE_DOME": "Dome Simulator"})   # others kept
            await mount.prepare(GPS, unpark=True)        # idempotent: nothing to change
            async def received(prop):
                for _ in range(100):
                    if (MOUNT, prop) in server.received:
                        return server.received[(MOUNT, prop)]
                    await asyncio.sleep(0.02)
                self.fail(f"server never got {prop}")

            self.assertTrue(await mount.set_site(44.9667, -93.2667))
            site = await received("GEOGRAPHIC_COORD")
            self.assertAlmostEqual(float(site["LONG"]), 266.7333)
            self.assertEqual(float(site["ELEV"]), 250)                                # kept
            self.assertTrue(await mount.set_time(datetime(2026, 11, 13, 2, 15, 30, tzinfo=timezone.utc), -5))
            self.assertEqual(await received("TIME_UTC"), {"UTC": "2026-11-13T02:15:30", "OFFSET": "-5.00"})
        self.run_scenario(0, fn)

    def test_setup_unparks_when_park_is_defined_after_the_coordinates(self):
        # EQMod defines TELESCOPE_PARK a moment after the coordinates, holding a stale value,
        # then sends the real one: setup mustn't decide "not parked" before that.
        async def go():
            server = FakeIndiServer()
            server.park_delay = 0.3
            port = await server.start()
            client = IndiClient("127.0.0.1", port)
            client.start()
            try:
                await client.wait_for(lambda: client.get(MOUNT, "EQUATORIAL_EOD_COORD") is not None, 5)
                self.assertIsNone(client.get(MOUNT, "TELESCOPE_PARK"))
                await Mount(client, {"device": "EQMod"}).prepare(None, unpark=True)
                self.assertFalse(server.parked)
            finally:
                await client.stop()
                server.server.close()
        asyncio.run(asyncio.wait_for(go(), 30))

    def test_setup_of_a_mount_that_cannot_park_does_not_hang(self):
        async def go():
            server = FakeIndiServer()
            server.park_delay = None
            port = await server.start()
            client = IndiClient("127.0.0.1", port)
            client.start()
            try:
                await client.wait_for(lambda: client.get(MOUNT, "EQUATORIAL_EOD_COORD") is not None, 5)
                mount = Mount(client, {"device": "EQMod"})
                mount.PARK_WAIT_S = 0.2
                await mount.prepare(None, unpark=True)
                self.assertIsNone(mount.parked())
            finally:
                await client.stop()
                server.server.close()
        asyncio.run(asyncio.wait_for(go(), 30))

    def test_disconnected_by_client_vs_driver_restart(self):
        async def fn(server, client):
            mount = Mount(client, {"device": "EQMod"})
            mount.identify()
            self.assertFalse(mount.disconnected_by_client())
            await client.send_switch(MOUNT, "CONNECTION", "DISCONNECT")   # like Ekos's Disconnect
            await client.wait_for(lambda: not mount.is_connected(), 5)
            self.assertTrue(mount.disconnected_by_client())
            # A restarted driver defines CONNECTION afresh, switched off: not on purpose.
            server.send(f'<delProperty device="{MOUNT}"/>\n')
            server.send(driver_info(MOUNT, 5))
            server.send(sw(MOUNT, "CONNECTION", {"CONNECT": False, "DISCONNECT": True}))
            await client.wait_for(lambda: client.get(MOUNT, "CONNECTION") is not None
                                  and client.get(MOUNT, "CONNECTION").generation == 0, 5)
            self.assertFalse(mount.disconnected_by_client())
            # A failed connection attempt (Alert) isn't either.
            server.send(f'<setSwitchVector device="{MOUNT}" name="CONNECTION" state="Alert">'
                        '<oneSwitch name="CONNECT">Off</oneSwitch><oneSwitch name="DISCONNECT">On</oneSwitch>'
                        '</setSwitchVector>\n')
            await client.wait_for(lambda: client.get(MOUNT, "CONNECTION").state == "Alert", 5)
            self.assertFalse(mount.disconnected_by_client())
        self.run_scenario(0, fn)

    def test_parked_and_unpark(self):
        async def fn(server, client):
            server.parked = True
            await client.wait_for(lambda: client.get(MOUNT, "TELESCOPE_PARK") is not None, 5)
            mount = Mount(client, {"device": "EQMod"})
            mount.identify()
            self.assertTrue(mount.parked())
            await mount.unpark()
            self.assertFalse(server.parked)
            self.assertFalse(mount.parked())
        self.run_scenario(0, fn)

    def test_standalone_missing_gps_does_not_block_the_mount(self):
        async def fn(server, client):
            await client.wait_for(lambda: client.get(MOUNT, "TELESCOPE_PARK") is not None, 5)
            mount = Mount(client, {"device": "EQMod"})
            with self.assertLogs("borkedsight.devices", "WARNING") as logs:
                await mount.prepare("Nope", unpark=True)
            self.assertIn("GPS device 'Nope' not found", logs.output[0])
            self.assertFalse(server.parked)
        self.run_scenario(0, fn)

    def test_failed_connect_reported_without_waiting_out_the_timeout(self):
        async def fn(server, client):
            server.camera_connect_fails = True
            cam = Camera(client, {"device": "SV905"})
            t0 = asyncio.get_running_loop().time()
            with self.assertRaisesRegex(Exception, "failed to connect"):
                await cam.resolve()
            self.assertLess(asyncio.get_running_loop().time() - t0, 5)
        self.run_scenario(0, fn, camera_connected=False)


if __name__ == "__main__":
    unittest.main()
