"""Read-only checks for a WhatsApp Vault portable ZIP. No restore or network access."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile
import zlib
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock

from . import ai_markdown as md
from .ai_archive import (
    CHATS_INDEX_COLUMNS,
    BUNDLE_CSV_COLUMNS,
    MONTHS_INDEX_COLUMNS,
    archive_chat_slugs,
    message_csv_row,
    spreadsheet_text,
)
from .attachment_names import confirmed_name
from .exporter import ARCHIVE_CSV_COLUMNS, archive_csv_row
from .media import valid_media_path

_CORE = {"manifest.json", "archive.json", "archive.csv", "index.html"}
_AI = {"ai-archive/" + name for name in ("index.json", "INDEX.md", "chats_index.csv", "months_index.csv")}
_CHUNK = 256 * 1024
_CSV_LIMIT_LOCK = Lock()
_AI_TEXT = BUNDLE_CSV_COLUMNS.index("media_ai_text")
_MARKDOWN_MEDIA_ROOT = "../../../media"


class VerificationError(ValueError):
    """A safe diagnostic that does not include private message text or filenames."""


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise VerificationError(reason)


def _members(bundle: zipfile.ZipFile) -> set[str]:
    names = set()
    for item in bundle.infolist():
        name = item.filename
        _require(
            name == item.orig_filename and name not in names and "\\" not in name and ":" not in name
            and not set(name.split("/")) & {"", ".", ".."}
            and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG)
            and item.compress_type in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
            and not (item.flag_bits & 1),
            "Unsafe, duplicate or unsupported ZIP member.",
        )
        names.add(name)
    _require(_CORE <= names, "Missing manifest, HTML, JSON or CSV export.")
    return names


def _document(bundle: zipfile.ZipFile, name: str) -> dict:
    info = bundle.getinfo(name)
    if name == "manifest.json":
        _require(info.file_size <= 64 * 1024, "Invalid manifest size.")
    # Only structured metadata is parsed in RAM. Reject excessive expansion
    # before asking the JSON parser to allocate an entire document.
    if info.file_size > 64 * 1024 * 1024:
        _require(info.file_size <= info.compress_size * 200, "Excessive JSON compression ratio.")
    with bundle.open(info) as source:
        obj = json.load(source)
    _require(isinstance(obj, dict), f"Invalid {name} document.")
    return obj


def _verify_media(bundle: zipfile.ZipFile, sha: str, rel: str, size: int) -> None:
    _require(valid_media_path(sha, rel), "Invalid attachment path or SHA-256.")
    name = f"media/{rel}"
    _require(bundle.getinfo(name).file_size == size, "Attachment size mismatch.")
    digest = hashlib.sha256()
    with bundle.open(name) as source:
        while chunk := source.read(_CHUNK):
            digest.update(chunk)
    _require(digest.hexdigest() == sha, "Attachment SHA-256 mismatch.")


def _database(bundle: zipfile.ZipFile, archive: dict, names: set[str], ai: bool) -> dict:
    chats = archive["chats"]
    # SQLite needs random access. Never use a ZIP-supplied filename on disk,
    # instantiate VaultDB (runs migrations), or open the user's live database.
    with tempfile.TemporaryDirectory(prefix="wavault-verify-") as tmp:
        snap = Path(tmp) / "snapshot.db"
        _require(bundle.getinfo("vault.db").file_size < shutil.disk_usage(tmp).free,
                 "Insufficient temporary space for the database check.")
        with bundle.open("vault.db") as source, snap.open("xb") as target:
            shutil.copyfileobj(source, target, length=_CHUNK)
        with closing(sqlite3.connect(snap.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA query_only = ON")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            _require({"chats", "messages", "media", "settings", "messages_fts"} <= tables,
                     "Invalid vault database schema.")
            _require(db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",)
                     and db.execute("PRAGMA foreign_key_check").fetchone() is None,
                     "Database integrity check failed.")
            _check_database_messages(db, chats)
            items = {item["sha256"]: item for item in archive["media"]}
            stored = {}
            for sha, rel, size, name, mime, ext in db.execute(
                "SELECT sha256, rel_path, size_bytes, original_name, mime_type, ext FROM media"
            ):
                stored[sha] = (rel, size)
                if sha in items:
                    _require(_fields_match(items[sha], {"original_name": name, "mime_type": mime, "ext": ext}),
                             "Database and JSON attachment metadata differ.")
            if ai:
                _check_ai(bundle, names, archive, db, "media_enrichments" in tables)
            return stored


def _check_database_messages(db, chats):
    ids = {
        cid: (jid, title, bool(group), count)
        for cid, jid, title, group, count in db.execute("SELECT id, jid, title, is_group, message_count FROM chats")
    }
    _require(ids == {c["id"]: (c["jid"], c["title"], c["is_group"], c["message_count"]) for c in chats},
             "Database chat details or counts mismatch.")
    for chat in chats:
        rows = db.execute("""
            SELECT id, timestamp, body, media_sha256, sender_name, sender_jid, from_me, message_type,
                   external_id, reply_to_external_id, reply_preview, reactions_json, source, media_caption
            FROM messages WHERE chat_id = ? ORDER BY timestamp, id
        """, (chat["id"],))
        rows.row_factory = sqlite3.Row
        for msg in chat["messages"]:
            row = rows.fetchone()
            _require(row is not None, "Extra messages in JSON.")
            fields = dict(row)
            fields["from_me"] = bool(fields["from_me"])
            fields["reactions"] = json.loads(fields.pop("reactions_json") or "[]")
            # Early v1 exports omitted captions in JSON. The snapshot still
            # contains them, so check any available CSV against that value.
            msg.setdefault("media_caption", fields["media_caption"])
            _require(_fields_match(msg, fields), "Database and JSON messages do not match.")
        _require(rows.fetchone() is None, "Missing messages in JSON.")


@contextmanager
def _large_csv_fields():
    # The field limit is process-wide. Overlapping browser checks must not
    # restore the 128 KiB default while another verifier reads a long message.
    with _CSV_LIMIT_LOCK:
        previous = csv.field_size_limit()
        try:
            csv.field_size_limit(max(previous, 16 * 1024 * 1024))
            yield
        finally:
            csv.field_size_limit(previous)


def _check_csv(bundle: zipfile.ZipFile, archive: dict, *, captions: bool) -> None:
    media = {item["sha256"]: item for item in archive["media"]}
    seen = set()
    with (
        _large_csv_fields(),
        bundle.open("archive.csv") as source,
        io.TextIOWrapper(source, encoding="utf-8-sig", newline="") as text,
    ):
        rows = csv.reader(text, strict=True)
        fields = next(rows, None)
        _require(fields == ARCHIVE_CSV_COLUMNS or (not captions and fields == ARCHIVE_CSV_COLUMNS[:-1]),
                 "Invalid CSV header.")
        name_column = fields.index("media_filename")
        for chat in archive["chats"]:
            for msg in chat["messages"]:
                row = next(rows, None)
                _require(row and len(row) == len(fields), "Missing or malformed CSV row.")
                sha = msg["media_sha256"]
                item = media[sha] if sha else {}
                name = item.get("original_name") or ""
                if sha in seen and archive["scope"] != "full_archive":
                    # JSON records the first name for a digest. A later message
                    # can independently confirm another name for the same bytes.
                    actual = row[name_column]
                    if actual == f"{sha}.{item['ext']}":
                        name = actual
                    else:
                        for candidate in (actual, actual.removeprefix("'")):
                            if confirmed_name(candidate, chat["jid"], msg) == candidate:
                                name = candidate
                                break
                if sha:
                    seen.add(sha)
                expected = archive_csv_row(chat, msg, name)
                _require(msg["timestamp_iso"].zfill(20) == expected[0], "JSON timestamp mismatch.")
                expected[0] = msg["timestamp_iso"]
                _match_row(row, expected[:len(fields)], "CSV and JSON messages do not match.")
        _require(next(rows, None) is None, "Extra rows in CSV.")


@contextmanager
def _ai_csv(bundle, rel, columns):
    try:
        source = bundle.open("ai-archive/" + rel)
    except KeyError:
        raise VerificationError("Missing AI archive CSV.") from None
    with source, io.TextIOWrapper(source, encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream, strict=True)
        _require(next(rows, None) == columns, "Invalid AI archive CSV header.")
        yield rows


def _fields_match(entry, expected):
    # JSON booleans and floats must not pass as integer message or media counts.
    return all(type(entry[k]) is type(v) and entry[k] == v for k, v in expected.items())


def _match_row(actual, expected, reason="AI archive CSV does not match the exported data."):
    # Releases before spreadsheet protection wrote the original, unprefixed strings.
    _require(actual is not None and len(actual) == len(expected)
             and all(cell in (value, spreadsheet_text(value))
                     for cell, value in zip(actual, map(str, expected))),
             reason)


def _hash_row(digest, row):
    # Length-prefix each field so embedded delimiters and line breaks are unambiguous.
    for value in row:
        data = value.encode("utf-8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)


class _MarkdownPage:
    """Check rendered bytes without buffering the page or opening a stream per chat."""

    def __init__(self, header: str):
        self.digest = hashlib.sha256()
        self.size = 0
        self.add(header)

    def add(self, text: str) -> None:
        data = text.encode("utf-8")
        self.digest.update(data)
        self.size += len(data)

    def check(self, bundle: zipfile.ZipFile, files: set[str], rel: str) -> None:
        name = "ai-archive/" + rel
        files.add(name)
        try:
            info = bundle.getinfo(name)
        except KeyError:
            raise VerificationError("Missing Markdown page.") from None
        reason = "Markdown page does not match the exported data."
        _require(info.file_size == self.size, reason)
        actual = hashlib.sha256()
        with bundle.open(info) as source:
            while chunk := source.read(_CHUNK):
                actual.update(chunk)
        _require(actual.digest() == self.digest.digest(), reason)


def _ai_messages(db, enriched, chats, media):
    # archive.json is grouped by chat. Use the already verified read-only snapshot
    # for global ordering, reply names, legacy captions and enrichment-only fields.
    fields = ", me.kind, me.status, me.summary, me.transcript, me.extracted_text" if enriched else ""
    join = "LEFT JOIN media_enrichments me ON me.sha256 = m.media_sha256" if enriched else ""
    messages = {cid: iter(chat["messages"]) for cid, chat in chats.items()}
    cursor = db.execute(f"""
        SELECT m.id, m.chat_id, m.media_caption, p.sender_name AS reply_sender,
               p.from_me AS reply_from_me {fields}
        FROM messages m
        LEFT JOIN messages p ON p.chat_id = m.chat_id AND p.external_id = m.reply_to_external_id
        {join}
        ORDER BY m.timestamp, m.id
    """)
    cursor.row_factory = sqlite3.Row
    with closing(cursor):
        for record in cursor:
            cid = record["chat_id"]
            msg = next(messages[cid], None)
            _require(msg and msg["id"] == record["id"], "AI archive message order mismatch.")
            item = media[msg["media_sha256"]] if msg["media_sha256"] else {}
            merged = {
                **msg, **record,
                "media_caption": msg.get("media_caption", record["media_caption"]),
                "reactions_json": json.dumps(msg["reactions"]) if msg["reactions"] else "[]",
                "media_rel_path": item.get("rel_path", "").removeprefix("media/"),
                "media_mime_type": item.get("mime_type"),
            }
            expected = message_csv_row(merged, chats[cid])
            # Older exporters formatted a year below 1000 without leading zeroes.
            _require(msg["timestamp_iso"].zfill(20) == expected[0], "AI archive timestamp mismatch.")
            if not enriched:
                expected.pop(_AI_TEXT)
            yield cid, merged, expected


def _check_chat_index(bundle, entries, chats, slugs, months, files, markdown):
    remaining = set(chats)
    if markdown:
        # Both the JSON export and the archive snapshot use pinned/last-message/id
        # order. Stable sorting keeps the same tie-break for equal titles and counts.
        ordered = sorted(chats, key=lambda cid: (-len(chats[cid]["messages"]), chats[cid]["title"].lower()))
        _require([entry["chat_id"] for entry in entries] == ordered, "AI archive chat order mismatch.")
    with _ai_csv(bundle, "chats_index.csv", CHATS_INDEX_COLUMNS) as rows:
        for entry in entries:
            cid = entry["chat_id"]
            _require(type(cid) is int and cid in remaining, "Duplicate or unknown AI archive chat.")
            remaining.remove(cid)
            chat = chats[cid]
            messages = chat["messages"]
            folder = "by-chat/" + slugs[cid]
            participants = {
                m["sender_name"] or ("You" if m["from_me"] else chat["title"]) for m in messages
            }
            expected = {
                "chat_id": cid, "chat_name": chat["title"], "jid": chat["jid"],
                "chat_type": "group" if chat["is_group"] else "direct",
                "message_count": len(messages), "media_count": sum(bool(m["media_sha256"]) for m in messages),
                "first_message_iso": messages[0]["timestamp_iso"].zfill(20) if messages else "",
                "last_message_iso": messages[-1]["timestamp_iso"].zfill(20) if messages else "",
                "slug": slugs[cid], "folder_path": folder, "participants": sorted(participants - {""}),
                "months": months[cid], "monthly_files": [f"{folder}/{month}.csv" for month in months[cid]],
            }
            if markdown:
                pages = f"Chats/{slugs[cid]}"
                expected.update(
                    markdown_index=f"{pages}/INDEX.md",
                    markdown_files=[f"{pages}/{month}.md" for month in months[cid]],
                    media_index=f"{pages}/Media.md" if expected["media_count"] else "",
                )
                index = md.chat_index(chat["title"], months[cid], expected["media_count"])
                _MarkdownPage(index).check(bundle, files, expected["markdown_index"])
            else:
                _require(not {"markdown_index", "markdown_files", "media_index"}.intersection(entry),
                         "Unexpected Markdown references in legacy archive.")
            _require(_fields_match(entry, expected), "AI archive chat index mismatch.")
            expected["months_csv"] = ";".join(months[cid])
            _match_row(next(rows, None), [expected[k] for k in CHATS_INDEX_COLUMNS])
        _require(not remaining and next(rows, None) is None, "AI archive chat count mismatch.")


def _check_ai(bundle, names, archive, db, enriched):
    _require(_AI <= names, "Missing AI archive indexes.")
    doc = _document(bundle, "ai-archive/index.json")
    columns = BUNDLE_CSV_COLUMNS if enriched else [c for c in BUNDLE_CSV_COLUMNS if c != "media_ai_text"]
    _require(doc["schema_version"] == 1 and doc["generated_by"] == "WhatsApp Vault"
             and doc.get("sync_scope", "all") == "all" and doc["columns"] == columns,
             "Invalid AI archive schema or scope.")
    chats = {chat["id"]: chat for chat in archive["chats"]}
    media = {item["sha256"]: item for item in archive["media"]}
    slugs = archive_chat_slugs(archive["chats"])
    chat_months = {cid: [] for cid in chats}
    files = set()
    markdown = "markdown_version" in doc
    media_pages: dict[int, _MarkdownPage] = {}
    if markdown:
        _require(enriched and doc.get("sync_scope") == "all"
                 and type(doc["markdown_version"]) is int and doc["markdown_version"] == 1
                 and doc.get("media_location") == "../media", "Invalid Markdown version or media location.")
        _MarkdownPage(md.LEGACY_CLAUDE_GUIDE).check(bundle, files, "CLAUDE.md")
    else:
        _require("media_location" not in doc, "Unexpected Markdown media location in legacy archive.")
    first = last = ""
    media_refs = enriched_refs = 0
    kinds = {"image": set(), "voice": set(), "document": set()}
    with (
        _large_csv_fields(),
        closing(_ai_messages(db, enriched, chats, media)) as source,
        _ai_csv(bundle, "months_index.csv", MONTHS_INDEX_COLUMNS) as index_rows,
    ):
        for entry in doc["months"]:
            month = entry["month"]
            _require(re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month)
                     and month > last[:7], "Invalid AI archive month order.")
            rel = f"by-month/{month[:4]}/{month}.csv"
            files.add("ai-archive/" + rel)
            count = attachments = 0
            # Keep one running digest per active chat, never the month's rows.
            digests = {}
            pages: dict[int, _MarkdownPage] = {}
            days = {}
            with _ai_csv(bundle, rel, columns) as rows:
                for row in rows:
                    record = next(source, None)
                    _require(record is not None, "Unexpected AI archive message.")
                    cid, message, expected = record
                    sha = message["media_sha256"]
                    last = expected[0]
                    first = first or last
                    _require(last[:7] == month, "AI archive month mismatch.")
                    if enriched and expected[_AI_TEXT]:
                        enriched_refs += 1
                        kind = (message.get("kind") or "").lower()
                        if kind in kinds:
                            kinds[kind].add(sha)
                    _match_row(row, expected)
                    if markdown:
                        # Regenerate from the database projection before spreadsheet escaping.
                        title = chats[cid]["title"]
                        if cid not in pages:
                            pages[cid] = _MarkdownPage(md.month_header(title, month))
                        day = last[:10]
                        pages[cid].add(md.message_block(expected, message, _MARKDOWN_MEDIA_ROOT, days.get(cid) != day))
                        days[cid] = day
                        if sha:
                            if cid not in media_pages:
                                media_pages[cid] = _MarkdownPage(md.media_header(title))
                            media_pages[cid].add(md.media_entry(expected, message, _MARKDOWN_MEDIA_ROOT))
                    if cid not in digests:
                        digests[cid] = hashlib.sha256()
                    _hash_row(digests[cid], row)
                    count += 1
                    attachments += bool(sha)

            _require(count and _fields_match(entry, {
                "file_path": rel, "message_count": count, "media_count": attachments, "chat_count": len(digests),
            }), "AI archive monthly index mismatch.")
            _match_row(next(index_rows, None), [month, count, len(digests), attachments, rel])
            media_refs += attachments
            for cid, digest in digests.items():
                chat_months[cid].append(month)
                if markdown:
                    pages[cid].check(bundle, files, f"Chats/{slugs[cid]}/{month}.md")
                rel = f"by-chat/{slugs[cid]}/{month}.csv"
                files.add("ai-archive/" + rel)
                actual = hashlib.sha256()
                with _ai_csv(bundle, rel, columns) as rows:
                    for row in rows:
                        _require(len(row) == len(columns), "Malformed AI archive chat row.")
                        _hash_row(actual, row)
                _require(actual.digest() == digest.digest(), "AI chat and monthly messages do not match.")

        _require(next(source, None) is None and next(index_rows, None) is None, "AI archive rows missing or extra.")
        _check_chat_index(bundle, doc["chats"], chats, slugs, chat_months, files, markdown)

    for cid, page in media_pages.items():
        page.check(bundle, files, f"Chats/{slugs[cid]}/Media.md")

    totals = {"messages": archive["messages_count"], "chats": len(chats),
              "months": len(doc["months"]), "media_references": media_refs}
    if enriched:
        totals.update(media_enriched=enriched_refs, media_enrichments_by_kind={k: len(v) for k, v in kinds.items()})
    dates = {"first_message_iso": first, "last_message_iso": last}
    _require(_fields_match(doc["totals"], totals) and doc["date_span"] == dates,
             "AI archive totals mismatch.")
    if markdown:
        # All fields consumed from each chat and month were checked against
        # the snapshot, including the generated file paths and display order.
        catalog = md.archive_index({
            "totals": totals, "date_span": dates, "columns": columns,
            "media_location": "../media", "sync_scope": "all",
            "months": doc["months"], "chats": doc["chats"],
        })
        _MarkdownPage(catalog).check(bundle, files, "INDEX.md")

    skills = {"ai-archive/AI-SKILLS/" + filename for filename in (
        "SKILL.md", "chatgpt-instructions.md", "backup-brain-skill.md",
    )}
    actual = {n for n in names if n.startswith("ai-archive/")}
    _require(actual == _AI | files | skills or (not markdown and actual == _AI | files),
             "Incomplete or unexpected AI archive files.")
    crc_only = skills & names
    if not markdown:
        crc_only.add("ai-archive/INDEX.md")
    for name in crc_only:
        _require(bundle.getinfo(name).file_size > 0, "Empty AI archive file.")
        with bundle.open(name) as source:
            while source.read(_CHUNK):
                pass  # Read through EOF to check the ZIP CRC.


def _verify(bundle: zipfile.ZipFile) -> dict:
    names = _members(bundle)
    manifest = _document(bundle, "manifest.json")
    _require(manifest["bundle_format"] == "whatsapp-vault-portable-v1", "Unsupported bundle format.")
    for key in ("chats_count", "messages_count", "media_files_count"):
        _require(type(manifest[key]) is int and manifest[key] >= 0, "Invalid manifest count.")
    scope = manifest["scope"]
    full = scope == "full_archive"
    ai = manifest["includes_ai_archive"]
    _require(full or re.fullmatch(r"chat:[1-9][0-9]*", scope) is not None, "Invalid export scope.")
    _require(manifest["includes_vault_db"] is full and ("vault.db" in names) == full,
             "Database presence does not match export scope.")
    _require(isinstance(ai, bool) and (full or not ai)
             and any(n.startswith("ai-archive/") for n in names) == ai,
             "AI archive presence does not match export scope.")
    _require(all(n in _CORE or n == "vault.db" or n.startswith(("media/", "ai-archive/")) for n in names),
             "Unexpected ZIP member.")

    doc = _document(bundle, "archive.json")
    chats = doc["chats"]
    _require(doc["exported_by"] == "WhatsApp Vault" and doc["scope"] == scope and isinstance(chats, list)
             and len(chats) == doc["chats_count"] == manifest["chats_count"]
             and len({c["id"] for c in chats}) == len(chats), "Archive chat count or scope mismatch.")
    _require(full or (len(chats) == 1 and scope == f'chat:{chats[0]["id"]}'), "Wrong chat in single-chat ZIP.")
    count = 0
    captions = False
    referenced = set()
    for chat in chats:
        messages = chat["messages"]
        _require(isinstance(messages, list) and len(messages) == chat["message_count"],
                 "Chat message count mismatch.")
        count += len(messages)
        captions = captions or any("media_caption" in msg for msg in messages)
        referenced.update(m["media_sha256"] for m in messages if m["media_sha256"] is not None)
    _require(count == doc["messages_count"] == manifest["messages_count"], "Message count mismatch.")

    _require(isinstance(doc["media"], list) and all(m["rel_path"].startswith("media/") for m in doc["media"]),
             "Invalid attachment metadata.")
    media = {m["sha256"]: (m["rel_path"].removeprefix("media/"), m["size_bytes"]) for m in doc["media"]}
    _require(len(media) == len(doc["media"]) == doc["media_count"] and set(media) == referenced,
             "JSON attachment references mismatch.")
    if full:
        # The database may also have blobs registered before a chat import finished.
        stored = _database(bundle, doc, names, ai)
        _require(all(stored.get(sha) == data for sha, data in media.items()), "Database media mismatch.")
        media = stored
    _require(len(media) == manifest["media_files_count"]
             and {f"media/{rel}" for rel, _ in media.values()} == {n for n in names if n.startswith("media/")},
             "Missing or unexpected attachment.")
    for sha, (rel, size) in media.items():
        _verify_media(bundle, sha, rel, size)

    _check_csv(bundle, doc, captions=captions)
    with bundle.open("index.html") as source:
        _require(source.read(15).lower() == b"<!doctype html>", "Invalid offline HTML viewer.")
        tail = b""
        while chunk := source.read(_CHUNK):
            tail = (tail + chunk)[-32:]
        _require(tail.rstrip().lower().endswith(b"</html>"), "Incomplete offline HTML viewer.")
    return manifest


def verify_bundle(path: Path) -> dict:
    """Return the checked manifest or raise VerificationError without echoing archive contents."""
    try:
        with zipfile.ZipFile(path, "r") as bundle:
            return _verify(bundle)
    except VerificationError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise VerificationError("Damaged or unreadable ZIP member.") from exc
    except sqlite3.Error as exc:
        raise VerificationError("Invalid SQLite database or schema.") from exc
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, csv.Error) as exc:
        raise VerificationError("Malformed bundle documents.") from exc
    except OSError as exc:
        raise VerificationError("Cannot read the ZIP or create the temporary database copy.") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, metavar="PATH", help="Portable ZIP to verify")
    args = parser.parse_args(argv)
    try:
        report = verify_bundle(args.path)
    except VerificationError as exc:
        print(f"FAILED. {exc}")
        return 1
    kind = "Full archive" if report["scope"] == "full_archive" else "Single chat"
    print(f"OK. {kind} verified. Chats {report['chats_count']}, messages {report['messages_count']}, "
          f"attachments {report['media_files_count']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
