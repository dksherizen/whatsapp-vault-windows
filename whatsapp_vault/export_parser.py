"""Official WhatsApp Export Chat (.txt and .zip) parser and importer."""

from __future__ import annotations

import hashlib
import io
import re
import time
import unicodedata
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, TextIO

from .attachment_names import CLEAN_MARKS_RE, attachment_id
from .attachment_names import basename as _basename
from .attachment_names import media_key as _media_key
from .db import VaultDB, normalize_jid
from .ios_importer import ImportReport
from .media import StoredMedia, classify_media_kind, guess_mime

_STAMP = (
    r"(?P<a>\d{1,4})(?P<sep>[./-])(?P<b>\d{1,2})(?P=sep)(?P<c>\d{1,4})[,،]?\s+"
    r"(?P<hour>\d{1,2})[:.](?P<minute>\d{2})(?:[:.](?P<second>\d{2}))?"
    r"(?:\s*(?P<period>[ap]\.?\s*m\.?|[صم]))?"
)
_CONTENT = r"(?:(?P<sender>[^:]+?):(?:\s+|$))?(?P<body>.*)$"
IOS_LINE_RE = re.compile(r"^\[" + _STAMP + r"\]\s+" + _CONTENT, re.IGNORECASE)
ANDROID_LINE_RE = re.compile(r"^" + _STAMP + r"\s+[-–]\s+" + _CONTENT, re.IGNORECASE)
ATTACHED_IOS_RE = re.compile(r"<(?:attached|adjunto|anexado):\s*([^>]+)>", re.IGNORECASE)
ATTACHED_ANDROID_RE = re.compile(
    r"^([^\r\n]+?\.[a-z0-9]{2,10})\s*\((?:file attached|archivo adjunto|arquivo anexado)\)$",
    re.IGNORECASE,
)
MAX_ATTACHMENT_BYTES = 250 * 1024 * 1024


def _timestamp(m: re.Match[str], day_first: dict[str, bool]) -> float:
    """Infer one order per date separator. Keep the original defaults if ambiguous."""
    a, b, c = int(m["a"]), int(m["b"]), int(m["c"])
    sep = m["sep"]
    if len(m["a"]) == 4:
        year, month, day = a, b, c
    else:
        if len(m["c"]) not in (2, 4):
            raise ValueError("Invalid year")
        year = c if len(m["c"]) == 4 else c + (2000 if c <= 68 else 1900)
        if a > 12 or b > 12:
            day_first.setdefault(sep, a > 12)
        day, month = (a, b) if day_first.get(sep, sep == ".") else (b, a)

    hour = int(m["hour"])
    if period := m["period"]:
        if not 1 <= hour <= 12:
            raise ValueError("Invalid 12-hour time")
        hour = hour % 12 + (12 if period[0].lower() in ("p", "م") else 0)
    # Exported timestamps have no zone. Keep the existing, machine-independent UTC convention.
    return datetime(
        year, month, day, hour, int(m["minute"]), int(m["second"] or 0), tzinfo=timezone.utc
    ).timestamp()


def _lines(stream: TextIO) -> Iterator[tuple[str, re.Match[str] | None]]:
    for raw in stream:
        line = CLEAN_MARKS_RE.sub("", raw.rstrip("\r\n")).replace("\u202f", " ")
        yield line, IOS_LINE_RE.match(line) or ANDROID_LINE_RE.match(line)


def _scan(stream: TextIO) -> tuple[dict[str, bool], bool] | None:
    """Validate timestamps and infer date order and group status before writing anything."""
    day_first: dict[str, bool] = {}
    senders: set[str] = set()
    found = False
    for number, (_, m) in enumerate(_lines(stream), start=1):
        if not m:
            continue
        found = True
        try:
            _timestamp(m, day_first)
        except ValueError as exc:
            raise ValueError(f"Invalid WhatsApp date or time on line {number}.") from exc
        if m["sender"] and len(senders) < 3:
            senders.add(m["sender"].strip().casefold())
    if not found:
        return None
    stream.seek(0)
    return day_first, len(senders) > 2


def _messages(stream: TextIO, day_first: dict[str, bool], self_names: set[str] | None) -> Iterator[dict]:
    self_set = {n.strip().casefold() for n in (self_names or {"you", "me"}) if n.strip()}
    current = None
    parts: list[str] = []
    for line, m in _lines(stream):
        if not m:
            if current is not None:
                parts.append(line.rstrip())
            continue

        if current is not None:
            current["body"] = "\n".join(parts)
            yield current

        sender = (m["sender"] or "").strip()
        body = m["body"].strip()
        attached_file = None
        if match := ATTACHED_IOS_RE.search(body):
            attached_file = match[1].strip()
            body = ATTACHED_IOS_RE.sub("", body, count=1).strip()
        elif match := ATTACHED_ANDROID_RE.match(body):
            attached_file = match[1].strip()
            body = ""
        parts = [body] if body else []
        current = {
            "timestamp": _timestamp(m, day_first),
            "sender_name": sender or "System",
            "from_me": sender.casefold() in self_set,
            "message_type": "text" if sender else "system",
            "attached_file": attached_file,
        }
    if current is not None:
        current["body"] = "\n".join(parts)
        yield current


