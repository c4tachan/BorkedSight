"""Tiny dependency-free HTTP server: status JSON, a few POST actions, and a control page."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import math
import ssl
from datetime import datetime, timezone
from pathlib import Path

from .centering import MANUAL_TARGET
from .coords import j2000_to_jnow, parse_sexagesimal

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("static") / "index.html"
CONFIG_PAGE = Path(__file__).with_name("static") / "config.html"
SKY_PAGE = Path(__file__).with_name("static") / "sky.html"
# Files both pages load: the pop-up joystick.
SHARED_FILES = {
    "/joystick.js": "text/javascript; charset=utf-8",
    "/joystick.css": "text/css; charset=utf-8",
}

# Where the page goes when a port below 1024 (80, 443) can't be used: BorkedSight started by
# hand rather than by its service (which is allowed low ports), or another web server has it.
FALLBACK_PORTS = {"http": 8095, "https": 8443}

# The planetarium's files, by extension. Sky data tiles (.eph), "properties" files and the
# rest are plain bytes to the engine; .gz files are unpacked by the engine itself, so they
# must not be sent with Content-Encoding.
SKY_TYPES = {".js": "text/javascript", ".wasm": "application/wasm", ".json": "application/json",
             ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
             ".svg": "image/svg+xml", ".ttf": "font/ttf", ".txt": "text/plain; charset=utf-8",
             ".dat": "text/plain; charset=utf-8", ".html": "text/html; charset=utf-8",
             ".css": "text/css"}
ENGINE_FILES = ("stellarium-web-engine.js", "stellarium-web-engine.wasm")


class WebServer:
    def __init__(self, controller, indi, host: str, port: int, preview_path: Path,
                 store=None, restart=None, sky_dir: Path | None = None,
                 https_port: int | None = None, ssl_context: ssl.SSLContext | None = None,
                 standalone=None, drivers=None):
        self.ctl, self.indi, self.host, self.port = controller, indi, host, port
        self.https_port = https_port if ssl_context is not None else None
        self.ssl_context = ssl_context
        self.ports: dict[str, int | None] = {"http": None, "https": None}   # what's listening
        self.low_ports_denied = False   # a port below 1024 was refused for want of permission
        self._servers: list = []
        self.sky_dir = Path(sky_dir).expanduser() if sky_dir else None
        self.preview_path = Path(preview_path)
        self.store = store          # profiles.ConfigStore: the settings page
        self.restart = restart      # called to restart BorkedSight with the saved settings
        self.standalone = standalone   # standalone.Standalone: takes a phone's location and time
        self.drivers = drivers         # drivers.DriverManager: the camera's driver

    async def start(self) -> None:
        await self._listen("http", self.port, None)
        if self.https_port:
            try:
                await self._listen("https", self.https_port, self.ssl_context)
            except OSError as e:
                log.warning("HTTPS off: %s", e)   # the page still works over http

    def close(self) -> None:
        for server in self._servers:
            server.close()

    async def _listen(self, scheme: str, port: int, ctx) -> None:
        try:
            server = await asyncio.start_server(self._handle, self.host, port, ssl=ctx)
        except OSError as e:
            fallback = FALLBACK_PORTS[scheme]
            if not 0 < port < 1024 or port == fallback or e.errno not in (errno.EACCES, errno.EADDRINUSE):
                raise
            why = "is in use by another program" if e.errno == errno.EADDRINUSE else \
                "needs permission (the borkedsight service has it; started by hand, it doesn't)"
            log.warning("Port %s %s: the web page uses port %s instead", port, why, fallback)
            self.low_ports_denied |= e.errno == errno.EACCES
            port = fallback
            server = await asyncio.start_server(self._handle, self.host, port, ssl=ctx)
        self._servers.append(server)
        port = server.sockets[0].getsockname()[1] if server.sockets else port   # port 0: the one given
        self.ports[scheme] = port
        default = {"http": 80, "https": 443}[scheme]
        log.info("Web UI on %s://%s%s/", scheme, self.host, "" if port == default else f":{port}")

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, v in
                       (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
            length = int(headers.get("content-length", 0) or 0)
            body = await reader.readexactly(length) if length else b""
            path = target.split("?", 1)[0]
            status, ctype, payload = await self._route(method, path, body)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError,
                ConnectionError, ssl.SSLError, ValueError):
            writer.close()
            return
        except Exception as e:
            log.exception("web handler error")
            status, ctype, payload = 500, "application/json", json.dumps({"error": str(e)}).encode()
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 500: "Server Error"}.get(status, "")
        # The planetarium's engine and sky data don't change while running: let the phone
        # keep them, so the page opens quickly on the box's slow Wi-Fi.
        cache = "max-age=86400" if status == 200 and path.startswith("/sky/") else "no-store"
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\n"
                     f"Content-Length: {len(payload)}\r\nCache-Control: {cache}\r\n"
                     f"Connection: close\r\n\r\n".encode() + payload)
        try:
            await writer.drain()
        except (ConnectionError, ssl.SSLError):
            pass  # phone locked its screen / dropped Wi-Fi mid-request
        finally:
            writer.close()

    async def _route(self, method: str, path: str, body: bytes):
        # The box's address opens the planetarium, the page people use most; the control page
        # is /control. Without the planetarium installed, the address opens the control page.
        if method == "GET" and path == "/":
            page = SKY_PAGE if self._engine_installed() else PAGE
            return 200, "text/html; charset=utf-8", page.read_bytes()
        if method == "GET" and path in ("/control", "/index.html"):
            return 200, "text/html; charset=utf-8", PAGE.read_bytes()
        if method == "GET" and path in ("/config", "/config.html"):
            return 200, "text/html; charset=utf-8", CONFIG_PAGE.read_bytes()
        if method == "GET" and path in SHARED_FILES:
            return 200, SHARED_FILES[path], (PAGE.parent / path[1:]).read_bytes()
        if method == "GET" and path in ("/sky", "/sky.html"):
            return 200, "text/html; charset=utf-8", SKY_PAGE.read_bytes()
        if method == "GET" and path.startswith("/sky/"):
            return self._sky_file(path[5:])
        if method == "GET" and path == "/api/sky":
            return _json(self._sky_info())
        if method == "GET" and path == "/api/config":
            if self.store is None:
                return 404, "text/plain", b"no settings store"
            return _json(self._describe())
        if method == "GET" and path == "/api/status":
            st = self.ctl.status()
            st["indi"] = {"connected": self.indi.connected, "devices": self.indi.devices(),
                          "mount": self.ctl.mount.device, "camera": self.ctl.camera.device,
                          "messages": self.indi.messages[-10:]}
            if self.drivers is not None:
                st["indi"]["camera_driver"] = self.drivers.status()
            st["web"] = self.ports
            return _json(st)
        if method == "GET" and path == "/preview.jpg":
            if self.preview_path.exists():
                return 200, "image/jpeg", self.preview_path.read_bytes()
            return 404, "text/plain", b"no preview yet"
        if method != "POST" or not path.startswith("/api/"):
            return 404, "text/plain", b"not found"

        try:
            return await self._action(path[5:], json.loads(body or b"{}"))
        except (ValueError, KeyError) as e:
            return _json({"ok": False, "error": f"bad request: {e}"}, 400)

    async def _action(self, action: str, args: dict):
        err = None
        if action in SETTINGS_ACTIONS:
            if not isinstance(args, dict):
                return _json({"ok": False, "error": "bad request: a JSON object expected"}, 400)
            try:
                return self._settings(action, args)
            except (ValueError, OSError) as e:
                return _json({"ok": False, "error": str(e)}, 400)
        if action == "goto":
            ra, dec = _coords(args)
            err = self.ctl.goto(ra, dec, label=args.get("label", MANUAL_TARGET))
        elif action == "center":
            err = self.ctl.center()
        elif action == "focus":
            exp = args.get("exposure_s")
            err = self.ctl.focus(None if exp in (None, "") else float(exp))
            if err is None:      # which task is the loop: the page shows it running while it's current
                return _json({"ok": True, "error": None, "task": self.ctl.task_id})
        elif action == "stop":
            task = args.get("task")   # only stop that task, if given (see Controller.stop)
            await self.ctl.stop(None if task in (None, "") else int(task))
        elif action == "solve":
            self.ctl.solve_here()
        elif action == "align":
            err = self.ctl.align(str(args.get("method") or "") or None)
        elif action == "sync":
            err = await self._sync(*_coords(args))
        elif action == "calibrate":
            ref = _coords(args) if args.get("ra") else None
            err = self.ctl.calibrate(ref, args.get("label", ""))
        elif action == "joystick":
            res = await self.ctl.joystick(float(args.get("x", 0)), float(args.get("y", 0)),
                                          args.get("top") or None)
            return _json(res, 200 if res["ok"] else 400)
        elif action == "unpark":
            err = await self.ctl.unpark()
        elif action == "abort":
            await self.ctl.abort()
        elif action == "clear-offsets":
            self.ctl.clear_offsets()
        elif action == "clear-calibration":
            self.ctl.clear_calibration()
        elif action == "site-time":
            return _json({"ok": True, "error": None, **await self._site_time(args)})
        else:
            return 404, "text/plain", b"unknown action"
        return _json({"ok": err is None, "error": err}, 200 if err is None else 400)

    async def _site_time(self, args: dict) -> dict:
        """A phone's clock and location: the sky page sends them when it opens and when the
        phone has a new location. The box takes what it needs (Standalone.phone_site_time)."""
        utc_ms = float(args["utc_ms"])
        offset_h = float(args.get("utc_offset_h") or 0)
        # 2001 to 2286 (13-digit milliseconds), and real time zones
        if not (math.isfinite(utc_ms) and 1e12 <= utc_ms < 1e13 and -14 <= offset_h <= 14):
            raise ValueError("utc_ms or utc_offset_h out of range")
        lat = lon = None
        if args.get("lat") is not None and args.get("lon") is not None:
            lat, lon = float(args["lat"]), float(args["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 360):
                raise ValueError("lat or lon out of range")
        if self.standalone is None:
            return {"time": "off", "site": "off"}
        return await self.standalone.phone_site_time(
            datetime.fromtimestamp(utc_ms / 1000, timezone.utc), offset_h, lat, lon)

    async def _sync(self, ra: float, dec: float) -> str | None:
        """The planetarium's Sync: what the app's Sync does (the main scope is centered on
        ra, dec JNow), including the calibration solve unless lx200.sync_calibrates is off."""
        pos = self.ctl.mount.position()
        if pos is None or pos[0] is None:
            return "Mount not connected"
        if self.ctl.mount.position_unset():
            return "the mount reports no position: align it, or press Solve here"
        self.ctl.sync_to(ra, dec)
        await self.ctl.app_sync(ra, dec)
        return None

    def _sky_info(self) -> dict:
        """What the planetarium page needs besides /api/status."""
        cfg = self.ctl.cfg.get("planetarium", {})
        engine = self._engine_installed()
        return {"engine": engine,
                "skydata": engine and (self.sky_dir / "skydata").is_dir(),
                **scope_overlay(self.ctl.cfg),
                "dss": self._dss_source(cfg),
                "guide_fov": bool(cfg.get("guide_fov", True)),
                "min_altitude_deg": self.ctl.cfg["mount"].get("min_altitude_deg")}

    def _engine_installed(self) -> bool:
        return self.sky_dir is not None and all((self.sky_dir / f).is_file() for f in ENGINE_FILES)

    def _dss_source(self, cfg: dict) -> str | None:
        """Where the page loads sky photos from: the box's copy, else online, else nowhere."""
        if self.sky_dir is not None and (self.sky_dir / "skydata/surveys/dss/properties").is_file():
            return "/sky/skydata/surveys/dss"
        url = cfg.get("dss_url")
        return url if isinstance(url, str) and url.startswith(("https://", "http://")) else None

    def _sky_file(self, rel: str):
        """A file of the planetarium (engine or sky data), never one outside its directory."""
        if self.sky_dir is None or not rel or "\\" in rel or "\0" in rel:
            return 404, "text/plain", b"not found"
        root = self.sky_dir.resolve()
        try:
            f = (root / rel).resolve()
        except (OSError, RuntimeError):
            return 404, "text/plain", b"not found"
        if root not in f.parents or not f.is_file():
            return 404, "text/plain", b"not found"
        return 200, SKY_TYPES.get(f.suffix.lower(), "application/octet-stream"), f.read_bytes()

    def _settings(self, action: str, args: dict):
        """The settings page's actions. None of them moves anything."""
        if self.store is None:
            return 404, "text/plain", b"no settings store"
        res: dict = {"ok": True}
        if action == "config":
            self.store.save(args.get("values") or {})
            if args.get("restart"):
                res["restart"] = self._restart()
        elif action == "profile-save":
            self.store.save_profile(args.get("name"), args.get("values") or {})
        elif action == "profile-load":
            res["values"] = self.store.profile_values(args.get("name"))
        elif action == "profile-activate":
            self.store.activate(args.get("name"))
            if args.get("restart"):
                res["restart"] = self._restart()
        elif action == "profile-delete":
            self.store.delete_profile(args.get("name"))
        elif action == "restart":
            res["restart"] = self._restart()
        if res.get("restart"):
            saved = "" if action == "restart" else "Saved, but not restarted: "
            return _json({"ok": False, "error": saved + res["restart"],
                          "config": self._describe()}, 400)
        res["config"] = self._describe()
        return _json(res)

    def _describe(self) -> dict:
        """The settings page's view (GET /api/config, and after every settings action, which
        the page takes as its new view), with the ports really listening and the fallbacks:
        it works out where it will be after a port change from them (waitForRestart): a low port
        it wasn't allowed this time (not one another program had) won't be allowed after either."""
        return self.store.describe() | {"listening": self.ports, "fallback_ports": FALLBACK_PORTS,
                                        "low_ports_denied": self.low_ports_denied}

    def _restart(self) -> str | None:
        """Restart soon (after this reply is sent); the reason not to, if there is one."""
        if self.restart is None:
            return "restarting isn't possible here: restart BorkedSight yourself"
        if self.ctl.busy or self.ctl.jogging:
            return f"busy ({self.ctl.state}): stop it before restarting"
        asyncio.get_running_loop().call_later(0.5, self.restart)
        return None


