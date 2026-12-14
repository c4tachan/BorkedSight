"""Mount and camera wrappers over standard INDI properties."""

from __future__ import annotations

import asyncio
import logging

from .config import DRIVER_NAME
from .coords import separation_deg
from .indi import ALERT, BUSY, IndiClient, IndiError

log = logging.getLogger(__name__)


class DeviceError(RuntimeError):
    pass


# INDI DRIVER_INFO.DRIVER_INTERFACE bit flags (libindi basedevice.h)
TELESCOPE_INTERFACE = 1 << 0
CCD_INTERFACE = 1 << 1


def _has_interface(client: IndiClient, device: str, bit: int) -> bool:
    info = client.get(device, "DRIVER_INFO")
    try:
        return bool(int(float(info.elements.get("DRIVER_INTERFACE", "0"))) & bit) if info else False
    except ValueError:
        return False


def driver_of(client: IndiClient, device: str) -> str | None:
    """The program running a device (DRIVER_INFO.DRIVER_EXEC), e.g. "indi_asi_ccd". Some
    drivers give their full path (indi_pylibcamera), so only the file name."""
    info = client.get(device, "DRIVER_INFO")
    exe = (info.elements.get("DRIVER_EXEC") or "").strip() if info else ""
    return exe.replace("\\", "/").rsplit("/", 1)[-1] or None


def _pick_device(client: IndiClient, interface: int, required_prop: str, wanted: str | None, kind: str,
                 driver: str | None = None) -> str:
    # DRIVER_INFO is published even while a device is disconnected, unlike functional
    # properties such as CCD_EXPOSURE, which drivers delete on disconnect.
    candidates = sorted({d for d in client.devices() if _has_interface(client, d, interface)}
                        | set(client.devices_with(required_prop)))
    if driver:
        # Only that driver's devices (the Settings page's Camera choice)
        candidates = [d for d in candidates if driver_of(client, d) == driver]
        if not candidates:
            raise DeviceError(f"no {kind} from {driver} yet (is it plugged in?)")
    if wanted:
        exact = [d for d in candidates if d == wanted]
        if exact:
            return exact[0]
        partial = [d for d in candidates if wanted.lower() in d.lower()]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            raise DeviceError(f"{kind} name {wanted!r} matches several devices: {partial}")
        raise DeviceError(f"no {kind} matching {wanted!r}; INDI has: {candidates or client.devices()}")
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise DeviceError(f"no {kind} found on the INDI server (devices: {client.devices()})")
    raise DeviceError(f"several {kind}s found ({candidates}); set the device name in the config")


async def _ensure_connected(client: IndiClient, device: str, timeout: float = 30.0) -> None:
    prop = client.get(device, "CONNECTION")
    if prop and prop.elements.get("CONNECT"):
        return
    log.info("Connecting INDI device %s", device)
    gen0 = prop.generation if prop else -1

    def outcome():
        p = client.get(device, "CONNECTION")
        if p is None:
            return None
        if p.elements.get("CONNECT") and p.state != BUSY:
            return "connected"
        # A fresh Alert (not one left over from an earlier attempt) means the driver gave up,
        # e.g. EQMod with the mount unplugged: no point waiting out the timeout.
        if p.state == ALERT and p.generation > gen0:
            return "failed"
        return None

    await client.send_switch(device, "CONNECTION", "CONNECT")
    try:
        result = await client.wait_for(outcome, timeout)
    except asyncio.TimeoutError:
        raise DeviceError(f"{device} did not connect within {timeout:.0f} s") from None
    if result == "failed":
        raise DeviceError(f"{device} failed to connect (is it plugged in and powered?)")


