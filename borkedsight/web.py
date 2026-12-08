"""Tiny dependency-free HTTP server: status JSON, a few POST actions, and a control page."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from .coords import j2000_to_jnow, parse_sexagesimal

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("static") / "index.html"
CONFIG_PAGE = Path(__file__).with_name("static") / "config.html"


class WebServer:
    def __init__(self, controller, indi, host: str, port: int, preview_path: Path,
                 store=None, restart=None):
        self.ctl, self.indi, self.host, self.port = controller, indi, host, port
        self.preview_path = Path(preview_path)
        self.store = store          # profiles.ConfigStore: the settings page
        self.restart = restart      # called to restart BorkedSight with the saved settings

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        log.info("Web UI on http://%s:%s/", self.host, self.port)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, v in
                       (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
            length = int(headers.get("content-length", 0) or 0)
            body = await reader.readexactly(length) if length else b""
            status, ctype, payload = await self._route(method, target.split("?", 1)[0], body)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError,
                ConnectionError, ValueError):
            writer.close()
            return
        except Exception as e:
            log.exception("web handler error")
            status, ctype, payload = 500, "application/json", json.dumps({"error": str(e)}).encode()
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 500: "Server Error"}.get(status, "")
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\n"
                     f"Content-Length: {len(payload)}\r\nCache-Control: no-store\r\n"
                     f"Connection: close\r\n\r\n".encode() + payload)
        try:
            await writer.drain()
        except ConnectionError:
            pass  # phone locked its screen / dropped Wi-Fi mid-request
        finally:
            writer.close()

    async def _route(self, method: str, path: str, body: bytes):
        if method == "GET" and path in ("/", "/index.html"):
            return 200, "text/html; charset=utf-8", PAGE.read_bytes()
        if method == "GET" and path in ("/config", "/config.html"):
            return 200, "text/html; charset=utf-8", CONFIG_PAGE.read_bytes()
        if method == "GET" and path == "/api/config":
            if self.store is None:
                return 404, "text/plain", b"no settings store"
            return _json(self.store.describe())
        if method == "GET" and path == "/api/status":
            st = self.ctl.status()
            st["indi"] = {"connected": self.indi.connected, "devices": self.indi.devices(),
                          "mount": self.ctl.mount.device, "camera": self.ctl.camera.device,
                          "messages": self.indi.messages[-10:]}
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
            err = self.ctl.goto(ra, dec, label=args.get("label", "manual"))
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
        else:
            return 404, "text/plain", b"unknown action"
        return _json({"ok": err is None, "error": err}, 200 if err is None else 400)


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
                          "config": self.store.describe()}, 400)
        res["config"] = self.store.describe()
        return _json(res)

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


def _coords(args: dict) -> tuple[float, float]:
    """RA/Dec from a request, as JNow. Accepts sexagesimal or decimal; epoch defaults to J2000."""
    ra = parse_sexagesimal(str(args["ra"]))
    dec = parse_sexagesimal(str(args["dec"]))
    if str(args.get("ra_unit", "hours")).startswith("deg"):
        ra /= 15.0
    if str(args.get("epoch", "j2000")).lower() == "j2000":
        return j2000_to_jnow(ra, dec)
    return ra, dec


def _json(obj, status: int = 200):
    return status, "application/json", json.dumps(obj).encode()
