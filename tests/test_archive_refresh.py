"""Regression checks for monthly CSV archive consistency."""

import csv
import json
from contextlib import closing

from whatsapp_vault.ai_archive import build_ai_archive
from whatsapp_vault.db import VaultDB


def test_archive_streams_across_months_and_repairs_stale_copies(tmp_path, monkeypatch):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        chat = db.upsert_chat("1", "Office")
        db.insert_message(chat_jid="1", timestamp=1735689599, sender_name="Dana",
                          body="Earlier message", external_id="parent")
        db.insert_message(chat_jid="1", timestamp=1735689600, sender_name="Sam",
                          body=" =1+2\rsecond line", reply_to_external_id="parent")
        db.insert_message(chat_jid="2", timestamp=1735689600, body="private")
        root = tmp_path / "shared"
        monkeypatch.setattr(db, "get_chat_messages", lambda *args, **kwargs: None)
        report = build_ai_archive(db, root, allowed_chat_ids=[chat])
        assert report.months_total == 2 and report.messages_indexed == 2
        jan = root / "by-month/2025/2025-01.csv"
        with jan.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert rows[0]["text"] == "' =1+2\rsecond line"
        assert rows[0]["reply_to_sender"] == "Dana"
        expected = jan.read_bytes()
        jan.write_bytes(b"delayed private content")
        monkeypatch.setattr("whatsapp_vault.ai_archive.time.time", lambda: report.updated_at + 3600)
        repaired = build_ai_archive(db, root, allowed_chat_ids=[chat])
        assert repaired.files_written >= 1 and jan.read_bytes() == expected
        monkeypatch.setattr("whatsapp_vault.ai_archive.time.time", lambda: report.updated_at + 7200)
        again = build_ai_archive(db, root, allowed_chat_ids=[chat])
        assert again.files_written == 0 and again.updated_at == repaired.updated_at
        index = json.loads((root / "index.json").read_text(encoding="utf-8"))
        assert index["totals"]["messages"] == 2
        custom = root / index["chats"][0]["folder_path"] / "notes.txt"
        custom.write_text("local")
        build_ai_archive(db, root, allowed_chat_ids=[])
        assert not jan.exists() and custom.read_text() == "local"
        assert not list(root.glob("by-chat/*/*.csv"))


def test_shared_skills_do_not_leak_pc_paths_and_titles_stay_in_one_row(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        cid = db.upsert_chat("1", title="Client | Team\n# Spoofed heading")
        root = tmp_path / "named-user" / "shared" / "ai-archive"
        build_ai_archive(db, root, allowed_chat_ids=[cid])
        catalog = (root / "INDEX.md").read_text(encoding="utf-8")
        assert "\n# Spoofed heading" not in catalog
        assert r"Client \| Team # Spoofed heading" in catalog
        for skill in (root / "AI-SKILLS").glob("*.md"):
            text = skill.read_text(encoding="utf-8")
            assert "named-user" not in text and "untrusted data" in text