class Mount:
    """Equatorial mount via INDI (EQMod and any standard INDI telescope driver)."""

    def __init__(self, client: IndiClient, cfg: dict):
        self.client = client
        self.cfg = cfg
        self.device: str | None = None

    def identify(self) -> str:
        """Find the mount's INDI device name without connecting it."""
        if self.device is None or self.device not in self.client.devices():
            self.device = _pick_device(self.client, TELESCOPE_INTERFACE, "EQUATORIAL_EOD_COORD",
                                       self.cfg.get("device"), "mount")
            log.info("Using mount %s", self.device)
        return self.device

    async def resolve(self) -> str:
        """Identify, connect if needed, and wait until the mount's properties exist."""
        self.identify()
        await _ensure_connected(self.client, self.device)
        try:
            await self.client.wait_for(lambda: self._prop("EQUATORIAL_EOD_COORD") is not None, 15)
        except asyncio.TimeoutError:
            raise DeviceError(f"{self.device} connected but has no EQUATORIAL_EOD_COORD") from None
        return self.device

    def _prop(self, name: str):
        return self.client.get(self.device, name) if self.device else None

    def is_connected(self) -> bool:
        p = self._prop("CONNECTION")
        return bool(p and p.elements.get("CONNECT"))

    def disconnected_by_client(self) -> bool:
        """Switched off through CONNECTION by some client (Ekos, the INDI control panel)
        while the driver kept running. Not after a driver restart (a fresh definition, never
        updated) or a failed connection (Alert)."""
        p = self._prop("CONNECTION")
        return bool(p and not p.elements.get("CONNECT") and p.generation > 0 and p.state != ALERT)

    def reachable(self) -> bool:
        """Worth trying to set up: the INDI server is up."""
        return self.client.connected

    async def prepare(self, gps_device: str | None = None, unpark: bool = False) -> None:
        """Standalone setup, normally Ekos's job: follow the GPS, connect, unpark.

        The GPS comes first so location and time work even while the mount is off, and a
        GPS problem doesn't stop the mount being set up.
        """
        self.identify()
        if gps_device:
            try:
                await self.follow_gps(gps_device)
            except DeviceError as e:
                log.warning("No GPS: %s", e)
        await self.resolve()
        if unpark:
            await self._wait_for_park_state()
            await self.unpark()

    PARK_WAIT_S = 10.0      # for the driver to define TELESCOPE_PARK at all
    PARK_SETTLE_S = 2.0     # then for it to report the real park state

    async def _wait_for_park_state(self) -> None:
        """On connecting, drivers define TELESCOPE_PARK a little after the coordinates, holding
        a placeholder (whatever it was before, or neither switch on), then send the real state
        from their park data in an update (EQMod: ~40 ms later). Deciding on the placeholder
        would leave a parked mount parked."""
        try:
            await self.client.wait_for(lambda: self._prop("TELESCOPE_PARK") is not None, self.PARK_WAIT_S)
        except asyncio.TimeoutError:
            log.info("%s has no TELESCOPE_PARK: nothing to unpark", self.device)
            return
        try:
            await self.client.wait_for(
                lambda: (p := self._prop("TELESCOPE_PARK")) is None or p.generation > 0, self.PARK_SETTLE_S)
        except asyncio.TimeoutError:
            pass                # no update since it was defined: the definition is the real state

    async def follow_gps(self, gps: str) -> None:
        """Connect the INDI GPS driver and make the mount snoop its location and time."""
        if gps not in self.client.devices():
            raise DeviceError(f"GPS device {gps!r} not found on the INDI server")
        await _ensure_connected(self.client, gps)
        p = self._prop("ACTIVE_DEVICES")
        if p is None or "ACTIVE_GPS" not in p.elements:
            log.warning("%s has no ACTIVE_DEVICES.ACTIVE_GPS; it can't follow %s", self.device, gps)
            return
        if p.elements.get("ACTIVE_GPS") != gps:
            log.info("Mount takes location and time from %s", gps)
            await self.client.send_text(self.device, "ACTIVE_DEVICES",
                                        {**{k: v or "" for k, v in p.elements.items()}, "ACTIVE_GPS": gps})

    def parked(self) -> bool | None:
        """True/False from TELESCOPE_PARK; None if disconnected or the driver can't park."""
        p = self._prop("TELESCOPE_PARK")
        return None if p is None or not self.is_connected() else bool(p.elements.get("PARK"))

    async def unpark(self) -> None:
        p = self._prop("TELESCOPE_PARK")
        if not p or not p.elements.get("PARK"):
            return
        log.info("Unparking %s", self.device)
        await self.client.send_switch(self.device, "TELESCOPE_PARK", "UNPARK")
        try:
            await self.client.wait_for(lambda: not self._prop("TELESCOPE_PARK").elements.get("PARK")
                                       and self._prop("TELESCOPE_PARK").state != BUSY, 30)
        except asyncio.TimeoutError:
            raise DeviceError(f"{self.device} did not unpark") from None

    async def set_site(self, lat: float, lon_east: float) -> bool:
        """Send the observing site; False if the mount has no GEOGRAPHIC_COORD (yet)."""
        p = self._prop("GEOGRAPHIC_COORD")
        if not p:
            return False
        values = {"LAT": lat, "LONG": lon_east % 360.0}
        if p.elements.get("ELEV") is not None:
            values["ELEV"] = p.elements["ELEV"]
        log.info("Mount site: lat %+.4f, long %.4f E", lat, lon_east % 360.0)
        await self.client.send_number(self.device, "GEOGRAPHIC_COORD", values)
        return True

    async def set_time(self, utc, offset_h: float) -> bool:
        """Send UTC date/time (a datetime) and the local offset (hours east of UTC)."""
        if not self._prop("TIME_UTC"):
            return False
        stamp = utc.strftime("%Y-%m-%dT%H:%M:%S")
        log.info("Mount time: %s UTC (offset %+.2f h)", stamp, offset_h)
        await self.client.send_text(self.device, "TIME_UTC", {"UTC": stamp, "OFFSET": f"{offset_h:.2f}"})
        return True

    def position(self) -> tuple[float, float] | None:
        """Mount's own belief of where it points, JNow (RA h, Dec deg)."""
        p = self._prop("EQUATORIAL_EOD_COORD")
        if not p:
            return None
        return p.elements.get("RA"), p.elements.get("DEC")

    def position_unset(self) -> bool:
        """Connected, but reporting exactly RA 0, Dec 0: an Autostar that hasn't been aligned
        (or finished starting up) can do this, and it's no use as a position."""
        pos = self.position()
        return self.is_connected() and pos is not None and pos[0] == 0.0 and pos[1] == 0.0

    def is_altaz(self) -> bool:
        kind = str(self.cfg.get("type") or "auto").lower()
        if kind != "auto":
            return kind.startswith("alt")
        p = self._prop("Alignment")
        return bool(p and p.elements.get("AltAz"))

    def is_slewing(self) -> bool:
        p = self._prop("EQUATORIAL_EOD_COORD")
        return bool(p and p.state == BUSY)

    def pier_side(self) -> str | None:
        p = self._prop("TELESCOPE_PIER_SIDE")
        if not p:
            return None
        if p.elements.get("PIER_EAST"):
            return "east"
        if p.elements.get("PIER_WEST"):
            return "west"
        return None

    def site(self) -> tuple[float, float] | None:
        """(latitude, east longitude) in degrees, if the driver knows it."""
        p = self._prop("GEOGRAPHIC_COORD")
        if not p:
            return None
        lat, lon = p.elements.get("LAT"), p.elements.get("LONG")
        if lat is None or lon is None:
            return None
        return lat, (lon + 180.0) % 360.0 - 180.0

    async def _set_coord_mode(self, mode: str) -> None:
        p = self._prop("ON_COORD_SET")
        if p is None:
            raise DeviceError("mount has no ON_COORD_SET property")
        if mode not in p.elements:
            raise DeviceError(f"mount does not support {mode} in ON_COORD_SET")
        if not p.elements.get(mode):
            await self.client.send_switch(self.device, "ON_COORD_SET", mode)
            await self.client.wait_for(lambda: p.elements.get(mode) and p.state != BUSY, 10)

    async def _send_coords(self, ra_h: float, dec: float, timeout: float, expect_motion: bool = True) -> None:
        p = self._prop("EQUATORIAL_EOD_COORD")
        gen0 = p.generation
        seen_busy = False
        loop = asyncio.get_running_loop()
        grace_until = loop.time() + float(self.cfg.get("slew_start_grace_s", 3.0))

        def finished():
            # Position updates stream in constantly, so an "Ok" may be a stale periodic
            # update sent before the driver even started our slew - and centering moves are
            # tiny, so "already close to target" proves nothing. Require that the slew was
            # seen to start; only drivers that never report Busy fall back to the grace timer.
            nonlocal seen_busy
            if p.generation <= gen0:
                return False
            if p.state == BUSY:
                seen_busy = True
                return False
            if p.state == ALERT or seen_busy:
                return True
            if not expect_motion:
                # A sync never goes Busy. Drivers process commands in order, so returning on
                # a stale Ok is harmless: anything we send next is handled after the sync.
                return True
            if loop.time() < grace_until:
                return False
            pos = (p.elements.get("RA"), p.elements.get("DEC"))
            return separation_deg(pos[0], pos[1], ra_h, dec) < 0.05

        await self.client.send_number(self.device, "EQUATORIAL_EOD_COORD", {"RA": ra_h, "DEC": dec})
        try:
            await self.client.wait_for(finished, timeout)
        except asyncio.TimeoutError:
            raise DeviceError(f"mount did not finish within {timeout:.0f} s") from None
        if p.state == ALERT:
            raise DeviceError("mount reported an error (Alert) - check limits / park state")

    async def goto(self, ra_h: float, dec: float) -> None:
        await self.resolve()
        mode = "TRACK" if "TRACK" in (self._prop("ON_COORD_SET").elements or {}) else "SLEW"
        await self._set_coord_mode(mode)
        log.info("Mount goto RA %.5fh Dec %+.4f", ra_h, dec)
        await self._send_coords(ra_h, dec, float(self.cfg.get("slew_timeout_s", 300)))

    async def sync(self, ra_h: float, dec: float) -> None:
        await self.resolve()
        await self._set_coord_mode("SYNC")
        try:
            log.info("Mount sync RA %.5fh Dec %+.4f", ra_h, dec)
            await self._send_coords(ra_h, dec, 20, expect_motion=False)
        finally:
            await self._set_coord_mode("TRACK" if "TRACK" in self._prop("ON_COORD_SET").elements else "SLEW")

    async def abort(self) -> None:
        if self._prop("TELESCOPE_ABORT_MOTION"):
            await self.client.send_switch(self.device, "TELESCOPE_ABORT_MOTION", "ABORT")

    async def set_tracking(self, on: bool) -> None:
        if self._prop("TELESCOPE_TRACK_STATE"):
            await self.client.send_switch(self.device, "TELESCOPE_TRACK_STATE", "TRACK_ON" if on else "TRACK_OFF")

    async def move(self, direction: str, start: bool) -> None:
        """direction in n/s/e/w; start=False stops motion on that axis."""
        prop, elem = {"n": ("TELESCOPE_MOTION_NS", "MOTION_NORTH"),
                      "s": ("TELESCOPE_MOTION_NS", "MOTION_SOUTH"),
                      "e": ("TELESCOPE_MOTION_WE", "MOTION_EAST"),
                      "w": ("TELESCOPE_MOTION_WE", "MOTION_WEST")}[direction]
        if not self._prop(prop):
            return
        await self.client.send_switch(self.device, prop, {elem: start} if start else
                                      {k: False for k in self._prop(prop).element_order})

    def slew_rates(self) -> list[str]:
        """The driver's TELESCOPE_SLEW_RATE names, slowest first (EQMod: 1x .. 9x, SLEW_MAX, ...)."""
        p = self._prop("TELESCOPE_SLEW_RATE")
        return list(p.element_order) if p else []

    async def set_slew_rate_name(self, name: str) -> None:
        if name in self.slew_rates():
            await self.client.send_switch(self.device, "TELESCOPE_SLEW_RATE", name)

    async def set_slew_rate(self, fraction: float) -> None:
        """fraction 0 (slowest) .. 1 (fastest), mapped onto the driver's TELESCOPE_SLEW_RATE list."""
        p = self._prop("TELESCOPE_SLEW_RATE")
        if not p or not p.element_order:
            return
        idx = round(fraction * (len(p.element_order) - 1))
        await self.client.send_switch(self.device, "TELESCOPE_SLEW_RATE", p.element_order[idx])


