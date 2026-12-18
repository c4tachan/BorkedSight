"""The planetarium page's server side, and the web page's ports and HTTPS."""

import asyncio
import errno
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from borkedsight import tls, web
from borkedsight.config import FIELD_BY_PATH, check_value, load_config
from borkedsight.web import PAGE, SKY_PAGE, WebServer, scope_overlay


class FakeMount:
    def __init__(self):
        self.pos = (5.0, 20.0)
        self.unset = False

    def position(self):
        return self.pos

    def position_unset(self):
        return self.unset


class FakeController:
    def __init__(self):
        self.cfg = load_config(None)
        self.mount = FakeMount()
        self.synced, self.app_synced = [], []
        self.busy, self.jogging, self.state = False, False, "idle"

    def sync_to(self, ra, dec, announce=True):
        self.synced.append((ra, dec))

    async def app_sync(self, ra, dec):
        self.app_synced.append((ra, dec))


class SkyServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.sky = self.tmp / "planetarium"
        self.sky.mkdir()
        self.ctl = FakeController()
        self.web = WebServer(self.ctl, None, "127.0.0.1", 0, self.tmp / "p.jpg", sky_dir=self.sky)

    def call(self, method, path, body=None):
        status, ctype, payload = asyncio.run(self.web._route(method, path, json.dumps(body or {}).encode()))
        return status, ctype, json.loads(payload) if ctype == "application/json" else payload

    def install_engine(self):
        (self.sky / "stellarium-web-engine.js").write_text("var StelWebEngine;")
        (self.sky / "stellarium-web-engine.wasm").write_bytes(b"\0asm")
        (self.sky / "skydata" / "stars" / "Norder0").mkdir(parents=True)
        (self.sky / "skydata" / "stars" / "properties").write_text("type = stars\n")

    def test_page_and_info(self):
        status, ctype, page = self.call("GET", "/sky")
        self.assertEqual(status, 200)
        self.assertIn(b"StelWebEngine", page)
        _, _, info = self.call("GET", "/api/sky")
        self.assertFalse(info["engine"])               # not installed yet: the page says how
        self.assertEqual(info["circles"], [])            # nothing configured: just a 30' cross
        self.assertEqual(info["crosshair_arcmin"], 30)
        self.install_engine()
        _, _, info = self.call("GET", "/api/sky")
        self.assertTrue(info["engine"])
        self.assertTrue(info["skydata"])

    def test_box_address_opens_the_planetarium_once_installed(self):
        control = PAGE.read_bytes()
        self.assertEqual(self.call("GET", "/")[2], control)     # nothing to show yet
        self.install_engine()
        status, ctype, page = self.call("GET", "/")
        self.assertEqual((status, ctype), (200, "text/html; charset=utf-8"))
        self.assertEqual(page, SKY_PAGE.read_bytes())
        for path in ("/control", "/index.html"):
            self.assertEqual(self.call("GET", path)[2], control, path)
        self.web.sky_dir = None
        self.assertEqual(self.call("GET", "/")[2], control)

    def test_shared_joystick_files(self):
        status, ctype, js = self.call("GET", "/joystick.js")
        self.assertEqual((status, ctype), (200, "text/javascript; charset=utf-8"))
        self.assertIn(b"function toggleJoy", js)
        status, ctype, css = self.call("GET", "/joystick.css")
        self.assertEqual((status, ctype), (200, "text/css; charset=utf-8"))
        self.assertIn(b"#joybtn", css)
        self.assertEqual(self.call("GET", "/joystick.html")[0], 404)

    def test_sky_photo_source(self):
        self.install_engine()
        # No copy on the box: the phone loads them online, or not at all.
        self.assertEqual(self.call("GET", "/api/sky")[2]["dss"], "https://data.stellarium.org/surveys/dss")
        self.ctl.cfg["planetarium"]["dss_url"] = None
        self.assertIsNone(self.call("GET", "/api/sky")[2]["dss"])
        self.ctl.cfg["planetarium"]["dss_url"] = "javascript:alert(1)"      # not a web address
        self.assertIsNone(self.call("GET", "/api/sky")[2]["dss"])
        # The install script's copy wins, served by the box.
        dss = self.sky / "skydata" / "surveys" / "dss"
        (dss / "Norder3" / "Dir0").mkdir(parents=True)
        (dss / "properties").write_text("hips_order = 3\n")
        (dss / "Norder3" / "Dir0" / "Npix5.webp").write_bytes(b"RIFF")
        self.assertEqual(self.call("GET", "/api/sky")[2]["dss"], "/sky/skydata/surveys/dss")
        self.assertEqual(self.call("GET", "/sky/skydata/surveys/dss/Norder3/Dir0/Npix5.webp")[:2],
                         (200, "image/webp"))

    def test_serves_engine_files_with_their_types(self):
        self.install_engine()
        status, ctype, body = self.call("GET", "/sky/stellarium-web-engine.wasm")
        self.assertEqual((status, ctype, body), (200, "application/wasm", b"\0asm"))
        self.assertEqual(self.call("GET", "/sky/stellarium-web-engine.js")[1], "text/javascript")
        status, ctype, body = self.call("GET", "/sky/skydata/stars/properties")
        self.assertEqual((status, ctype), (200, "application/octet-stream"))
        self.assertEqual(self.call("GET", "/sky/skydata/stars/Norder0")[0], 404)   # a directory
        self.assertEqual(self.call("GET", "/sky/nothing.js")[0], 404)

    def test_never_serves_files_outside_its_directory(self):
        self.install_engine()
        (self.tmp / "config.json").write_text('{"secret": 1}')
        (self.sky / "link").symlink_to(self.tmp / "config.json")
        for path in ["/sky/../config.json", "/sky/skydata/../../config.json", "/sky//etc/passwd",
                     "/sky/link", "/sky/..\\config.json", "/sky/"]:
            self.assertEqual(self.call("GET", path)[0], 404, path)
        self.web.sky_dir = None
        self.assertEqual(self.call("GET", "/sky/stellarium-web-engine.js")[0], 404)

    def test_sync(self):
        status, _, res = self.call("POST", "/api/sync", {"ra": "5.5", "dec": "-5.25", "epoch": "jnow"})
        self.assertEqual(status, 200, res)
        self.assertEqual(self.ctl.synced, [(5.5, -5.25)])
        self.assertEqual(self.ctl.app_synced, [(5.5, -5.25)])    # which calibrates, like the app's Sync
        self.ctl.mount.unset = True
        status, _, res = self.call("POST", "/api/sync", {"ra": "5.5", "dec": "-5.25", "epoch": "jnow"})
        self.assertEqual(status, 400)
        self.assertIn("no position", res["error"])
        self.ctl.mount.pos = None
        self.assertIn("not connected", self.call("POST", "/api/sync", {"ra": "1", "dec": "1"})[2]["error"])
        self.assertEqual(len(self.ctl.synced), 1)

    def test_sync_rejects_impossible_coordinates_before_touching_the_offset(self):
        for ra, dec in [("NaN", "20"), ("5", "inf"), ("24", "0"), ("-1", "0"), ("5", "91"),
                        ("5", "-90.5")]:
            status, _, res = self.call("POST", "/api/sync", {"ra": ra, "dec": dec, "epoch": "jnow"})
            self.assertEqual(status, 400, (ra, dec))
            self.assertIn("bad request", res["error"])
        self.assertEqual(self.ctl.synced, [])
        self.assertEqual(self.ctl.app_synced, [])
        self.assertEqual(self.call("POST", "/api/sync", {"ra": "359", "ra_unit": "deg", "dec": "-90",
                                                         "epoch": "jnow"})[0], 200)

    def test_phone_site_and_time(self):
        got = []

        class FakeStandalone:
            async def phone_site_time(self, utc, offset_h, lat, lon):
                got.append((utc, offset_h, lat, lon))
                return {"time": "sent", "site": "sent" if lat is not None else "not given"}

        # No standalone set-up (e.g. the tests' server): accepted, nothing done.
        res = self.call("POST", "/api/site-time", {"utc_ms": 1.8e12})[2]
        self.assertEqual(res, {"ok": True, "error": None, "time": "off", "site": "off"})
        self.web.standalone = FakeStandalone()
        status, _, res = self.call("POST", "/api/site-time",
                                   {"utc_ms": 1796000000123, "utc_offset_h": -5, "lat": 45.5, "lon": -93.25})
        self.assertEqual((status, res["time"], res["site"]), (200, "sent", "sent"))
        self.assertEqual(got[-1][0], datetime(2026, 11, 30, 0, 53, 20, 123000, tzinfo=timezone.utc))
        self.assertEqual(got[-1][1:], (-5.0, 45.5, -93.25))
        self.call("POST", "/api/site-time", {"utc_ms": 1796000000000, "lat": 45.5})   # no longitude
        self.assertEqual(got[-1][1:], (0.0, None, None))
        for bad in ({}, {"utc_ms": "soon"}, {"utc_ms": 5}, {"utc_ms": 1.8e12, "utc_offset_h": 30},
                    {"utc_ms": 1.8e12, "lat": 91, "lon": 0}, {"utc_ms": 1.8e12, "lat": "NaN", "lon": 0}):
            self.assertEqual(self.call("POST", "/api/site-time", bad)[0], 400, bad)
        self.assertEqual(len(got), 2)

    def test_eyepiece_fields(self):
        cfg = load_config(None)
        cfg["main_scope"]["eyepieces"] = [{"name": "25 mm Plossl", "focal_length_mm": 25, "afov_deg": 52},
                                          {"focal_length_mm": 10, "afov_deg": 68}]
        # Without the scope's focal length, eyepieces can't be drawn.
        self.assertEqual(scope_overlay(cfg), {"circles": [], "crosshair_arcmin": 30})
        cfg["main_scope"]["focal_length_mm"] = 1250
        cfg["planetarium"]["fov_circles_arcmin"] = [300]
        o = scope_overlay(cfg)
        # True field = apparent field x eyepiece / scope focal length: 52 x 25/1250 = 1.04 deg.
        self.assertEqual(o["circles"], [
            {"diameter_arcmin": 62.4, "label": "25 mm Plossl (50x)"},
            {"diameter_arcmin": 32.64, "label": "10 mm (125x)"},
            {"diameter_arcmin": 300, "label": "300′"}])
        self.assertEqual(o["crosshair_arcmin"], 300)               # the widest circle
        cfg["planetarium"]["crosshair_arcmin"] = 15
        self.assertEqual(scope_overlay(cfg)["crosshair_arcmin"], 15)

        self.ctl.cfg = cfg
        _, _, info = self.call("GET", "/api/sky")
        self.assertEqual(len(info["circles"]), 3)

    def test_eyepieces_setting(self):
        F = FIELD_BY_PATH["main_scope.eyepieces"]
        good = '[{"name": "25 mm", "focal_length_mm": 25, "afov_deg": 52}, {"focal_length_mm": 9, "afov_deg": 82}]'
        self.assertEqual(len(check_value(F, good)), 2)
        for bad in ['[{"focal_length_mm": 25}]', '[{"focal_length_mm": 0, "afov_deg": 52}]',
                    '[{"focal_length_mm": 25, "afov_deg": 52, "colour": "red"}]', '[25]',
                    '[{"name": 5, "focal_length_mm": 25, "afov_deg": 52}]', "{}"]:
            with self.assertRaises(ValueError, msg=bad):
                check_value(F, bad)

    def test_fov_circles_setting(self):
        F = FIELD_BY_PATH["planetarium.fov_circles_arcmin"]
        self.assertEqual(check_value(F, "[20, 52.5]"), [20, 52.5])
        self.assertEqual(check_value(F, "[]"), [])
        for bad in ["[0]", "[-5]", '["a"]', "{}", "[5000]"]:
            with self.assertRaises(ValueError, msg=bad):
                check_value(F, bad)


