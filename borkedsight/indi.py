"""A small asyncio INDI client (protocol 1.7: XML over TCP, usually port 7624).

It keeps a mirror of every property the server defines, lets callers send new
values, and lets them wait on predicates over that mirror. BLOBs (images) are
decoded to bytes. The connection reconnects automatically.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import zlib
from dataclasses import dataclass, field
from typing import Callable
from xml.etree.ElementTree import XMLPullParser
from xml.sax.saxutils import escape, quoteattr

from .coords import parse_sexagesimal

log = logging.getLogger(__name__)

IDLE, OK, BUSY, ALERT = "Idle", "Ok", "Busy", "Alert"

_KIND_BY_TAG = {
    "Number": "number", "Switch": "switch", "Text": "text", "Light": "light", "BLOB": "blob",
}


@dataclass
class Blob:
    data: bytes
    format: str


@dataclass
class Property:
    device: str
    name: str
    kind: str
    state: str = IDLE
    perm: str = "rw"
    rule: str | None = None
    label: str = ""
    group: str = ""
    elements: dict = field(default_factory=dict)
    element_order: list = field(default_factory=list)
    generation: int = 0  # bumped every time the server updates this property

    def __getitem__(self, element: str):
        return self.elements[element]

    def on_switches(self) -> list[str]:
        return [k for k, v in self.elements.items() if v is True]


class IndiError(RuntimeError):
    pass


class IndiClient:
    def __init__(self, host: str = "localhost", port: int = 7624):
        self.host, self.port = host, port
        self.properties: dict[tuple[str, str], Property] = {}
        self.connected = False
        self.connections = 0    # connections so far: a new one may be a restarted INDI server
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._changed = asyncio.Condition()
        self._blob_modes: dict[tuple[str, str | None], str] = {}
        self._listeners: list[Callable[[str, Property], None]] = []
        self._task: asyncio.Task | None = None
        self.messages: list[str] = []

    # ------------------------------------------------------------------ public

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="indi-client")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def add_listener(self, fn: Callable[[str, Property], None]) -> None:
        """fn(event, prop) where event is 'def', 'set' or 'del'."""
        self._listeners.append(fn)

    def get(self, device: str, name: str) -> Property | None:
        return self.properties.get((device, name))

    def devices(self) -> list[str]:
        return sorted({d for d, _ in self.properties})

    def devices_with(self, prop_name: str) -> list[str]:
        return sorted(d for d, n in self.properties if n == prop_name)

    async def wait_for(self, predicate: Callable[[], object], timeout: float | None):
        """Wait until predicate() is truthy (re-evaluated on every property change)."""
        async def _wait():
            async with self._changed:
                while True:
                    result = predicate()
                    if result:
                        return result
                    await self._changed.wait()
        return await asyncio.wait_for(_wait(), timeout)

    async def send_number(self, device: str, name: str, values: dict[str, float]) -> None:
        body = "".join(f"<oneNumber name={quoteattr(k)}>{float(v):.10g}</oneNumber>" for k, v in values.items())
        await self._send_new("Number", device, name, body)

    async def send_switch(self, device: str, name: str, on: str | list[str] | dict[str, bool]) -> None:
        if isinstance(on, str):
            on = [on]
        if isinstance(on, list):
            prop = self.get(device, name)
            if prop and prop.rule in ("OneOfMany", "AtMostOne"):
                on = {k: (k in on) for k in prop.element_order}
            else:
                on = {k: True for k in on}
        body = "".join(f"<oneSwitch name={quoteattr(k)}>{'On' if v else 'Off'}</oneSwitch>" for k, v in on.items())
        await self._send_new("Switch", device, name, body)

    async def send_text(self, device: str, name: str, values: dict[str, str]) -> None:
        body = "".join(f"<oneText name={quoteattr(k)}>{escape(str(v))}</oneText>" for k, v in values.items())
        await self._send_new("Text", device, name, body)

    async def enable_blob(self, device: str, name: str | None = None, mode: str = "Also") -> None:
        self._blob_modes[(device, name)] = mode
        await self._send_raw(self._blob_xml(device, name, mode))

    # ---------------------------------------------------------------- internals

    @staticmethod
    def _blob_xml(device: str, name: str | None, mode: str) -> str:
        name_attr = f" name={quoteattr(name)}" if name else ""
        return f"<enableBLOB device={quoteattr(device)}{name_attr}>{mode}</enableBLOB>\n"

    async def _send_new(self, tag: str, device: str, name: str, body: str) -> None:
        prop = self.get(device, name)
        if prop is not None:
            # Like other INDI clients: mark busy locally so waiters do not see a stale Ok.
            prop.state = BUSY
        xml = f"<new{tag}Vector device={quoteattr(device)} name={quoteattr(name)}>{body}</new{tag}Vector>\n"
        await self._send_raw(xml)

    async def _send_raw(self, xml: str) -> None:
        if not self._writer:
            raise IndiError("not connected to INDI server")
        async with self._write_lock:
            log.debug("INDI >> %s", xml.strip()[:300])
            self._writer.write(xml.encode())
            await self._writer.drain()

    async def _run(self) -> None:
        while True:
            try:
                reader, writer = await asyncio.open_connection(self.host, self.port, limit=2 ** 24)
            except OSError as e:
                log.warning("INDI server %s:%s unavailable (%s); retrying in 5 s", self.host, self.port, e)
                await asyncio.sleep(5)
                continue
            log.info("Connected to INDI server %s:%s", self.host, self.port)
            self._writer = writer
            self.connected = True
            self.connections += 1
            await self._notify()        # for wait_for(connected): a server without drivers sends nothing
            try:
                await self._send_raw('<getProperties version="1.7"/>\n')
                for (device, name), mode in self._blob_modes.items():
                    await self._send_raw(self._blob_xml(device, name, mode))
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError) as e:
                log.warning("INDI connection lost: %s", e)
            except Exception:
                log.exception("INDI reader crashed")
            finally:
                self.connected = False
                self._writer = None
                writer.close()
                self.properties.clear()
                await self._notify()
            await asyncio.sleep(3)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        feeder = IndiStreamParser(self._handle)
        while True:
            chunk = await reader.read(1 << 16)
            if not chunk:
                raise OSError("server closed connection")
            if feeder.feed(chunk):
                await self._notify()

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    def _emit(self, event: str, prop: Property) -> None:
        for fn in self._listeners:
            try:
                fn(event, prop)
            except Exception:
                log.exception("INDI listener failed")

    def _handle(self, elem) -> None:
        tag = elem.tag
        a = elem.attrib
        device = a.get("device", "")
        if tag.startswith("def") and tag.endswith("Vector"):
            kind = _KIND_BY_TAG.get(tag[3:-6])
            if not kind:
                return
            prop = Property(device, a.get("name", ""), kind, a.get("state", IDLE), a.get("perm", "rw"),
                            a.get("rule"), a.get("label", ""), a.get("group", ""))
            for child in elem:
                ename = child.attrib.get("name", "")
                prop.element_order.append(ename)
                prop.elements[ename] = _element_value(kind, child) if kind != "blob" else None
            self.properties[(device, prop.name)] = prop
            self._emit("def", prop)
        elif tag.startswith("set") and tag.endswith("Vector"):
            prop = self.get(device, a.get("name", ""))
            if prop is None:
                return
            if "state" in a:
                prop.state = a["state"]
            for child in elem:
                ename = child.attrib.get("name", "")
                if prop.kind == "blob":
                    prop.elements[ename] = _blob_value(child)
                else:
                    prop.elements[ename] = _element_value(prop.kind, child)
            prop.generation += 1
            self._emit("set", prop)
        elif tag == "delProperty":
            name = a.get("name")
            keys = [k for k in self.properties if k[0] == device and (name is None or k[1] == name)]
            for k in keys:
                self._emit("del", self.properties.pop(k))
        elif tag == "message":
            msg = a.get("message")
            if msg:
                line = f"{device or 'server'}: {msg}"
                self.messages = (self.messages + [line])[-50:]
                log.info("INDI %s", line)
        # A <message> can also be embedded via the 'message' attribute of any vector.
        if tag != "message" and a.get("message"):
            line = f"{device}: {a['message']}"
            self.messages = (self.messages + [line])[-50:]
            log.debug("INDI %s", line)


def _element_value(kind: str, child):
    text = (child.text or "").strip()
    if kind == "number":
        try:
            return float(text)
        except ValueError:
            try:
                return parse_sexagesimal(text)
            except ValueError:
                return float("nan")
    if kind == "switch":
        return text == "On"
    return text  # text and light


def _blob_value(child) -> Blob | None:
    fmt = child.attrib.get("format", "")
    text = child.text or ""
    if not text.strip():
        return None
    data = base64.b64decode("".join(text.split()))
    if fmt.endswith(".z"):
        data = zlib.decompress(data)
        fmt = fmt[:-2]
    return Blob(data, fmt)


class IndiStreamParser:
    """Turns a never-ending INDI XML stream into a sequence of top-level elements."""

    def __init__(self, handler: Callable):
        self._handler = handler
        self._parser = XMLPullParser(events=("start", "end"))
        self._parser.feed(b"<indistream>")
        self._depth = 0
        self._root = None

    def feed(self, data: bytes) -> bool:
        """Feed bytes; returns True if any complete element was handled."""
        self._parser.feed(data)
        # Expat >= 2.6 may defer re-parsing a partial token until "enough" new data arrives,
        # which would delay the last message of a burst (e.g. a finished image) indefinitely.
        flush = getattr(self._parser, "flush", None)
        if flush:
            flush()
        handled = False
        for event, elem in self._parser.read_events():
            if event == "start":
                if self._root is None:
                    self._root = elem
                self._depth += 1
            else:
                self._depth -= 1
                if self._depth == 1:
                    try:
                        self._handler(elem)
                    finally:
                        handled = True
                        self._root.remove(elem)
        return handled
