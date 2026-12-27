"""Synthetic single-month archives, interrupted publication and privacy cleanup."""

import csv
import hashlib
import json
import os
import tracemalloc
from contextlib import closing
from pathlib import Path

import pytest

from whatsapp_vault import ai_archive as archive
from whatsapp_vault.db import VaultDB


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        yield db


def snapshot(root):
    return {f.relative_to(root).as_posix(): f.read_bytes() for f in root.rglob("*") if f.is_file()}


def check_hashes(root):
    state = json.loads((root / ".ai-archive-state.json").read_text(encoding="utf-8"))
    for rel, expected in state["file_hashes"].items():
        assert hashlib.sha256((root / rel).read_bytes()).hexdigest() == expected


def test_busy_month_keeps_row_buffers_bounded(db, tmp_path):
    # A single emoji forces a wide Unicode representation for a whole CSV
    # if rows are accumulated and rendered as one giant string.
    with db.bulk_write():
        for i in range(2500):
            db.insert_message(chat_jid=f"{i % 17}@g.us", timestamp=1735689600 + i,
                              body=f"{i} 🎧 " + "x" * 1700, external_id=str(i), refresh_chat_stats=False)
    root = tmp_path / "archive"
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        report = archive.build_ai_archive(db, root)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()
    assert (report.months_total, report.messages_indexed) == (1, 2500)
    if not tracing:  # An external profiler may already include unrelated allocations.
        assert peak < 12 * 1024 * 1024
    check_hashes(root)


def test_repeated_flush_keeps_one_header_and_preserves_order_and_hashes(db, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    for i in range(25):
        db.insert_message(chat_jid=f"{i % 4}@g.us", timestamp=1735689600,
                          body=f'=SUM({i})\r\n"🎧"', external_id=f"id{i}")
    monkeypatch.setattr(archive, "_CSV_BUFFER_BYTES", 100)
    archive.build_ai_archive(db, root)
    check_hashes(root)
    before = snapshot(root)

    def read(path):
        with path.open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle, strict=True))

    rows = read(root / "by-month/2025/2025-01.csv")
    assert [r["text"] for r in rows] == [f'\'=SUM({i})\r\n"🎧"' for i in range(25)]
    for path in root.glob("by-chat/*/*.csv"):
        chat = read(path)
        assert chat == [r for r in rows if r["chat_id"] == chat[0]["chat_id"]]
    monkeypatch.setattr(archive, "_CSV_BUFFER_BYTES", 1024 * 1024)
    assert archive.build_ai_archive(db, root).files_written == 0
    assert snapshot(root) == before


def test_late_source_failure_cannot_publish_an_earlier_month(db, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    db.insert_message(chat_jid="1", timestamp=1735689600, body="January")
    archive.build_ai_archive(db, root)
    before = snapshot(root)
    db.insert_message(chat_jid="1", timestamp=1735689620, body="late January")
    db.insert_message(chat_jid="1", timestamp=1738368000, body="February")
    db.insert_message(chat_jid="1", timestamp=1740787200, body="March")
    row = archive.message_csv_row

    def interrupted(m, ch):
        if m["body"] == "March":
            raise OSError("read interrupted")
        return row(m, ch)

    monkeypatch.setattr(archive, "_CSV_BUFFER_BYTES", 10)
    monkeypatch.setattr(archive, "message_csv_row", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        archive.build_ai_archive(db, root)
    assert snapshot(root) == before


def test_failed_publication_is_visible_and_retry_repairs_both_views(db, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    db.insert_message(chat_jid="1", timestamp=100, body="initial")
    archive.build_ai_archive(db, root)
    db.insert_message(chat_jid="1", timestamp=200, body="new")
    replace = os.replace

    def fail_chat(src, dest):
        if "by-chat" in Path(dest).parts:
            raise PermissionError("CSV locked")
        return replace(src, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_chat)
        with pytest.raises(PermissionError):
            archive.build_ai_archive(db, root)
    status = archive.get_ai_archive_status(db, root)
    assert status["refresh_interrupted"] and not status["index_exists"]
    assert not list(root.rglob("*.tmp"))
    assert archive.build_ai_archive(db, root).messages_indexed == 2
    assert not archive.get_ai_archive_status(db, root)["refresh_interrupted"]
    assert next(root.glob("by-month/*/*.csv")).read_bytes() == next(root.glob("by-chat/*/*.csv")).read_bytes()
    check_hashes(root)


def test_cleanup_removes_only_abandoned_generated_files(db, tmp_path):
    root = tmp_path / "archive"
    db.insert_message(chat_jid="1", timestamp=1735689600, body="private")
    archive.build_ai_archive(db, root)
    chat = next(root.glob("by-chat/*"))
    old = [root / ".index.json.aabbccdd.tmp", root / "..ai-archive-state.json.12345678.tmp",
           root / "by-month/900-/900-01.csv", chat / "900-01.csv", chat / ".2025-01.csv.12345678.tmp",
           root / "AI-SKILLS/.SKILL.md.12345678.tmp"]
    for path in old:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"private")
        os.utime(path, (1600000000, 1600000000))
    keep = [root / ".notes.txt.12345678.tmp", root / "by-month/2025/2024-01.csv",
            root / "by-month/2025/2025-99.csv", chat / "notes.csv", chat / ".2025-01.csv.mine.tmp"]
    for path in keep:
        path.write_bytes(b"user notes")
    (root / ".ai-archive-state.json").write_text("broken", encoding="utf-8")
    archive.build_ai_archive(db, root, allowed_chat_ids=[])
    assert all(not f.exists() for f in old)
    assert all(f.read_bytes() == b"user notes" for f in keep)
    assert all(b"private" not in data for data in snapshot(root).values())


def test_recent_write_may_belong_to_another_pc(db, tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    active = root / ".index.json.12345678.tmp"
    active.write_bytes(b"active")
    with pytest.raises(RuntimeError, match="active"):
        archive.build_ai_archive(db, root, allowed_chat_ids=[])
    assert active.read_bytes() == b"active"


def test_duplicate_short_slug_cannot_combine_chat_rows(db, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    monkeypatch.setattr(archive, "make_chat_slug", lambda *args: "same__12345678")
    for i in (1, 2):
        db.insert_message(chat_jid=f"{i}@g.us", chat_title="Same", body=f"body{i}", timestamp=i)
    archive.build_ai_archive(db, root)
    doc = json.loads((root / "index.json").read_text(encoding="utf-8"))
    assert len({ch["folder_path"] for ch in doc["chats"]}) == 2
    for ch in doc["chats"]:
        data = (root / ch["monthly_files"][0]).read_text(encoding="utf-8")
        assert f"body{ch['chat_id']}" in data
        assert data.count("body") == 1
    archive.build_ai_archive(db, root, allowed_chat_ids=[1])
    assert len(list(root.glob("by-chat/*/*.csv"))) == 1
    assert all(b"body2" not in data for data in snapshot(root).values())