def http_get(port, path, ctx=None):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, \
            (ctx.wrap_socket(raw, server_hostname="localhost") if ctx else raw) as s:
        s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return head.decode(), body


class PortsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_low_port_falls_back(self):
        real = asyncio.start_server

        def run(err):
            tried = []

            async def start_server(handler, host, port, ssl=None):
                tried.append(port)
                if port == 80:
                    raise OSError(err, os.strerror(err))
                return await real(handler, host, port, ssl=ssl)

            async def go():
                srv = WebServer(FakeController(), None, "127.0.0.1", 80, self.tmp / "p.jpg")
                with mock.patch.object(web.asyncio, "start_server", start_server), \
                        mock.patch.dict(web.FALLBACK_PORTS, {"http": 0}):
                    await srv.start()
                port = srv.ports["http"]
                head, body = await asyncio.to_thread(http_get, port, "/sky")
                srv.close()
                return tried, port, head, body, srv.low_ports_denied
            return asyncio.run(go())

        tried, port, head, body, denied = run(errno.EACCES)
        self.assertEqual(tried, [80, 0])
        self.assertGreater(port, 0)
        self.assertIn("200 OK", head)
        self.assertIn(b"StelWebEngine", body)
        self.assertTrue(denied)           # the settings page: another low port won't do either
        tried, port, head, body, denied = run(errno.EADDRINUSE)
        self.assertEqual(tried, [80, 0])
        self.assertFalse(denied)          # only taken: another low port may be free

    def test_other_errors_and_high_ports_dont_fall_back(self):
        async def start_server(handler, host, port, ssl=None):
            raise OSError(errno.EADDRINUSE, "in use")

        async def go():
            srv = WebServer(FakeController(), None, "127.0.0.1", 9000, self.tmp / "p.jpg")
            with mock.patch.object(web.asyncio, "start_server", start_server):
                await srv.start()
        with self.assertRaises(OSError):
            asyncio.run(go())

    @unittest.skipUnless(shutil.which("openssl"), "needs the openssl program")
    def test_https_with_a_self_signed_certificate(self):
        ctx = tls.server_context({"https_port": 443}, self.tmp)
        self.assertIsNotNone(ctx)
        key = self.tmp / "tls" / "key.pem"
        if os.name != "nt":                                       # Windows has no POSIX modes
            self.assertEqual(os.stat(key).st_mode & 0o077, 0)    # the key is private
        cert_before = (self.tmp / "tls" / "cert.pem").read_bytes()
        tls.server_context({}, self.tmp)                          # kept, not remade
        self.assertEqual((self.tmp / "tls" / "cert.pem").read_bytes(), cert_before)

        async def go():
            srv = WebServer(FakeController(), None, "127.0.0.1", 0, self.tmp / "p.jpg")
            await srv._listen("https", 0, ctx)      # port 0: any free one
            client = ssl.create_default_context()
            client.load_verify_locations(self.tmp / "tls" / "cert.pem")   # trusts exactly this one
            head, body = await asyncio.to_thread(http_get, srv.ports["https"], "/sky", client)
            srv.close()
            return head, body
        head, body = asyncio.run(go())
        self.assertIn("200 OK", head)
        self.assertIn(b"StelWebEngine", body)

    def test_no_openssl_means_no_https(self):
        with mock.patch.object(tls.subprocess, "run", side_effect=FileNotFoundError("openssl")), \
                self.assertLogs("borkedsight.tls", "WARNING") as logs:
            self.assertIsNone(tls.server_context({}, self.tmp))
        self.assertIn("openssl", logs.output[0])
        with mock.patch.object(tls.subprocess, "run",
                               side_effect=subprocess.CalledProcessError(1, "openssl", stderr=b"bad")), \
                self.assertLogs("borkedsight.tls", "WARNING"):
            self.assertIsNone(tls.server_context({}, self.tmp))
        self.assertFalse((self.tmp / "tls" / "key.pem").exists())

    def test_given_certificate_files_that_dont_load(self):
        with self.assertLogs("borkedsight.tls", "WARNING"):
            self.assertIsNone(tls.server_context({"cert_file": str(self.tmp / "no.pem"),
                                                  "key_file": str(self.tmp / "no.key")}, self.tmp))


if __name__ == "__main__":
    unittest.main()
