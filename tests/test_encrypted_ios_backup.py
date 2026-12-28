"""Tests for v1.1.3: Apple Encrypted iOS Backup decryption & one-click staged USB import."""

from __future__ import annotations

import hashlib
import json
import plistlib
import shutil
import sqlite3
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import (
    APPLE_EPOCH_OFFSET,
    import_itunes_backup_folder,
    is_ios_backup_encrypted,
    preview_ios_chats,
)
from whatsapp_vault.server import VaultApp, VaultHTTPServer
from whatsapp_vault.usb_sync import USBSyncManager


def _build_plaintext_fixtures(tmp_path: Path) -> tuple[Path, Path, dict[str, bytes]]:
    """Build real SQLite Manifest.db & ChatStorage.sqlite fixtures + media bytes in a helper dir."""
    src_dir = tmp_path / "_plaintext_fixtures"
    src_dir.mkdir(parents=True, exist_ok=True)

    chat_db = src_dir / "ChatStorage.sqlite"
    conn = sqlite3.connect(str(chat_db))
    try:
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
        t1 = 1741615200.0 - APPLE_EPOCH_OFFSET
        t2 = t1 + 60.0

        work_media = b"\x89PNG\r\n\x1a\nWORK-BLUEPRINT-BYTES-2026"
        personal_media = b"\x89PNG\r\n\x1a\nPERSONAL-FAMILY-PHOTO-SECRET"

        conn.execute(
            "INSERT INTO ZWACHATSESSION VALUES (1, '120363000999@g.us', '101 Ops Team', 1, 0)"
        )
        conn.execute(
            "INSERT INTO ZWACHATSESSION VALUES (2, '15550007777@s.whatsapp.net', 'Family Private', 0, 0)"
        )
        conn.execute(
            "INSERT INTO ZWAGROUPMEMBER VALUES (10, '15550001234@s.whatsapp.net', 'Alex', 'Alex')"
        )
        conn.execute(
            "INSERT INTO ZWAMEDIAITEM VALUES (101, 'Media/120363000999@g.us/blueprint.png', 'Floor 2 diagram', NULL, ?, NULL)",
            (len(work_media),),
        )
        conn.execute(
            "INSERT INTO ZWAMEDIAITEM VALUES (102, 'Media/15550007777@s.whatsapp.net/family.png', 'Private pic', NULL, ?, NULL)",
            (len(personal_media),),
        )
        conn.execute(
            "INSERT INTO ZWAMESSAGE VALUES (1, 1, 'ENC-MSG-1', 0, ?, 'Rack audit attached', 1, '15550001234@s.whatsapp.net', NULL, 'Alex', 10, 101, NULL)",
            (t1,),
        )
        conn.execute(
            "INSERT INTO ZWAMESSAGE VALUES (2, 2, 'ENC-MSG-2', 0, ?, 'Dinner at 7', 1, '15550007777@s.whatsapp.net', NULL, 'Family', NULL, 102, NULL)",
            (t2,),
        )
        conn.commit()
    finally:
        conn.close()

    manifest_db = src_dir / "Manifest.db"
    mconn = sqlite3.connect(str(manifest_db))
    try:
        mconn.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT)")
        wa_dom = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
        entries = [
            (hashlib.sha1(b"chatstorage").hexdigest(), wa_dom, "ChatStorage.sqlite"),
            (hashlib.sha1(b"workmedia").hexdigest(), wa_dom, "Message/Media/120363000999@g.us/blueprint.png"),
            (hashlib.sha1(b"persmedia").hexdigest(), wa_dom, "Message/Media/15550007777@s.whatsapp.net/family.png"),
            (hashlib.sha1(b"cameraroll").hexdigest(), "CameraRollDomain", "Media/DCIM/IMG_0001.JPG"),
        ]
        mconn.executemany("INSERT INTO Files VALUES (?, ?, ?)", entries)
        mconn.commit()
    finally:
        mconn.close()

    media_blobs = {
        "Message/Media/120363000999@g.us/blueprint.png": work_media,
        "Message/Media/15550007777@s.whatsapp.net/family.png": personal_media,
    }
    return manifest_db, chat_db, media_blobs


