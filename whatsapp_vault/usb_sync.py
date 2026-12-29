"""Local iPhone backup orchestrator. Filter incoming MobileBackup2 files on the computer."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Optional
from xml.parsers.expat import ExpatError

from . import __version__
from .usb_discard import enable_memory_discards
from .db import VaultDB
from .media_selection import valid_file_id
from .ios_importer import (
    INCORRECT_PASSPHRASE_MSG,
    WHATSAPP_IOS_DOMAINS,
    ImportReport,
    _is_sqlite_file,
    _safe_backup_entry,
    _selected_payload,
    import_chatstorage_sqlite,
    import_itunes_backup_folder,
    is_ios_backup_encrypted,
)

if TYPE_CHECKING:
    from .picker_refresh import PickerRefresh

# Match ONLY WhatsApp app domains & message/media data across ALL real Apple iOS MobileBackup2 path formats:
# - "AppDomainGroup-group.net.whatsapp.WhatsApp.shared-ChatStorage.sqlite" (hyphen separator!)
# - "AppDomainGroup-group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite" (slash separator)
# - "/.ba/.../ChatStorage.sqlite" or "/.b/.../Message/Media/..." (raw iOS device_name paths)
# Backup metadata and contact databases can also be retained.
WHATSAPP_REGEX_WITH_MEDIA = (
    r"(?i)(?:net\.whatsapp\.WhatsApp"
    r"|(?:^|[/\\-])(?:ChatStorage\.sqlite(?:-wal|-shm)?|ContactsV2\.sqlite(?:-wal|-shm)?"
    r"|LIDAccount\.sqlite(?:-wal|-shm)?|AddressBook\.sqlitedb(?:-wal|-shm)?|Message[/\\]Media[/\\].*))"
)
WHATSAPP_REGEX_DB_ONLY = (
    r"(?i)(?:(?:^|[/\\-])(?:ChatStorage\.sqlite(?:-wal|-shm)?|ContactsV2\.sqlite(?:-wal|-shm)?"
    r"|LIDAccount\.sqlite(?:-wal|-shm)?|AddressBook\.sqlitedb(?:-wal|-shm)?)$"
    r"|net\.whatsapp\.WhatsApp(?:\.shared)?[/\\-](?:ChatStorage|ContactsV2|LIDAccount)\.sqlite(?:-wal|-shm)?$"
    r"|HomeDomain[/\\-]Library[/\\]AddressBook[/\\]AddressBook\.sqlitedb(?:-wal|-shm)?$)"
)

# Deterministic Apple iTunes/MobileBackup2 SHA-1 fileIDs for WhatsApp SQLite databases + iPhone AddressBook
# (fileID = SHA1("<domain>-<relativePath>")), e.g. 7c7fba66680ef796b916b067077cc246adacf01d
KNOWN_WHATSAPP_DB_FILE_IDS: frozenset[str] = frozenset(
    [
        *(
            hashlib.sha1(f"{dom}-{rel}".encode("utf-8")).hexdigest().lower()
            for dom in WHATSAPP_IOS_DOMAINS
            for rel in (
                "ChatStorage.sqlite",
                "ChatStorage.sqlite-wal",
                "ChatStorage.sqlite-shm",
                "ContactsV2.sqlite",
                "ContactsV2.sqlite-wal",
                "ContactsV2.sqlite-shm",
                "LIDAccount.sqlite",
                "LIDAccount.sqlite-wal",
                "LIDAccount.sqlite-shm",
            )
        ),
        *(
            hashlib.sha1(f"HomeDomain-{rel}".encode("utf-8")).hexdigest().lower()
            for rel in (
                "Library/AddressBook/AddressBook.sqlitedb",
                "Library/AddressBook/AddressBook.sqlitedb-wal",
                "Library/AddressBook/AddressBook.sqlitedb-shm",
            )
        ),
    ]
)
_PICK_DIR = ".pick-chats"
_QUICK_DIR = ".quick-backup"
_DATABASE_PATHS = {
    *((domain, "ChatStorage.sqlite") for domain in WHATSAPP_IOS_DOMAINS),
    ("AppDomain-net.whatsapp.WhatsApp", "Documents/ChatStorage.sqlite"),  # legacy iOS
}
CHATSTORAGE_FILE_IDS: frozenset[str] = frozenset(
    hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest() for domain, rel in _DATABASE_PATHS
)
_PICK_FILES = frozenset(
    (domain, rel + suffix) for domain, rel in _DATABASE_PATHS for suffix in ("", "-wal")
)
_PICK_IDS = frozenset(
    hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest() for domain, rel in _PICK_FILES
)
_PICK_NAMES = frozenset(
    f"{domain}{separator}{rel}" for domain, rel in _PICK_FILES for separator in ("/", "-")
)
_SHA1_HEX_RE = re.compile(r"([0-9a-f]{40})", re.IGNORECASE)
_HEX2_RE = re.compile(r"^[0-9a-f]{2}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
VIRTUAL_STUBS_FILENAME = ".wv_virtual_stubs.json"
VIRTUAL_STUBS_VERSION = 1


def _parse_manifest_file_meta(file_blob: Optional[bytes], default_mtime: float) -> tuple[int, float]:
    """Extract (size, mtime) from an Apple Manifest.db Files.file NSKeyedArchiver bplist blob."""
    if not file_blob:
        return (0, default_mtime)
    try:
        parsed = plistlib.loads(file_blob)
    except Exception:
        return (0, default_mtime)

    dicts_to_check: list[dict[str, Any]] = []
    if isinstance(parsed, dict):
        objs = parsed.get("$objects")
        if isinstance(objs, list):
            for obj in objs:
                if isinstance(obj, dict):
                    dicts_to_check.append(obj)
        dicts_to_check.append(parsed)

    size_val: Optional[int] = None
    mtime_val: Optional[float] = None
    for d in dicts_to_check:
        if size_val is None and "Size" in d:
            try:
                size_val = max(0, int(d["Size"]))
            except (TypeError, ValueError):
                pass
        if mtime_val is None:
            for k in ("LastModified", "LastStatusChange", "Birth"):
                if k in d and d[k] is not None:
                    raw_t = d[k]
                    if isinstance(raw_t, datetime):
                        if raw_t.tzinfo is None:
                            raw_t = raw_t.replace(tzinfo=timezone.utc)
                        mtime_val = float(raw_t.timestamp())
                        break
                    try:
                        mtime_val = float(raw_t)
                        break
                    except (TypeError, ValueError):
                        pass
        if size_val is not None and mtime_val is not None:
            break

    return (size_val if size_val is not None else 0, mtime_val if mtime_val is not None else default_mtime)


def load_virtual_stubs(device_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Load virtual non-WhatsApp manifest stubs from <device_dir>/.wv_virtual_stubs.json."""
    stub_path = Path(device_dir) / VIRTUAL_STUBS_FILENAME
    if not stub_path.is_file():
        return {}
    try:
        raw = json.loads(stub_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    raw_buckets = raw.get("buckets")
    if not isinstance(raw_buckets, dict):
        return {}

    now = time.time()
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for bkey, entries in raw_buckets.items():
        b = str(bkey or "").strip().lower()
        if not _HEX2_RE.fullmatch(b) or not isinstance(entries, dict):
            continue
        clean_entries: dict[str, dict[str, Any]] = {}
        for fid_key, meta in entries.items():
            fid = str(fid_key or "").strip().lower()
            if not _HEX40_RE.fullmatch(fid) or fid[:2] != b:
                continue
            if isinstance(meta, dict):
                try:
                    sz = max(0, int(meta.get("size", 0)))
                except (TypeError, ValueError):
                    sz = 0
                try:
                    mt = float(meta.get("mtime", now))
                except (TypeError, ValueError):
                    mt = now
            else:
                sz, mt = 0, now
            clean_entries[fid] = {"size": sz, "mtime": mt}
        if clean_entries:
            out[b] = clean_entries
    return out


def save_virtual_stubs(device_dir: Path, buckets: dict[str, dict[str, dict[str, Any]]]) -> None:
    """Atomically write virtual non-WhatsApp manifest stubs to <device_dir>/.wv_virtual_stubs.json."""
    ddir = Path(device_dir)
    ddir.mkdir(parents=True, exist_ok=True)
    cleaned: dict[str, dict[str, dict[str, Any]]] = {}
    now = time.time()
    for bkey, entries in (buckets or {}).items():
        b = str(bkey or "").strip().lower()
        if not _HEX2_RE.fullmatch(b) or not isinstance(entries, dict) or not entries:
            continue
        sub: dict[str, dict[str, Any]] = {}
        for fid_key, meta in entries.items():
            fid = str(fid_key or "").strip().lower()
            if not _HEX40_RE.fullmatch(fid) or fid[:2] != b:
                continue
            sz = int(meta.get("size", 0)) if isinstance(meta, dict) else 0
            mt = float(meta.get("mtime", now)) if isinstance(meta, dict) else now
            sub[fid] = {"size": max(0, sz), "mtime": mt}
        if sub:
            cleaned[b] = sub

    payload = {"version": VIRTUAL_STUBS_VERSION, "buckets": cleaned}
    final_path = ddir / VIRTUAL_STUBS_FILENAME
    tmp_path = ddir / (VIRTUAL_STUBS_FILENAME + ".tmp")
    tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp_path, final_path)


def count_virtual_stubs(buckets: dict[str, dict[str, dict[str, Any]]]) -> int:
    return sum(len(entries) for entries in (buckets or {}).values() if isinstance(entries, dict))


def bootstrap_virtual_stubs_from_manifest(
    device_dir: Path, password: str = "", *, chat_database_only: bool = False,
) -> int:
    """Index all missing non-WhatsApp regular files from Manifest.db into .wv_virtual_stubs.json.

    Allows iOS BackupAgent2 preflight verification to see a 100% intact backup directory
    without creating a separate placeholder file for every discarded payload.
    """
    ddir = Path(device_dir)
    manifest_db = ddir / "Manifest.db"
    if not manifest_db.is_file():
        return 0

    now = time.time()
    try:
        with tempfile.TemporaryDirectory(prefix="wavault-vstubs-") as tmp:
            tmp_dir = Path(tmp)
            readable_manifest: Optional[Path] = None

            if is_ios_backup_encrypted(ddir):
                if not password:
                    return 0
                try:
                    from iphone_backup_decrypt import EncryptedBackup
                except ImportError:
                    return 0
                eb: Any = None
                try:
                    eb = EncryptedBackup(backup_directory=str(ddir), passphrase=password)
                    dec_path = tmp_dir / "Manifest.db"
                    eb.save_manifest_file(str(dec_path))
                    if dec_path.is_file():
                        readable_manifest = dec_path
                finally:
                    if eb is not None:
                        cleanup = getattr(eb, "_cleanup", None)
                        if callable(cleanup):
                            try:
                                cleanup()
                            except Exception:
                                pass
            else:
                readable_manifest = manifest_db

            if readable_manifest is None or not readable_manifest.is_file():
                return 0

            conn = sqlite3.connect(str(readable_manifest))
            try:
                fcols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(Files)").fetchall()}
                if "fileid" not in fcols:
                    return 0
                has_flags = "flags" in fcols
                has_file = "file" in fcols

                # Stream the manifest. A device with hundreds of thousands of files
                # can have a multi-gigabyte metadata table even for text-only sync.
                if has_flags and has_file:
                    query = "SELECT fileID, file FROM Files WHERE (flags & 54) = 0 AND file IS NOT NULL"
                    if not conn.execute(query + " LIMIT 1").fetchone():
                        query = "SELECT fileID, file FROM Files WHERE flags = 1"
                elif has_flags:
                    query = "SELECT fileID, NULL FROM Files WHERE flags = 1"
                elif has_file:
                    query = "SELECT fileID, file FROM Files"
                else:
                    query = "SELECT fileID, NULL FROM Files"

                # On Windows, a separate stat for every possible flat and
                # bucketed file is expensive. Enumerate each directory once.
                present: set[str] = set()
                if not chat_database_only:
                    with os.scandir(ddir) as entries:
                        for entry in entries:
                            if _HEX40_RE.fullmatch(entry.name) and entry.is_file():
                                present.add(entry.name)
                            elif _HEX2_RE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                                with os.scandir(entry.path) as children:
                                    present.update(child.name for child in children
                                                   if child.name.startswith(entry.name) and child.is_file())
                existing = None
                buckets: dict[str, dict[str, dict[str, Any]]] = {}
                for fid_raw, file_blob in conn.execute(query):
                    fid = str(fid_raw or "").strip().lower()
                    if not _HEX40_RE.fullmatch(fid):
                        continue
                    b = fid[:2]
                    # Only these known payloads can ever be kept in the picker's
                    # isolated directory. Avoid two negative disk probes per other file.
                    if fid in present or (chat_database_only and fid in _PICK_IDS and (
                        (ddir / b / fid).is_file() or (ddir / fid).is_file()
                    )):
                        continue
                    if file_blob is not None:
                        size, mtime = _parse_manifest_file_meta(bytes(file_blob), now)
                    else:
                        if existing is None:
                            existing = load_virtual_stubs(ddir)
                        prev = existing.get(b, {}).get(fid)
                        if prev:
                            size, mtime = int(prev.get("size", 0)), float(prev.get("mtime", now))
                        else:
                            size, mtime = 0, now
                    buckets.setdefault(b, {})[fid] = {"size": size, "mtime": mtime}
            finally:
                conn.close()

            save_virtual_stubs(ddir, buckets)
            return count_virtual_stubs(buckets)
    except Exception:
        return 0


def _resolve_dl_path(root_path: Path, rel_path: str) -> Path:
    """Resolve a MobileBackup2 relative path safely inside root_path."""
    try:
        from pymobiledevice3.safe_paths import resolve_device_path
    except ImportError:
        clean = str(rel_path or "").replace("\\", "/").lstrip("/")
        candidate = (root_path / clean).resolve()
        root_res = root_path.resolve()
        if candidate != root_res and not candidate.is_relative_to(root_res):
            raise ValueError(f"Path escapes backup root: {rel_path}")
        return candidate
    return resolve_device_path(root_path, rel_path)