SETTINGS_ACTIONS = ("config", "profile-save", "profile-load", "profile-activate",
                    "profile-delete", "restart")


def scope_overlay(cfg: dict) -> dict:
    """The planetarium's cross and circles around the main scope, from the settings.

    An eyepiece's true field = its apparent field x its focal length / the scope's focal
    length (so without the scope's focal length, eyepieces draw nothing).
    """
    circles = []
    scope_fl = (cfg.get("main_scope") or {}).get("focal_length_mm")
    if scope_fl:
        for e in (cfg.get("main_scope") or {}).get("eyepieces") or []:
            fov = e["afov_deg"] * e["focal_length_mm"] / scope_fl * 60
            mag = scope_fl / e["focal_length_mm"]
            name = e.get("name") or f'{e["focal_length_mm"]:g} mm'
            circles.append({"diameter_arcmin": round(fov, 2), "label": f"{name} ({mag:.0f}x)"})
    pcfg = cfg.get("planetarium") or {}
    for d in pcfg.get("fov_circles_arcmin") or []:
        circles.append({"diameter_arcmin": d, "label": f"{d:g}′"})
    cross = pcfg.get("crosshair_arcmin") or max((c["diameter_arcmin"] for c in circles), default=30)
    return {"circles": circles, "crosshair_arcmin": cross}


def _coords(args: dict) -> tuple[float, float]:
    """RA/Dec from a request, as JNow. Accepts sexagesimal or decimal; epoch defaults to J2000."""
    ra = parse_sexagesimal(str(args["ra"]))
    dec = parse_sexagesimal(str(args["dec"]))
    if str(args.get("ra_unit", "hours")).startswith("deg"):
        ra /= 15.0
    if not 0.0 <= ra < 24.0:
        raise ValueError(f"RA {args['ra']!r} is outside 0-24 h")
    if not -90.0 <= dec <= 90.0:
        raise ValueError(f"Dec {args['dec']!r} is outside -90..+90 deg")
    if str(args.get("epoch", "j2000")).lower() == "j2000":
        return j2000_to_jnow(ra, dec)
    return ra, dec


def _json(obj, status: int = 200):
    return status, "application/json", json.dumps(obj).encode()
