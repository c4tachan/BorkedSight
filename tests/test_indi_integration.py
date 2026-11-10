"""IndiClient + Mount/Camera against a fake indiserver over a real TCP socket."""

import asyncio
import base64
import unittest

from stellarmatium.devices import Camera, Mount
from stellarmatium.indi import IndiClient, IndiStreamParser

MOUNT, CAM = "EQMod Mount", "SVBONY SV905C"
FITS = ("SIMPLE  =                    T".ljust(80) + "END".ljust(80)).ljust(2880).encode()


def sw(dev, name, items, rule="OneOfMany"):
    body = "".join(f'<defSwitch name="{k}">{"On" if v else "Off"}</defSwitch>' for k, v in items.items())
    return f'<defSwitchVector device="{dev}" name="{name}" rule="{rule}" state="Ok" perm="rw">{body}</defSwitchVector>\n'


def num(dev, name, items, tag="def", state="Ok"):
    child = "defNumber" if tag == "def" else "oneNumber"
    body = "".join(f'<{child} name="{k}">{v}</{child}>' for k, v in items.items())
    return f'<{tag}NumberVector device="{dev}" name="{name}" state="{state}" perm="rw">{body}</{tag}NumberVector>\n'


class FakeIndiServer:
    def __init__(self, stuck_exposures=0):
        self.pos = {"RA": 3.0, "DEC": 20.0}
        self.mount_state = "Ok"
        self.coord_mode = "TRACK"
        self.stuck = stuck_exposures
        self.exposures = 0
        self.blob_enabled = False
        self.connected_cam = True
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

    async def _ticker(self):
        # Real mounts stream position updates constantly. An "Ok" one can land between our
        # goto request and the driver starting the slew, which is what fools a naive waiter.
        while True:
            await asyncio.sleep(0.02)
            self.send(num(MOUNT, "EQUATORIAL_EOD_COORD", self.pos, "set", self.mount_state))

    async def _on(self, e):
        a = e.attrib
        if e.tag == "getProperties":
            self.send(sw(MOUNT, "CONNECTION", {"CONNECT": True, "DISCONNECT": False}))
            self.send(num(MOUNT, "EQUATORIAL_EOD_COORD", self.pos))
            self.send(sw(MOUNT, "ON_COORD_SET", {"SLEW": False, "TRACK": True, "SYNC": False}))
            self.send(sw(MOUNT, "TELESCOPE_ABORT_MOTION", {"ABORT": False}, "AtMostOne"))
            self.send(sw(MOUNT, "TELESCOPE_PIER_SIDE", {"PIER_WEST": True, "PIER_EAST": False}))
            self.send(sw(CAM, "CONNECTION", {"CONNECT": True, "DISCONNECT": False}))
            self.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 1}))
            self.send(sw(CAM, "CCD_ABORT_EXPOSURE", {"ABORT": False}, "AtMostOne"))
            self.send(sw(CAM, "UPLOAD_MODE", {"UPLOAD_CLIENT": False, "UPLOAD_LOCAL": True, "UPLOAD_BOTH": False}))
            self.send(num(CAM, "CCD_BINNING", {"HOR_BIN": 1, "VER_BIN": 1}))
            self.send(f'<defBLOBVector device="{CAM}" name="CCD1" state="Idle" perm="ro"><defBLOB name="CCD1"/></defBLOBVector>\n')
        elif e.tag == "enableBLOB":
            self.blob_enabled = (e.text or "").strip() in ("Also", "Only")
        elif e.tag == "newSwitchVector":
            on = {c.attrib["name"]: (c.text or "").strip() == "On" for c in e}
            if a["name"] == "ON_COORD_SET":
                self.coord_mode = next(k for k, v in on.items() if v)
            if a["name"] == "CONNECTION" and a["device"] == CAM:
                self.connected_cam = on.get("CONNECT", False)
            self.send(f'<setSwitchVector device="{a["device"]}" name="{a["name"]}" state="Ok">'
                      + "".join(f'<oneSwitch name="{k}">{"On" if v else "Off"}</oneSwitch>' for k, v in on.items())
                      + "</setSwitchVector>\n")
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
            if self.stuck > 0:
                self.stuck -= 1
                return  # never completes, like a hung SDK
            await asyncio.sleep(0.05)
            if self.blob_enabled:
                self.send(f'<setBLOBVector device="{CAM}" name="CCD1" state="Ok"><oneBLOB name="CCD1" '
                          f'size="{len(FITS)}" format=".fits">{base64.b64encode(FITS).decode()}</oneBLOB></setBLOBVector>\n')
            self.send(num(CAM, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": 0}, "set", "Ok"))


class IndiIntegrationTests(unittest.TestCase):
    def run_scenario(self, stuck, fn):
        async def go():
            server = FakeIndiServer(stuck)
            port = await server.start()
            client = IndiClient("127.0.0.1", port)
            client.start()
            try:
                await client.wait_for(lambda: client.get(CAM, "CCD1") is not None, 5)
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
        self.run_scenario(2, fn)


if __name__ == "__main__":
    unittest.main()
