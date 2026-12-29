"""Optional private volume for originals and reusable iPhone snapshots.

The profile is authoritative until every file has passed read-back. The signed-off
inventory digest stays in the local database so a removable disk cannot nominate
arbitrary files for cleanup.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat

from .vault_merge import _copy, _digest, _plain, _private, RESERVE

TREES = ("media", "usb_staging")
MARKER = ".vault-storage-id"
RECEIPT = ".vault-verified.json"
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


def _inventory(root):
    """Include empty directories, reject redirection and record mutation indicators."""
    result = {}
    for tree in TREES:
        base = root / tree
        if not stat.S_ISDIR(_plain(base).st_mode):
            raise ValueError("Missing backup or media folder.")
        queue = [base]
        while queue:
            folder = queue.pop()
            result[folder.relative_to(root).as_posix()] = None
            with os.scandir(folder) as entries:
                for item in entries:
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        raise ValueError("Move stopped at a link or cloud placeholder.")
                    if stat.S_ISDIR(info.st_mode):
                        queue.append(Path(item.path))
                    elif stat.S_ISREG(info.st_mode):
                        key = Path(item.path).relative_to(root).as_posix()
                        result[key] = (info.st_size, info.st_mtime_ns)
                    else:
                        raise ValueError("Move stopped at a special file.")
    return result


def _require(root, binding):
    if _volume(root) != binding["volume"]:
        raise Offline(OFFLINE)
    marker = root / MARKER
    if _plain(marker).st_size != 32 or marker.read_bytes() != binding["id"].encode("ascii"):
        raise Offline(OFFLINE)
    for tree in TREES:
        if not stat.S_ISDIR(_plain(root / tree).st_mode):
            raise Offline(OFFLINE)
    return root


class ExternalStorage:
    def __init__(self, db):
        self.db = db
        self.local = db.db_path.parent
        self.binding = json.loads(db.get_setting(SETTING, "null"))
        self.last = Path(self.binding["path"]) if self.binding else None
        self.progress = ""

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

    def run(self, body):
        try:
            if body.get("action") == "copy" and body.get("confirm") is True and not self.binding:
                if not isinstance(body.get("folder"), str) or not body["folder"]:
                    raise ValueError("Choose a private folder on the backup drive.")
                return self._migrate(Path(body["folder"]))
            if (body.get("action") == "cleanup" and self.binding and self.binding.get("receipt")
                    and body.get("confirm") == self.binding["id"]):
                return self._cleanup()
            raise ValueError("Review the current drive and confirm the storage action.")
        finally:
            self.progress = ""

    def _migrate(self, parent):
        self.progress = "Checking the drive and counting files…"
        parent = _private(self.db, None, parent, allow_drive=True)
        volume = _volume(parent)
        if volume == _volume(self.local):
            raise ValueError("Select a different disk volume from your local Vault profile.")
        cluster = 4096
        if os.name == "nt":
            fs = ctypes.create_unicode_buffer(128)
            if (not ctypes.windll.kernel32.GetVolumeInformationW(
                    parent.anchor, None, 0, None, None, None, fs, len(fs))
                    or fs.value.lower() not in ("ntfs", "exfat")):
                raise ValueError("Choose an NTFS or exFAT drive that supports large files.")
            sectors, size = ctypes.c_ulong(), ctypes.c_ulong()
            if ctypes.windll.kernel32.GetDiskFreeSpaceW(
                    parent.anchor, ctypes.byref(sectors), ctypes.byref(size),
                    ctypes.byref(ctypes.c_ulong()), ctypes.byref(ctypes.c_ulong())):
                cluster = sectors.value * size.value or cluster
        files = _inventory(self.local)
        total = sum(v[0] for v in files.values() if v)
        needed = RESERVE + sum(((v[0]+cluster-1)//cluster if v else 1) * cluster for v in files.values())
        if shutil.disk_usage(parent).free < needed:
            raise ValueError(f"Allow at least {needed/2**30:,.1f} GiB free on the backup drive.")
        with self.db._lock:
            expected = {"media/" + rel: sha for rel, sha in
                        self.db._conn.execute("SELECT rel_path, sha256 FROM media")}
        if any(not files.get(k) for k in expected):
            raise ValueError("A registered original is missing. Check local media before moving.")
        if _volume(parent) != volume:
            raise Offline(OFFLINE)
        token = secrets.token_hex(16)
        root = parent / ("Vault Storage " + token[:10])
        binding = dict(volume=volume, id=token, path=str(root), size=total)
        root.mkdir(mode=0o700)
        with (root / MARKER).open("xb") as stream:
            stream.write(token.encode("ascii"))
        for tree in TREES:
            (root / tree).mkdir()
        _require(root, binding)
        verified = {}
        done = 0
        for i, (key, info) in enumerate(files.items()):
            if i % 100 == 0 or (info and info[0] > 64 * 2**20):
                _require(root, binding)
                self.progress = (f"Copying and verifying · {done/max(total,1):.1%} · "
                                 f"{done/2**30:,.2f} of {total/2**30:,.2f} GiB")
            if info is None:
                if key not in TREES:
                    (root / key).mkdir()
                continue
            verified[key] = _copy(self.local / key, root / key, expected.get(key))
            done += info[0]
        self.progress = "Checking the complete inventory before switching drives…"
        copied = _inventory(root)
        if (files != _inventory(self.local) or copied.keys() != files.keys()
                or any((v and v[0]) != (copied[k] and copied[k][0]) for k, v in files.items())):
            raise ValueError("Files changed during verification. The original storage is still active.")
        del files, copied
        manifest = json.dumps(verified, sort_keys=True).encode("ascii")
        with (root / RECEIPT).open("xb") as stream:
            stream.write(manifest)
            stream.flush()
            os.fsync(stream.fileno())
        binding["receipt"] = hashlib.sha256(manifest).hexdigest() if verified else ""
        if verified and _digest(root / RECEIPT) != binding["receipt"]:
            raise ValueError("Unable to verify the migration inventory.")
        _require(root, binding)
        self.db.set_setting(SETTING, json.dumps(binding))
        self.last = root
        self.binding = binding
        return {"summary": f"Drive connected. Verified {len(verified):,} files. Local originals are still in place."}

    def _cleanup(self):
        self.progress = "Checking the saved inventory…"
        root = self.root()
        receipt = root / RECEIPT
        _plain(receipt)
        raw = receipt.read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.binding["receipt"]:
            raise ValueError("Verification inventory changed. Keep the local copies.")
        hashes = json.loads(raw)
        # Only paths enumerated under our two private local directories qualify.
        files = _inventory(self.local)
        candidates = [k for k, v in files.items() if v and k in hashes]
        stamps = {}
        for i, key in enumerate(candidates):
            if i % 100 == 0:
                _require(root, self.binding)
                self.progress = f"Rechecking both copies · {i:,} of {len(candidates):,} files"
            src, dst = self.local / key, root / key
            _plain(src)
            info = _plain(dst)
            stamps[key] = (info.st_size, info.st_mtime_ns, info.st_ino)
            if _digest(src) != hashes[key] or _digest(dst) != hashes[key]:
                raise ValueError("Copies differ since migration. No files removed. Keep the local copies.")
        if files != _inventory(self.local):
            raise ValueError("Local files changed. Cleanup stopped.")
        freed = 0
        for i, key in enumerate(candidates):
            if i % 100 == 0:
                self.progress = f"Freeing verified copies · {i:,} of {len(candidates):,} files"
            src, dst = self.local / key, root / key
            local = _plain(src)
            remote = _plain(dst)
            if ((local.st_size, local.st_mtime_ns) != files[key] or
                    (remote.st_size, remote.st_mtime_ns, remote.st_ino) != stamps[key]
                    or _volume(root) != self.binding["volume"]):
                raise ValueError("Drive or files changed. Cleanup stopped. Keep remaining copies.")
            src.unlink()
            freed += local.st_size
        updated = dict(self.binding, receipt="")
        self.db.set_setting(SETTING, json.dumps(updated))
        self.binding = updated
        return {"summary": f"Removed {freed/2**30:,.2f} GiB of verified local copies. Keep the drive safe."}
