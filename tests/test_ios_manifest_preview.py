"""Synthetic backup snapshots with real, uncheckpointed SQLite transactions."""

from contextlib import closing, contextmanager
from pathlib import Path
import shutil
import sqlite3

import pytest

from whatsapp_vault import ios_importer as ios
from whatsapp_vault.db import VaultDB

APP, SHARED = ios.WHATSAPP_IOS_DOMAINS


def _snapshot(path: Path, title: str) -> tuple[bytes, bytes]:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZTEXT TEXT);
            INSERT INTO ZWAMESSAGE VALUES (1, 1, 700000000, 'checkpointed');
        """)
        conn.execute("INSERT INTO ZWACHATSESSION VALUES (1, 'test@g.us', ?)", (title,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO ZWAMESSAGE VALUES (2, 1, 700000001, ?)", (title + " latest",))
        conn.commit()
        return path.read_bytes(), Path(str(path) + "-wal").read_bytes()


def _manifest(root, entries):
    root.mkdir()
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.execute("CREATE TABLE Files(fileID TEXT, domain TEXT, relativePath TEXT, file BLOB)")
        for i, (domain, name, data) in enumerate(entries, start=1):
            fid = f"{i:040x}"
            conn.execute("INSERT INTO Files VALUES (?, ?, ?, zeroblob(256))", (fid, domain, name))
            if data is not None:
                (root / fid).write_bytes(data)
        conn.commit()


@pytest.mark.parametrize("encrypted", [False, True])
def test_preview_and_import_share_database_and_only_its_own_wal(tmp_path, monkeypatch, encrypted):
    backup = tmp_path / "backup #1"
    shared, shared_log = _snapshot(tmp_path / "shared.db", "Current")
    app, app_log = _snapshot(tmp_path / "app.db", "Old")
    entries = [
        (SHARED, "ChatStorage.sqlite", shared),
        (SHARED, "ChatStorage.sqlite-wal", shared_log),
        (SHARED, "ChatStorage.sqlite-shm", b"stale"),
        (SHARED, "Other/ChatStorage.sqlite-wal", app_log),
        (APP, "ChatStorage.sqlite", app),
        (APP, "ChatStorage.sqlite-wal", app_log),
        (APP, "ContactsV2.sqlite", None),
        ("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", None),
        (SHARED, "OldChatStorage.sqlite", app),
        (SHARED, "Message/Media/photo.jpg", None),
    ]
    _manifest(backup, entries)
    calls = []
    if encrypted:
        class Provider:
            def save_manifest_file(self, dest):
                shutil.copyfile(backup / "Manifest.db", dest)

            def extract_file(self, *, relative_path, domain_like, output_filename):
                calls.append((domain_like, relative_path))
                for domain, name, data in entries:
                    if (domain, name) == calls[-1] and data is not None:
                        Path(output_filename).write_bytes(data)
                        return
                raise FileNotFoundError(relative_path)

        @contextmanager
        def open_backup(*args):
            yield Provider(), PermissionError

        monkeypatch.setattr(ios, "is_ios_backup_encrypted", lambda _: True)
        monkeypatch.setattr(ios, "_open_encrypted_backup", open_backup)

    def unexpected_copy(*args):
        pytest.fail("Manifest imports should use the existing private staging copy")

    monkeypatch.setattr(ios, "_copy_sqlite_with_wal", unexpected_copy)
    preview = ios.preview_ios_chats(backup)
    assert preview["total_messages"] == 2
    assert preview["chats"][0]["name"] == "Current"
    if encrypted:
        assert calls == [(SHARED, "ChatStorage.sqlite"), (SHARED, "ChatStorage.sqlite-wal")]
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        report = ios.import_itunes_backup_folder(db, backup)
        assert report.messages_added == preview["total_messages"]
        chat = db.list_chats()[0]
        assert chat["title"] == "Current"
        assert db.get_chat_messages(chat["id"])[-1]["body"] == "Current latest"
    assert (backup / f"{1:040x}").read_bytes() == shared
    assert (backup / f"{2:040x}").read_bytes() == shared_log


def test_missing_listed_wal_does_not_silently_drop_recent_messages(tmp_path):
    backup = tmp_path / "backup"
    main, _ = _snapshot(tmp_path / "source.db", "Current")
    _manifest(backup, [
        (SHARED, "ChatStorage.sqlite", main),
        (SHARED, "ChatStorage.sqlite-wal", None),
    ])
    with pytest.raises(FileNotFoundError, match="ChatStorage.sqlite-wal"):
        ios.preview_ios_chats(backup)
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        with pytest.raises(FileNotFoundError, match="ChatStorage.sqlite-wal"):
            ios.import_itunes_backup_folder(db, backup)
        assert db.list_chats() == []


def test_large_preview_never_probes_media_or_reads_file_blobs(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    main, _ = _snapshot(tmp_path / "source.db", "Current")
    _manifest(backup, [
        (SHARED, "ChatStorage.sqlite", None),
        (APP, "Documents/ChatStorage.sqlite", main),
        (SHARED, "Message/Media/ChatStorage.sqlite", b"attachment"),
        *((APP, f"Message/Media/{i}.jpg", None) for i in range(2000)),
    ])
    locate = ios._locate_itunes_file

    def only_databases(root, file_id):
        assert int(file_id, 16) in (1, 2)
        return locate(root, file_id)

    monkeypatch.setattr(ios, "_locate_itunes_file", only_databases)
    _, rows = ios._query_manifest_whatsapp_rows(backup / "Manifest.db", preview=True)
    assert len(rows) == 3 and all(row["file"] is None for row in rows)
    assert ios.preview_ios_chats(backup)["total_messages"] == 1


def test_conflicting_logs_fail_instead_of_choosing_by_manifest_order(tmp_path):
    backup = tmp_path / "backup"
    main, log = _snapshot(tmp_path / "source.db", "Current")
    _manifest(backup, [
        (APP, "ChatStorage.sqlite", main),
        (APP, "ChatStorage.sqlite-wal", log),
        (APP, "ChatStorage.sqlite-wal", b"unrelated"),
    ])
    with pytest.raises(ValueError, match="Conflicting ChatStorage.sqlite-wal"):
        ios.preview_ios_chats(backup)
