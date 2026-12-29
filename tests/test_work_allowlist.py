"""Tests for Work-Chats-Only privacy allowlist, pre-import chat picker, and release versioning."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import re
import shutil
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

from whatsapp_vault import __version__
from whatsapp_vault.ai_archive import build_ai_archive, make_chat_slug
from whatsapp_vault.cloud_sync import get_cloud_sync_status, sync_with_shared_folder
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import (
    APPLE_EPOCH_OFFSET,
    import_ios_chatstorage,
    import_itunes_backup_folder,
    preview_ios_chats,
)
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def _req(url: str, *, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    r = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def _create_work_and_personal_chatstorage(db_path: Path, media_root: Path) -> dict[str, bytes]:
    """Create a synthetic iOS ChatStorage.sqlite containing personal + work chats with distinct media."""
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

    p_dir = media_root / "Media" / "personal"
    w_dir = media_root / "Media" / "work"
    p_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)

    personal_bytes = b"\x89PNG\r\n\x1a\nPERSONAL-FAMILY-SECRET-PHOTO"
    work_bytes = b"\x89PNG\r\n\x1a\nWORK-101-RACK-DIAGRAM-PHOTO"
    (p_dir / "family.png").write_bytes(personal_bytes)
    (w_dir / "rack.png").write_bytes(work_bytes)

    t1 = 1736942400.0 - APPLE_EPOCH_OFFSET  # 2025-01-15
    t2 = 1739620800.0 - APPLE_EPOCH_OFFSET  # 2025-02-15
    t3 = 1742040000.0 - APPLE_EPOCH_OFFSET  # 2025-03-15

    conn.execute("INSERT INTO ZWACHATSESSION VALUES (1, '15551110001@s.whatsapp.net', 'Family Dinner', 0, 0)")
    conn.execute("INSERT INTO ZWACHATSESSION VALUES (2, '120363101001@g.us', '101 Example Park Ops', 1, 0)")
    conn.execute("INSERT INTO ZWACHATSESSION VALUES (3, '120363999002@g.us', 'Client Alpha Deal', 1, 0)")

    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (10, '15552220002@s.whatsapp.net', 'Rachel', 'Rachel')")
    conn.execute(
        "INSERT INTO ZWAMEDIAITEM VALUES (101, 'Media/personal/family.png', 'Family photo', NULL, ?, NULL)",
        (len(personal_bytes),),
    )
    conn.execute(
        "INSERT INTO ZWAMEDIAITEM VALUES (102, 'Media/work/rack.png', 'Floor 2 IDF', NULL, ?, NULL)",
        (len(work_bytes),),
    )

    conn.execute(
        "INSERT INTO ZWAMESSAGE VALUES (1, 1, 'P-1', 0, ?, 'Private family weekend plan', 1, '15551110001@s.whatsapp.net', NULL, 'Mom', NULL, 101, NULL)",
        (t1,),
    )
    conn.execute(
        "INSERT INTO ZWAMESSAGE VALUES (2, 2, 'W-1', 0, ?, 'Switch swap on Floor 2 tonight', 1, '120363101001@g.us', NULL, 'Rachel', 10, 102, NULL)",
        (t2,),
    )
    conn.execute(
        "INSERT INTO ZWAMESSAGE VALUES (3, 3, 'W-2', 1, ?, 'Client Alpha signed the renewal', 0, NULL, '120363999002@g.us', NULL, NULL, NULL, NULL)",
        (t3,),
    )
    conn.commit()
    conn.close()
    return {"personal": personal_bytes, "work": work_bytes}


def test_selected_mode_strictly_isolates_personal_chats_and_media_from_cloud_sync(tmp_path: Path) -> None:
    shared_drive = tmp_path / "SharedOfficeDrive"
    shared_drive.mkdir()

    pc_home = VaultDB(tmp_path / "home_pc" / "vault.db")
    pc_office = VaultDB(tmp_path / "office_pc" / "vault.db")
    pc_home.set_setting("machine_id", "home-pc")
    pc_office.set_setting("machine_id", "office-pc")

    try:
        personal_media = pc_home.media_store.store_bytes(
            b"\x89PNG\r\n\x1a\nPRIVATE-SELFIE", original_name="private.png", mime_type="image/png"
        )
        work_media = pc_home.media_store.store_bytes(
            b"\x89PNG\r\n\x1a\nOFFICE-FLOORPLAN", original_name="floorplan.png", mime_type="image/png"
        )
        pc_home.register_media(personal_media)
        pc_home.register_media(work_media)

        # 1. Personal chat (must NEVER sync)
        pc_home.insert_message(
            chat_jid="15551019999@s.whatsapp.net",  # numeric JID contains 101 — must NOT trigger name_patterns!
            chat_title="Taylor Personal",
            external_id="PRIV-1",
            sender_name="Taylor",
            from_me=False,
            timestamp=1736942400.0,  # 2025-01
            body="Private personal note",
            message_type="image",
            media_sha256=personal_media.sha256,
        )
        # 2. Explicitly checked work chat
        pc_home.insert_message(
            chat_jid="120363000101@g.us",
            chat_title="Executive Team",
            is_group=True,
            external_id="WORK-1",
            sender_name="Sam",
            from_me=False,
            timestamp=1739620800.0,  # 2025-02
            body="Q1 board deck attached",
            message_type="image",
            media_sha256=work_media.sha256,
        )
        # 3. Keyword-matched work chat (unchecked explicitly, matched by "101")
        pc_home.insert_message(
            chat_jid="120363000202@g.us",
            chat_title="101 Example Park IT Ops",
            is_group=True,
            external_id="WORK-2",
            sender_name="You",
            from_me=True,
            timestamp=1742040000.0,  # 2025-03
            body="Firewall cutover complete",
        )

        chats_by_title = {c["title"]: c["id"] for c in pc_home.list_chats()}
        sf = pc_home.set_sync_filter(
            mode="selected",
            allowed_chat_ids=[chats_by_title["Executive Team"]],
            name_patterns=["101", "Ops"],
        )
        assert sf["mode"] == "selected"
        assert sf["synced_chats_count"] == 2
        assert chats_by_title["Taylor Personal"] not in sf["effective_chat_ids"]

        # Status must count only sync-eligible unpushed messages (2, not 3)
        st = get_cloud_sync_status(pc_home)
        assert st["unpushed_messages"] == 2

        # Push from Home PC to shared office folder
        rep = sync_with_shared_folder(pc_home, shared_drive)
        assert rep.messages_pushed == 2
        assert rep.media_pushed == 1
        assert rep.bundle_pushed is not None

        # Verify bundle JSON contains ZERO trace of personal chat or personal media
        bfile = shared_drive / "bundles" / f"{rep.bundle_pushed}.json.gz"
        bdoc = json.loads(gzip.decompress(bfile.read_bytes()).decode("utf-8"))
        assert bdoc["sync_scope"] == "selected"
        assert {c["title"] for c in bdoc["chats"]} == {"Executive Team", "101 Example Park IT Ops"}
        assert all("Private personal" not in m["body"] for m in bdoc["messages"])
        assert [m["sha256"] for m in bdoc["media"]] == [work_media.sha256]

        # Personal media file strictly absent from shared_drive/media/
        assert (shared_drive / "media" / work_media.rel_path).is_file()
        assert not (shared_drive / "media" / personal_media.rel_path).exists()

        # Brand-new personal chat imported AFTER selected mode defaults to sync_enabled=0 (privacy-safe!)
        pc_home.insert_message(
            chat_jid="15557778888@s.whatsapp.net",
            chat_title="Kids Soccer Carpool",
            is_group=True,
            external_id="PRIV-2",
            sender_name="Coach",
            from_me=False,
            timestamp=1742100000.0,
            body="Practice moved to 4pm",
        )
        rep2 = sync_with_shared_folder(pc_home, shared_drive)
        assert rep2.messages_pushed == 0
        assert rep2.bundle_pushed is None

        # Office PC pulls from shared drive -> receives ONLY the 2 work chats & work media
        rep_off = sync_with_shared_folder(pc_office, shared_drive)
        assert rep_off.messages_pulled == 2
        assert rep_off.media_pulled == 1
        office_titles = {c["title"] for c in pc_office.list_chats()}
        assert office_titles == {"Executive Team", "101 Example Park IT Ops"}
    finally:
        pc_home.close()
        pc_office.close()


def test_shared_ai_archive_filters_and_prunes_unchecked_chats(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    ai_dir = tmp_path / "shared_ai_archive"
    try:
        db.insert_message(
            chat_jid="15551110000@s.whatsapp.net",
            chat_title="Personal Family",
            external_id="A1",
            sender_name="Mom",
            from_me=False,
            timestamp=1736942400.0,  # 2025-01 (personal-only month!)
            body="Secret family recipe",
        )
        db.insert_message(
            chat_jid="120363000111@g.us",
            chat_title="101 Ops Team",
            is_group=True,
            external_id="A2",
            sender_name="You",
            from_me=True,
            timestamp=1739620800.0,  # 2025-02
            body="Server rack labeled",
        )
        db.insert_message(
            chat_jid="120363000222@g.us",
            chat_title="Side Project",
            is_group=True,
            external_id="A3",
            sender_name="Alex",
            from_me=False,
            timestamp=1739624400.0,  # 2025-02
            body="Side project note",
        )

        # Build unfiltered first (simulates switching from All -> Selected later)
        build_ai_archive(db, ai_dir, full_rebuild=True)
        personal_slug = make_chat_slug("Personal Family", "15551110000@s.whatsapp.net")
        side_slug = make_chat_slug("Side Project", "120363000222@g.us")
        ops_slug = make_chat_slug("101 Ops Team", "120363000111@g.us")
        assert (ai_dir / "by-chat" / personal_slug).is_dir()
        assert (ai_dir / "by-chat" / side_slug).is_dir()
        assert (ai_dir / "by-month" / "2025" / "2025-01.csv").is_file()

        # Now filter strictly to 101 Ops Team only
        ops_id = [c["id"] for c in db.list_chats() if c["title"] == "101 Ops Team"][0]
        rep = build_ai_archive(db, ai_dir, full_rebuild=False, allowed_chat_ids=[ops_id])
        assert rep.filtered is True
        assert rep.chats_total == 1
        assert rep.messages_indexed == 1
        assert rep.files_pruned >= 3  # 2 stale by-chat dirs + stale 2025-01.csv

        # Personal & Side Project folders and personal-only month CSV must be completely pruned!
        assert not (ai_dir / "by-chat" / personal_slug).exists()
        assert not (ai_dir / "by-chat" / side_slug).exists()
        assert not (ai_dir / "by-month" / "2025" / "2025-01.csv").exists()
        assert (ai_dir / "by-chat" / ops_slug / "2025-02.csv").is_file()

        # INDEX.md, index.json, chats_index.csv, and 2025-02.csv must contain zero personal data
        index_md = (ai_dir / "INDEX.md").read_text(encoding="utf-8")
        assert "101 Ops Team" in index_md
        assert "Personal Family" not in index_md
        assert "Side Project" not in index_md
        assert "Selected Work Chats Only" in index_md

        idx_json = json.loads((ai_dir / "index.json").read_text(encoding="utf-8"))
        assert idx_json["sync_scope"] == "selected"
        assert idx_json["totals"]["chats"] == 1
        assert [c["chat_name"] for c in idx_json["chats"]] == ["101 Ops Team"]

        with (ai_dir / "by-month" / "2025" / "2025-02.csv").open("r", encoding="utf-8", newline="") as f:
            feb_rows = list(csv.DictReader(f))
        assert len(feb_rows) == 1
        assert feb_rows[0]["text"] == "Server rack labeled"
    finally:
        db.close()


def test_preview_ios_chats_and_filtered_import_excludes_personal_data(tmp_path: Path) -> None:
    src = tmp_path / "ios_src"
    src.mkdir()
    cs_path = src / "ChatStorage.sqlite"
    blobs = _create_work_and_personal_chatstorage(cs_path, src)
    personal_sha = hashlib.sha256(blobs["personal"]).hexdigest()
    work_sha = hashlib.sha256(blobs["work"]).hexdigest()

    # 1. Fast preview lists all 3 chats accurately
    prev = preview_ios_chats(cs_path)
    assert prev["source_kind"] == "ios_sqlite"
    assert prev["total_chats"] == 3
    assert prev["total_messages"] == 3
    by_name = {c["name"]: c for c in prev["chats"]}
    assert by_name["Family Dinner"]["is_group"] is False
    assert by_name["101 Example Park Ops"]["is_group"] is True
    assert by_name["Client Alpha Deal"]["message_count"] == 1

    # 2. Filtered import imports ONLY the selected work chats — personal chat & photo NEVER touch vault.db or media/
    db = VaultDB(tmp_path / "work_pc_vault.db")
    try:
        rep = import_ios_chatstorage(
            db,
            cs_path,
            media_root=src,
            include_jids=[by_name["101 Example Park Ops"]["jid"], by_name["Client Alpha Deal"]["jid"]],
        )
        assert rep.chats_processed == 2
        assert rep.messages_added == 2
        assert rep.media_added == 1
        assert "1 unselected chat(s) excluded" in rep.detail

        titles = {c["title"] for c in db.list_chats()}
        assert titles == {"101 Example Park Ops", "Client Alpha Deal"}
        assert "Family Dinner" not in titles
        assert db.get_media(work_sha) is not None
        assert db.get_media(personal_sha) is None
    finally:
        db.close()

    # 3. Also test preview & filtered import directly on an iTunes Manifest.db backup folder
    backup_dir = tmp_path / "itunes_backup"
    backup_dir.mkdir()

    def put(domain: str, rel: str, fpath: Path) -> str:
        fid = hashlib.sha1(f"{domain}:{rel}".encode()).hexdigest()
        dest = backup_dir / fid[:2] / fid
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fpath, dest)
        return fid

    cs_fid = put("AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "ChatStorage.sqlite", cs_path)
    w_fid = put(
        "AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
        "Message/Media/work/rack.png",
        src / "Media" / "work" / "rack.png",
    )
    p_fid = put(
        "AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
        "Message/Media/personal/family.png",
        src / "Media" / "personal" / "family.png",
    )
    mc = sqlite3.connect(str(backup_dir / "Manifest.db"))
    mc.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    mc.execute("INSERT INTO Files VALUES (?, 'AppDomainGroup-group.net.whatsapp.WhatsApp.shared', 'ChatStorage.sqlite', 1, NULL)", (cs_fid,))
    mc.execute("INSERT INTO Files VALUES (?, 'AppDomainGroup-group.net.whatsapp.WhatsApp.shared', 'Message/Media/work/rack.png', 1, NULL)", (w_fid,))
    mc.execute("INSERT INTO Files VALUES (?, 'AppDomainGroup-group.net.whatsapp.WhatsApp.shared', 'Message/Media/personal/family.png', 1, NULL)", (p_fid,))
    mc.commit()
    mc.close()

    it_prev = preview_ios_chats(backup_dir)
    assert it_prev["source_kind"] == "itunes_backup"
    assert it_prev["total_chats"] == 3

    db2 = VaultDB(tmp_path / "itunes_vault" / "vault.db")
    try:
        rep2 = import_itunes_backup_folder(db2, backup_dir, include_jids=["120363101001@g.us"])
        assert rep2.chats_processed == 1
        assert rep2.messages_added == 1
        assert rep2.media_added == 1
        assert db2.get_media(work_sha) is not None
        assert db2.get_media(personal_sha) is None
    finally:
        db2.close()


def test_backward_compatible_migration_adds_sync_enabled_column(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jid TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL DEFAULT '',
            is_group INTEGER NOT NULL DEFAULT 0,
            pinned INTEGER NOT NULL DEFAULT 0,
            last_message_ts REAL NOT NULL DEFAULT 0,
            last_message_preview TEXT NOT NULL DEFAULT '',
            message_count INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        INSERT INTO chats(jid, title, is_group, pinned, created_at, updated_at)
        VALUES ('15551234567@s.whatsapp.net', 'Legacy Chat', 0, 0, 1.0, 1.0);
        """
    )
    conn.commit()
    conn.close()

    db = VaultDB(legacy_db)
    try:
        chats = db.list_chats()
        assert len(chats) == 1
        assert chats[0]["sync_enabled"] == 1
        sf = db.get_sync_filter()
        assert sf["mode"] == "all"
        assert sf["synced_chats_count"] == 1
    finally:
        db.close()


