"""The settings page: schema, config file writes, profiles and the web API."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from borkedsight import profiles
from borkedsight.config import DEFAULTS, FIELD_BY_PATH, FIELDS, check_value, get_path, load_config
from borkedsight.profiles import ConfigStore
from borkedsight.web import WebServer


class SchemaTest(unittest.TestCase):
    def test_every_setting_has_a_field(self):
        missing = []

        def walk(node, prefix):
            for k, v in node.items():
                path = prefix + k
                if path in FIELD_BY_PATH:
                    continue
                if isinstance(v, dict) and v:
                    walk(v, path + ".")
                else:
                    missing.append(path)
        walk(DEFAULTS, "")
        self.assertEqual(missing, [], "add these to config.FIELDS")

    def test_every_field_is_a_setting_and_its_default_fits(self):
        for f in FIELDS:
            sentinel = object()
            self.assertIsNot(get_path(DEFAULTS, f["path"], sentinel), sentinel, f["path"])
            check_value(f, get_path(DEFAULTS, f["path"]))   # doesn't raise

    def test_check_value(self):
        F = FIELD_BY_PATH
        self.assertEqual(check_value(F["optics.focal_length_mm"], "120"), 120.0)
        self.assertIsNone(check_value(F["optics.focal_length_mm"], ""))
        self.assertEqual(check_value(F["camera.binning"], "2"), 2)
        self.assertEqual(check_value(F["camera.numbers"], '{"CCD_CONTROLS": {"Gain": 40}}'),
                         {"CCD_CONTROLS": {"Gain": 40}})
        self.assertEqual(check_value(F["mount.type"], "altaz"), "altaz")
        self.assertIsNone(check_value(F["display.type"], None))
        self.assertEqual(check_value(F["camera.device"], "  ZWO  "), "ZWO")
        self.assertIsNone(check_value(F["camera.device"], ""))     # the only camera
        self.assertEqual(check_value(F["camera.driver"], "indi_libcamera_ccd"), "indi_libcamera_ccd")
        self.assertIsNone(check_value(F["camera.driver"], None))
        self.assertIsNone(check_value(F["standalone.gps_device"], " "))
        self.assertEqual(check_value(F["standalone.site"], '{"lat": 45.5, "lon": -93}'),
                         {"lat": 45.5, "lon": -93})
        self.assertEqual(check_value(F["display.address"], "0x3d"), "0x3d")
        for on in ['"A"', '["A", "B"]', '{"A": true, "B": false}']:
            check_value(F["camera.switches"], '{"P": %s}' % on)
        for path, bad in [("camera.binning", "1.5"), ("camera.binning", "x"), ("camera.exposure_s", ""),
                          ("camera.exposure_s", True), ("camera.exposure_s", "nan"),
                          ("mount.type", "dob"), ("mount.sync_when_lost", "yes"),
                          ("camera.numbers", "[1]"), ("camera.numbers", "{bad"),
                          ("solver.search_radius_deg", "{}"), ("camera.device", 5),
                          ("camera.driver", "rm -rf /"), ("camera.driver", "indi_lx200autostar"),
                          ("indi.host", " "),
                          ("web.port", 0), ("web.port", 70000), ("camera.binning", 0),
                          ("camera.exposure_s", -1), ("display.brightness", 300),
                          ("display.address", "zz"), ("display.address", "0x300"),
                          ("solver.search_radius_deg", "[]"), ("solver.search_radius_deg", '["x"]'),
                          ("standalone.site", "[45, -93]"), ("standalone.site", '{"lat": 45}'),
                          ("standalone.site", '{"lat": 95, "lon": 0}'),
                          ("camera.numbers", '{"CCD_CONTROLS": 40}'),
                          ("camera.numbers", '{"CCD_CONTROLS": {"Gain": "x"}}'),
                          ("camera.switches", '{"P": 1}')]:
            with self.assertRaises(ValueError, msg=f"{path}={bad!r}"):
                check_value(F[path], bad)

    def test_choice_labels_match_the_choices(self):
        for f in FIELDS:
            if "labels" in f:
                self.assertEqual(len(f["labels"]), len(f["choices"]), f["path"])
        F = FIELD_BY_PATH["camera.driver"]
        self.assertEqual(dict(zip(F["choices"], F["labels"]))["indi_libcamera_ccd"], "Raspberry Pi camera")
        # The FIFO is a file BorkedSight writes to: only the config file may say where
        self.assertTrue(FIELD_BY_PATH["indi.driver_fifo"]["locked"])


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "config.json"
        self.write({"mount": {"device": "EQMod Mount", "settle_s": 2.0},
                    "solver": {"executable": "/opt/astap/astap_cli"},
                    "data_dir": str(self.dir / "data"),
                    "my_note": "kept"})
        self.store = ConfigStore(str(self.path), load_config(str(self.path)))

    def write(self, content):
        self.path.write_text(json.dumps(content), encoding="utf-8")

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_describe(self):
        d = self.store.describe()
        self.assertTrue(d["writable"])
        self.assertFalse(d["restart_needed"])
        self.assertEqual(d["values"]["mount.device"], "EQMod Mount")
        self.assertEqual(d["values"]["camera.device"], DEFAULTS["camera"]["device"])
        self.assertEqual(d["profiles"], [])
        self.assertIsNone(d["active_profile"])

    def test_save_keeps_the_file_tidy(self):
        values = self.store.describe()["values"]
        values["optics.focal_length_mm"] = "162"
        values["mount.type"] = "altaz"
        values["solver.executable"] = "/bin/sh"     # locked: ignored
        values["data_dir"] = "/"                    # locked: ignored
        self.store.save(values)
        saved = self.read()
        self.assertEqual(saved["optics"], {"focal_length_mm": 162.0})
        self.assertEqual(saved["mount"], {"device": "EQMod Mount", "settle_s": 2.0, "type": "altaz"})
        self.assertEqual(saved["solver"], {"executable": "/opt/astap/astap_cli"})
        self.assertEqual(saved["data_dir"], str(self.dir / "data"))
        self.assertEqual(saved["my_note"], "kept")
        self.assertNotIn("camera", saved)           # all defaults: not written out
        self.assertTrue(self.store.restart_needed())
        self.assertEqual(load_config(str(self.path))["optics"]["focal_length_mm"], 162.0)

    def test_value_only_the_file_can_set_survives_saving_the_page(self):
        # A camera driver the page's list doesn't have, set in config.json by hand
        self.write({"camera": {"driver": "indi_toupcam_ccd"}, "data_dir": str(self.dir / "data")})
        values = self.store.describe()["values"]
        self.assertEqual(values["camera.driver"], "indi_toupcam_ccd")
        values["camera.exposure_s"] = "3"
        self.store.save(values)
        self.assertEqual(self.read()["camera"], {"driver": "indi_toupcam_ccd", "exposure_s": 3.0})
        # ...and a profile saved from it loads, but the page can't name a new one
        self.store.save_profile("Toupcam", values)
        self.assertEqual(self.store.profile_values("Toupcam")["camera.driver"], "indi_toupcam_ccd")
        # ...also after the config file has moved on to another camera
        self.store.save({"camera.driver": "indi_svbony_ccd"})
        self.store.activate("Toupcam")
        self.assertEqual(self.read()["camera"]["driver"], "indi_toupcam_ccd")
        with self.assertRaises(ValueError):
            self.store.save({"camera.driver": "indi_other_ccd"})

    def test_bad_choice_in_the_file_is_still_reported(self):
        # Only camera.driver may hold a value outside its choices
        self.write({"lx200": {"epoch": "J2000"}, "data_dir": str(self.dir / "data")})
        with self.assertRaisesRegex(ValueError, "Coordinates the app sends"):
            self.store.save({"lx200.epoch": "J2000"})

    def test_bad_values_save_nothing(self):
        before = self.path.read_text(encoding="utf-8")
        with self.assertRaises(ValueError) as e:
            self.store.save({"camera.binning": "two", "optics.focal_length_mm": "100", "nope": 1})
        self.assertIn("Binning", str(e.exception))
        self.assertIn("unknown setting nope", str(e.exception))
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_no_config_file(self):
        store = ConfigStore(None, load_config(None))
        self.assertFalse(store.describe()["writable"])
        with self.assertRaises(ValueError):
            store.save({})

    def test_unwritable_directory_writes_the_file_in_place(self):
        with mock.patch.object(profiles.tempfile, "mkstemp", side_effect=PermissionError):
            self.store.save({"camera.device": "ZWO"})
        self.assertEqual(self.read()["camera"], {"device": "ZWO"})

    def test_profiles(self):
        s = self.store
        values = s.describe()["values"]
        values["camera.device"] = "ZWO ASI120"
        values["optics.focal_length_mm"] = 200
        s.save_profile("Big Dob", values)
        values["mount.driver"] = "lx200-serial"
        values["optics.focal_length_mm"] = 120
        s.save_profile("ETX", values)
        self.assertEqual(s.profiles(), ["Big Dob", "ETX"])
        self.assertIsNone(s.active_profile())
        self.assertEqual(s.profile_values("ETX")["mount.driver"], "lx200-serial")

        # A profile edited by hand can't sneak in a program to run: locked settings stay.
        etx = s._profile_path("ETX")
        content = json.loads(etx.read_text(encoding="utf-8"))
        content["solver"]["executable"] = "/bin/evil"
        content.setdefault("standalone", {})["set_clock_command"] = ["/bin/evil"]
        etx.write_text(json.dumps(content), encoding="utf-8")

        s.activate("ETX")
        saved = self.read()
        self.assertEqual(saved["mount"]["driver"], "lx200-serial")
        self.assertEqual(saved["solver"]["executable"], "/opt/astap/astap_cli")
        self.assertNotIn("set_clock_command", saved.get("standalone", {}))
        self.assertEqual(s.active_profile(), "ETX")
        self.assertTrue(s.restart_needed())

        s.delete_profile("ETX")
        self.assertEqual(s.profiles(), ["Big Dob"])
        with self.assertRaises(ValueError):
            s.activate("ETX")

    def test_profile_names(self):
        for bad in ["", "../config", "a/b", ".hidden", "x.json", "x" * 41, None]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.store.save_profile(bad, {})
        self.store.save_profile("C8 (f6.3)", {})
        self.assertEqual(self.store.profiles(), ["C8 (f6.3)"])

    def test_bad_profile_is_refused(self):
        self.store.profile_dir.mkdir(parents=True)
        (self.store.profile_dir / "bad.json").write_text('{"camera": {"binning": "x"}}')
        with self.assertRaises(ValueError):
            self.store.activate("bad")
        self.assertNotIn("camera", self.read())


class FakeController:
    def __init__(self):
        self.busy, self.jogging, self.state = False, False, "idle"


class WebSettingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        self.path.write_text(json.dumps({"data_dir": tmp.name}), encoding="utf-8")
        self.ctl = FakeController()
        self.restarts = 0

        def restart():
            self.restarts += 1
        self.web = WebServer(self.ctl, None, "127.0.0.1", 0, Path(tmp.name) / "p.jpg",
                             ConfigStore(str(self.path), load_config(str(self.path))), restart)

    def call(self, method, path, body=None):
        async def go():
            res = await self.web._route(method, path, json.dumps({} if body is None else body).encode())
            if isinstance(body, dict) and body.get("restart") or path == "/api/restart":
                await asyncio.sleep(0.7)      # let a scheduled restart happen
            return res
        status, ctype, payload = asyncio.run(go())
        return status, json.loads(payload) if ctype == "application/json" else payload

    def test_page_and_config(self):
        status, page = self.call("GET", "/config")
        self.assertEqual(status, 200)
        self.assertIn(b"Saved profiles", page)
        status, cfg = self.call("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg["path"], str(self.path))
        # What's really listening, beside the settings: the page works out where a port
        # change lands from them (a low port falls back where this run fell back).
        self.assertEqual(cfg["listening"], {"http": None, "https": None})   # not started here
        self.assertEqual(cfg["fallback_ports"], {"http": 8095, "https": 8443})
        self.assertFalse(cfg["low_ports_denied"])
        self.web.ports = {"http": 8095, "https": None}
        self.assertEqual(self.call("GET", "/api/config")[1]["listening"]["http"], 8095)
        # Every settings action's answer too: the page takes its "config" as its new view.
        _, res = self.call("POST", "/api/config", {"values": {"mount.type": "altaz"}})
        self.assertEqual(res["config"]["listening"]["http"], 8095)
        self.assertEqual(res["config"]["fallback_ports"]["https"], 8443)

    def test_page_works_out_where_a_port_change_lands(self):
        page = (Path(__file__).parent.parent / "borkedsight" / "static" / "config.html").read_text(encoding="utf-8")
        wait = page.split("async function waitForRestart() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("landingPort(scheme, port)", wait)
        self.assertIn("C.fallback_ports", wait)                    # shown as the way back
        landing = page.split("function landingPort(scheme, port) {", 1)[1].split("\n}", 1)[0]
        self.assertIn("return listening[scheme]", landing)       # unchanged: where it is now
        self.assertIn("C.low_ports_denied", landing)              # not just any fallback (a taken port)

    def test_save_and_restart(self):
        status, res = self.call("POST", "/api/config", {"values": {"mount.type": "altaz"}})
        self.assertEqual(status, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["config"]["restart_needed"])
        self.assertEqual(self.restarts, 0)
        status, res = self.call("POST", "/api/config",
                                {"values": {"mount.type": "equatorial"}, "restart": True})
        self.assertTrue(res["ok"])
        self.assertEqual(self.restarts, 1)

    def test_no_restart_while_busy(self):
        self.ctl.busy, self.ctl.state = True, "slewing"
        status, res = self.call("POST", "/api/config", {"values": {"mount.type": "altaz"}, "restart": True})
        self.assertEqual(status, 400)
        self.assertIn("Saved, but not restarted", res["error"])
        self.assertEqual(json.loads(self.path.read_text())["mount"]["type"], "altaz")
        self.assertEqual(self.restarts, 0)
        status, res = self.call("POST", "/api/restart")
        self.assertEqual(status, 400)
        self.assertEqual(self.restarts, 0)

    def test_restart_is_seen_as_a_new_instance(self):
        _, cfg = self.call("GET", "/api/config")
        store = ConfigStore(str(self.path), load_config(str(self.path)))
        self.assertNotEqual(store.describe()["instance"], cfg["instance"])

    def test_body_must_be_an_object(self):
        status, res = self.call("POST", "/api/config", [1])
        self.assertEqual(status, 400)
        self.assertFalse(res["ok"])

    def test_errors(self):
        status, res = self.call("POST", "/api/config", {"values": {"camera.binning": "x"}})
        self.assertEqual(status, 400)
        self.assertFalse(res["ok"])
        self.assertIn("Binning", res["error"])
        status, res = self.call("POST", "/api/profile-load", {"name": "nothing"})
        self.assertEqual(status, 400)

    def test_profiles(self):
        status, res = self.call("POST", "/api/profile-save", {"name": "Refractor",
                                                              "values": {"optics.focal_length_mm": 250}})
        self.assertEqual(res["config"]["profiles"], ["Refractor"])
        status, res = self.call("POST", "/api/profile-load", {"name": "Refractor"})
        self.assertEqual(res["values"]["optics.focal_length_mm"], 250)
        status, res = self.call("POST", "/api/profile-activate", {"name": "Refractor", "restart": True})
        self.assertTrue(res["ok"])
        self.assertEqual(res["config"]["active_profile"], "Refractor")
        self.assertEqual(self.restarts, 1)
        status, res = self.call("POST", "/api/profile-delete", {"name": "Refractor"})
        self.assertEqual(res["config"]["profiles"], [])


class MainRestartTest(unittest.TestCase):
    """main() starts a fresh process, with the same arguments, when the page asks."""

    def run_main(self, restart):
        from borkedsight import __main__ as m

        async def fake_run(cfg, path):
            self.assertEqual(path, "cfg.json")
            return restart
        argv = ["/x/borkedsight/__main__.py", "-c", "cfg.json", "-v"]
        with mock.patch.object(m, "run", fake_run), mock.patch.object(m, "load_config", lambda p: {}), \
                mock.patch.object(m.sys, "argv", argv), mock.patch.object(m.os, "execv") as execv, \
                mock.patch.object(m.logging, "basicConfig"), mock.patch.object(m.logging, "shutdown"):
            m.main()
        return execv

    def test_restart_reexecs(self):
        execv = self.run_main(True)
        execv.assert_called_once_with(sys.executable,
                                      [sys.executable, "-m", "borkedsight", "-c", "cfg.json", "-v"])

    def test_plain_stop_does_not(self):
        self.run_main(False).assert_not_called()


if __name__ == "__main__":
    unittest.main()
