"""HTTPS for the web page: a self-signed certificate made on first start.

Browsers only let secure pages use the phone's compass and tilt sensors (the planetarium's
Motion button). Python can serve TLS, but it can't make a certificate, so the openssl
program does that, once; the certificate is kept in <data_dir>/tls. Phones warn about a
self-signed certificate the first time; that's expected.
"""

from __future__ import annotations

import logging
import os
import socket
import ssl
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

HOTSPOT_IP = "10.42.0.1"     # the Pi's own hotspot (deploy/pi/borkedsight-wifi)
DAYS = 825                   # the longest validity iPhones accept


def local_names() -> tuple[list[str], list[str]]:
    """(DNS names, IP addresses) the box is likely to be reached by."""
    host = socket.gethostname().split(".")[0] or "borkedsight"
    names = [host, host + ".local", host + ".lan", "localhost"]
    ips = ["127.0.0.1", HOTSPOT_IP]
    try:   # the address of the interface with the default route; nothing is sent
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    return list(dict.fromkeys(names)), list(dict.fromkeys(ips))


def make_self_signed(cert: Path, key: Path, openssl: str = "openssl") -> None:
    """Write a new self-signed certificate and its private key (readable by this user only)."""
    names, ips = local_names()
    san = ",".join([f"DNS:{n}" for n in names] + [f"IP:{i}" for i in ips])
    cert.parent.mkdir(parents=True, exist_ok=True)
    tmp_key = key.with_name(key.name + ".tmp")
    tmp_cert = cert.with_name(cert.name + ".tmp")
    old = os.umask(0o077)
    try:
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
                        "-days", str(DAYS), "-keyout", str(tmp_key), "-out", str(tmp_cert),
                        "-subj", f"/CN={names[0]}/O=BorkedSight",
                        "-addext", f"subjectAltName={san}",
                        "-addext", "extendedKeyUsage=serverAuth",
                        "-addext", "basicConstraints=critical,CA:FALSE"],
                       check=True, capture_output=True, timeout=120)
        os.replace(tmp_key, key)
        os.replace(tmp_cert, cert)
    finally:
        os.umask(old)
        for f in (tmp_key, tmp_cert):
            try:
                f.unlink()
            except OSError:
                pass
    log.info("Made a self-signed HTTPS certificate for %s", ", ".join(names + ips))


def server_context(web_cfg: dict, data_dir: Path) -> ssl.SSLContext | None:
    """The HTTPS context, or None (and a log line saying why) if HTTPS can't be served."""
    cert, key = web_cfg.get("cert_file"), web_cfg.get("key_file")
    if not cert or not key:
        cert, key = Path(data_dir) / "tls" / "cert.pem", Path(data_dir) / "tls" / "key.pem"
        if not (cert.is_file() and key.is_file()):
            try:
                make_self_signed(cert, key)
            except FileNotFoundError:
                log.warning("HTTPS off: the openssl program isn't installed, so no certificate "
                            "could be made (install openssl, or set web.cert_file and web.key_file)")
                return None
            except (OSError, subprocess.SubprocessError) as e:
                err = getattr(e, "stderr", b"") or b""
                log.warning("HTTPS off: making a certificate failed: %s %s", e,
                            err.decode(errors="replace").strip()[-300:])
                return None
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    try:
        ctx.load_cert_chain(Path(cert).expanduser(), Path(key).expanduser())
    except (OSError, ssl.SSLError) as e:
        log.warning("HTTPS off: can't load %s / %s: %s", cert, key, e)
        return None
    return ctx