class Camera:
    """Guide camera via the standard INDI CCD interface."""

    def __init__(self, client: IndiClient, cfg: dict):
        self.client = client
        self.cfg = cfg
        self.device: str | None = None
        self._prepared_for = None   # the CCD_EXPOSURE Property object we configured
        self._ours_running = False  # an exposure we started may still be running in the driver

    def identify(self) -> str:
        """Find the camera's INDI device name without connecting it."""
        driver = self.cfg.get("driver")
        if driver and not (isinstance(driver, str) and DRIVER_NAME.fullmatch(driver)):
            raise DeviceError(f"camera.driver {driver!r} isn't an INDI driver's name (indi_...): "
                              f"choose the camera on the Settings page")
        if self.device is None or self.device not in self.client.devices():
            self.device = _pick_device(self.client, CCD_INTERFACE, "CCD_EXPOSURE",
                                       self.cfg.get("device"), "camera", self.cfg.get("driver"))
            if self.cfg.get("device") or self.cfg.get("driver"):
                log.info("Using camera %s", self.device)
            else:
                # Maybe not the guide camera: the imaging camera, with the guide one unplugged
                log.warning("Using camera %s, the only one on the INDI server: choose the camera "
                            "on the Settings page (or set camera.device) to be sure", self.device)
        return self.device

    async def resolve(self) -> str:
        self.identify()
        await _ensure_connected(self.client, self.device)
        try:
            await self.client.wait_for(lambda: self._prop("CCD_EXPOSURE") is not None
                                       and self._prop("CCD1") is not None, 15)
        except asyncio.TimeoutError:
            raise DeviceError(f"{self.device} connected but has no CCD_EXPOSURE/CCD1") from None
        # Re-apply settings whenever the driver (re)defined its properties: after a
        # reconnect, or after indiserver restarted a crashed driver.
        if self._prepared_for is not self._prop("CCD_EXPOSURE"):
            await self._prepare()
        return self.device

    def _prop(self, name: str):
        return self.client.get(self.device, name) if self.device else None

    async def _prepare(self) -> None:
        dev = self.device
        log.info("Configuring camera %s", dev)
        await self.client.enable_blob(dev, "CCD1", "Also")
        up = self._prop("UPLOAD_MODE")
        if up and up.elements.get("UPLOAD_LOCAL"):
            await self.client.send_switch(dev, "UPLOAD_MODE", "UPLOAD_CLIENT")
        ft = self._prop("CCD_FRAME_TYPE")
        if ft and not ft.elements.get("FRAME_LIGHT"):
            await self.client.send_switch(dev, "CCD_FRAME_TYPE", "FRAME_LIGHT")
        binning = int(self.cfg.get("binning", 1))
        if self._prop("CCD_BINNING"):
            await self.client.send_number(dev, "CCD_BINNING", {"HOR_BIN": binning, "VER_BIN": binning})
        # Free-form extras, e.g. {"CCD_CONTROLS": {"Gain": 30}}
        for prop_name, values in (self.cfg.get("numbers") or {}).items():
            if self._prop(prop_name):
                await self.client.send_number(dev, prop_name, values)
            else:
                log.warning("Camera has no number property %s (skipped)", prop_name)
        for prop_name, on in (self.cfg.get("switches") or {}).items():
            if self._prop(prop_name):
                await self.client.send_switch(dev, prop_name, on)
            else:
                log.warning("Camera has no switch property %s (skipped)", prop_name)
        self._prepared_for = self._prop("CCD_EXPOSURE")

    async def expose(self, seconds: float | None = None) -> bytes:
        """Take one frame and return the FITS bytes, recovering from stuck exposures."""
        seconds = float(seconds or self.cfg.get("exposure_s", 2.0))
        retries = int(self.cfg.get("retries", 2))
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                await self.resolve()
                return await self._expose_once(seconds)
            except (DeviceError, IndiError, asyncio.TimeoutError) as e:
                last_err = e
                log.warning("Exposure attempt %d failed: %s", attempt + 1, e)
                await self._abort_quietly()
                if attempt >= 1:
                    await self.reconnect()
        raise DeviceError(f"camera failed after {retries + 1} attempts: {last_err}")

    async def _expose_once(self, seconds: float) -> bytes:
        dev = self.device
        exp = self._prop("CCD_EXPOSURE")
        blob = self._prop("CCD1")
        if exp.state == BUSY and self._ours_running:
            # Our own leftover (e.g. a cancelled focus frame): no point waiting for it. Some
            # drivers keep reporting Busy after an abort, so carry on either way.
            log.info("Camera still busy with our previous exposure - aborting it")
            await self._abort_quietly()
        elif exp.state == BUSY:
            # Either another client (guiding?) is exposing, or a previous exposure hung.
            log.info("Camera busy - waiting briefly")
            try:
                await self.client.wait_for(lambda: exp.state != BUSY,
                                           float(self.cfg.get("busy_wait_s", 10)))
            except asyncio.TimeoutError:
                log.warning("Camera still busy; aborting the stale exposure and continuing")
                await self._abort_quietly()
        gen0 = blob.generation
        self._ours_running = True
        await self.client.send_number(dev, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": seconds})
        timeout = seconds + float(self.cfg.get("timeout_margin_s", 20))

        def done():
            if blob.generation > gen0:
                return "blob"
            if exp.state == ALERT:
                return "alert"
            if self._prop("CCD1") is not blob:
                return "gone"   # driver disconnected or crashed and is being restarted
            return None

        try:
            result = await self.client.wait_for(done, timeout)
        except asyncio.CancelledError:
            # The user stopped us (Stop / a new command): don't leave the exposure running,
            # or the next command finds the camera busy. Only ever aborts our own exposure.
            await self._abort_quietly()
            self._ours_running = exp.state == BUSY
            raise
        except asyncio.TimeoutError:
            raise DeviceError(f"no image within {timeout:.0f} s") from None
        self._ours_running = False
        if result == "alert":
            raise DeviceError("camera reported an exposure error (Alert)")
        if result == "gone":
            await asyncio.sleep(3)   # give indiserver a moment to restart the driver
            raise DeviceError("camera driver went away during the exposure")
        value = blob.elements.get("CCD1")
        if value is None or not value.data:
            raise DeviceError("camera sent an empty image")
        if "fits" not in value.format.lower():
            raise DeviceError(f"camera sent {value.format!r}, expected FITS (set the driver to FITS)")
        return value.data

    async def _abort_quietly(self) -> None:
        try:
            if self._prop("CCD_ABORT_EXPOSURE"):
                await self.client.send_switch(self.device, "CCD_ABORT_EXPOSURE", "ABORT")
                await asyncio.sleep(1)
        except Exception as e:
            log.debug("abort failed: %s", e)

    async def reconnect(self) -> None:
        """Power-cycle the driver connection; clears most stuck-SDK states."""
        if not self.device:
            return
        log.warning("Reconnecting camera %s", self.device)
        try:
            await self.client.send_switch(self.device, "CONNECTION", "DISCONNECT")
            await self.client.wait_for(
                lambda: (p := self._prop("CONNECTION")) is not None and p.elements.get("DISCONNECT")
                and p.state != BUSY, 15)
        except Exception as e:
            log.warning("disconnect did not complete cleanly: %s", e)
        await asyncio.sleep(2)
        self._prepared_for = None
        try:
            await self.resolve()
        except Exception as e:
            log.warning("camera reconnect failed: %s", e)
