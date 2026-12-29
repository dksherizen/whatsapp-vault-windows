"""Content-addressed SHA-256 media store with automatic deduplication."""

from __future__ import annotations

import hashlib
import io
import tempfile
import threading
import mimetypes
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator, Optional

# Ensure common WhatsApp media extensions are registered on all platforms
mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("video/mp4", ".mp4")

SAFE_EXT_RE = re.compile(r"^[a-z0-9]{1,10}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/heic": "heic",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "audio/ogg": "opus",
    "audio/opus": "opus",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "text/vcard": "vcf",
}


@dataclass(frozen=True)
class StoredMedia:
    sha256: str
    ext: str
    mime_type: str
    size_bytes: int
    original_name: str
    rel_path: str
    existed: bool


def sanitize_ext(filename: Optional[str] = None, mime_type: Optional[str] = None) -> str:
    """Return a clean lowercase extension without a leading dot."""
    if filename:
        suffix = Path(filename).suffix.lower().lstrip(".")
        if suffix == "jpeg":
            suffix = "jpg"
        if SAFE_EXT_RE.match(suffix):
            return suffix
    if mime_type:
        base_mime = mime_type.split(";", 1)[0].strip().lower()
        if base_mime in MIME_TO_EXT:
            return MIME_TO_EXT[base_mime]
        guessed = mimetypes.guess_extension(base_mime)
        if guessed:
            ext = guessed.lstrip(".").lower()
            if SAFE_EXT_RE.match(ext):
                return ext
    return "bin"


def guess_mime(filename: Optional[str] = None, ext: Optional[str] = None) -> str:
    """Best-effort MIME type detection."""
    probe = filename or (f"file.{ext}" if ext else "")
    if probe:
        ext_low = Path(probe).suffix.lower().lstrip(".")
        if ext_low == "opus":
            return "audio/ogg"
        if ext_low == "webp":
            return "image/webp"
        if ext_low == "m4a":
            return "audio/mp4"
        mime, _ = mimetypes.guess_type(probe)
        if mime:
            return mime
    return "application/octet-stream"


def valid_media_path(sha: str | None, rel: str | None) -> bool:
    """Use only canonical content-addressed paths in exports and archive links."""
    if not isinstance(sha, str) or not isinstance(rel, str):
        return False
    ext = rel.rpartition(".")[2]
    return bool(
        SHA256_RE.fullmatch(sha)
        and SAFE_EXT_RE.fullmatch(ext)
        and rel == f"{sha[:2]}/{sha}.{ext}"
    )


def base_media_type(value: Optional[str]) -> str:
    """Keep only a MIME type and subtype. Parameters may identify a different chat's file."""
    mime = (value or "").partition(";")[0].strip().lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9.+_-]{0,126}/[a-z0-9][a-z0-9.+_-]{0,126}", mime):
        return mime
    return "application/octet-stream"


def classify_media_kind(mime_type: str, filename: str = "") -> str:
    """Classify a MIME type / filename into a WhatsApp message_type."""
    m = (mime_type or "").lower()
    low_name = (filename or "").lower()
    if low_name.endswith(".webp") and "sticker" in low_name:
        return "sticker"
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/") or low_name.endswith((".opus", ".ptt", ".m4a", ".mp3", ".ogg")):
        if low_name.endswith((".opus", ".ptt")) or "ptt" in low_name or m in ("audio/ogg", "audio/opus"):
            return "voice"
        return "audio"
    return "document"


def require_media_digest(actual: str, expected: str) -> None:
    if actual != expected:
        raise ValueError("Local media failed SHA-256 verification. Reimport the original attachment.")


class MediaReceiptError(ValueError):
    """The source stream could not be verified against its backup record."""


def valid_media_receipt(receipt: object) -> bool:
    return (
        isinstance(receipt, tuple) and len(receipt) == 2
        and type(receipt[0]) is int and receipt[0] > 0
        and isinstance(receipt[1], bytes) and len(receipt[1]) in (0, 20, 32)
    )


@contextmanager
def open_media_stream(
    path: Path, expected_sha256: Optional[str], *, prefix: Optional[int] = None,
) -> Iterator[BinaryIO]:
    """Verify the entire file before exposing a seekable snapshot or its prefix."""
    if expected_sha256 is None:  # Standalone, non-vault decoder calls
        with path.open("rb") as stream:
            yield stream
        return

    digest = hashlib.sha256()
    # zipfile needs seekable(), missing from SpooledTemporaryFile on Python 3.10.
    memory_limit = 8 * 1024 * 1024
    in_memory = prefix is not None or path.stat().st_size <= memory_limit
    with (io.BytesIO() if in_memory else tempfile.TemporaryFile()) as snapshot:
        with path.open("rb") as stream:
            while chunk := stream.read(256 * 1024):
                digest.update(chunk)
                if prefix is not None:
                    chunk = chunk[:max(0, prefix - snapshot.tell())]
                if in_memory and snapshot.tell() + len(chunk) > memory_limit:
                    raise ValueError("Attachment size changed during verification. Retry the operation.")
                snapshot.write(chunk)
        require_media_digest(digest.hexdigest(), expected_sha256)
        snapshot.seek(0)
        yield snapshot


