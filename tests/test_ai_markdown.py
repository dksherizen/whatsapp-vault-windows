"""Folder portability, fidelity, privacy and recovery with synthetic attachments."""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import ai_archive as archive
from whatsapp_vault.ai_markdown import AGENTS_GUIDE, CLAUDE_GUIDE
from whatsapp_vault.cloud_sync import sync_with_shared_folder, validate_sync_folder
from whatsapp_vault.db import VaultDB


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "local" / "vault.db")) as db:
        yield db


def attachment(db, suffix="opus", data=b"voice fixture"):
    stored = db.media_store.store_bytes(data, original_name=f"private-source-name.{suffix}")
    db.register_media(stored)
    return stored


def seed(db):
    voice = attachment(db)
    image = attachment(db, "jpg", b"photo fixture")
    doc = attachment(db, "pdf", b"document fixture")
    hidden = attachment(db, "jpg", b"excluded photo")
    db.upsert_media_enrichment(voice.sha256, kind="voice", transcript="Meet at noon.\nGate C.")
    db.upsert_media_enrichment(image.sha256, kind="image", summary="Blue sign", extracted_text="Platform 3")
    db.upsert_media_enrichment(doc.sha256, kind="document", extracted_text="Page one\nPage two")
    db.upsert_media_enrichment(hidden.sha256, kind="image", summary="Private image text")
    db.insert_message(chat_jid="personal@g.us", chat_title="Secret group", timestamp=2,
                      body="Private reply", external_id="ref", sender_name="Private author",
                      message_type="image", media_sha256=hidden.sha256)
    db.insert_message(chat_jid="personal@g.us", timestamp=3, body="Private caption",
                      message_type="voice", media_sha256=voice.sha256)
    cid = db.upsert_chat("office@g.us", "Office 🎧")
    db.insert_message(chat_jid="office@g.us", timestamp=1735689599, sender_name="Kai",
                      body="Question?\n第二行", external_id="question")
    db.insert_message(chat_jid="office@g.us", timestamp=1735689600, from_me=True,
                      reply_to_external_id="question", reply_preview="Question?",
                      reactions=[{"emoji": "🎉", "sender": "Kai"}], message_type="voice", media_sha256=voice.sha256)
    db.insert_message(chat_jid="office@g.us", timestamp=1735689600, sender_name="Kai",
                      media_caption="Map", body="See the sign", message_type="image", media_sha256=image.sha256)
    db.insert_message(chat_jid="office@g.us", timestamp=1735689601, reply_to_external_id="ref",
                      message_type="document", media_sha256=doc.sha256)
    db.insert_message(chat_jid="work@g.us", chat_title="Logistics", timestamp=1735690000,
                      message_type="voice", media_sha256=voice.sha256)
    db.set_sync_filter(mode="selected", allowed_chat_ids=[cid], name_patterns=["logis"])
    return voice, image, doc


def verify_links(root, allowed_root):
    checked = 0
    for page in [root / "INDEX.md", *(root / "Chats").rglob("*.md")]:
        text = page.read_text(encoding="utf-8")
        for link in re.findall(r"\]\(([^)]+)\)", text):
            path, _, fragment = link.partition("#")
            target = (page.parent / path).resolve() if path else page
            assert target.is_relative_to(allowed_root) and target.is_file(), link
            if fragment:
                headings = re.findall(r"^#+ (.+)$", target.read_text(encoding="utf-8"), re.MULTILINE)
                assert fragment in {h.lower().replace(" ", "-") for h in headings}
            checked += 1
    assert checked > 20


def assert_private_data_excluded(root):
    combined = b"".join(f.read_bytes() for f in root.rglob("*") if f.is_file())
    for private in (b"Secret group", b"Private", b"personal@g.us", b"excluded photo",
                    b"private-source-name", b"provider-secret", str(root.parent).encode()):
        assert private not in combined


