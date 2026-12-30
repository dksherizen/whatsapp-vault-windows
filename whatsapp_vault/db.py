"""Unified SQLite + FTS5 vault database with deterministic deduplication."""

from __future__ import annotations

import base64
import hashlib
from contextlib import closing, contextmanager
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from .attachment_names import basename, confirmed_name
from .media import MediaStore, StoredMedia, base_media_type, valid_media_path
from .search import search_rows, search_terms
from .system_events import event_label

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jid TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    is_group INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    sync_enabled INTEGER NOT NULL DEFAULT 1,
    last_message_ts REAL NOT NULL DEFAULT 0,
    last_message_preview TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS media (
    sha256 TEXT PRIMARY KEY,
    ext TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    original_name TEXT NOT NULL DEFAULT '',
    rel_path TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_conflicts (
    message_id INTEGER NOT NULL, bundle_id TEXT NOT NULL, variant TEXT NOT NULL,
    received_at REAL NOT NULL, PRIMARY KEY (message_id, bundle_id, variant)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    external_id TEXT,
    fingerprint TEXT NOT NULL,
    sender_jid TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    from_me INTEGER NOT NULL DEFAULT 0,
    timestamp REAL NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    message_type TEXT NOT NULL DEFAULT 'text',
    reply_to_external_id TEXT,
    reply_preview TEXT NOT NULL DEFAULT '',
    media_sha256 TEXT REFERENCES media(sha256) ON DELETE SET NULL,
    media_caption TEXT NOT NULL DEFAULT '',
    reactions_json TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'local',
    sync_pushed_at REAL,
    created_at REAL NOT NULL,
    ios_group_event INTEGER,
    ios_message_type INTEGER,
    UNIQUE(chat_id, external_id),
    UNIQUE(chat_id, fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, timestamp, id);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_media ON messages(media_sha256) WHERE media_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_media_timeline ON messages(chat_id, timestamp, id) WHERE media_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_messages_unpushed ON messages(sync_pushed_at) WHERE sync_pushed_at IS NULL;

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    body,
    sender_name,
    media_caption,
    content='messages',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, body, sender_name, media_caption)
    VALUES (new.id, new.body, new.sender_name, new.media_caption);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, media_caption)
    VALUES ('delete', old.id, old.body, old.sender_name, old.media_caption);