def _extract_bucket_and_fid(rel_path: str, device_udid: str = "") -> Optional[tuple[str, str]]:
    """Extract (2-hex bucket, 40-hex fileID) from a DeviceLink relative path if it targets a backup payload."""
    parts = [p for p in str(rel_path or "").replace("\\", "/").strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    bucket = parts[-2].lower()
    fid = parts[-1].lower()
    if not (_HEX2_RE.fullmatch(bucket) and _HEX40_RE.fullmatch(fid) and fid[:2] == bucket):
        return None
    if device_udid:
        # Must be either <udid>/<xx>/<fid> or <xx>/<fid> (not <udid>/Snapshot/<xx>/<fid>)
        if len(parts) == 3 and parts[0] != device_udid:
            return None
        if len(parts) > 3:
            return None
    elif len(parts) > 3:
        return None
    return (bucket, fid)


def attach_virtual_stubs_to_device_link(
    dl: Any,
    device_udid: str,
    virtual_stubs: dict[str, dict[str, dict[str, Any]]],
    progress: Optional[Callable[[str, str, float], None]] = None,
    timing: Optional[Callable[[str, float], None]] = None,
    on_saved: Optional[Callable[[int], None]] = None,
) -> bool:
    """Augment a pymobiledevice3 DeviceLink instance with zero-disk virtual manifest stubs.

    Hooks BOTH direct attributes and `dl._dl_handlers` so `dl.dl_loop()` dispatches to the
    virtual-stub-aware handlers for directory listing, moves, copies, removals, and cleanup.
    """
    root_path = Path(getattr(dl, "root_path")).resolve()
    device_dir = (root_path / device_udid).resolve() if device_udid else root_path
    hidden_names = {VIRTUAL_STUBS_FILENAME, VIRTUAL_STUBS_FILENAME + ".tmp"}
    # Cache only hash-bucket responses within this connected session. Reuse
    # ends on a write, including the first incoming file of a new snapshot.
    listings = {}
    cached_entries = 0
    incoming = False
    snapshot = enable_memory_discards(dl, device_udid, virtual_stubs, _resolve_dl_path, timing, on_saved)

    def invalidate():
        nonlocal cached_entries
        listings.clear()
        cached_entries = 0

    receive = getattr(dl, "receive_message", None)
    if timing and callable(receive):
        async def timed_receive():
            start = time.monotonic()
            try:
                return await receive()
            finally:
                timing("wait", time.monotonic() - start)

        dl.receive_message = timed_receive

    def _remove_stub(bucket: str, fid: str) -> Optional[dict[str, Any]]:
        bmap = virtual_stubs.get(bucket)
        if not bmap:
            return None
        removed = bmap.pop(fid, None)
        if not bmap:
            virtual_stubs.pop(bucket, None)
        return removed

    def _put_stub(bucket: str, fid: str, meta: Optional[dict[str, Any]] = None) -> None:
        entry = meta if isinstance(meta, dict) else {"size": 0, "mtime": time.time()}
        virtual_stubs.setdefault(bucket, {})[fid] = {
            "size": max(0, int(entry.get("size", 0))),
            "mtime": float(entry.get("mtime", time.time())),
        }

    orig_preserve = getattr(dl, "preserve_file", None)
    if callable(orig_preserve):
        def _wrapped_preserve(file_name: str, device_name: str) -> bool:
            nonlocal incoming
            incoming = True
            if listings:
                invalidate()
            keep = bool(orig_preserve(file_name, device_name))
            if snapshot is not None:
                # Only register a virtual file once the transfer succeeds.
                return keep
            bf = _extract_bucket_and_fid(file_name, device_udid)
            if bf:
                b, fid = bf
                if keep:
                    _remove_stub(b, fid)
                else:
                    if fid not in virtual_stubs.get(b, {}):
                        _put_stub(b, fid)
            return keep

        dl.preserve_file = _wrapped_preserve

    index_sent = False

    async def _wrapped_contents_of_directory(message: Any) -> None:
        nonlocal cached_entries
        started = time.monotonic()
        data: dict[str, dict[str, Any]] = {}
        rel_target = str(message[1])
        target = _resolve_dl_path(root_path, rel_target)
        target_res = target
        bucket = target.name.lower() if target.parent == device_dir and _HEX2_RE.fullmatch(target.name.lower()) else ""
        stamp = target.stat().st_mtime_ns if bucket and target.is_dir() else None
        cached = listings.get(bucket)
        hit = bool(cached and cached[0] == stamp)

        if hit:
            data = cached[1]
        elif target.is_dir():
            with os.scandir(target) as entries:
                for entry in entries:
                    if entry.name in hidden_names:
                        continue
                    ftype = "DLFileTypeUnknown"
                    if entry.is_dir():
                        ftype = "DLFileTypeDirectory"
                        st = os.stat(entry.path)
                    else:
                        if entry.is_file():
                            ftype = "DLFileTypeRegular"
                        st = entry.stat()
                    mod_dt = datetime.fromtimestamp(st.st_mtime, timezone.utc).replace(tzinfo=None)
                    data[entry.name] = {
                        "DLFileType": ftype,
                        "DLFileSize": st.st_size,
                        "DLFileModificationDate": mod_dt,
                    }

        # Inject virtual-only hash bucket directories when iOS lists <udid>
        if target_res == device_dir:
            now_dt = datetime.fromtimestamp(time.time(), timezone.utc).replace(tzinfo=None)
            for bkey, entries_map in virtual_stubs.items():
                if entries_map and bkey not in data:
                    data[bkey] = {
                        "DLFileType": "DLFileTypeDirectory",
                        "DLFileSize": 0,
                        "DLFileModificationDate": now_dt,
                    }
        # Inject virtual non-WhatsApp file stubs when iOS lists <udid>/<xx>
        elif bucket and not hit:
            bkey = target_res.name.lower()
            for fid, meta in virtual_stubs.get(bkey, {}).items():
                if fid in data:
                    continue
                mtime = float(meta.get("mtime", time.time()))
                mod_dt = datetime.fromtimestamp(mtime, timezone.utc).replace(tzinfo=None)
                data[fid] = {
                    "DLFileType": "DLFileTypeRegular",
                    "DLFileSize": max(0, int(meta.get("size", 0))),
                    "DLFileModificationDate": mod_dt,
                }

            if cached_entries + len(data) <= 200_000:
                listings[bucket] = (stamp, data)
                cached_entries += len(data)
        if snapshot is not None and target.is_relative_to(device_dir):
            rel = target.relative_to(device_dir).as_posix()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            for parent, entries in snapshot.dirs.items():
                if not entries:
                    continue
                if parent == rel:
                    for name, meta in entries.items():
                        data.setdefault(name, {
                            "DLFileType": "DLFileTypeRegular", "DLFileSize": meta["size"],
                            "DLFileModificationDate": datetime.fromtimestamp(
                                meta["mtime"], timezone.utc).replace(tzinfo=None),
                        })
                elif rel == "." or parent.startswith(rel + "/"):
                    child = "Snapshot" if rel == "." else parent[len(rel)+1:].split("/")[0]
                    data.setdefault(child, {"DLFileType": "DLFileTypeDirectory", "DLFileSize": 0,
                                            "DLFileModificationDate": now})
        ready = time.monotonic()
        await dl.status_response(0, status_dict=data)
        if timing:
            timing("list_hit" if hit else "list_build", ready - started)
            timing("list_send", time.monotonic() - ready)
        if progress:
            progress("listing", "Sent the requested file list to the iPhone…", 0)

    orig_download = getattr(dl, "download_files", None)

    async def _wrapped_download(message: Any) -> None:
        nonlocal index_sent
        # DeviceLink calls host-to-phone requests "downloads". Only identify
        # the index when the phone actually asks for that file.
        files = message[1]
        manifest = isinstance(files, (tuple, list)) and any(
            str(path).replace("\\", "/").rsplit("/", 1)[-1] == "Manifest.db" for path in files
        )
        if progress:
            progress("sending_index" if manifest else "sending",
                     "Sending the previous backup index to the iPhone…" if manifest
                     else "Sending requested backup data to the iPhone…", 0)
        start = time.monotonic()
        await orig_download(message)
        if timing and manifest:
            timing("index_send", time.monotonic() - start)
        index_sent = index_sent or manifest
        if progress:
            progress("comparing" if manifest else "waiting_device",
                     "Index sent. Waiting for the iPhone to report changes…" if index_sent
                     else "Waiting for the next iPhone backup operation…", 0)

    orig_remove_items = getattr(dl, "remove_items", None)

    async def _wrapped_remove_items(message: Any) -> None:
        invalidate()
        if progress:
            progress("updating", "Applying file removals requested by the iPhone…", 0)
        for rel in message[1]:
            rel_s = str(rel or "")
            if snapshot is not None:
                snapshot.remove(rel_s)
            bf = _extract_bucket_and_fid(rel_s, device_udid)
            if bf:
                _remove_stub(bf[0], bf[1])
            else:
                parts = [p for p in rel_s.replace("\\", "/").strip("/").split("/") if p]
                if len(parts) == 2 and parts[0] == device_udid and _HEX2_RE.fullmatch(parts[1].lower()):
                    virtual_stubs.pop(parts[1].lower(), None)
                elif len(parts) == 1 and parts[0] == device_udid:
                    virtual_stubs.clear()
        if callable(orig_remove_items):
            await orig_remove_items(message)
        else:
            await dl.status_response(0)
        if progress:
            progress("waiting_device", "Waiting for the next iPhone backup operation…", 0)

    orig_move_items = getattr(dl, "move_items", None)
    processed = 0

    async def _wrapped_move_items(message: Any) -> None:
        nonlocal processed
        invalidate()
        items = message[1]
        virtual_moves: list[tuple[str, str, Optional[dict[str, Any]]]] = []
        disk_moves = {}
        disk_dsts: list[str] = []
        total = len(items)
        if progress and snapshot is None:
            progress("moving", f"Preparing to move {total:,} backup files into place…", 0)
        elif progress and not processed:
            progress("moving", "Processing the iPhone’s file changes…", 0)
        for src, dst in items.items():
            src_bf = (None if snapshot is not None and src.startswith(snapshot.prefix + "Snapshot/")
                      else _extract_bucket_and_fid(str(src), device_udid))
            missing = bool(src_bf and not _resolve_dl_path(root_path, str(src)).exists())
            if snapshot is not None and snapshot.transfer(src, dst, virtual_source=missing):
                if dl.post_file_receive is not None:
                    dl.post_file_receive(dst, src)
                continue
            if snapshot is not None:
                snapshot.transfer_directory(src, dst)
            disk_moves[src] = dst
            if src_bf and missing:
                meta = _remove_stub(src_bf[0], src_bf[1])
                virtual_moves.append((str(src), str(dst), meta))
            else:
                disk_dsts.append(str(dst))

        received = getattr(dl, "post_file_receive", None)
        moved = 0

        def moved_file(dst: str, src: str) -> None:
            nonlocal moved
            if received is not None:
                received(dst, src)
            moved += 1
            if progress and total and (moved == 1 or moved % 100 == 0 or moved == total):
                progress("moving", f"Moving backup files into place: {moved:,} of {total:,}",
                         min(100.0, moved * 100 / total))

        track = snapshot is None and progress and hasattr(dl, "post_file_receive")
        if track:
            dl.post_file_receive = moved_file
        try:
            if callable(orig_move_items):
                await orig_move_items([message[0], disk_moves, *message[2:]])
            else:
                await dl.status_response(0)
        finally:
            if track:
                dl.post_file_receive = received

        processed += total
        if progress and snapshot is not None:
            progress("moving", f"Processed {processed:,} file changes. Waiting for the iPhone…", 0)
        elif progress:
            progress("finalizing", "Checking the file list and waiting for iPhone confirmation…", 0)
        for _src, dst, meta in virtual_moves:
            dst_bf = _extract_bucket_and_fid(dst, device_udid)
            if dst_bf and meta is not None:
                _put_stub(dst_bf[0], dst_bf[1], meta)

        discarded_set = getattr(dl, "_discarded_files", set())
        for dst in disk_dsts:
            dst_bf = _extract_bucket_and_fid(dst, device_udid)
            if dst_bf:
                if Path(dst) in discarded_set:
                    if dst_bf[1] not in virtual_stubs.get(dst_bf[0], {}):
                        _put_stub(dst_bf[0], dst_bf[1])
                else:
                    _remove_stub(dst_bf[0], dst_bf[1])

    orig_copy_item = getattr(dl, "copy_item", None)

    async def _wrapped_copy_item(message: Any) -> None:
        invalidate()
        src = str(message[1])
        dst = str(message[2])
        src_path = _resolve_dl_path(root_path, src)
        if snapshot is not None and snapshot.transfer(src, dst, copy=True, virtual_source=not src_path.exists()):
            if dl.post_file_receive is not None:
                dl.post_file_receive(dst, src)
            await dl.status_response(0)
            return
        if snapshot is not None:
            snapshot.transfer_directory(src, dst, copy=True)
        copied_meta: Optional[dict[str, Any]] = None
        if not src_path.exists():
            src_bf = _extract_bucket_and_fid(src, device_udid)
            if src_bf:
                copied_meta = virtual_stubs.get(src_bf[0], {}).get(src_bf[1])

        if callable(orig_copy_item):
            await orig_copy_item(message)
        else:
            await dl.status_response(0)

        dst_bf = _extract_bucket_and_fid(dst, device_udid)
        if dst_bf:
            if copied_meta is not None:
                _put_stub(dst_bf[0], dst_bf[1], dict(copied_meta))
            elif src_path.exists():
                discarded_set = getattr(dl, "_discarded_files", set())
                if Path(dst) in discarded_set:
                    if dst_bf[1] not in virtual_stubs.get(dst_bf[0], {}):
                        _put_stub(dst_bf[0], dst_bf[1])
                else:
                    _remove_stub(dst_bf[0], dst_bf[1])

    orig_cleanup = getattr(dl, "cleanup_discarded_files", None)
    if callable(orig_cleanup):
        def _wrapped_cleanup() -> None:
            invalidate()
            if snapshot is not None:
                snapshot.dirs.clear()
            # The driver also invokes cleanup on a locked-phone rejection.
            # No files arrived, so keep the previous index and stage intact.
            if not incoming and not getattr(dl, "_discarded_files", ()):
                orig_cleanup()
                return
            if progress:
                progress("cleanup", "Removing temporary files excluded from the backup…", 0)
            for rel_p in list(getattr(dl, "_discarded_files", ())):
                bf = _extract_bucket_and_fid(str(rel_p), device_udid)
                if bf and bf[1] not in virtual_stubs.get(bf[0], {}):
                    _put_stub(bf[0], bf[1])
            orig_cleanup()
            # Enumerate each bucket once instead of probing every missing file.
            for bkey in list(virtual_stubs):
                bmap = virtual_stubs[bkey]
                try:
                    with os.scandir(device_dir / bkey) as entries:
                        for entry in entries:
                            if entry.name in bmap and entry.is_file():
                                bmap.pop(entry.name)
                except FileNotFoundError:
                    pass
                if not bmap:
                    virtual_stubs.pop(bkey, None)
            if progress:
                progress("finalizing", "Finishing the iPhone backup and saving metadata…", 0)

        dl.cleanup_discarded_files = _wrapped_cleanup

    dl.contents_of_directory = _wrapped_contents_of_directory
    dl.remove_items = _wrapped_remove_items
    dl.move_items = _wrapped_move_items
    dl.copy_item = _wrapped_copy_item
    handlers = getattr(dl, "_dl_handlers", None)
    if isinstance(handlers, dict):
        if progress and callable(orig_download) and "DLMessageDownloadFiles" in handlers:
            handlers["DLMessageDownloadFiles"] = _wrapped_download
        handlers["DLContentsOfDirectory"] = _wrapped_contents_of_directory
        handlers["DLMessageRemoveItems"] = _wrapped_remove_items
        handlers["DLMessageMoveItems"] = _wrapped_move_items
        handlers["DLMessageCopyItem"] = _wrapped_copy_item
    return snapshot is not None


def extract_backup_file_id(backup_file: Any) -> str:
    """Extract the 40-char lowercase SHA-1 fileID from BackupFile.file_id or BackupFile.file_name."""
    fid = str(getattr(backup_file, "file_id", "") or "").strip().lower()
    if len(fid) == 40 and all(c in "0123456789abcdef" for c in fid):
        return fid
    fname = str(getattr(backup_file, "file_name", "") or "")
    if fname:
        base = Path(fname.replace("\\", "/")).name.lower()
        if len(base) == 40 and all(c in "0123456789abcdef" for c in base):
            return base
        m = _SHA1_HEX_RE.search(fname)
        if m:
            return m.group(1).lower()
    return ""


def _track_pick_receipts(dl: Any, pending: set[tuple[str, str]]) -> None:
    """Some DeviceLink versions warn and continue on a failed incoming file."""
    preserve = getattr(dl, "preserve_file", None)
    if not callable(preserve) or not hasattr(dl, "post_file_receive"):
        return
    received = dl.post_file_receive

    def track(file_name: str, device_name: str) -> bool:
        keep = preserve(file_name, device_name)
        if keep:
            pending.add((file_name, device_name))
        return keep

    def confirm(file_name: str, device_name: str) -> None:
        # DeviceLink also reports moves and copies. Match both names so an
        # unrelated operation on the same destination cannot confirm a receipt.
        pending.discard((file_name, device_name))
        if received is not None:
            received(file_name, device_name)

    dl.preserve_file = track
    dl.post_file_receive = confirm


def _matches_pick_file(backup_file: Any) -> bool:
    """Match only exact WhatsApp database identities. MobileBackup2 retains its own metadata."""
    domain = getattr(backup_file, "domain", None)
    rel = getattr(backup_file, "relative_path", None) or getattr(backup_file, "path", None)
    if domain and (domain not in WHATSAPP_IOS_DOMAINS or (rel and (domain, rel) not in _PICK_FILES)):
        return False
    fid = getattr(backup_file, "file_id", None)
    if fid:
        return str(fid).lower() in _PICK_IDS
    name = str(getattr(backup_file, "file_name", "") or "").replace("\\", "/")
    base = name.rsplit("/", 1)[-1].lower()
    if _HEX40_RE.fullmatch(base):
        return base in _PICK_IDS
    if (domain, rel) in _PICK_FILES:
        return True
    # Some APIs report only a canonical domain-path pair. A basename like
    # /private/.../ChatStorage.sqlite alone cannot establish ownership.
    for candidate in (getattr(backup_file, "device_name", ""), name):
        value = str(candidate or "").replace("\\", "/").lstrip("/")
        if value in _PICK_NAMES:
            return True
    return False


def _matches_selected_media(backup_file: Any, approved: frozenset[str]) -> bool:
    """No filename searches or general WhatsApp-domain fallback in the attachment pass."""
    fid = getattr(backup_file, "file_id", None)
    filename = str(getattr(backup_file, "file_name", "") or "").replace("\\", "/")
    basename = filename.rsplit("/", 1)[-1]
    if fid is not None and (not isinstance(fid, str) or not _HEX40_RE.fullmatch(fid)):
        return False
    if _HEX40_RE.fullmatch(basename):
        if fid and fid != basename:
            return False
        fid = basename
    elif filename and (fid or filename.lstrip("/") not in _PICK_NAMES):
        return False
    if fid and fid not in approved and fid not in _PICK_IDS:
        return False

    domain = getattr(backup_file, "domain", None)
    rel = getattr(backup_file, "relative_path", None)
    other_path = getattr(backup_file, "path", None)
    if rel and other_path and other_path != rel:
        return False
    rel = rel or other_path
    if domain and domain not in WHATSAPP_IOS_DOMAINS:
        return False
    # DeviceLink supplies opaque device names or canonical domain-path pairs.
    # Explicit metadata must agree with the approved digest when available.
    device_name = str(getattr(backup_file, "device_name", "") or "").lstrip("/")
    if device_name.startswith(("AppDomain", "HomeDomain", "RootDomain")):
        for known in WHATSAPP_IOS_DOMAINS:
            if device_name.startswith((known + "/", known + "-")):
                relative = device_name[len(known) + 1:]
                if (domain and domain != known) or (rel and rel != relative):
                    return False
                domain, rel = known, relative
                break
        else:
            return False
    if rel and fid:
        domains = (domain,) if domain else WHATSAPP_IOS_DOMAINS
        if not any(valid_file_id(dom, rel, fid) for dom in domains):
            return False
    if fid in approved:
        return True
    return _matches_pick_file(backup_file)


def matches_whatsapp_backup_file(
    backup_file: Any,
    *,
    include_media: bool = True,
    known_file_ids: Optional[set[str]] = None,
) -> bool:
    """Return True iff BackupFile belongs to WhatsApp across all Apple MobileBackup2 formats."""
    fid = extract_backup_file_id(backup_file)
    if fid:
        if fid in KNOWN_WHATSAPP_DB_FILE_IDS:
            return True
        if known_file_ids and fid in known_file_ids:
            return True

    compiled = re.compile(WHATSAPP_REGEX_WITH_MEDIA if include_media else WHATSAPP_REGEX_DB_ONLY)
    candidates: list[str] = []
    dev = getattr(backup_file, "device_name", None)
    if dev:
        candidates.append(str(dev))
    dom = getattr(backup_file, "domain", None)
    rel = getattr(backup_file, "relative_path", None) or getattr(backup_file, "path", None)
    if dom and rel:
        candidates.extend((f"{dom}/{rel}", f"{dom}-{rel}", str(rel)))
    elif rel:
        candidates.append(str(rel))
    elif dom:
        candidates.append(str(dom))
    fname = getattr(backup_file, "file_name", None)
    if fname:
        candidates.append(str(fname))
    return any(compiled.search(c) for c in candidates)


def _nonempty(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _has_staged_chatstorage_payload(backup_dir: Path) -> bool:
    if _nonempty(backup_dir / "ChatStorage.sqlite"):
        return True
    return any(
        _nonempty(backup_dir / fid[:2] / fid) or _nonempty(backup_dir / fid)
        for fid in CHATSTORAGE_FILE_IDS
    )


_DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _device_folder(root: Path, udid: str) -> Path:
    """A USB identifier must be a single, non-redirected directory component."""
    if not _DEVICE_ID.fullmatch(udid):
        raise ValueError("Invalid iPhone device identifier.")
    child = root.resolve() / udid
    if child.resolve() != child:
        raise ValueError("The iPhone backup directory must not redirect elsewhere.")
    return child


def _pick_payload(folder: Path) -> Optional[tuple[int, int, int]]:
    """Return the local ChatStorage file identity without reading or decrypting its contents."""
    if (folder / "Manifest.db").exists():
        candidates = [path for fid in CHATSTORAGE_FILE_IDS for path in (folder / fid[:2] / fid, folder / fid)]
    else:
        candidates = [folder / "ChatStorage.sqlite"]
    for path in candidates:
        if _nonempty(path) and path.resolve() == path:
            stat = path.stat()
            return stat.st_ino, stat.st_size, stat.st_mtime_ns
    return None


def _selected_media_snapshot(folder: Path, device: str) -> bool:
    """Require a finished Apple backup and positive device identity, never a folder-name guess."""
    if folder.resolve() != folder or not _safe_backup_entry(folder, directory=True):
        return False
    for name in ("Manifest.db", "Status.plist", "Manifest.plist"):
        if not _safe_backup_entry(folder / name) or not _nonempty(folder / name):
            return False
    if not _snapshot_finished(folder):
        return False
    # DeviceLink generates Info.plist with an installed-app inventory. It can
    # exceed the discovery reader's size limit even on a normal iPhone.
    ids = []
    encrypted = False
    for name in ("Manifest.plist", "Info.plist"):
        path = folder / name
        if name == "Info.plist" and not _safe_backup_entry(path):
            continue
        try:
            with path.open("rb") as stream:
                data = plistlib.load(stream)
        except (OSError, ValueError, TypeError, OverflowError, EOFError, ExpatError, IndexError, AttributeError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("Lockdown", {}), dict):
            return False
        if name == "Manifest.plist":
            encrypted = data.get("IsEncrypted", False)
            if not isinstance(encrypted, bool):
                return False
        lockdown = data.get("Lockdown", {})
        if "UniqueDeviceID" in lockdown:
            ids.append(lockdown["UniqueDeviceID"])
        ids.extend(data[key] for key in ("Unique Identifier", "Target Identifier") if key in data)
    if not ids or any(not isinstance(value, str) or value.casefold() != device.casefold() for value in ids):
        return False
    if not encrypted and not _is_sqlite_file(folder / "Manifest.db"):
        return False
    for fid in CHATSTORAGE_FILE_IDS:
        path = _selected_payload(folder, fid)
        if path and _nonempty(path) and (encrypted or _is_sqlite_file(path)):
            return True
    return False


def _checkpoint(root: Path, udid: str) -> Path:
    # Outside the device directory scanned by MobileBackup2.
    if not _DEVICE_ID.fullmatch(udid):
        raise ValueError("Invalid iPhone device identifier.")
    return root / (".wv-transfer-" + udid.lower())


def _write_checkpoint(root: Path, udid: str, value: bytes) -> None:
    path = _checkpoint(root, udid)
    tmp = tempfile.NamedTemporaryFile(dir=root, suffix=".tmp", delete=False)
    try:
        with tmp:
            tmp.write(value)
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _transfer_state(root: Path, udid: str) -> str:
    if not _DEVICE_ID.fullmatch(udid):
        return "incomplete"
    try:
        with _checkpoint(root, udid).open("rb") as file:
            value = file.read(16)
    except FileNotFoundError:
        return "legacy"
    except OSError:
        return "incomplete"
    return {b"media": "media", b"database": "database"}.get(value, "incomplete")


def _interrupted(folder: Path, device: str) -> bool:
    # MobileBackup2 normally creates a UDID child. Some CLI versions
    # put the backup itself in the destination directory instead.
    # An interrupted transfer can leave the previous device's plist in place.
    identities = {device}
    if _DEVICE_ID.fullmatch(folder.name):
        identities.add(folder.name)
    return any(
        _transfer_state(root, identity) == "incomplete"
        for root in (folder.parent, folder)
        for identity in identities
    )


def _snapshot_status(folder: Path) -> dict[str, Any]:
    """Status can be temporarily empty or incomplete while iOS replaces it."""
    try:
        with (folder / "Status.plist").open("rb") as file:
            info = plistlib.load(file)
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException, EOFError, ExpatError):
        return {}


def _snapshot_finished(folder: Path) -> bool:
    if not (folder / "Status.plist").exists():
        return True  # Older backups and direct SQLite imports have no status file.
    return _snapshot_status(folder).get("SnapshotState") == "finished"


def _guard_device_writes(dl: Any, mark_incomplete: Callable[[], None]) -> None:
    """Keep the last good checkpoint during read-only negotiation, even on process exit."""
    handlers = getattr(dl, "_dl_handlers", None)
    if not isinstance(handlers, dict) or "DLMessageUploadFiles" not in handlers:
        mark_incomplete()  # Unknown transport. Fall back to the conservative behavior.
        return
    for command, handler in handlers.items():
        if command in {"DLMessageGetFreeDiskSpace", "DLMessageDownloadFiles", "DLContentsOfDirectory"}:
            continue

        async def guarded(message, original=handler):
            mark_incomplete()
            return await original(message)

        handlers[command] = guarded


PROGRESS_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
KEPT_BYTES_RE = re.compile(r"kept[:=\s]+(\d+(?:\.\d+)?)\s*(B|KB|MB|GB)", re.IGNORECASE)
DISCARDED_RE = re.compile(r"(?:discarded|skipped)[:=\s]+(\d+)", re.IGNORECASE)

UNIT_MULT = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}


