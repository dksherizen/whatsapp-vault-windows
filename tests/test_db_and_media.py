"""Tests for SQLite WAL + FTS5 VaultDB and SHA-256 content-addressed MediaStore."""

from __future__ import annotations

from pathlib import Path

from whatsapp_vault.db import VaultDB, build_fts_query
from whatsapp_vault.media import MediaStore


def test_media_store_dedup_and_integrity(tmp_path: Path) -> None:
    store = MediaStore(tmp_path / "media")
    payload = b"\x89PNG\r\n\x1a\nfake-png-content-12345"

    first = store.store_bytes(payload, original_name="IMG_001.PNG", mime_type="image/png")
    second = store.store_bytes(payload, original_name="copy_of_photo.png", mime_type="image/png")

    assert first.sha256 == second.sha256
    assert first.existed is False
    assert second.existed is True
    assert first.rel_path == f"{first.sha256[:2]}/{first.sha256}.png"
    assert store.verify_file(first.rel_path, first.sha256) is True

    # Reject path traversal
    assert store.resolve_rel_path("../../etc/passwd") is None
    assert store.resolve_rel_path("/etc/passwd") is None
    assert store.resolve_rel_path("..\\secret.txt") is None


def test_db_deduplication_and_fts5_search(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    try:
        # Insert via iOS source with external stanza ID
        r1 = db.insert_message(
            chat_jid="15551234567@s.whatsapp.net",
            chat_title="Taylor",
            external_id="STANZA-001",
            sender_name="Taylor",
            from_me=False,
            timestamp=1735128000.4,  # 2024-12-25T12:00:00.4Z
            body="Picking up challah and sourdough from Breads Bakery!",
            source="ios_usb",
        )
        assert r1.inserted is True

        # Re-insert exact same external_id -> skipped
        r2 = db.insert_message(
            chat_jid="15551234567@s.whatsapp.net",
            chat_title="Taylor",
            external_id="STANZA-001",
            sender_name="Taylor",
            from_me=False,
            timestamp=1735128000.4,
            body="Picking up challah and sourdough from Breads Bakery!",
            source="ios_usb",
        )
        assert r2.inserted is False

        # Re-insert from .txt export (no external_id, minute-rounded timestamp) -> fingerprint dedupes!
        r3 = db.insert_message(
            chat_jid="15551234567@s.whatsapp.net",
            chat_title="Taylor",
            external_id=None,
            sender_name="Taylor",
            from_me=False,
            timestamp=1735128020.0,  # same UTC minute
            body="Picking up challah and sourdough from Breads Bakery!",
            source="wa_export",
        )
        assert r3.inserted is False

        # Insert a media message
        stored = db.media_store.store_bytes(b"hello-audio", original_name="note.opus", mime_type="audio/ogg")
        db.register_media(stored)
        r4 = db.insert_message(
            chat_jid="15551234567@s.whatsapp.net",
            chat_title="Taylor",
            external_id="STANZA-002",
            sender_name="You",
            from_me=True,
            timestamp=1735128600.0,
            body="Voice note about dinner plans",
            message_type="voice",
            media_sha256=stored.sha256,
            source="ios_usb",
        )
        assert r4.inserted is True

        # FTS5 search with highlighted snippet
        hits = db.search_messages("challah")
        assert len(hits) == 1
        assert "<mark>challah</mark>" in hits[0]["snippet_html"].lower()

        # Punctuation safety (never raises OperationalError)
        assert build_fts_query("???") == ""
        assert db.search_messages('C++ "broken-quote ???') == []

        # Media-only filter
        chats = db.list_chats()
        assert len(chats) == 1
        media_msgs = db.get_chat_messages(chats[0]["id"], media_only=True)
        assert len(media_msgs) == 1
        assert media_msgs[0]["media_sha256"] == stored.sha256

        # Integrity check
        health = db.check_integrity()
        assert health["ok"] is True
        assert health["sqlite_status"] == "ok"
        assert health["media_verified"] == 1
    finally:
        db.close()
