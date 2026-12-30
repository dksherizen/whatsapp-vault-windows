"""Conflict-free Multi-PC Shared Folder Sync (Google Drive / OneDrive / Dropbox / NAS).

Architecture:
- Each PC keeps its live SQLite WAL database strictly local (never placed inside cloud sync!).
- The shared folder contains immutable bundles, media blobs, and an optional AI archive:
    <sync_folder>/bundles/<machine_id>-<utc_ts>-<short_uuid>.json.gz
    <sync_folder>/media/<sha256[:2]>/<sha256>.<ext>
    <sync_folder>/Chats/PC-…/   (readable pages per paired computer)
    <sync_folder>/ai-archive/   (legacy mirror)
- Every file is written atomically (.tmp -> os.replace) so cloud clients never sync partial files
  or produce conflicting database copies.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import shutil
import gzip
import hashlib
import json
import os
import re
import stat
import time
import tempfile
import threading
import uuid
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from . import reader
from .db import VaultDB, normalize_jid
from .media import SHA256_RE, StoredMedia, guess_mime, open_media_stream, valid_media_path

if TYPE_CHECKING:
    from .ai_archive import AIArchiveReport

BUNDLE_FILENAME_RE = re.compile(r"^[\w.-]+\.json\.gz$")


@dataclass
class CloudSyncReport:
    sync_folder: str
    machine_id: str
    bundles_pulled: int = 0
    messages_pulled: int = 0
    media_pulled: int = 0
    bundle_pushed: Optional[str] = None
    messages_pushed: int = 0
    media_pushed: int = 0
    enrichments_pulled: int = 0
    enrichments_pushed: int = 0
    ai_archive_files_written: int = 0
    synced_at: float = 0.0
    bundles_pending: int = 0
    messages_deferred: int = 0
    ai_cleanup_pending: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sync_folder": self.sync_folder,
            "machine_id": self.machine_id,
            "bundles_pulled": self.bundles_pulled,
            "messages_pulled": self.messages_pulled,
            "media_pulled": self.media_pulled,
            "bundle_pushed": self.bundle_pushed,
            "messages_pushed": self.messages_pushed,
            "media_pushed": self.media_pushed,
            "enrichments_pulled": self.enrichments_pulled,
            "enrichments_pushed": self.enrichments_pushed,
            "ai_archive_files_written": self.ai_archive_files_written,
            "synced_at": self.synced_at,
            "bundles_pending": self.bundles_pending,
            "messages_deferred": self.messages_deferred,
            "ai_cleanup_pending": self.ai_cleanup_pending,
        }


Progress = Callable[[str, int, int], None]


def _tracked(items, phase, progress, total=None):
    """Count processed items, including checks for existing or delayed originals."""
    total = len(items) if total is None else total
    if not progress:
        yield from items
        return
    if total:
        progress(phase, 0, total)
    stride = max(1, total // 1000)
    for n, item in enumerate(items, 1):
        yield item
        if n % stride == 0 or n == total:
            progress(phase, n, total)


class _OutgoingMessages(list):
    """Keep the existing streaming JSON format while observing encoder progress."""
    def __init__(self, messages, progress):
        super().__init__(messages)
        self.progress = progress

    def __iter__(self):
        return _tracked(super().__iter__(), "Writing messages to the sync folder", self.progress, len(self))


def _atomic_write_bundle(target: Path, document: dict[str, Any]) -> None:
    """Stream directly to gzip instead of building extra copies of an entire archive in RAM."""
    tmp = target.parent / f".{uuid.uuid4().hex}.tmp"
    try:
        with gzip.open(tmp, "xt", encoding="utf-8", compresslevel=6) as stream:
            json.dump(document, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if os.name == "nt":
            os.rename(tmp, target)  # Windows fails if the immutable destination exists.
        else:
            os.link(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _check_media_reference(sha: str, rel: str) -> None:
    """Only accept canonical, content-addressed paths, including on Windows."""
    if not valid_media_path(sha, rel):
        raise ValueError("Invalid sync media path")


def _media_path(root: Path, sha: str, rel: str) -> Path:
    _check_media_reference(sha, rel)
    path = root / rel
    if path.resolve() != path:
        raise ValueError("Sync media path redirects outside its storage location")
    return path


def _matches_sha(path: Path, sha: str) -> bool:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest() == sha


# Two local producers can address the same file. Serialize by digest locally,
# then tolerate brief sharing violations from a provider or another process.
_blob_locks = tuple(threading.Lock() for _ in range(256))


def _copy_verified_blob(src: Path, dst: Path, sha: str, *, outgoing: bool = False) -> bool:
    with _blob_locks[int(sha[:2], 16)]:
        for delay in (0, .02, .05, .1, .2, .4):
            if delay:
                time.sleep(delay)
            try:
                return _copy_blob_once(src, dst, sha, outgoing=outgoing)
            except PermissionError:
                if delay == .4:
                    raise


_reserve_lock = threading.Lock()
_reserved = {}
_WINDOWS = os.name == "nt"


@contextmanager
def _headroom(src, destination, outgoing):
    """Account for concurrent outgoing writers before allocating temporary files."""
    if not outgoing or not _WINDOWS:
        yield
        return
    volume = destination.anchor.casefold()
    size = src.stat().st_size
    with _reserve_lock:
        total = _reserved.get(volume, 0) + size
        if shutil.disk_usage(destination).free < total + 5 * 2**30:
            raise RuntimeError("Folder sync paused. Free space on the destination drive "
                               "for the next original plus 5 GiB, then retry.")
        _reserved[volume] = total
    try:
        yield
    finally:
        with _reserve_lock:
            _reserved[volume] -= size


def _copy_blob_once(src: Path, dst: Path, sha: str, *, outgoing: bool = False) -> bool:
    """Return True after a verified copy, False if already present."""
    if dst.is_file() and _matches_sha(dst, sha):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Keep staging names shorter than the final hash. A long cloud path
    # can fit the original but exceed Windows MAX_PATH with a second ID.
    tmp = dst.parent / f".{uuid.uuid4().hex}.tmp"
    try:
        digest = hashlib.sha256()
        # A shared .tmp file can already be visible to other computers.
        # Never reopen the source between verification and publication.
        source = open_media_stream(src, sha) if outgoing else src.open("rb")
        with source as reader, _headroom(src, dst.parent, outgoing), tmp.open("xb") as writer:
            while chunk := reader.read(1024 * 1024):
                digest.update(chunk)
                writer.write(chunk)
        if digest.hexdigest() != sha:
            raise ValueError("Incorrect SHA-256 for sync attachment")
        if os.name == "nt" and not dst.exists():
            try:
                os.rename(tmp, dst)
                return True
            except FileExistsError:
                pass
        if dst.is_file() and _matches_sha(dst, sha):
            return False
        os.replace(tmp, dst)
        return True
    finally:
        tmp.unlink(missing_ok=True)


MARKER = "Vault2-beta.id"


def inspect_destination(db: VaultDB, folder: str) -> dict[str, str]:
    """Review the exact destination without changing either folder."""
    root = Path(folder).expanduser()
    if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
        raise ValueError("Choose a connected, existing folder.")
    if any((ancestor / ".vault-private-recovery").exists() for ancestor in (root, *root.parents)):
        raise ValueError("Do not pair a private recovery or trial folder.")
    previous = db.get_setting("sync_folder")
    current = db.get_setting("sync_v2_id")
    if previous and Path(previous) == root and current:
        validate_sync_folder(db, root)
    else:
        _check_location(db, root)
        if previous and (root.is_relative_to(previous) or Path(previous).is_relative_to(root)):
            raise ValueError("Choose a separate folder outside the current Vault folder.")
    if os.environ.get("LOCALAPPDATA"):
        stable = (Path(os.environ["LOCALAPPDATA"]) / "WhatsAppVault").resolve()
        if root.is_relative_to(stable) or stable.is_relative_to(root):
            raise ValueError("Keep sync outside the installed vault.")
    if root.is_relative_to(db.db_path.parent) or root == root.parent:
        raise ValueError("Choose a dedicated folder outside your private vault.")
    identity = ""
    if (root / MARKER).exists():
        identity = read_identity(root)
    elif any(root.iterdir()):
        raise ValueError("Choose an empty folder or wait for the existing Vault folder to finish syncing.")
    return dict(folder=str(root), identity=identity, previous=previous, current=current)


DIRECT_NOTICE = "Direct OneDrive uploads require Vault 2.0.10. Folder sync is paused to protect local space."


def _check_folder_mode(db):
    # Never silently convert a direct-upload profile to a full local mirror.
    if db.get_setting("direct_id"):
        raise RuntimeError(DIRECT_NOTICE)
    if db.get_setting("upload_paused") == "1":
        raise RuntimeError("Folder sync is paused. Resume in Storage.")


def connect_beta(db: VaultDB, folder: str, *, reviewed=None) -> None:
    """An explicit reviewed save can switch directly without disconnecting first."""
    if db.get_setting("direct_id"):
        raise RuntimeError(DIRECT_NOTICE)
    previous = db.get_setting("sync_folder")
    if not folder:
        db.set_settings({"direct_id": "", "upload_paused": "", "folder_copy_confirmed": "", "sync_folder": "", "sync_v2_id": "", "last_cloud_sync_ts": "",
                         "folder_last_success": "", "folder_last_report": "", "folder_last_transfer": "",
                         "readable_id": ""})
        return
    if reviewed is None and previous and Path(previous) != Path(folder):
        raise ValueError("Review the new location before changing folders.")
    destination = inspect_destination(db, folder)
    if reviewed is not None and destination != reviewed:
        raise ValueError("The folder changed. Choose it again and review the location.")
    root = Path(destination["folder"])
    identity = destination["identity"]
    if reviewed is not None and identity:
        # A readable folder may be shared read-only. Check before retiring the old pairing.
        with tempfile.TemporaryFile(dir=root):
            pass
    if not identity:
        identity = uuid.uuid4().hex
        with (root / MARKER).open("x", encoding="ascii") as output:
            output.write(identity)
    if read_identity(root) != identity:
        raise ValueError("The Vault folder changed. Choose it again.")
    changed = not previous or Path(previous) != root or identity != destination["current"]
    settings = {"sync_folder": str(root), "sync_v2_id": identity}
    if reviewed is not None and (changed or not db.get_setting("readable_id")):
        settings.update(readable_id=uuid.uuid4().hex, readable_pending="1")
    if changed:
        settings.update(direct_id="", upload_paused="", folder_copy_confirmed="", last_cloud_sync_ts="", folder_last_success="", folder_last_report="", folder_last_transfer="")
        db.save_sync_destination(settings)
    else:
        db.set_settings(settings)


def read_identity(root: Path) -> str:
    marker = root / MARKER
    if marker.resolve() != marker or not marker.is_file() or marker.stat().st_size != 32:
        raise ValueError("Wait for your cloud folder to finish syncing.")
    identity = marker.read_text(encoding="ascii")
    if not re.fullmatch("[0-9a-f]{32}", identity):
        raise ValueError("Invalid Vault 2 folder identity.")
    return identity


def validate_sync_folder(db: VaultDB, folder: Path) -> Path:
    """Keep the shared mirror disjoint from private vault data, including through links."""
    root = Path(folder).expanduser().resolve()
    identity = db.get_setting("sync_v2_id")
    if identity and (root != Path(db.get_setting("sync_folder")) or read_identity(root) != identity):
        raise ValueError("Cloud folder changed. Reconnect the original folder.")
    return _check_location(db, root)


def _check_location(db: VaultDB, root: Path) -> Path:
    local = db.db_path.parent
    compact = db.get_setting("compact_archive_folder")
    if compact and (root.is_relative_to(compact) or Path(compact).is_relative_to(root)):
        raise ValueError("Keep multi-PC sync separate from the compact text archive.")
    external = getattr(db, "external", None)
    private = external.root() if external and external.binding else db.media_store.root
    protected = (private, (local / "media").resolve(), (local / "usb_staging").resolve(), (local / "ai-archive").resolve(),
                 (local / "AI Folders").resolve())
    if local.is_relative_to(root) or any(
        root.is_relative_to(path) or path.is_relative_to(root) for path in protected
    ):
        raise ValueError("Choose a dedicated sync folder separate from the vault and its private data.")
    for name in ("bundles", "media", "ai-archive", "Chats", "status"):
        child = root / name
        if child.resolve() != child:
            raise ValueError(f"The shared {name} directory must not redirect to another location.")
    return root


def ensure_sync_layout(sync_folder: Path) -> tuple[Path, Path]:
    root = Path(sync_folder).expanduser().resolve()
    bundles_dir = root / "bundles"
    media_dir = root / "media"
    bundles_dir.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)
    return bundles_dir, media_dir


# Each checkpoint is a normal immutable v1 bundle, readable by earlier PCs.
# Keep small syncs together. In a large pass publish text first, then group
# all references to an original into the same independently retryable batch.
_MEDIA_BATCH = 256


def _outgoing_batches(payload, enrichments):
    media = payload["media"]
    ordered = {item["sha256"]: i // _MEDIA_BATCH for i, item in enumerate(media)}
    batches = {}
    for mid, message in zip(payload["message_ids"], payload["messages"], strict=True):
        sha = message["media_sha256"]
        # A missing media row must go through the normal deferral checks.
        key = ordered.get(sha, 0) if sha else -1
        batch = batches.setdefault(key, {"messages": [], "message_ids": []})
        batch["messages"].append(message)
        batch["message_ids"].append(mid)
    by_sha = {item["sha256"]: item for item in enrichments}
    for key in sorted(batches):
        batch = batches[key]
        jids = {msg["chat_jid"] for msg in batch["messages"]}
        batch["chats"] = [chat for chat in payload["chats"] if chat["jid"] in jids]
        start = key * _MEDIA_BATCH
        batch["media"] = [] if key < 0 else media[start:start + _MEDIA_BATCH]
        extras = [by_sha.pop(item["sha256"]) for item in batch["media"] if item["sha256"] in by_sha]
        yield max(0, start), batch, extras
    # Standalone transcript edits for previously delivered originals.
    if by_sha:
        yield len(media), {"chats": [], "messages": [], "message_ids": [], "media": []}, list(by_sha.values())


def push_to_shared_folder(db: VaultDB, sync_folder: Path, *, progress: Progress | None = None) -> dict[str, Any]:
    """Export locally unpushed allowed messages & media in immutable .json.gz bundles.

    Strictly enforces Work-Chats-Only allowlist: when sync_filter_mode == 'selected',
    unselected/personal chats and their media NEVER leave this PC.
    """
    _check_folder_mode(db)
    bundles_dir, remote_media_dir = ensure_sync_layout(validate_sync_folder(db, sync_folder))
    allowed_ids = db.get_effective_sync_chat_ids()
    if progress:
        progress("Preparing outgoing messages", 0, 0)
    payload = db.get_unpushed_payload(allowed_chat_ids=allowed_ids)
    if (_WINDOWS and not db.get_setting("folder_copy_confirmed") and payload["media"]
            and sum(m["size_bytes"] for m in payload["media"]) + 5 * 2**30 > shutil.disk_usage(remote_media_dir).free):
        from .storage_space import in_onedrive
        if in_onedrive(remote_media_dir):
            db.set_setting("upload_paused", "1")
            raise RuntimeError("Folder sync paused. Free space on the destination drive, then resume in Storage.")

    total = len(payload["media"])
    paired = bool(db.get_setting("sync_v2_id"))
    if not paired or total < 32:
        return _push_batch(db, bundles_dir, remote_media_dir, allowed_ids, payload, progress, 0, total)

    enrichments = db.get_unpushed_enrichments(
        allowed_chat_ids=allowed_ids, extra_shas=[m["sha256"] for m in payload["media"]])
    result = dict(bundle_id=None, messages_pushed=0, media_pushed=0,
                  enrichments_pushed=0, messages_deferred=0)
    for offset, batch, extras in _outgoing_batches(payload, enrichments):
        _check_folder_mode(db)
        validate_sync_folder(db, sync_folder)
        report = _push_batch(db, bundles_dir, remote_media_dir, allowed_ids, batch, progress, offset, total, extras)
        if report["bundle_id"]:
            result["bundle_id"] = report["bundle_id"]
        for field in ("messages_pushed", "media_pushed", "enrichments_pushed", "messages_deferred"):
            result[field] += report[field]
    return result


def _push_batch(db, bundles_dir, remote_media_dir, allowed_ids, payload, progress, offset, total_media,
                enrichments=None):
    machine_id = db.get_setting("machine_id", "pc")
    # A bundle is immutable. Keep messages with missing/corrupt media in the
    # local queue until their blobs are available, without blocking other chats.
    media_copied = 0
    ready_shas = set()
    exhausted_locks = set()
    parallel = bool(db.get_setting("sync_v2_id")) and len(payload["media"]) >= 32
    def copy_one(media):
        sha, rel = media["sha256"], media["rel_path"]
        try:
            src = _media_path(db.media_store.root, sha, rel)
            dst = _media_path(remote_media_dir, sha, rel)
            return sha, _copy_verified_blob(src, dst, sha, outgoing=True)
        except PermissionError:
            # A sequential copy already exhausted the Windows lock backoff.
            if not parallel:
                exhausted_locks.add(sha)
            return None, False
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, ValueError):
            return None, False

    def collect(results, total, *, retrying=False):
        nonlocal media_copied
        stage = "Retrying delayed originals" if retrying else "Checking and copying outgoing originals"
        def update(label, done, count):
            progress(label, offset + done, total_media)

        report = update if progress and not retrying else progress
        for sha, copied in _tracked(results, stage, report, total):
            if sha:
                ready_shas.add(sha)
                media_copied += int(copied)

    if parallel:
        with ThreadPoolExecutor(max_workers=6) as workers:
            def batches():
                for start in range(0, len(payload["media"]), 128):
                    pending = [workers.submit(copy_one, item) for item in payload["media"][start:start+128]]
                    for future in as_completed(pending):
                        yield future.result()
            collect(batches(), len(payload["media"]))
    else:
        collect(map(copy_one, payload["media"]), len(payload["media"]))
    # Other PCs can race even a small sequential batch. Revalidate deferred
    # paths and hashes once before leaving them queued for the next pass.
    if db.get_setting("sync_v2_id") and len(ready_shas) + len(exhausted_locks) < len(payload["media"]):
        time.sleep(.05)
        retry = [m for m in payload["media"]
                 if m["sha256"] not in ready_shas and m["sha256"] not in exhausted_locks]
        collect(map(copy_one, retry), len(retry), retrying=True)

    # The initial beta bundle must also carry selected chats without messages.
    if db.get_setting("sync_v2_id") and payload["messages"] and not db.get_applied_bundle_ids():
        known = {item["jid"] for item in payload["chats"]}
        for chat in db.list_chats(limit=None):
            if (chat["jid"] not in known and not chat["message_count"]
                    and (allowed_ids is None or chat["id"] in allowed_ids)):
                payload["chats"].append({k: chat[k] for k in ("jid","title","is_group","pinned")})

    deferred = 0
    missing = {msg["media_sha256"] for msg in payload["messages"] if msg["media_sha256"]} - ready_shas
    if missing:
        ready = [
            (mid, msg) for mid, msg in zip(payload["message_ids"], payload["messages"])
            if msg["media_sha256"] not in missing
        ]
        deferred = len(payload["messages"]) - len(ready)
        ready_jids = {msg["chat_jid"] for _, msg in ready}
        payload["message_ids"] = [mid for mid, _ in ready]
        payload["messages"] = [msg for _, msg in ready]
        payload["chats"] = [ch for ch in payload["chats"] if ch["jid"] in ready_jids]
        payload["media"] = [m for m in payload["media"] if m["sha256"] in ready_shas]

    if enrichments is None:
        enrichments = db.get_unpushed_enrichments(
            allowed_chat_ids=allowed_ids, extra_shas=ready_shas
        )
    if missing:
        enrichments = [e for e in enrichments if e["sha256"] not in missing]

    if not payload["messages"] and not enrichments:
        if deferred and db.get_setting("readable_id"):
            db.set_setting("readable_pending", "1")
        return {
            "bundle_id": None,
            "messages_pushed": 0,
            "media_pushed": 0,
            "enrichments_pushed": 0,
            "messages_deferred": deferred,
        }

    utc_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    prefix = re.sub(r"[^a-zA-Z0-9._-]", "", machine_id)[:64] or "pc"
    bundle_id = f"{prefix}-{utc_stamp}-{uuid.uuid4().hex}"
    bundle_doc = {
        "schema_version": 1,
        "bundle_id": bundle_id,
        "machine_id": machine_id,
        "sync_scope": "selected" if allowed_ids is not None else "all",
        "created_at": time.time(),
        "chats": payload["chats"],
        "media": payload["media"],
        "messages": payload["messages"],
        "media_enrichments": enrichments,
    }
    target = bundles_dir / f"{bundle_id}.json.gz"
    if progress and payload["messages"]:
        bundle_doc["messages"] = _OutgoingMessages(payload["messages"], progress)
    if db.get_setting("readable_id"):
        db.set_setting("readable_pending", "1")
    _atomic_write_bundle(target, bundle_doc)
    if progress:
        progress("Recording the completed message file", 0, 0)

    db.record_bundle(
        bundle_id=bundle_id,
        machine_id=machine_id,
        direction="pushed",
        pushed_message_ids=payload["message_ids"],
        pushed_messages=payload["messages"],
        pushed_enrichments=enrichments,
        chats_count=len(payload["chats"]),
        messages_count=len(payload["messages"]),
        media_count=len(payload["media"]),
    )
    return {
        "bundle_id": bundle_id,
        "messages_pushed": len(payload["messages"]),
        "media_pushed": media_copied,
        "enrichments_pushed": len(enrichments),
        "messages_deferred": deferred,
    }


def _check_strings(row: dict[str, Any], *fields: str) -> None:
    for field in fields:
        value = row.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"Invalid {field} in sync bundle")
            value.encode("utf-8")  # reject lone surrogates before SQLite writes


def _read_bundle(path: Path, bundle_id: str) -> dict[str, Any]:
    """Validate external data before any row can change the local vault."""
    if path.is_symlink():
        raise ValueError("Sync bundle must be a regular file")
    with gzip.open(path, "rt", encoding="utf-8") as f:
        doc = json.load(f)
    if not isinstance(doc, dict) or doc.get("schema_version", 1) != 1:
        raise ValueError("Unsupported sync bundle")
    if doc.get("bundle_id", bundle_id) != bundle_id:
        raise ValueError("Bundle ID does not match filename")
    _check_strings(doc, "machine_id")
    for key in ("chats", "media", "messages", "media_enrichments"):
        rows = doc.setdefault(key, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"Invalid {key} in sync bundle")
    for chat in doc["chats"]:
        _check_strings(chat, "jid", "title")
        if not (chat.get("jid") or "").strip():
            raise ValueError("Missing chat ID")
    shas = set()
    for media in doc["media"]:
        _check_strings(media, "sha256", "original_name", "rel_path", "mime_type")
        sha = media.get("sha256") or ""
        _check_media_reference(sha, media.get("rel_path") or "")
        shas.add(sha)
    for msg in doc["messages"]:
        _check_strings(
            msg, "chat_jid", "chat_title", "external_id", "sender_jid", "sender_name",
            "body", "message_type", "reply_to_external_id", "reply_preview",
            "media_sha256", "media_caption", "source",
        )
        if not (msg.get("chat_jid") or "").strip():
            raise ValueError("Missing message chat ID")
        code = msg.get("ios_group_event")
        if code is not None and (type(code) is not int or not -(2**63) <= code < 2**63):
            raise ValueError("Invalid iOS group event code")
        raw_type = msg.get("ios_message_type")
        if raw_type is not None and (type(raw_type) is not int or not -(2**63) <= raw_type < 2**63):
            raise ValueError("Invalid iOS message type")
        if msg.get("media_sha256") and msg["media_sha256"] not in shas:
            raise ValueError("Missing attachment metadata")
        if msg.get("reactions"):
            reactions = msg["reactions"]
            if not isinstance(reactions, list) or any(not isinstance(r, (dict, str)) for r in reactions):
                raise ValueError("Invalid message reactions")
            json.dumps(reactions, ensure_ascii=False, allow_nan=False).encode("utf-8")
        datetime.fromtimestamp(float(msg.get("timestamp")), tz=timezone.utc)
    for enr in doc["media_enrichments"]:
        _check_strings(enr, "sha256", "kind", "status", "summary", "transcript",
                       "extracted_text", "provider", "model", "updated_at")
        if not SHA256_RE.fullmatch(enr.get("sha256") or ""):
            raise ValueError("Invalid enrichment ID")
    return doc


def _pull_media(db: VaultDB, remote_dir: Path, media: dict[str, Any]) -> bool:
    """Verify or repair the path already registered here, even if the sender used a different extension."""
    sha = media["sha256"]
    remote = _media_path(remote_dir, sha, media["rel_path"])
    existing = db.get_media(sha)
    rel = existing["rel_path"] if existing else media["rel_path"]
    local = _media_path(db.media_store.root, sha, rel)
    copied = _copy_verified_blob(remote, local, sha)
    if existing:
        return copied
    ext = local.suffix[1:]
    name = Path((media.get("original_name") or "").replace("\\", "/")).name or local.name
    return db.register_media(StoredMedia(
        sha256=sha,
        ext=ext,
        mime_type=media.get("mime_type") or guess_mime(name, ext),
        size_bytes=local.stat().st_size,
        original_name=name,
        rel_path=rel,
        existed=not copied,
    ))


def _enrichment_order(item: dict[str, Any]) -> tuple[str, ...]:
    # Vault timestamps are UTC ISO-8601. Stable ties keep both PCs converged
    # when edits land in the same second or bundles arrive out of order.
    fields = ("updated_at", "kind", "summary", "transcript", "extracted_text", "provider", "model")
    return tuple(item.get(key) or "" for key in fields)


def pull_from_shared_folder(db: VaultDB, sync_folder: Path, *, progress: Progress | None = None) -> dict[str, Any]:
    """Merge readable data now and retry incomplete bundles on the next sync."""
    bundles_dir, remote_media_dir = ensure_sync_layout(validate_sync_folder(db, sync_folder))
    applied = db.get_applied_bundle_ids()
    bundle_files = sorted(
        p for p in bundles_dir.iterdir()
        if p.is_file() and BUNDLE_FILENAME_RE.fullmatch(p.name)
    )

    bundles_pulled = bundles_pending = 0
    messages_pulled = media_pulled = enrichments_pulled = 0
    selected = db.get_setting("sync_filter_mode").strip().lower() != "all"

    pending = [p for p in bundle_files if p.name[:-len(".json.gz")] not in applied]
    if pending and db.get_setting("readable_id"):
        db.set_setting("readable_pending", "1")
    for number, bpath in enumerate(pending, 1):
        batch = f" ({number} of {len(pending)})"
        if progress:
            progress("Reading incoming bundle" + batch, 0, 0)
        bundle_id = bpath.name[:-len(".json.gz")]
        try:
            doc = _read_bundle(bpath, bundle_id)
        except (OSError, ValueError, TypeError, OverflowError, EOFError, RecursionError, zlib.error):
            bundles_pending += 1
            continue

        remote_machine = doc.get("machine_id") or "remote"
        chats = doc["chats"]
        media_list = doc["media"]
        messages = doc["messages"]

        # Cloud providers can deliver the bundle before its attachments. Never
        # drop a reference: the SHA is also part of the deduplication fingerprint.
        missing = set()
        for media in _tracked(media_list, "Checking incoming originals" + batch, progress):
            try:
                if _pull_media(db, remote_media_dir, media):
                    media_pulled += 1
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError, ValueError):
                missing.add(media["sha256"])

        # Chat selection belongs to this PC. Even a remote title upgrade of
        # a generic local name could accidentally match a work keyword.
        local_titles = {}
        local_ids = {}
        inserted_here = 0
        now = time.time()
        with db.bulk_write():
            for ch in chats:
                jid = normalize_jid(ch["jid"])
                existing = db.get_chat_by_jid(jid) if selected else None
                if existing:
                    local_titles[jid] = existing["title"]
                    local_ids[jid] = existing["id"]
                    continue
                local_ids[jid] = db.upsert_chat(
                    jid,
                    title=ch.get("title") or "",
                    is_group=bool(ch.get("is_group")),
                    pinned=bool(ch.get("pinned")),
                )
                local_titles[jid] = ch.get("title") or ""

            for msg in _tracked(messages, "Merging incoming messages" + batch, progress):
                msha = msg.get("media_sha256") or None
                if msha in missing:
                    continue
                jid = normalize_jid(msg["chat_jid"])
                if jid not in local_titles:
                    existing = db.get_chat_by_jid(jid) if selected else None
                    local_titles[jid] = existing["title"] if existing else msg.get("chat_title") or ""
                title = local_titles[jid]
                res = db.insert_message(
                    chat_jid=msg["chat_jid"],
                    chat_title=title,
                    is_group=msg.get("is_group"),
                    external_id=msg.get("external_id"),
                    sender_jid=msg.get("sender_jid") or "",
                    sender_name=msg.get("sender_name") or "",
                    from_me=bool(msg.get("from_me")),
                    timestamp=float(msg.get("timestamp") or 0.0),
                    body=msg.get("body") or "",
                    message_type=msg.get("message_type") or "text",
                    ios_group_event=msg.get("ios_group_event"),
                    ios_message_type=msg.get("ios_message_type"),
                    reply_to_external_id=msg.get("reply_to_external_id"),
                    reply_preview=msg.get("reply_preview") or "",
                    media_sha256=msha,
                    media_caption=msg.get("media_caption") or "",
                    reactions=msg.get("reactions") or [],
                    source=msg.get("source") or "cloud_sync",
                    sync_pushed_at=now,
                    _prepared_chat_id=local_ids.get(jid),
                    _incoming_bundle=bundle_id,
                    refresh_chat_stats=False,
                )
                if res.inserted:
                    inserted_here += 1

        messages_pulled += inserted_here
        if missing:
            bundles_pending += 1
            continue

        for enr in doc["media_enrichments"]:
            esha = enr["sha256"]
            if (enr.get("status") or "completed").lower() != "completed":
                continue
            existing = db.get_media_enrichment(esha)
            if (existing and existing["status"] == "completed"
                    and _enrichment_order(existing) >= _enrichment_order(enr)):
                continue
            db.upsert_media_enrichment(
                esha,
                kind=str(enr.get("kind") or ""),
                status="completed",
                summary=str(enr.get("summary") or ""),
                transcript=str(enr.get("transcript") or ""),
                extracted_text=str(enr.get("extracted_text") or ""),
                provider=str(enr.get("provider") or "cloud_sync"),
                model=str(enr.get("model") or ""),
                updated_at=str(enr.get("updated_at") or "") or None,
                error="",
                sync_pushed_at=now,
            )
            enrichments_pulled += 1

        db.record_bundle(
            bundle_id=bundle_id,
            machine_id=remote_machine,
            direction="pulled",
            chats_count=len(chats),
            messages_count=len(messages),
            media_count=len(media_list),
        )
        applied.add(bundle_id)
        bundles_pulled += 1

    if bundles_pulled or messages_pulled:
        db.refresh_all_chat_stats()

    return {
        "bundles_pulled": bundles_pulled,
        "bundles_pending": bundles_pending,
        "messages_pulled": messages_pulled,
        "media_pulled": media_pulled,
        "enrichments_pulled": enrichments_pulled,
    }


def refresh_shared_archive(
    db: VaultDB, sync_folder: Path, *, enabled: bool, full_rebuild: bool = False,
) -> Optional[AIArchiveReport]:
    """Apply the current scope, retaining a retry if a saved change cannot be mirrored."""
    from .ai_archive import build_ai_archive

    if db.get_setting("sync_v2_id"):
        # Two independent PCs must never prune each other's generated views.
        return None
    token = db.pending_archive_cleanup(sync_folder)
    if not enabled and not token:
        return None
    try:
        root = validate_sync_folder(db, sync_folder)
        if not root.is_dir():
            raise FileNotFoundError("The shared drive is unavailable.")
        target = root / "ai-archive"
        # Pausing automatic updates must not leave old personal CSVs exposed.
        # Clear an existing mirror without publishing new rows or creating one.
        report = None
        refresh = enabled
        if not enabled:
            try:
                if not stat.S_ISDIR(target.stat().st_mode):
                    raise NotADirectoryError("The shared archive is not a directory.")
                refresh = True
            except FileNotFoundError:
                # Distinguish an absent mirror from a drive that just disappeared.
                root.stat()
        if refresh:
            report = build_ai_archive(
                db, target, full_rebuild=full_rebuild,
                allowed_chat_ids=db.get_effective_sync_chat_ids() if enabled else set(),
            )
        if token:
            db.finish_archive_cleanup(sync_folder, token)
        return report
    except Exception:
        if not token:
            raise
        # The selection was committed before this attempt. Report it as saved
        # with pending cleanup, even if the drive vanished or a CSV is locked.
        return None


def readable_archive_path(db: VaultDB, root: Path) -> Path:
    """Resolve this PC's generated view inside a validated 2.0 folder."""
    readable = db.get_setting("readable_id")
    if not readable:
        raise ValueError("Vault will prepare readable chats on the next sync.")
    if not re.fullmatch("[a-f0-9]{32}", readable):
        raise ValueError("Invalid readable archive location.")
    pages = root / "Chats" / ("PC-" + readable[:12])
    if pages.resolve() != pages:
        raise ValueError("The Chats folder must not redirect elsewhere.")
    return pages


