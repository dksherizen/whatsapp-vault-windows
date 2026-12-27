"""Check a completed USB picker candidate before replacing the previous snapshot."""

from __future__ import annotations

import asyncio
import plistlib
import sqlite3
import stat
import tempfile
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from . import apple_backups as apple
from . import ios_importer as ios
from .usb_baseline import _PAYLOADS, _copy_file, _missing, _stamp
from .usb_sync import _DATABASE_PATHS, _DEVICE_ID, CHATSTORAGE_FILE_IDS

_CheckCancel = Callable[[], None]
_RAW = "ChatStorage.sqlite"
_ERROR = (
    "The updated WhatsApp backup could not be verified. Reconnect the same unlocked iPhone, "
    "check your backup password and free disk space, then retry."
)


def _require(condition: object) -> None:
    if not condition:
        raise ValueError(_ERROR)


def _file(path: Path, *, empty_wal: bool = False) -> Path | None:
    info = apple._entry(path)
    if info is None and _missing(path):
        return None
    _require(info and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (empty_wal or info.st_size > 0))
    return path


def _metadata(folder: Path, device: str) -> bool:
    _require(_DEVICE_ID.fullmatch(device) and folder.resolve(strict=True) == folder and apple._directory(folder))
    for name in ("Snapshot", "Manifest.db-wal", "Manifest.db-shm", "Manifest.db-journal", _RAW + "-journal"):
        _require(_missing(folder / name))
    _require(_file(folder / "Status.plist"))
    _require(apple._plist(folder / "Status.plist").get("SnapshotState") == "finished")
    _require(_file(folder / "Manifest.plist"))
    manifest = apple._plist(folder / "Manifest.plist")
    encrypted = manifest.get("IsEncrypted", False)
    _require(manifest and isinstance(encrypted, bool))

    identities = []
    records = [manifest]
    if info := _file(folder / "Info.plist"):
        # DeviceLink's installed app list can exceed the discovery plist limit.
        with info.open("rb") as stream:
            records.append(plistlib.load(stream))
    for data in records:
        _require(isinstance(data, dict) and isinstance(data.get("Lockdown", {}), dict))
        lockdown = data.get("Lockdown", {})
        if "UniqueDeviceID" in lockdown:
            identities.append(lockdown["UniqueDeviceID"])
        identities.extend(data[key] for key in ("UniqueDeviceID", "Unique Identifier", "Target Identifier") if key in data)
    _require(identities and all(isinstance(v, str) and v.casefold() == device.casefold() for v in identities))
    return encrypted


def _payloads(folder: Path) -> dict[tuple[str, str], Path]:
    """Look up only the three recognized layouts and their own WALs."""
    files = {}
    for key, fid in _PAYLOADS.items():
        shard = folder / fid[:2]
        _require(_missing(shard) or apple._directory(shard))
        is_wal = key[1].endswith("-wal")
        flat = _file(folder / fid, empty_wal=is_wal)
        nested = _file(shard / fid, empty_wal=is_wal)
        _require(not (flat and nested))
        if flat or nested:
            files[key] = flat or nested
    for domain, name in files:
        _require((domain, name.removesuffix("-wal")) in files)
    return files


def _readonly(path: Path) -> sqlite3.Connection:
    # A finished manifest cannot have uncheckpointed sidecars. Never let
    # SQLite create a journal or shared-memory file in the candidate.
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def _page_size(path: Path) -> int:
    # A partial last page can go unnoticed by a narrow manifest query. Use
    # SQLite's own page count only when the header marks it as current.
    with path.open("rb") as stream:
        header = stream.read(100)
    _require(len(header) == 100 and header.startswith(ios.SQLITE_MAGIC))
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    length = path.stat().st_size
    _require(512 <= page_size <= 65536 and length % page_size == 0)
    pages = int.from_bytes(header[28:32], "big")
    if pages and header[24:28] == header[92:96]:
        _require(length >= pages * page_size)
    return page_size


@contextmanager
def _checked(conn: sqlite3.Connection, check_cancel: _CheckCancel):
    # SQLite converts exceptions in a progress callback into OperationalError.
    # Preserve actual cancellation without masking unrelated SQLite failures.
    cancelled = False

    def progress() -> int:
        nonlocal cancelled
        try:
            check_cancel()
        except asyncio.CancelledError:
            cancelled = True
            return 1
        return 0

    with closing(conn):
        check_cancel()
        conn.set_progress_handler(progress, 10000)
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            yield conn
        finally:
            if cancelled:
                raise asyncio.CancelledError


def _manifest_entries(manifest: Path, check_cancel: _CheckCancel) -> set[tuple[str, str]]:
    entries = set()
    _page_size(manifest)
    with _checked(_readonly(manifest), check_cancel) as conn:
        _require(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Files' COLLATE NOCASE"
        ).fetchone())
        cols = ios._table_columns(conn, "Files")
        _require({"FILEID", "DOMAIN", "RELATIVEPATH"} <= cols)
        flags = "flags" if "FLAGS" in cols else "1"
        # Match the encrypted provider's domain LIKE semantics too. Case
        # aliases and duplicate paths must never silently choose another ID.
        where = " OR ".join("(domain LIKE ? AND relativePath = ?)" for _ in _PAYLOADS)
        ids = ",".join("?" for _ in _PAYLOADS)
        rows = conn.execute(
            f"SELECT fileID, domain, relativePath, {flags} FROM Files "
            f"WHERE fileID IN ({ids}) OR {where}",
            [*_PAYLOADS.values(), *(value for pair in _PAYLOADS for value in pair)],
        )
        for fid, domain, name, flag in rows:
            key = (domain, name)
            _require(key in _PAYLOADS and _PAYLOADS[key] == fid and key not in entries and flag == 1)
            entries.add(key)
    return entries


