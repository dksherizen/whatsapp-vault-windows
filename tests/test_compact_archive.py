"""Regression tests for the one-way, messages-only synced folder."""
import csv
from datetime import datetime

import pytest

from whatsapp_vault import compact_archive as compact
from whatsapp_vault.cloud_sync import validate_sync_folder
from whatsapp_vault.db import VaultDB


@pytest.fixture
def vault(tmp_path):
    db = VaultDB(tmp_path / "private" / "vault.db")
    try:
        yield db
    finally:
        db.close()


def insert(db, name, year, month, body, **kwargs):
    return db.insert_message(chat_jid=name + "@g.us", chat_title=name, body=body,
                             timestamp=datetime(year, month, 12, 12).timestamp(), **kwargs)


def test_incremental_selected_messages_only(vault, tmp_path):
    dest = tmp_path / "OneDrive"
    media = vault.media_store.store_bytes(b"ORIGINAL", original_name="photo.jpg", mime_type="image/jpeg")
    vault.register_media(media)
    year = datetime.now().year
    insert(vault, "Family", year-1, 2, "Hi", external_id="hi")
    insert(vault, "Family", year-1, 3, "Hi again")
    insert(vault, "Family", year, 1, "", media_sha256=media.sha256, message_type="image",
           media_caption="caption", from_me=True, reply_to_external_id="hi")
    insert(vault, "Family", year, 2, "=danger")
    insert(vault, "Hidden", year, 1, "private")
    vault.set_sync_filter(mode="selected", allowed_chat_ids=[1])
    report = compact.publish(vault, str(dest))
    assert report["messages"] == 4 and report["chats"] == 1 and report["csv_files"] == 3
    prior = {p.name: p.stat().st_mtime_ns for p in dest.iterdir()}
    assert len(prior) == 7 and f"WhatsApp Vault {year-1}.csv" in prior
    assert report["media_csv_files"] == 1 and report["media_references"] == 1
    for f in dest.iterdir():
        data = f.read_text(encoding="utf-8")
        assert not any(x in data for x in ("private", "Hidden", "photo.jpg", "ORIGINAL", media.sha256))
    with (dest / f"WhatsApp Vault {year}-01.csv").open(encoding="utf-8", newline="") as f:
        assert list(csv.reader(f))[1][1:] == ["Family", "Me", "[media] caption", "Hi"]
    assert "'=danger" in (dest / f"WhatsApp Vault {year}-02.csv").read_text()
    assert compact.publish(vault)["written"] == 0
    insert(vault, "Family", year, 2, "changed")
    assert compact.publish(vault)["written"] == 2
    assert {p.name for p in dest.iterdir() if p.stat().st_mtime_ns != prior[p.name]} <= {
        compact.INDEX, f"WhatsApp Vault {year}-02.csv"}
    assert (vault.media_store.root / media.rel_path).read_bytes() == b"ORIGINAL"


def test_media_records_point_to_selected_context_and_local_index(vault, tmp_path, monkeypatch):
    from whatsapp_vault.ai_archive import build_ai_archive

    dest = tmp_path / "Cloud"
    live = vault.db_path.parent / "ai-archive"
    media = vault.media_store.store_bytes(b"private contents", original_name="hidden-name.pdf")
    vault.register_media(media)
    insert(vault, "Private", 2023, 4, "do not share", media_sha256=media.sha256)
    insert(vault, "Work", 2023, 1, "two\nlines")
    insert(vault, "Work", 2023, 2, "invoice", media_sha256=media.sha256, sender_name="Joey",
           message_type="document")
    insert(vault, "Work", 2023, 3, "other", media_sha256=media.sha256, from_me=True)
    insert(vault, "Work", 2023, 4, "@example", message_type="voice", sender_name="=evil")
    vault.set_sync_filter(mode="selected", allowed_chat_ids=[2])
    build_ai_archive(vault, live)
    monkeypatch.setattr(compact, "MAX_BYTES", 278)
    report = compact.publish(vault, str(dest))
    assert report["media_references"] == 3 and report["media_csv_files"] > 1
    assert not (dest / "media").exists()
    records = []
    for item in sorted(dest.glob("WhatsApp Vault media *.csv")):
        assert item.stat().st_size <= compact.MAX_BYTES
        assert item.name in (dest / compact.INDEX).read_text(encoding="utf-8")
        with item.open(encoding="utf-8", newline="") as stream:
            records.extend(csv.DictReader(stream))
    assert [r["sender"] for r in records] == ["Joey", "Me", "'=evil"]
    assert records[-1]["excerpt"] == "'@example" and not records[-1]["live archive lookup"]
    for row in records:
        with (dest / row["message CSV"]).open(encoding="utf-8", newline="") as stream:
            message = list(csv.reader(stream))[int(row["record"])]
        assert message[1:3] == ["Work", row["sender"]] and "[media]" in message[3]
    for row in records[:2]:
        page, ident = row["live archive lookup"].split("#attachment-")
        assert f"## Attachment {ident}" in (live / page).read_text(encoding="utf-8")
    assert records[0]["live archive lookup"] != records[1]["live archive lookup"]
    assert compact.publish(vault)["written"] == 0
    text = "".join(p.read_text(encoding="utf-8") for p in dest.iterdir())
    assert all(secret not in text for secret in ["hidden-name", "private contents", "do not share", media.sha256])
    vault.set_sync_filter(mode="selected", allowed_chat_ids=[])
    compact.publish(vault)
    assert not list(dest.glob("*.csv"))
    assert (vault.media_store.root / media.rel_path).read_bytes() == b"private contents"