def test_live_media_lookup_links_to_original_and_refreshes_only_affected_month(db):
    root = db.db_path.parent / "ai-archive"
    stored = db.media_store.store_bytes(b"original bytes", original_name="Invoice.pdf", mime_type="application/pdf")
    db.register_media(stored)
    path = db.media_store.root / stored.rel_path
    before = path.stat().st_mtime_ns
    db.insert_message(chat_jid="group@g.us", chat_title="Team", timestamp=1735689599, body="Earlier text")
    msg = db.insert_message(chat_jid="group@g.us", sender_name="Jo", timestamp=1735689600,
                            media_sha256=stored.sha256, media_caption="Oak Street", message_type="document")
    archive.build_ai_archive(db, root)
    index = json.loads((root / "index.json").read_bytes())
    assert (root / index["attachment_guide"]).read_text(encoding="utf-8") == AGENTS_GUIDE
    chat, = index["chats"]
    assert chat["media_months"] == {"2025-01": 1}
    assert "Media.md#2025-01" in (root / chat["markdown_index"]).read_text(encoding="utf-8")
    page = root / chat["media_index"]
    text = page.read_text(encoding="utf-8")
    for field in ("Team", "2025-01-01 00:00:00 UTC", "Jo", "Invoice.pdf", "application/pdf",
                  "Oak Street", f"2025-01.md#message-{msg.message_id}", f"../../../media/{stored.rel_path}"):
        assert field in text
    assert "## 2025-01\n" in text and "## 2024-12\n" not in text
    assert archive.build_ai_archive(db, root).files_written == 0
    with closing(sqlite3.connect(db.db_path)) as conn:
        conn.execute("UPDATE media SET original_name=?", (r"C:\local\private\new[link](bad).pdf",))
        conn.commit()
    report = archive.build_ai_archive(db, root)
    assert report.months_reused == 1
    changed = page.read_text(encoding="utf-8")
    assert "Invoice.pdf" not in changed and r"new\[link\](bad).pdf" in changed and "private" not in changed
    assert path.read_bytes() == b"original bytes" and path.stat().st_mtime_ns == before


def test_index_upgrade_reuses_transcripts_and_refreshes_media_page(db, monkeypatch):
    from whatsapp_vault import archive_reuse

    root = db.db_path.parent / "ai-archive"
    item = attachment(db)
    db.insert_message(chat_jid="1", timestamp=1, message_type="audio", media_sha256=item.sha256)
    db.insert_message(chat_jid="1", timestamp=2, body="Unrelated")
    archive.build_ai_archive(db, root)
    rendered = []
    project = archive.message_csv_row

    def count(message, chat):
        rendered.append(message["id"])
        return project(message, chat)

    monkeypatch.setattr(archive_reuse, "_MEDIA_FORMAT", archive_reuse._MEDIA_FORMAT + 1)
    monkeypatch.setattr(archive, "message_csv_row", count)
    assert archive.build_ai_archive(db, root).months_reused == 1
    assert len(rendered) == 1
    assert archive.build_ai_archive(db, root).files_written == 0
    assert len(rendered) == 1


def test_selected_media_index_only_reveals_confirmed_name(db, tmp_path):
    from whatsapp_vault.export_parser import import_whatsapp_txt_content

    import_whatsapp_txt_content(db, "[01/13/25, 9:01] Sam: <attached: Invoice.PDF>",
                                chat_title="Work", media_files={"Invoice.PDF": b"report"})
    cid = db.list_chats()[0]["id"]
    root = tmp_path / "archive"
    archive.build_ai_archive(db, root, allowed_chat_ids=[cid])
    page, = root.glob("Chats/*/Media.md")
    assert "invoice.pdf" in page.read_text(encoding="utf-8")
    with closing(sqlite3.connect(db.db_path)) as conn:
        conn.execute("UPDATE messages SET source='ios_usb'")
        conn.commit()
    archive.build_ai_archive(db, root, allowed_chat_ids=[cid])
    assert "invoice.pdf" not in page.read_text(encoding="utf-8").lower()


def test_live_index_recent_links_respect_scope_and_refresh(db, tmp_path):
    seed(db)
    root = tmp_path / "shared" / "ai-archive"
    scope = db.get_effective_sync_chat_ids()
    archive.build_ai_archive(db, root, allowed_chat_ids=scope)
    catalog = (root / "INDEX.md").read_text(encoding="utf-8")
    recent = catalog.split("## Recent conversations")[1].split("## Archive Summary")[0]
    assert recent.index("Logistics") < recent.index("Office")
    assert "Secret group" not in catalog
    for link in re.findall(r"\]\((Chats/[^)]+)\)", recent):
        assert (root / link).is_file() and link.endswith("2025-01.md")
    db.insert_message(chat_jid="office@g.us", timestamp=1738368000, body="Follow up")
    archive.build_ai_archive(db, root, allowed_chat_ids=scope)
    updated = (root / "INDEX.md").read_text(encoding="utf-8")
    assert updated.index("Office") < updated.index("Logistics")
    assert "2025-02.md" in updated
    assert archive.build_ai_archive(db, root, allowed_chat_ids=scope).files_written == 0


