#!/usr/bin/env python3
"""Write a Raspberry Pi Imager manifest (.rpi-imager-manifest) for a BorkedSight image.

Imager only offers its customisation settings (user, SSH, Wi-Fi) for images it knows
the first-boot format of. "Use custom" images get none, so we describe ours in a
manifest: double-click it to open it in Imager, then choose BorkedSight on the OS page.

  # For a release (CI): Imager downloads the image from the URL
  python3 make-manifest.py borkedsight.img.xz --url https://github.com/.../borkedsight.img.xz

  # For an image you've downloaded: Imager reads it from disk
  python3 make-manifest.py path/to/borkedsight.img.xz

Standard library only. Reading the image's uncompressed size and SHA-256 means
decompressing it, which takes a minute or two.
"""

import argparse
import datetime
import hashlib
import json
import lzma
import pathlib
import sys
import urllib.request

OFFICIAL_MANIFEST = "https://downloads.raspberrypi.com/os_list_imagingutility_v4.json"
# Imager's tags for 64-bit Raspberry Pi OS: Pi 3, Zero 2 W (both "pi3"), 4/400 and 5.
DEVICE_TAGS = ["pi5-64bit", "pi4-64bit", "pi3-64bit"]
REPO = "https://github.com/c4tachan/BorkedSight"
ICON = "https://raw.githubusercontent.com/c4tachan/BorkedSight/{ref}/deploy/image/icon.png"


def image_facts(path: pathlib.Path) -> tuple[int, str]:
    """Uncompressed size and SHA-256 of an .img.xz (Imager checks both after writing)."""
    sha, size = hashlib.sha256(), 0
    with lzma.open(path) as f:
        while chunk := f.read(4 << 20):
            sha.update(chunk)
            size += len(chunk)
    return size, sha.hexdigest()


def official_devices() -> list[dict]:
    """The board entries for our device tags, from Raspberry Pi's own manifest, so the
    device page looks as usual. Empty if it can't be fetched (Imager then skips it)."""
    try:
        req = urllib.request.Request(OFFICIAL_MANIFEST, headers={"User-Agent": "borkedsight-manifest"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
    except Exception as e:                       # noqa: BLE001 - optional extra
        print(f"warning: couldn't read Raspberry Pi's device list ({e}); leaving it out", file=sys.stderr)
        return []
    return [d for d in data.get("imager", {}).get("devices", [])
            if set(d.get("tags", [])) & set(DEVICE_TAGS)]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("image", type=pathlib.Path, help="the .img.xz")
    ap.add_argument("--url", help="where Imager downloads the image (default: the local file)")
    ap.add_argument("--version", default="", help="BorkedSight version shown in Imager, e.g. v0.1.0")
    ap.add_argument("--base", default="", help="the Raspberry Pi OS image it was built from")
    ap.add_argument("--icon-ref", default="main", help="git ref the icon URL points at")
    ap.add_argument("--release-date", default=datetime.date.today().isoformat())
    ap.add_argument("-o", "--output", type=pathlib.Path,
                    help="default: the image's name with .rpi-imager-manifest")
    args = ap.parse_args()

    image = args.image.resolve()
    if not image.is_file():
        sys.exit(f"no such image: {image}")
    output = args.output or image.with_name(image.name.removesuffix(".img.xz") + ".rpi-imager-manifest")
    print(f"Reading {image.name} ...")
    extract_size, extract_sha256 = image_facts(image)

    base = f" (built from {args.base})" if args.base else ""
    entry = {
        "name": f"BorkedSight {args.version}".strip(),
        "description": "Raspberry Pi OS Lite (64-bit) with BorkedSight, INDI and ASTAP ready to run"
                       f"{base}. For Raspberry Pi Zero 2 W, 3, 4 and 5.",
        "icon": ICON.format(ref=args.icon_ref),
        "url": args.url or image.as_uri(),
        "extract_size": extract_size,
        "extract_sha256": extract_sha256,
        "image_download_size": image.stat().st_size,
        "release_date": args.release_date,
        # Raspberry Pi OS Trixie takes Imager's settings through cloud-init.
        "init_format": "cloudinit-rpi",
        "devices": DEVICE_TAGS,
        "website": REPO,
    }
    manifest = {"os_list": [entry]}
    devices = official_devices()
    if devices:
        manifest["imager"] = {"devices": devices}
    output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {output}")
    print("Double-click it to open it in Raspberry Pi Imager, choose your board, then BorkedSight.")


if __name__ == "__main__":
    main()