def test_upgrade_only_the_original_generated_guide_and_protect_edited_index(vault, tmp_path):
    folder = tmp_path / "Synced"
    folder.mkdir()
    guide = folder / "AGENTS.md"
    guide.write_bytes(compact.PREVIOUS_AGENT_GUIDE.encode())
    insert(vault, "Work", 2022, 3, "Recording", message_type="voice")
    compact.publish(vault, str(folder))
    assert "live archive lookup" in guide.read_text(encoding="utf-8")
    guide.write_text("custom")
    assert compact.publish(vault)["written"] == 0
    assert guide.read_text() == "custom"
    sidecar, = folder.glob("WhatsApp Vault media *.csv")
    sidecar.write_text("my edits")
    assert "compact_error" in compact.refresh(vault)
    assert sidecar.read_text() == "my edits"


def test_byte_limit_privacy_cleanup_and_offline_retry(vault, tmp_path, monkeypatch):
    dest = tmp_path / "Dropbox"
    monkeypatch.setattr(compact, "MAX_BYTES", 155)
    for i in range(5):
        insert(vault, "Work", 2024, 3, str(i)+"🙂"*10)
    report = compact.publish(vault, str(dest))
    assert report["csv_files"] == 5
    assert all(p.stat().st_size <= 155 for p in dest.glob("*.csv"))
    assert len(list(dest.glob("* part *.csv"))) == 5
    (dest / "unrelated.csv").write_text("outside")
    offline = tmp_path / "offline"
    dest.rename(offline)
    vault.set_sync_filter(mode="selected", allowed_chat_ids=[])
    assert compact.status(vault)["pending"]
    assert compact.refresh(vault).get("compact_error") and not dest.exists()
    offline.rename(dest)
    assert compact.refresh(vault)["compact"]["removed"] == 5
    assert not compact.status(vault)["pending"]
    assert (dest / "unrelated.csv").read_text() == "outside"
    assert "Work" not in (dest / compact.INDEX).read_text()


def test_external_edits_and_other_archives_never_overwritten(vault, tmp_path):
    dest = tmp_path / "Google Drive"
    dest.mkdir()
    file = dest / "WhatsApp Vault 2021.csv"
    file.write_text("old export")
    insert(vault, "Work", 2021, 1, "Hello")
    with pytest.raises(ValueError):
        compact.publish(vault, str(dest))
    assert file.read_text() == "old export"
    assert not compact.status(vault)["folder"]
    with pytest.raises(ValueError):
        compact.publish(vault, str(vault.media_store.root / "inner"))
    owned = tmp_path / "dedicated"
    compact.publish(vault, str(owned))
    with pytest.raises(ValueError):
        validate_sync_folder(vault, owned / "multi")
    edited = owned / file.name
    edited.write_text("my edit")
    assert "compact_error" in compact.refresh(vault)
    assert edited.read_text() == "my edit"


@pytest.mark.parametrize("provider", ["Google Drive", "OneDrive", "Dropbox", "Local"])
def test_shared_guide_and_preserved_custom_instructions(vault, tmp_path, provider):
    dest = tmp_path / provider
    dest.mkdir()
    insert(vault, "Team", 2025, 4, "Private text")
    compact.publish(vault, str(dest))
    assert "AGENTS.md" in (dest / "CLAUDE.md").read_text()
    guide = dest / "AGENTS.md"
    assert "WhatsApp Vault index.md" in guide.read_text()
    assert "Private text" not in guide.read_text()
    guide.unlink()
    (dest / "CLAUDE.md").write_text("My instructions")
    assert compact.publish(vault)["written"] == 1
    guide.write_text("Custom rules")
    assert compact.publish(vault)["written"] == 0
    assert guide.read_text() == "Custom rules"
    assert (dest / "CLAUDE.md").read_text() == "My instructions"


def test_failed_write_can_be_retried(vault, tmp_path, monkeypatch):
    dest = tmp_path / "synced"
    insert(vault, "Work", 2020, 2, "first")
    compact.publish(vault, str(dest))
    insert(vault, "Work", 2020, 3, "second")
    write = compact._atomic_write_text

    def interrupt(path, content):
        if path.name == compact.INDEX:
            raise OSError("offline")
        write(path, content)

    monkeypatch.setattr(compact, "_atomic_write_text", interrupt)
    assert "compact_error" in compact.refresh(vault)
    monkeypatch.setattr(compact, "_atomic_write_text", write)
    assert compact.publish(vault)["written"] == 1
    assert compact.publish(vault)["written"] == 0