@pytest.mark.parametrize("include_media", [False, True])
def test_standalone_folder_is_portable_selected_and_complete(db, tmp_path, include_media):
    media = seed(db)
    db.set_setting("enrich_api_key", "provider-secret")
    db.set_setting("ai_archive_enabled", "0")
    report = archive.create_ai_folder(db, include_media=include_media)
    assert report["filtered"] and report["messages_indexed"] == 5 and report["chats_total"] == 2
    assert not db.get_setting("last_ai_archive_ts")
    assert not (db.db_path.parent / "ai-archive").exists()
    root = Path(report["target_dir"]).rename(tmp_path / "New place #1")
    assert not (root / ".ai-archive-state.json").exists()
    assert not list(root.rglob("*.db"))
    assert_private_data_excluded(root)
    verify_links(root, root)
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == AGENTS_GUIDE
    assert (root / "CLAUDE.md").read_text(encoding="utf-8") == CLAUDE_GUIDE
    doc = json.loads((root / "index.json").read_text(encoding="utf-8"))
    assert doc["sync_scope"] == "selected"
    assert doc["totals"]["media_references"] == doc["totals"]["media_enriched"] == 4
    office = next(ch for ch in doc["chats"] if ch["chat_name"] == "Office 🎧")
    dec, jan = [root / p for p in office["markdown_files"]]
    assert "Question?\n    第二行" in dec.read_text(encoding="utf-8")
    text = jan.read_text(encoding="utf-8")
    assert text.count("## 2025-01-01") == 1
    assert text.index("Meet at noon.") < text.index("Blue sign") < text.index("Page one")
    for expected in ("Reply to Kai", "🎉(Kai)", "Gate C.", "Map", "See the sign",
                     "Platform 3", "Page one\n    Page two"):
        assert expected in text
    with (root / office["monthly_files"][1]).open(newline="", encoding="utf-8") as fp:
        paths = [row["media_rel_path"] for row in csv.DictReader(fp)]
    if include_media:
        assert doc["media_location"] == "media"
        assert paths == ["media/" + item.rel_path for item in media]
        assert report["media_files"] == len(list(root.glob("media/*/*"))) == len(media)
        assert report["media_bytes"] == sum(item.size_bytes for item in media)
        for item in media:
            original = db.media_store.root / item.rel_path
            copied = root / "media" / item.rel_path
            assert copied.read_bytes() == original.read_bytes()
            assert not original.samefile(copied)
    else:
        assert doc["media_location"] is None
        assert paths == ["", "", ""]
        assert "original omitted" in text and "/media/" not in text
        assert report["media_files"] == report["media_bytes"] == 0
        assert not (root / "media").exists()


def test_live_and_shared_pages_repair_prune_and_link_without_copy(db, tmp_path, monkeypatch):
    seed(db)
    shared = tmp_path / "share"
    live = db.db_path.parent / "ai-archive"
    monkeypatch.setattr(archive, "_CSV_BUFFER_BYTES", 1)
    archive.build_ai_archive(db, live)
    verify_links(live, live.parent)
    assert not (live / "media").exists()
    sync_with_shared_folder(db, shared)
    mirror = shared / "ai-archive"
    assert_private_data_excluded(mirror)
    verify_links(mirror, shared)
    page = next(mirror.glob("Chats/office__*/2025-01.md"))
    original = page.read_bytes()
    page.write_bytes(b"Private delayed copy")
    selected = db.get_effective_sync_chat_ids()
    assert archive.build_ai_archive(db, mirror, allowed_chat_ids=selected).files_written >= 1
    assert page.read_bytes() == original
    assert not archive.build_ai_archive(db, mirror, allowed_chat_ids=selected).files_written
    user_notes = page.with_name("Notes.md")
    user_notes.write_bytes(b"hand-written notes")
    abandoned = page.with_name(".Media.md.12345678.tmp")
    abandoned.write_bytes(b"Private delayed copy")
    os.utime(abandoned, (1600000000, 1600000000))
    archive.build_ai_archive(db, mirror, allowed_chat_ids=[])
    assert [p for p in mirror.glob("Chats/*/*")] == [user_notes]
    assert user_notes.read_bytes() == b"hand-written notes"
    # Version 2 applies the outgoing selection to local AI access too.
    assert_private_data_excluded(live)
    assert "Office" in (live / "INDEX.md").read_text(encoding="utf-8")
    assert db.get_chat_by_jid("personal@g.us")["title"]=="Secret group"
    assert "Office" not in (mirror / "INDEX.md").read_text(encoding="utf-8")
    assert_private_data_excluded(mirror)