def parse_whatsapp_txt(text: str, self_names: set[str] | None = None) -> list[dict]:
    """Parse raw WhatsApp export text into structured message dicts."""
    with io.StringIO(text, newline=None) as stream:
        scan = _scan(stream)
        return list(_messages(stream, scan[0], self_names)) if scan else []


def _infer_chat_title(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"^WhatsApp Chat\b\s*(?:with\b|-)?\s*", "", stem, flags=re.IGNORECASE).strip()
    stem = re.sub(r"^_chat$", "Exported Chat", stem, flags=re.IGNORECASE).strip()
    return stem or "Exported Chat"


def _export_jid(db: VaultDB, title: str) -> str:
    """Keep legacy matches, but never reduce e.g. 'Ops 2025' and 'Family 2025' to 2025."""
    legacy = normalize_jid(title)
    canonical = unicodedata.normalize("NFC", title.strip()).casefold()
    if re.fullmatch(r"\+?[\d() .-]+", canonical) and any(c.isdigit() for c in canonical):
        return legacy
    previous = db.get_chat_by_jid(legacy)
    if previous:
        if unicodedata.normalize("NFC", previous["title"].strip()).casefold() == canonical:
            return legacy
    elif legacy.endswith("@local.export") and canonical == legacy.split("@")[0].replace("-", " "):
        # Keep reversible ASCII slugs. A literal hyphen, for example, would otherwise
        # collide with a space when importing the other spelling on another PC.
        return legacy
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{digest}@local.export"


def _transcript(file: BinaryIO) -> io.TextIOWrapper:
    prefix = file.read(2)
    file.seek(0)
    encoding = "utf-16" if prefix in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    return io.TextIOWrapper(file, encoding=encoding)


def _import_transcript(
    db: VaultDB,
    stream: TextIO,
    chat_title: str,
    self_names: set[str] | None,
    source: str,
    record_run: bool,
    store_attachment: Callable[[str], StoredMedia | None],
) -> ImportReport:
    started = time.time()
    scan = _scan(stream)
    if scan is None:
        raise ValueError("No WhatsApp messages found. Choose a WhatsApp Export Chat transcript.")
    day_first, is_group = scan
    chat_jid = _export_jid(db, chat_title)
    if existing := db.get_chat_by_jid(chat_jid):
        is_group = is_group or bool(existing["is_group"])
    report = ImportReport(source=source, chats_processed=1)
    attachments: dict[str, StoredMedia | None] = {}
    with db.bulk_write():
        for item in _messages(stream, day_first, self_names):
            media_sha = external_id = None
            msg_type = item["message_type"]
            if attached := item["attached_file"]:
                key = _media_key(attached)
                if chat_jid.endswith("@local.export"):
                    # TXT and ZIP exports should identify the same message even when
                    # the media is missing in one. Real JIDs use cross-source matching.
                    external_id = attachment_id(key, item)
                if key not in attachments:
                    attachments[key] = store_attachment(key)
                stored = attachments[key]
                if stored:
                    media_sha = stored.sha256
                    if db.register_media(stored) and not stored.existed:
                        report.media_added += 1
                        report.kept_bytes += stored.size_bytes
                    else:
                        report.media_deduped += 1
                    msg_type = classify_media_kind(stored.mime_type, stored.original_name)
                else:
                    report.discarded_files += 1
                    msg_type = classify_media_kind(guess_mime(attached), attached)

            res = db.insert_message(
                chat_jid=chat_jid,
                chat_title=chat_title,
                is_group=is_group,
                external_id=external_id,
                sender_name=item["sender_name"],
                from_me=item["from_me"],
                timestamp=item["timestamp"],
                body=item["body"],
                message_type=msg_type,
                media_sha256=media_sha,
                source=source,
                refresh_chat_stats=False,
            )
            if res.inserted:
                report.messages_added += 1
            else:
                report.messages_skipped += 1

    db.refresh_all_chat_stats()
    report.detail = (
        f"Imported {report.messages_added} messages ({report.messages_skipped} duplicates skipped) "
        f"and {report.media_added} media files from '{chat_title}'."
    )
    if report.discarded_files:
        report.detail += (
            f" Could not import {report.discarded_files} attachment(s)."
            " Check for missing files, duplicate names, corruption or files over 250 MB."
        )
    if record_run:
        db.record_sync_run(
            source=source,
            status="completed",
            started_at=started,
            finished_at=time.time(),
            messages_added=report.messages_added,
            messages_skipped=report.messages_skipped,
            media_added=report.media_added,
            media_deduped=report.media_deduped,
            kept_bytes=report.kept_bytes,
            discarded_files=report.discarded_files,
            detail=report.detail,
        )
    return report