END;

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed',
    started_at REAL NOT NULL,
    finished_at REAL,
    messages_added INTEGER NOT NULL DEFAULT 0,
    messages_skipped INTEGER NOT NULL DEFAULT 0,
    media_added INTEGER NOT NULL DEFAULT 0,
    media_deduped INTEGER NOT NULL DEFAULT 0,
    kept_bytes INTEGER NOT NULL DEFAULT 0,
    discarded_files INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS synced_bundles (
    bundle_id TEXT PRIMARY KEY,
    machine_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    applied_at REAL NOT NULL,
    chats_count INTEGER NOT NULL DEFAULT 0,
    messages_count INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS media_enrichments (
    sha256 TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed',
    summary TEXT NOT NULL DEFAULT '',
    transcript TEXT NOT NULL DEFAULT '',
    extracted_text TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    sync_pushed_at REAL
);

CREATE VIRTUAL TABLE IF NOT EXISTS media_enrichments_fts USING fts5(
    sha256 UNINDEXED,
    summary,
    transcript,
    extracted_text,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Keep the legacy name so opening an upgraded vault in an older app cannot
# install a second trigger. Only edits to the indexed document require FTS work.
MESSAGE_UPDATE_TRIGGER = """CREATE TRIGGER messages_au
AFTER UPDATE OF id, rowid, _rowid_, oid, body, sender_name, media_caption ON messages
WHEN old.id IS NOT new.id OR old.body IS NOT new.body
  OR old.sender_name IS NOT new.sender_name OR old.media_caption IS NOT new.media_caption
BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, media_caption)
    VALUES ('delete', old.id, old.body, old.sender_name, old.media_caption);
    INSERT INTO messages_fts(rowid, body, sender_name, media_caption)
    VALUES (new.id, new.body, new.sender_name, new.media_caption);
END"""

WHITESPACE_RE = re.compile(r"\s+")
_BARE_NUMERIC_SENDER_RE = re.compile(r"^\+?\d{7,20}$")
_PADDED_B64_RE = re.compile(r"^[A-Za-z0-9+/]{2,}={1,2}$")
_UNPADDED_B64_RE = re.compile(r"^[A-Za-z0-9+/]{8,}$")


def is_garbled_base64_name(val: str) -> bool:
    """Return True if val looks like an iOS 26 binary protobuf blob stored as base64 (e.g. 'IAA=', 'CM3rxMgG...')."""
    s = (val or "").strip()
    if not s:
        return False
    # Some iOS contact records prefix the encoded metadata with a literal
    # plus. It is not part of the payload (nor a telephone country code).
    if s.lstrip("+").isdigit():
        return False
    if s.startswith("+") and len(s) % 4 == 1:
        s = s[1:]
        if re.fullmatch(r"G[I-P][A-Za-z0-9+/]{5}G", s):
            return True
    if _PADDED_B64_RE.fullmatch(s):
        try:
            raw_b = base64.b64decode(s, validate=True)
            if any(b < 32 or b > 126 for b in raw_b):
                return True
        except Exception:
            pass
        return False
    if len(s) >= 8 and len(s) % 4 == 0 and _UNPADDED_B64_RE.fullmatch(s):
        has_b64_punct_or_digit = bool(re.search(r"[0-9+/]", s))
        letters = [c.isupper() for c in s if c.isalpha()]
        case_transitions = sum(1 for a, b in zip(letters, letters[1:]) if a != b)
        if not has_b64_punct_or_digit and case_transitions < 4:
            return False
        try:
            raw_b = base64.b64decode(s, validate=True)
        except Exception:
            return False
        ctrl_cnt = sum(1 for b in raw_b if b < 32 or b == 127)
        if ctrl_cnt == 0:
            return False
        if b"\x00" in raw_b or ctrl_cnt >= 2 or (has_b64_punct_or_digit and case_transitions >= 2):
            return True
    return False


def _needs_sender_name_repair(
    old_name: str,
    new_name: str,
    *,
    chat_title: str = "",
    is_group: bool = False,
) -> bool:
    """Return True when an existing message's sender_name should be upgraded in place."""
    old_s = (old_name or "").strip()
    new_s = (new_name or "").strip()
    if not new_s or new_s == old_s:
        return False
    if is_garbled_base64_name(new_s):
        return False
    if not old_s:
        return True
    if old_s.endswith("=") or is_garbled_base64_name(old_s):
        return True
    if _BARE_NUMERIC_SENDER_RE.fullmatch(old_s) or re.fullmatch(r"Member …\d{1,5}", old_s):
        return True
    if is_group and chat_title and old_s == chat_title.strip() and new_s != chat_title.strip():
        return True
    return False


def normalize_jid(jid: str) -> str:
    """Normalize a WhatsApp JID or synthetic chat identifier."""
    raw = (jid or "").strip()
    if not raw:
        return "unknown@s.whatsapp.net"
    if "@" in raw:
        left, right = raw.split("@", 1)
        left = left.split(":", 1)[0].strip()
        return f"{left.lower()}@{right.lower()}"
    digits = re.sub(r"[^\d]", "", raw)
    if digits:
        return f"{digits}@s.whatsapp.net"
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip("-") or "chat"
    return f"{slug}@local.export"


def compute_fingerprint(
    chat_jid: str,
    from_me: bool,
    timestamp: float,
    body: str,
    message_type: str = "text",
    media_sha256: Optional[str] = None,
    media_caption: str = "",
) -> str:
    """Compute a stable cross-source deduplication fingerprint.

    Buckets timestamps to the minute so iOS ChatStorage.sqlite (sub-second
    precision) and official WhatsApp .txt/.zip exports (minute precision)
    produce identical fingerprints for the same message.
    """
    norm_chat = normalize_jid(chat_jid)
    bucket_min = int(round(float(timestamp))) // 60
    norm_body = WHITESPACE_RE.sub(" ", (body or "").strip()).lower()
    norm_cap = WHITESPACE_RE.sub(" ", (media_caption or "").strip()).lower()
    payload = "|".join([
        norm_chat,
        "1" if from_me else "0",
        str(bucket_min),
        (message_type or "text").lower(),
        norm_body,
        media_sha256 or "",
        norm_cap,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_fts_query(raw_query: str) -> str:
    """Convert arbitrary user search input into a safe FTS5 MATCH expression."""
    return " AND ".join(search_terms(raw_query))


VOICE_ENRICH_EXTS = {"opus", "ogg", "m4a", "mp3", "wav", "aac", "ptt"}
IMAGE_ENRICH_EXTS = {"jpg", "jpeg", "png", "webp"}
DOC_ENRICH_EXTS = {"txt", "md", "csv", "json", "docx", "pdf"}


def classify_enrichment_kind(ext: str = "", mime_type: str = "", original_name: str = "") -> str:
    """Classify a stored media row into 'voice', 'image', 'document', or '' (unsupported)."""
    e = (ext or Path(original_name or "").suffix.lstrip(".")).strip().lower()
    if e == "jpeg":
        e = "jpg"
    m = (mime_type or "").split(";", 1)[0].strip().lower()
    if e in VOICE_ENRICH_EXTS or m.startswith("audio/"):
        return "voice"
    if e in IMAGE_ENRICH_EXTS or m in ("image/jpeg", "image/png", "image/webp"):
        return "image"
    if e in DOC_ENRICH_EXTS or m in (
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/csv",
        "application/json",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ):
        return "document"
    return ""


def format_media_ai_text(enrichment: Optional[dict[str, Any]]) -> str:
    """Format a completed media enrichment record into a clean AI-readable CSV/UI string."""
    if not enrichment or (enrichment.get("status") or "").lower() != "completed":
        return ""
    kind = (enrichment.get("kind") or "").strip().lower()
    transcript = WHITESPACE_RE.sub(" ", str(enrichment.get("transcript") or "").strip())
    summary = WHITESPACE_RE.sub(" ", str(enrichment.get("summary") or "").strip())
    extracted = WHITESPACE_RE.sub(" ", str(enrichment.get("extracted_text") or "").strip())

    if kind == "voice":
        text = transcript or summary or extracted
        return f"[Voice transcript] {text}" if text else ""
    if kind == "image":
        if summary and extracted and extracted.lower() not in summary.lower():
            return f"[Image] {summary} | Text: {extracted}"
        text = summary or extracted
        return f"[Image] {text}" if text else ""
    if kind == "document":
        text = extracted or summary
        return f"[Document] {text}" if text else ""
    text = transcript or summary or extracted
    return f"[Media] {text}" if text else ""


@dataclass
class InsertResult:
    inserted: bool
    message_id: Optional[int] = None


def _archive_tracking_sql() -> str:
    """Track mutations in the same transaction as the data, including sync and direct SQL."""
    sql = """
    CREATE TABLE IF NOT EXISTS archive_versions(
        chat_id INTEGER NOT NULL, month TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(chat_id, month)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS idx_messages_replies ON messages(chat_id,reply_to_external_id)
        WHERE reply_to_external_id IS NOT NULL;
    """

    def touch(cid, ts, source=""):
        # SQLite's datetime functions round fractional seconds to milliseconds.
        # Use whole UTC seconds so 23:59:59.9999 stays in the correct month.
        second = f"(CAST({ts} AS INTEGER) - ({ts} < CAST({ts} AS INTEGER)))"
        return f"""
            INSERT INTO archive_versions(chat_id,month,revision)
            SELECT {cid}, COALESCE(strftime('%Y-%m', {second}, 'unixepoch'), '!'), 1 {source}
            ON CONFLICT(chat_id,month) DO UPDATE SET revision=revision+1;
        """

    for table, fields in (
        ("messages", "id chat_id timestamp external_id sender_name from_me body media_caption message_type "
                     "reply_preview reply_to_external_id reactions_json media_sha256"),
        ("media", "sha256 rel_path mime_type size_bytes"),
        ("media_enrichments", "sha256 kind status summary transcript extracted_text"),
    ):
        for event, sides in (("INSERT", ["new"]), ("DELETE", ["old"]), ("UPDATE", ["old", "new"])):
            condition = ""
            if event == "UPDATE":
                condition = " WHEN " + " OR ".join(f"old.{col} IS NOT new.{col}" for col in fields.split())
            sql += f"CREATE TRIGGER IF NOT EXISTS archive_{table}_{event} AFTER {event} ON {table}{condition} BEGIN "
            for side in sides:
                if table == "messages":
                    # A normal edit touches only one partition. Also invalidate
                    # the old location and parent key if either moved.
                    if event == "UPDATE" and side == "old":
                        sql += touch("old.chat_id", "old.timestamp",
                                     "WHERE old.chat_id IS NOT new.chat_id OR old.timestamp IS NOT new.timestamp")
                        sql += touch("chat_id", "timestamp", "FROM messages WHERE chat_id=old.chat_id "
                                     "AND reply_to_external_id=old.external_id AND "
                                     "(old.chat_id IS NOT new.chat_id OR old.external_id IS NOT new.external_id)")
                        continue
                    sql += touch(f"{side}.chat_id", f"{side}.timestamp")
                    sql += touch("chat_id", "timestamp", f"FROM messages WHERE chat_id={side}.chat_id "
                                 f"AND reply_to_external_id={side}.external_id")
                else:
                    sql += touch("chat_id", "timestamp", f"FROM messages WHERE media_sha256={side}.sha256")
            sql += " END;\n"
    # Separate triggers also cover existing vaults with the older UPDATE
    # triggers. A name can be shared by attachments in several months.
    sql += f"""
        CREATE TRIGGER IF NOT EXISTS archive_media_name AFTER UPDATE OF original_name ON media
        WHEN old.original_name IS NOT new.original_name BEGIN
            {touch("chat_id", "timestamp", "FROM messages WHERE media_sha256=new.sha256")}
        END;
        CREATE TRIGGER IF NOT EXISTS archive_event_code AFTER UPDATE OF ios_group_event,source ON messages
        WHEN old.ios_group_event IS NOT new.ios_group_event OR
             (old.source IS NOT new.source AND new.media_sha256 IS NULL) BEGIN
            {touch("new.chat_id", "new.timestamp")}
        END;
        CREATE TRIGGER IF NOT EXISTS archive_ios_type AFTER UPDATE OF ios_message_type ON messages
        WHEN old.ios_message_type IS NOT new.ios_message_type BEGIN
            {touch("new.chat_id", "new.timestamp")}
        END;
        CREATE TRIGGER IF NOT EXISTS archive_message_source AFTER UPDATE OF source ON messages
        WHEN old.source IS NOT new.source AND new.media_sha256 IS NOT NULL BEGIN
            {touch("new.chat_id", "new.timestamp")}
        END;
    """
    return sql


class VaultDB:
    """Thread-safe local SQLite + FTS5 archive manager."""

    def __init__(self, db_path: Path, media_store: Optional[MediaStore] = None) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_store = media_store or MediaStore(self.db_path.parent / "media")
        self._lock = threading.RLock()
        self._display_names: dict[str, str] | None = None
        self._bulk_depth = 0
        self._atomic_import = False
        self._bulk_ops = 0
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        from .external_storage import ExternalStorage
        # Export snapshots reuse the live media store without rebinding its owner.
        self.external = self.media_store.external or ExternalStorage(self)
        self.media_store.external = self.external

    @contextmanager
    def _savepoint(self):
        """Keep related changes atomic without committing an enclosing bulk import."""
        with self._lock:
            self._conn.execute("SAVEPOINT vault_write")
            try:
                yield
                self._conn.execute("RELEASE vault_write")
            except BaseException:
                # Some SQLite failures (e.g. a full disk) already rolled back.
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK TO vault_write")
                    self._conn.execute("RELEASE vault_write")
                raise

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(messages)")}
            for column in ("ios_group_event", "ios_message_type"):
                if column not in columns:
                    self._conn.execute(f"ALTER TABLE messages ADD COLUMN {column} INTEGER")
            self._conn.executescript(_archive_tracking_sql())
            # Replace the original unconditional update trigger in one transaction.
            # The indexed data is unchanged, so no rebuild or version flag is needed.
            trigger = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='messages_au'"
            ).fetchone()
            if not trigger or trigger[0] != MESSAGE_UPDATE_TRIGGER:
                with self._savepoint():
                    self._conn.execute("DROP TRIGGER IF EXISTS messages_au")
                    self._conn.execute(MESSAGE_UPDATE_TRIGGER)
            # Backward-compatible migration: ensure chats.sync_enabled column exists
            cols = {str(r[1]).lower() for r in self._conn.execute("PRAGMA table_info(chats)").fetchall()}
            if "sync_enabled" not in cols:
                self._conn.execute(
                    "ALTER TABLE chats ADD COLUMN sync_enabled INTEGER NOT NULL DEFAULT 1"
                )
            me_cols = {
                str(r[1]).lower()
                for r in self._conn.execute("PRAGMA table_info(media_enrichments)").fetchall()
            }
            if me_cols and "sync_pushed_at" not in me_cols:
                self._conn.execute(
                    "ALTER TABLE media_enrichments ADD COLUMN sync_pushed_at REAL"
                )

            # Ensure machine_id exists for conflict-free Multi-PC Cloud Sync
            cur = self._conn.execute("SELECT value FROM settings WHERE key = 'machine_id'")
            if cur.fetchone() is None:
                import socket

                host = re.sub(r"[^a-zA-Z0-9_-]+", "", socket.gethostname() or "pc")[:24] or "pc"
                mid = f"{host.lower()}-{uuid.uuid4().hex[:8]}"
                self._conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES ('machine_id', ?)",
                    (mid,),
                )
            # Only initialize an entirely new filter. A missing mode alongside
            # existing rules must never turn sharing back on after a restart.
            self._conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) SELECT 'sync_filter_mode', 'all' "
                "WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key = 'sync_filter_patterns') "
                "AND NOT EXISTS (SELECT 1 FROM chats WHERE sync_enabled = 0)"
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES ('sync_filter_patterns', '[]')"
            )
            self._conn.commit()

    def _maybe_commit(self, *, force: bool = False) -> None:
        if self._atomic_import:
            return
        if self._bulk_depth > 0 and not force:
            self._bulk_ops += 1
            if self._bulk_ops >= 1000:
                self._conn.commit()
                self._bulk_ops = 0
            return
        self._conn.commit()
        self._bulk_ops = 0

    @contextmanager
    def atomic_import(self):
        """A reviewed CSV must roll back in full, including batches larger than 1,000."""
        with self._savepoint():
            if self._bulk_depth or self._atomic_import:
                raise RuntimeError("Wait for the active import to finish.")
            self._atomic_import = True
            try:
                yield
            finally:
                self._atomic_import = False

    @contextmanager
    def bulk_write(self):
        """Batch commits every 1,000 rows during large imports (~200x faster on Windows NTFS)."""
        with self._lock:
            self._bulk_depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._bulk_depth = max(0, self._bulk_depth - 1)
                if self._bulk_depth == 0:
                    self._conn.commit()
                    self._bulk_ops = 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── Settings ──────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.set_settings({key: value})

    def set_settings(self, updates: dict[str, str]) -> None:
        """Persist related preferences together, including provider URL and key."""
        with self._lock:
            self._conn.execute("SAVEPOINT save_settings")
            try:
                self._conn.executemany(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    ((key, str(value)) for key, value in updates.items()),
                )
            except Exception:
                self._conn.execute("ROLLBACK TO save_settings")
                raise
            finally:
                self._conn.execute("RELEASE save_settings")
            # A background archive timestamp must not commit an ongoing import.
            # A nested savepoint remains part of the writer's current batch.
            if not self._bulk_depth:
                self._conn.commit()

    def get_all_settings(self, *, redact_secrets: bool = False) -> dict[str, str]:
        with self._lock:
            # Private refresh receipts are rebuildable data, not user settings.
            rows = self._conn.execute(
                "SELECT key, value FROM settings WHERE key NOT GLOB 'archive_receipts.*'"
            ).fetchall()
            out = {r["key"]: r["value"] for r in rows}
            if redact_secrets:
                out = {k: v for k, v in out.items() if not k.startswith("backup_selection.")}
                for secret_key in ("enrich_api_key",):
                    if secret_key in out and out[secret_key]:
                        raw = out[secret_key]
                        out[secret_key] = (raw[:3] + "…" + raw[-4:]) if len(raw) > 8 else "••••"
            return out

    # ── Chats & Media ─────────────────────────────────────────────────────

    def upsert_chat(
        self,
        jid: str,
        title: str = "",
        is_group: Optional[bool] = None,
        pinned: Optional[bool] = None,
        sync_enabled: Optional[bool] = None,
    ) -> int:
        norm_jid = normalize_jid(jid)
        group_flag = int(bool(is_group)) if is_group is not None else int(norm_jid.endswith("@g.us"))
        now = time.time()
        clean_title = (title or "").strip() or norm_jid.split("@", 1)[0]

        with self._lock:
            existing = self._conn.execute(
                "SELECT id, title, is_group, pinned, sync_enabled FROM chats WHERE jid = ?",
                (norm_jid,),
            ).fetchone()
            if existing:
                new_title = existing["title"]
                # Upgrade generic JID-derived title when a real name arrives
                if (title or "").strip() and (
                    not existing["title"] or existing["title"] == norm_jid.split("@", 1)[0]
                ):
                    new_title = title.strip()
                new_group = group_flag if is_group is not None else existing["is_group"]
                new_pinned = int(bool(pinned)) if pinned is not None else existing["pinned"]
                new_sync = int(bool(sync_enabled)) if sync_enabled is not None else existing["sync_enabled"]
                if (new_title, new_group, new_pinned, new_sync) == (
                    existing["title"], existing["is_group"], existing["pinned"], existing["sync_enabled"]
                ):
                    return int(existing["id"])
                self._conn.execute(
                    "UPDATE chats SET title = ?, is_group = ?, pinned = ?, sync_enabled = ?, updated_at = ? WHERE id = ?",
                    (new_title, new_group, new_pinned, new_sync, now, existing["id"]),
                )
                self._maybe_commit()
                return int(existing["id"])

            if sync_enabled is not None:
                default_sync = int(bool(sync_enabled))
            else:
                # Privacy-first: when in 'selected' work-chats-only mode, brand-new chats default to OFF
                mode_row = self._conn.execute(
                    "SELECT value FROM settings WHERE key = 'sync_filter_mode'"
                ).fetchone()
                mode = (mode_row["value"] if mode_row else "").strip().lower()
                default_sync = int(mode == "all")

            cur = self._conn.execute(
                "INSERT INTO chats(jid, title, is_group, pinned, sync_enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    norm_jid,
                    clean_title,
                    group_flag,
                    int(bool(pinned)) if pinned else 0,
                    default_sync,
                    now,
                    now,
                ),
            )
            self._maybe_commit()
            return int(cur.lastrowid)

    def register_media(self, stored: StoredMedia) -> bool:
        """Register a StoredMedia record in SQLite. Returns True if newly inserted."""
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO media(sha256, ext, mime_type, size_bytes, original_name, rel_path, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    stored.sha256,
                    stored.ext,
                    stored.mime_type,
                    stored.size_bytes,
                    stored.original_name,
                    stored.rel_path,
                    now,
                ),
            )
            self._maybe_commit()
            return cur.rowcount > 0

    def get_media(self, sha256: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM media WHERE sha256 = ?", (sha256,)).fetchone()
            return dict(row) if row else None

    def saved_attachment(self, chat_jid: str, external_id: str, timestamp: float) -> tuple[str, str, int] | None:
        """Return a prior attachment candidate. Callers must still verify the local bytes."""
        if not isinstance(chat_jid, str) or not chat_jid.strip() or "\x00" in chat_jid:
            return None
        if not isinstance(external_id, str) or not external_id.strip() or "\x00" in external_id:
            return None
        if type(timestamp) not in (float, int) or not 0 < timestamp < float("inf"):
            return None
        jid = normalize_jid(chat_jid)
        if jid.count("@") != 1 or not all(jid.split("@")):
            return None
        # Use the unique (chat_id, external_id) key and the original full
        # timestamp. Minute-bucket fingerprints can match unrelated photos.
        with self._lock:
            try:
                row = self._conn.execute(
                    """SELECT a.sha256, a.rel_path, a.size_bytes
                       FROM chats c JOIN messages m ON m.chat_id = c.id
                       JOIN media a ON a.sha256 = m.media_sha256
                       WHERE c.jid = ? AND m.external_id = ? AND m.timestamp = ?""",
                    (jid, external_id, timestamp),
                ).fetchone()
            except (UnicodeEncodeError, OverflowError):
                return None
        if not row or not valid_media_path(row["sha256"], row["rel_path"]):
            return None
        size = row["size_bytes"]
        if not isinstance(size, int) or size <= 0:
            return None
        return row["sha256"], row["rel_path"], size

    # ── Messages (with deterministic deduplication) ───────────────────────

    def has_messages(self) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is not None

    def existing_attachments(self, keys: list[tuple[int, str]]) -> dict[tuple[int, str], tuple[str, str, int, str, bool, bool]]:
        """Only match an attachment already linked to this exact chat and message."""
        if not keys:
            return {}
        marks = ",".join(["(?,?)"] * len(keys))
        with self._lock:
            rows = self._conn.execute(
                f"""WITH requested(chat_id, stanza) AS (VALUES {marks})
                    SELECT r.chat_id, r.stanza, a.sha256, a.rel_path, a.size_bytes,
                           m.sender_name, m.reply_preview != '', m.ios_message_type IS NOT NULL
                    FROM requested r JOIN messages m ON m.chat_id=r.chat_id AND m.external_id=r.stanza
                    JOIN media a ON a.sha256=m.media_sha256""",
                [value for key in keys for value in key],
            )
            return {(chat, stanza): (sha, rel, size, sender or "", bool(reply), bool(typed))
                    for chat, stanza, sha, rel, size, sender, reply, typed in rows}

    def existing_text_stanzas(self, keys: list[tuple[int, str]]) -> dict[tuple[int, str], tuple[str, bool, bool]]:
        """Fetch only fields that a repeated text message can enrich, by exact chat and stanza ID."""
        if not keys:
            return {}
        # The importer bounds batches below SQLite's legacy 999 parameter limit.
        marks = ",".join(["(?,?)"] * len(keys))
        with self._lock:
            rows = self._conn.execute(
                f"""WITH requested(chat_id, stanza) AS (VALUES {marks})
                    SELECT r.chat_id, r.stanza, m.sender_name, m.reply_preview != '', m.ios_message_type IS NOT NULL
                    FROM requested r JOIN messages m ON m.chat_id=r.chat_id AND m.external_id=r.stanza""",
                [value for key in keys for value in key],
            )
            return {(chat_id, stanza): (str(sender or ""), bool(has_reply), bool(has_type))
                    for chat_id, stanza, sender, has_reply, has_type in rows}

    def beta_coverage(self) -> dict[str, Any]:
        """Local observations only. A sync pass cannot establish provider delivery."""
        with self._lock:
            ids = self.get_effective_sync_chat_ids()
            where = "" if ids is None else " WHERE m.chat_id IN (SELECT value FROM json_each(?))"
            args = () if ids is None else (json.dumps(sorted(ids)),)
            row = self._conn.execute("""
                SELECT count(*) AS messages, count(distinct m.chat_id) AS nonempty,
                       count(distinct m.media_sha256) AS originals,
                       max(m.timestamp) AS cutoff,
                       count(CASE WHEN m.message_type IN ('image','photo','video','audio','voice','document','sticker')
                                  AND m.media_sha256 IS NULL THEN 1 END) AS unlinked,
                       count(CASE WHEN m.message_type IN ('audio','voice') AND
                                COALESCE(trim(e.transcript),'')='' THEN 1 END) AS untranscribed
                FROM messages m LEFT JOIN media_enrichments e ON e.sha256=m.media_sha256
            """ + where, args).fetchone()
            last = self._conn.execute("""
                SELECT finished_at,source FROM sync_runs WHERE status='completed'
                AND source NOT IN ('cloud_sync','ai_archive') ORDER BY finished_at DESC LIMIT 1
            """).fetchone()
            return dict(row, imported=last[0] if last else None, source=last[1] if last else None)

    def conflict_samples(self):
        with self._lock:
            rows = self._conn.execute("""
                SELECT c.title, m.external_id, m.body AS local_body,
                    m.media_sha256 AS local_media, m.timestamp, s.variant
                FROM sync_conflicts s JOIN messages m ON m.id=s.message_id
                JOIN chats c ON c.id=m.chat_id ORDER BY s.received_at DESC LIMIT 50
            """).fetchall()
            return [dict(r, incoming=json.loads(r["variant"])) for r in rows]

    def sync_conflict_count(self):
        with self._lock:
            return self._conn.execute("SELECT count(distinct message_id) FROM sync_conflicts").fetchone()[0]

    def insert_message(
        self,
        *,
        chat_jid: str,
        timestamp: float,
        body: str = "",
        chat_title: str = "",
        is_group: Optional[bool] = None,
        external_id: Optional[str] = None,
        sender_jid: str = "",
        sender_name: str = "",
        from_me: bool = False,
        message_type: str = "text",
        reply_to_external_id: Optional[str] = None,
        reply_preview: str = "",
        media_sha256: Optional[str] = None,
        media_caption: str = "",
        reactions: Optional[list[dict[str, Any]]] = None,
        source: str = "local",
        sync_pushed_at: Optional[float] = None,
        refresh_chat_stats: bool = True,
        _prepared_chat_id: int | None = None,
        _incoming_bundle: str | None = None,
        ios_group_event: int | None = None,
        ios_message_type: int | None = None,
        insert_only: bool = False,
    ) -> InsertResult:
        """Insert a message if not already present (by external_id or fingerprint)."""
        # A ChatStorage import has already upserted each normalized session,
        # including its local privacy settings. Never take an ID from iOS.
        norm_jid = chat_jid if _prepared_chat_id is not None else normalize_jid(chat_jid)
        ext_id = (external_id or "").strip() or None

        with self._lock:
            chat_id = _prepared_chat_id
            if chat_id is None:
                chat_id = self.upsert_chat(norm_jid, title=chat_title, is_group=is_group)

            # Check external_id collision first
            if ext_id:
                hit = self._conn.execute(
                    "SELECT id, body, timestamp, from_me, media_caption, media_sha256, reply_preview, "
                    "reactions_json, sender_name, ios_group_event, ios_message_type FROM messages "
                    "WHERE chat_id = ? AND external_id = ?",
                    (chat_id, ext_id),
                ).fetchone()
                if hit:
                    if insert_only:
                        return InsertResult(inserted=False, message_id=int(hit["id"]))
                    if _incoming_bundle and (
                        hit["body"] != body or hit["timestamp"] != timestamp or bool(hit["from_me"]) != from_me
                        or (media_sha256 and hit["media_sha256"] and hit["media_sha256"] != media_sha256)
                        or (media_caption and hit["media_caption"] and hit["media_caption"] != media_caption)
                    ):
                        variant = json.dumps(dict(body=body, timestamp=timestamp, from_me=from_me,
                                                  media_sha256=media_sha256, media_caption=media_caption),
                                             ensure_ascii=False, sort_keys=True)
                        self._conn.execute("INSERT OR IGNORE INTO sync_conflicts VALUES(?,?,?,?)",
                                           (hit["id"], _incoming_bundle, variant, time.time()))
                        self._maybe_commit()
                        return InsertResult(inserted=False, message_id=int(hit["id"]))
                    # Enrich missing media/reply or repair garbled iOS26 base64 sender names if newer import resolves them
                    updates: list[str] = []
                    params: list[Any] = []
                    if ios_group_event is not None and hit["ios_group_event"] is None:
                        updates.append("ios_group_event = ?")
                        params.append(ios_group_event)
                    if ios_message_type is not None and hit["ios_message_type"] is None:
                        updates.append("ios_message_type = ?")
                        params.append(ios_message_type)
                    if not hit["media_sha256"] and media_sha256:
                        updates.append("media_sha256 = ?")
                        params.append(media_sha256)
                    if not hit["reply_preview"] and reply_preview:
                        updates.append("reply_preview = ?")
                        params.append(reply_preview)
                    if reactions and hit["reactions_json"] == "[]":
                        updates.append("reactions_json = ?")
                        params.append(json.dumps(reactions, ensure_ascii=False))
                    effective_group = bool(is_group) if is_group is not None else norm_jid.endswith("@g.us")
                    old_sn = str(hit["sender_name"] or "")
                    if _needs_sender_name_repair(
                        old_sn,
                        sender_name,
                        chat_title=chat_title,
                        is_group=effective_group,
                    ):
                        updates.append("sender_name = ?")
                        params.append(sender_name)
                    if updates:
                        if sync_pushed_at is None:
                            updates.append("sync_pushed_at = NULL")
                        params.append(hit["id"])
                        self._conn.execute(
                            f"UPDATE messages SET {', '.join(updates)} WHERE id = ?",
                            params,
                        )
                        self._maybe_commit()
                    return InsertResult(inserted=False, message_id=int(hit["id"]))

            # Check cross-source fingerprint collision
            # Preserve existing fingerprints for cross-source matches. In groups,
            # two people often send the same reply within a single minute.
            fp = compute_fingerprint(
                chat_jid=norm_jid,
                from_me=from_me,
                timestamp=timestamp,
                body=body,
                message_type=message_type,
                media_sha256=media_sha256,
                media_caption=media_caption,
            )
            lookup = (
                "SELECT id, external_id, media_sha256, sender_name, sender_jid, ios_group_event, ios_message_type "
                "FROM messages WHERE chat_id = ? AND fingerprint = ?"
            )
            hit_fp = self._conn.execute(lookup, (chat_id, fp)).fetchone()
            if hit_fp and not from_me and (is_group or norm_jid.endswith("@g.us")):
                old_name = hit_fp["sender_name"].strip().casefold()
                new_name = sender_name.strip().casefold()
                if sender_jid and hit_fp["sender_jid"]:
                    identity = normalize_jid(sender_jid)
                    different = identity != normalize_jid(hit_fp["sender_jid"])
                else:
                    identity = new_name
                    different = old_name and new_name and old_name != new_name and not _needs_sender_name_repair(
                        hit_fp["sender_name"], sender_name, chat_title=chat_title, is_group=True
                    )
                if different:
                    fp = hashlib.sha256(f"{fp}|sender|{identity}".encode()).hexdigest()
                    hit_fp = self._conn.execute(lookup, (chat_id, fp)).fetchone()
            if hit_fp and ext_id and hit_fp["external_id"]:
                # The exact ID lookup above missed, so these are distinct stanzas.
                fp = hashlib.sha256(f"{fp}|stanza|{ext_id}".encode()).hexdigest()
                hit_fp = None
            if hit_fp:
                if insert_only:
                    return InsertResult(inserted=False, message_id=int(hit_fp["id"]))
                updates = []
                params = []
                if ios_group_event is not None and hit_fp["ios_group_event"] is None:
                    updates.append("ios_group_event = ?")
                    params.append(ios_group_event)
                if ios_message_type is not None and hit_fp["ios_message_type"] is None:
                    updates.append("ios_message_type = ?")
                    params.append(ios_message_type)
                if not hit_fp["external_id"] and ext_id:
                    updates.append("external_id = ?")
                    params.append(ext_id)
                if not hit_fp["media_sha256"] and media_sha256:
                    updates.append("media_sha256 = ?")
                    params.append(media_sha256)
                effective_group = bool(is_group) if is_group is not None else norm_jid.endswith("@g.us")
                old_fp_sn = str(hit_fp["sender_name"] or "")
                if _needs_sender_name_repair(
                    old_fp_sn,
                    sender_name,
                    chat_title=chat_title,
                    is_group=effective_group,
                ):
                    updates.append("sender_name = ?")
                    params.append(sender_name)
                if updates:
                    if sync_pushed_at is None:
                        updates.append("sync_pushed_at = NULL")
                    params.append(hit_fp["id"])
                    self._conn.execute(
                        f"UPDATE messages SET {', '.join(updates)} WHERE id = ?",
                        params,
                    )
                    self._maybe_commit()
                return InsertResult(inserted=False, message_id=int(hit_fp["id"]))

            cur = self._conn.execute(
                """
                INSERT INTO messages(
                    chat_id, external_id, fingerprint, sender_jid, sender_name,
                    from_me, timestamp, body, message_type, reply_to_external_id,
                    reply_preview, media_sha256, media_caption, reactions_json,
                    source, sync_pushed_at, created_at, ios_group_event, ios_message_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    ext_id,
                    fp,
                    sender_jid or "",
                    sender_name or ("You" if from_me else ""),
                    int(bool(from_me)),
                    float(timestamp),
                    body or "",
                    message_type or "text",
                    reply_to_external_id,
                    reply_preview or "",
                    media_sha256,
                    media_caption or "",
                    json.dumps(reactions, ensure_ascii=False) if reactions else "[]",
                    source or "local",
                    sync_pushed_at,
                    time.time(),
                    ios_group_event,
                    ios_message_type,
                ),
            )
            msg_id = int(cur.lastrowid)
            if refresh_chat_stats:
                self._refresh_chat_stats_unlocked(chat_id)
            self._maybe_commit()
            return InsertResult(inserted=True, message_id=msg_id)

    def refresh_all_chat_stats(self) -> None:
        with self._lock:
            rows = self._conn.execute("SELECT id FROM chats").fetchall()
            for r in rows:
                self._refresh_chat_stats_unlocked(int(r["id"]))
            self._conn.commit()

    def refresh_imported_chat_stats(self, chat_ids: Iterable[int]) -> None:
        """Repair counts even after a partial import, leaving other chats untouched."""
        with self._lock:
            for chat_id in chat_ids:
                self._refresh_chat_stats_unlocked(chat_id, changed_only=True)
            self._maybe_commit()

    def _refresh_chat_stats_unlocked(self, chat_id: int, *, changed_only: bool = False) -> None:
        count_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        last_row = self._conn.execute(
            "SELECT timestamp, body, message_type, media_caption FROM messages "
            "WHERE chat_id = ? ORDER BY timestamp DESC, id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        cnt = int(count_row["cnt"]) if count_row else 0
        if last_row:
            last_ts = float(last_row["timestamp"])
            preview = (last_row["body"] or last_row["media_caption"] or "").strip()
            if not preview:
                mtype = (last_row["message_type"] or "media").capitalize()
                preview = f"[{mtype}]"
            preview = WHITESPACE_RE.sub(" ", preview)[:120]
        else:
            last_ts = 0.0
            preview = ""
        sql = (
            "UPDATE chats SET message_count = ?, last_message_ts = ?, last_message_preview = ?, updated_at = ? "
            "WHERE id = ?"
        )
        values = (cnt, last_ts, preview, time.time(), chat_id)
        if changed_only:
            sql += " AND (message_count != ? OR last_message_ts != ? OR last_message_preview != ?)"
            values += (cnt, last_ts, preview)
        self._conn.execute(sql, values)

    # ── Queries & Search ──────────────────────────────────────────────────

    def list_chats(
        self,
        *,
        search: str = "",
        kind: str = "all",
        limit: Optional[int] = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if term := search.strip():
            # The chat filter accepts literal text, including SQL LIKE wildcards.
            escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            clauses.append(
                "(title LIKE ? ESCAPE '!' OR jid LIKE ? ESCAPE '!' OR last_message_preview LIKE ? ESCAPE '!')"
            )
            like = f"%{escaped}%"
            params.extend([like, like, like])
        if kind == "groups":
            clauses.append("is_group = 1")
        elif kind == "direct":
            clauses.append("is_group = 0")
        sql = (
            f"SELECT * FROM chats WHERE {' AND '.join(clauses)} "
            "ORDER BY pinned DESC, last_message_ts DESC, id DESC LIMIT ?"
        )
        params.append(-1 if limit is None else max(1, min(int(limit), 100000)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def get_chat_by_jid(self, jid: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM chats WHERE jid = ?", (normalize_jid(jid),)).fetchone()
            return dict(row) if row else None

    def get_chat(self, chat_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
            return dict(row) if row else None

    def display_senders(self, messages: list[dict[str, Any]]) -> None:
        """Repair local UI labels only. Never leak other chats into scoped exports."""
        for message in messages:
            if message.get("message_type") == "system":
                message["system_event"] = event_label(message)
        affected = [m for m in messages if not m.get("from_me") and
                    ((str(m.get("sender_name") or "").startswith(("+", "C", "I", "E")) and
                      is_garbled_base64_name(m.get("sender_name"))) or
                     _BARE_NUMERIC_SENDER_RE.fullmatch(m.get("sender_name") or ""))]
        if not affected:
            return
        with self._lock:
            if self._display_names is None:
                names: dict[str, set[str]] = {}
                for jid, name in self._conn.execute("""
                    SELECT DISTINCT m.sender_jid, m.sender_name FROM messages m JOIN chats c ON c.id=m.chat_id
                    WHERE m.from_me=0 AND m.sender_jid!='' AND m.sender_name!='' AND m.sender_name!=c.title
                """):
                    if (jid.endswith(("@lid", "@s.whatsapp.net")) and not is_garbled_base64_name(name)
                            and any(c.isalpha() for c in name) and "@" not in name and name != "You"):
                        names.setdefault(jid, set()).add(name)
                resolved = {jid: next(iter(options)) for jid, options in names.items() if len(options) == 1}
                for jid, title in self._conn.execute("SELECT jid, title FROM chats WHERE is_group=0"):
                    if (jid.endswith(("@lid", "@s.whatsapp.net")) and title and title != jid
                            and not is_garbled_base64_name(title) and any(c.isalpha() for c in title)):
                        resolved[jid] = title
                self._display_names = resolved

            for m in affected:
                jid = m.get("sender_jid")
                if jid is None:
                    row = self._conn.execute("SELECT sender_jid FROM messages WHERE id=?", (m["id"],)).fetchone()
                    jid = row[0] if row else ""
                jid = jid or ""
                if jid in self._display_names:
                    m["sender_name"] = self._display_names[jid]
                elif is_garbled_base64_name(m["sender_name"]) or jid.endswith("@lid"):
                    suffix = jid.partition("@")[0][-5:]
                    m["sender_name"] = f"Member …{suffix}" if suffix.isdigit() else "Unknown sender"

    def get_chat_messages(
        self,
        chat_id: int,
        *,
        media_only: bool = False,
        message_type: str = "",
        date_from: Optional[float] = None,
        date_to: Optional[float] = None,
        limit: Optional[int] = 500,
        offset: int = 0,
        before: Optional[tuple[float, int]] = None,
        after: Optional[tuple[float, int]] = None,
        newest_first: bool = False,
        scoped_export: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["m.chat_id = ?"]
        params: list[Any] = [int(chat_id)]
        if media_only:
            clauses.append("m.media_sha256 IS NOT NULL")
        if message_type.strip():
            clauses.append("m.message_type = ?")
            params.append(message_type.strip().lower())
        if date_from is not None:
            clauses.append("m.timestamp >= ?")
            params.append(float(date_from))
        if date_to is not None:
            clauses.append("m.timestamp <= ?")
            params.append(float(date_to))

        if before is not None:
            clauses.append("(m.timestamp, m.id) < (?, ?)")
            params.extend(before)
        if after is not None:
            clauses.append("(m.timestamp, m.id) > (?, ?)")
            params.extend(after)
        direction = "DESC" if newest_first else "ASC"
        sql = f"""
            SELECT m.*,
                   md.ext AS media_ext,
                   md.mime_type AS media_mime_type,
                   md.size_bytes AS media_size_bytes,
                   md.original_name AS media_original_name,
                   md.rel_path AS media_rel_path,
                   me.kind AS enrich_kind,
                   me.status AS enrich_status,
                   me.summary AS enrich_summary,
                   me.transcript AS enrich_transcript,
                   me.extracted_text AS enrich_extracted_text
            FROM messages m
            LEFT JOIN media md ON md.sha256 = m.media_sha256
            LEFT JOIN media_enrichments me ON me.sha256 = m.media_sha256
            WHERE {' AND '.join(clauses)}
            ORDER BY m.timestamp {direction}, m.id {direction}
            LIMIT ? OFFSET ?
        """
        params.extend([-1 if limit is None else max(1, min(int(limit), 2000000)), max(0, int(offset))])
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            chat = self.get_chat(chat_id) if scoped_export else None
            out = []
            for r in rows:
                d = dict(r)
                if scoped_export and d["media_sha256"]:
                    name = confirmed_name(d["media_original_name"], chat["jid"] if chat else "", d)
                    d["media_original_name"] = name or f"{d['media_sha256']}.{d['media_ext']}"
                    d["media_mime_type"] = base_media_type(d["media_mime_type"])
                if d.get("enrich_status"):
                    d["media_ai_text"] = format_media_ai_text({
                        "kind": d.get("enrich_kind"),
                        "status": d.get("enrich_status"),
                        "summary": d.get("enrich_summary"),
                        "transcript": d.get("enrich_transcript"),
                        "extracted_text": d.get("enrich_extracted_text"),
                    })
                else:
                    d["media_ai_text"] = ""
                for k in ("enrich_kind", "enrich_status", "enrich_summary", "enrich_transcript", "enrich_extracted_text"):
                    d.pop(k, None)
                try:
                    d["reactions"] = json.loads(d.get("reactions_json") or "[]")
                except json.JSONDecodeError:
                    d["reactions"] = []
                out.append(d)
            return out

    @contextmanager
    def _archive_reader(self, allowed_chat_ids: Optional[Iterable[int]]) -> Iterator[sqlite3.Connection]:
        """Pin a committed revision and an explicit set of eligible chats."""
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            conn.execute("CREATE TEMP TABLE selected_chats(id INTEGER PRIMARY KEY)")
            if allowed_chat_ids is None:
                conn.execute("INSERT INTO selected_chats SELECT id FROM chats")
            else:
                # Keep the query below SQLite's parameter limit even on very large vaults.
                conn.executemany(
                    "INSERT OR IGNORE INTO selected_chats VALUES (?)",
                    ((int(cid),) for cid in allowed_chat_ids),
                )
            yield conn

    def selected_originals(self):
        """Include previously queued folder copies when switching to direct uploads."""
        with self._archive_reader(self.get_effective_sync_chat_ids()) as conn:
            return [dict(row) for row in conn.execute("""
                SELECT sha256, rel_path FROM media WHERE sha256 IN (
                    SELECT m.media_sha256 FROM messages m
                    JOIN selected_chats sc ON sc.id = m.chat_id
                    WHERE m.media_sha256 IS NOT NULL
                )
            """)]

    def archive_media_size(self, chat_ids: Iterable[int]) -> dict[str, int]:
        """Estimate unique originals from metadata without opening attachments."""
        with self._archive_reader(chat_ids) as conn:
            return dict(conn.execute("""
                SELECT COUNT(*) AS media_files, COALESCE(SUM(size_bytes), 0) AS media_bytes
                FROM media WHERE sha256 IN (
                    SELECT m.media_sha256 FROM messages m
                    JOIN selected_chats sc ON sc.id = m.chat_id
                    WHERE m.media_sha256 IS NOT NULL
                )
            """).fetchone())

    @contextmanager
    def archive_snapshot(
        self, allowed_chat_ids: Optional[Iterable[int]] = None
    ) -> Iterator[tuple[list[dict[str, Any]], Iterator[dict[str, Any]]]]:
        """Read chat metadata, messages, replies and enrichments at one committed WAL revision.

        Consume the message iterator within the context. The separate connection
        leaves imports free to commit and never sees a partially written batch.
        """
        with self.archive_queries(allowed_chat_ids) as (chats, query):
            with closing(query()) as messages:
                yield chats, messages

    @contextmanager
    def archive_queries(self, allowed_chat_ids: Optional[Iterable[int]], *, revisions=None):
        """Repeat a range or media query on the same committed revision as the input scan."""
        with self._archive_reader(allowed_chat_ids) as conn:
            chats = [dict(row) for row in conn.execute("""
                SELECT c.id, c.title, c.jid, c.is_group, c.message_count
                FROM chats c JOIN selected_chats sc ON sc.id = c.id
                ORDER BY c.pinned DESC, c.last_message_ts DESC, c.id DESC
            """)]
            if revisions is not None:
                for cid, month, revision in conn.execute(
                    "SELECT v.chat_id,v.month,v.revision FROM archive_versions v JOIN selected_chats s ON v.chat_id=s.id"
                ):
                    revisions.setdefault(month, {})[str(cid)] = revision
            jids = {c["id"]: c["jid"] for c in chats}
            message_sql = """
                SELECT m.id, m.chat_id, m.timestamp, m.external_id, m.sender_name, m.source,
                       m.from_me, m.body, m.media_caption, m.message_type, m.ios_group_event, m.ios_message_type,
                       m.reply_preview, m.reactions_json, m.media_sha256,
                       parent.sender_name AS reply_sender, parent.from_me AS reply_from_me,
                       md.rel_path AS media_rel_path, md.mime_type AS media_mime_type, md.size_bytes AS media_size_bytes,
                       md.original_name AS media_original_name,
                       me.kind, me.status, me.summary, me.transcript, me.extracted_text
                FROM messages m
                JOIN selected_chats sc ON sc.id = m.chat_id
                LEFT JOIN messages parent ON parent.chat_id = m.chat_id
                    AND parent.external_id = m.reply_to_external_id
                LEFT JOIN media md ON md.sha256 = m.media_sha256
                LEFT JOIN media_enrichments me ON me.sha256 = m.media_sha256
            """

            def read_messages(
                *, bounds: tuple[float, float] | None = None, media_chats: set[int] | None = None,
            ) -> Iterator[dict[str, Any]]:
                sql = message_sql
                if media_chats is not None:
                    conn.execute("CREATE TEMP TABLE IF NOT EXISTS media_chats(id INTEGER PRIMARY KEY)")
                    conn.execute("DELETE FROM temp.media_chats")
                    conn.executemany("INSERT INTO temp.media_chats VALUES (?)", ((cid,) for cid in media_chats))
                    sql += " WHERE m.chat_id IN (SELECT id FROM temp.media_chats) AND m.media_sha256 IS NOT NULL"
                elif bounds is not None:
                    sql += " WHERE m.timestamp BETWEEN ? AND ?"
                sql += " ORDER BY m.timestamp, m.id"
                with closing(conn.execute(sql, bounds or ())) as rows:
                    # sqlite3.Row does a linear column-name search for each
                    # dict key. Project wide archive rows in one pass instead.
                    names = tuple(field[0] for field in rows.description)
                    rows.row_factory = None
                    for record in rows:
                        row = dict(zip(names, record))
                        if row["media_sha256"]:
                            original = row["media_original_name"] or ""
                            if allowed_chat_ids is None:
                                row["media_original_name"] = basename(original)
                            else:
                                row["media_mime_type"] = base_media_type(row["media_mime_type"])
                                row["media_original_name"] = confirmed_name(
                                    original, jids[row["chat_id"]], row
                                ) or ""
                        yield row

            def chat_times(cid):
                for row in conn.execute("SELECT timestamp FROM messages WHERE chat_id=?", (cid,)):
                    yield row[0]

            read_messages.chat_times = chat_times
            yield chats, read_messages

    def iter_archive_messages(self, chat_ids: Iterable[int]) -> Iterator[dict[str, Any]]:
        """Stream only messages for callers that don't need chat metadata."""
        with self.archive_snapshot(chat_ids) as (_, messages):
            yield from messages

    def _message_key(self, chat_id: Optional[int], message_id: int) -> tuple[float, int]:
        row = self._conn.execute(
            "SELECT timestamp, chat_id FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if not row or (chat_id is not None and row["chat_id"] != chat_id):
            raise ValueError("Message not found in this conversation.")
        return row["timestamp"], message_id

    def timeline_page(
        self,
        chat_id: int,
        *,
        media_only: bool = False,
        position: str = "latest",
        anchor: Optional[int] = None,
        date_from: Optional[float] = None,
        limit: int = 100,
        include_jumps: bool = False,
    ) -> dict[str, Any]:
        """Seek on (timestamp, id) so ties and newly imported rows don't shift pages."""
        limit = max(1, min(500, limit))

        def read(**kwargs):
            return self.get_chat_messages(chat_id, media_only=media_only, **kwargs)

        with self._lock:
            if position in ("older", "newer", "around"):
                if not anchor or anchor > 2**63 - 1:
                    raise ValueError("A valid message ID is required.")
                key = self._message_key(chat_id, anchor)
            if position == "latest":
                page = read(limit=limit, newest_first=True)[::-1]
            elif position == "older":
                page = read(limit=limit, before=key, newest_first=True)[::-1]
            elif position == "newer":
                page = read(limit=limit, after=key)
            elif position == "around":
                left = read(limit=limit // 2, before=key, newest_first=True)[::-1] if limit > 1 else []
                right = read(limit=limit - len(left), after=(key[0], key[1] - 1))
                if not right or right[0]["id"] != anchor:
                    raise ValueError("Message is outside the current filter.")
                page = left + right
            elif position == "date" and date_from is not None:
                page = read(limit=limit, date_from=date_from)
            elif position == "first":
                page = read(limit=limit)
            else:
                raise ValueError("Invalid timeline position.")

            def has_more(edge, operator):
                media = "AND media_sha256 IS NOT NULL" if media_only else ""
                return self._conn.execute(
                    f"SELECT 1 FROM messages WHERE chat_id = ? {media} "
                    f"AND (timestamp, id) {operator} (?, ?) LIMIT 1",
                    (chat_id, edge["timestamp"], edge["id"]),
                ).fetchone() is not None

            self.display_senders(page)
            result = {
                "messages": page,
                "has_older": bool(page) and has_more(page[0], "<"),
                "has_newer": bool(page) and has_more(page[-1], ">"),
            }
            if include_jumps and page and (result["has_older"] or result["has_newer"]):
                # A compact whole-conversation scrollbar for long threads. Seek
                # to an actual ID even if hundreds of timestamps are identical.
                media = "AND media_sha256 IS NOT NULL" if media_only else ""
                marks = self._conn.execute(f"""
                    SELECT id, timestamp FROM (
                        SELECT id, timestamp, row_number() OVER (ORDER BY timestamp, id) AS n
                        FROM messages WHERE chat_id=? {media}
                    ) WHERE n % 25 = 1 ORDER BY n
                """, (chat_id,)).fetchall()
                if len(marks) > 20:
                    end = self._conn.execute(f"""
                        SELECT id, timestamp FROM messages WHERE chat_id=? {media}
                        ORDER BY timestamp DESC, id DESC LIMIT 1
                    """, (chat_id,)).fetchone()
                    if end["id"] != marks[-1]["id"]:
                        marks.append(end)
                    result["jumps"] = [tuple(mark) for mark in marks]
            return result

    def search_messages(
        self,
        query: str,
        *,
        chat_id: Optional[int] = None,
        media_only: bool = False,
        limit: int = 80,
        before_id: Optional[int] = None,
        preview: bool = False,
    ) -> list[dict[str, Any]]:
        terms = search_terms(query)
        if not terms:
            return []
        with self._lock:
            before = None
            if before_id is not None:
                if not 0 < before_id <= 2**63 - 1:
                    raise ValueError("Invalid search cursor.")
                before = self._message_key(chat_id, before_id)
            results = search_rows(
                self._conn, terms, chat_id=chat_id, media_only=media_only, before=before,
                limit=max(1, min(int(limit), 300)), preview=preview,
            )
        if preview:
            self.display_senders(results)
            return results

        for d in results:
            ai_text = (
                format_media_ai_text({
                    "kind": d.get("enrich_kind"),
                    "status": d.get("enrich_status"),
                    "summary": d.get("enrich_summary"),
                    "transcript": d.get("enrich_transcript"),
                    "extracted_text": d.get("enrich_extracted_text"),
                })
                if d.get("enrich_status")
                else ""
            )
            d["media_ai_text"] = ai_text
            for k in ("enrich_kind", "enrich_status", "enrich_summary", "enrich_transcript", "enrich_extracted_text"):
                d.pop(k, None)
            try:
                d["reactions"] = json.loads(d.get("reactions_json") or "[]")
            except json.JSONDecodeError:
                d["reactions"] = []
        return results

    # ── Sync Runs & Stats ─────────────────────────────────────────────────

    def record_sync_run(
        self,
        *,
        source: str,
        status: str = "completed",
        started_at: Optional[float] = None,
        finished_at: Optional[float] = None,
        messages_added: int = 0,
        messages_skipped: int = 0,
        media_added: int = 0,
        media_deduped: int = 0,
        kept_bytes: int = 0,
        discarded_files: int = 0,
        detail: str = "",
    ) -> int:
        now = time.time()
        with self._lock:
            self._display_names = None
            cur = self._conn.execute(
                """
                INSERT INTO sync_runs(
                    source, status, started_at, finished_at, messages_added,
                    messages_skipped, media_added, media_deduped, kept_bytes,
                    discarded_files, detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    status,
                    started_at or now,
                    finished_at or now,
                    int(messages_added),
                    int(messages_skipped),
                    int(media_added),
                    int(media_deduped),
                    int(kept_bytes),
                    int(discarded_files),
                    detail,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def calendar_month(self, month: str = "") -> dict[str, Any]:
        """Aggregate only the requested month, using local civil day boundaries."""
        with self._lock:
            if not month:
                latest = self._conn.execute(
                    "SELECT MAX(timestamp) FROM messages WHERE timestamp >= ? AND timestamp < ?",
                    (datetime(1971, 1, 1).timestamp(), datetime(2101, 1, 1).timestamp()),
                ).fetchone()[0]
                month = datetime.fromtimestamp(latest or time.time()).strftime("%Y-%m")
            first = self._calendar_date(month + "-01")
            days = []
            current = first
            # Separate indexed ranges avoid a full archive scan and handle DST.
            while current.month == first.month:
                tomorrow = current + timedelta(days=1)
                row = self._conn.execute(
                    """SELECT COUNT(*) AS total, COUNT(media_sha256) AS media
                       FROM messages WHERE timestamp >= ? AND timestamp < ?""",
                    (current.timestamp(), tomorrow.timestamp()),
                ).fetchone()
                days.append({"date": current.date().isoformat(), **dict(row)})
                current = tomorrow
            return {"month": month, "days": days}

    @staticmethod
    def _calendar_date(value: str) -> datetime:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Expected a date in YYYY-MM-DD format")
        day = datetime.fromisoformat(value)
        if not 1971 <= day.year <= 2100:
            raise ValueError("Choose a year from 1971 through 2100")
        return day

    def calendar_day(self, date: str, *, after: int = 0, media_only: bool = False) -> dict[str, Any]:
        """Page across chats in stable chronological order, even for tied timestamps."""
        day = self._calendar_date(date)
        start, end = day.timestamp(), (day + timedelta(days=1)).timestamp()
        if not 0 <= after < 2**63:
            raise ValueError("Invalid message cursor")
        conditions = ["m.timestamp >= ?", "m.timestamp < ?"]
        params = [start, end]
        if media_only:
            conditions.append("m.media_sha256 IS NOT NULL")
        with self._lock:
            if after:
                anchor = self._conn.execute(
                    "SELECT timestamp FROM messages WHERE id = ? AND timestamp >= ? AND timestamp < ?",
                    (after, start, end),
                ).fetchone()
                if not anchor:
                    raise ValueError("Message cursor is outside this day")
                conditions.append("(m.timestamp, m.id) > (?, ?)")
                params.extend([anchor[0], after])
            rows = self._conn.execute(
                f"""SELECT m.id, m.timestamp, m.body, m.from_me, m.sender_name, m.media_caption,
                           m.media_sha256, m.message_type, c.title AS chat_title, md.ext AS media_ext
                    FROM messages m JOIN chats c ON c.id = m.chat_id
                    LEFT JOIN media md ON md.sha256 = m.media_sha256
                    WHERE {' AND '.join(conditions)}
                    ORDER BY m.timestamp, m.id LIMIT 51""",
                params,
            ).fetchall()
        messages = [dict(row) for row in rows[:50]]
        self.display_senders(messages)
        return {"messages": messages, "has_more": len(rows) > 50}

    def list_sync_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 100)),)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            chats_cnt = int(self._conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0])
            groups_cnt = int(
                self._conn.execute("SELECT COUNT(*) FROM chats WHERE is_group = 1").fetchone()[0]
            )
            msgs_cnt = int(self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            media_cnt = int(self._conn.execute("SELECT COUNT(*) FROM media").fetchone()[0])
            media_bytes = int(
                self._conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM media").fetchone()[0]
            )
            unpushed_cnt = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE sync_pushed_at IS NULL"
                ).fetchone()[0]
            )
            bundles_cnt = int(
                self._conn.execute("SELECT COUNT(*) FROM synced_bundles").fetchone()[0]
            )
            last_run = self._conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
            return {
                "chats_count": chats_cnt,
                "groups_count": groups_cnt,
                "direct_count": chats_cnt - groups_cnt,
                "messages_count": msgs_cnt,
                "media_count": media_cnt,
                "media_bytes": media_bytes,
                "db_bytes": db_bytes,
                "total_bytes": db_bytes + media_bytes,
                "unpushed_messages": unpushed_cnt,
                "applied_bundles": bundles_cnt,
                "last_backup_ts": float(last_run["finished_at"]) if last_run and last_run["finished_at"] else None,
                "last_backup_source": last_run["source"] if last_run else None,
                "last_backup_status": last_run["status"] if last_run else None,
            }

    # ── Multi-PC Sync Helpers ─────────────────────────────────────────────

    def get_applied_bundle_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT bundle_id FROM synced_bundles").fetchall()
            return {r["bundle_id"] for r in rows}

    def record_bundle(
        self,
        *,
        bundle_id: str,
        machine_id: str,
        direction: str,
        chats_count: int,
        messages_count: int,
        media_count: int,
        pushed_message_ids: Optional[list[int]] = None,
        pushed_messages: Optional[list[dict[str, Any]]] = None,
        pushed_enrichments: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        """Record a published bundle and its local sync markers as one SQLite change."""
        now = time.time()
        with self._savepoint():
            if pushed_messages is not None:
                # Local reimport can repair a message while its old version is
                # being copied. Compare the fields insert_message can repair so
                # a newer revision stays pending for the next bundle.
                self._conn.executemany(
                    """UPDATE messages SET sync_pushed_at = ?
                       WHERE id = ? AND sync_pushed_at IS NULL
                         AND external_id IS ? AND media_sha256 IS ? AND sender_name = ?
                         AND reply_preview IS ? AND reactions_json = ? AND ios_group_event IS ?
                         AND ios_message_type IS ?""",
                    (
                        (now, mid, msg["external_id"], msg["media_sha256"], msg["sender_name"],
                         msg["reply_preview"], json.dumps(msg["reactions"], ensure_ascii=False)
                         if msg["reactions"] else "[]", msg.get("ios_group_event"), msg.get("ios_message_type"))
                        for mid, msg in zip(pushed_message_ids or [], pushed_messages, strict=True)
                    ),
                )
            elif pushed_message_ids:
                self._mark_messages_pushed_unlocked(pushed_message_ids, now)
            if pushed_enrichments:
                # Enrichment can finish again while the bundle is being copied.
                # Only acknowledge the exact revision included in the published file.
                self._conn.executemany(
                    """UPDATE media_enrichments SET sync_pushed_at = :pushed_at
                       WHERE sha256 = :sha256 AND sync_pushed_at IS NULL
                         AND updated_at = :updated_at AND kind = :kind AND status = :status
                         AND summary = :summary AND transcript = :transcript
                         AND extracted_text = :extracted_text AND provider = :provider AND model = :model""",
                    (dict(row, pushed_at=now) for row in pushed_enrichments),
                )
            self._conn.execute(
                """
                INSERT OR REPLACE INTO synced_bundles(
                    bundle_id, machine_id, direction, applied_at,
                    chats_count, messages_count, media_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bundle_id,
                    machine_id,
                    direction,
                    now,
                    int(chats_count),
                    int(messages_count),
                    int(media_count),
                ),
            )

    # ── Work-Chats-Only Sync Filter (Allowlist) ──────────────────────────

    def _parse_patterns(self, raw: str) -> list[str]:
        try:
            items = json.loads(raw or "[]")
        except json.JSONDecodeError:
            items = []
        if not isinstance(items, list):
            return []
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in items:
            s = str(item or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                cleaned.append(s)
        return cleaned

    @staticmethod
    def _matches_chat_name(chat: sqlite3.Row, patterns: list[str]) -> bool:
        title = (chat["title"] or "").lower()
        if title == chat["jid"].split("@", 1)[0] and title.isdecimal():
            return False  # an unnamed phone number is not a work keyword
        return any(pattern in title for pattern in patterns)

    def is_media_in_sync_scope(self, sha256: str) -> bool:
        """Recheck a queued attachment against the current privacy selection."""
        with self._lock:
            mode = self.get_setting("sync_filter_mode").strip().lower()
            if mode not in ("selected", "all"):
                return False
            all_chats = mode == "all"
            patterns = [p.lower() for p in self._parse_patterns(self.get_setting("sync_filter_patterns", "[]"))]
            rows = self._conn.execute(
                "SELECT c.jid, c.title, c.sync_enabled FROM messages m "
                "JOIN chats c ON c.id = m.chat_id WHERE m.media_sha256 = ?", (sha256,)
            )
            return any(all_chats or row["sync_enabled"] or self._matches_chat_name(row, patterns) for row in rows)

    def get_sync_filter(self) -> dict[str, Any]:
        """Return the current Work-Chats-Only sync allowlist configuration and resolved chat IDs."""
        with self._lock:
            mode_raw = self.get_setting("sync_filter_mode").strip().lower()
            valid = mode_raw in ("all", "selected")
            # An unreadable previous selection must not enable every chat.
            mode = "all" if mode_raw == "all" else "selected"
            patterns = self._parse_patterns(self.get_setting("sync_filter_patterns", "[]")) if valid else []
            low_patterns = [p.lower() for p in patterns]

            rows = self._conn.execute(
                "SELECT id, jid, title, sync_enabled FROM chats ORDER BY id ASC"
            ).fetchall()

            allowed_ids: list[int] = []
            matched_by_pattern: list[int] = []
            effective_ids: list[int] = []

            for r in rows:
                cid = int(r["id"])
                checked = valid and bool(r["sync_enabled"])
                if checked:
                    allowed_ids.append(cid)
                pat_hit = self._matches_chat_name(r, low_patterns)
                if pat_hit:
                    matched_by_pattern.append(cid)
                if mode == "all" or checked or pat_hit:
                    effective_ids.append(cid)

            return {
                "mode": mode,
                "needs_review": not valid,
                "allowed_chat_ids": allowed_ids,
                "name_patterns": patterns,
                "matched_by_pattern_ids": matched_by_pattern,
                "effective_chat_ids": effective_ids,
                "total_chats": len(rows),
                "synced_chats_count": len(effective_ids),
            }

    def get_effective_sync_chat_ids(self) -> Optional[set[int]]:
        """Return None when mode=='all', or the exact set of allowed chat IDs when mode=='selected'."""
        sf = self.get_sync_filter()
        if sf["mode"] != "selected":
            return None
        return set(int(cid) for cid in sf["effective_chat_ids"])

    @staticmethod
    def _cleanup_key(folder: Path) -> str:
        # Configured paths are canonical. Avoid resolving a disconnected drive
        # and keep independent retries when switching between shared folders.
        path = os.path.normcase(os.path.abspath(folder))
        return "ai_cleanup_pending_" + hashlib.sha256(os.fsencode(path)).hexdigest()

    def pending_archive_cleanup(self, folder: Path) -> str:
        return self.get_setting(self._cleanup_key(folder))

    def finish_archive_cleanup(self, folder: Path, token: str) -> None:
        with self._lock:
            # A later scope change can supersede an in-progress refresh.
            self._conn.execute("DELETE FROM settings WHERE key = ? AND value = ?",
                               (self._cleanup_key(folder), token))
            self._conn.commit()

    @contextmanager
    def _privacy_change(self):
        """Commit privacy settings and their retry marker as one operation."""
        with self._lock:
            self._conn.execute("SAVEPOINT privacy_scope")
            try:
                yield
                if self.get_setting("compact_archive_folder"):
                    self._conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('compact_pending','1')")
                folder = self.get_setting("sync_folder").strip()
                if folder and self.get_setting("readable_id"):
                    self._conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('readable_pending','1')")
                if folder and not self.get_setting("sync_v2_id"):
                    self._conn.execute(
                        "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                        (self._cleanup_key(Path(folder)), uuid.uuid4().hex),
                    )
            except Exception:
                self._conn.execute("ROLLBACK TO privacy_scope")
                raise
            finally:
                self._conn.execute("RELEASE privacy_scope")
            self._conn.commit()

    def set_sync_filter(
        self,
        *,
        mode: Optional[str] = None,
        allowed_chat_ids: Optional[Iterable[int]] = None,
        name_patterns: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        """Update sync allowlist mode, explicitly checked chats, and optional keyword patterns."""
        settings = {}
        if mode is not None:
            clean_mode = str(mode).strip().lower()
            if clean_mode not in ("all", "selected"):
                raise ValueError("Sync filter mode must be 'all' or 'selected'.")
            settings["sync_filter_mode"] = clean_mode
        if name_patterns is not None:
            patterns = list(name_patterns)
            if any(not isinstance(p, str) for p in patterns):
                raise ValueError("Expected a list of keyword strings.")
            cleaned = self._parse_patterns(json.dumps(patterns))
            settings["sync_filter_patterns"] = json.dumps(cleaned, ensure_ascii=False)
        keep = None
        if allowed_chat_ids is not None:
            keep = list(allowed_chat_ids)
            if any(type(cid) is not int or not 0 < cid <= 2**63 - 1 for cid in keep):
                raise ValueError("Expected a list of positive integer chat IDs.")
        with self._lock:
            if keep is None and settings.get("sync_filter_mode") == "selected" and (
                self.get_setting("sync_filter_mode").strip().lower() != "selected"
            ):
                keep = []
            # A failed save must never partially broaden the previous scope.
            with self._privacy_change():
                self._conn.executemany(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", settings.items()
                )
                if keep is not None:
                    self._conn.execute("UPDATE chats SET sync_enabled = 0")
                    self._conn.executemany(
                        "UPDATE chats SET sync_enabled = 1 WHERE id = ?", ((cid,) for cid in keep)
                    )
            return self.get_sync_filter()

    def set_chat_sync_enabled(self, chat_id: int, enabled: bool) -> dict[str, Any]:
        with self._lock:
            with self._privacy_change():
                cur = self._conn.execute(
                    "UPDATE chats SET sync_enabled = ?, updated_at = ? WHERE id = ?",
                    (1 if enabled else 0, time.time(), int(chat_id)),
                )
                if cur.rowcount == 0:
                    raise FileNotFoundError(f"Chat {chat_id} not found.")
            return self.get_sync_filter()

    def count_unpushed_messages(self, allowed_chat_ids: Optional[Iterable[int]] = None) -> int:
        with self._lock:
            if allowed_chat_ids is None:
                return int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM messages WHERE sync_pushed_at IS NULL"
                    ).fetchone()[0]
                )
            ids = sorted({int(c) for c in allowed_chat_ids})
            if not ids:
                return 0
            total = 0
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                total += int(
                    self._conn.execute(
                        f"SELECT COUNT(*) FROM messages WHERE sync_pushed_at IS NULL AND chat_id IN ({placeholders})",
                        chunk,
                    ).fetchone()[0]
                )
            return total

    def get_unpushed_payload(
        self,
        *,
        allowed_chat_ids: Optional[Iterable[int]] = None,
    ) -> dict[str, Any]:
        """Collect unpushed messages (strictly filtered by allowed_chat_ids if given), with chats & media."""
        with self._lock:
            if allowed_chat_ids is None:
                msg_rows = self._conn.execute(
                    """
                    SELECT m.*, c.jid AS chat_jid, c.title AS chat_title,
                           c.is_group AS chat_is_group, c.pinned AS chat_pinned
                    FROM messages m
                    JOIN chats c ON c.id = m.chat_id
                    WHERE m.sync_pushed_at IS NULL
                    ORDER BY m.id ASC
                    """
                ).fetchall()
            else:
                ids = sorted({int(c) for c in allowed_chat_ids})
                if not ids:
                    return {"chats": [], "messages": [], "media": [], "message_ids": []}
                msg_rows = []
                for i in range(0, len(ids), 400):
                    chunk = ids[i : i + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    msg_rows.extend(
                        self._conn.execute(
                            f"""
                            SELECT m.*, c.jid AS chat_jid, c.title AS chat_title,
                                   c.is_group AS chat_is_group, c.pinned AS chat_pinned
                            FROM messages m
                            JOIN chats c ON c.id = m.chat_id
                            WHERE m.sync_pushed_at IS NULL AND m.chat_id IN ({placeholders})
                            ORDER BY m.id ASC
                            """,
                            chunk,
                        ).fetchall()
                    )
                msg_rows.sort(key=lambda r: int(r["id"]))
            if not msg_rows:
                return {"chats": [], "messages": [], "media": [], "message_ids": []}

            chats_map: dict[str, dict[str, Any]] = {}
            media_shas: set[str] = set()
            messages_out: list[dict[str, Any]] = []
            msg_ids: list[int] = []

            for r in msg_rows:
                msg_ids.append(int(r["id"]))
                cjid = r["chat_jid"]
                if cjid not in chats_map:
                    chats_map[cjid] = {
                        "jid": cjid,
                        "title": r["chat_title"],
                        "is_group": bool(r["chat_is_group"]),
                        "pinned": bool(r["chat_pinned"]),
                    }
                if r["media_sha256"]:
                    media_shas.add(r["media_sha256"])
                try:
                    reactions = json.loads(r["reactions_json"] or "[]")
                except json.JSONDecodeError:
                    reactions = []
                messages_out.append({
                    "chat_jid": cjid,
                    "chat_title": r["chat_title"],
                    "is_group": bool(r["chat_is_group"]),
                    "external_id": r["external_id"],
                    "sender_jid": r["sender_jid"],
                    "sender_name": r["sender_name"],
                    "from_me": bool(r["from_me"]),
                    "timestamp": float(r["timestamp"]),
                    "body": r["body"],
                    "message_type": r["message_type"],
                    "reply_to_external_id": r["reply_to_external_id"],
                    "reply_preview": r["reply_preview"],
                    "media_sha256": r["media_sha256"],
                    "media_caption": r["media_caption"],
                    "reactions": reactions,
                    "source": r["source"],
                    **({"ios_group_event": r["ios_group_event"]} if r["ios_group_event"] is not None else {}),
                    **({"ios_message_type": r["ios_message_type"]} if r["ios_message_type"] is not None else {}),
                })

            media_out: list[dict[str, Any]] = []
            shas = sorted(media_shas)
            for i in range(0, len(shas), 400):
                chunk = shas[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                media_out.extend(dict(row) for row in self._conn.execute(
                    f"SELECT * FROM media WHERE sha256 IN ({placeholders})", chunk
                ))
            if allowed_chat_ids is not None:
                # A blob may have been registered by an interrupted or duplicate
                # private import, even if only a selected chat now references it.
                by_sha = {record["sha256"]: record for record in media_out}
                names = {}
                for msg in messages_out:
                    sha = msg["media_sha256"]
                    if sha in by_sha and sha not in names:
                        name = confirmed_name(by_sha[sha]["original_name"], msg["chat_jid"], msg)
                        if name:
                            names[sha] = name
                for sha, record in by_sha.items():
                    record["original_name"] = names.get(sha) or f"{sha}.{record['ext']}"
                    record["mime_type"] = base_media_type(record["mime_type"])

            return {
                "chats": list(chats_map.values()),
                "messages": messages_out,
                "media": media_out,
                "message_ids": msg_ids,
            }

    def mark_messages_pushed(self, message_ids: Iterable[int], pushed_at: Optional[float] = None) -> None:
        ids = [int(i) for i in message_ids]
        if not ids:
            return
        with self._savepoint():
            self._mark_messages_pushed_unlocked(ids, pushed_at or time.time())

    def _mark_messages_pushed_unlocked(self, ids: list[int], ts: float) -> None:
        for i in range(0, len(ids), 400):
            chunk = ids[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            self._conn.execute(
                f"UPDATE messages SET sync_pushed_at = ? WHERE id IN ({placeholders})",
                [ts, *chunk],
            )

    def save_sync_destination(self, settings: dict[str, str]) -> None:
        """Switch destination and reset delivery receipts in one SQLite transaction."""
        with self._savepoint():
            self.reset_push_watermarks()
            self._conn.executemany(
                "INSERT INTO settings(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", settings.items()
            )

    def reset_push_watermarks(self) -> None:
        """Mark all local messages & enrichments unpushed (used when switching to a brand-new sync folder)."""
        with self._savepoint():
            self._conn.execute("UPDATE messages SET sync_pushed_at = NULL WHERE sync_pushed_at IS NOT NULL")
            self._conn.execute("UPDATE media_enrichments SET sync_pushed_at = NULL WHERE sync_pushed_at IS NOT NULL")
            self._conn.execute("DELETE FROM synced_bundles")

    # ── AI Media Enrichments (Voice Notes, Photos, Documents) ─────────────

    def upsert_media_enrichment(
        self,
        sha256: str,
        *,
        kind: str,
        status: str = "completed",
        summary: str = "",
        transcript: str = "",
        extracted_text: str = "",
        provider: str = "",
        model: str = "",
        updated_at: Optional[str] = None,
        error: str = "",
        sync_pushed_at: Optional[float] = None,
    ) -> dict[str, Any]:
        """Insert or update a SHA-256-cached media enrichment and sync its FTS5 entry."""
        from datetime import datetime, timezone

        ts_iso = updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO media_enrichments(
                    sha256, kind, status, summary, transcript, extracted_text,
                    provider, model, updated_at, error, sync_pushed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    kind = excluded.kind,
                    status = excluded.status,
                    summary = excluded.summary,
                    transcript = excluded.transcript,
                    extracted_text = excluded.extracted_text,
                    provider = excluded.provider,
                    model = excluded.model,
                    updated_at = excluded.updated_at,
                    error = excluded.error,
                    sync_pushed_at = excluded.sync_pushed_at
                """,
                (
                    sha256,
                    kind or "",
                    status or "completed",
                    summary or "",
                    transcript or "",
                    extracted_text or "",
                    provider or "",
                    model or "",
                    ts_iso,
                    error or "",
                    sync_pushed_at,
                ),
            )
            self._conn.execute("DELETE FROM media_enrichments_fts WHERE sha256 = ?", (sha256,))
            if (status or "").lower() == "completed" and (summary or transcript or extracted_text):
                self._conn.execute(
                    "INSERT INTO media_enrichments_fts(sha256, summary, transcript, extracted_text) "
                    "VALUES (?, ?, ?, ?)",
                    (sha256, summary or "", transcript or "", extracted_text or ""),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM media_enrichments WHERE sha256 = ?", (sha256,)
            ).fetchone()
            return dict(row) if row else {}

    def get_media_enrichment(self, sha256: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media_enrichments WHERE sha256 = ?", (sha256,)
            ).fetchone()
            return dict(row) if row else None

    def get_media_enrichments_map(
        self, shas: Optional[Iterable[str]] = None
    ) -> dict[str, dict[str, Any]]:
        with self._lock:
            if shas is None:
                rows = self._conn.execute("SELECT * FROM media_enrichments").fetchall()
                return {r["sha256"]: dict(r) for r in rows}
            sha_list = sorted({str(s) for s in shas if s})
            if not sha_list:
                return {}
            out: dict[str, dict[str, Any]] = {}
            for i in range(0, len(sha_list), 400):
                chunk = sha_list[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM media_enrichments WHERE sha256 IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    out[r["sha256"]] = dict(r)
            return out

    def list_enrichable_media(
        self, *, allowed_chat_ids: Optional[Iterable[int]] = None
    ) -> list[dict[str, Any]]:
        """List distinct stored media files referenced by messages (optionally filtered to allowed_chat_ids)."""
        with self._lock:
            if allowed_chat_ids is None:
                rows = self._conn.execute(
                    """
                    SELECT DISTINCT md.sha256, md.ext, md.mime_type, md.size_bytes,
                                    md.original_name, md.rel_path,
                                    me.status AS enrich_status, me.kind AS enrich_kind,
                                    me.error AS enrich_error, me.updated_at AS enrich_updated_at
                    FROM media md
                    JOIN messages m ON m.media_sha256 = md.sha256
                    LEFT JOIN media_enrichments me ON me.sha256 = md.sha256
                    ORDER BY md.created_at DESC
                    """
                ).fetchall()
            else:
                ids = sorted({int(c) for c in allowed_chat_ids})
                if not ids:
                    return []
                seen: dict[str, dict[str, Any]] = {}
                for i in range(0, len(ids), 400):
                    chunk = ids[i : i + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    sub = self._conn.execute(
                        f"""
                        SELECT DISTINCT md.sha256, md.ext, md.mime_type, md.size_bytes,
                                        md.original_name, md.rel_path,
                                        me.status AS enrich_status, me.kind AS enrich_kind,
                                        me.error AS enrich_error, me.updated_at AS enrich_updated_at
                        FROM media md
                        JOIN messages m ON m.media_sha256 = md.sha256
                        LEFT JOIN media_enrichments me ON me.sha256 = md.sha256
                        WHERE m.chat_id IN ({placeholders})
                        ORDER BY md.created_at DESC
                        """,
                        chunk,
                    ).fetchall()
                    for r in sub:
                        seen[r["sha256"]] = dict(r)
                rows = list(seen.values())

        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r) if not isinstance(r, dict) else r
            kind = classify_enrichment_kind(
                d.get("ext") or "", d.get("mime_type") or "", d.get("original_name") or ""
            )
            if kind:
                d["kind"] = kind
                out.append(d)
        return out

    def get_enrichment_counts(
        self, *, allowed_chat_ids: Optional[Iterable[int]] = None
    ) -> dict[str, dict[str, int]]:
        items = self.list_enrichable_media(allowed_chat_ids=allowed_chat_ids)
        counts = {
            "voice": {"total": 0, "enriched": 0, "pending": 0, "errors": 0},
            "image": {"total": 0, "enriched": 0, "pending": 0, "errors": 0},
            "document": {"total": 0, "enriched": 0, "pending": 0, "errors": 0},
        }
        for item in items:
            k = item["kind"]
            if k not in counts:
                continue
            counts[k]["total"] += 1
            st = (item.get("enrich_status") or "").lower()
            if st == "completed":
                counts[k]["enriched"] += 1
            elif st == "error":
                counts[k]["errors"] += 1
                counts[k]["pending"] += 1
            else:
                counts[k]["pending"] += 1
        return counts

    def get_unpushed_enrichments(
        self,
        *,
        allowed_chat_ids: Optional[Iterable[int]] = None,
        extra_shas: Optional[Iterable[str]] = None,
    ) -> list[dict[str, Any]]:
        """Collect completed media enrichments eligible for shared-folder sync (respecting Work-Chats-Only)."""
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            if allowed_chat_ids is None:
                rows = self._conn.execute(
                    """
                    SELECT DISTINCT me.*
                    FROM media_enrichments me
                    JOIN messages m ON m.media_sha256 = me.sha256
                    WHERE me.status = 'completed' AND me.sync_pushed_at IS NULL
                    """
                ).fetchall()
                for r in rows:
                    out[r["sha256"]] = dict(r)
            else:
                ids = sorted({int(c) for c in allowed_chat_ids})
                for i in range(0, len(ids), 400):
                    chunk = ids[i : i + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"""
                        SELECT DISTINCT me.*
                        FROM media_enrichments me
                        JOIN messages m ON m.media_sha256 = me.sha256
                        WHERE me.status = 'completed'
                          AND me.sync_pushed_at IS NULL
                          AND m.chat_id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for r in rows:
                        out[r["sha256"]] = dict(r)

            if extra_shas:
                sha_list = sorted({str(s) for s in extra_shas if s and str(s) not in out})
                for i in range(0, len(sha_list), 400):
                    chunk = sha_list[i : i + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT * FROM media_enrichments WHERE status = 'completed' AND sha256 IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for r in rows:
                        out[r["sha256"]] = dict(r)

            cleaned = []
            for rec in out.values():
                cleaned.append({
                    "sha256": rec["sha256"],
                    "kind": rec["kind"],
                    "status": rec["status"],
                    "summary": rec["summary"],
                    "transcript": rec["transcript"],
                    "extracted_text": rec["extracted_text"],
                    "provider": rec["provider"],
                    "model": rec["model"],
                    "updated_at": rec["updated_at"],
                })
            return cleaned

    def mark_enrichments_pushed(self, shas: Iterable[str], pushed_at: Optional[float] = None) -> None:
        sha_list = sorted({str(s) for s in shas if s})
        if not sha_list:
            return
        ts = pushed_at or time.time()
        with self._lock:
            for i in range(0, len(sha_list), 400):
                chunk = sha_list[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE media_enrichments SET sync_pushed_at = ? WHERE sha256 IN ({placeholders})",
                    [ts, *chunk],
                )
            self._conn.commit()

    # ── Backup & Integrity ────────────────────────────────────────────────

    def backup_to_file(self, dest_path: Path) -> None:
        """Create a consistent online SQLite snapshot (safe while WAL is active)."""
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_path.resolve() == self.db_path or (dest_path.exists() and dest_path.samefile(self.db_path)):
            raise ValueError("Choose a snapshot destination other than the live database.")
        # A backup on the writer connection stalls indefinitely during a bulk
        # transaction. Read committed WAL data through an independent connection.
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(str(dest_path))) as dest:
                src.backup(dest)

    def _check_search_indexes(self) -> bool:
        # FTS5 external-content tables proxy ordinary SELECTs to the source
        # table. A simple COUNT(*) would report success even for an empty index.
        self._conn.execute("SAVEPOINT check_search")
        try:
            self._conn.execute(
                "INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)"
            )
            self._conn.execute(
                "INSERT INTO media_enrichments_fts(media_enrichments_fts) VALUES ('integrity-check')"
            )
            mismatch = self._conn.execute("""
                WITH expected AS (
                    SELECT sha256, summary, transcript, extracted_text
                    FROM media_enrichments WHERE lower(status) = 'completed'
                        AND (summary <> '' OR transcript <> '' OR extracted_text <> '')
                )
                SELECT (SELECT count(*) FROM expected) <> (SELECT count(*) FROM media_enrichments_fts)
                    OR EXISTS (
                        SELECT * FROM expected
                        EXCEPT SELECT sha256, summary, transcript, extracted_text FROM media_enrichments_fts
                    )
            """).fetchone()[0]
            return not mismatch
        except sqlite3.DatabaseError:
            return False
        finally:
            self._conn.execute("ROLLBACK TO check_search")
            self._conn.execute("RELEASE check_search")

    @staticmethod
    def rebuild_media_index(conn: sqlite3.Connection) -> None:
        """Repopulate from current records and discard old FTS5 segments, including deleted terms."""
        conn.execute("DELETE FROM media_enrichments_fts")
        # This FTS table has its own content store. Rebuilding it alone would
        # retain obsolete copies of records from a stale index. Reset while empty.
        conn.execute("INSERT INTO media_enrichments_fts(media_enrichments_fts) VALUES ('rebuild')")
        conn.execute("""
            INSERT INTO media_enrichments_fts(sha256, summary, transcript, extracted_text)
            SELECT sha256, summary, transcript, extracted_text
            FROM media_enrichments WHERE lower(status) = 'completed'
                AND (summary <> '' OR transcript <> '' OR extracted_text <> '')
        """)

    def rebuild_search_indexes(self) -> None:
        """Rebuild only derived indexes, leaving messages and attachments intact."""
        with self._lock:
            self._conn.execute("SAVEPOINT repair_search")
            try:
                self._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
                self.rebuild_media_index(self._conn)
                if not self._check_search_indexes():
                    raise ValueError("Could not verify the rebuilt search indexes.")
            except Exception:
                self._conn.execute("ROLLBACK TO repair_search")
                raise
            finally:
                self._conn.execute("RELEASE repair_search")

    def check_integrity(self) -> dict[str, Any]:
        """Verify SQLite integrity, FTS consistency, and every stored media SHA-256."""
        with self._lock:
            sqlite_res = [
                r[0] for r in self._conn.execute("PRAGMA integrity_check").fetchall()
            ]
            sqlite_ok = sqlite_res == ["ok"]
            foreign_key_errors = sum(1 for _ in self._conn.execute("PRAGMA foreign_key_check"))
            search_ok = self._check_search_indexes() if sqlite_ok else False
            media_rows = self._conn.execute("SELECT sha256, rel_path FROM media").fetchall()

        verified_media = 0
        missing_or_corrupt: list[str] = []
        for row in media_rows:
            try:
                verified = self.media_store.verify_file(row["rel_path"], row["sha256"])
            except OSError:
                verified = False
            if verified:
                verified_media += 1
            else:
                missing_or_corrupt.append(row["sha256"])

        return {
            "ok": sqlite_ok and not foreign_key_errors and search_ok and not missing_or_corrupt,
            "foreign_key_errors": foreign_key_errors,
            "search_ok": search_ok,
            "sqlite_status": sqlite_res[0] if sqlite_res else "unknown",
            "media_checked": len(media_rows),
            "media_verified": verified_media,
            "media_corrupt_or_missing": missing_or_corrupt,
        }
