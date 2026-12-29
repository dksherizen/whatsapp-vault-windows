"""Recognize existing 2.0.10 storage bindings. Never move or delete any data."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import stat


MARKER = ".vault-storage-id"
SETTING = "external_storage_v1"
OFFLINE = "Reconnect your original backup drive. Chats remain available on this PC."


class Offline(RuntimeError):
    pass


def _volume(path):
    """Windows volume GUID survives drive letter changes, including fixed USB SSDs."""
    if os.name != "nt":
        return str(path.stat().st_dev)
    api = ctypes.windll.kernel32
    mount = str(path.anchor)
    buf = ctypes.create_unicode_buffer(1024)
    if (not path.is_absolute() or mount.startswith("\\\\") or api.GetDriveTypeW(mount) not in (2, 3)
            or not api.GetVolumePathNameW(str(path), buf, len(buf)) or buf.value.lower() != mount.lower()
            or not api.GetVolumeNameForVolumeMountPointW(mount, buf, len(buf))):
        raise ValueError("Choose a local drive with its own drive letter.")
    return buf.value.lower()


def _remount(path, mount):
    return mount.joinpath(*path.parts[1:])


def _mounts():
    if os.name == "nt":
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                yield Path(f"{chr(65+i)}:/")


def _plain(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & 0x20000000
            or path.resolve(strict=True) != path):
        raise Offline(OFFLINE)
    return info


def _require(root, binding):
    if _volume(root) != binding["volume"]:
        raise Offline(OFFLINE)
    marker = root / MARKER
    info = _plain(marker)
    if not stat.S_ISREG(info.st_mode) or info.st_size != 32 or marker.read_bytes() != binding["id"].encode("ascii"):
        raise Offline(OFFLINE)
    for tree in ("media", "usb_staging"):
        if not stat.S_ISDIR(_plain(root / tree).st_mode):
            raise Offline(OFFLINE)
    return root


class ExternalStorage:
    def __init__(self, db):
        self.local = db.db_path.parent
        self.binding = json.loads(db.get_setting(SETTING, "null"))
        self.last = Path(self.binding["path"]) if self.binding else None

    def root(self):
        binding = self.binding
        if not binding:
            return self.local
        preferred = self.last
        try:
            return _require(preferred, binding)
        except (ValueError, OSError, RuntimeError):
            pass
        for mount in _mounts():
            try:
                if _volume(mount) == binding["volume"]:
                    other = _remount(preferred, mount)
                    self.last = _require(other, binding)
                    return other
            except (ValueError, OSError, RuntimeError):
                continue
        raise Offline(OFFLINE)

    def connected(self):
        try:
            self.root()
            return True
        except Offline:
            return False
