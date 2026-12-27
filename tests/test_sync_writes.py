"""Regression checks for incremental sync writes and legacy vault upgrades."""

import sqlite3

import pytest

from whatsapp_vault.cloud_sync import push_to_shared_folder
from whatsapp_vault.db import VaultDB


@pytest.fixture
def vault(tmp_path):
    db = VaultDB(tmp_path / "vault.db")
    try:
        yield db
    finally:
        db.close()


def _check_index(db):
    db._conn.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")
    db._conn.commit()


def test_old_trigger_is_replaced_once_without_rebuilding_or_losing_search(tmp_path):
    path = tmp_path / "legacy.db"
    db = VaultDB(path)
    try:
        db.insert_message(chat_jid="one", timestamp=1, body="original", sender_name="Alice", media_caption="sunset")
        db._conn.executescript("""
            DROP TRIGGER messages_au;
            CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, media_caption)
                VALUES ('delete', old.id, old.body, old.sender_name, old.media_caption);
                INSERT INTO messages_fts(rowid, body, sender_name, media_caption)
                VALUES (new.id, new.body, new.sender_name, new.media_caption);
            END;
        """)
    finally:
        db.close()

    db = VaultDB(path)
    try:
        assert db.search_messages("original")
        revision = db._conn.execute("SELECT revision FROM archive_versions").fetchone()[0]
        before = db._conn.total_changes
        db._conn.execute("UPDATE messages SET body = body, reply_preview = 'reply'")
        db._conn.commit()
        # One message update and one archive revision, no full-text index writes.
        assert db._conn.total_changes - before == 2
        assert db._conn.execute("SELECT revision FROM archive_versions").fetchone()[0] == revision + 1
        for field, old, new in [
            ("body", "original", "replacement"),
            ("sender_name", "Alice", "Beth"),
            ("media_caption", "sunset", "daybreak"),
        ]:
            db._conn.execute(f"UPDATE messages SET {field} = ?", (new,))
            assert not db.search_messages(old)
            assert len(db.search_messages(new)) == 1
            _check_index(db)
        for field in ("id", "rowid", "_rowid_", "oid"):
            db._conn.execute(f"UPDATE messages SET {field} = id + 1")
            _check_index(db)
        schema_version = db._conn.execute("PRAGMA schema_version").fetchone()[0]
    finally:
        db.close()

    db = VaultDB(path)
    try:
        assert db._conn.execute("PRAGMA schema_version").fetchone()[0] == schema_version
        assert db.search_messages("replacement")[0]["id"] == 5
        db._conn.execute("DELETE FROM messages")
        _check_index(db)
        assert not db.search_messages("replacement")
    finally:
        db.close()


def test_push_and_reset_do_not_touch_full_text_index(vault):
    ids = []
    with vault.bulk_write():
        for i in range(805):
            result = vault.insert_message(
                chat_jid="team", timestamp=i, body=f"archive {i}", refresh_chat_stats=False
            )
            ids.append(result.message_id)
    before = vault._conn.total_changes
    vault.mark_messages_pushed(ids)
    assert vault.count_unpushed_messages() == 0
    assert vault._conn.total_changes - before == len(ids)
    vault.reset_push_watermarks()
    assert vault.count_unpushed_messages() == len(ids)
    assert vault._conn.total_changes - before == 2 * len(ids)
    vault.reset_push_watermarks()
    assert vault._conn.total_changes - before == 2 * len(ids)
    assert vault.search_messages("archive 804")
    _check_index(vault)


def _add_transcript(db):
    blob = db.media_store.store_bytes(b"synthetic audio", "note.opus")
    db.register_media(blob)
    db.insert_message(chat_jid="team", timestamp=10, media_sha256=blob.sha256)
    db.upsert_media_enrichment(blob.sha256, kind="voice", transcript="first", updated_at="2026-01-01T10:00:00Z")
    return blob.sha256


def test_bundle_record_failure_rolls_back_all_markers_and_retry_succeeds(vault, tmp_path):
    sha = _add_transcript(vault)
    shared = tmp_path / "shared"
    vault._conn.executescript("""
        CREATE TEMP TRIGGER reject_bundle BEFORE INSERT ON synced_bundles BEGIN
            SELECT RAISE(ABORT, 'simulated bundle failure');
        END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated bundle failure"):
        push_to_shared_folder(vault, shared)
    assert not vault._conn.in_transaction
    assert not vault.get_applied_bundle_ids()
    assert vault.count_unpushed_messages() == 1
    assert vault.get_media_enrichment(sha)["sync_pushed_at"] is None

    vault._conn.execute("DROP TRIGGER reject_bundle")
    report = push_to_shared_folder(vault, shared)
    assert report["bundle_id"] in vault.get_applied_bundle_ids()
    assert vault.count_unpushed_messages() == 0
    assert vault.get_media_enrichment(sha)["sync_pushed_at"] is not None

    vault._conn.executescript("""
        CREATE TEMP TRIGGER reject_reset BEFORE DELETE ON synced_bundles BEGIN
            SELECT RAISE(ABORT, 'simulated reset failure');
        END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated reset failure"):
        vault.reset_push_watermarks()
    assert vault.count_unpushed_messages() == 0
    assert vault.get_media_enrichment(sha)["sync_pushed_at"] is not None
    assert report["bundle_id"] in vault.get_applied_bundle_ids()


def test_new_transcript_written_during_push_remains_pending(vault, tmp_path, monkeypatch):
    sha = _add_transcript(vault)
    original = vault.record_bundle

    def replace_during_push(**kwargs):
        # Same timestamp resolution, different content.
        vault.upsert_media_enrichment(sha, kind="voice", transcript="second", updated_at="2026-01-01T10:00:00Z")
        original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(vault, "record_bundle", replace_during_push)
        push_to_shared_folder(vault, tmp_path / "shared")
    assert vault.get_unpushed_enrichments()[0]["transcript"] == "second"
    report = push_to_shared_folder(vault, tmp_path / "shared")
    assert report["messages_pushed"] == 0
    assert report["enrichments_pushed"] == 1
    assert not vault.get_unpushed_enrichments()


def test_late_batch_failure_preserves_enclosing_work(vault):
    with vault.bulk_write():
        msg = vault.insert_message(chat_jid="team", timestamp=100, body="keep")
        with pytest.raises(OverflowError):
            vault.mark_messages_pushed([msg.message_id] * 400 + [2**64])
        assert vault._conn.in_transaction
        assert vault.count_unpushed_messages() == 1
    assert vault.search_messages("keep")
