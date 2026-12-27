"""Tests for v1.1.2: live iPhone USB progress/logs & SHA-256-cached AI Media Enrichment."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import sqlite3
import sys
import threading
import time
import types
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from whatsapp_vault.ai_archive import MESSAGE_CSV_COLUMNS, build_ai_archive
from whatsapp_vault.cloud_sync import sync_with_shared_folder
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import APPLE_EPOCH_OFFSET
from whatsapp_vault.media_enrich import (
    MAX_DOC_CHARS,
    MediaEnrichmentManager,
    extract_document_text,
    read_enrich_config,
    write_enrich_config,
)
from whatsapp_vault.server import VaultApp, VaultHTTPServer
from whatsapp_vault.usb_sync import USBSyncManager, has_prior_backup, iter_cr_lf_lines


def _write_minimal_chatstorage(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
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
        t1 = 1739620800.0 - APPLE_EPOCH_OFFSET
        conn.execute("INSERT INTO ZWACHATSESSION VALUES (1, '15550001111@s.whatsapp.net', 'USB Contact', 0, 0)")
        conn.execute(
            "INSERT INTO ZWAMESSAGE VALUES (1, 1, 'USB-1', 0, ?, 'Hello from live USB!', 0, '15550001111@s.whatsapp.net', NULL, 'USB Contact', NULL, NULL, NULL)",
            (t1,),
        )
        conn.commit()
    finally:
        conn.close()


def _install_fake_pymobiledevice3(calls: list[dict], *, slow_for_cancel: bool = False):
    """Build synthetic pymobiledevice3 modules mimicking async v5+/v10+ Mobilebackup2Service."""
    pkg = types.ModuleType("pymobiledevice3")
    lockdown_mod = types.ModuleType("pymobiledevice3.lockdown")
    services_mod = types.ModuleType("pymobiledevice3.services")
    mb2_mod = types.ModuleType("pymobiledevice3.services.mobilebackup2")

    async def create_using_usbmux(serial=None):
        calls.append({"fn": "create_using_usbmux", "serial": serial})
        return SimpleNamespace(udid=serial or "FAKE-UDID")

    class FakeMobilebackup2Service:
        def __init__(self, lockdown) -> None:
            self.lockdown = lockdown

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        @staticmethod
        def regex_filter_callback(patterns):
            compiled = [re.compile(p) for p in patterns]

            def _check(bf):
                full = f"{bf.domain}/{bf.relative_path}"
                return any(rx.search(full) for rx in compiled)

            return _check

        async def backup(
            self,
            *,
            full=True,
            backup_directory=".",
            progress_callback=None,
            filter_callback=None,
            password="",
        ):
            calls.append({
                "fn": "backup",
                "full": full,
                "backup_directory": backup_directory,
                "password": password,
            })
            sample_files = [
                SimpleNamespace(
                    domain="AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
                    relative_path="ChatStorage.sqlite",
                    size=4096,
                ),
                SimpleNamespace(
                    domain="AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
                    relative_path="Message/Media/voice1.opus",
                    size=2048,
                ),
                SimpleNamespace(
                    domain="CameraRollDomain",
                    relative_path="Media/DCIM/IMG_0001.JPG",
                    size=5_000_000,
                ),
                SimpleNamespace(
                    domain="AppDomain-com.apple.mobilesafari",
                    relative_path="Library/Cache.db",
                    size=1_000_000,
                ),
            ]
            if slow_for_cancel:
                for step in range(1, 50):
                    if progress_callback:
                        progress_callback(step * 2.0)
                    await asyncio.sleep(0.05)
                return

            for idx, bf in enumerate(sample_files, start=1):
                if filter_callback:
                    filter_callback(bf)
                if progress_callback:
                    progress_callback(idx * 25.0)
                await asyncio.sleep(0.01)

            # Stage a real ChatStorage.sqlite so import completes end-to-end
            out_dir = Path(backup_directory) / (self.lockdown.udid or "FAKE-UDID")
            out_dir.mkdir(parents=True, exist_ok=True)
            _write_minimal_chatstorage(out_dir / "ChatStorage.sqlite")
            (out_dir / "Manifest.plist").write_text("plist", encoding="utf-8")

    lockdown_mod.create_using_usbmux = create_using_usbmux
    mb2_mod.Mobilebackup2Service = FakeMobilebackup2Service
    pkg.lockdown = lockdown_mod
    pkg.services = services_mod
    services_mod.mobilebackup2 = mb2_mod

    return {
        "pymobiledevice3": pkg,
        "pymobiledevice3.lockdown": lockdown_mod,
        "pymobiledevice3.services": services_mod,
        "pymobiledevice3.services.mobilebackup2": mb2_mod,
    }


def _wait_until(pred, timeout_s: float = 5.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_direct_async_usb_backup_live_progress_counters_first_run_and_ram_password(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    staging = tmp_path / "staging"
    calls: list[dict] = []
    fake_mods = _install_fake_pymobiledevice3(calls)

    try:
        mgr = USBSyncManager(db, staging)
        with patch.dict(sys.modules, fake_mods), \
             patch("whatsapp_vault.usb_sync.is_pymobiledevice3_available", return_value=True):
            # First run: incremental=True requested, but NO Manifest.plist exists yet -> MUST force full=True!
            mgr.start_backup(
                udid="IPHONE-UDID-1",
                include_media=True,
                incremental=True,
                backup_password="TopSecretBackupPassword!",
            )
            assert _wait_until(lambda: mgr.get_state()["status"] in ("completed", "error"))
            st = mgr.get_state()
            assert st["status"] == "completed", st
            assert st["percent"] == 100.0
            assert st["kept_files"] >= 2
            assert st["kept_bytes"] >= 6144
            assert st["discarded_files"] == 2
            assert any("Progress" in line for line in st["logs"])
            assert any("passcode" in line.lower() for line in st["logs"])
            # Password passed in RAM only — NEVER leaked into logs or status!
            backup_calls = [c for c in calls if c["fn"] == "backup"]
            assert len(backup_calls) == 1
            assert backup_calls[0]["full"] is True
            assert backup_calls[0]["password"] == "TopSecretBackupPassword!"
            assert all("TopSecretBackupPassword" not in line for line in st["logs"])
            assert "TopSecretBackupPassword" not in st["message"]
            assert db.get_stats()["messages_count"] == 1

            # Verify Manifest.plist is now detected by has_prior_backup
            assert has_prior_backup(staging / "IPHONE-UDID-1", "IPHONE-UDID-1") is True

            # Second run: Manifest.plist exists -> incremental=True MUST pass full=False!
            mgr.start_backup(
                udid="IPHONE-UDID-1",
                include_media=True,
                incremental=True,
                backup_password=None,
            )
            assert _wait_until(lambda: mgr.get_state()["status"] in ("completed", "error"))
            backup_calls = [c for c in calls if c["fn"] == "backup"]
            assert len(backup_calls) == 2
            assert backup_calls[1]["full"] is False
            assert backup_calls[1]["password"] == ""
    finally:
        db.close()


def test_direct_async_usb_backup_cancellation(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    staging = tmp_path / "staging"
    calls: list[dict] = []
    fake_mods = _install_fake_pymobiledevice3(calls, slow_for_cancel=True)

    try:
        mgr = USBSyncManager(db, staging)
        with patch.dict(sys.modules, fake_mods), \
             patch("whatsapp_vault.usb_sync.is_pymobiledevice3_available", return_value=True):
            mgr.start_backup(udid="IPHONE-CANCEL", include_media=True, incremental=True)
            assert _wait_until(lambda: mgr.get_state()["percent"] > 0)
            mgr.cancel()
            assert _wait_until(lambda: mgr.get_state()["status"] == "cancelled")
            st = mgr.get_state()
            assert st["status"] == "cancelled"
            assert st["phase"] == "cancelled"
    finally:
        db.close()


def test_subprocess_cr_progress_streaming_and_fallback(tmp_path: Path) -> None:
    # 1. Pure CR-delimited chunk reader yields every progress tick immediately
    raw = io.BytesIO(
        b"Connecting...\rBackup 12.5% kept: 2.0 MB discarded: 120\r"
        b"Backup 64.2% kept: 14.5 MB discarded: 950\rFinalizing 99.0%\r"
    )
    lines = list(iter_cr_lf_lines(raw, chunk_size=19))
    assert len(lines) == 4
    assert "12.5%" in lines[1]
    assert "64.2%" in lines[2]
    assert "99.0%" in lines[3]

    # 2. Subprocess fallback runs cleanly when direct pymobiledevice3 API is unavailable
    db = VaultDB(tmp_path / "vault.db")
    staging = tmp_path / "staging"

    class FakePopen:
        def __init__(self, cmd, **kwargs) -> None:
            self.cmd = cmd
            self.stdin = io.BytesIO()
            # Stage a ChatStorage.sqlite at the destination directory
            dest = Path(cmd[-1])
            dest.mkdir(parents=True, exist_ok=True)
            _write_minimal_chatstorage(dest / "ChatStorage.sqlite")
            self.stdout = io.BytesIO(
                b"Transferring 25.0% kept: 4.0 MB discarded: 300\r"
                b"Transferring 80.5% kept: 9.0 MB discarded: 1200\r"
            )
            self._rc = 0

        def poll(self):
            return None

        def wait(self):
            return self._rc

        def terminate(self):
            self._rc = -15

    try:
        mgr = USBSyncManager(db, staging)
        with patch("whatsapp_vault.usb_sync.is_pymobiledevice3_available", return_value=True), \
             patch("whatsapp_vault.usb_sync.pymobiledevice3_executable", return_value="pymobiledevice3"), \
             patch.dict(sys.modules, {"pymobiledevice3": None, "pymobiledevice3.lockdown": None, "pymobiledevice3.services.mobilebackup2": None}), \
             patch("subprocess.Popen", side_effect=lambda cmd, **kw: FakePopen(cmd, **kw)):
            mgr.start_backup(udid="CLI-FALLBACK", include_media=True, incremental=True)
            assert _wait_until(lambda: mgr.get_state()["status"] in ("completed", "error"))
            st = mgr.get_state()
            assert st["status"] == "completed", st
            assert st["discarded_files"] >= 1200
            assert st["kept_bytes"] >= int(9.0 * 1024 * 1024)
            assert any("80.5%" in line for line in st["logs"])
            assert db.get_stats()["messages_count"] == 1
    finally:
        db.close()


def _make_docx(path: Path, paragraphs: list[str]) -> None:
    p_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))


def test_offline_document_extraction_docx_txt_and_pdf(tmp_path: Path) -> None:
    # 1. .docx offline extraction via stdlib zipfile + ElementTree
    docx_file = tmp_path / "handover.docx"
    _make_docx(docx_file, ["101 Example Park Floor 2 Switch Handover", "Core uplink verified on Port 48."])
    docx_txt = extract_document_text(docx_file)
    assert "101 Example Park Floor 2" in docx_txt
    assert "Port 48" in docx_txt

    # 2. .txt extraction + 2000 char cap
    long_txt = tmp_path / "long_notes.txt"
    long_txt.write_text("alpha " * 600, encoding="utf-8")
    extracted = extract_document_text(long_txt)
    assert len(extracted) <= MAX_DOC_CHARS
    assert extracted.endswith("…")

    # 3. Minimal PDF stream fallback (zero extra deps)
    pdf_file = tmp_path / "invoice.pdf"
    pdf_bytes = (
        b"%PDF-1.4\n1 0 obj\n<< /Length 55 >>\nstream\n"
        b"BT /F1 12 Tf (Quarterly Fiber Invoice Approved 9842) Tj ET\n"
        b"endstream\nendobj\n%%EOF\n"
    )
    pdf_file.write_bytes(pdf_bytes)
    pdf_txt = extract_document_text(pdf_file)
    assert "Quarterly Fiber Invoice Approved 9842" in pdf_txt


def test_media_enrichment_voice_image_cache_fts_csv_and_work_privacy(tmp_path: Path) -> None:
    shared_drive = tmp_path / "SharedDrive"
    shared_drive.mkdir()
    pc_a = VaultDB(tmp_path / "pc_a" / "vault.db")
    pc_b = VaultDB(tmp_path / "pc_b" / "vault.db")
    pc_a.set_setting("machine_id", "pc-a")
    pc_b.set_setting("machine_id", "pc-b")

    try:
        # Build work media: voice note (.opus), image (.png), document (.docx)
        docx_src = tmp_path / "work_brief.docx"
        _make_docx(docx_src, ["Executive handover checklist for Midtown East fiber cutover."])

        work_voice = pc_a.media_store.store_bytes(b"OggS-WORK-VOICE-BYTES", original_name="ptt_work.opus", mime_type="audio/ogg")
        work_photo = pc_a.media_store.store_bytes(b"\x89PNG\r\n\x1a\nWORK-RACK", original_name="idf_rack.png", mime_type="image/png")
        work_doc = pc_a.media_store.store_file(docx_src, original_name="work_brief.docx")

        # Personal media (must NEVER be uploaded when Work-Chats-Only mode is active!)
        pers_voice = pc_a.media_store.store_bytes(b"OggS-PERSONAL-VOICE", original_name="ptt_home.opus", mime_type="audio/ogg")
        pers_photo = pc_a.media_store.store_bytes(b"\x89PNG\r\n\x1a\nFAMILY-PIC", original_name="family.png", mime_type="image/png")

        for m in (work_voice, work_photo, work_doc, pers_voice, pers_photo):
            pc_a.register_media(m)

        pc_a.insert_message(
            chat_jid="120363101000@g.us",
            chat_title="101 Ops Work",
            is_group=True,
            external_id="W-V1",
            sender_name="Rachel",
            from_me=False,
            timestamp=1739620800.0,  # 2025-02-15
            body="",
            message_type="voice",
            media_sha256=work_voice.sha256,
        )
        pc_a.insert_message(
            chat_jid="120363101000@g.us",
            chat_title="101 Ops Work",
            is_group=True,
            external_id="W-I1",
            sender_name="Sam",
            from_me=False,
            timestamp=1739620900.0,
            body="",
            message_type="image",
            media_sha256=work_photo.sha256,
        )
        pc_a.insert_message(
            chat_jid="120363101000@g.us",
            chat_title="101 Ops Work",
            is_group=True,
            external_id="W-D1",
            sender_name="You",
            from_me=True,
            timestamp=1739621000.0,
            body="See attached brief",
            message_type="document",
            media_sha256=work_doc.sha256,
        )
        pc_a.insert_message(
            chat_jid="15551112222@s.whatsapp.net",
            chat_title="Personal Family",
            is_group=False,
            external_id="P-V1",
            sender_name="Taylor",
            from_me=False,
            timestamp=1739621100.0,
            body="",
            message_type="voice",
            media_sha256=pers_voice.sha256,
        )
        pc_a.insert_message(
            chat_jid="15551112222@s.whatsapp.net",
            chat_title="Personal Family",
            is_group=False,
            external_id="P-I1",
            sender_name="Taylor",
            from_me=False,
            timestamp=1739621200.0,
            body="",
            message_type="image",
            media_sha256=pers_photo.sha256,
        )

        # Restrict sync scope to Work-Chats-Only
        work_chat_id = [c["id"] for c in pc_a.list_chats() if c["title"] == "101 Ops Work"][0]
        pc_a.set_sync_filter(mode="selected", allowed_chat_ids=[work_chat_id])

        # Configure API key locally and verify masking
        cfg = write_enrich_config(
            pc_a,
            {
                "docs_enabled": True,
                "voice_enabled": True,
                "images_enabled": True,
                "api_base": "https://api.openai.com/v1",
                "api_key": "sk-test-secret-key-998877",
                "voice_model": "whisper-1",
                "vision_model": "gpt-4.1-mini",
            },
        )
        assert cfg["api_key_set"] is True
        assert "secret-key" not in cfg["api_key_masked"]
        assert "sk-test-secret-key-998877" not in json.dumps(read_enrich_config(pc_a))

        api_calls: list[str] = []

        class FakeResp:
            def __init__(self, body: dict) -> None:
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=90.0):
            url = req.full_url
            api_calls.append(url)
            if url.endswith("/audio/transcriptions"):
                assert b"WORK-VOICE" in req.data
                assert b"PERSONAL-VOICE" not in req.data
                return FakeResp({"text": "Please reboot the Palo Alto firewall on Floor 2 at midnight."})
            if url.endswith("/chat/completions"):
                return FakeResp({
                    "choices": [{
                        "message": {
                            "content": "Photo of server rack B2 with label UPLINK-CORE-29 visible."
                        }
                    }]
                })
            raise AssertionError(f"Unexpected URL: {url}")

        mgr = MediaEnrichmentManager(pc_a)
        with patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            mgr.start(force=False)
            assert _wait_until(lambda: mgr.get_status()["status"] in ("completed", "error"))
            st1 = mgr.get_status()
            assert st1["status"] == "completed", st1
            assert st1["enriched"] == 3
            assert st1["work_only_enforced"] is True
            assert len(api_calls) == 2  # 1 voice + 1 photo; docx was 100% offline!

            # Personal chat media MUST remain untouched!
            assert pc_a.get_media_enrichment(pers_voice.sha256) is None
            assert pc_a.get_media_enrichment(pers_photo.sha256) is None

            # Second run: strict SHA-256 caching -> 0 new API calls!
            mgr.start(force=False)
            assert _wait_until(lambda: mgr.get_status()["status"] in ("completed", "error"))
            assert len(api_calls) == 2

        # FTS5 search matches voice transcript, image OCR, and .docx text!
        voice_hits = pc_a.search_messages("firewall")
        assert len(voice_hits) == 1
        assert voice_hits[0]["external_id"] == "W-V1"
        assert "[Voice transcript]" in voice_hits[0]["media_ai_text"]
        assert "<mark>firewall</mark>" in voice_hits[0]["snippet_html"].lower()

        img_hits = pc_a.search_messages("UPLINK")
        assert len(img_hits) == 1
        assert img_hits[0]["external_id"] == "W-I1"
        assert "[Image]" in img_hits[0]["media_ai_text"]

        doc_hits = pc_a.search_messages("Midtown")
        assert len(doc_hits) == 1
        assert doc_hits[0]["external_id"] == "W-D1"
        assert "[Document]" in doc_hits[0]["media_ai_text"]

        # AI Archive CSV includes media_ai_text column and enrichment stats
        ai_dir = tmp_path / "ai-archive"
        ai_rep = build_ai_archive(pc_a, ai_dir, full_rebuild=True, allowed_chat_ids=[work_chat_id])
        assert ai_rep.media_enriched == 3
        with (ai_dir / "by-month" / "2025" / "2025-02.csv").open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        assert list(rows[0].keys()) == MESSAGE_CSV_COLUMNS
        by_id = {r["message_id"]: r for r in rows}
        assert by_id["W-V1"]["media_ai_text"].startswith("[Voice transcript] Please reboot the Palo Alto firewall")
        assert by_id["W-I1"]["media_ai_text"].startswith("[Image] Photo of server rack B2")
        assert by_id["W-D1"]["media_ai_text"].startswith("[Document] Executive handover checklist")

        idx_json = json.loads((ai_dir / "index.json").read_text(encoding="utf-8"))
        assert idx_json["totals"]["media_enriched"] == 3
        assert idx_json["totals"]["media_enrichments_by_kind"] == {"voice": 1, "image": 1, "document": 1}
        assert "AI-Enriched Media" in (ai_dir / "INDEX.md").read_text(encoding="utf-8")

        # Multi-PC Cloud Sync propagates work enrichments cleanly to PC B without leaking API key or personal chats
        rep_a = sync_with_shared_folder(pc_a, shared_drive)
        assert rep_a.enrichments_pushed == 3
        rep_b = sync_with_shared_folder(pc_b, shared_drive)
        assert rep_b.enrichments_pulled == 3
        assert pc_b.get_setting("enrich_api_key", "") == ""  # Secret never synced!
        assert len(pc_b.search_messages("firewall")) == 1
        assert len(pc_b.search_messages("UPLINK")) == 1
    finally:
        pc_a.close()
        pc_b.close()


def _http_req(url: str, *, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    r = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_enrich_http_api_and_secret_redaction(tmp_path: Path) -> None:
    cfg = VaultConfig(data_dir=tmp_path / "vault_data", host="127.0.0.1", port=0, open_browser=False)
    app = VaultApp(cfg, token="enrich-api-token")
    srv = VaultHTTPServer(app, host="127.0.0.1", port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    base = f"http://127.0.0.1:{srv.bound_port}"
    auth = {"X-Vault-Token": "enrich-api-token", "Content-Type": "application/json"}

    try:
        # Insert a message with a .txt document attachment
        doc = app.db.media_store.store_bytes(
            b"Quarterly budget approved for Q2 2026.", original_name="budget.txt", mime_type="text/plain"
        )
        app.db.register_media(doc)
        app.db.insert_message(
            chat_jid="120363777@g.us",
            chat_title="Finance Team",
            is_group=True,
            external_id="FIN-1",
            sender_name="You",
            from_me=True,
            timestamp=1739620800.0,
            body="Budget file attached",
            message_type="document",
            media_sha256=doc.sha256,
        )

        # Save API key via POST /api/enrich/config and verify zero raw secret leakage anywhere
        st, _, raw = _http_req(
            f"{base}/api/enrich/config",
            method="POST",
            headers=auth,
            data=json.dumps({"api_key": "sk-super-secret-value-123456", "docs_enabled": True}).encode(),
        )
        assert st == 200
        assert b"sk-super-secret-value-123456" not in raw

        for ep in ("/api/enrich/config", "/api/enrich/status", "/api/settings", "/api/overview"):
            st, _, raw = _http_req(f"{base}{ep}", headers={"X-Vault-Token": "enrich-api-token"})
            assert st == 200
            assert b"sk-super-secret-value-123456" not in raw

        # Trigger enrichment via POST /api/enrich/start
        st, _, raw = _http_req(
            f"{base}/api/enrich/start",
            method="POST",
            headers=auth,
            data=json.dumps({"force": False}).encode(),
        )
        assert st == 200

        assert _wait_until(
            lambda: json.loads(
                _http_req(f"{base}/api/enrich/status", headers={"X-Vault-Token": "enrich-api-token"})[2]
            )["status"] in ("completed", "error")
        )

        # Chat messages API now includes media_ai_text for the document!
        cid = app.db.list_chats()[0]["id"]
        st, _, raw = _http_req(f"{base}/api/chats/{cid}/messages", headers={"X-Vault-Token": "enrich-api-token"})
        assert st == 200
        msgs = json.loads(raw)["messages"]
        assert msgs[0]["media_ai_text"].startswith("[Document] Quarterly budget approved for Q2 2026.")
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()


def test_apple_real_device_name_and_sha1_whatsapp_filter_matching() -> None:
    from types import SimpleNamespace
    from whatsapp_vault.usb_sync import (
        CHATSTORAGE_FILE_IDS,
        matches_whatsapp_backup_file,
    )

    # 1. Apple hyphenated domain-path format (real pymobiledevice3 format!)
    assert matches_whatsapp_backup_file(
        SimpleNamespace(device_name="AppDomainGroup-group.net.whatsapp.WhatsApp.shared-ChatStorage.sqlite", file_name="7c/7c7fba66680ef796b916b067077cc246adacf01d")
    )
    # 2. Apple /.ba/ raw iOS device path format
    assert matches_whatsapp_backup_file(
        SimpleNamespace(device_name="/.ba/mobile/Containers/Shared/AppGroup/ABC/ChatStorage.sqlite", file_name="xx/other")
    )
    assert matches_whatsapp_backup_file(
        SimpleNamespace(device_name="/.b/6/Message/Media/12345@s.whatsapp.net/photo.jpg", file_name="aa/bb")
    )
    # 3. Pure SHA-1 file_name matching even when device_name is opaque!
    assert "7c7fba66680ef796b916b067077cc246adacf01d" in CHATSTORAGE_FILE_IDS
    assert matches_whatsapp_backup_file(
        SimpleNamespace(device_name="/.ba/opaque/path", file_name="UDID/7c/7c7fba66680ef796b916b067077cc246adacf01d")
    )
    # 4. Non-WhatsApp files MUST still be rejected!
    assert not matches_whatsapp_backup_file(
        SimpleNamespace(device_name="HomeDomain-Library/SMS/sms.db", file_name="3d/3d0d7e5fb2ce288813306e4d4636395e047a3d28")
    )
    assert not matches_whatsapp_backup_file(
        SimpleNamespace(device_name="CameraRollDomain-Media/DCIM/100APPLE/IMG_0001.JPG", file_name="11/1111111111111111111111111111111111111111")
    )


def test_has_prior_backup_forces_full_when_chatstorage_payload_missing(tmp_path: Path) -> None:
    from whatsapp_vault.usb_sync import has_prior_backup

    bdir = tmp_path / "UDID123"
    bdir.mkdir()
    (bdir / "Manifest.plist").write_bytes(b"plist")
    # Manifest.plist alone without ChatStorage payload must return False so next run recovers cleanly!
    assert not has_prior_backup(tmp_path, "UDID123")
    # Once actual ChatStorage SHA-1 file exists on disk, incremental mode is enabled
    fid = "7c7fba66680ef796b916b067077cc246adacf01d"
    (bdir / fid[:2]).mkdir()
    (bdir / fid[:2] / fid).write_bytes(b"sqlite")
    assert has_prior_backup(tmp_path, "UDID123")


def test_locked_phone_retries_same_request_until_unlocked(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    try:
        mgr = USBSyncManager(db, tmp_path / "staging")
        modules = _install_fake_pymobiledevice3([])
        service = modules["pymobiledevice3.services.mobilebackup2"].Mobilebackup2Service
        attempts = []

        async def backup(client, **kwargs):
            attempts.append((client, client.lockdown.udid, kwargs["password"], kwargs["full"]))
            if len(attempts) == 1:
                raise RuntimeError("Device locked (MBErrorDomain/208)")
            if len(attempts) == 2:
                raise RuntimeError({"ErrorCode": 208, "ErrorDescription": "Device locked"})

        def wait(seconds):
            assert seconds == 5
            assert mgr.get_state()["phase"] == "waiting_unlock"
            return False

        service.backup = backup
        with patch.dict(sys.modules, modules), patch.object(mgr._cancel_event, "wait", wait), \
                patch.object(mgr, "_begin_transfer", return_value=False) as begin:
            assert mgr._run_direct_pymobiledevice3(mgr.staging_root, "PHONE", True, False, "secret") == "PHONE"
        begin.assert_called_once()
        assert len({entry[0] for entry in attempts}) == 3
        assert [entry[1:] for entry in attempts] == [("PHONE", "secret", False)] * 3
        assert "secret" not in str(mgr.get_state())
    finally:
        db.close()


def test_cancel_while_waiting_for_unlock(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    try:
        mgr = USBSyncManager(db, tmp_path / "staging")
        modules = _install_fake_pymobiledevice3([])
        service = modules["pymobiledevice3.services.mobilebackup2"].Mobilebackup2Service

        async def backup(client, **kwargs):
            raise RuntimeError("Device locked (MBErrorDomain/208)")

        service.backup = backup
        with patch.dict(sys.modules, modules), patch("whatsapp_vault.usb_sync.is_pymobiledevice3_available", return_value=True):
            mgr.start_backup(udid="PHONE")
            assert _wait_until(lambda: mgr.get_state()["phase"] == "waiting_unlock")
            mgr.cancel()
            assert _wait_until(lambda: mgr.get_state()["status"] == "cancelled", timeout_s=2)
    finally:
        db.close()