def _media_loader(db: VaultDB, files: dict[str, bytes] | None) -> Callable[[str], StoredMedia | None]:
    lookup = {_media_key(k): (_basename(k), data) for k, data in (files or {}).items()}

    def store(key: str) -> StoredMedia | None:
        if key not in lookup:
            return None
        name, payload = lookup[key]
        return db.media_store.store_bytes(payload, original_name=name, mime_type=guess_mime(name))

    return store


def import_whatsapp_txt(
    db: VaultDB,
    txt_path: Path,
    *,
    chat_title: str | None = None,
    self_names: set[str] | None = None,
    media_files: dict[str, bytes] | None = None,
    source: str = "wa_export",
    record_run: bool = True,
) -> ImportReport:
    """Stream a WhatsApp exported .txt file (plus optional in-memory media map)."""
    txt_path = Path(txt_path)
    with txt_path.open("rb") as file, _transcript(file) as stream:
        return _import_transcript(
            db,
            stream,
            chat_title or _infer_chat_title(txt_path.name),
            self_names,
            source,
            record_run,
            _media_loader(db, media_files),
        )


def import_whatsapp_txt_content(
    db: VaultDB,
    raw_text: str,
    *,
    chat_title: str = "Exported Chat",
    self_names: set[str] | None = None,
    media_files: dict[str, bytes] | None = None,
    source: str = "wa_export",
    record_run: bool = True,
) -> ImportReport:
    """Import WhatsApp export text content into VaultDB."""
    with io.StringIO(raw_text, newline=None) as stream:
        return _import_transcript(
            db,
            stream,
            chat_title,
            self_names,
            source,
            record_run,
            _media_loader(db, media_files),
        )


def _choose_transcript(files: list[zipfile.ZipInfo]) -> zipfile.ZipInfo:
    # Android may include a text document alongside its transcript. ZIP order is arbitrary.
    texts = [f for f in files if f.filename.lower().endswith(".txt")]
    candidates = (
        [f for f in texts if _basename(f.filename).lower() == "_chat.txt"]
        or [f for f in texts if _basename(f.filename).lower().startswith("whatsapp chat")]
        or [f for f in texts if "whatsapp" in _basename(f.filename).lower()]
        or texts
    )
    if not candidates:
        raise ValueError("ZIP archive does not contain a WhatsApp .txt chat transcript.")
    if len(candidates) > 1:
        raise ValueError("Multiple possible WhatsApp transcripts in ZIP. Import one chat at a time.")
    return candidates[0]


def import_whatsapp_zip(
    db: VaultDB,
    zip_path: Path,
    *,
    chat_title: str | None = None,
    self_names: set[str] | None = None,
    source: str = "wa_export",
) -> ImportReport:
    """Stream an official Export Chat ZIP and only decompress referenced attachments."""
    zip_path = Path(zip_path)
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"Not a valid ZIP archive: {zip_path}")

    with zipfile.ZipFile(zip_path) as zf:
        files = [
            f
            for f in zf.infolist()
            if not f.is_dir() and not _basename(f.filename).startswith(".") and "__MACOSX" not in f.filename
        ]
        transcript = _choose_transcript(files)
        txt_name = _basename(transcript.filename)
        title = chat_title or _infer_chat_title(
            zip_path.name if txt_name.lower() == "_chat.txt" else txt_name
        )
        media: dict[str, zipfile.ZipInfo | None] = {}
        for info in files:
            if info is not transcript:
                key = _media_key(info.filename)
                # Do not silently associate an unrelated file if paths share a basename.
                media[key] = info if key not in media else None

        def store(key: str) -> StoredMedia | None:
            info = media.get(key)
            if not info or info.file_size > MAX_ATTACHMENT_BYTES:
                return None
            try:
                with zf.open(info) as file:
                    name = _basename(info.filename)
                    return db.media_store.store_stream(file, original_name=name, mime_type=guess_mime(name))
            except zipfile.BadZipFile:
                # A failed attachment CRC should not make the transcript unavailable.
                return None

        with zf.open(transcript) as file, _transcript(file) as stream:
            return _import_transcript(db, stream, title, self_names, source, True, store)
