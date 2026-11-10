"""Entry point: python -m stellarmatium [-c config.json]"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from pathlib import Path

from . import __version__
from .centering import Controller
from .config import load_config
from .devices import Camera, Mount
from .indi import IndiClient
from .lx200 import Lx200Server
from .preview import AVAILABLE as PREVIEW_AVAILABLE, Previewer
from .solver import make_solver
from .web import WebServer

log = logging.getLogger("stellarmatium")


async def run(cfg: dict) -> None:
    data_dir = Path(cfg["data_dir"])
    data_dir.mkdir(parents=True, exist_ok=True)

    indi = IndiClient(cfg["indi"]["host"], int(cfg["indi"]["port"]))
    mount = Mount(indi, cfg["mount"])
    camera = Camera(indi, cfg["camera"])
    solver = make_solver(cfg["solver"], cfg["optics"])
    preview_path = data_dir / "preview.jpg"
    previewer = Previewer(preview_path) if PREVIEW_AVAILABLE else None
    ctl = Controller(mount, camera, solver, cfg, data_dir, previewer)

    indi.start()
    await Lx200Server(ctl, cfg["lx200"]["host"], int(cfg["lx200"]["port"]), cfg["lx200"]["epoch"]).start()
    await WebServer(ctl, indi, cfg["web"]["host"], int(cfg["web"]["port"]), preview_path).start()
    if not PREVIEW_AVAILABLE:
        log.info("numpy/Pillow not installed: web preview disabled")

    # Identify devices in the background so the servers come up even before INDI does.
    # This never *connects* anything: StellarMate's profile (or the user) does that, and
    # we don't want to keep poking EQMod while the mount is powered off.
    async def discover():
        last = {}
        while True:
            for name, dev in (("mount", mount), ("camera", camera)):
                try:
                    msg = f"found {dev.identify()}" if indi.connected else "INDI server not connected"
                except Exception as e:
                    msg = str(e)
                if last.get(name) != msg:
                    log.info("Device discovery (%s): %s", name, msg)
                    last[name] = msg
            await asyncio.sleep(5)

    discovery = asyncio.create_task(discover())  # keep a reference so it isn't garbage-collected

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows
    await stop.wait()
    discovery.cancel()
    await indi.stop()


def main() -> None:
    ap = argparse.ArgumentParser(prog="stellarmatium", description=__doc__)
    ap.add_argument("-c", "--config", help="JSON config file (see config.example.json)")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging (incl. LX200/INDI traffic)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    log.info("StellarMatium %s starting", __version__)
    try:
        asyncio.run(run(load_config(args.config)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