class _DirectAPIUnavailable(Exception):
    """Raised only when direct pymobiledevice3 Python API cannot be imported or bound."""


class _PickerNotice(RuntimeError):
    """Safe to surface to the user, unlike arbitrary USB provider exceptions."""


class _AutomaticBackupNotice(RuntimeError):
    """A fixed explanation for an automatic transfer stopped before any writes."""


def pymobiledevice3_executable() -> Optional[str]:
    """Locate the pymobiledevice3 CLI executable if installed."""
    found = shutil.which("pymobiledevice3")
    if found:
        return found
    # Also check sibling Scripts/bin directory of the active Python interpreter
    exe_dir = Path(sys.executable).resolve().parent
    for name in ("pymobiledevice3", "pymobiledevice3.exe"):
        cand = exe_dir / name
        if cand.is_file():
            return str(cand)
    return None


def is_pymobiledevice3_available() -> bool:
    if pymobiledevice3_executable():
        return True
    try:
        __import__("pymobiledevice3")
        return True
    except ImportError:
        return False


def has_prior_backup(target_dir: Path, udid: str = "", *, include_media: bool = True) -> bool:
    """Only a finished backup for this device can support an incremental run."""
    root = Path(target_dir).resolve()
    if not root.is_dir():
        return False
    device = udid.strip()
    if not device:
        candidates = [d for d in [root, *root.iterdir()] if (d / "Manifest.plist").is_file()]
        if len(candidates) != 1:
            return False
        device, _ = _read_backup_device_meta(candidates[0])
    state = _transfer_state(root, device)
    if state == "incomplete" or (include_media and state == "database"):
        return False
    nested = _device_folder(root, device)
    folder = nested if nested.is_dir() else root
    return (
        _nonempty(folder / "Manifest.plist")
        and _read_backup_device_meta(folder)[0].casefold() == device.casefold()
        and _snapshot_finished(folder)
        and _has_staged_chatstorage_payload(folder)
    )


def iter_cr_lf_lines(stream: Any, chunk_size: int = 512) -> Iterator[str]:
    """Incrementally read raw chunks and split on both \r and \n so progress bars stream live."""
    buf = ""
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        if isinstance(chunk, bytes):
            text = chunk.decode("utf-8", errors="replace")
        else:
            text = str(chunk)
        buf += text
        parts = re.split(r"[\r\n]+", buf)
        buf = parts.pop()
        for part in parts:
            cleaned = part.strip()
            if cleaned:
                yield cleaned
    tail = buf.strip()
    if tail:
        yield tail


def _scan_staging_disk(target_dir: Path) -> tuple[int, int]:
    """Count staged files and total bytes on disk under target_dir."""
    files = 0
    total_bytes = 0
    root = Path(target_dir)
    if not root.is_dir():
        return (0, 0)
    # Windows directory entries already contain size. A separate Path.stat
    # per file was competing with the USB worker for every single move.
    pending = [root]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if getattr(info, "st_file_attributes", 0) & 0x400:  # Windows reparse point
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        elif (entry.is_file(follow_symlinks=False) and not entry.name.endswith(".tmp")
                              and entry.name != VIRTUAL_STUBS_FILENAME and not entry.name.startswith(".wv-transfer-")):
                            total_bytes += info.st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return (files, total_bytes)


def detect_usb_devices(timeout_s: float = 8.0, *, usb_only: bool = False) -> dict[str, Any]:
    """Detect iPhones connected over USB via pymobiledevice3 usbmux list."""
    exe = pymobiledevice3_executable()
    available = is_pymobiledevice3_available()
    if not available:
        return {
            "available": False,
            "devices": [],
            "message": "Install optional USB tool: pip install pymobiledevice3",
        }

    cmd = [exe, "usbmux", "list"] if exe else [sys.executable, "-m", "pymobiledevice3", "usbmux", "list"]
    if usb_only:
        if any(":" in os.environ.get(k, "") for k in ("USBMUXD_SOCKET_ADDRESS", "PYMOBILEDEVICE3_USBMUX")):
            return {"available": False, "devices": [], "message": "Use a local USB connection to the iPhone."}
        cmd.append("--usb")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except Exception as exc:
        return {
            "available": True,
            "devices": [],
            "message": f"USB detection unavailable: {exc}",
        }

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return {
            "available": True,
            "devices": [],
            "message": err or "Could not query USB devices. Ensure iPhone is unlocked and trusted.",
        }

    try:
        raw_list = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        raw_list = []

    devices: list[dict[str, Any]] = []
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            udid = item.get("UniqueDeviceID") or item.get("Identifier") or item.get("SerialNumber") or ""
            devices.append({
                "udid": str(udid),
                "name": str(item.get("DeviceName") or "iPhone"),
                "product_type": str(item.get("ProductType") or "iPhone"),
                "ios_version": str(item.get("ProductVersion") or ""),
                "connection_type": str(item.get("ConnectionType") or "USB"),
            })

    msg = (
        f"Found {len(devices)} connected iPhone(s)."
        if devices
        else "No iPhone detected over USB. Plug in via cable, unlock iPhone, and tap Trust."
    )
    return {"available": True, "devices": devices, "message": msg}


