"""Plan exact WhatsApp attachment imports from a previously previewed Apple backup."""

from __future__ import annotations

import hashlib
import secrets
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .db import VaultDB, normalize_jid
from .media import guess_mime
from .original_matching import References

MEDIA_TYPES = frozenset({"photos", "videos", "audio", "documents"})
_MEDIA_ROOTS = ("Message/Media/", "Documents/Message/Media/")
_MEDIA_EXTENSIONS = {
    **dict.fromkeys("jpg jpeg heic heif png gif bmp webp avif tif tiff".split(), "photos"),
    **dict.fromkeys("mov mp4 m4v avi mkv webm 3gp mpg mpeg".split(), "videos"),
    **dict.fromkeys("mp3 opus ogg ptt m4a aac amr wav flac caf oga".split(), "audio"),
}


def _media_tail(local_rel: str) -> str:
    # A bare name means a file directly in Media. Never match nested files by basename.
    path = local_rel.replace("\\", "/").removeprefix("/")
    for prefix in (*_MEDIA_ROOTS, "Media/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    if any(part in ("", ".", "..") for part in path.split("/")) or ":" in path or "\x00" in path:
        return ""
    return path


def matches_media_path(local_rel: str, manifest_rel: str) -> bool:
    tail = _media_tail(local_rel)
    return bool(tail and any(manifest_rel == root + tail for root in _MEDIA_ROOTS))


def matches_chat_path(chat_jid: str, local_rel: str) -> bool:
    """Reject a stale media relationship into a different chat's named directory."""
    tail = _media_tail(local_rel)
    if not tail:
        return False
    for folder in tail.split("/")[:-1]:
        if folder.lower().endswith(("@g.us", "@s.whatsapp.net", "@c.us", "@lid", "@broadcast")):
            if normalize_jid(folder) != normalize_jid(chat_jid):
                return False
    return True


def _file_id(domain: str, relative_path: str) -> str:
    # Apple assigns each backup member this deterministic identifier.
    return hashlib.sha1(f"{domain}-{relative_path}".encode("utf-8")).hexdigest()


def valid_file_id(domain: str, relative_path: str, file_id: str) -> bool:
    from .ios_importer import WHATSAPP_IOS_DOMAINS

    if domain not in WHATSAPP_IOS_DOMAINS or not isinstance(relative_path, str):
        return False
    db_path = relative_path.removesuffix("-wal")
    known = db_path == "ChatStorage.sqlite" or (
        domain == "AppDomain-net.whatsapp.WhatsApp" and db_path == "Documents/ChatStorage.sqlite"
    )
    return (known or matches_media_path(relative_path, relative_path)) and file_id == _file_id(domain, relative_path)


def _category(path: str, message_type: Any) -> str:
    ext = Path(path).suffix[1:].lower()
    # A video sent as a document still costs as much disk space as any other video.
    if ext in _MEDIA_EXTENSIONS:
        return _MEDIA_EXTENSIONS[ext]
    mime = guess_mime(path)
    if mime != "application/octet-stream":
        return {"image": "photos", "video": "videos", "audio": "audio"}.get(mime.split("/")[0], "documents")
    return {1: "photos", 15: "photos", 2: "videos", 11: "videos", 3: "audio"}.get(message_type, "documents")


_SavedFile = tuple[str, str, int]


def _requested_paths(
    database: Path, jids: frozenset[str], kinds: frozenset[str], db: VaultDB | None,
    references: References | None = None, *, require_all: bool = True,
) -> tuple[dict[str, str], dict[str, _SavedFile | None]]:
    """Only project attachment references of selected chats. No message bodies or contact files."""
    from .ios_importer import _table_columns, apple_ts_to_unix

    with closing(sqlite3.connect(str(database))) as conn:
        chats = _table_columns(conn, "ZWACHATSESSION")
        messages = _table_columns(conn, "ZWAMESSAGE")
        media = _table_columns(conn, "ZWAMEDIAITEM")
        if not chats or not messages:
            raise ValueError("Choose a valid WhatsApp backup.")
        jid_column = "ZCONTACTJID" if "ZCONTACTJID" in chats else "NULL"
        ids = {}
        named_chats = set()
        for pk, raw in conn.execute(f"SELECT Z_PK, {jid_column} FROM ZWACHATSESSION"):
            jid = normalize_jid(raw or f"chat-{pk}@s.whatsapp.net")
            if jid in jids:
                ids[pk] = jid
                if raw:
                    named_chats.add(pk)
        if require_all and set(ids.values()) != jids:
            raise RuntimeError("The Apple backup changed. Preview the chats and review your selection again.")
        if "ZMEDIAITEM" not in messages or "ZMEDIALOCALPATH" not in media:
            return {}, {}
        conn.execute("CREATE TEMP TABLE picked(id INTEGER PRIMARY KEY)")
        conn.executemany("INSERT INTO picked VALUES(?)", ((pk,) for pk in ids))
        kind = "m.ZMESSAGETYPE" if "ZMESSAGETYPE" in messages else "NULL"
        identity = "m.ZSTANZAID, m.ZMESSAGEDATE" if (db or references) and {"ZSTANZAID", "ZMESSAGEDATE"} <= messages else "NULL, NULL"
        direction = "m.ZISFROMME" if references and "ZISFROMME" in messages else "NULL"
        sender = "m.ZFROMJID" if references and "ZFROMJID" in messages else "NULL"
        size = "a.ZFILESIZE" if references and "ZFILESIZE" in media else "NULL"
        selected: dict[str, str] = {}
        saved: dict[str, _SavedFile | None] = {}
        for pk, rel, code, stanza, sent, mine, author, length in conn.execute(f"""
            SELECT m.ZCHATSESSION, a.ZMEDIALOCALPATH, {kind}, {identity}, {direction}, {sender}, {size}
            FROM ZWAMESSAGE m
            JOIN ZWAMEDIAITEM a ON a.Z_PK = m.ZMEDIAITEM
            WHERE m.ZCHATSESSION IN (SELECT id FROM temp.picked)
              AND a.ZMEDIALOCALPATH IS NOT NULL
        """):
            path = rel.strip() if isinstance(rel, str) else ""
            if not path:
                continue
            wanted = _category(path, code) in kinds
            safe = matches_chat_path(ids[pk], path) if wanted else False
            if references is not None:
                tail = _media_tail(path)
                if pk not in named_chats or not safe:
                    references.rejected.add(tail)
                else:
                    references.record(tail, ids[pk], stanza, sent, mine, author, code, length)
            if wanted:
                # Keep an empty marker for requested items we could not locate safely.
                selected.setdefault(path, "")
                if safe:
                    selected[path] = _media_tail(path)
                    if db is not None:
                        existing = db.saved_attachment(ids[pk], stanza, apple_ts_to_unix(sent))
                        # Every message referring to a file must already have the same original.
                        if saved.setdefault(path, existing) != existing:
                            saved[path] = None
        return selected, saved


def _skip_saved_files(
    db: VaultDB, mapping: dict[str, str], sizes: dict[str, int], saved: dict[str, _SavedFile | None],
) -> int:
    """Avoid a second phone pass when exact messages already have verified originals."""
    by_id: dict[str, _SavedFile | None] = {}
    for path, fid in mapping.items():
        existing = saved.get(path)
        if fid and by_id.setdefault(fid, existing) != existing:
            by_id[fid] = None
    verified: dict[str, bool] = {}
    for fid, item in by_id.items():
        if item is None:
            continue
        sha, rel, size = item
        if sizes[fid] != size:
            continue
        if sha not in verified:
            try:
                verified[sha] = db.media_store.verify_file(rel, sha)
            except (OSError, ValueError):
                verified[sha] = False
        if verified[sha]:
            del sizes[fid]
    for path, fid in list(mapping.items()):
        if fid and fid not in sizes:
            del mapping[path]
    return len(by_id) - len(sizes)


def _candidate_ids(tail: str):
    from .ios_importer import WHATSAPP_IOS_DOMAINS

    for domain in WHATSAPP_IOS_DOMAINS:
        for root in _MEDIA_ROOTS:
            yield _file_id(domain, root + tail)


def _source_stamp(folder: Path, attachment_ids: set[str]) -> bytes:
    """Guard against a refreshed or replaced snapshot between review and import."""
    from .ios_importer import _safe_backup_entry
    from .usb_sync import _PICK_IDS

    digest = hashlib.sha256()

    def record(path: Path) -> None:
        try:
            entry = path.lstat()
        except FileNotFoundError:
            digest.update(b"-")
            return
        if path.resolve() != path or not _safe_backup_entry(path):
            raise ValueError("Backup files must be regular files in the selected backup.")
        digest.update(repr((entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns)).encode())

    # SQLite may create or change the shared-memory sidecar during a read.
    _safe_backup_entry(folder / "Manifest.db-shm")
    for name in ("Manifest.db", "Manifest.db-wal", "Manifest.db-journal", "Manifest.plist", "Status.plist", "Info.plist"):
        record(folder / name)
    for fid in sorted(_PICK_IDS | attachment_ids):
        record(folder / fid[:2] / fid)
        record(folder / fid)
    return digest.digest()


def _local_size(folder: Path, fid: str) -> int | None:
    from .ios_importer import _selected_payload

    try:
        file = _selected_payload(folder, fid)
        return file.stat().st_size if file else None
    except (ValueError, OSError):
        return None


def _resolve_files(
    manifest: Path, folder: Path, requested: dict[str, str], *, usb: bool, encrypted: bool,
    references: References | None = None,
) -> tuple[dict[str, str], dict[str, int]]:
    """Match only exact candidates using Apple's fileID index, including on very large backups."""
    from .ios_importer import _table_columns
    from .usb_sync import _parse_manifest_file_meta

    tails = set(requested.values()) - {""}
    files: dict[str, str] = {}
    sizes: dict[str, int] = {}
    if tails:
        # Reusable sources must have finished manifests without pending journals.
        mode = "?mode=ro&immutable=1" if references else "?mode=ro"
        with closing(sqlite3.connect(manifest.as_uri() + mode, uri=True)) as conn:
            columns = _table_columns(conn, "Files")
            if references and "FLAGS" not in columns:
                return dict.fromkeys(requested, ""), {}
            # SQLite temporary tables work even on a read-only manifest. This also
            # avoids a full scan per chunk for older backups with no fileID index.
            conn.execute("CREATE TEMP TABLE candidates(id TEXT PRIMARY KEY) WITHOUT ROWID")
            conn.executemany("INSERT OR IGNORE INTO candidates VALUES (?)",
                             ((fid,) for tail in tails for fid in _candidate_ids(tail)))
            meta = "NULL"
            if (usb or encrypted or references) and "FILE" in columns:
                # An oversized or invalid metadata record cannot be treated as
                # an absent digest when pairing two different snapshots.
                meta = "CASE WHEN length(file) <= 524288 OR file IS NULL THEN file ELSE 0 END"
            regular = "AND flags = 1" if "FLAGS" in columns else ""
            rows = conn.execute(f"""
                SELECT fileID, domain, relativePath, {meta}
                FROM Files WHERE fileID IN (SELECT id FROM temp.candidates) {regular}
            """)
            for fid, domain, rel, blob in rows:
                if not valid_file_id(domain, rel, fid):
                    continue
                tail = _media_tail(rel)
                if tail not in tails or not matches_media_path(rel, rel):
                    continue
                # Never choose between two domains by manifest order, even when
                # only one of the corresponding payloads is currently on disk.
                if tail in files:
                    files[tail] = ""
                    continue
                size = None if usb else _local_size(folder, fid)
                if not usb and not size:
                    files[tail] = ""
                    continue
                if references is not None:
                    size = references.file_check(tail, fid, 0 if usb or encrypted else size, blob)
                    if not size:
                        files[tail] = ""
                        continue
                elif usb or encrypted:
                    size = _parse_manifest_file_meta(blob, 0)[0] if isinstance(blob, bytes) else 0
                files[tail] = fid
                sizes[fid] = size or 0
    mapping = {path: files.get(tail, "") for path, tail in requested.items()}
    return mapping, {fid: sizes[fid] for fid in set(mapping.values()) if fid}


def parse_selection(body: dict[str, Any]) -> tuple[Path, frozenset[str], frozenset[str]]:
    raw = body.get("path")
    jids = body.get("selected_chat_jids")
    kinds = body.get("media_types")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Choose an Apple backup folder.")
    if not isinstance(jids, list) or not jids or any(not isinstance(jid, str) or not jid.strip() for jid in jids):
        raise ValueError("Select at least one chat.")
    if not isinstance(kinds, list) or not kinds or any(not isinstance(k, str) or k not in MEDIA_TYPES for k in kinds):
        raise ValueError("Select at least one valid attachment type.")
    if body.get("backup_password") is not None and not isinstance(body["backup_password"], str):
        raise ValueError("Invalid backup password.")
    return Path(raw.strip()).expanduser().resolve(), frozenset(normalize_jid(jid) for jid in jids), frozenset(kinds)


@dataclass(frozen=True)
class LocalOriginals:
    folder: Path
    stamp: bytes
    checks: dict[str, tuple[int, bytes]]


@dataclass(frozen=True)
class MediaPlan:
    folder: Path
    jids: frozenset[str]
    kinds: frozenset[str]
    usb: bool
    selected: dict[str, str]
    sizes: dict[str, int]
    stamp: bytes
    already_saved: int = 0
    privacy: tuple[dict[str, Any], str] | None = None
    originals: LocalOriginals | None = None
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    created: float = field(default_factory=time.monotonic)

    @property
    def requires_usb(self) -> bool:
        return self.usb and self.originals is None

    @property
    def working_bytes(self) -> int:
        # During USB import the temporary backup and vault can coexist on disk.
        return sum(self.sizes.values()) * (2 if self.requires_usb else 1)

    def summary(self, output: Path) -> dict[str, Any]:
        return {
            "plan_token": self.token,
            "media_files": len(self.sizes),
            "media_bytes": sum(self.sizes.values()),
            "working_bytes": self.working_bytes,
            "already_saved": self.already_saved,
            "unknown_sizes": sum(size == 0 for size in self.sizes.values()),
            "unavailable": sum(not fid for fid in self.selected.values()),
            "requires_usb": self.requires_usb,
            "local_originals": self.originals is not None,
            "without_checksum": (
                sum(not digest for _, digest in self.originals.checks.values()) if self.originals else 0
            ),
            "free_bytes": shutil.disk_usage(output).free,
        }

    def check_source(self) -> None:
        ids = set() if self.usb else set(self.sizes)
        if self.stamp != _source_stamp(self.folder, ids):
            raise RuntimeError("The Apple backup changed. Check the attachments again before importing.")
        if self.originals and self.originals.stamp != _source_stamp(self.originals.folder, set(self.sizes)):
            raise RuntimeError("The local originals backup changed. Check the attachments again before importing.")


@contextmanager
def _stage_for_review(
    folder: Path, password: str | None, *, immutable: bool = False,
) -> Iterator[tuple[Path, Path, bool]]:
    """Close one backup and release its temporary database before opening the next."""
    from . import ios_importer as ios

    if not folder.is_dir() or not (folder / "Manifest.db").is_file():
        raise ValueError("Choose an Apple backup containing Manifest.db.")
    encrypted = ios.is_ios_backup_encrypted(folder)
    with ExitStack() as stack:
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="wavault-media-plan-")))
        manifest = folder / "Manifest.db"
        provider = None
        if encrypted:
            provider = stack.enter_context(ios._open_encrypted_backup(folder, password))
            manifest = temp / "Manifest.db"
            try:
                provider[0].save_manifest_file(str(manifest))
            except provider[1] as exc:
                raise ValueError(ios.INCORRECT_PASSPHRASE_MSG) from exc
        database = ios.stage_selected_chatstorage(manifest, folder, temp, provider, immutable=immutable)
        yield database, manifest, encrypted