def readable_indexes_present(pages: Path) -> bool:
    for name in ("index.json", "INDEX.md", "chats_index.csv", "months_index.csv"):
        path = pages / name
        if path.resolve() != path:
            raise ValueError("A readable chat index redirects outside its folder.")
        if not path.is_file():
            return False
    return True


def sync_with_shared_folder(
    db: VaultDB,
    sync_folder: Path,
    *,
    refresh_ai_archive: bool = True,
    verify_pages: bool = False,
    progress: Progress | None = None,
) -> CloudSyncReport:
    """Perform a full conflict-free Pull + Push cycle with a shared folder."""
    _check_folder_mode(db)
    started = time.time()
    sync_root = validate_sync_folder(db, sync_folder)

    paired = bool(db.get_setting("sync_v2_id"))
    if paired:
        if db.get_sync_filter()["needs_review"]:
            raise ValueError("Review your privacy settings before syncing.")
        # Prior previews can have no unsent messages and no readable files.
        # Assign an archive once without resetting bundle delivery receipts.
        reader.bind_writer(db)
    pulled = pull_from_shared_folder(db, sync_root, progress=progress)
    pushed = push_to_shared_folder(db, sync_root, progress=progress)
    if progress:
        progress("Checking the sync result", 0, 0)

    ai_written = 0
    mirror_enabled = not db.get_setting("sync_v2_id") and refresh_ai_archive and db.get_setting("ai_archive_enabled", "1") != "0"
    # The mirror is shared by all PCs. Rebuilding it from an incomplete pull
    # can prune another PC's rows before their attachment files have arrived.
    if not pulled["bundles_pending"] and not db.get_setting("sync_v2_id"):
        ai_rep = refresh_shared_archive(db, sync_root, enabled=mirror_enabled)
        if ai_rep:
            ai_written = ai_rep.files_written

    if paired:
        # This view is generated from local messages, never from a peer's pages.
        # Delayed attachments should not prevent reading already available text.
        from .ai_archive import build_ai_archive
        pages = readable_archive_path(db, sync_root)
        time_zone = reader.preferences(db)["time_zone"]
        today = datetime.fromtimestamp(time.time(), reader.zone(time_zone)).date()
        info = None
        if not verify_pages and db.get_setting("readable_pending") != "1" and readable_indexes_present(pages):
            info = reader.summary(db, pages, today, time_zone)
        if not info:
            db.set_setting("readable_pending", "1")
            validate_sync_folder(db, sync_root)

            def writing(stage):
                if progress:
                    progress(stage, 0, 0)

            writing("Saving AI-readable chats")
            archive = build_ai_archive(db, pages, allowed_chat_ids=db.get_effective_sync_chat_ids(),
                                       progress=writing, recent_day=today, automatic=not verify_pages,
                                       file_progress=(lambda n, total: progress("Saving AI archive files", n, total))
                                       if progress else None)
            writing("Verifying the AI archive and saving sync status")
            validate_sync_folder(db, sync_root)
            if not readable_indexes_present(pages):
                raise OSError("Readable chat indexes are incomplete. Vault will retry.")
            ai_written = archive.files_written
            info = archive.reader_info
            db.set_settings({"readable_pending": "0", "archive_receipts.reader": json.dumps(info)})

    now = time.time()

    report = CloudSyncReport(
        sync_folder=str(sync_root),
        machine_id=db.get_setting("machine_id", "pc"),
        bundles_pulled=pulled["bundles_pulled"],
        bundles_pending=pulled["bundles_pending"],
        messages_deferred=pushed["messages_deferred"],
        messages_pulled=pulled["messages_pulled"],
        media_pulled=pulled["media_pulled"],
        bundle_pushed=pushed["bundle_id"],
        messages_pushed=pushed["messages_pushed"],
        media_pushed=pushed["media_pushed"],
        enrichments_pulled=pulled.get("enrichments_pulled", 0),
        enrichments_pushed=pushed.get("enrichments_pushed", 0),
        ai_archive_files_written=ai_written,
        ai_cleanup_pending=bool(db.pending_archive_cleanup(sync_root)),
        synced_at=now,
    )

    detail = (
        f"Pulled {report.bundles_pulled} bundle(s) ({report.messages_pulled} new msgs, "
        f"{report.media_pulled} media); pushed {report.messages_pushed} msg(s) & "
        f"{report.media_pushed} media."
    )
    partial = bool(report.bundles_pending or report.messages_deferred or report.ai_cleanup_pending)
    if report.bundles_pending or report.messages_deferred:
        detail += (
            f" {report.bundles_pending} incoming bundle(s) incomplete or unreadable, "
            f"{report.messages_deferred} outgoing message(s) awaiting valid media. Retry sync."
        )
    if mirror_enabled and report.bundles_pending:
        detail += " Shared AI archive refresh deferred until all incoming bundles are readable."
    if report.ai_cleanup_pending:
        detail += " Shared archive cleanup pending. Previously included chats may still be readable. Retry sync."
    if paired:
        validate_sync_folder(db, sync_root)
        reader.publish(db, sync_root, pages, info, report, partial)
    db.record_sync_run(
        source="cloud_sync",
        status="partial" if partial else "completed",
        started_at=started,
        finished_at=now,
        messages_added=report.messages_pulled,
        media_added=report.media_pulled,
        detail=detail,
    )
    settings = {"last_cloud_sync_ts": str(now)}
    if db.get_setting("sync_v2_id"):
        settings["folder_last_report"] = json.dumps(dict(report.to_dict(), elapsed=max(0, int(now - started))))
        if (report.messages_pushed or report.messages_pulled or report.media_pushed
                or report.media_pulled or report.ai_archive_files_written):
            settings["folder_last_transfer"] = settings["folder_last_report"]
        if not partial:
            settings["folder_last_success"] = str(now)
    db.set_settings(settings)
    return report


