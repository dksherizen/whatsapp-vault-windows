"""Data preservation checks using only temporary synthetic vaults."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
import sqlite3

import pytest

from whatsapp_vault.db import VaultDB
from whatsapp_vault.media import MediaStore


def test_duplicate_text_is_not_a_unique_message_id(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        args = dict(chat_jid="team@g.us", timestamp=123456789, body="Yes")
        for _ in range(2):
            for sender in ("Alex", "Sam"):
                db.insert_message(**args, sender_name=sender)
        for _ in range(2):
            for stanza in ("one", "two"):
                db.insert_message(**args, sender_name="Alex", external_id=stanza)
        chat = db.get_chat_by_jid("TEAM@g.us")
        messages = db.get_chat_messages(chat["id"], limit=None)
        assert [(m["sender_name"], m["external_id"]) for m in messages] == [
            ("Alex", "one"), ("Sam", None), ("Alex", "two")
        ]
        assert db.list_chats(limit=None)[0]["message_count"] == 3


def test_snapshot_during_bulk_import_reads_committed_data(tmp_path):
    path = tmp_path / "source #1.db"
    dest = tmp_path / "copy.db"
    with closing(VaultDB(path)) as db:
        db.insert_message(chat_jid="1", timestamp=1, body="saved")
        with db.bulk_write():
            db.insert_message(chat_jid="1", timestamp=2, body="uncommitted")
            db.backup_to_file(dest)
        with closing(sqlite3.connect(dest)) as snapshot:
            assert snapshot.execute("SELECT body FROM messages").fetchall() == [("saved",)]
        with pytest.raises(ValueError):
            db.backup_to_file(path)


def test_atomic_stream_repair_and_concurrent_dedup(tmp_path):
    store = MediaStore(tmp_path)
    media = store.store_bytes(b"data", "pic.jpg")
    target = tmp_path / media.rel_path
    target.write_bytes(b"oops")
    assert not store.store_stream(BytesIO(b"data"), "pic.jpg").existed
    assert target.read_bytes() == b"data"

    class Interrupted(BytesIO):
        def read(self, n):
            if self.tell():
                raise OSError("interrupted")
            return super().read(n)

    with pytest.raises(OSError):
        store.store_stream(Interrupted(b"test"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: store.store_bytes(b"same"), range(16)))
    assert sum(not r.existed for r in results) == 1
    assert len({r.sha256 for r in results}) == 1
    assert store.verify_file(results[0].rel_path, results[0].sha256)
    assert not list(tmp_path.rglob("*.tmp"))


def test_reattached_media_queues_a_repair_for_other_computers(tmp_path):
    with closing(VaultDB(tmp_path / "db")) as db:
        args = dict(chat_jid="1", external_id="one", body="photo", timestamp=10)
        inserted = db.insert_message(**args)
        db.mark_messages_pushed([inserted.message_id])
        media = db.media_store.store_bytes(b"photo", original_name="photo.jpg")
        db.register_media(media)
        db.insert_message(**args, media_sha256=media.sha256)
        assert db.get_unpushed_payload()["message_ids"] == [inserted.message_id]
        db.mark_messages_pushed([inserted.message_id])
        db.insert_message(**args, media_sha256=media.sha256)
        assert db.count_unpushed_messages() == 0


def test_integrity_checks_both_search_indexes_and_repairs_without_data_loss(tmp_path):
    with closing(VaultDB(tmp_path / "db")) as db:
        media = db.media_store.store_bytes(b"hello", original_name="audio.opus")
        db.register_media(media)
        db.insert_message(chat_jid="1", timestamp=1, body="project", media_sha256=media.sha256)
        db.upsert_media_enrichment(media.sha256, kind="voice", transcript="meeting")
        original = db.get_chat_messages(1)
        for statement, query in (
            ("INSERT INTO messages_fts(messages_fts) VALUES ('delete-all')", "project"),
            ("DELETE FROM media_enrichments_fts", "meeting"),
        ):
            assert db.check_integrity()["ok"]
            db._conn.execute(statement)
            db._conn.commit()
            assert db.search_messages(query) == []
            report = db.check_integrity()
            assert not report["ok"] and not report["search_ok"]
            assert report["sqlite_status"] == "ok"
            db.rebuild_search_indexes()
            assert len(db.search_messages(query)) == 1
            assert db.get_chat_messages(1) == original
            assert db.check_integrity()["ok"]
            assert not db._conn.in_transaction


def test_related_settings_commit_or_rollback_together(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        db.set_settings({"first": "initial", "second": "initial"})
        db._conn.execute("""
            CREATE TRIGGER reject_setting BEFORE UPDATE ON settings
            WHEN new.key = 'second' BEGIN SELECT RAISE(ABORT, 'Failed'); END
        """)
        with pytest.raises(sqlite3.IntegrityError):
            db.set_settings({"first": "changed", "second": "changed"})
        assert db.get_setting("first") == "initial"
        assert not db._conn.in_transaction