def _match_originals(
    folder: Path, password: str | None, jids: frozenset[str], kinds: frozenset[str],
    current: References, mapping: dict[str, str], sizes: dict[str, int],
) -> LocalOriginals:
    from .ios_importer import INCORRECT_PASSPHRASE_MSG

    before = _source_stamp(folder, set())
    older = References()
    try:
        with _stage_for_review(folder, password, immutable=True) as (database, manifest, encrypted):
            # A newer chat missing from the older backup must not block the others.
            _requested_paths(database, jids, kinds, None, older, require_all=False)
            candidates = {path: _media_tail(path) for path, fid in mapping.items() if fid}
            matches = {path: tail for path, tail in candidates.items() if current.matches(older, tail)}
            found, _ = _resolve_files(manifest, folder, matches, usb=False, encrypted=encrypted, references=older)
    except ValueError as exc:
        if str(exc) == INCORRECT_PASSPHRASE_MSG:
            raise ValueError("Incorrect password for the local originals backup.") from None
        raise
    checks = {}
    for path, fid in mapping.items():
        check = current.common_check(older, fid) if found.get(path) == fid else None
        if check:
            checks[fid] = check
        else:
            mapping[path] = ""
    for fid in sizes.keys() - checks.keys():
        del sizes[fid]
    if _source_stamp(folder, set()) != before:
        raise RuntimeError("The local originals backup changed. Check the attachments again.")
    return LocalOriginals(folder, _source_stamp(folder, set(sizes)), checks)


