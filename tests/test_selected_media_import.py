"""Selected Apple attachment imports. All files and encryption providers are synthetic."""

import hashlib
import plistlib
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from whatsapp_vault import ios_importer as ios
from whatsapp_vault.db import VaultDB

APP, SHARED = ios.WHATSAPP_IOS_DOMAINS
CHAT = "team@g.us"
PHOTO = "Media/team@g.us/private-name.jpg"
DOC = "Media/team@g.us/private-document.pdf"
OTHER = "Media/other@g.us/private-name.jpg"
MISSING = "Media/team@g.us/missing.mp4"
DB = "ChatStorage.sqlite"


def _id(relative, domain=SHARED):
    return hashlib.sha1(f"{domain}-{relative}".encode()).hexdigest()


def _payload(root, fid):
    return root / fid[:2] / fid


def _backup(root, *, encrypted=False):
    root.mkdir()
    (root / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": encrypted}))
    sqlite = root.parent / DB
    with closing(sqlite3.connect(sqlite)) as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE ZWACHATSESSION(Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMEDIAITEM(Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZTITLE TEXT);
            CREATE TABLE ZWAMESSAGE(
                Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZSTANZAID TEXT,
                ZTEXT TEXT, ZMESSAGETYPE INTEGER, ZMEDIAITEM INTEGER, ZPARENTMESSAGE INTEGER
            );
            INSERT INTO ZWACHATSESSION VALUES(1, 'team@g.us', 'Team'), (2, 'other@g.us', 'Other');
            INSERT INTO ZWAMESSAGE VALUES(1, 1, 100, 'a', 'Body', 1, 1, NULL);
            INSERT INTO ZWAMESSAGE VALUES(2, 1, 110, 'b', 'Omitted', 9, 2, 1);
            INSERT INTO ZWAMESSAGE VALUES(3, 1, 120, 'c', 'Missing', 2, 3, NULL);
            INSERT INTO ZWAMESSAGE VALUES(4, 2, 130, 'd', 'Excluded', 1, 4, NULL);
            INSERT INTO ZWAMESSAGE VALUES(5, 2, 140, 'e', 'Stale reference', 1, 1, NULL);
        """)
        conn.executemany("INSERT INTO ZWAMEDIAITEM VALUES (?, ?, ?)", [
            (1, f" {PHOTO} ", "Caption"), (2, DOC, "Contract"), (3, MISSING, "Video"), (4, OTHER, "Other photo"),
        ])
        conn.commit()
        conn.executescript("""
            PRAGMA wal_checkpoint(TRUNCATE);
            INSERT INTO ZWAMESSAGE VALUES(6, 1, 150, 'f', '', 1, 1, 1);
        """)
        database = sqlite.read_bytes()
        wal = Path(str(sqlite) + "-wal").read_bytes()

    entries = [
        (DB, SHARED, database),
        (DB + "-wal", SHARED, wal),
        ("Message/" + PHOTO, SHARED, b"photo"),
        ("Documents/Message/" + DOC, APP, b"document"),
        ("Message/" + OTHER, SHARED, b"other"),
        ("Message/" + PHOTO, "OtherApp", b"foreign"),
        ("Message/Media/ChatStorage.sqlite", SHARED, b"document with database name"),
        ("ContactsV2.sqlite", SHARED, b"contacts"),
        ("Library/AddressBook/AddressBook.sqlitedb", "HomeDomain", b"address book"),
    ]
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.execute("CREATE TABLE Files(fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, file BLOB)")
        for relative, domain, data in entries:
            fid = _id(relative, domain)
            filename = _payload(root, fid)
            filename.parent.mkdir(exist_ok=True)
            filename.write_bytes(data)
            conn.execute("INSERT INTO Files VALUES(?, ?, ?, ?)", (fid, domain, relative, fid.encode()))
        conn.commit()
    return root


@pytest.mark.parametrize("encrypted", [False, True])
def test_selected_only_reads_requested_rows_and_preserves_wal_messages(tmp_path, monkeypatch, encrypted):
    root = _backup(tmp_path / "apple", encrypted=encrypted)
    photo = _id("Message/" + PHOTO)
    allowed = {_id(DB), _id(DB + "-wal"), photo}
    calls = []
    queries = []

    class Provider:
        def save_manifest_file(self, destination):
            shutil.copyfile(root / "Manifest.db", destination)

        def extract_file(self, *, relative_path, domain_like, output_filename):
            assert domain_like == SHARED and relative_path in (DB, DB + "-wal")
            calls.append(relative_path)
            shutil.copyfile(_payload(root, _id(relative_path)), output_filename)

        def _decrypt_inner_file(self, *, file_id, file_bplist):
            assert file_id == photo and file_bplist == photo.encode()
            calls.append(file_id)
            return _payload(root, file_id).read_bytes()

    @contextmanager
    def decrypt(folder, password):
        assert encrypted and folder == root and password == "fixture"
        yield Provider(), PermissionError

    original_connect = sqlite3.connect
    original_payload = ios._selected_payload

    def trace(path, *args, **kwargs):
        conn = original_connect(path, *args, **kwargs)
        if "Manifest.db" in str(path):
            conn.set_trace_callback(queries.append)
        return conn

    def payload(folder, fid):
        assert fid in allowed, "probed a non-selected file"
        return original_payload(folder, fid)

    monkeypatch.setattr(ios, "_open_encrypted_backup", decrypt)
    monkeypatch.setattr(ios, "_selected_payload", payload)
    monkeypatch.setattr(sqlite3, "connect", trace)
    monkeypatch.setattr(ios, "_query_manifest_whatsapp_rows", lambda *a, **k: pytest.fail("broad manifest scan"))
    monkeypatch.setattr(ios, "_safe_media_lookup", lambda *a, **k: pytest.fail("name fallback"))
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        plan = {PHOTO: photo, MISSING: "", OTHER: _id("Message/" + OTHER)}
        report = ios.import_itunes_backup_folder(
            vault, root, selected_media=plan, include_jids=(j for j in [CHAT]), backup_password="fixture"
        )
        assert calls == ([DB, DB + "-wal", photo] if encrypted else [])
        blob_reads = [sql for sql in queries if "SELECT file FROM Files" in sql]
        assert len(blob_reads) == int(encrypted) and all(photo in sql for sql in blob_reads)
        assert all(_id("Message/" + OTHER) not in sql for sql in queries)
        assert report.chats_processed == 1 and report.messages_added == 4 and report.media_added == 1
        assert report.to_dict()["media_omitted"] == 1 and report.to_dict()["media_unavailable"] == 1
        assert "omitted" in report.detail and "unavailable" in report.detail
        chat, = vault.list_chats()
        first, skipped, missing, reply = vault.get_chat_messages(chat["id"])
        assert first["body"] == "Body" and first["media_caption"] == "Caption"
        assert reply["body"] == "Caption" and reply["reply_preview"] == "Body"
        assert first["media_sha256"] == reply["media_sha256"] == hashlib.sha256(b"photo").hexdigest()
        assert skipped["media_sha256"] is missing["media_sha256"] is None
        assert skipped["media_caption"] == "Contract" and skipped["reply_preview"] == "Body"
        media = vault.get_media(first["media_sha256"])
        assert media["original_name"].endswith(".jpg")
        assert "private-name" not in repr([media, first, report.to_dict()])


def test_repeated_import_fills_missing_files_and_rechecks_chat_before_cache_hit(tmp_path):
    root = _backup(tmp_path / "apple")
    doc_id = _id("Documents/Message/" + DOC, APP)
    _payload(root, doc_id).rename(root / doc_id)  # Legacy flat layout.
    kwargs = {"include_jids": [CHAT, "other@g.us"]}
    plan = {PHOTO: _id("Message/" + PHOTO), DOC: doc_id}
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        first = ios.import_itunes_backup_folder(vault, root, selected_media={}, **kwargs)
        assert first.messages_added == first.media_omitted == 6 and first.media_added == 0
        second = ios.import_itunes_backup_folder(vault, root, selected_media=plan, **kwargs)
        assert second.messages_skipped == 6 and second.media_added == 2
        assert second.media_unavailable == 1 and second.media_omitted == 2
        third = ios.import_itunes_backup_folder(vault, root, selected_media=plan, **kwargs)
        assert third.messages_added == third.media_added == 0 and third.media_deduped == 2
        messages = {chat["jid"]: vault.get_chat_messages(chat["id"]) for chat in vault.list_chats()}
        assert messages[CHAT][1]["media_sha256"] == hashlib.sha256(b"document").hexdigest()
        assert all(m["media_sha256"] is None for m in messages["other@g.us"])


@pytest.mark.parametrize("bad", ["wrong_chat", "foreign", "forged", "symlink", "missing", "traversal"])
def test_unsafe_media_never_resolved_by_filename(tmp_path, bad):
    root = _backup(tmp_path / "apple")
    fid = _id("Message/" + PHOTO)
    if bad == "wrong_chat":
        fid = _id("Message/" + OTHER)
    elif bad == "foreign":
        fid = _id("Message/" + PHOTO, "OtherApp")
    elif bad == "forged":
        fid = _id("ContactsV2.sqlite")
        with closing(sqlite3.connect(root / "Manifest.db")) as conn:
            conn.execute("UPDATE Files SET relativePath = ? WHERE fileID = ?", ("Message/" + PHOTO, fid))
            conn.commit()
    elif bad == "traversal":
        fid = "../" + fid
    else:
        path = _payload(root, fid)
        path.unlink()
        if bad == "symlink":
            try:
                path.symlink_to(_payload(root, _id("Message/" + OTHER)))
            except OSError:
                pytest.skip("Symlinks unavailable")
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        report = ios.import_itunes_backup_folder(vault, root, include_jids=[CHAT], selected_media={PHOTO: fid})
        assert report.media_added == 0 and report.media_unavailable == report.media_omitted == 2
        assert all(row["media_sha256"] is None for row in vault.get_chat_messages(vault.list_chats()[0]["id"]))


@pytest.mark.parametrize("relative", [DB, DB + "-wal"])
def test_invalid_database_identity_fails_before_staging(tmp_path, relative):
    root = _backup(tmp_path / "apple")
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.execute("UPDATE Files SET fileID = 'redirect' WHERE relativePath = ?", (relative,))
        conn.commit()
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        with pytest.raises(ValueError, match="ChatStorage"):
            ios.import_itunes_backup_folder(vault, root, include_jids=[CHAT], selected_media={})
        assert vault.list_chats() == []


@pytest.mark.parametrize("jids,text", [(None, False), ([], False), ([" "], False), (CHAT, False), ([CHAT], True)])
def test_explicit_chat_selection_required(tmp_path, jids, text):
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        with pytest.raises(ValueError):
            ios.import_itunes_backup_folder(
                vault, tmp_path, selected_media={}, include_jids=jids, whatsapp_text_only=text
            )


@pytest.mark.parametrize("mode", ["large", "ambiguous", "directory", "oversized_metadata"])
def test_large_encrypted_files_are_streamed_only_for_unambiguous_regular_entries(tmp_path, monkeypatch, mode):
    root = _backup(tmp_path / "apple", encrypted=True)
    relative = "Message/" + PHOTO
    fid = _id(relative)
    with _payload(root, fid).open("ab") as stream:
        stream.truncate(ios._MAX_DIRECT_DECRYPT + 1)
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.execute("ALTER TABLE Files ADD COLUMN flags INTEGER DEFAULT 1")
        if mode == "ambiguous":
            # The provider uses domain LIKE, so case differences can redirect a lookup.
            conn.execute("INSERT INTO Files VALUES (?, ?, ?, ?, 1)", ("redirect", SHARED.lower(), relative, b"bad"))
        elif mode == "directory":
            conn.execute("UPDATE Files SET flags = 2 WHERE fileID = ?", (fid,))
        elif mode == "oversized_metadata":
            conn.execute("UPDATE Files SET file = zeroblob(524289) WHERE fileID = ?", (fid,))
        conn.commit()
    extracted = []

    class Provider:
        def save_manifest_file(self, filename):
            shutil.copyfile(root / "Manifest.db", filename)

        def extract_file(self, *, relative_path, domain_like, output_filename):
            assert domain_like == SHARED
            if relative_path in (DB, DB + "-wal"):
                shutil.copyfile(_payload(root, _id(relative_path)), output_filename)
            else:
                assert mode == "large" and relative_path == relative
                extracted.append(Path(output_filename))
                extracted[-1].write_bytes(b"fake decrypted photo")

        def _decrypt_inner_file(self, **kwargs):
            pytest.fail("large file decrypted into RAM")

    @contextmanager
    def decrypt(folder, password):
        yield Provider(), PermissionError

    monkeypatch.setattr(ios, "_open_encrypted_backup", decrypt)
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        report = ios.import_itunes_backup_folder(vault, root, include_jids=[CHAT], selected_media={PHOTO: fid})
        if mode == "large":
            assert report.media_added == 1 and report.media_unavailable == 0
            assert len(extracted) == 1 and not extracted[0].exists()
        else:
            assert report.media_added == 0 and report.media_unavailable == 2 and not extracted