def get_cloud_sync_status(db: VaultDB) -> dict[str, Any]:
    """Return current Multi-PC Cloud Folder Sync status and pending counts."""
    folder_str = db.get_setting("sync_folder", "").strip()
    machine_id = db.get_setting("machine_id", "pc")
    last_ts_str = db.get_setting("last_cloud_sync_ts", "")
    last_ts = float(last_ts_str) if last_ts_str else None
    stats = db.get_stats()
    sync_filter = db.get_sync_filter()
    allowed_ids = db.get_effective_sync_chat_ids()
    unpushed_eligible = db.count_unpushed_messages(allowed_chat_ids=allowed_ids)

    configured = bool(folder_str)
    reachable = False
    remote_bundles = 0
    pending_remote_bundles = 0

    if configured:
        try:
            root = validate_sync_folder(db, Path(folder_str))
            bundles_dir = root / "bundles"
            reachable = root.is_dir()
            if bundles_dir.is_dir():
                applied = db.get_applied_bundle_ids()
                for p in bundles_dir.iterdir():
                    if p.is_file() and BUNDLE_FILENAME_RE.fullmatch(p.name):
                        remote_bundles += 1
                        bid = p.name[:-len(".json.gz")]
                        if bid not in applied:
                            pending_remote_bundles += 1
        except (OSError, ValueError, RuntimeError):
            # A disconnected drive or invalid legacy setting should not
            # prevent the local vault from opening.
            reachable = False
            remote_bundles = pending_remote_bundles = 0

    return {
        "conflicts": db.sync_conflict_count(),
        "direct": bool(db.get_setting("direct_id")),
        "upload_paused": db.get_setting("upload_paused") == "1",
        "configured": configured,
        "readable": bool(db.get_setting("readable_id")),
        "readable_pending": bool(db.get_setting("sync_v2_id")) and (
            not db.get_setting("readable_id") or db.get_setting("readable_pending") == "1"),
        "ai_cleanup_pending": configured and bool(db.pending_archive_cleanup(Path(folder_str))),
        "sync_folder": folder_str,
        "reachable": reachable,
        "machine_id": machine_id,
        "last_sync_ts": last_ts,
        "last_success_ts": float(db.get_setting("folder_last_success") or 0) or None,
        "last_report": json.loads(db.get_setting("folder_last_report") or "null"),
        "last_transfer": json.loads(db.get_setting("folder_last_transfer") or "null"),
        "reader": reader.preferences(db),
        "local_folder": str(db.db_path.parent),
        "local_messages": stats["messages_count"],
        "local_chats": stats["chats_count"],
        "local_originals": stats["media_count"],
        "unpushed_messages": unpushed_eligible,
        "applied_bundles": stats["applied_bundles"],
        "remote_bundles": remote_bundles,
        "pending_remote_bundles": pending_remote_bundles,
        "sync_filter": sync_filter,
    }


push_delta = push_to_shared_folder