def plan_selected_media(
    folder: Path, jids: frozenset[str], kinds: frozenset[str], *, usb: bool, password: str | None,
    db: VaultDB | None = None, originals_dir: Path | None = None, originals_password: str | None = None,
) -> MediaPlan:
    """The preview never decrypts or copies any attachment or reads the iPhone address book."""
    if originals_dir is not None and (not usb or originals_dir == folder):
        raise ValueError("Choose a different local backup for the iPhone chat picker.")
    initial = _source_stamp(folder, set())
    references = References() if originals_dir else None
    with _stage_for_review(folder, password, immutable=references is not None) as (database, manifest, encrypted):
        requested, saved = _requested_paths(database, jids, kinds, db if usb else None, references)
        mapping, sizes = _resolve_files(manifest, folder, requested, usb=usb, encrypted=encrypted, references=references)
        skipped = _skip_saved_files(db, mapping, sizes, saved) if db and usb else 0
    originals = None
    if originals_dir and references:
        originals = _match_originals(originals_dir, originals_password, jids, kinds, references, mapping, sizes)
    if _source_stamp(folder, set()) != initial:
        raise RuntimeError("The Apple backup changed. Check the attachments again before importing.")
    stamp = _source_stamp(folder, set(sizes)) if not usb else initial
    privacy = (db.get_sync_filter(), db.get_setting("sync_folder", "")) if db else None
    return MediaPlan(folder, jids, kinds, usb, mapping, sizes, stamp, skipped, privacy, originals)