def _check_wal(conn: sqlite3.Connection, wal: Path, page_size: int, check_cancel: _CheckCancel) -> None:
    # SQLite normally ignores damaged WAL tails. Check how many committed
    # frames it actually recovered on the disposable copy before accepting it.
    stride = page_size + 24
    frames, extra = divmod(wal.stat().st_size - 32, stride)
    _require(frames >= 0 and not extra)
    with wal.open("rb") as stream:
        header = stream.read(32)
    _require(int.from_bytes(header[:4], "big") in (0x377F0682, 0x377F0683))
    _require(int.from_bytes(header[4:8], "big") == 3007000)
    _require(int.from_bytes(header[8:12], "big") == page_size)
    busy, recovered, checkpointed = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    _require(not busy and 0 <= recovered == checkpointed <= frames)
    if recovered == frames:
        return
    # After the last good commit, a live WAL can contain uncommitted pages
    # followed by old frames left in place on restart. Never silently discard
    # a current transaction's commit frame, even if SQLite ignored it.
    with wal.open("rb") as stream:
        for index in range(recovered, frames):
            check_cancel()
            stream.seek(32 + index * stride)
            frame = stream.read(24)
            _require(len(frame) == 24)
            if frame[8:16] != header[16:24]:
                previous = int.from_bytes(frame[8:12], "big")
                _require((previous + 1) % (1 << 32) == int.from_bytes(header[16:20], "big"))
                break
            _require(int.from_bytes(frame[:4], "big") and not int.from_bytes(frame[4:8], "big"))


def _check_database(database: Path, wal: Path | None, check_cancel: _CheckCancel) -> None:
    page_size = _page_size(database)
    with _checked(sqlite3.connect(str(database)) if wal else _readonly(database), check_cancel) as conn:
        if wal:
            _check_wal(conn, wal, page_size, check_cancel)
        _require(conn.execute("PRAGMA quick_check(1)").fetchone() == ("ok",))
        tables = {name.upper() for name, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        _require({"ZWACHATSESSION", "ZWAMESSAGE"} <= tables)
        _require("Z_PK" in ios._table_columns(conn, "ZWACHATSESSION"))
        _require({"Z_PK", "ZCHATSESSION"} <= ios._table_columns(conn, "ZWAMESSAGE"))


def _validate(folder: Path, device: str, password: str | None, check_cancel: _CheckCancel) -> None:
    check_cancel()
    encrypted = _metadata(folder, device)
    manifest = _file(folder / "Manifest.db")
    files = _payloads(folder)
    raw = _file(folder / _RAW)
    raw_wal = _file(folder / (_RAW + "-wal"), empty_wal=True)
    _file(folder / (_RAW + "-shm"))
    with ExitStack() as stack:
        provider = None
        if manifest:
            _require(files and not raw and not raw_wal)
            if encrypted:
                if not password:
                    # The picker can be unlocked later. Without credentials
                    # only the identity, receipt set and ciphertext are known.
                    # An encrypted database contains at least one SQLite page
                    # in whole cipher blocks. A checkpointed WAL may be empty.
                    for path in (manifest, *files.values()):
                        length = path.stat().st_size
                        _require(length % 16 == 0)
                        if path == manifest or path.name in CHATSTORAGE_FILE_IDS:
                            with path.open("rb") as stream:
                                prefix = stream.read(len(ios.SQLITE_MAGIC))
                            _require(length >= 512 and len(prefix) == len(ios.SQLITE_MAGIC) and prefix != ios.SQLITE_MAGIC)
                    return
                provider, _ = stack.enter_context(ios._open_encrypted_backup(folder, password))
                tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="wv-manifest-"))
                manifest = Path(tmp) / "Manifest.db"
                provider.save_manifest_file(str(manifest))
            # Live Apple files can differ from the manifest's reported size.
            # Verify the actual SQLite pages and committed frames instead.
            _require(files.keys() == _manifest_entries(manifest, check_cancel))
        else:
            _require(raw and not encrypted and not files)
            files = {("", _RAW): raw}
            if raw_wal:
                files["", _RAW + "-wal"] = raw_wal

        for domain, name in (*_DATABASE_PATHS, ("", _RAW)):
            if (domain, name) not in files:
                continue
            with tempfile.TemporaryDirectory(prefix="wv-check-") as tmp:
                wal = files.get((domain, name + "-wal"))
                if wal and not wal.stat().st_size:
                    wal = None
                staged = {}
                for suffix in ("", "-wal") if wal else ("",):
                    check_cancel()
                    key = (domain, name + suffix)
                    source, target = files[key], Path(tmp) / (_RAW + suffix)
                    if provider:
                        provider.extract_file(relative_path=key[1], domain_like=domain, output_filename=str(target))
                    elif wal:
                        _copy_file(source, target, _stamp(source.stat()), check_cancel=check_cancel)
                    else:
                        target = source
                    if not suffix or target.stat().st_size:
                        staged[suffix] = target
                _check_database(staged[""], staged.get("-wal"), check_cancel)


def validate_refresh(
    folder: Path, device: str, password: str | None, *, check_cancel: _CheckCancel | None = None,
) -> None:
    """Raise only a safe diagnostic if the new picker snapshot cannot be trusted."""
    try:
        _validate(Path(folder).absolute(), device, password, check_cancel or (lambda: None))
        if check_cancel:
            check_cancel()
    except Exception:  # noqa: BLE001 - provider errors can include private paths and credentials
        raise ValueError(_ERROR) from None
