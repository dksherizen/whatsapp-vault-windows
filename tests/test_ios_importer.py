"""Tests for real iOS ChatStorage.sqlite and iTunes/Apple Devices Manifest.db import."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import (
    APPLE_EPOCH_OFFSET,
    apple_ts_to_unix,
    import_chatstorage_sqlite,
    import_itunes_backup_folder,
)


def _create_synthetic_chatstorage(db_path: Path, media_root: Path) -> None:
    """Create a realistic iOS WhatsApp ChatStorage.sqlite with 1:1 & group chats + media."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE ZWACHATSESSION (
            Z_PK INTEGER PRIMARY KEY,
            ZCONTACTJID TEXT,
            ZPARTNERNAME TEXT,
            ZSESSIONTYPE INTEGER,
            ZARCHIVED INTEGER
        );
        CREATE TABLE ZWAGROUPMEMBER (
            Z_PK INTEGER PRIMARY KEY,
            ZMEMBERJID TEXT,
            ZCONTACTNAME TEXT,
            ZFIRSTNAME TEXT
        );
        CREATE TABLE ZWAMEDIAITEM (
            Z_PK INTEGER PRIMARY KEY,
            ZMEDIALOCALPATH TEXT,
            ZTITLE TEXT,
            ZVCARDNAME TEXT,
            ZFILESIZE INTEGER,
            ZMEDIAURL TEXT
        );
        CREATE TABLE ZWAMESSAGE (
            Z_PK INTEGER PRIMARY KEY,
            ZCHATSESSION INTEGER,
            ZSTANZAID TEXT,
            ZISFROMME INTEGER,
            ZMESSAGEDATE REAL,
            ZTEXT TEXT,
            ZMESSAGETYPE INTEGER,
            ZFROMJID TEXT,
            ZTOJID TEXT,
            ZPUSHNAME TEXT,
            ZGROUPMEMBER INTEGER,
            ZMEDIAITEM INTEGER,
            ZPARENTMESSAGE INTEGER
        );
        """
    )

    # Create sample media file on disk
    img_dir = media_root / "Media" / "15550001111@s.whatsapp.net"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_bytes = b"\x89PNG\r\n\x1a\nIOS-PHOTO-PAYLOAD-999"
    (img_dir / "sunset.png").write_bytes(img_bytes)

    # Apple CoreData timestamps for 2025-03-10 14:00:00Z and +60s, +120s
    base_unix = 1741615200.0
    t1 = base_unix - APPLE_EPOCH_OFFSET
    t2 = t1 + 60.0
    t3 = t1 + 120.0

    conn.execute(
        "INSERT INTO ZWACHATSESSION VALUES (1, '15550001111@s.whatsapp.net', 'Taylor', 0, 0)"
    )
    conn.execute(
        "INSERT INTO ZWACHATSESSION VALUES (2, '120363000111@g.us', 'Family Shabbos', 1, 0)"
    )
    conn.execute(
        "INSERT INTO ZWAGROUPMEMBER VALUES (10, '15550002222@s.whatsapp.net', 'Sam', 'Sam')"
    )
    conn.execute(
        "INSERT INTO ZWAMEDIAITEM VALUES (100, 'Media/15550001111@s.whatsapp.net/sunset.png', 'Hudson sunset', NULL, ?, NULL)",
        (len(img_bytes),),
    )

    # 1:1 messages (including reply and photo attachment)
    conn.execute(
        "INSERT INTO ZWAMESSAGE VALUES (1, 1, 'IOS-MSG-1', 0, ?, 'Are we still on for 7pm?', 0, '15550001111@s.whatsapp.net', NULL, 'Taylor', NULL, NULL, NULL)",
        (t1,),
    )
    conn.execute(
        "INSERT INTO ZWAMESSAGE VALUES (2, 1, 'IOS-MSG-2', 1, ?, 'Yes! Look at this view', 1, NULL, '15550001111@s.whatsapp.net', NULL, NULL, 100, 1)",
        (t2,),
    )
    # Group message from Sam
    conn.execute(
        "INSERT INTO ZWAMESSAGE VALUES (3, 2, 'IOS-GRP-1', 0, ?, 'Bringing cholent this week!', 0, '120363000111@g.us', NULL, 'Sam', 10, NULL, NULL)",
        (t3,),
    )
    conn.commit()
    conn.close()


def test_apple_epoch_conversion() -> None:
    assert apple_ts_to_unix(0) == APPLE_EPOCH_OFFSET
    assert apple_ts_to_unix(1741615200.0) == 1741615200.0


def test_import_chatstorage_and_idempotency(tmp_path: Path) -> None:
    src_dir = tmp_path / "ios_src"
    src_dir.mkdir()
    cs_path = src_dir / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(cs_path, src_dir)

    db = VaultDB(tmp_path / "vault.db")
    try:
        rep1 = import_chatstorage_sqlite(db, cs_path, media_root=src_dir)
        assert rep1.chats_processed == 2
        assert rep1.messages_added == 3
        assert rep1.messages_skipped == 0
        assert rep1.media_added == 1

        chats = {c["title"]: c for c in db.list_chats()}
        assert "Taylor" in chats
        assert chats["Family Shabbos"]["is_group"] == 1

        dm_msgs = db.get_chat_messages(chats["Taylor"]["id"])
        assert len(dm_msgs) == 2
        assert dm_msgs[1]["reply_to_external_id"] == "IOS-MSG-1"
        assert "7pm" in dm_msgs[1]["reply_preview"]
        assert dm_msgs[1]["media_sha256"] is not None

        grp_msgs = db.get_chat_messages(chats["Family Shabbos"]["id"])
        assert len(grp_msgs) == 1
        assert grp_msgs[0]["sender_name"] == "Sam"

        # Re-importing must produce 0 duplicates!
        rep2 = import_chatstorage_sqlite(db, cs_path, media_root=src_dir)
        assert rep2.messages_added == 0
        assert rep2.messages_skipped == 3
        assert rep2.media_added == 0
    finally:
        db.close()


def test_quick_media_quick_preserves_original_and_link(tmp_path):
    source = tmp_path / "ios"
    source.mkdir()
    cs = source / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(cs, source)
    db = VaultDB(tmp_path / "private" / "vault.db")
    try:
        assert import_chatstorage_sqlite(db, cs, _whatsapp_text_only=True).media_added == 0
        full = import_chatstorage_sqlite(db, cs, media_root=source)
        assert full.media_added == 1 and full.messages_added == 0
        chat = next(c for c in db.list_chats() if c["title"] == "Taylor")
        sha = db.get_chat_messages(chat["id"])[1]["media_sha256"]
        path = db.media_store.root / db.get_media(sha)["rel_path"]
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        assert import_chatstorage_sqlite(db, cs, _whatsapp_text_only=True).messages_added == 0
        assert db.get_chat_messages(chat["id"])[1]["media_sha256"] == sha
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    finally:
        db.close()


def test_import_itunes_backup_folder_reads_only_whatsapp(tmp_path: Path) -> None:
    # Build synthetic iOS ChatStorage + photo first
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    cs_path = raw_dir / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(cs_path, raw_dir)
    photo_src = raw_dir / "Media" / "15550001111@s.whatsapp.net" / "sunset.png"

    # Build a synthetic iTunes backup folder with Manifest.db containing WhatsApp + non-WhatsApp entries
    backup_dir = tmp_path / "itunes_backup"
    backup_dir.mkdir()

    def put_hashed(domain: str, rel_path: str, src_file: Path) -> str:
        fid = hashlib.sha1(f"{domain}-{rel_path}".encode("utf-8")).hexdigest()
        dest = backup_dir / fid[:2] / fid
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dest)
        return fid

    cs_fid = put_hashed("AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "ChatStorage.sqlite", cs_path)
    img_fid = put_hashed(
        "AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
        "Message/Media/15550001111@s.whatsapp.net/sunset.png",
        photo_src,
    )

    mconn = sqlite3.connect(str(backup_dir / "Manifest.db"))
    mconn.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    mconn.execute(
        "INSERT INTO Files VALUES (?, 'AppDomainGroup-group.net.whatsapp.WhatsApp.shared', 'ChatStorage.sqlite', 1, NULL)",
        (cs_fid,),
    )
    mconn.execute(
        "INSERT INTO Files VALUES (?, 'AppDomainGroup-group.net.whatsapp.WhatsApp.shared', 'Message/Media/15550001111@s.whatsapp.net/sunset.png', 1, NULL)",
        (img_fid,),
    )
    # Add 5 non-WhatsApp files that must be completely ignored
    for i in range(5):
        mconn.execute(
            "INSERT INTO Files VALUES (?, 'CameraRollDomain', ?, 1, NULL)",
            (f"deadbeef{i:032d}", f"Media/DCIM/100APPLE/IMG_{i:04d}.JPG"),
        )
    mconn.commit()
    mconn.close()

    db = VaultDB(tmp_path / "vault.db")
    try:
        rep = import_itunes_backup_folder(db, backup_dir)
        assert rep.messages_added == 3
        assert rep.media_added == 1
        assert rep.discarded_files == 5
    finally:
        db.close()


def test_selected_import_scopes_replies_attachments_and_progress(tmp_path: Path) -> None:
    source = tmp_path / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(source, tmp_path)
    # A missing attachment has a namesake in an unrelated directory, and a
    # stale parent reference points into a different conversation.
    photo = tmp_path / "Media" / "15550001111@s.whatsapp.net" / "sunset.png"
    elsewhere = tmp_path / "Media" / "other"
    elsewhere.mkdir()
    photo.rename(elsewhere / photo.name)
    conn = sqlite3.connect(source)
    conn.execute("UPDATE ZWAMESSAGE SET ZPARENTMESSAGE = 3 WHERE Z_PK = 2")
    conn.commit()
    conn.close()
    db = VaultDB(tmp_path / "dest" / "vault.db")
    try:
        progress = []
        report = import_chatstorage_sqlite(
            db, source, media_root=tmp_path / "Media", include_jids=["15550001111@s.whatsapp.net"],
            progress_callback=lambda *args: progress.append(args),
        )
        assert report.messages_added == 2
        assert progress == [(2, 2, 0)]
        assert "1 attachment reference" in report.detail
        assert len(db.list_chats()) == 1
        reply = db.get_chat_messages(db.list_chats()[0]["id"])[1]
        assert reply["reply_to_external_id"] is None
        assert not reply["reply_preview"]
        assert reply["media_sha256"] is None
        assert reply["media_caption"] == "Hudson sunset"
        assert not db.get_stats()["media_count"]
    finally:
        db.close()


def test_relocated_media_requires_one_literal_match_and_scans_once(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(source, tmp_path)
    media = tmp_path / "Media"
    folder = media / "relocated"
    folder.mkdir()
    (folder / "sunset.png").write_bytes(b"second copy")
    (folder / "only.png").write_bytes(b"only copy")
    conn = sqlite3.connect(source)
    conn.execute("UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = 'missing/sunset.png'")
    conn.execute("INSERT INTO ZWAMEDIAITEM (Z_PK, ZMEDIALOCALPATH) VALUES (101, 'missing/only.png'), (102, 'missing/*.png')")
    conn.execute("UPDATE ZWAMESSAGE SET ZMEDIAITEM = 101 WHERE Z_PK = 1")
    conn.execute("UPDATE ZWAMESSAGE SET ZMEDIAITEM = 102 WHERE Z_PK = 3")
    conn.commit()
    conn.close()

    scans = []
    original = Path.rglob

    def count_scan(root, pattern):
        scans.append(pattern)
        return original(root, pattern)

    monkeypatch.setattr(Path, "rglob", count_scan)
    db = VaultDB(tmp_path / "dest" / "vault.db")
    try:
        report = import_chatstorage_sqlite(db, source, media_root=media)
        assert scans == ["*"]
        assert report.media_added == 1
        assert db.get_media(hashlib.sha256(b"only copy").hexdigest())
        assert "2 attachment reference" in report.detail
        assert report.to_dict()["media_unavailable"] == 2
    finally:
        db.close()


def test_minimal_schema_large_selection_and_empty_selection(tmp_path: Path) -> None:
    source = tmp_path / "ChatStorage.sqlite"
    conn = sqlite3.connect(source)
    conn.executescript("""
        CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT);
        CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZTEXT TEXT, ZMESSAGEDATE REAL);
        INSERT INTO ZWAMESSAGE VALUES (1, 1099, 'selected', 700000000), (2, 1101, 'excluded', 700000001);
    """)
    chats = [(i, f"{i}@g.us") for i in range(1, 1102)]
    conn.executemany("INSERT INTO ZWACHATSESSION VALUES (?, ?)", chats)
    conn.commit()
    conn.close()
    db = VaultDB(tmp_path / "vault.db")
    try:
        assert import_chatstorage_sqlite(db, source, include_jids=[]).messages_added == 0
        assert db.list_chats() == []
        report = import_chatstorage_sqlite(db, source, include_jids=(jid for _, jid in chats[:-1]))
        assert report.chats_processed == 1100
        assert report.messages_added == 1
        assert db.search_messages("selected")
        assert not db.search_messages("excluded")
    finally:
        db.close()


def test_plain_manifest_rejects_namesakes_and_conflicting_paths(tmp_path: Path) -> None:
    source = tmp_path / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(source, tmp_path)
    backup = tmp_path / "backup"
    backup.mkdir()
    conn = sqlite3.connect(backup / "Manifest.db")
    conn.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)")
    shared = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
    direct = "AppDomain-net.whatsapp.WhatsApp"
    path = "Message/Media/15550001111@s.whatsapp.net/sunset.png"

    def add(domain, rel, content):
        fid = hashlib.sha1((domain + rel).encode()).hexdigest()
        (backup / fid).write_bytes(content)
        conn.execute("INSERT INTO Files VALUES (?, ?, ?)", (fid, domain, rel))
        conn.commit()

    db = VaultDB(tmp_path / "vault.db")
    try:
        add(shared, "ChatStorage.sqlite", source.read_bytes())
        add(shared, "Message/Media/other/sunset.png", b"unrelated")
        selected = ["15550001111@s.whatsapp.net"]
        first = import_itunes_backup_folder(db, backup, include_jids=selected)
        assert first.messages_added == 2 and first.media_added == 0
        add(shared, path, b"correct")
        add(direct, path, b"conflicting")
        second = import_itunes_backup_folder(db, backup, include_jids=selected)
        assert second.messages_skipped == 2 and second.media_added == 0
        assert "1 attachment reference" in second.detail
        conn.execute("DELETE FROM Files WHERE domain = ?", (direct,))
        conn.commit()
        third = import_itunes_backup_folder(db, backup, include_jids=selected)
        assert third.media_added == 1 and third.messages_added == 0
        reply = db.get_chat_messages(db.list_chats()[0]["id"])[1]
        assert reply["media_sha256"] == hashlib.sha256(b"correct").hexdigest()
    finally:
        conn.close()
        db.close()


def test_accumulate_messages_after_disappearing_from_later_backups(tmp_path):
    source = tmp_path / "ios"
    source.mkdir()
    cs = source / "ChatStorage.sqlite"
    _create_synthetic_chatstorage(cs, source)
    db = VaultDB(tmp_path / "private" / "vault.db")
    try:
        import_chatstorage_sqlite(db, cs, media_root=source)
        chat = next(c for c in db.list_chats() if c["title"] == "Taylor")
        original = db.get_chat_messages(chat["id"])
        link = original[1]["media_sha256"]
        path = db.media_store.root / db.get_media(link)["rel_path"]
        blob = path.read_bytes()
        with sqlite3.connect(cs) as conn:
            conn.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK = 2")
            conn.execute("UPDATE ZWAMESSAGE SET ZTEXT = '' WHERE Z_PK = 1")
            conn.execute("INSERT INTO ZWAMESSAGE VALUES (4,1,'new',0,800000000,'Fresh',0,NULL,NULL,NULL,NULL,NULL,NULL)")
        conn.close()
        assert import_chatstorage_sqlite(db, cs, _whatsapp_text_only=True).messages_added == 1
        assert import_chatstorage_sqlite(db, cs, media_root=source).messages_added == 0
        rows = db.get_chat_messages(chat["id"])
        assert len(rows) == 3
        assert rows[0]["body"] == original[0]["body"] != ""
        assert rows[1]["media_sha256"] == link and path.read_bytes() == blob
        assert rows[2]["body"] == "Fresh"
    finally:
        db.close()