@pytest.mark.parametrize("failure", ["digest", "size", "missing", "disk", "scope", "invalid-path"])
def test_failed_copy_never_publishes_or_touches_previous_folder(db, monkeypatch, failure):
    voice, image, _ = seed(db)
    previous = Path(archive.create_ai_folder(db)["target_dir"])
    before = (previous / "index.json").read_bytes()
    path = db.media_store.root / image.rel_path
    reason = ValueError
    if failure == "digest":
        path.write_bytes(b"X" * image.size_bytes)
    elif failure == "size":
        path.write_bytes(b"X")
    elif failure == "missing":
        path.unlink()
    elif failure == "disk":
        monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    elif failure == "scope":
        copy = archive._copy_originals

        def change_scope(*args):
            total = copy(*args)
            db.set_sync_filter(mode="all")
            return total

        reason = RuntimeError
        monkeypatch.setattr(archive, "_copy_originals", change_scope)
    else:
        with closing(sqlite3.connect(db.db_path)) as conn:
            conn.execute("UPDATE media SET rel_path='../vault.db' WHERE sha256=?", (voice.sha256,))
            conn.commit()
    with pytest.raises(reason):
        archive.create_ai_folder(db, include_media=True)
    assert list(previous.parent.iterdir()) == [previous]
    assert (previous / "index.json").read_bytes() == before
    assert db.media_store.verify_file(voice.rel_path, voice.sha256)


def test_markdown_neutralizes_active_markup_and_preserves_user_guide(db):
    item = attachment(db, "html", b"synthetic")
    db.upsert_media_enrichment(item.sha256, kind="document", status="failed", extracted_text="discard me")
    db.insert_message(chat_jid="1", timestamp=10, sender_name="Sender\n# false heading",
                      chat_title="Spoof](https://invalid)\n<img>", message_type="document",
                      body="![image](https://invalid)\n\n```\r# spoof\n<script>", media_sha256=item.sha256)
    live = db.db_path.parent / "ai-archive"
    live.mkdir()
    (live / "CLAUDE.md").write_bytes(b"my custom instructions")
    (live / "AGENTS.md").write_bytes(b"my agent instructions")
    archive.build_ai_archive(db, live, full_rebuild=True)
    assert (live / "CLAUDE.md").read_bytes() == b"my custom instructions"
    assert (live / "AGENTS.md").read_bytes() == b"my agent instructions"
    root = Path(archive.create_ai_folder(db, include_media=True)["target_dir"])
    assert (root / "CLAUDE.md").read_text(encoding="utf-8") == CLAUDE_GUIDE
    text = next(root.glob("Chats/*/1970-01.md")).read_text(encoding="utf-8")
    assert "\n    ![image]" in text and "\n    # spoof" in text and "\n    <script>" in text
    assert "\n# false" not in text and "discard me" not in text
    for page in [root / "INDEX.md", *(root / "Chats").rglob("*.md")]:
        lines = page.read_text(encoding="utf-8").splitlines()
        for line in lines:
            if not line.startswith("    "):
                assert "](https:" not in line and "<img>" not in line and ".html)" not in line


def test_snapshot_directory_is_private_and_rejects_redirection(db, tmp_path):
    seed(db)
    parent = db.db_path.parent / "AI Folders"
    for shared in [parent, parent / "subfolder"]:
        with pytest.raises(ValueError):
            validate_sync_folder(db, shared)
    try:
        parent.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("This OS requires additional symlink privileges")
    with pytest.raises(ValueError):
        archive.create_ai_folder(db)
    assert not list(tmp_path.glob("Vault-*"))
