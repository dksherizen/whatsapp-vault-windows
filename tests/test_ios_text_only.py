"""Text-only Apple backup imports with synthetic snapshots and a fake decryptor."""

import plistlib
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from whatsapp_vault import ios_importer as ios
from whatsapp_vault.db import VaultDB

SHARED = ios.WHATSAPP_IOS_DOMAINS[1]


def _backup(root, *, encrypted=False):
    root.mkdir()
    (root / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": encrypted}))
    source = root.parent / "snapshot.sqlite"
    with closing(sqlite3.connect(source)) as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZTITLE TEXT);
            CREATE TABLE ZWAMESSAGE (
                Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZSTANZAID TEXT,
                ZTEXT TEXT, ZMESSAGETYPE INTEGER, ZMEDIAITEM INTEGER, ZPARENTMESSAGE INTEGER, ZPUSHNAME TEXT
            );
            INSERT INTO ZWACHATSESSION VALUES (1, 'demo@g.us', 'Demo'), (2, 'other@g.us', 'Other');
            INSERT INTO ZWAMEDIAITEM VALUES (1, 'Media/demo/photo.jpg', 'Project photo');
            INSERT INTO ZWAMESSAGE VALUES (1, 1, 700000001, 'msg-1', 'First', 1, 1, NULL, 'Taylor');
            INSERT INTO ZWAMESSAGE VALUES (2, 2, 700000002, 'msg-2', 'Excluded', 0, NULL, NULL, 'Sam');
            PRAGMA wal_checkpoint(TRUNCATE);
            INSERT INTO ZWAMESSAGE VALUES (3, 1, 700000003, 'msg-3', '', 1, 1, 1, 'Taylor');
        """)
        (root / "main").write_bytes(source.read_bytes())
        (root / "wal").write_bytes(Path(str(source) + "-wal").read_bytes())
    entries = [
        ("main", SHARED, "ChatStorage.sqlite"),
        ("wal", SHARED, "ChatStorage.sqlite-wal"),
        ("shm", SHARED, "ChatStorage.sqlite-shm"),
        ("addr", "HomeDomain", "Library/AddressBook/AddressBook.sqlitedb"),
        ("contacts", SHARED, "ContactsV2.sqlite"),
        ("lid", SHARED, "LIDAccount.sqlite"),
        ("media", SHARED, "Message/Media/demo/photo.jpg"),
        ("document", SHARED, "Message/Media/ChatStorage.sqlite"),
        ("other", "OtherApp", "ChatStorage.sqlite"),
    ]
    for file_id, _, _ in entries[2:]:
        (root / file_id).write_bytes(b"synthetic payload")
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.execute("CREATE TABLE Files(fileID TEXT, domain TEXT, relativePath TEXT, file BLOB)")
        conn.executemany("INSERT INTO Files VALUES (?, ?, ?, zeroblob(128))", entries)
        conn.commit()
    return root


@pytest.mark.parametrize("encrypted", [False, True])
def test_messages_only_stages_database_and_own_wal(tmp_path, monkeypatch, encrypted):
    backup = _backup(tmp_path / "backup", encrypted=encrypted)
    extracted = []
    queries = []
    progress = []

    class Provider:
        def save_manifest_file(self, dest):
            shutil.copyfile(backup / "Manifest.db", dest)

        def extract_file(self, *, relative_path, domain_like, output_filename):
            assert domain_like == SHARED
            extracted.append(relative_path)
            file_id = {"ChatStorage.sqlite": "main", "ChatStorage.sqlite-wal": "wal"}[relative_path]
            shutil.copyfile(backup / file_id, output_filename)

    @contextmanager
    def open_backup(folder, password):
        assert encrypted and folder == backup and password == "test-password"
        yield Provider(), PermissionError

    query = ios._query_manifest_whatsapp_rows
    locate = ios._locate_itunes_file
    is_file = Path.is_file

    def narrow_query(path, **kwargs):
        queries.append(kwargs)
        return query(path, **kwargs)

    def db_files_only(root, file_id):
        assert file_id in ("main", "wal")
        return locate(root, file_id)

    def no_contacts(path):
        assert path.name not in ("AddressBook.sqlitedb", "ContactsV2.sqlite", "LIDAccount.sqlite")
        return is_file(path)

    monkeypatch.setattr(ios, "_open_encrypted_backup", open_backup)
    monkeypatch.setattr(ios, "_query_manifest_whatsapp_rows", narrow_query)
    monkeypatch.setattr(ios, "_locate_itunes_file", db_files_only)
    monkeypatch.setattr(Path, "is_file", no_contacts)
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        report = ios.import_itunes_backup_folder(
            db, backup, include_jids=["demo@g.us"], whatsapp_text_only=True, source="local",
            backup_password="test-password", progress_callback=lambda *args: progress.append(args),
        )
        assert queries == [{"preview": True}]
        assert extracted == (["ChatStorage.sqlite", "ChatStorage.sqlite-wal"] if encrypted else [])
        assert progress == [(2, 2, 0)]
        assert report.source == "local" and report.messages_added == 2
        assert report.media_added == report.media_deduped == 0
        assert "Text-only" in report.detail and "could not be resolved" not in report.detail
        chat, = db.list_chats()
        first, latest = db.get_chat_messages(chat["id"])
        assert first["media_caption"] == "Project photo" and first["body"] == "First"
        assert first["sender_name"] == "Taylor" and first["message_type"] == "image"
        assert latest["body"] == "Project photo" and latest["reply_preview"] == "First"
        assert first["media_sha256"] is latest["media_sha256"] is None


def test_text_then_default_import_adds_files_without_duplicates(tmp_path):
    backup = _backup(tmp_path / "backup")
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        initial = ios.import_itunes_backup_folder(db, backup, whatsapp_text_only=True)
        assert initial.messages_added == 3 and initial.media_added == 0
        full = ios.import_itunes_backup_folder(db, backup)
        assert full.messages_added == 0 and full.messages_skipped == 3
        assert full.media_added == 1
        assert "Text-only" not in full.detail
        demo = next(chat for chat in db.list_chats() if chat["title"] == "Demo")
        assert all(row["media_sha256"] for row in db.get_chat_messages(demo["id"]))


def test_missing_wal_aborts_before_import(tmp_path):
    backup = _backup(tmp_path / "backup")
    (backup / "wal").unlink()
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        with pytest.raises(FileNotFoundError, match="ChatStorage.sqlite-wal"):
            ios.import_itunes_backup_folder(db, backup, whatsapp_text_only=True)
        assert db.list_chats() == []