class MediaStore:
    """Stores media blobs at media/<sha256[:2]>/<sha256>.<ext>."""

    # Serialize verify-and-publish for a digest across store instances. On
    # Windows an open reader can block another thread replacing the same file.
    # Keep independent hash buckets concurrent and never lock the input stream.
    _publish_locks = tuple(threading.Lock() for _ in range(256))

    def __init__(self, root: Path) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self.external = None

    @property
    def root(self) -> Path:
        if self.external and self.external.binding:
            return self.external.root() / "media"
        return self._root

    def _target_path(self, digest: str, ext: str) -> tuple[Path, str]:
        sub = digest[:2]
        rel = f"{sub}/{digest}.{ext}"
        full = (self.root / sub / f"{digest}.{ext}").resolve()
        if not full.is_relative_to(self.root):
            raise ValueError("Unsafe media target path")
        return full, rel

    def store_bytes(
        self,
        data: bytes,
        original_name: str = "",
        mime_type: Optional[str] = None,
    ) -> StoredMedia:
        """Hash and store bytes once; return metadata including dedupe status."""
        return self.store_stream(io.BytesIO(data), original_name, mime_type)

    def store_file(
        self,
        src: Path,
        original_name: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> StoredMedia:
        """Hash and copy the same bytes, even if the source changes mid-import."""
        src_path = Path(src)
        with src_path.open("rb") as stream:
            return self.store_stream(stream, original_name or src_path.name, mime_type)

    def store_stream(
        self,
        stream: BinaryIO,
        original_name: str = "",
        mime_type: Optional[str] = None,
        *,
        expected: tuple[int, bytes] | None = None,
    ) -> StoredMedia:
        """Publish a verified blob atomically, without buffering it in memory."""
        if expected is not None and not valid_media_receipt(expected):
            raise MediaReceiptError("Invalid attachment verification record.")
        # Reuse the content-addressing digest unless Apple supplied a legacy
        # SHA-1 checksum. Verify the exact bytes going into the temporary file.
        legacy = hashlib.sha1(usedforsecurity=False) if expected and len(expected[1]) == 20 else None
        ext = sanitize_ext(original_name, mime_type)
        h = hashlib.sha256()
        size = 0
        tmp_file = tempfile.NamedTemporaryFile(dir=self.root, suffix=".tmp", delete=False)
        tmp_path = Path(tmp_file.name)
        try:
            with tmp_file:
                while True:
                    try:
                        chunk = stream.read(256 * 1024)
                    except OSError:
                        if expected:
                            raise MediaReceiptError("Cannot read the complete attachment.") from None
                        raise
                    if not chunk:
                        break
                    size += len(chunk)
                    if expected and size > expected[0]:
                        raise MediaReceiptError("Attachment exceeds the expected size.")
                    h.update(chunk)
                    if legacy:
                        legacy.update(chunk)
                    tmp_file.write(chunk)
            if expected:
                length, checksum = expected
                if size != length or (checksum and (legacy or h).digest() != checksum):
                    raise MediaReceiptError("Attachment does not match the backup record.")
            digest = h.hexdigest()
            with self._publish_locks[int(digest[:2], 16)]:
                target, rel = self._target_path(digest, ext)
                existed = self.verify_file(rel, digest)
                if not existed:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path.replace(target)
        finally:
            tmp_path.unlink(missing_ok=True)
        return StoredMedia(
            sha256=digest,
            ext=ext,
            mime_type=mime_type or guess_mime(original_name, ext),
            size_bytes=size,
            original_name=Path(original_name).name if original_name else f"{digest[:12]}.{ext}",
            rel_path=rel,
            existed=existed,
        )

    def resolve_rel_path(self, rel_path: str) -> Optional[Path]:
        """Safely resolve a stored relative media path; reject path traversal."""
        if not rel_path or "\\" in rel_path or rel_path.startswith("/"):
            return None
        try:
            root = self.root
            candidate = (root / rel_path).resolve()
        except (OSError, RuntimeError):
            return None
        if not candidate.is_relative_to(root):
            return None
        return candidate if candidate.is_file() else None

    def verify_file(self, rel_path: str, expected_sha256: str) -> bool:
        """Verify an on-disk media file exists and matches its expected SHA-256."""
        if not SHA256_RE.match(expected_sha256 or ""):
            return False
        path = self.resolve_rel_path(rel_path)
        if not path:
            return False
        h = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(1024 * 256):
                h.update(chunk)
        return h.hexdigest() == expected_sha256

    def total_bytes(self) -> int:
        total = 0
        if not self.root.exists():
            return 0
        for p in self.root.rglob("*"):
            if p.is_file() and not p.name.endswith(".tmp"):
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total
