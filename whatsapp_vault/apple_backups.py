"""On-demand discovery of finished local Apple backups, without opening a database."""

from __future__ import annotations

import os
import plistlib
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from xml.parsers.expat import ExpatError

from .usb_sync import CHATSTORAGE_FILE_IDS

_MAX_PLIST = 8 * 1024 * 1024
_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)  # Exposed by Python 3.13+


def _backup_roots(platform: str) -> list[Path]:
    roots = []
    if platform == "win32":
        home = os.environ.get("USERPROFILE")
        if home:
            roots.append(Path(home) / "Apple/MobileSync/Backup")
        roaming = os.environ.get("APPDATA") or (Path(home) / "AppData/Roaming" if home else None)
        if roaming:
            roots.append(Path(roaming) / "Apple Computer/MobileSync/Backup")
    elif platform == "darwin" and (home := os.environ.get("HOME")):
        roots.append(Path(home) / "Library/Application Support/MobileSync/Backup")
    return roots


def _local_drive(root: Path) -> bool:
    if not root.is_absolute() or ".." in root.parts or str(root).startswith(("//", "\\\\")):
        return False
    if sys.platform == "win32":
        import ctypes

        # Reject mapped network drives before attempting even a metadata lookup.
        return ctypes.windll.kernel32.GetDriveTypeW(root.anchor) in (2, 3)  # removable, fixed
    if sys.platform == "darwin":
        # Avoid network homes and the /net and /Network automounters.
        return root.is_relative_to("/Users")
    return True


def _entry(path: Path) -> os.stat_result | None:
    """Check one component whose parent has already been checked."""
    try:
        if sys.platform == "win32":
            import ctypes

            # lstat on Windows can resolve non-name-surrogate reparse points.
            attributes = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
                return None
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        if sys.platform == "darwin":
            # /Users is on the writable Data volume on modern macOS. Do not
            # descend into another volume mounted below it, or hydrate cloud files.
            if info.st_dev != os.lstat("/Users").st_dev or getattr(info, "st_flags", 0) & _DATALESS:
                return None
        return info
    except OSError:
        return None


def _directory(path: Path) -> bool:
    info = _entry(path)
    return info is not None and stat.S_ISDIR(info.st_mode)


def _file(path: Path) -> os.stat_result | None:
    info = _entry(path)
    return info if info and stat.S_ISREG(info.st_mode) and info.st_size else None


def _plist(path: Path) -> dict:
    info = _file(path)
    if not info or info.st_size > _MAX_PLIST:
        return {}
    try:
        with path.open("rb") as stream:
            data = stream.read(info.st_size)
        result = plistlib.loads(data)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, EOFError, ExpatError, IndexError, AttributeError):
        # A partial or damaged snapshot should not hide other usable backups.
        return {}
    return result if isinstance(result, dict) else {}


def _has_chatstorage(folder: Path) -> bool:
    for file_id in CHATSTORAGE_FILE_IDS:
        shard = folder / file_id[:2]
        if _file(folder / file_id) or (_directory(shard) and _file(shard / file_id)):
            return True
    return False


def _describe(folder: Path) -> dict | None:
    manifest_db = _file(folder / "Manifest.db")
    if not manifest_db:
        return None
    status = _plist(folder / "Status.plist")
    if status.get("SnapshotState") != "finished":
        return None
    manifest = _plist(folder / "Manifest.plist")
    encrypted = manifest.get("IsEncrypted")
    if not isinstance(encrypted, bool):
        return None

    lockdown = manifest.get("Lockdown")
    name = lockdown.get("DeviceName") if isinstance(lockdown, dict) else None
    date = status.get("Date") or manifest.get("Date")
    need_name = not isinstance(name, str) or not name.strip()
    if need_name or not isinstance(date, datetime):
        info = _plist(folder / "Info.plist")
        if need_name:
            name = info.get("Device Name") or info.get("Display Name")
        if not isinstance(date, datetime):
            date = info.get("Last Backup Date")
    if not isinstance(date, datetime):
        try:
            date = datetime.fromtimestamp(manifest_db.st_mtime, timezone.utc)
        except (OSError, ValueError, OverflowError):
            return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return {
        "path": str(folder),
        "name": (name.strip() if isinstance(name, str) else "") or "iPhone",
        "date": date.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "encrypted": encrypted,
        "whatsapp": True if _has_chatstorage(folder) else (None if encrypted else False),
    }


def discover_apple_backups() -> list[dict]:
    """List standard MobileSync snapshots newest first. Only the roots are enumerated."""
    results = []
    for root in _backup_roots(sys.platform):
        if not _local_drive(root):
            continue
        # Work from the drive down so even MobileSync's ancestors cannot redirect.
        if not all(_directory(p) for p in (*reversed(root.parents), root) if p.name):
            continue
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    folder = Path(entry.path)
                    if _directory(folder) and (item := _describe(folder)):
                        results.append(item)
        except OSError:
            continue
    return sorted(results, key=lambda item: item["date"], reverse=True)
