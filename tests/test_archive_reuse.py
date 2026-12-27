"""Disk use, snapshot consistency and separation from private export data."""

import sqlite3
from contextlib import closing
from zipfile import ZipFile

import pytest

from whatsapp_vault import ai_archive as archive
from whatsapp_vault.db import VaultDB
from whatsapp_vault.exporter import export_zip_bundle


@pytest.fixture
def vault(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        db.insert_message(chat_jid="team@g.us", timestamp=100, body="January", external_id="one")
        db.insert_message(chat_jid="team@g.us", timestamp=2678400, body="February", external_id="two")
        root = tmp_path / "ai-archive"
        archive.build_ai_archive(db, root)
        yield db, root


def test_reused_months_are_never_rendered_or_spooled(vault, monkeypatch):
    db, root = vault
    rendered, written = [], []
    render, append = archive.message_csv_row, archive._MessageFiles._append

    def observe(message, chat):
        rendered.append(message["body"])
        return render(message, chat)

    def write(self, path, *args):
        written.append(path)
        return append(self, path, *args)

    monkeypatch.setattr(archive, "message_csv_row", observe)
    monkeypatch.setattr(archive._MessageFiles, "_append", write)
    assert archive.build_ai_archive(db, root).messages_reused == 2
    assert not rendered and not written
    db.insert_message(chat_jid="team@g.us", timestamp=2678401, body="New February")
    report = archive.build_ai_archive(db, root)
    assert report.messages_reused == report.months_reused == 1
    assert rendered == ["February", "New February"]
    assert len(set(written)) == 3 and all("1970-02" in name for name in written)
    rendered.clear()
    full = archive.build_ai_archive(db, root, full_rebuild=True)
    assert not full.messages_reused and not full.months_reused
    assert rendered == ["January", "February", "New February"]


def test_replay_reads_the_same_snapshot_even_after_another_import(vault, monkeypatch):
    db, root = vault
    db.insert_message(chat_jid="team@g.us", timestamp=2678401, body="First update")
    changed = archive.ArchiveReuse.changed

    def arrive(self):
        # Between checking row inputs and querying the affected month, commit
        # an edit to a previously selected row and an out-of-order new message.
        with closing(sqlite3.connect(db.db_path)) as conn:
            conn.execute("UPDATE messages SET body = 'Corrected' WHERE external_id = 'two'")
            conn.commit()
        db.insert_message(chat_jid="team@g.us", timestamp=2678400.1, body="Second update")
        return changed(self)

    with monkeypatch.context() as patch:
        patch.setattr(archive.ArchiveReuse, "changed", arrive)
        report = archive.build_ai_archive(db, root)
    page = next(root.glob("Chats/*/1970-02.md"))
    assert report.messages_indexed == 3 and report.messages_reused == 1
    assert b"February" in page.read_bytes() and b"Second update" not in page.read_bytes()
    report = archive.build_ai_archive(db, root)
    assert report.messages_indexed == 4 and report.messages_reused == 1
    assert b"Corrected" in page.read_bytes() and b"Second update" in page.read_bytes()


def test_private_receipts_are_disposable_and_never_published(vault, tmp_path):
    db, root = vault
    key = "archive_receipts.local"
    values = db.get_setting(key).splitlines()
    assert len(values) == 2
    assert key not in db.get_all_settings(redact_secrets=True)
    assert key not in db.get_all_settings()
    for f in root.rglob("*"):
        if f.is_file():
            assert all(value.encode() not in f.read_bytes() for value in values)
    with ZipFile(export_zip_bundle(db, tmp_path / "download.zip")) as zf:
        target = tmp_path / "portable.db"
        target.write_bytes(zf.read("vault.db"))
    with closing(sqlite3.connect(target)) as conn:
        assert not conn.execute("SELECT * FROM settings WHERE key LIKE 'archive_receipts.%'").fetchall()
    db.set_setting(key, "unusable cache")
    repaired = archive.build_ai_archive(db, root)
    assert not repaired.messages_reused
    assert db.get_setting(key).splitlines() == values
    assert archive.build_ai_archive(db, root).messages_reused == 2
