"""Keep the published chat picker snapshot intact while iOS updates a private copy.

Only the app's own database-only picker is eligible. A finished transfer is
validated before either rename. The public checkpoint remains "database"
throughout. An incomplete working copy is never a selectable device.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .ios_importer import _safe_backup_entry
from .usb_baseline import _copy_file, _publish, _Stamp, _stamp
from .usb_sync import (
    _PICK_DIR,
    _PICK_IDS,
    VIRTUAL_STUBS_FILENAME,
    _checkpoint,
    _device_folder,
    _transfer_state,
)

_JOURNAL = ".wv-refresh.json"
_LOCK = ".wv-picker.lock"
_METADATA = {
    "Info.plist", "Manifest.plist", "Status.plist", "Manifest.db", "Manifest.db-wal",
    "Manifest.db-shm", "ChatStorage.sqlite", "ChatStorage.sqlite-wal", "ChatStorage.sqlite-shm",
    VIRTUAL_STUBS_FILENAME,
}
_CONFLICT = "The saved chat backup changed. Close other backup tools and retry."
_RECOVERY = "Could not safely recover the previous chat backup. Keep the staging files and check disk access."


@contextmanager
def picker_lock(root: Path) -> Iterator[None]:
    """Exclude a second Vault instance. A crashed process releases this lock automatically."""
    if root.name != _PICK_DIR or root.resolve() != root or not _safe_backup_entry(root, directory=True):
        raise ValueError("Invalid chat selection directory.")
    path = root / _LOCK
    _safe_backup_entry(path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Another Vault window is refreshing this backup. Wait for it to finish.") from None
        yield  # Closing the handle also releases the byte-range lock on Windows.


def _folder_id(folder: Path) -> int:
    if not _safe_backup_entry(folder, directory=True):
        return 0
    inode = folder.lstat().st_ino
    if not inode:
        raise RuntimeError("Use a local disk that supports file identity checks for backup recovery.")
    return inode


def _inventory(folder: Path) -> dict[Path, _Stamp]:
    """Never retire a backup with unrecognized user files, redirects or linked payloads."""
    files = {}

    def add(path: Path) -> None:
        if not _safe_backup_entry(path):
            raise RuntimeError(_CONFLICT)
        files[path.relative_to(folder)] = _stamp(path.lstat())

    for path in folder.iterdir():
        if path.name in _METADATA or path.name in _PICK_IDS:
            add(path)
        elif re.fullmatch("[0-9a-f]{2}", path.name) and _safe_backup_entry(path, directory=True):
            for entry in path.iterdir():
                if entry.name not in _PICK_IDS or not entry.name.startswith(path.name):
                    raise ValueError("Move unrelated files out of the saved chat backup before refreshing.")
                add(entry)
        else:
            raise ValueError("Move unrelated files out of the saved chat backup before refreshing.")
    return files


def _save_record(root: Path, record: dict) -> None:
    # Write the record before the first non-idempotent operation. Do not leave a
    # half-written record if the process exits or the disk runs out of space.
    path = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="ascii", delete=False) as tmp:
            path = Path(tmp.name)
            json.dump(record, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        path.replace(root / _JOURNAL)
    finally:
        if path:
            path.unlink(missing_ok=True)


def _move(source: Path, destination: Path) -> None:
    if not _publish(source, destination):
        raise RuntimeError(_RECOVERY)


def recover(root: Path) -> tuple[str, bool] | None:
    """Under picker_lock, roll back the rename gap or finish post-commit cleanup.

    If ownership or a file identity is uncertain, preserve both directories.
    No recovery path ever promotes the transfer workspace.
    """
    journal = root / _JOURNAL
    if not _safe_backup_entry(journal):
        return None
    try:
        if journal.stat().st_size > 1024:
            raise ValueError
        data = json.loads(journal.read_bytes())
        if (not isinstance(data, dict) or data.get("version") != 1
                or not re.fullmatch(r"\.wv-work-[0-9a-f]{16}", data["work"])
                or any(type(data[key]) is not int or data[key] < 0 for key in ("workspace", "original", "updated"))
                or not data["workspace"] or not data["original"]):
            raise ValueError
        device = data["device"]
        live = _device_folder(root, device)
        work = root / data["work"]
        previous = work / "previous"
        workspace = _folder_id(work)
        if workspace and workspace != data["workspace"]:
            raise ValueError
        if not _safe_backup_entry(_checkpoint(root, device)) or _transfer_state(root, device) != "database":
            raise ValueError
        current = _folder_id(live)
        prior = _folder_id(previous) if workspace else 0
        if prior:
            if prior != data["original"]:
                raise ValueError
            if not current:
                _move(previous, live)
                current = prior
            elif current != data["updated"]:
                raise ValueError
            else:
                _inventory(previous)
        if not current or current not in (data["original"], data["updated"]):
            raise ValueError
        if workspace:
            shutil.rmtree(work)
        journal.unlink()
        return device, current == data["original"]
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        raise RuntimeError(_RECOVERY) from None


class PickerRefresh:
    """One protected refresh. The caller holds picker_lock until recover() finishes."""

    def __init__(self, root: Path, device: str):
        self.root = root
        self.device = device
        self.live = _device_folder(root, device)
        self.work = root / (".wv-work-" + secrets.token_hex(8))
        self.incoming = self.work / "incoming"
        self.candidate = self.incoming / device
        self.files: dict[Path, _Stamp] = {}
        self.record: dict = {}

    def prepare(self, *, full: bool, check_cancel: Callable[[], None]) -> None:
        if (_safe_backup_entry(self.root / _JOURNAL)
                or not _safe_backup_entry(_checkpoint(self.root, self.device))
                or _transfer_state(self.root, self.device) != "database"):
            raise RuntimeError(_CONFLICT)
        original = _folder_id(self.live)
        if not original:
            raise RuntimeError(_CONFLICT)
        self.files = _inventory(self.live)
        size = sum(stamp[2] for stamp in self.files.values())
        if shutil.disk_usage(self.root).free < size:
            mib = (size + 1024 ** 2 - 1) // 1024 ** 2
            raise ValueError(
                f"Free at least {mib:,} MiB for the temporary chat backup, plus room for changes."
            )
        check_cancel()
        self.work.mkdir(mode=0o700)
        self.record = {
            "version": 1, "device": self.device, "work": self.work.name,
            "workspace": _folder_id(self.work), "original": original, "updated": 0,
        }
        try:
            _save_record(self.root, self.record)
        except BaseException:
            self.work.rmdir()
            raise
        self.incoming.mkdir(mode=0o700)
        if not full:
            self.candidate.mkdir(mode=0o700)
            for rel, stamp in self.files.items():
                check_cancel()
                # SQLite regenerates the shared-memory index from the WAL.
                if rel.name.endswith("-shm") or (rel.name == "Manifest.db-wal" and not stamp[2]):
                    continue
                if not stamp[2]:
                    # A checkpointed ChatStorage WAL can have its own entry in
                    # Manifest.db even when SQLite has truncated it to zero.
                    target = self.candidate / rel
                    target.parent.mkdir(mode=0o700, exist_ok=True)
                    target.touch(exist_ok=False)
                    continue
                _copy_file(self.live / rel, self.candidate / rel, stamp, check_cancel=check_cancel)
            self._unchanged()

    def candidate_files(self) -> dict[Path, _Stamp]:
        if (self.incoming.resolve() != self.incoming or self.candidate.resolve() != self.candidate
                or not _folder_id(self.candidate)):
            raise RuntimeError("No new WhatsApp database arrived. Reconnect the iPhone and retry.")
        return _inventory(self.candidate)

    def _unchanged(self) -> None:
        if (_folder_id(self.live) != self.record["original"] or _inventory(self.live) != self.files
                or _transfer_state(self.root, self.device) != "database"
                or _folder_id(self.work) != self.record["workspace"]):
            raise RuntimeError(_CONFLICT)

    def publish(self, verified: dict[Path, _Stamp]) -> None:
        """After validation, make the new snapshot visible with two no-replace renames."""
        self._unchanged()
        updated = _folder_id(self.candidate)
        if not updated or updated == self.record["original"]:
            raise RuntimeError(_CONFLICT)
        if self.candidate_files() != verified:
            raise RuntimeError(_CONFLICT)
        self.record["updated"] = updated
        _save_record(self.root, self.record)
        _move(self.live, self.work / "previous")
        _move(self.candidate, self.live)
