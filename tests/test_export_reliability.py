"""Exercise portable restore, privacy, and offline viewer edge cases with synthetic data."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from whatsapp_vault import exporter
from whatsapp_vault.db import VaultDB
from whatsapp_vault.verify_bundle import verify_bundle


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        yield vault


def _message(db, body, **kwargs):
    db.insert_message(chat_jid="123@g.us", chat_title="Project", body=body, timestamp=100, **kwargs)


def _rows(data):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))


def test_pre_epoch_dates_have_four_digit_years_across_export_formats(db, tmp_path):
    date = datetime(999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    timestamp = (date - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
    db.insert_message(chat_jid="1", timestamp=timestamp, body="Old date")
    expected = "0999-12-31T23:59:59Z"
    assert json.loads(exporter.export_json(db))["chats"][0]["messages"][0]["timestamp_iso"] == expected
    assert _rows(exporter.export_csv(db))[0]["timestamp_iso"] == expected
    assert ", 0999</span>" in exporter.export_html(db).decode()
    path = exporter.export_zip_bundle(db, tmp_path / "old-dates.zip")
    assert verify_bundle(path)["messages_count"] == 1
    with zipfile.ZipFile(path) as bundle:
        assert expected.encode() in bundle.read("ai-archive/by-month/0999/0999-12.csv")


def test_mid_import_bundle_repairs_only_the_snapshot_chat_list(db, tmp_path):
    db.insert_message(chat_jid="1", timestamp=100, body="First")
    db.insert_message(chat_jid="2", timestamp=150, body="Other")
    with db.bulk_write():
        for i in range(1001):
            db.insert_message(chat_jid="1", timestamp=200 + i, body=f"New {i}", refresh_chat_stats=False)
        # One batch is committed, one message is pending and chat counts are stale.
        path = exporter.export_zip_bundle(db, tmp_path / "interrupted.zip")
        assert db.get_chat(1)["message_count"] == 1
        assert verify_bundle(path)["messages_count"] == 1002
        with zipfile.ZipFile(path) as bundle:
            first = json.loads(bundle.read("archive.json"))["chats"][0]
            assert (first["id"], first["message_count"]) == (1, 1001)
            assert first["messages"][-1]["body"] == "New 999"
            assert json.loads(bundle.read("ai-archive/index.json"))["totals"]["messages"] == 1002
            bundle.extract("vault.db", tmp_path / "restored")
        with closing(VaultDB(tmp_path / "restored" / "vault.db")) as restored:
            latest = restored.list_chats()[0]
            assert latest["id"] == 1 and latest["message_count"] == 1001
            assert latest["last_message_preview"] == "New 999"
    assert len(db.get_chat_messages(1, limit=None)) == 1002


@pytest.mark.parametrize(("chat_id", "referenced"), [(None, True), (None, False), (1, True)])
def test_zip_rejects_incorrect_attachment_size_without_replacing_backup(db, tmp_path, chat_id, referenced):
    _message(db, "Before")
    dest = exporter.export_zip_bundle(db, tmp_path / "good.zip", chat_id=chat_id)
    original = dest.read_bytes()
    stored = db.media_store.store_bytes(b"other", "doc.txt")
    db.register_media(replace(stored, size_bytes=7))
    if referenced:
        _message(db, "With file", media_sha256=stored.sha256)
    with pytest.raises(ValueError, match="size"):
        exporter.export_zip_bundle(db, dest, chat_id=chat_id)
    assert dest.read_bytes() == original
    assert verify_bundle(dest)["messages_count"] == 1


def test_full_bundle_is_one_restorable_snapshot_without_provider_credentials(db, tmp_path, monkeypatch):
    secret = "SYNTHETIC-API-SECRET"
    db.set_setting("enrich_api_key", secret + "-expired" * 5000)
    db.set_setting("enrich_api_key", "current-test-secret")
    db.set_setting("enrich_api_base", "https://private-token@example.invalid/v1")
    # A media file can be registered before its first message arrives.
    orphan = db.media_store.store_bytes(b"still important", original_name="doc.txt")
    db.register_media(orphan)
    _message(db, "Original")
    original_backup = db.backup_to_file

    def concurrent_import(path):
        original_backup(path)
        _message(db, "Later message")

    monkeypatch.setattr(db, "backup_to_file", concurrent_import)
    path = exporter.export_zip_bundle(db, tmp_path / "portable.zip")
    with zipfile.ZipFile(path) as bundle:
        assert bundle.testzip() is None
        assert json.loads(bundle.read("manifest.json"))["messages_count"] == 1
        assert json.loads(bundle.read("archive.json"))["messages_count"] == 1
        assert json.loads(bundle.read("ai-archive/index.json"))["totals"]["messages"] == 1
        assert [r["body"] for r in _rows(bundle.read("archive.csv"))] == ["Original"]
        assert b"Original" in bundle.read("index.html")
        for name in bundle.namelist():
            contents = bundle.read(name)
            for excluded in (secret.encode(), b"current-test-secret", b"private-token", b"Later message"):
                assert excluded not in contents
        bundle.extractall(tmp_path / "restored")
    with closing(VaultDB(tmp_path / "restored" / "vault.db")) as restored:
        assert restored.check_integrity()["media_verified"] == 1
        assert restored.get_setting("enrich_api_key") == ""
        assert restored.get_setting("enrich_api_base") == ""
        assert [m["body"] for m in restored.get_chat_messages(1)] == ["Original"]
    assert db.get_setting("enrich_api_key") == "current-test-secret"
    assert db.get_setting("last_ai_archive_ts") == ""
    assert len(db.get_chat_messages(1)) == 2


def test_single_chat_bundle_never_includes_other_chats_or_the_database(db, tmp_path):
    public = db.media_store.store_bytes(b"project photo", "file.jpg")
    private = db.media_store.store_bytes(b"private photo", "private.jpg")
    db.register_media(public)
    db.register_media(private)
    _message(db, "For work", media_sha256=public.sha256)
    _message(db, "Repeated file", media_sha256=public.sha256)
    db.insert_message(chat_jid="456@g.us", timestamp=200, body="private text", media_sha256=private.sha256)

    path = exporter.export_zip_bundle(db, tmp_path / "work.zip", chat_id=1)
    with zipfile.ZipFile(path) as bundle:
        assert sorted(bundle.namelist()) == sorted([
            "index.html", "archive.json", "archive.csv", "manifest.json", f"media/{public.rel_path}",
        ])
        manifest = json.loads(bundle.read("manifest.json"))
        assert manifest["scope"] == "chat:1"
        assert manifest["media_files_count"] == 1
        assert not manifest["includes_vault_db"]
        assert not manifest["includes_ai_archive"]
        for name in bundle.namelist():
            contents = bundle.read(name)
            assert b"private" not in contents
            assert private.sha256.encode() not in contents
        assert f'media/{public.rel_path}'.encode() in bundle.read("index.html")


@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_damaged_attachment_preserves_last_good_zip(db, tmp_path, missing):
    item = db.media_store.store_bytes(b"original", "note.txt")
    db.register_media(item)
    _message(db, "Attachment", media_sha256=item.sha256)
    dest = exporter.export_zip_bundle(db, tmp_path / "backup.zip", include_ai_archive=False)
    path = db.media_store.resolve_rel_path(item.rel_path)
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"tampered")  # Same length, different contents.
    with pytest.raises(ValueError, match="Integrity Check"):
        exporter.export_zip_bundle(db, dest)
    assert not list(tmp_path.glob(".wavault-zip-*"))
    with zipfile.ZipFile(dest) as good:
        assert good.read(f"media/{item.rel_path}") == b"original"
    html = exporter.export_html(db).decode()
    assert "missing or damaged" in html
    assert item.rel_path not in html


def test_spreadsheet_cells_are_text_and_json_stays_verbatim(db):
    body = " \t=1+1"
    caption = "＠formula"
    db.insert_message(
        chat_jid="123@g.us", timestamp=100, chat_title="+2", sender_name="@example", body=body,
        reply_preview="first\rsecond", media_caption=caption, reactions=[{"emoji": "-1"}],
    )
    row, = _rows(exporter.export_csv(db))
    assert row["chat_title"] == "'+2"
    assert row["sender_name"] == "'@example"
    assert row["body"] == "'" + body
    assert row["media_caption"] == "'" + caption
    assert row["reactions"] == "'-1"
    assert row["reply_preview"] == "first\rsecond"
    msg = json.loads(exporter.export_json(db))["chats"][0]["messages"][0]
    assert msg["body"] == body
    assert msg["media_caption"] == caption


def test_html_escapes_metadata_preserves_captions_and_explains_large_media(db, monkeypatch):
    item = db.media_store.store_bytes(
        b"some bytes", 'note"foo.bin', mime_type='image/png" onerror="unexpected()',
    )
    db.register_media(item)
    _message(db, "", media_sha256=item.sha256, media_caption="Caption <here>", reply_preview="Earlier")
    html = exporter.export_html(db).decode()
    assert "Content-Security-Policy" in html
    assert "unexpected()" not in html
    assert "data:application/octet-stream;base64," in html
    assert 'note&quot;foo.bin' in html
    assert 'dir="auto" class="body">Caption &lt;here&gt;' in html
    monkeypatch.setattr(exporter, "MAX_INLINE_MEDIA_BYTES", 2)
    html = exporter.export_html(db).decode()
    assert "Export a Portable ZIP" in html
    assert item.rel_path not in html


def test_noncanonical_media_path_is_never_used_in_documents_or_zip(db, tmp_path):
    item = db.media_store.store_bytes(b"synthetic", "doc.txt")
    malicious = replace(item, rel_path=f'bad/../{item.rel_path}')
    db.register_media(malicious)
    _message(db, "", media_sha256=item.sha256)
    assert malicious.rel_path.encode() not in exporter.export_html(db, embed_media=False)
    assert json.loads(exporter.export_json(db))["media"][0]["rel_path"] is None
    with pytest.raises(ValueError, match="missing or damaged"):
        exporter.export_zip_bundle(db, tmp_path / "bad.zip", chat_id=1)
    assert not (tmp_path / "bad.zip").exists()


def test_zip_cannot_overwrite_the_vault_or_media(db):
    item = db.media_store.store_bytes(b"important", "file.zip")
    db.register_media(item)
    for path in [db.db_path, Path(str(db.db_path) + "-wal"), db.media_store.root / item.rel_path]:
        with pytest.raises(ValueError, match="destination"):
            exporter.export_zip_bundle(db, path)
    assert db.check_integrity()["ok"]


def test_scoped_exports_hide_filenames_inherited_from_other_chats(db, tmp_path):
    stored = db.media_store.store_bytes(b"shared-content", "private-name.pdf")
    db.register_media(stored)
    db.insert_message(chat_jid="1", timestamp=10, body="personal", media_sha256=stored.sha256)
    _message(db, "work", media_sha256=stored.sha256)
    cid = db.get_chat_by_jid("123@g.us")["id"]
    for render in (exporter.export_json, exporter.export_html, exporter.export_csv):
        assert b"private-name" not in render(db, chat_id=cid)
    path = exporter.export_zip_bundle(db, tmp_path / "work.zip", chat_id=cid)
    with zipfile.ZipFile(path) as bundle:
        assert all(b"private-name" not in bundle.read(name) for name in bundle.namelist())
    assert b"private-name" in exporter.export_json(db)