def _create_fake_encrypted_backup_dir(
    backup_dir: Path,
    *,
    is_encrypted: bool = True,
    include_plist: bool = True,
    udid: str = "00008110-ENCRYPTED-IPHONE",
    device_name: str = "Alex's iPhone",
) -> Path:
    """Create an on-disk backup directory with encrypted (non-SQLite) Manifest.db bytes."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    if include_plist:
        plist_data = {
            "IsEncrypted": is_encrypted,
            "Lockdown": {
                "UniqueDeviceID": udid,
                "DeviceName": device_name,
            },
        }
        with (backup_dir / "Manifest.plist").open("wb") as f:
            plistlib.dump(plist_data, f)

    if is_encrypted:
        # Ciphertext bytes — NOT a SQLite header!
        (backup_dir / "Manifest.db").write_bytes(b"\x9f\x44\xa1\x00APPLE-ENCRYPTED-MANIFEST-CIPHERTEXT" * 16)
    else:
        conn = sqlite3.connect(str(backup_dir / "Manifest.db"))
        try:
            conn.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT)")
            conn.commit()
        finally:
            conn.close()
    return backup_dir


def _make_fake_ibd_modules(
    manifest_db: Path,
    chat_db: Path,
    media_blobs: dict[str, bytes],
    *,
    valid_password: str = "correct-horse-123",
    tracker: dict | None = None,
):
    """Build fake `iphone_backup_decrypt` & `.exceptions` modules for isolated CI tests."""
    ex_mod = types.ModuleType("iphone_backup_decrypt.exceptions")

    class IncorrectPassphraseError(Exception):
        pass

    ex_mod.IncorrectPassphraseError = IncorrectPassphraseError

    pkg_mod = types.ModuleType("iphone_backup_decrypt")
    pkg_mod.exceptions = ex_mod

    class FakeEncryptedBackup:
        def __init__(self, *, backup_directory: str, passphrase: str | None = None):
            self.backup_directory = backup_directory
            self.passphrase = passphrase
            self.cleaned = False
            if tracker is not None:
                tracker["init_calls"] = tracker.get("init_calls", 0) + 1
                tracker["last_passphrase"] = passphrase

        def _check_pw(self) -> None:
            if self.passphrase != valid_password:
                raise IncorrectPassphraseError("Wrong passphrase")

        def save_manifest_file(self, output_filename: str) -> None:
            self._check_pw()
            shutil.copy2(manifest_db, output_filename)
            if tracker is not None:
                tracker.setdefault("manifest_paths", []).append(Path(output_filename))

        def extract_file(self, *, relative_path: str, domain_like: str | None = None, output_filename: str) -> None:
            self._check_pw()
            if relative_path.lower().endswith("chatstorage.sqlite"):
                shutil.copy2(chat_db, output_filename)
                if tracker is not None:
                    tracker.setdefault("extracted_files", []).append((relative_path, domain_like, Path(output_filename)))
                return
            if relative_path in media_blobs:
                Path(output_filename).write_bytes(media_blobs[relative_path])
                if tracker is not None:
                    tracker.setdefault("extracted_media", []).append(relative_path)
                return
            raise FileNotFoundError(relative_path)

        def extract_file_as_bytes(self, relative_path: str, *, domain_like: str | None = None) -> bytes:
            self._check_pw()
            if relative_path in media_blobs:
                if tracker is not None:
                    tracker.setdefault("extracted_media", []).append(relative_path)
                return media_blobs[relative_path]
            raise FileNotFoundError(relative_path)

        def _cleanup(self) -> None:
            self.cleaned = True
            if tracker is not None:
                tracker["cleaned"] = tracker.get("cleaned", 0) + 1

    pkg_mod.EncryptedBackup = FakeEncryptedBackup
    pkg_mod.IncorrectPassphraseError = IncorrectPassphraseError
    return {
        "iphone_backup_decrypt": pkg_mod,
        "iphone_backup_decrypt.exceptions": ex_mod,
    }


def _http_req(url: str, *, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    r = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_is_ios_backup_encrypted_detects_plist_and_magic_fallback(tmp_path: Path) -> None:
    enc_dir = _create_fake_encrypted_backup_dir(tmp_path / "enc_plist", is_encrypted=True, include_plist=True)
    plain_dir = _create_fake_encrypted_backup_dir(tmp_path / "plain_plist", is_encrypted=False, include_plist=True)
    enc_no_plist = _create_fake_encrypted_backup_dir(tmp_path / "enc_no_plist", is_encrypted=True, include_plist=False)
    plain_no_plist = _create_fake_encrypted_backup_dir(tmp_path / "plain_no_plist", is_encrypted=False, include_plist=False)

    assert is_ios_backup_encrypted(enc_dir) is True
    assert is_ios_backup_encrypted(plain_dir) is False
    assert is_ios_backup_encrypted(enc_no_plist) is True
    assert is_ios_backup_encrypted(plain_no_plist) is False


def test_encrypted_backup_without_password_raises_friendly_actionable_error(tmp_path: Path) -> None:
    enc_dir = _create_fake_encrypted_backup_dir(tmp_path / "enc_backup", is_encrypted=True)
    db = VaultDB(tmp_path / "vault.db")
    try:
        with pytest.raises(ValueError) as exc_preview:
            preview_ios_chats(enc_dir, backup_password=None)
        msg_p = str(exc_preview.value)
        assert "encrypted" in msg_p.lower()
        assert "file is not a database" not in msg_p.lower()
        assert "no usb re-transfer" in msg_p.lower()

        with pytest.raises(ValueError) as exc_imp:
            import_itunes_backup_folder(db, enc_dir, backup_password="")
        msg_i = str(exc_imp.value)
        assert "encrypted" in msg_i.lower()
        assert "file is not a database" not in msg_i.lower()
    finally:
        db.close()


def test_encrypted_backup_wrong_password_raises_friendly_error(tmp_path: Path) -> None:
    manifest_db, chat_db, media_blobs = _build_plaintext_fixtures(tmp_path)
    enc_dir = _create_fake_encrypted_backup_dir(tmp_path / "enc_backup", is_encrypted=True)
    fake_mods = _make_fake_ibd_modules(manifest_db, chat_db, media_blobs, valid_password="right-password")
    db = VaultDB(tmp_path / "vault.db")
    try:
        with patch.dict(sys.modules, fake_mods):
            with pytest.raises(ValueError) as exc_prev:
                preview_ios_chats(enc_dir, backup_password="wrong-password")
            assert "incorrect iphone backup password" in str(exc_prev.value).lower()

            with pytest.raises(ValueError) as exc_imp:
                import_itunes_backup_folder(db, enc_dir, backup_password="wrong-password")
            assert "incorrect iphone backup password" in str(exc_imp.value).lower()
    finally:
        db.close()


def test_encrypted_backup_missing_library_raises_clear_runtime_error(tmp_path: Path) -> None:
    enc_dir = _create_fake_encrypted_backup_dir(tmp_path / "enc_backup", is_encrypted=True)
    db = VaultDB(tmp_path / "vault.db")
    try:
        with patch.dict(sys.modules, {"iphone_backup_decrypt": None, "iphone_backup_decrypt.exceptions": None}):
            with pytest.raises(RuntimeError) as exc_info:
                import_itunes_backup_folder(db, enc_dir, backup_password="secret")
            assert "pip install iphone-backup-decrypt" in str(exc_info.value)
    finally:
        db.close()


def test_encrypted_preview_and_selective_import_decrypt_cleanly_and_cleanup_temp(tmp_path: Path) -> None:
    manifest_db, chat_db, media_blobs = _build_plaintext_fixtures(tmp_path)
    enc_dir = _create_fake_encrypted_backup_dir(tmp_path / "enc_backup", is_encrypted=True)
    tracker: dict = {}
    fake_mods = _make_fake_ibd_modules(
        manifest_db, chat_db, media_blobs, valid_password="my-pw", tracker=tracker
    )

    db = VaultDB(tmp_path / "vault.db")
    try:
        with patch.dict(sys.modules, fake_mods):
            # 1. Preview encrypted backup chats
            preview = preview_ios_chats(enc_dir, backup_password="my-pw")
            assert preview["encrypted"] is True
            assert preview["total_chats"] == 2
            assert preview["total_messages"] == 2
            jids = {c["jid"] for c in preview["chats"]}
            assert "120363000999@g.us" in jids
            assert "15550007777@s.whatsapp.net" in jids

            # 2. Import ONLY work chat — personal chat & personal media must NEVER be decrypted/imported!
            report = import_itunes_backup_folder(
                db,
                enc_dir,
                source="ios_usb",
                include_jids=["120363000999@g.us"],
                backup_password="my-pw",
            )
            assert report.chats_processed == 1
            assert report.messages_added == 1
            assert report.media_added == 1
            assert report.discarded_files == 1  # CameraRollDomain skipped

        # Verify ONLY work media was decrypted
        assert tracker["extracted_media"] == ["Message/Media/120363000999@g.us/blueprint.png"]
        assert tracker["cleaned"] == 2  # Once for preview, once for import

        # Verify every temporary decrypted Manifest.db & ChatStorage.sqlite was deleted on exit!
        for p in tracker["manifest_paths"]:
            assert not p.exists()
        for _rel, _dom, p in tracker["extracted_files"]:
            assert not p.exists()

        # Verify stored media blob matches original decrypted bytes
        chats = db.list_chats()
        assert len(chats) == 1
        assert chats[0]["title"] == "101 Ops Team"
        msgs = db.get_chat_messages(chats[0]["id"])
        assert len(msgs) == 1
        assert msgs[0]["body"] == "Rack audit attached"
        assert msgs[0]["media_sha256"] == hashlib.sha256(
            media_blobs["Message/Media/120363000999@g.us/blueprint.png"]
        ).hexdigest()
    finally:
        db.close()


def test_staged_usb_backup_api_discovery_and_one_click_import_without_usb(tmp_path: Path) -> None:
    manifest_db, chat_db, media_blobs = _build_plaintext_fixtures(tmp_path)
    cfg = VaultConfig(data_dir=tmp_path / "vault_data", host="127.0.0.1", port=0, open_browser=False)
    app = VaultApp(cfg, token="staged-token-42")
    srv = VaultHTTPServer(app, host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{srv.bound_port}"
    auth = {"X-Vault-Token": "staged-token-42"}

    # Place an already-downloaded encrypted USB backup inside staging/<udid>/
    staged_dir = _create_fake_encrypted_backup_dir(
        cfg.usb_staging_dir / "default" / "00008110-EXAMPLE-IPHONE",
        is_encrypted=True,
        udid="00008110-EXAMPLE-IPHONE",
        device_name="Alex's iPhone 13",
    )
    fake_mods = _make_fake_ibd_modules(manifest_db, chat_db, media_blobs, valid_password="example-secret")

    try:
        # 1. GET /api/usb/staged discovers it with encrypted=True and non-zero size
        st, _, raw = _http_req(f"{base}/api/usb/staged", headers=auth)
        assert st == 200
        staged_list = json.loads(raw)["staged"]
        assert len(staged_list) == 1
        assert staged_list[0]["encrypted"] is True
        assert staged_list[0]["udid"] == "00008110-EXAMPLE-IPHONE"
        assert staged_list[0]["device_name"] == "Alex's iPhone 13"
        assert staged_list[0]["size_bytes"] > 0
        assert Path(staged_list[0]["path"]).resolve() == staged_dir.resolve()

        st, _, raw = _http_req(f"{base}/api/usb/staged?summary=1", headers=auth)
        assert st == 200
        item, = json.loads(raw)["staged"]
        assert item["encrypted"] and item["path"] == str(staged_dir.resolve())
        for i in range(120):
            app.usb_manager._append_log_unlocked(f"test event {i}")
        st, _, raw = _http_req(f"{base}/api/usb/status", headers=auth)
        first = json.loads(raw)
        assert st == 200 and len(first["logs"]) == 120
        assert first["storage"]["staging"] == str(app.config.usb_staging_dir)
        assert first["storage"]["vault"] == str(app.config.data_dir)
        assert first["storage"]["free_bytes"] > 0
        app.usb_manager._append_log_unlocked("next event")
        url = f"{base}/api/usb/status?log_session={first['log_session']}&log_from=120"
        st, _, raw = _http_req(url, headers=auth)
        delta = json.loads(raw)
        assert st == 200 and delta["log_from"] == 120
        assert len(delta["logs"]) == 1 and delta["logs"][0].endswith("next event")

        # 2. Path traversal outside staging_root is rejected
        st, _, raw = _http_req(
            f"{base}/api/usb/import-staged",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            data=json.dumps({"path": str(tmp_path)}).encode("utf-8"),
        )
        assert st == 400

        with patch.dict(sys.modules, fake_mods):
            # 3. Preview via /api/import/preview-ios with backup_password works
            st, _, raw = _http_req(
                f"{base}/api/import/preview-ios",
                method="POST",
                headers={**auth, "Content-Type": "application/json"},
                data=json.dumps({"path": str(staged_dir), "backup_password": "example-secret"}).encode("utf-8"),
            )
            assert st == 200
            prev = json.loads(raw)
            assert prev["encrypted"] is True
            assert prev["total_chats"] == 2

            # 4. POST /api/usb/import-staged imports cleanly WITHOUT touching USB!
            with patch.object(app.usb_manager, "start_backup", side_effect=AssertionError("USB must not run")):
                st, _, raw = _http_req(
                    f"{base}/api/usb/import-staged",
                    method="POST",
                    headers={**auth, "Content-Type": "application/json"},
                    data=json.dumps({
                        "path": str(staged_dir),
                        "backup_password": "example-secret",
                    }).encode("utf-8"),
                )
            assert st == 200
            res = json.loads(raw)
            assert res["report"]["messages_added"] == 2
            assert res["report"]["media_added"] == 2
            # Post-import hook automatically refreshed AI CSV archive
            assert "ai_archive" in res["hooks"]

            # 5. Also verify /api/import/local-path accepts backup_password cleanly
            st, _, raw = _http_req(
                f"{base}/api/import/local-path",
                method="POST",
                headers={**auth, "Content-Type": "application/json"},
                data=json.dumps({
                    "path": str(staged_dir),
                    "backup_password": "example-secret",
                }).encode("utf-8"),
            )
            assert st == 200
            res2 = json.loads(raw)
            assert res2["report"]["messages_skipped"] == 2  # Deduplicated!
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()


def test_usb_sync_manager_keeps_password_in_ram_through_post_usb_import_and_clears(tmp_path: Path) -> None:
    manifest_db, chat_db, media_blobs = _build_plaintext_fixtures(tmp_path)
    db = VaultDB(tmp_path / "vault.db")
    staging_root = tmp_path / "staging"
    mgr = USBSyncManager(db, staging_root)
    fake_mods = _make_fake_ibd_modules(manifest_db, chat_db, media_blobs, valid_password="ram-only-pw")

    def fake_direct_usb(target_dir: Path, udid: str, include_media: bool, effective_full: bool, pw: str | None) -> None:
        assert pw == "ram-only-pw"
        _create_fake_encrypted_backup_dir(target_dir / "IPHONE-UDID-1", is_encrypted=True, udid="IPHONE-UDID-1")

    try:
        with patch.dict(sys.modules, fake_mods),              patch.object(mgr, "_run_direct_pymobiledevice3", side_effect=fake_direct_usb):
            target_dir = staging_root / "IPHONE-UDID-1"
            target_dir.mkdir(parents=True, exist_ok=True)
            mgr._state.status = "running"
            mgr._run_worker(target_dir, "IPHONE-UDID-1", True, True, "ram-only-pw")

        st = mgr.get_state()
        assert st["status"] == "completed"
        assert st["percent"] == 100.0
        assert st["last_report"]["messages_added"] == 2
        assert st["last_report"]["media_added"] == 2
        # Password must NEVER appear anywhere in state message or logs
        serialized = json.dumps(st)
        assert "ram-only-pw" not in serialized
    finally:
        db.close()


def test_encrypted_import_fast_path_uses_direct_decrypt_inner_file_without_manifest_scans(tmp_path: Path, monkeypatch) -> None:
    """Verify v1.1.5 uses pre-loaded (fileID, file_bplist) + _decrypt_inner_file instead of O(N) Manifest.db scans."""
    import plistlib, sqlite3
    from whatsapp_vault.db import VaultDB
    from whatsapp_vault.ios_importer import import_itunes_backup_folder

    bdir = tmp_path / "enc_fast"
    bdir.mkdir()
    (bdir / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (bdir / "Manifest.db").write_bytes(b"ENCRYPTED_STUB")

    dec_manifest = tmp_path / "dec_manifest.db"
    mc = sqlite3.connect(str(dec_manifest))
    mc.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    chat_fid = "7c7fba66680ef796b916b067077cc246adacf01d"
    media_fid = "1111111111111111111111111111111111111111"
    (bdir / chat_fid[:2]).mkdir()
    (bdir / chat_fid[:2] / chat_fid).write_bytes(b"enc_chat")
    (bdir / media_fid[:2]).mkdir()
    (bdir / media_fid[:2] / media_fid).write_bytes(b"enc_img")
    mc.execute("INSERT INTO Files VALUES (?, ?, ?, 1, ?)", (chat_fid, "AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "ChatStorage.sqlite", b"bplist_chat"))
    mc.execute("INSERT INTO Files VALUES (?, ?, ?, 1, ?)", (media_fid, "AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "Message/Media/123@s.whatsapp.net/pic.jpg", b"bplist_pic"))
    mc.commit()
    mc.close()

    dec_chat = tmp_path / "dec_chat.sqlite"
    cc = sqlite3.connect(str(dec_chat))
    cc.execute("CREATE TABLE ZWACHATSESSION (Z_PK INTEGER, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INTEGER)")
    cc.execute("CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER, ZMEDIALOCALPATH TEXT, ZTITLE TEXT, ZVCARDNAME TEXT, ZFILESIZE INTEGER)")
    cc.execute("CREATE TABLE ZWAMESSAGE (Z_PK INTEGER, ZCHATSESSION INTEGER, ZISFROMME INTEGER, ZMESSAGEDATE REAL, ZTEXT TEXT, ZSTANZAID TEXT, ZMEDIAITEM INTEGER)")
    cc.execute("INSERT INTO ZWACHATSESSION VALUES (1, '123@s.whatsapp.net', 'Alice', 0)")
    cc.execute("INSERT INTO ZWAMEDIAITEM VALUES (10, 'Media/123@s.whatsapp.net/pic.jpg', 'Sunset', '', 9)")
    cc.execute("INSERT INTO ZWAMESSAGE VALUES (100, 1, 0, 700000000.0, 'Look!', 'stz-1', 10)")
    cc.commit()
    cc.close()

    fast_calls = []
    slow_calls = []

    class FakeFastEB:
        def __init__(self, backup_directory, passphrase):
            pass
        def save_manifest_file(self, out_path):
            Path(out_path).write_bytes(dec_manifest.read_bytes())
        def extract_file(self, *, relative_path, domain_like=None, output_filename=None):
            if relative_path.endswith("ChatStorage.sqlite"):
                Path(output_filename).write_bytes(dec_chat.read_bytes())
        def _decrypt_inner_file(self, *, file_id, file_bplist):
            fast_calls.append((file_id, file_bplist))
            return b"JPEG_DATA"
        def extract_file_as_bytes(self, *, relative_path, domain_like=None):
            slow_calls.append(relative_path)
            raise AssertionError("Slow Manifest.db scan should NOT be called when fast path succeeds!")

    class FakeWrongPw(Exception):
        pass

    import sys, types
    fake_pkg = types.ModuleType("iphone_backup_decrypt")
    fake_pkg.EncryptedBackup = FakeFastEB
    fake_exc = types.ModuleType("iphone_backup_decrypt.exceptions")
    fake_exc.IncorrectPassphraseError = FakeWrongPw
    monkeypatch.setitem(sys.modules, "iphone_backup_decrypt", fake_pkg)
    monkeypatch.setitem(sys.modules, "iphone_backup_decrypt.exceptions", fake_exc)
    db = VaultDB(tmp_path / "vault_data")
    prog_ticks = []
    try:
        rep = import_itunes_backup_folder(
            db, bdir, backup_password="pw",
            progress_callback=lambda d, t, m: prog_ticks.append((d, t, m)),
        )
        assert rep.messages_added == 1
        assert rep.media_added == 1
        assert len(fast_calls) == 1 and fast_calls[0] == (media_fid, b"bplist_pic")
        assert len(slow_calls) == 0
        assert len(prog_ticks) >= 1 and prog_ticks[-1] == (1, 1, 1)
    finally:
        db.close()


def test_no_1000_chat_cap_and_ios26_base64_sender_name_resolution(tmp_path: Path) -> None:
    import sqlite3
    from whatsapp_vault.db import VaultDB
    from whatsapp_vault.ios_importer import import_chatstorage_sqlite

    # 1. Verify list_chats returns >1,000 chats without clamping
    db = VaultDB(tmp_path / "vault_big")
    try:
        with db.bulk_write():
            for i in range(1050):
                db.upsert_chat(f"10000{i}@s.whatsapp.net", title=f"Chat {i}", is_group=False)
        assert len(db.list_chats(limit=100000)) == 1050
    finally:
        db.close()

    # 2. Verify iOS 26 base64 ZCONTACTNAME ("IAA=", "CM3rxMgGIABIAZABAPABAg==") is ignored in favor of ZWAPROFILEPUSHNAME / ContactsV2.sqlite
    sdir = tmp_path / "ios26"
    sdir.mkdir()
    cdb = sdir / "ChatStorage.sqlite"
    conn = sqlite3.connect(str(cdb))
    conn.execute("CREATE TABLE ZWACHATSESSION (Z_PK INTEGER, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INTEGER)")
    conn.execute("CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER, ZMEMBERJID TEXT, ZCONTACTNAME TEXT, ZFIRSTNAME TEXT)")
    conn.execute("CREATE TABLE ZWAPROFILEPUSHNAME (ZJID TEXT, ZPUSHNAME TEXT)")
    conn.execute("CREATE TABLE ZWAMESSAGE (Z_PK INTEGER, ZCHATSESSION INTEGER, ZISFROMME INTEGER, ZMESSAGEDATE REAL, ZTEXT TEXT, ZSTANZAID TEXT, ZGROUPMEMBER INTEGER, ZPUSHNAME TEXT)")
    conn.execute("INSERT INTO ZWACHATSESSION VALUES (1, '999@g.us', 'Family Group', 1)")
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (10, '19175551234@s.whatsapp.net', 'IAA=', '')")
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (11, '19175559999@s.whatsapp.net', 'CM3rxMgGIABIAZABAPABAg==', '')")
    conn.execute("INSERT INTO ZWAPROFILEPUSHNAME VALUES ('19175551234@s.whatsapp.net', 'Taylor')")
    conn.execute("INSERT INTO ZWAMESSAGE VALUES (1, 1, 0, 700000000.0, 'Just saw a sloth!', 'stz-a', 10, 'IAA=')")
    conn.execute("INSERT INTO ZWAMESSAGE VALUES (2, 1, 0, 700000060.0, 'Nice photo', 'stz-b', 11, '')")
    conn.commit()
    conn.close()

    adb = sdir / "ContactsV2.sqlite"
    ac = sqlite3.connect(str(adb))
    ac.execute("CREATE TABLE ZWAADDRESSBOOKCONTACT (ZWHATSAPPID TEXT, ZFULLNAME TEXT)")
    ac.execute("INSERT INTO ZWAADDRESSBOOKCONTACT VALUES ('19175559999@s.whatsapp.net', 'Uncle Sam')")
    ac.commit()
    ac.close()

    db2 = VaultDB(tmp_path / "vault_ios26")
    try:
        rep = import_chatstorage_sqlite(db2, cdb, source="ios_usb")
        assert rep.messages_added == 2
        chats = db2.list_chats()
        msgs = db2.get_chat_messages(chats[0]["id"], limit=100)
        names = [m["sender_name"] for m in msgs]
        assert names == ["Taylor", "Uncle Sam"], f"Got garbled names: {names}"
    finally:
        db2.close()


def test_encrypted_selected_import_does_not_decrypt_other_chats_namesake(tmp_path: Path) -> None:
    manifest, chats, blobs = _build_plaintext_fixtures(tmp_path)
    conn = sqlite3.connect(chats)
    conn.execute("UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH='Media/work/family.png' WHERE Z_PK=101")
    conn.commit()
    conn.close()
    backup = _create_fake_encrypted_backup_dir(tmp_path / "backup", is_encrypted=True)
    tracker = {}
    modules = _make_fake_ibd_modules(manifest, chats, blobs, valid_password="synthetic", tracker=tracker)
    db = VaultDB(tmp_path / "vault.db")
    try:
        with patch.dict(sys.modules, modules):
            report = import_itunes_backup_folder(
                db, backup, include_jids=["120363000999@g.us"], backup_password="synthetic"
            )
        assert report.messages_added == 1
        assert report.media_added == 0
        assert not tracker.get("extracted_media")
        assert "1 attachment reference" in report.detail
    finally:
        db.close()
