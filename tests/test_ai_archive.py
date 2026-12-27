"""Tests for the AI-Ready Monthly CSV Archive & Master Index generator."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from whatsapp_vault.ai_archive import MESSAGE_CSV_COLUMNS, build_ai_archive
from whatsapp_vault.db import VaultDB


def test_ai_archive_layout_escaping_and_incremental_refresh(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    ai_dir = tmp_path / "ai-archive"
    try:
        stored = db.media_store.store_bytes(b"pdf-bytes", original_name="report.pdf", mime_type="application/pdf")
        db.register_media(stored)

        # Month 1: 2025-01
        db.insert_message(
            chat_jid="15551110000@s.whatsapp.net",
            chat_title="Taylor",
            external_id="M1",
            sender_name="Taylor",
            from_me=False,
            timestamp=1736942400.0,  # 2025-01-15T12:00:00Z
            body='She said, "hello, world"\nSecond line!',
            reactions=[{"emoji": "❤️", "sender": "You"}],
            source="ios_usb",
        )
        # Month 2: 2025-02
        db.insert_message(
            chat_jid="120363999@g.us",
            chat_title="Work Team",
            is_group=True,
            external_id="M2",
            sender_name="You",
            from_me=True,
            timestamp=1739620800.0,  # 2025-02-15T12:00:00Z
            body="Attached the Q1 report",
            message_type="document",
            media_sha256=stored.sha256,
            source="ios_usb",
        )

        rep1 = build_ai_archive(db, ai_dir, full_rebuild=False)
        assert rep1.months_total == 2
        assert rep1.chats_total == 2
        assert rep1.messages_indexed == 2
        assert rep1.files_written > 0

        # Master indexes exist and are valid
        assert (ai_dir / "INDEX.md").is_file()
        index_md = (ai_dir / "INDEX.md").read_text(encoding="utf-8")
        assert "2025-01" in index_md and "2025-02" in index_md
        assert "Taylor" in index_md and "Work Team" in index_md

        idx_json = json.loads((ai_dir / "index.json").read_text(encoding="utf-8"))
        assert idx_json["totals"]["chats"] == 2
        assert idx_json["totals"]["messages"] == 2
        assert idx_json["columns"] == MESSAGE_CSV_COLUMNS

        with (ai_dir / "chats_index.csv").open("r", encoding="utf-8", newline="") as f:
            c_rows = list(csv.DictReader(f))
        assert len(c_rows) == 2

        with (ai_dir / "months_index.csv").open("r", encoding="utf-8", newline="") as f:
            m_rows = list(csv.DictReader(f))
        assert [r["month"] for r in m_rows] == ["2025-01", "2025-02"]

        # Verify monthly CSV columns + RFC-4180 escaping of quotes, commas, newlines
        jan_csv = ai_dir / "by-month" / "2025" / "2025-01.csv"
        assert jan_csv.is_file()
        with jan_csv.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        assert list(rows[0].keys()) == MESSAGE_CSV_COLUMNS
        assert rows[0]["text"] == 'She said, "hello, world"\nSecond line!'
        assert rows[0]["direction"] == "incoming"
        assert "❤️" in rows[0]["reactions"]

        # Verify per-chat monthly CSV exists
        taylor_folder = [c["folder_path"] for c in idx_json["chats"] if c["chat_name"] == "Taylor"][0]
        assert (ai_dir / taylor_folder / "2025-01.csv").is_file()

        # Smart incremental refresh: no changes -> 0 files written!
        rep2 = build_ai_archive(db, ai_dir, full_rebuild=False)
        assert rep2.files_written == 0
        assert rep2.files_unchanged > 0

        # Add one message in 2025-03 -> 2025-01 & 2025-02 CSVs stay unchanged!
        db.insert_message(
            chat_jid="15551110000@s.whatsapp.net",
            chat_title="Taylor",
            external_id="M3",
            sender_name="You",
            from_me=True,
            timestamp=1742040000.0,  # 2025-03-15T12:00:00Z
            body="March update",
            source="ios_usb",
        )
        rep3 = build_ai_archive(db, ai_dir, full_rebuild=False)
        assert rep3.months_total == 3
        assert rep3.files_unchanged >= 4  # 2025-01 & 2025-02 global + per-chat CSVs untouched!
        assert (ai_dir / "by-month" / "2025" / "2025-03.csv").is_file()
    finally:
        db.close()


def test_index_timestamp_tracks_content_across_refreshes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    db = VaultDB(tmp_path / "vault.db")
    root = tmp_path / "archive"
    now = 1736942400.0
    monkeypatch.setattr("whatsapp_vault.ai_archive.time", SimpleNamespace(time=lambda: now))
    try:
        first = build_ai_archive(db, root)
        now += 3600
        again = build_ai_archive(db, root)
        assert again.files_written == 0
        assert again.updated_at == first.updated_at
        db.insert_message(chat_jid="team", timestamp=now, body="An update")
        changed = build_ai_archive(db, root)
        assert changed.files_written > 0
        assert changed.updated_at == now
    finally:
        db.close()


def test_automatic_refresh_reads_only_changed_month(tmp_path, monkeypatch):
    import whatsapp_vault.ai_archive as archive

    db = VaultDB(tmp_path / "vault.db")
    root = tmp_path / "ai-archive"
    try:
        for i, stamp in enumerate([1736942400, 1739620800]):
            db.insert_message(chat_jid="example@g.us", timestamp=stamp, body="before", external_id=str(i))
        build_ai_archive(db, root, automatic=True)
        reads = []
        original = archive.message_csv_row

        def record(message, chat):
            reads.append(message["timestamp"])
            return original(message, chat)

        monkeypatch.setattr(archive, "message_csv_row", record)
        assert build_ai_archive(db, root, automatic=True).months_reused == 2
        assert reads == []
        with db._conn:
            db._conn.execute("UPDATE messages SET body='after' WHERE external_id='1'")
        assert build_ai_archive(db, root, automatic=True).months_reused == 1
        assert reads == [1739620800]
        page = root / "by-month/2025/2025-02.csv"
        assert b"after" in page.read_bytes()
        page.write_bytes(b"broken")
        build_ai_archive(db, root, automatic=True)
        assert b"after" in page.read_bytes()
    finally:
        db.close()
