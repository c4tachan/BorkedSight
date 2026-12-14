"""The settings page's storage: the config file BorkedSight runs from, and saved profiles.

A profile is a whole saved configuration (one per telescope, say), kept as a JSON file in
<data_dir>/profiles. Activating one copies it into the config file; like any saved change,
it takes effect when BorkedSight restarts. Settings marked locked in config.FIELDS are never
changed from the web page: they always come from the config file as it is.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from pathlib import Path

from .config import (DEFAULTS, DRIVER_NAME, FIELD_BY_PATH, FIELDS, SECTIONS, _merge, check_value,
                     get_path, load_config, set_path)

_MISSING = object()
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.()-]{0,39}")
LOCKED = [f["path"] for f in FIELDS if f["locked"]]


def check_name(name) -> str:
    name = str(name or "").strip()
    if not _NAME.fullmatch(name) or name.lower().endswith(".json"):
        raise ValueError("profile names are 1-40 letters, digits, spaces and _ . ( ) -, "
                         "starting with a letter or digit")
    return name


def _effective(content: dict) -> dict:
    """Defaults merged with a file's content (data_dir left as written)."""
    return _merge(copy.deepcopy(DEFAULTS), copy.deepcopy(content))


def _read_json(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        content = json.load(f)
    if not isinstance(content, dict):
        raise ValueError(f"{path.name}: not a JSON object")
    return content


def _write_json(path: Path, content: dict) -> None:
    text = json.dumps(content, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:    # a whole new file, so a power cut can't leave half a config
        fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    except OSError:
        # The directory isn't ours (the Pi image's /opt/borkedsight), only the file is.
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class ConfigStore:
    def __init__(self, path: str | None, running: dict):
        self.path = Path(path) if path else None
        self.running = running                  # the configuration in use now
        self.profile_dir = Path(running["data_dir"]) / "profiles"
        # Tells the page a restart has happened: a new process has a new one.
        self.instance = f"{os.getpid()}-{time.time():.6f}"

    # ------------------------------------------------------------------ config file
    def read_file(self) -> dict:
        if self.path is None or not self.path.exists():
            return {}
        return _read_json(self.path)

    def writable(self) -> bool:
        if self.path is None:
            return False
        if self.path.exists():
            return os.access(self.path, os.W_OK)
        return os.access(self.path.parent, os.W_OK)

    def restart_needed(self) -> bool:
        """The config file says something other than what's running."""
        if self.path is None:
            return False
        try:
            return load_config(str(self.path)) != self.running
        except (OSError, ValueError):
            return True

    def build(self, values: dict, base: dict | None = None) -> dict:
        """New file content: `base` (the config file) with the page's values applied.

        Keys the file already has stay in it, others are only added when they differ from
        the default, and settings the page doesn't know about are kept as they are."""
        if not isinstance(values, dict):
            raise ValueError("values must be an object")
        base = self.read_file() if base is None else base
        out = copy.deepcopy(base)
        errors = []
        for path, value in values.items():
            field = FIELD_BY_PATH.get(path)
            if field is None:
                errors.append(f"unknown setting {path}")
                continue
            if field["locked"]:
                continue
            if field.get("file_values") and value == get_path(base, path, _MISSING):
                # Unchanged: a choice only the file can set (a camera driver the page's list
                # doesn't have) survives saving the page
                continue
            try:
                value = check_value(field, value)
            except ValueError as e:
                errors.append(str(e))
                continue
            if get_path(base, path, _MISSING) is _MISSING and value == get_path(DEFAULTS, path):
                continue
            set_path(out, path, value)
        if errors:
            raise ValueError("; ".join(errors))
        return out

    def _check_writable(self) -> None:
        if self.path is None:
            raise ValueError("BorkedSight was started without a config file (-c), so there's "
                             "nowhere to save settings")
        if not self.writable():
            raise ValueError(f"{self.path} can't be written by the user BorkedSight runs as")

    def save(self, values: dict) -> dict:
        self._check_writable()
        content = self.build(values)
        _write_json(self.path, content)
        return content

    # ------------------------------------------------------------------ profiles
    def _profile_path(self, name: str) -> Path:
        return self.profile_dir / f"{check_name(name)}.json"

    def profiles(self) -> list[str]:
        if not self.profile_dir.is_dir():
            return []
        return sorted((p.stem for p in self.profile_dir.glob("*.json")
                       if _NAME.fullmatch(p.stem)), key=str.lower)

    def read_profile(self, name: str) -> dict:
        path = self._profile_path(name)
        if not path.exists():
            raise ValueError(f"no profile named {name!r}")
        return _read_json(path)

    def save_profile(self, name: str, values: dict) -> None:
        _write_json(self._profile_path(name), self.build(values))

    def delete_profile(self, name: str) -> None:
        path = self._profile_path(name)
        if not path.exists():
            raise ValueError(f"no profile named {name!r}")
        path.unlink()

    def _with_locked(self, content: dict, current: dict) -> dict:
        """A profile's content with the locked settings taken from the config file."""
        out = copy.deepcopy(content)
        for path in LOCKED:
            *parents, last = path.split(".")
            node = out
            for k in parents:
                node = node.get(k) if isinstance(node, dict) else None
            if isinstance(node, dict):
                node.pop(last, None)
            value = get_path(current, path, _MISSING)
            if value is not _MISSING:
                set_path(out, path, value)
        return out

    def profile_values(self, name: str) -> dict:
        """A profile's settings, as the page's form shows them (checked first)."""
        eff = _effective(self._with_locked(self.read_profile(name), self.read_file()))
        values = {f["path"]: get_path(eff, f["path"]) for f in FIELDS}
        errors = []
        for f in FIELDS:
            # A camera driver the page's list doesn't have came from a config file (saving the
            # page keeps one unchanged): the profile keeps it too, if it's a driver's name
            v = values[f["path"]]
            if f.get("file_values") and isinstance(v, str) and DRIVER_NAME.fullmatch(v):
                continue
            if not f["locked"]:
                try:
                    check_value(f, values[f["path"]])
                except ValueError as e:
                    errors.append(str(e))
        if errors:
            raise ValueError(f"profile {name!r} has bad settings: " + "; ".join(errors))
        return values

    def activate(self, name: str) -> None:
        """Make a profile the config file's content."""
        self._check_writable()
        self.profile_values(name)   # checks it
        _write_json(self.path, self._with_locked(self.read_profile(name), self.read_file()))

    def active_profile(self) -> str | None:
        """The profile the config file matches, if any."""
        try:
            current = self.read_file()
        except (OSError, ValueError):
            return None
        eff = _effective(current)
        for name in self.profiles():
            try:
                if _effective(self._with_locked(self.read_profile(name), current)) == eff:
                    return name
            except (OSError, ValueError):
                continue
        return None

    # ------------------------------------------------------------------ the page's view
    def describe(self) -> dict:
        error = None
        try:
            eff = _effective(self.read_file())
        except (OSError, ValueError) as e:
            error = f"can't read {self.path}: {e}"
            eff = copy.deepcopy(DEFAULTS)
        return {
            "instance": self.instance,
            "path": str(self.path) if self.path else None,
            "writable": self.writable(),
            "error": error,
            "sections": [{"key": k, "title": t} for k, t in SECTIONS],
            "fields": FIELDS,
            "values": {f["path"]: get_path(eff, f["path"]) for f in FIELDS},
            "defaults": {f["path"]: get_path(DEFAULTS, f["path"]) for f in FIELDS},
            "profiles": self.profiles(),
            "active_profile": self.active_profile(),
            "restart_needed": self.restart_needed(),
            "running_web": {k: self.running.get("web", {}).get(k) for k in ("port", "https_port")},
        }