def build_filtered_backup_command(
    staging_dir: Path,
    *,
    udid: Optional[str] = None,
    include_media: bool = True,
    incremental: bool = True,
    encrypted: bool = False,
) -> list[str]:
    """Build a pymobiledevice3 backup2 command strictly filtered to WhatsApp domains.

    IMPORTANT: Backup passwords are NEVER included in CLI arguments (they are supplied
    only over stdin/memory at runtime so they never appear in process lists or logs).
    """
    exe = pymobiledevice3_executable()
    base = [exe] if exe else [sys.executable, "-m", "pymobiledevice3"]
    regex = WHATSAPP_REGEX_WITH_MEDIA if include_media else WHATSAPP_REGEX_DB_ONLY

    cmd = [*base, "backup2", "backup"]
    if udid and udid.strip():
        cmd.extend(["--udid", udid.strip()])
    if not incremental:
        cmd.append("--full")
    cmd.extend(["--only-regex", regex])
    # Always pass staging_dir as the final positional destination
    cmd.append(str(Path(staging_dir)))
    return cmd


def parse_usb_progress_line(line: str, state: dict[str, Any]) -> dict[str, Any]:
    """Update live progress counters from a pymobiledevice3 output line."""
    text = (line or "").strip()
    if not text:
        return state

    low = text.lower()
    m_pct = PROGRESS_PCT_RE.search(text)
    if m_pct:
        try:
            pct = max(0.0, min(100.0, float(m_pct.group(1))))
            state["percent"] = pct
        except ValueError:
            pass

    m_kept = KEPT_BYTES_RE.search(text)
    if m_kept:
        val = float(m_kept.group(1))
        unit = m_kept.group(2).upper()
        state["kept_bytes"] = int(val * UNIT_MULT.get(unit, 1))

    m_disc = DISCARDED_RE.search(text)
    if m_disc:
        state["discarded_files"] = int(m_disc.group(1))

    # Track domain hits / skips when verbose file paths appear
    if any(dom.lower() in low for dom in WHATSAPP_IOS_DOMAINS) or "chatstorage.sqlite" in low:
        state["kept_files"] = int(state.get("kept_files", 0)) + 1
    elif ("appdomain-" in low or "cameraroll" in low or "mediadomain" in low) and "whatsapp" not in low:
        state["discarded_files"] = int(state.get("discarded_files", 0)) + 1

    if "finaliz" in low or "manifest" in low:
        state["phase"] = "finalizing"
    elif "passcode" in low or "unlock" in low or "trust" in low:
        state["phase"] = "waiting_passcode"
    elif "backup" in low or "transfer" in low or "receiving" in low or m_pct:
        state["phase"] = "streaming"

    return state


def _read_backup_device_meta(backup_dir: Path) -> tuple[str, str]:
    """Read (udid, device_name) from Manifest.plist or Info.plist if available."""
    udid = backup_dir.name
    device_name = ""
    for fname in ("Manifest.plist", "Info.plist"):
        fpath = backup_dir / fname
        if not fpath.is_file():
            continue
        try:
            with fpath.open("rb") as f:
                plist = plistlib.load(f)
            if not isinstance(plist, dict):
                continue
            lockdown = plist.get("Lockdown")
            if isinstance(lockdown, dict):
                if lockdown.get("UniqueDeviceID"):
                    udid = str(lockdown["UniqueDeviceID"])
                if lockdown.get("DeviceName"):
                    device_name = str(lockdown["DeviceName"])
            if plist.get("Unique Identifier") and udid == backup_dir.name:
                udid = str(plist["Unique Identifier"])
            if plist.get("Device Name") and not device_name:
                device_name = str(plist["Device Name"])
        except Exception:
            continue
    return udid, device_name


def _staged_kind(folder: Path) -> str:
    if not _snapshot_finished(folder):
        return "none"
    if (folder / "Manifest.db").exists():
        return "itunes_backup" if _nonempty(folder / "Manifest.db") else "none"
    return "ios_sqlite" if _nonempty(folder / "ChatStorage.sqlite") else "none"


def find_staged_whatsapp_source(
    staging_dir: Path, udid: str = "", *, after_transfer: bool = False,
) -> tuple[str, Optional[Path]]:
    """Resolve one backup without guessing between devices or searching partial snapshots."""
    root = Path(staging_dir).resolve()
    if not root.is_dir():
        return "none", None
    if udid:
        nested = _device_folder(root, udid)
        candidates = [nested if nested.is_dir() else root]
    elif _staged_kind(root) != "none":
        candidates = [root]
    else:
        candidates = [d for d in root.iterdir() if d.is_dir() and d.resolve() == d]
    matches = []
    for folder in candidates:
        kind = _staged_kind(folder)
        if kind == "none":
            continue
        device, _ = _read_backup_device_meta(folder)
        if udid and device.casefold() != udid.casefold():
            raise ValueError("Staged backup belongs to a different iPhone.")
        if not after_transfer and _interrupted(folder, device):
            continue
        matches.append((kind, folder if kind == "itunes_backup" else folder / "ChatStorage.sqlite"))
    if len(matches) > 1:
        raise ValueError("Multiple iPhone backups found. Select a specific staged backup.")
    return matches[0] if matches else ("none", None)


_STAGES = {
    "connecting": "Connecting to iPhone", "waiting_unlock": "Waiting for unlock",
    "waiting_passcode": "Requested iPhone confirmation", "preparing": "Preparing backup",
    "sending_index": "Sending previous index", "comparing": "Index sent, waiting for changes",
    "listing": "Responded to a file list request", "streaming": "Receiving files",
    "returning_index": "Sending index after file transfer", "index_returned": "Index returned to iPhone",
    "reindexing": "Updating index for next backup",
    "moving": "Moving files", "cleanup": "Cleaning up temporary files",
    "indexing": "Preparing backup index", "verifying": "Verifying backup",
    "opening": "Opening saved backup", "importing": "Importing messages",
    "saving": "Saving messages", "archiving": "Updating AI archive", "syncing": "Syncing",
    "waiting_device": "Waiting for iPhone", "sending": "Sending requested data",
    "updating": "Applying removals", "finalizing": "Finalizing backup",
    "awaiting_password": "Backup saved, password needed", "choose_chats": "Ready to choose chats",
    "stopping": "Stopping", "cancelled": "Cancelled", "completed": "Completed",
    "error": "Error", "idle": "Idle",
}


@dataclass
class USBJobState:
    status: str = "idle"  # idle | running | importing | completed | error | cancelled
    phase: str = "idle"
    percent: float = 0.0
    kept_bytes: int = 0
    exact_bytes: bool = False
    backup_folder: str = ""
    kept_files: int = 0
    discarded_files: int = 0
    udid: str = ""
    include_media: bool = False
    incremental: bool = True
    transfer_mode: str = ""
    mode_confirmed: bool = False
    full_reason: str = ""
    backup_saved: bool = False
    staged_import: bool = False
    last_activity: float = 0.0
    pick_chats: bool = False
    saved_usb: bool = False
    automatic: bool = False
    first_media: bool = False
    media_notice: str = ""
    credential_notice: str = ""
    ready_path: str = ""
    protected_backup: bool = False
    previous_path: str = ""
    message: str = "Ready for an iPhone backup. Files are filtered on this computer."
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    last_report: Optional[dict[str, Any]] = None
    logs: list[str] = field(default_factory=list)
    log_session: str = field(default_factory=lambda: os.urandom(12).hex())
    milestones: dict[str, float] = field(default_factory=dict)
    directory_requests: int = 0
    list_hits: int = 0
    timings: dict[str, float] = field(default_factory=dict)
    archive_counts: tuple[int, int, int, int] | None = None
    index_entries: int = 0
    index_repair: bool = False
    failure_stage: str = ""

    def mark(self, phase: str) -> None:
        # First occurrence only. Repeated file batches cannot evict startup timings.
        if phase in _STAGES and phase not in self.milestones:
            self.milestones[phase] = time.time()

    def diagnostic_log(self) -> str:
        """Produce shareable diagnostics without copying raw driver output or paths."""
        if self.status == "idle":
            return ""
        now = self.finished_at or time.time()
        start = self.started_at or now
        mode = {"full": "Full", "incremental": "Incremental" if self.mode_confirmed else "Pending"}.get(
            self.transfer_mode, "Pending"
        )
        lines = [
            f"WhatsApp Vault v{__version__} | Backup log",
            time.strftime("Started %Y-%m-%d %H:%M:%S local", time.localtime(start)),
            "Saved backup import" if self.staged_import else
            f"USB | Requested {'incremental' if self.incremental else 'full'} | Mode: {mode} | "
            f"Media {'on' if self.include_media else 'off'}",
            f"Stage: {_STAGES.get(self.phase, 'Unknown')} | Elapsed: {max(0, int(now-start))}s",
        ]
        if self.failure_stage:
            lines.append("Stopped during: " + _STAGES.get(self.failure_stage, "Unknown"))
        if not self.staged_import:
            if self.full_reason in {
                "The last transfer was interrupted", "The previous backup excluded media",
                "No complete matching backup for this iPhone",
                "iPhone reported a full backup after a request for changes",
            }:
                lines.append(self.full_reason)
            lines.extend([
                f"Index entries: {self.index_entries} | Repair attempted: {self.index_repair}",
                f"File lists sent: {self.directory_requests} | Backup saved: {self.backup_saved}",
                f"Kept: {self.kept_files} files ({self.kept_bytes} bytes) | Skipped: {self.discarded_files}",
            ])
            sent = self.milestones.get("comparing")
            if sent:
                first = self.milestones.get("streaming")
                lines.append(f"After index to {'first files' if first else 'current stage'}: "
                             f"{max(0, int((first or now) - sent))}s")
            t = self.timings
            if "memory_skips" in t:
                lines.append(f"Skipped without temporary files: {int(t['memory_skips'])}")
            if t:
                lines.extend([
                    f"File lists: {self.list_hits} reused | Build: {t.get('list_build',0):.2f}s | "
                    f"Send: {t.get('list_send',0):.2f}s",
                    f"Index send: {t.get('index_send',0):.2f}s | Return: {t.get('index_return',0):.2f}s",
                    f"Waiting for USB commands during comparison: {t.get('compare_wait',0):.2f}s | "
                    f"After index return: {t.get('final_wait',0):.2f}s",
                ])
        if self.archive_counts:
            total, reused, messages, written = self.archive_counts
            lines.append(f"AI archive: {total-reused} of {total} months updated | "
                         f"{messages} messages reused | {written} files written")
        if self.last_activity and self.status in ("running", "importing"):
            lines.append(f"Last activity: {max(0, int(now-self.last_activity))}s ago")
            if self.percent > 0:
                lines.append(f"Step progress: {self.percent:.1f}%")
        lines.append("Timeline (first occurrence)")
        for key, stamp in self.milestones.items():
            if key in _STAGES:
                lines.append(f"+{max(0, int(stamp-start))}s  {_STAGES[key]}")
        if self.finished_at:
            lines.append(f"+{max(0, int(now-start))}s  {_STAGES.get(self.phase, 'Stopped')}")
        return "\n".join(lines)

    def to_dict(self, log_from: int = 0) -> dict[str, Any]:
        return {
            "status": self.status,
            "stage_label": _STAGES.get(self.phase, self.phase),
            "phase": self.phase,
            "percent": round(self.percent, 1),
            "kept_bytes": self.kept_bytes,
            "exact_bytes": self.exact_bytes,
            "backup_folder": self.backup_folder,
            "kept_files": self.kept_files,
            "discarded_files": self.discarded_files,
            "udid": self.udid,
            "include_media": self.include_media,
            "automatic": self.automatic,
            "media_notice": self.media_notice,
            "incremental": self.incremental,
            "transfer_mode": self.transfer_mode,
            "mode_confirmed": self.mode_confirmed,
            "full_reason": self.full_reason,
            "backup_saved": self.backup_saved,
            "staged_import": self.staged_import,
            "activity_age": max(0, int(time.time() - self.last_activity)) if self.last_activity else 0,
            "pick_chats": self.pick_chats,
            "ready_path": self.ready_path,
            "credential_notice": self.credential_notice,
            "protected_backup": self.protected_backup,
            "previous_path": self.previous_path,
            "message": self.message,
            "elapsed": max(0, int((self.finished_at or time.time()) - self.started_at)) if self.started_at else 0,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_report": self.last_report,
            "logs": self.logs[log_from:],
            "log_session": self.log_session,
            "log_from": log_from,
            "diagnostic_log": self.diagnostic_log(),
            "directory_requests": self.directory_requests,
            "list_hits": self.list_hits,
            "index_returned_at": self.milestones.get("index_returned"),
            "index_sent_at": self.milestones.get("comparing"),
            "first_files_at": self.milestones.get("streaming"),
        }


class _DeviceLocked(Exception):
    pass


def _device_locked(error: object) -> bool:
    if type(error).__name__ in {"PasswordRequiredError", "PasscodeRequiredError", "PairingDialogResponsePendingError"}:
        return True
    message = str(error).casefold()
    return bool(re.search(r"mberrordomain/208\b", message)) or (
        "device locked" in message and bool(re.search(r"""errorcode['"]?\s*[:=]\s*208\b""", message))
    )


