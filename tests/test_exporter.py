"""Tests for Offline HTML, JSON, CSV, and Portable ZIP Backup Bundle exporters."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import zipfile
from pathlib import Path

from whatsapp_vault.db import VaultDB
from whatsapp_vault.exporter import export_csv, export_html, export_json, export_zip_bundle


def test_all_exporters_and_zip_bundle(tmp_path: Path) -> None:
    db = VaultDB(tmp_path / "vault.db")
    try:
        img = db.media_store.store_bytes(b"\x89PNG\r\n\x1a\nEXPORT-IMG", original_name="pic.png", mime_type="image/png")
        db.register_media(img)
        db.insert_message(
            chat_jid="15550009999@s.whatsapp.net",
            chat_title="Best Friend",
            external_id="E1",
            sender_name="Best Friend",
            from_me=False,
            timestamp=1736000000.0,
            body="Check <script>alert(1)</script> & photo!",
            message_type="image",
            media_sha256=img.sha256,
            source="ios_usb",
        )

        # 1. HTML (XSS escaped + inline data URI + client search)
        html_str = export_html(db, embed_media=True).decode("utf-8")
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_str
        assert "<script>alert(1)</script>" not in html_str
        assert "data:image/png;base64," in html_str
        assert "@media print" in html_str

        # 2. JSON
        jdoc = json.loads(export_json(db).decode("utf-8"))
        assert jdoc["messages_count"] == 1
        assert jdoc["media_count"] == 1

        # 3. CSV (with UTF-8 BOM)
        csv_bytes = export_csv(db)
        assert csv_bytes.startswith(b"\xef\xbb\xbf")
        rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
        assert len(rows) == 1
        assert rows[0]["chat_title"] == "Best Friend"

        # 4. Portable ZIP bundle
        zpath = export_zip_bundle(db, tmp_path / "bundle.zip")
        assert zpath.is_file()
        with zipfile.ZipFile(zpath, "r") as zf:
            names = set(zf.namelist())
            assert {"manifest.json", "index.html", "archive.json", "archive.csv", "vault.db", "ai-archive/INDEX.md"}.issubset(names)
            assert f"media/{img.rel_path}" in names

            # Verify bundled vault.db is a clean, readable SQLite snapshot
            extracted_db = tmp_path / "extracted.db"
            extracted_db.write_bytes(zf.read("vault.db"))
            conn = sqlite3.connect(str(extracted_db))
            cnt = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            conn.close()
            assert cnt == 1
    finally:
        db.close()
