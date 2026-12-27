"""Find local attachment sources for a picker backup without opening any databases."""

from __future__ import annotations

import os
import plistlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from xml.parsers.expat import ExpatError

from . import apple_backups as apple
from .picker_validation import _file, _payloads
from .usb_baseline import _missing, _safe_directory
from .usb_sync import _DEVICE_ID, _PICK_DIR, _checkpoint, _transfer_state

_PENDING = ("Snapshot", "Manifest.db-wal", "Manifest.db-shm", "Manifest.db-journal")


def _folders(staging: Path, device: str):
    # Only MobileSync has arbitrary names (for example, archived snapshots).
    # Never enumerate the contents of a device folder, even a legacy flat one.
    for root in apple._backup_roots(sys.platform):
        try:
            if _safe_directory(root):
                with os.scandir(root) as entries:
                    for entry in entries:
                        if not entry.name.startswith("."):
                            yield root / entry.name, root, "apple"
        except OSError:
            continue

    # The CLI could put the snapshot in the destination itself. MobileBackup2
    # normally adds a device directory under either the UDID or "default".
    yield staging, staging, "vault"
    for wrapper in (device, "default"):
        yield staging / wrapper, staging, "vault"
        yield staging / wrapper / device, staging, "vault"


def _finished(folder: Path, root: Path, device: str) -> bool:
    if any(not _missing(folder / name) for name in _PENDING):
        return False
    # An interrupted sync can leave a finished-looking *old* plist. An older
    # snapshot with no checkpoint is allowed, but a text-only sync is not.
    identities = {device}
    if _DEVICE_ID.fullmatch(folder.name):
        identities.add(folder.name)
    for parent in (folder,) if folder == root else (folder.parent, folder):
        for identity in identities:
            if _file(_checkpoint(parent, identity)) and _transfer_state(parent, identity) != "media":
                return False
    return True


def _describe(folder: Path, device: str, kind: str) -> dict | None:
    # Check regular files (including link count) before opening any metadata.
    if not all(_file(folder / name) for name in ("Manifest.db", "Status.plist", "Manifest.plist")):
        return None
    status = apple._plist(folder / "Status.plist")
    manifest = apple._plist(folder / "Manifest.plist")
    encrypted = manifest.get("IsEncrypted")
    if status.get("SnapshotState") != "finished" or not isinstance(encrypted, bool):
        return None

    # The installed-app inventory in Info.plist can exceed MobileSync's
    # discovery reader limit. We still need to check all its device IDs.
    info = {}
    if path := _file(folder / "Info.plist"):
        with path.open("rb") as stream:
            info = plistlib.load(stream)
        if not isinstance(info, dict):
            return None
    identities = []
    for record in (manifest, info):
        lockdown = record.get("Lockdown", {})
        if not isinstance(lockdown, dict):
            return None
        for data in (record, lockdown):
            for key in ("UniqueDeviceID", "Unique Identifier", "Target Identifier"):
                if key in data:
                    identities.append(data[key])
    if not identities or any(
        not isinstance(value, str) or not _DEVICE_ID.fullmatch(value) or value.casefold() != device.casefold()
        for value in identities
    ):
        return None
    if not _payloads(folder):  # Stat only the exact known ChatStorage and WAL IDs.
        return None

    names = (manifest.get("Lockdown", {}).get("DeviceName"), info.get("Device Name"), info.get("Display Name"))
    name = next((v.strip() for v in names if isinstance(v, str) and v.strip()), "iPhone")
    dates = (status.get("Date"), manifest.get("Date"), info.get("Last Backup Date"))
    date = next((v for v in dates if isinstance(v, datetime)), None)
    if date is None:
        date = datetime.fromtimestamp((folder / "Manifest.db").stat().st_mtime, timezone.utc)
    elif date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return {
        "path": str(folder), "name": name, "kind": kind, "encrypted": encrypted,
        "date": date.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def _sources(staging_root: Path, device: str, requested: str | None = None) -> list[dict]:
    if not isinstance(device, str) or not _DEVICE_ID.fullmatch(device):
        return []
    sources = {}
    for folder, root, kind in _folders(Path(staging_root), device):
        try:
            # A confirmation needs only its selected backup. Do not load the
            # other phones' potentially large app inventories a second time.
            if requested is not None and str(folder) != requested:
                continue
            if any(p.casefold() == _PICK_DIR or p.casefold().startswith(".wv-") for p in folder.parts):
                continue
            if folder in sources or not _safe_directory(folder) or not _finished(folder, root, device):
                continue
            row = _describe(folder, device, kind)
            if row and _finished(folder, root, device):
                sources[folder] = row
        except (OSError, ValueError, TypeError, OverflowError, RecursionError, EOFError, ExpatError,
                IndexError, AttributeError):
            # One unavailable or damaged device must not hide another usable snapshot.
            continue
    return sorted(sources.values(), key=lambda row: (row["date"], row["path"]), reverse=True)


def discover_original_sources(staging_root: Path, device: str) -> list[dict]:
    """Return only completed, same-device Apple and USB backups, newest first."""
    return _sources(staging_root, device)


def require_original_source(staging_root: Path, device: str, raw_path: str) -> Path:
    """Recheck membership at plan/confirmation. Never resolve or probe a caller's path."""
    if isinstance(raw_path, str) and raw_path and (rows := _sources(staging_root, device, raw_path)):
        return Path(rows[0]["path"])
    raise ValueError("Choose a listed, finished local backup of this same iPhone.")