class USBSyncManager:
    """Manages filtered iPhone USB backup runs in the background."""

    def __init__(
        self,
        db: VaultDB,
        staging_root: Path,
        on_import_complete: Optional[Callable[[ImportReport], None]] = None,
    ) -> None:
        self.db = db
        self._local_staging = Path(staging_root)
        self._last_staging = self._local_staging
        self.credential_root = self._local_staging.parent
        self._local_staging.mkdir(parents=True, exist_ok=True)
        self.on_import_complete = on_import_complete
        self._lock = threading.RLock()
        self._state = USBJobState()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._cancel_event = threading.Event()
        self.last_import_hooks: Any = None
        self._worker: Optional[threading.Thread] = None
        self._transfer_root: Path | None = None
        self._prior_status: dict[str, Any] = {}
        self._manual_import = False
        self._refresh: PickerRefresh | None = None
        if not getattr(db, "external", None) or db.external.connected():
            self._last_staging = self.staging_root
            self._recover_picker()

    @property
    def staging_root(self):
        external = getattr(self.db, "external", None)
        if external and external.binding:
            return external.root() / "usb_staging"
        return self._local_staging

    def storage_changed(self):
        """Keep a password-pending import attached to its verified drive after remount."""
        with self._lock:
            current = self.staging_root
            if current == self._last_staging or (self._worker and self._worker.is_alive()):
                return
            for attribute in ("ready_path", "backup_folder"):
                value = getattr(self._state, attribute)
                if value and Path(value).is_relative_to(self._last_staging):
                    setattr(self._state, attribute, str(current / Path(value).relative_to(self._last_staging)))
            self._last_staging = current

    def _recover_picker(self) -> None:
        """Recover an interrupted pair of folder renames before offering staged imports."""
        from .picker_refresh import picker_lock, recover

        root = self.staging_root.resolve() / _PICK_DIR
        if not root.is_dir():
            return
        try:
            with picker_lock(root):
                result = recover(root)
        except (OSError, RuntimeError, ValueError):
            # A second instance can own the lock. Never interfere with its
            # transfer. Recheck under lock before starting any new picker job.
            return
        if result and result[1]:
            device = result[0]
            folder = root / device
            if self._pick_ready(folder, device):
                self._state = USBJobState(
                    status="error", phase="error", pick_chats=True, include_media=False, udid=device,
                    previous_path=str(folder), protected_backup=True, finished_at=time.time(),
                    message="The last sync stopped early. Your previous chat backup is available.",
                )

    def _append_log_unlocked(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        stamp = time.strftime("%H:%M:%S", time.localtime())
        self._state.logs.append(f"[{stamp}] {clean}")

    def get_state(self, log_session: str = "", log_from: int = 0) -> dict[str, Any]:
        with self._lock:
            if log_session != self._state.log_session or not 0 <= log_from <= len(self._state.logs):
                log_from = 0
            snapshot = self._state.to_dict(log_from)
            if self._state.last_report and isinstance(self.last_import_hooks, dict):
                snapshot["archive_warning"] = any(self.last_import_hooks.get(key) for key in
                                                  ("ai_archive_error", "compact_error"))
            return snapshot

    def is_pick_chats_path(self, path: str | Path) -> bool:
        """The same selection policy applies to all aliases of a staged pick source."""
        return Path(path).expanduser().resolve().is_relative_to(self.staging_root.resolve() / _PICK_DIR)

    def check_picker_preview(self, folder: Path) -> None:
        """Raw picker paths and unpublished workspaces must not bypass the staging check."""
        root = self.staging_root.resolve() / _PICK_DIR
        if (folder.parent != root or not _DEVICE_ID.fullmatch(folder.name)
                or not self._pick_ready(folder, folder.name) or _interrupted(folder, folder.name)
                or not _snapshot_finished(folder)
                or _read_backup_device_meta(folder)[0].casefold() != folder.name.casefold()):
            raise ValueError("Choose a finished chat selection backup from the list.")

    def _pick_ready(self, folder: Path, device: str) -> bool:
        return (
            folder.parent == self.staging_root.resolve() / _PICK_DIR
            and folder.name.casefold() == device.casefold()
            and _transfer_state(folder.parent, device) == "database"
            and _pick_payload(folder) is not None
        )

    def list_staged_backups(self, *, summary: dict | None = None) -> list[dict[str, Any]]:
        """Scan staging_root for already-downloaded USB backups ready for direct import."""
        root = self.staging_root.resolve()
        if not root.is_dir():
            return []

        # The native picker needs metadata only. Counting every file can stall
        # discovery on a large media backup.
        def skipped(reason):
            if summary is not None:
                summary[reason] = summary.get(reason, 0) + 1

        candidates: list[Path] = []
        seen: set[Path] = set()

        def _is_backup_root(d: Path) -> bool:
            return (
                (d / "Manifest.db").is_file()
                or (d / "ChatStorage.sqlite").is_file()
            )

        def _add_candidate(d: Path) -> None:
            try:
                resolved = d.resolve()
            except OSError:
                return
            if resolved in seen or not resolved.is_relative_to(root):
                return
            seen.add(resolved)
            candidates.append(resolved)

        if _is_backup_root(root):
            _add_candidate(root)
            # Legacy CLI snapshots can occupy the staging root itself.
            for parent in (root / _PICK_DIR, root / _QUICK_DIR):
                if parent.is_dir() and parent.resolve() == parent:
                    for child in parent.iterdir():
                        if child.is_dir() and _is_backup_root(child):
                            _add_candidate(child)
        else:
            try:
                children = sorted(root.iterdir())
            except OSError:
                skipped("unreadable")
                children = []
            for child in children:
                if not child.is_dir():
                    continue
                if _is_backup_root(child):
                    _add_candidate(child)
                    continue
                try:
                    grandchildren = sorted(child.iterdir())
                except OSError:
                    skipped("unreadable")
                    grandchildren = []
                for grand in grandchildren:
                    if grand.is_dir() and _is_backup_root(grand):
                        _add_candidate(grand)

        entries: list[dict[str, Any]] = []
        for bdir in candidates:
            udid, device_name = _read_backup_device_meta(bdir)
            if _staged_kind(bdir) == "none" or _interrupted(bdir, udid):
                skipped("incomplete")
                continue
            pick = self.is_pick_chats_path(bdir)
            if pick and not self._pick_ready(bdir, udid):
                skipped("incomplete")
                continue
            file_count, size_bytes = _scan_staging_disk(bdir) if summary is None else (None, None)
            encrypted = is_ios_backup_encrypted(bdir)
            mtimes: list[float] = []
            for marker in ("Manifest.db", "Manifest.plist", "ChatStorage.sqlite"):
                mp = bdir / marker
                if mp.is_file():
                    try:
                        mtimes.append(mp.stat().st_mtime)
                    except OSError:
                        pass
            if not mtimes:
                try:
                    mtimes.append(bdir.stat().st_mtime)
                except OSError:
                    mtimes.append(0.0)
            entries.append({
                "udid": udid,
                "device_name": device_name,
                "path": str(bdir),
                "pick_chats": pick,
                "quick": bdir.is_relative_to(root / _QUICK_DIR),
                "size_bytes": size_bytes,
                "file_count": file_count,
                "encrypted": encrypted,
                "updated_at": max(mtimes),
            })

        entries.sort(key=lambda item: float(item.get("updated_at") or 0.0), reverse=True)
        return entries

    def _remember_verified(self, callback, folder: Path, password: str | None) -> None:
        if callback is None or not password:
            return
        # Do not persist an unused or unverified password. Storage failure must
        # never turn an already successful import into a failed job.
        try:
            if not is_ios_backup_encrypted(folder):
                return
            device, _ = _read_backup_device_meta(folder)
            saved = callback(device, password)
        except Exception:
            saved = False
        with self._lock:
            self._state.credential_notice = (
                "Password saved in Windows for this iPhone." if saved else
                "Password was not saved. Check Windows Credential Manager before the next backup."
            )
            self._append_log_unlocked(self._state.credential_notice)

    def import_staged_backup(
        self,
        *,
        path: Optional[str] = None,
        udid: Optional[str] = None,
        backup_password: Optional[str] = None,
        include_jids: Optional[Iterable[str]] = None,
        ready_session: str | None = None,
        remember_verified: Callable[[str, str], bool] | None = None,
    ) -> ImportReport:
        """Import an already-downloaded USB staging backup directly without re-running USB transfer."""
        root = self.staging_root.resolve()
        with self._lock:
            self._check_idle()
            previous = self._state
            if ready_session is not None:
                if (not ready_session or previous.log_session != ready_session or not path
                        or previous.ready_path != path or not previous.backup_saved or previous.pick_chats
                        or include_jids is not None or not previous.udid
                        or previous.udid.casefold() != (udid or "").casefold()):
                    raise ValueError("The saved backup changed. Review it before importing.")
            self._manual_import = True
            self._state = USBJobState(
                status="importing", phase="opening", staged_import=True, started_at=time.time(),
                udid=udid or "",
                message="Opening the saved backup and reading its WhatsApp database…",
            )
            if path and path == previous.ready_path:
                self._state.logs = previous.logs
                self._state.log_session = previous.log_session
            self._append_log_unlocked(self._state.message)
        pw_in_memory = backup_password
        try:
            target_dir: Optional[Path] = None
            if path and str(path).strip():
                cand = Path(str(path).strip()).expanduser().resolve()
                if not cand.is_relative_to(root):
                    raise ValueError("Staged backup path must stay inside the local USB staging directory.")
                if not cand.exists() or not cand.is_dir():
                    raise FileNotFoundError(f"Staged backup folder not found: {cand}")
                target_dir = cand
            else:
                staged = self.list_staged_backups()
                if udid and str(udid).strip():
                    want = str(udid).strip().casefold()
                    staged = [item for item in staged if item["udid"].casefold() == want]
                    if not staged:
                        raise FileNotFoundError("No staged USB backup found for this iPhone.")
                if len(staged) > 1:
                    raise ValueError("Multiple iPhone backups found. Select a specific staged backup.")
                elif staged:
                    target_dir = Path(staged[0]["path"])
                else:
                    raise FileNotFoundError(
                        "No already-downloaded USB backup found on disk. Run a USB backup first."
                    )

            kind, src_path = find_staged_whatsapp_source(target_dir, (udid or "").strip())
            pick = bool(src_path and self.is_pick_chats_path(src_path))
            if ready_session is not None and (pick or src_path != Path(path)):
                raise ValueError("The completed backup is no longer available at that location.")
            text_only = pick or bool(src_path and src_path.is_relative_to(root / _QUICK_DIR))
            if pick:
                folder = src_path if kind == "itunes_backup" else src_path.parent
                if not self._pick_ready(folder, _read_backup_device_meta(folder)[0]):
                    raise ValueError("The chat selection backup is incomplete. Reconnect the iPhone and retry.")
                if include_jids is None or isinstance(include_jids, (str, bytes)):
                    raise ValueError("Select at least one chat before importing this backup.")
                include_jids = [jid.strip() for jid in include_jids if isinstance(jid, str) and jid.strip()]
                if not include_jids:
                    raise ValueError("Select at least one chat before importing this backup.")
            with self._lock:
                self._state.backup_saved = bool(src_path)
                if src_path and not pick and include_jids is None:
                    self._state.ready_path = str(src_path if kind == "itunes_backup" else src_path.parent)
                    self._state.udid = _read_backup_device_meta(Path(self._state.ready_path))[0]
                self._state.pick_chats = pick
                self._state.include_media = not text_only
            if kind == "itunes_backup" and src_path:
                report = import_itunes_backup_folder(
                    self.db,
                    src_path,
                    source="ios_usb",
                    include_jids=include_jids,
                    backup_password=pw_in_memory,
                    whatsapp_text_only=text_only,
                    progress_callback=self._import_progress,
                )
            elif kind == "ios_sqlite" and src_path:
                report = import_chatstorage_sqlite(
                    self.db,
                    src_path,
                    media_root=None if text_only else src_path.parent,
                    source="ios_usb",
                    include_jids=include_jids,
                    _whatsapp_text_only=text_only,
                    progress_callback=self._import_progress,
                )
            else:
                raise FileNotFoundError(
                    f"No WhatsApp backup files (Manifest.db or ChatStorage.sqlite) found in {target_dir}."
                )

            if kind == "itunes_backup" and not pick and include_jids is None:
                self._remember_verified(remember_verified, src_path, pw_in_memory)
            hooks = None
            if self.on_import_complete:
                self._phase("saving", "Messages imported. Finishing the vault update…")
                hooks = self.on_import_complete(report)
            self.last_import_hooks = hooks

            with self._lock:
                if self._manual_import:
                    self._state.status = "completed"
                    self._state.phase = "completed"
                    self._state.pick_chats = pick
                    self._state.ready_path = ""
                    self._state.previous_path = ""
                    self._state.protected_backup = False
                    self._state.percent = 100.0
                    self._state.kept_bytes = max(self._state.kept_bytes, report.kept_bytes)
                    self._state.discarded_files = max(self._state.discarded_files, report.discarded_files)
                    self._state.last_report = report.to_dict()
                    self._state.finished_at = time.time()
                    self._state.message = report.detail
                    self._append_log_unlocked(f"Imported already-downloaded backup: {report.detail}")

            return report
        except Exception as exc:
            with self._lock:
                self._state.failure_stage = self._state.phase
                self._state.status = self._state.phase = "error"
                self._state.finished_at = time.time()
                self._state.message = "Import stopped. Review the saved backup and the import details."
                if self._state.ready_path and str(exc) == INCORRECT_PASSPHRASE_MSG:
                    self._state.phase = "awaiting_password"
                    self._state.message = "Incorrect backup password. Enter it again to finish without another transfer."
                self._state.percent = 0
                self._append_log_unlocked(self._state.message)
            raise
        finally:
            pw_in_memory = None
            backup_password = None
            with self._lock:
                self._manual_import = False

    def _check_idle(self) -> None:
        if self._manual_import or (self._worker and self._worker.is_alive()):
            raise RuntimeError("A USB operation is still running. Wait for it to finish.")

    def selected_media_device(self, path: str | Path) -> str:
        """Bind an attachment request to a finished, database-only picker snapshot."""
        with self._lock:
            self._check_idle()
            folder = Path(path).absolute()
            device = folder.name
            if (folder.parent != self.staging_root.resolve() / _PICK_DIR
                    or not _DEVICE_ID.fullmatch(device)
                    or not _selected_media_snapshot(folder, device)
                    or not self._pick_ready(folder, device)
                    or _interrupted(folder, device)):
                raise ValueError("Choose a completed Sync & Pick Chats iPhone backup first.")
            return device

    @contextmanager
    def previous_import_session(self):
        with self._lock:
            self._check_idle()
            self._manual_import = True
        try:
            yield
        finally:
            with self._lock:
                self._manual_import = False

    @contextmanager
    def local_originals_session(self, path: str) -> Iterator[str]:
        """Keep the picker and any standard USB donor still while matching or importing."""
        from .picker_refresh import picker_lock

        with self._lock:
            device = self.selected_media_device(path)
            self._manual_import = True
        try:
            with picker_lock(self.staging_root.resolve() / _PICK_DIR):
                yield device
        finally:
            with self._lock:
                self._manual_import = False

    def start_selected_media(
        self,
        *,
        path: str,
        file_ids: set[str],
        backup_password: Optional[str],
        on_ready: Callable[[Path], ImportReport],
    ) -> dict[str, Any]:
        """Run an explicitly requested second pass without modifying the picker backup."""
        with self._lock:
            device = self.selected_media_device(path)
            approved = frozenset(file_ids) if isinstance(file_ids, (set, frozenset)) else frozenset()
            if (not approved or any(not isinstance(fid, str) or not _HEX40_RE.fullmatch(fid) for fid in approved)
                    or not approved.isdisjoint(KNOWN_WHATSAPP_DB_FILE_IDS | _PICK_IDS)):
                raise ValueError("Choose valid attachments before starting the USB transfer.")
            if any(":" in os.environ.get(k, "") for k in ("USBMUXD_SOCKET_ADDRESS", "PYMOBILEDEVICE3_USBMUX")):
                raise ValueError("Use a local USB connection to the iPhone.")
            if not is_pymobiledevice3_available():
                raise RuntimeError("Install the current pymobiledevice3 package to transfer selected attachments.")
            self._cancel_event.clear()
            self._state = USBJobState(
                status="running", phase="connecting", udid=device, include_media=True, incremental=False,
                pick_chats=True, started_at=time.time(),
                message="Starting a second iPhone transfer for selected attachments…",
            )
            self._append_log_unlocked(self._state.message)
            self._worker = threading.Thread(
                target=self._run_selected_media,
                args=(device, approved, backup_password, on_ready),
                daemon=True,
            )
            self._worker.start()
            return self._state.to_dict()

    def _run_selected_media(
        self, device: str, approved: frozenset[str], password: Optional[str],
        on_ready: Callable[[Path], ImportReport],
    ) -> None:
        # Keep raw provider exceptions, filenames and credentials out of job state.
        failure = "Selected attachment transfer failed. Reconnect the same iPhone over USB and retry."
        try:
            with tempfile.TemporaryDirectory(prefix=".wv-selected-", dir=self.db.db_path.parent) as tmp:
                root = Path(tmp)
                stop = threading.Event()
                watcher = self._start_disk_watcher(root, stop)
                try:
                    connected = self._run_direct_pymobiledevice3(
                        root, device, True, True, password, selected_file_ids=approved
                    )
                finally:
                    password = None
                    stop.set()
                    watcher.join()
                if self._cancel_event.is_set():
                    raise asyncio.CancelledError
                if not connected or connected.casefold() != device.casefold():
                    raise RuntimeError
                folder = _device_folder(root, connected)
                failure = "The iPhone did not finish sending the WhatsApp backup. Reconnect and retry."
                if not _selected_media_snapshot(folder, device):
                    raise RuntimeError
                failure = "No selected attachments arrived. Check the files on your iPhone and try again."
                if not any(
                    (path := _selected_payload(folder, fid)) and _nonempty(path) for fid in approved
                ):
                    raise RuntimeError
                with self._lock:
                    if self._cancel_event.is_set():
                        raise asyncio.CancelledError
                    self._state.status = self._state.phase = "importing"
                    self._state.percent = 0.0
                    self._state.message = "Importing the selected WhatsApp attachments…"
                    self._append_log_unlocked(self._state.message)
                failure = "Could not import the selected attachments. Review your privacy selection and retry."
                try:
                    report = on_ready(folder)
                except RuntimeError as exc:
                    if str(exc).startswith(("Privacy settings changed.", "The Apple backup changed.")):
                        failure = str(exc)
                    raise
                except ValueError as exc:
                    if str(exc) == INCORRECT_PASSPHRASE_MSG:
                        failure = INCORRECT_PASSPHRASE_MSG
                    raise
                failure = "Attachment import finished but temporary file cleanup failed. Check local disk access."
            with self._lock:
                self._state.status = self._state.phase = "completed"
                self._state.percent = 100.0
                self._state.kept_bytes = max(self._state.kept_bytes, report.kept_bytes)
                self._state.last_report = report.to_dict()
                self._state.message = report.detail
                self._state.finished_at = time.time()
                self._append_log_unlocked(f"Imported {report.media_added:,} new attachment(s).")
        except (Exception, asyncio.CancelledError) as exc:
            with self._lock:
                cancelled = self._cancel_event.is_set() or isinstance(exc, asyncio.CancelledError)
                if isinstance(exc, _DirectAPIUnavailable):
                    failure = "Selected attachments require direct USB filtering. Update pymobiledevice3 and retry."
                self._state.status = self._state.phase = "cancelled" if cancelled else "error"
                self._state.message = "Selected attachment transfer cancelled." if cancelled else failure
                self._state.finished_at = time.time()
                self._append_log_unlocked(self._state.message)
        finally:
            password = None

    def start_backup(
        self,
        *,
        udid: str = "",
        include_media: bool = False,
        incremental: bool = True,
        backup_password: Optional[str] = None,
        pick_chats: bool = False,
        saved_usb: bool = False,
        automatic: bool = False,
        remember_verified: Callable[[str, str], bool] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._check_idle()
            if automatic and (not saved_usb or not incremental):
                raise ValueError("Automatic backups require the saved iPhone and incremental mode.")
            if saved_usb and (pick_chats or not udid or not backup_password or
                              any(os.environ.get(k) for k in ("USBMUXD_SOCKET_ADDRESS", "PYMOBILEDEVICE3_USBMUX"))):
                raise ValueError("Saved passwords require the selected iPhone over local USB.")
            if not is_pymobiledevice3_available():
                raise RuntimeError(
                    "pymobiledevice3 is not installed. Run `pip install pymobiledevice3` to enable direct iPhone USB backup."
                )

            first_media = False
            media_notice = ""
            if include_media and not pick_chats:
                target_dir = _device_folder(self.staging_root, udid.strip() or "default")
                if automatic:
                    target_dir, first_media = self._automatic_media_target(target_dir, udid)
                    if target_dir is None:
                        include_media = False
                        media_notice = ("Could not reuse this iPhone’s Media Backup. Messages only this time. "
                                        "Choose Back Up Now with media to resume automatic media.")
            if pick_chats or not include_media:
                if pick_chats and ":" in os.environ.get("USBMUXD_SOCKET_ADDRESS", ""):
                    raise ValueError("Use a local USB connection to the iPhone.")
                include_media = False
                target_dir = self.staging_root.resolve() / (_PICK_DIR if pick_chats else _QUICK_DIR)
                if target_dir.resolve() != target_dir:
                    raise ValueError("The text backup directory must not redirect elsewhere.")
                if udid.strip():
                    _device_folder(target_dir, udid.strip())
            target_dir.mkdir(parents=True, exist_ok=True)
            self._cancel_event.clear()

            self._state = USBJobState(
                status="running",
                phase="connecting",
                backup_folder=str(target_dir),
                percent=0.0,
                udid=udid.strip(),
                include_media=bool(include_media),
                incremental=bool(incremental),
                pick_chats=bool(pick_chats),
                saved_usb=saved_usb,
                automatic=automatic,
                first_media=first_media,
                media_notice=media_notice,
                message="Starting the iPhone backup. Filtering files as they arrive over USB…",
                started_at=time.time(),
            )
            if automatic:
                self._append_log_unlocked("Automatic USB backup · " + (
                    "Messages + media" if include_media or media_notice else "Messages only"
                ))
                if media_notice:
                    self._append_log_unlocked(media_notice)
                if first_media:
                    self._append_log_unlocked("First Media Backup on this PC. The initial transfer can be large.")
            self._append_log_unlocked(
                f"Starting filtered iPhone backup (media={'on' if include_media else 'off'}, "
                f"requested={'incremental' if incremental else 'full'})."
            )

            # Only the opt-in callback may persist a password after a verified import.
            pw_in_memory = backup_password
            t = threading.Thread(
                target=self._run_worker,
                args=(target_dir, udid.strip(), include_media, incremental, pw_in_memory, remember_verified),
                daemon=True,
            )
            self._worker = t
            t.start()
            return self._state.to_dict()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._state.status != "running":
                return self._state.to_dict()
            self._cancel_event.set()
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            self._state.phase = "stopping"
            self._state.message = "Stopping USB transfer…"
            self._append_log_unlocked(self._state.message)
            return self._state.to_dict()

    def _observe_backup_mode(self, folder: Path) -> None:
        with self._lock:
            job = self._state
            if job.transfer_mode != "incremental" or job.mode_confirmed:
                return
            previous = self._prior_status
        status = _snapshot_status(folder)
        full = status.get("IsFullBackup")
        # iOS can write IsFullBackup=True throughout uploading and moving,
        # then set it to False in the final status of the very same backup.
        if type(full) is not bool or status == previous or status.get("SnapshotState") != "finished":
            return
        with self._lock:
            if job is not self._state or job.mode_confirmed:
                return
            job.mode_confirmed = True
            if full:
                job.transfer_mode = "full"
                job.full_reason = "iPhone reported a full backup after a request for changes"
                self._append_log_unlocked(job.full_reason + ". This can take much longer.")
            else:
                self._append_log_unlocked("iPhone confirmed an incremental backup.")

    def _start_disk_watcher(self, target_dir: Path, stop_event: threading.Event) -> threading.Thread:
        """Sample the incoming snapshot without repeatedly walking the previous backup."""
        def _watch() -> None:
            last_counts = (-1, -1)
            while not stop_event.wait(5):
                if not self._state.transfer_mode or not self._state.udid:
                    continue
                if self._state.pick_chats:
                    refresh = self._refresh
                    folder = refresh.candidate if refresh else _device_folder(target_dir, self._state.udid)
                else:
                    folder = _device_folder(self._transfer_root or target_dir, self._state.udid)
                if self._state.exact_bytes or self._state.phase != "streaming":
                    continue
                # Once only excluded files are arriving, rescanning tens of thousands
                # of unchanged WhatsApp files competes with the USB worker.
                counts = (self._state.kept_files, self._state.discarded_files)
                skipping = counts[0] == last_counts[0] and counts[1] > last_counts[1]
                last_counts = counts
                if skipping:
                    continue
                snapshot = folder / "Snapshot"
                if not snapshot.is_dir() or snapshot.resolve() != snapshot:
                    continue
                _, disk_bytes = _scan_staging_disk(snapshot)
                with self._lock:
                    if stop_event.is_set() or self._state.status != "running":
                        break
                    if not self._state.exact_bytes and disk_bytes > self._state.kept_bytes:
                        self._state.kept_bytes = disk_bytes
                        self._state.last_activity = time.time()

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        return watcher

    def _automatic_media_target(self, requested: Path, device: str) -> tuple[Path | None, bool]:
        """Only a new media history may start with a full transfer unattended."""
        target = self._incremental_root(requested, device, True, verified_media=True)
        if target is not None:
            return target, False
        # A missing manifest or interrupted transfer must not look like a first run.
        # Quick and Pick Chats live elsewhere and never establish media coverage.
        for name in (device, "default"):
            parent = _device_folder(self.staging_root, name)
            for path in (_checkpoint(parent, device), _device_folder(parent, device), parent / "Manifest.plist"):
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                return None, False
        return requested, True

    def _incremental_root(self, requested: Path, device: str, media: bool, *, verified_media=False) -> Path | None:
        """Auto-connect and explicit selection historically used different parents."""
        # A Quick Backup must never advance the media index. Otherwise the phone
        # may skip attachments created while only messages were being collected.
        if requested == self.staging_root.resolve() / _QUICK_DIR:
            return requested
        candidates = []
        for name in dict.fromkeys((requested.name, device, "default")):
            try:
                parent = _device_folder(self.staging_root, name)
                folder = _device_folder(parent, device)
                mode = _transfer_state(parent, device)
                if verified_media:
                    if mode != "media" or not _selected_media_snapshot(folder, device):
                        continue
                elif not folder.is_dir() or not has_prior_backup(parent, device, include_media=media):
                    continue
                # Prefer a known compatible baseline over unlabelled legacy copies.
                # MobileBackup2 touches Manifest.plist before permission is granted.
                # A cancelled attempt must not make an older copy look newer.
                status = folder / "Status.plist"
                stamp = (status if status.exists() else folder / "Manifest.plist").stat().st_mtime_ns
                candidates.append((mode != "legacy", stamp, parent))
            except (OSError, ValueError):
                continue
        if candidates:
            return max(candidates, key=lambda row: row[:2])[2]
        return None if verified_media else requested

    def _usb_timing(self, task: str, seconds: float) -> None:
        with self._lock:
            marks = self._state.milestones
            if task == "wait":
                if "index_returned" in marks:
                    task = "final_wait"
                elif "comparing" in marks and "streaming" not in marks:
                    task = "compare_wait"
                else:
                    return
            elif task == "list_hit":
                self._state.list_hits += 1
                task = "list_build"
            elif task == "index_send" and "streaming" in marks:
                task = "index_return"
            t = self._state.timings
            t[task] = t.get(task, 0.0) + seconds

    def _phase(self, phase: str, message: str, percent: float = 0.0) -> None:
        with self._lock:
            if self._state.phase == "stopping":
                return
            if phase == "waiting_device" and "comparing" in self._state.milestones and "streaming" not in self._state.milestones:
                phase, message = "comparing", "Index sent. Waiting for the iPhone to report changes…"
            if "streaming" in self._state.milestones:
                if phase == "sending_index":
                    phase, message = "returning_index", "Sending the requested index back to the iPhone…"
                elif phase == "comparing" and "returning_index" in self._state.milestones:
                    self._state.mark("index_returned")
                    phase, message = "finalizing", "Index returned. Waiting for the iPhone to finish…"
                elif phase == "indexing":
                    phase = "reindexing"
            self._state.mark(phase)
            if phase == "listing":
                self._state.directory_requests += 1
                if self._state.kept_files or self._state.discarded_files:
                    self._state.last_activity = time.time()
                    return
                message = f"Sent {self._state.directory_requests:,} file lists to the iPhone. Waiting for changes…"
            if self._state.phase != phase:
                self._append_log_unlocked(message)
            self._state.phase = phase
            self._state.last_activity = time.time()
            self._state.message = message
            self._state.percent = percent

    def _begin_transfer(self, target: Path, device: str, media: bool, force_full: bool,
                        *, guard_writes: bool = False, can_reuse=None) -> bool:
        folder = _device_folder(target, device)
        if self._state.pick_chats and folder.exists() and _read_backup_device_meta(folder)[0].casefold() != device.casefold():
            raise _PickerNotice("The existing chat selection backup belongs to a different iPhone.")
        full = (
            force_full
            or (self._state.pick_chats and _pick_payload(folder) is None)
            or not has_prior_backup(target, device, include_media=media)
        )
        # Recheck after unlock, before marking any files incomplete. MobileBackup2
        # silently forces a full transfer when required metadata disappears.
        if self._state.automatic and (media or self._state.media_notice):
            if self._state.first_media:
                if folder.exists() or _transfer_state(target, device) != "legacy":
                    raise _AutomaticBackupNotice("The backup changed. Reconnect the iPhone to try again.")
            elif (full or not _nonempty(folder / "Status.plist") or not _nonempty(folder / "Manifest.db")
                  or (media and _transfer_state(target, device) != "media")
                  or (callable(can_reuse) and not can_reuse(folder))):
                raise _AutomaticBackupNotice(
                    "No usable backup index. Automatic backup stopped before a full transfer. "
                    "Choose Back Up Now with media to resume."
                )
        with self._lock:
            if self._cancel_event.is_set():
                raise asyncio.CancelledError()
            self._state.udid = device
            self._state.backup_folder = str(folder)
            self._prior_status = _snapshot_status(folder)
            self._state.mode_confirmed = False
            self._state.transfer_mode = "full" if full else "incremental"
            if not full:
                self._append_log_unlocked("Reusing the completed backup for this iPhone. Requesting changes only.")
            if full and not force_full:
                reason = ("The last transfer was interrupted" if _transfer_state(target, device) == "incomplete"
                          else "The previous backup excluded media" if media and _transfer_state(target, device) == "database"
                          else "No complete matching backup for this iPhone")
                self._state.full_reason = reason
                self._append_log_unlocked(f"{reason}. Starting a full transfer.")
            if full or not guard_writes:
                _write_checkpoint(target, device, b"incomplete")
        return full

    def _check_cancel(self) -> None:
        if self._cancel_event.is_set():
            raise asyncio.CancelledError()

    def _picker_destination(self, root: Path, device: str, force_full: bool) -> Path:
        """Called after the USB connection confirms the device identity, under picker_lock."""
        from .picker_refresh import PickerRefresh

        folder = _device_folder(root, device)
        if not folder.is_dir() or _transfer_state(root, device) != "database":
            return root  # A first transfer or a legacy, never-published attempt.
        for name in ("Manifest.plist", "Info.plist"):
            _safe_backup_entry(folder / name)
        if _read_backup_device_meta(folder)[0].casefold() != device.casefold():
            raise _PickerNotice("The existing chat selection backup belongs to a different iPhone.")
        refresh = self._refresh = PickerRefresh(root, device)
        with self._lock:
            self._check_cancel()
            self._state.udid = device
            self._state.protected_backup = True
            self._state.phase = "preparing"
            self._state.message = "Protecting the last successful backup while preparing this refresh…"
            self._append_log_unlocked(self._state.message)
        try:
            refresh.prepare(full=force_full, check_cancel=self._check_cancel)
            if not force_full:
                # Only send a matching device's existing metadata back to iOS.
                from .picker_validation import _metadata

                _metadata(refresh.candidate, device)
        except (RuntimeError, ValueError) as exc:
            raise _PickerNotice(str(exc)) from None
        return refresh.incoming

    def _wait_for_unlock(self) -> None:
        with self._lock:
            self._check_cancel()
            message = "Unlock your iPhone and keep it connected. Vault will retry automatically every 5 seconds."
            if self._state.phase != "waiting_unlock":
                self._append_log_unlocked(message)
            self._state.phase = "waiting_unlock"
            self._state.mark("waiting_unlock")
            self._state.message = message
        if self._cancel_event.wait(5):
            raise asyncio.CancelledError()

    def _run_direct_pymobiledevice3(
        self,
        target_dir: Path,
        udid: str,
        include_media: bool,
        force_full: bool,
        pw_in_memory: Optional[str],
        *,
        selected_file_ids: Optional[frozenset[str]] = None,
    ) -> str:
        """Primary path: drive pymobiledevice3's Mobilebackup2Service directly with live callbacks."""
        try:
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
        except Exception as exc:
            raise _DirectAPIUnavailable(f"Direct pymobiledevice3 import unavailable: {exc}") from exc

        if not hasattr(Mobilebackup2Service, "backup"):
            raise _DirectAPIUnavailable("Mobilebackup2Service.backup method not available.")

        # Pre-load exact WhatsApp fileIDs from any existing Manifest.db (if readable) so SHA-1 matching works even on opaque device paths
        known_file_ids: set[str] = set(KNOWN_WHATSAPP_DB_FILE_IDS)
        virtual_stubs: dict[str, dict[str, dict[str, Any]]] = {}

        pick = self._state.pick_chats

        def base_filter(backup_file: Any) -> bool:
            if selected_file_ids is not None:
                return _matches_selected_media(backup_file, selected_file_ids)
            if pick or not include_media:
                return _matches_pick_file(backup_file)
            return matches_whatsapp_backup_file(
                backup_file,
                include_media=include_media,
                known_file_ids=known_file_ids,
            )

        try:
            backup_sig = inspect.signature(Mobilebackup2Service.backup)
        except (TypeError, ValueError) as exc:
            raise _DirectAPIUnavailable(f"Cannot inspect Mobilebackup2Service.backup: {exc}") from exc

        params = backup_sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "filter_callback" not in params and (pick or not has_var_kw):
            raise _DirectAPIUnavailable("Mobilebackup2Service.backup does not accept filter_callback.")

        last_logged_pct = -10.0
        memory_discards = False

        def saved(written):
            # Count a closed, successful USB file once. Ignore metadata estimates and moves.
            with self._lock:
                self._state.kept_bytes += written
                self._state.last_activity = time.time()

        def counting_filter(backup_file: Any) -> bool:
            if self._cancel_event.is_set():
                raise asyncio.CancelledError("USB backup cancelled by user.")
            keep = bool(base_filter(backup_file))
            fid_now = extract_backup_file_id(backup_file) if selected_file_ids is None else ""
            if fid_now and not memory_discards:
                bkey = fid_now[:2]
                if keep:
                    bmap = virtual_stubs.get(bkey)
                    if bmap and fid_now in bmap:
                        bmap.pop(fid_now, None)
                        if not bmap:
                            virtual_stubs.pop(bkey, None)
                else:
                    if fid_now not in virtual_stubs.get(bkey, {}):
                        virtual_stubs.setdefault(bkey, {})[fid_now] = {
                            "size": 0,
                            "mtime": time.time(),
                        }
            with self._lock:
                self._state.last_activity = time.time()
                if self._state.phase not in ("streaming", "stopping"):
                    self._phase("streaming", "Receiving and filtering iPhone files…")
                if keep:
                    self._state.kept_files += 1
                    size = int(getattr(backup_file, "size", 0) or getattr(backup_file, "file_size", 0) or 0)
                    if size > 0 and not memory_discards:
                        self._state.kept_bytes += size
                    rel_hint = str(
                        getattr(backup_file, "relative_path", "")
                        or getattr(backup_file, "device_name", "")
                        or getattr(backup_file, "path", "")
                        or getattr(backup_file, "file_name", "")
                        or ""
                    )
                    if (
                        self._state.kept_files <= 3
                        or self._state.kept_files % 50 == 0
                        or "chatstorage.sqlite" in rel_hint.lower()
                        or fid_now in CHATSTORAGE_FILE_IDS
                    ):
                        self._append_log_unlocked(
                            f"Kept {self._state.kept_files:,} WhatsApp file(s); "
                            f"{self._state.discarded_files:,} other files skipped."
                        )
                else:
                    self._state.discarded_files += 1
                    if self._state.discarded_files % 500 == 0:
                        self._append_log_unlocked(
                            f"Skipped {self._state.discarded_files:,} other files "
                            f"({self._state.kept_files:,} WhatsApp kept)."
                        )
            return keep

        def progress_cb(pct: float) -> None:
            nonlocal last_logged_pct
            if self._cancel_event.is_set():
                raise asyncio.CancelledError("USB backup cancelled by user.")
            try:
                clamped = max(0.0, min(100.0, float(pct)))
            except (TypeError, ValueError):
                return
            with self._lock:
                self._state.last_activity = time.time()
                if self._state.phase == "moving" and memory_discards:
                    # DeviceLink reports a fresh percentage before every move batch.
                    # The next upload or command will set its own stage.
                    return
                if not self._state.kept_files and not self._state.discarded_files:
                    if 0 < clamped < 100 and "comparing" not in self._state.milestones:
                        self._phase("preparing", "iPhone backup in progress. No incoming files yet.", clamped)
                    elif self._state.phase not in ("sending", "sending_index", "comparing", "listing", "waiting_device"):
                        self._phase("waiting_device", "Waiting for the iPhone to send the first backup files…")
                    return
                if clamped == 100:
                    self._phase("finalizing", "Transfer step reached 100%. Waiting for iPhone confirmation…")
                    return
                self._state.phase = "streaming"
                self._state.percent = clamped
                self._state.message = "Receiving and filtering iPhone files…"
                if clamped - last_logged_pct >= 5.0 or last_logged_pct < 0:
                    last_logged_pct = clamped
                    self._append_log_unlocked(
                        f"Progress {clamped:.1f}% — {self._state.kept_files:,} WhatsApp kept, "
                        f"{self._state.discarded_files:,} skipped."
                    )

        async def _async_backup() -> str:
            if self._cancel_event.is_set():
                raise asyncio.CancelledError("USB backup cancelled by user.")

            with self._lock:
                self._state.phase = "connecting"
                self._state.mark("connecting")
                self._state.message = "Connecting to iPhone over USB..."
                self._append_log_unlocked("Connecting to iPhone lockdown service over USB...")

            # Connect via usbmux (supports both async pymobiledevice3 v5+/v10+ and sync v4)
            try:
                lockdown_sig = inspect.signature(create_using_usbmux)
                lparams = lockdown_sig.parameters
                if (selected_file_ids is not None or self._state.saved_usb) and (
                    "connection_type" not in lparams or not ({"serial", "udid"} & lparams.keys())
                ):
                    raise _DirectAPIUnavailable("Cannot enforce a local USB connection for the selected iPhone.")
                connection = {}
                if (pick or self._state.saved_usb) and "connection_type" in lparams:
                    connection["connection_type"] = "USB"
                if "serial" in lparams:
                    connection["serial"] = udid or None
                elif "udid" in lparams:
                    connection["udid"] = udid or None
                while True:
                    try:
                        lockdown = create_using_usbmux(**connection)
                        if inspect.isawaitable(lockdown):
                            lockdown = await lockdown
                        break
                    except Exception as exc:
                        if not self._state.saved_usb or not _device_locked(exc):
                            raise
                        await asyncio.to_thread(self._wait_for_unlock)
            except TypeError as exc:
                raise _DirectAPIUnavailable(f"create_using_usbmux signature mismatch: {exc}") from exc

            try:
                return await _connected_backup(lockdown, lparams)
            finally:
                close = getattr(lockdown, "close", None)
                if callable(close):
                    result = close()
                    if inspect.isawaitable(result):
                        await result

        async def _connected_backup(lockdown: Any, lparams: Any) -> str:
            nonlocal target_dir
            selected = udid if not pick and ("serial" in lparams or "udid" in lparams) else ""
            actual_udid = str(getattr(lockdown, "udid", None) or selected or "").strip()
            if not actual_udid:
                raise _PickerNotice("Cannot identify the connected iPhone. Select its device ID first.")
            if udid and actual_udid.casefold() != udid.casefold():
                raise _PickerNotice("The connected iPhone does not match the selected device.")
            if not pick and not force_full and selected_file_ids is None and not self._state.automatic:
                target_dir = self._incremental_root(target_dir, actual_udid, include_media)
                self._transfer_root = target_dir
            device_dir = _device_folder(target_dir, actual_udid)

            def check_phone() -> None:
                if not pick and not self._state.saved_usb:
                    return
                mux = getattr(getattr(lockdown, "service", None), "mux_device", None)
                if (getattr(lockdown, "udid", None) != actual_udid
                        or getattr(mux, "connection_type", None if self._state.saved_usb else "USB") != "USB"):
                    raise _PickerNotice("Reconnect the selected iPhone over USB and retry.")

            if self._state.saved_usb:
                check_phone()
            if pick and selected_file_ids is None:
                check_phone()
                target_dir = self._picker_destination(target_dir, actual_udid, force_full)
                device_dir = _device_folder(target_dir, actual_udid)

            # Keep the original mode and picker destination across unlock retries.
            full = None
            checkpoint_pending = False

            def mark_incomplete() -> None:
                nonlocal checkpoint_pending
                if checkpoint_pending:
                    _write_checkpoint(target_dir, actual_udid, b"incomplete")
                    checkpoint_pending = False

            async def _invoke_backup(backup_client: Any) -> None:
                nonlocal full, checkpoint_pending
                pw_for_manifest = pw_in_memory or ""
                check_phone()
                if (pick or not include_media) and not force_full and not device_dir.exists():
                    from .usb_baseline import prepare_baseline

                    if self._cancel_event.is_set():
                        raise asyncio.CancelledError()
                    if prepare_baseline(self.staging_root, target_dir, actual_udid):
                        with self._lock:
                            self._append_log_unlocked(
                                "Reused local Apple or Vault backup metadata to request an incremental transfer."
                            )
                check_phone()
                if full is None:
                    # Only defer for a real, complete MobileBackup2 baseline. With
                    # missing metadata the provider can overwrite it before dl_loop.
                    can_reuse = getattr(backup_client, "_has_incremental_backup_metadata", None)
                    guard = (not force_full and not pick and selected_file_ids is None
                             and callable(getattr(backup_client, "device_link", None))
                             and callable(can_reuse) and can_reuse(device_dir)
                             and _nonempty(device_dir / "Info.plist"))
                    full = self._begin_transfer(target_dir, actual_udid, include_media, force_full,
                                                guard_writes=guard, can_reuse=can_reuse)
                    checkpoint_pending = guard and not full
                previous = _pick_payload(device_dir) if pick and full else None

                if not full:
                    self._phase("indexing", "Reading the previous backup index to request changes only…")
                # Load or bootstrap zero-disk virtual non-WhatsApp stubs before incremental runs
                virtual_stubs.clear()
                if not full and device_dir.is_dir():
                    loaded = load_virtual_stubs(device_dir)
                    # Older filtered backups could have a nonempty cache with
                    # every file size missing. Repair it once before comparison.
                    placeholders = loaded and not any(
                        item["size"] for bucket in loaded.values() for item in bucket.values()
                    )
                    if (not loaded or placeholders) and (device_dir / "Manifest.db").is_file():
                        if is_ios_backup_encrypted(device_dir) and not pw_for_manifest:
                            with self._lock:
                                self._append_log_unlocked(
                                    "Tip: enter your iPhone backup password so WhatsApp Vault can index Manifest.db "
                                    "to help reduce repeat transfers."
                                )
                        else:
                            if placeholders:
                                with self._lock:
                                    self._state.index_repair = True
                                self._phase("indexing", "Restoring missing file sizes from the last backup…")
                            boot_cnt = bootstrap_virtual_stubs_from_manifest(
                                device_dir, password=pw_for_manifest, chat_database_only=pick or not include_media
                            )
                            if boot_cnt > 0:
                                loaded = load_virtual_stubs(device_dir)
                    if loaded:
                        virtual_stubs.update(loaded)
                        with self._lock:
                            self._state.index_entries = count_virtual_stubs(virtual_stubs)
                            self._append_log_unlocked(
                                f"Loaded {count_virtual_stubs(virtual_stubs):,} entries for incremental sync."
                            )

                pending: set[tuple[str, str]] = set()
                # Augment backup_client.device_link so iOS sees virtual stubs during preflight & verification
                if hasattr(backup_client, "device_link") and callable(backup_client.device_link):
                    orig_device_link = backup_client.device_link

                    @asynccontextmanager
                    async def _wrapped_device_link(*dl_args: Any, **dl_kwargs: Any):
                        nonlocal memory_discards
                        async with orig_device_link(*dl_args, **dl_kwargs) as dl:
                            if actual_udid and selected_file_ids is None:
                                memory_discards = attach_virtual_stubs_to_device_link(
                                    dl, actual_udid, virtual_stubs, self._phase, self._usb_timing, saved
                                )
                                with self._lock:
                                    self._state.exact_bytes = memory_discards
                            if pick:
                                _track_pick_receipts(dl, pending)
                            if checkpoint_pending:
                                _guard_device_writes(dl, mark_incomplete)
                            yield dl

                    backup_client.device_link = _wrapped_device_link
                else:
                    mark_incomplete()

                with self._lock:
                    if self._cancel_event.is_set():
                        raise asyncio.CancelledError()
                    if self._state.phase != "waiting_unlock":
                        self._state.phase = "waiting_passcode"
                        self._state.mark("waiting_passcode")
                        self._state.message = (
                            "Waiting for iPhone confirmation (enter your iPhone passcode if prompted on your phone)..."
                        )
                        self._append_log_unlocked(self._state.message)

                kwargs: dict[str, Any] = {
                    "full": full,
                    "backup_directory": str(target_dir),
                    "filter_callback": counting_filter,
                }
                if "progress_callback" in params or has_var_kw:
                    kwargs["progress_callback"] = progress_cb
                if "password" in params or has_var_kw:
                    kwargs["password"] = pw_for_manifest

                try:
                    res = backup_client.backup(**kwargs)
                    if inspect.isawaitable(res):
                        await res

                    check_phone()
                    if pending:
                        raise _PickerNotice(
                            "The iPhone did not finish sending required backup files. Reconnect it and retry."
                        )
                    if previous is not None and previous == _pick_payload(device_dir):
                        raise _PickerNotice("No new WhatsApp database arrived. Reconnect the iPhone and retry.")

                    self._phase("indexing", "Transfer complete. Preparing the next incremental backup on this PC…")
                    # Persist updated virtual stubs and refresh exact Manifest.db sizes/mtimes for next run
                    if selected_file_ids is None and device_dir.is_dir():
                        try:
                            refreshed = 0
                            if (device_dir / "Manifest.db").is_file() and (
                                not is_ios_backup_encrypted(device_dir) or pw_for_manifest
                            ):
                                refreshed = bootstrap_virtual_stubs_from_manifest(
                                    device_dir, password=pw_for_manifest, chat_database_only=pick or not include_media
                                )
                                if refreshed > 0:
                                    with self._lock:
                                        self._append_log_unlocked(
                                            f"Indexed {refreshed:,} virtual manifest stubs for incremental syncs."
                                        )
                            if not refreshed and virtual_stubs:
                                save_virtual_stubs(device_dir, virtual_stubs)
                        except Exception:
                            pass
                finally:
                    pw_for_manifest = ""

            async def _attempt() -> None:
                svc = Mobilebackup2Service(lockdown)
                if hasattr(svc, "__aenter__"):
                    backup_completed = False
                    try:
                        async with svc as backup_client:
                            await _invoke_backup(backup_client)
                            backup_completed = True
                    except Exception:
                        if not backup_completed:
                            raise
                elif hasattr(svc, "__enter__"):
                    with svc as backup_client:
                        await _invoke_backup(backup_client)
                else:
                    try:
                        await _invoke_backup(svc)
                    finally:
                        close_fn = getattr(svc, "close", None)
                        if callable(close_fn):
                            cres = close_fn()
                            if inspect.isawaitable(cres):
                                await cres

            while True:
                self._check_cancel()
                try:
                    await _attempt()
                    break
                except Exception as exc:
                    if not _device_locked(exc):
                        raise
                await asyncio.to_thread(self._wait_for_unlock)

            return actual_udid

        return asyncio.run(_async_backup())

    def _run_subprocess_fallback(
        self,
        target_dir: Path,
        udid: str,
        include_media: bool,
        effective_full: bool,
        pw_in_memory: Optional[str],
    ) -> None:
        """Fallback CLI runner with CR/LF live chunk reading."""
        cmd = build_filtered_backup_command(
            target_dir,
            udid=udid or None,
            include_media=include_media,
            incremental=not effective_full,
            encrypted=bool(pw_in_memory),
        )
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

        # Do not let cancel() miss the child between startup and registration.
        with self._lock:
            if self._cancel_event.is_set():
                raise asyncio.CancelledError()
            self._append_log_unlocked("Using pymobiledevice3 CLI fallback stream...")
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if pw_in_memory else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                env=env,
            )
            self._proc = proc
            self._state.phase = "waiting_passcode"
            self._state.message = (
                "Waiting for iPhone confirmation (enter your iPhone passcode if prompted on your phone)..."
            )
            self._append_log_unlocked(self._state.message)

        if pw_in_memory and proc.stdin:
            try:
                proc.stdin.write((pw_in_memory + "\n").encode("utf-8"))
                proc.stdin.flush()
                proc.stdin.close()
            except OSError:
                pass

        assert proc.stdout is not None
        locked = False
        for line in iter_cr_lf_lines(proc.stdout):
            locked = locked or _device_locked(line)
            if self._cancel_event.is_set():
                try:
                    proc.terminate()
                except OSError:
                    pass
                break
            with self._lock:
                snap = {
                    "percent": self._state.percent,
                    "kept_bytes": self._state.kept_bytes,
                    "kept_files": self._state.kept_files,
                    "discarded_files": self._state.discarded_files,
                    "phase": self._state.phase,
                }
                parse_usb_progress_line(line, snap)
                self._state.percent = min(100.0, float(snap["percent"]))
                self._state.kept_bytes = max(self._state.kept_bytes, int(snap["kept_bytes"]))
                self._state.kept_files = max(self._state.kept_files, int(snap["kept_files"]))
                self._state.discarded_files = max(self._state.discarded_files, int(snap["discarded_files"]))
                self._state.phase = snap["phase"]
                self._state.mark(self._state.phase)
                if self._state.phase == "streaming" and self._state.percent > 0:
                    self._state.message = (
                        f"Streaming WhatsApp backup: {self._state.percent:.1f}% "
                        f"({self._state.kept_files:,} WhatsApp files kept, "
                        f"{self._state.discarded_files:,} non-WhatsApp files skipped)..."
                    )
                if not locked and "password" not in line.lower():
                    self._append_log_unlocked(line.replace(pw_in_memory, "[redacted]") if pw_in_memory else line)

        rc = proc.wait()
        with self._lock:
            self._proc = None
        if self._cancel_event.is_set():
            raise asyncio.CancelledError("USB backup cancelled by user.")
        if rc != 0 and locked:
            raise _DeviceLocked()
        if rc != 0:
            raise RuntimeError(
                f"iPhone USB transfer stopped (exit {rc}). Ensure iPhone stays unlocked, "
                "trusted, and backup password (if encrypted) is correct."
            )

    def _run_picker(self, root: Path, device: str, incremental: bool, password: Optional[str]) -> None:
        from .picker_refresh import picker_lock, recover
        from .picker_validation import validate_refresh

        with picker_lock(root):
            recover(root)
            try:
                try:
                    connected = self._run_direct_pymobiledevice3(root, device, False, not incremental, password)
                except (_DirectAPIUnavailable, _PickerNotice):
                    raise
                except Exception:
                    raise RuntimeError(
                        "The iPhone transfer stopped. Check disk space, reconnect the same unlocked iPhone and retry."
                    ) from None
                if not connected or (device and connected.casefold() != device.casefold()):
                    raise RuntimeError("Reconnect the selected iPhone over USB and retry.")
                self._check_cancel()
                live = _device_folder(root, connected)
                refresh = self._refresh
                if refresh:
                    if live != refresh.live:
                        raise RuntimeError("Reconnect the selected iPhone over USB and retry.")
                    with self._lock:
                        self._state.phase = "verifying"
                        self._state.message = "Checking the updated iPhone backup before replacing the saved copy…"
                        self._append_log_unlocked(self._state.message)
                    files = refresh.candidate_files()
                    validate_refresh(refresh.candidate, connected, password, check_cancel=self._check_cancel)
                else:
                    kind, source = find_staged_whatsapp_source(root, connected, after_transfer=True)
                    ready = source.parent if source and kind == "ios_sqlite" else source
                    if ready != live or _pick_payload(live) is None:
                        raise RuntimeError("No complete WhatsApp database arrived. Reconnect the iPhone and retry.")
                with self._lock:
                    self._check_cancel()
                    if refresh:
                        refresh.publish(files)
                    else:
                        _write_checkpoint(root, connected, b"database")
                    self._state.status = "completed"
                    self._state.phase = "choose_chats"
                    self._state.ready_path = str(live)
                    self._state.percent = 100.0
                    self._state.finished_at = time.time()
                    self._state.message = "Backup ready. Select the chats you want to import."
                    self._append_log_unlocked(self._state.message)
            finally:
                password = None
                refresh, self._refresh = self._refresh, None
                if refresh:
                    try:
                        recover(root)
                        if (not self._state.ready_path and self._pick_ready(refresh.live, refresh.device)
                                and _snapshot_finished(refresh.live)):
                            with self._lock:
                                self._state.previous_path = str(refresh.live)
                    except (OSError, RuntimeError, ValueError):
                        if not self._state.ready_path:
                            raise RuntimeError(
                                "Backup recovery could not finish. Check disk access and restart Vault."
                            ) from None
                        with self._lock:
                            self._append_log_unlocked("The new backup is ready. Restart Vault to retry temporary cleanup.")

    def _import_progress(self, done: int, total: int, media_cnt: int) -> None:
        if total and done >= total:
            self._phase("saving", f"Processed {done:,} messages. Saving chats and updating search…")
            return
        self._phase("importing", f"Importing messages: {done:,} of {total:,} · {media_cnt:,} media files added",
                    min(99.9, 100 * done / total) if total else 0)

    def _run_worker(
        self,
        target_dir: Path,
        udid: str,
        include_media: bool,
        incremental: bool,
        pw_in_memory: Optional[str],
        remember_verified: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._transfer_root = None
        stop_watcher = threading.Event()
        watcher = self._start_disk_watcher(target_dir, stop_watcher)
        try:
            if not udid:
                detected = detect_usb_devices(usb_only=True) if self._state.pick_chats else detect_usb_devices()
                devices = {item["udid"] for item in detected["devices"] if item["udid"]}
                if len(devices) > 1:
                    raise RuntimeError("Multiple iPhones connected. Click Detect iPhone and choose one.")
                if devices:
                    udid = devices.pop()
                    _device_folder(target_dir, udid)
                # Some direct API installations have no usable usbmux CLI.
                # In that case the lockdown connection must supply the ID.
            try:
                if self._state.pick_chats:
                    self._run_picker(target_dir, udid, incremental, pw_in_memory)
                    return
                connected = self._run_direct_pymobiledevice3(
                    target_dir, udid, include_media, not incremental, pw_in_memory
                )
                target_dir = self._transfer_root or target_dir
                udid = connected or udid
            except _DirectAPIUnavailable as api_exc:
                if self._state.saved_usb:
                    raise RuntimeError("Cannot verify a direct USB connection to the saved iPhone.") from api_exc
                if self._state.pick_chats:
                    raise RuntimeError(
                        "Pick Chats needs a current pymobiledevice3 with direct file filtering. "
                        "Update the USB package and retry."
                    ) from api_exc
                with self._lock:
                    detail = str(api_exc)
                    if pw_in_memory:
                        detail = detail.replace(pw_in_memory, "[redacted]")
                    self._append_log_unlocked(f"Direct USB API unavailable ({detail}); falling back to CLI.")
                if not udid:
                    raise RuntimeError("Select one iPhone before using CLI backup.") from api_exc
                if incremental:
                    target_dir = self._incremental_root(target_dir, udid, include_media)
                    self._transfer_root = target_dir
                full = self._begin_transfer(target_dir, udid, include_media, not incremental)
                while True:
                    self._check_cancel()
                    try:
                        self._run_subprocess_fallback(target_dir, udid, include_media, full, pw_in_memory)
                        break
                    except _DeviceLocked:
                        self._wait_for_unlock()
            finally:
                stop_watcher.set()
                watcher.join(timeout=2.0)

            with self._lock:
                self._proc = None
                if self._cancel_event.is_set() or self._state.status == "cancelled":
                    self._state.status = "cancelled"
                    self._state.phase = "cancelled"
                    self._state.message = "USB backup cancelled by user."
                    self._state.finished_at = self._state.finished_at or time.time()
                    return

                self._state.status = "importing"
                self._phase("verifying", "Checking the transferred WhatsApp backup…")

            kind, src_path = find_staged_whatsapp_source(target_dir, udid, after_transfer=True)
            if src_path:
                if kind == "itunes_backup":
                    self._observe_backup_mode(src_path)
                # A password or import failure can be retried without another USB transfer.
                _write_checkpoint(target_dir, udid, b"media" if include_media else b"database")
                with self._lock:
                    self._state.backup_saved = True
                    self._state.udid = udid
                    self._state.ready_path = str(src_path if kind == "itunes_backup" else src_path.parent)
                    self._append_log_unlocked("USB backup 100% complete. Saved on this PC.")
                if kind == "itunes_backup" and not pw_in_memory and is_ios_backup_encrypted(src_path):
                    with self._lock:
                        self._state.status = "completed"
                        self._state.ready_path = str(src_path)
                        self._state.finished_at = time.time()
                        self._phase("awaiting_password", "Backup saved. Enter the iPhone backup password to finish importing. "
                                    "No new USB transfer is needed.", 100)
                    return
                self._phase("opening", "Opening the backup and reading the WhatsApp database…")
            if kind == "itunes_backup" and src_path:
                report = import_itunes_backup_folder(
                    self.db,
                    src_path,
                    source="ios_usb",
                    backup_password=pw_in_memory,
                    whatsapp_text_only=not include_media,
                    progress_callback=self._import_progress,
                )
            elif kind == "ios_sqlite" and src_path:
                report = import_chatstorage_sqlite(
                    self.db,
                    src_path,
                    media_root=src_path.parent if include_media else None,
                    _whatsapp_text_only=not include_media,
                    source="ios_usb",
                    progress_callback=self._import_progress,
                )
            else:
                raise FileNotFoundError(
                    "No finished WhatsApp backup found for this iPhone. Reconnect it and retry the transfer."
                )

            if kind == "itunes_backup":
                self._remember_verified(remember_verified, src_path, pw_in_memory)
            if self.on_import_complete:
                self._phase("saving", "Messages imported. Finishing the vault update…")
                self.last_import_hooks = self.on_import_complete(report)

            with self._lock:
                self._state.status = "completed"
                self._state.phase = "completed"
                self._state.percent = 100.0
                self._state.ready_path = ""
                if isinstance(self.last_import_hooks, dict):
                    summary = self.last_import_hooks.get("ai_archive")
                    if isinstance(summary, dict):
                        self._state.archive_counts = tuple(int(summary.get(k, 0)) for k in (
                            "months_total", "months_reused", "messages_reused", "files_written"
                        ))
                # The import report covers the entire backup, including reused files.
                # Keep this USB run's counters separate through completion.
                self._state.last_report = report.to_dict()
                self._state.finished_at = time.time()
                self._state.message = report.detail
                if isinstance(self.last_import_hooks, dict):
                    if self.last_import_hooks.get("compact_error"):
                        self._state.message += " " + self.last_import_hooks["compact_error"]
                    elif self.last_import_hooks.get("compact"):
                        self._state.message += f" Compact archive updated ({self.last_import_hooks['compact']['written']} files written)."
                self._append_log_unlocked(f"Completed: {report.detail}")
        except asyncio.CancelledError:
            stop_watcher.set()
            with self._lock:
                self._proc = None
                self._state.status = "cancelled"
                self._state.phase = "cancelled"
                self._state.message = "USB backup cancelled by user."
                self._state.finished_at = self._state.finished_at or time.time()
                self._append_log_unlocked("Backup stopped (cancelled).")
        except Exception as exc:
            stop_watcher.set()
            with self._lock:
                self._proc = None
                if self._cancel_event.is_set() or self._state.status == "cancelled":
                    self._state.status = "cancelled"
                    self._state.phase = "cancelled"
                    self._state.message = "USB backup cancelled by user."
                    self._state.finished_at = self._state.finished_at or time.time()
                    return
                self._state.failure_stage = self._state.phase
                self._state.status = "error"
                self._state.phase = "error"
                if self._state.backup_saved:
                    self._state.percent = 100
                self._state.finished_at = time.time()
                self._state.message = (
                    "Could not update the saved chat backup. Check file access and available disk space."
                    if self._state.pick_chats and isinstance(exc, OSError) else str(exc)
                )
                if pw_in_memory:
                    self._state.message = self._state.message.replace(pw_in_memory, "[redacted]")
                if self._state.saved_usb and not isinstance(exc, _AutomaticBackupNotice):
                    self._state.message = (
                        "Backup saved. Check the saved password and retry the import from this PC."
                        if self._state.backup_saved else
                        "USB backup stopped. Reconnect the saved iPhone, unlock it and check USB access."
                    )
                if self._state.ready_path and str(exc) == INCORRECT_PASSPHRASE_MSG:
                    self._state.phase = "awaiting_password"
                    self._state.message = "Incorrect backup password. Enter it again to finish without another transfer."
                self._append_log_unlocked(f"Error: {self._state.message}")
        finally:
            pw_in_memory = None