def test_api_sync_filter_and_preview_endpoints(tmp_path: Path) -> None:
    src = tmp_path / "ios_api_src"
    src.mkdir()
    cs_path = src / "ChatStorage.sqlite"
    _create_work_and_personal_chatstorage(cs_path, src)

    cfg = VaultConfig(data_dir=tmp_path / "vault_data", host="127.0.0.1", port=0, open_browser=False)
    app = VaultApp(cfg, token="allowlist-api-token")
    srv = VaultHTTPServer(app, host="127.0.0.1", port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    base = f"http://127.0.0.1:{srv.bound_port}"
    auth = {"X-Vault-Token": "allowlist-api-token", "Content-Type": "application/json"}

    try:
        # 1. Preview iOS chats via API
        st, _, raw = _req(
            f"{base}/api/import/preview-ios",
            method="POST",
            headers=auth,
            data=json.dumps({"path": str(cs_path)}).encode(),
        )
        assert st == 200
        prev = json.loads(raw)
        assert prev["total_chats"] == 3

        # 2. Import ALL 3 chats first via local-path
        st, _, raw = _req(
            f"{base}/api/import/local-path",
            method="POST",
            headers=auth,
            data=json.dumps({"path": str(cs_path), "media_dir": str(src)}).encode(),
        )
        assert st == 200
        assert json.loads(raw)["report"]["messages_added"] == 3

        # 3. Configure shared sync folder + switch to Work-Chats-Only via /api/sync/filter
        sync_dir = tmp_path / "drive_sync"
        st, _, _ = _req(
            f"{base}/api/sync/config",
            method="POST",
            headers=auth,
            data=json.dumps({"sync_folder": str(sync_dir), "ai_archive_enabled": True}).encode(),
        )
        assert st == 200

        st, _, raw = _req(f"{base}/api/sync/filter", headers={"X-Vault-Token": "allowlist-api-token"})
        assert st == 200
        f_data = json.loads(raw)
        ops_id = [c["id"] for c in f_data["chats"] if c["title"] == "101 Example Park Ops"][0]

        st, _, raw = _req(
            f"{base}/api/sync/filter",
            method="POST",
            headers=auth,
            data=json.dumps({
                "mode": "selected",
                "allowed_chat_ids": [ops_id],
                "name_patterns": ["Client"],
            }).encode(),
        )
        assert st == 200
        res = json.loads(raw)
        assert res["sync_filter"]["mode"] == "selected"
        assert res["sync_filter"]["synced_chats_count"] == 2  # 101 Ops + Client Alpha (pattern)

        # Shared ai-archive immediately contains ONLY the 2 work chats
        idx_json = json.loads((sync_dir / "ai-archive" / "index.json").read_text(encoding="utf-8"))
        assert {c["chat_name"] for c in idx_json["chats"]} == {"101 Example Park Ops", "Client Alpha Deal"}

        # 4. Sync now pushes ONLY the 2 work messages
        st, _, raw = _req(f"{base}/api/sync/now", method="POST", headers=auth, data=b"{}")
        assert st == 200
        assert json.loads(raw)["report"]["messages_pushed"] == 2
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()


def test_version_txt_and_installer_packaging_files() -> None:
    root = Path(__file__).resolve().parent.parent
    ver_text = (root / "version.txt").read_text(encoding="utf-8").strip()
    assert ver_text == __version__ and re.fullmatch(r"\d+\.\d+\.\d+", ver_text)
    nsi = (root / "installer" / "WhatsAppVault.nsi").read_text(encoding="utf-8")
    assert "RequestExecutionLevel user" in nsi
    assert "$LOCALAPPDATA\\Programs\\WhatsAppVault21" in nsi
    assert "WhatsApp-Vault-Setup-" in nsi
    bundle_ps1 = (root / "build-bundle.ps1").read_text(encoding="utf-8")
    assert "embed-amd64.zip" in bundle_ps1
    assert 'Join-Path $DistDir "WhatsAppVault-Windows-Portable.zip"' in bundle_ps1
    assert 'Join-Path $BundleDir "WhatsAppVault.exe"' in bundle_ps1
    assert r'StrCpy $INSTDIR "$LOCALAPPDATA\Programs\WhatsAppVault21"' in nsi
    assert r'Uninstall\WhatsAppVault21"' in nsi
    assert 'MUI_PAGE_DIRECTORY' not in nsi
