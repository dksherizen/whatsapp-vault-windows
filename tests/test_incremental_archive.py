"""Incremental live archive results must match a pristine build of the same synthetic vault."""

import csv
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from whatsapp_vault.ai_archive import build_ai_archive
from whatsapp_vault.db import VaultDB

TEAM = "study@g.us"
OTHER = "neighbors@g.us"
JAN, FEB, MAR = 1735689600, 1738368000, 1740787200  # 2025, midnight UTC
STATE = ".ai-archive-state.json"


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        yield vault


def _outputs(root):
    data = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    state = json.loads(data.pop(STATE))
    assert state["file_hashes"] == {path: hashlib.sha256(raw).hexdigest() for path, raw in data.items()}
    # Only the wall-clock time of publication may differ between the public outputs.
    timestamp = json.loads(data["index.json"])["updated_at"]
    data["index.json"] = data["index.json"].replace(timestamp.encode(), b"<publication time>", 1)
    return data


def _compare_full(db, root, allowed=None):
    with TemporaryDirectory(dir=root.parent) as tmp:
        # Rebuilding a second target must not replace the live vault's saved
        # revision. SQLite backup includes the latest committed WAL changes.
        copied = Path(tmp) / "reference.db"
        fresh = Path(tmp) / "reference"
        with closing(sqlite3.connect(db.db_path)) as source, closing(sqlite3.connect(copied)) as target:
            source.backup(target)
        with closing(VaultDB(copied)) as reference:
            build_ai_archive(reference, fresh, allowed_chat_ids=allowed, full_rebuild=True)
        assert _outputs(root) == _outputs(fresh)


def _rows(root, month):
    with (root / "by-month" / month[:4] / f"{month}.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, strict=True))


def _change(db, sql, *values):
    # Edits from another connection don't pass through the importer's deduplication code.
    with closing(sqlite3.connect(db.db_path)) as conn:
        assert conn.execute(sql, values).rowcount == 1
        conn.commit()


@pytest.mark.parametrize("filtered", [False, True])
def test_reuses_whole_months_across_reopen_and_an_append(tmp_path, filtered):
    path = tmp_path / "vault.db"
    root = tmp_path / ("ai-archive" if filtered else "mirror")
    with closing(VaultDB(path)) as vault:
        cid = vault.upsert_chat(TEAM, "Study")
        allowed = [cid] if filtered else None
        for i, ts in enumerate((JAN, JAN + 60, FEB)):
            vault.insert_message(chat_jid=TEAM, timestamp=ts, body=f"Lesson {i}")
        if filtered:
            vault.insert_message(chat_jid=OTHER, timestamp=JAN, body="Outside the selection")
        first = build_ai_archive(vault, root, allowed_chat_ids=allowed)
        assert (first.months_reused, first.messages_reused) == (0, 0)
        before = _outputs(root)
        again = build_ai_archive(vault, root, allowed_chat_ids=allowed)
        assert (again.months_reused, again.messages_reused, again.files_written) == (2, 3, 0)

    with closing(VaultDB(path)) as vault:
        reopened = build_ai_archive(vault, root, allowed_chat_ids=allowed)
        assert (reopened.months_reused, reopened.messages_reused, reopened.files_written) == (2, 3, 0)
        assert _outputs(root) == before
        vault.insert_message(chat_jid=TEAM, timestamp=MAR, body="New month")
        result = build_ai_archive(vault, root, allowed_chat_ids=allowed)
        assert (result.months_total, result.messages_indexed) == (3, 4)
        assert (result.months_reused, result.messages_reused) == (2, 3)
        assert result.to_dict()["months_reused"] == 2 and result.to_dict()["messages_reused"] == 3
        _compare_full(vault, root, allowed)


def test_delayed_parent_and_sender_correction_update_a_different_month(db, tmp_path):
    root = tmp_path / "live"
    allowed = [db.upsert_chat(TEAM, "Study")]
    db.insert_message(chat_jid=TEAM, timestamp=JAN, body="January")
    db.insert_message(chat_jid=TEAM, timestamp=FEB, body="Answer", reply_to_external_id="parent")
    db.insert_message(chat_jid=OTHER, timestamp=JAN, external_id="parent", sender_name="Unrelated")
    build_ai_archive(db, root, allowed_chat_ids=allowed)
    assert _rows(root, "2025-02")[0]["reply_to_sender"] == ""

    parent = db.insert_message(
        chat_jid=TEAM, timestamp=JAN + 60, external_id="parent", sender_name="Dana", body="Question",
    )
    for sender in ("Dana", "Ruth"):
        if sender == "Ruth":
            _change(db, "UPDATE messages SET sender_name=? WHERE id=?", sender, parent.message_id)
        build_ai_archive(db, root, allowed_chat_ids=allowed)
        assert _rows(root, "2025-02")[0]["reply_to_sender"] == sender
        assert f"Reply to {sender}" in next(root.glob("Chats/*/2025-02.md")).read_text(encoding="utf-8")
        _compare_full(db, root, allowed)


def test_equal_length_edit_with_unchanged_chat_stats_then_title_upgrade(db, tmp_path):
    root = tmp_path / "live"
    cid = db.upsert_chat(TEAM)
    db.insert_message(chat_jid=TEAM, timestamp=JAN, body="First")
    middle = db.insert_message(chat_jid=TEAM, timestamp=JAN + 10, body="Red pen")
    db.insert_message(chat_jid=TEAM, timestamp=FEB, body="Last")
    build_ai_archive(db, root)
    old_page = next(root.glob("Chats/*/2025-01.md"))
    stats = db.get_chat_by_jid(TEAM)
    _change(db, "UPDATE messages SET body=? WHERE id=?", "New pen", middle.message_id)
    assert db.get_chat_by_jid(TEAM) == stats
    build_ai_archive(db, root)
    assert _rows(root, "2025-01")[1]["text"] == "New pen"
    assert b"New pen" in old_page.read_bytes()
    _compare_full(db, root)

    assert db.upsert_chat(TEAM, title="Evening class") == cid
    build_ai_archive(db, root)
    assert not old_page.exists()
    assert _rows(root, "2025-02")[0]["sender"] == "Evening class"
    _compare_full(db, root)


def test_enrichment_and_late_attachment_rebuild_cross_month_media_index(db, tmp_path):
    root = tmp_path / "live"
    voice = db.media_store.store_bytes(b"synthetic voice", original_name="note.ogg", mime_type="audio/ogg")
    db.register_media(voice)
    for ts in (JAN, MAR):
        db.insert_message(chat_jid=TEAM, timestamp=ts, message_type="audio", media_sha256=voice.sha256)
    build_ai_archive(db, root)
    page = next(root.glob("Chats/*/Media.md"))

    # The same file has two references. Neither the size nor the enrichment
    # timestamp changes on correction, and neither message row is touched.
    for transcript in ("Meet at five", "Meet at nine"):
        db.upsert_media_enrichment(
            voice.sha256, kind="voice", transcript=transcript, updated_at="2025-04-01T00:00:00Z",
        )
        report = build_ai_archive(db, root)
        assert report.media_enriched == 2
        assert page.read_text(encoding="utf-8").count(transcript) == 2
        totals = json.loads((root / "index.json").read_bytes())["totals"]
        assert totals["media_enrichments_by_kind"]["voice"] == 1
        _compare_full(db, root)

    photo = db.media_store.store_bytes(b"synthetic photo", original_name="photo.jpg")
    db.register_media(photo)
    attachment = db.insert_message(
        chat_jid=TEAM, timestamp=FEB, message_type="image", media_sha256=photo.sha256,
        body="In the middle", media_caption="East gate",
    )
    build_ai_archive(db, root)
    media = page.read_text(encoding="utf-8")
    assert media.count("## Attachment ") == 3
    assert media.index("2025-01.md") < media.index("2025-02.md") < media.index("2025-03.md")
    _compare_full(db, root)

    # With a non-empty body the extra caption appears only in Markdown.
    _change(db, "UPDATE messages SET media_caption=? WHERE id=?", "West gate", attachment.message_id)
    build_ai_archive(db, root)
    assert _rows(root, "2025-02")[0]["text"] == "In the middle"
    assert b"West gate" in (page.parent / "2025-02.md").read_bytes()
    _compare_full(db, root)

    # A missing media index needs all months even when no message changed.
    page.unlink()
    build_ai_archive(db, root)
    assert page.read_text(encoding="utf-8") == media
    _compare_full(db, root)


def test_late_arrivals_and_deletion_around_utc_month_boundaries(db, tmp_path):
    root = tmp_path / "live"
    before = db.insert_message(chat_jid=TEAM, timestamp=-0.0001, body="Before epoch")
    db.insert_message(chat_jid=TEAM, timestamp=0, body="At epoch")
    db.insert_message(chat_jid=TEAM, timestamp=FEB, body="At February")
    build_ai_archive(db, root)
    assert _rows(root, "1969-12")[0]["timestamp_iso"] == "1969-12-31T23:59:59Z"
    db.insert_message(chat_jid=TEAM, timestamp=FEB - 0.0001, body="January closes")
    db.insert_message(chat_jid=TEAM, timestamp=0, body="Same instant, later arrival")
    build_ai_archive(db, root)
    assert [row["text"] for row in _rows(root, "1970-01")] == ["At epoch", "Same instant, later arrival"]
    assert _rows(root, "2025-01")[0]["text"] == "January closes"
    _compare_full(db, root)

    _change(db, "DELETE FROM messages WHERE id=?", before.message_id)
    db.refresh_all_chat_stats()
    build_ai_archive(db, root)
    assert not list(root.rglob("1969-12.*"))
    assert json.loads((root / "index.json").read_bytes())["date_span"]["first_message_iso"] == "1970-01-01T00:00:00Z"
    _compare_full(db, root)


def test_allowlist_switch_replaces_equal_size_months_and_prunes_all_excluded_text(db, tmp_path):
    root = tmp_path / "live"
    ids = []
    for jid, title in ((TEAM, "BlueRoom"), (OTHER, "GoldRoom")):
        ids.append(db.upsert_chat(jid, title))
        for ts in (JAN, FEB):
            db.insert_message(chat_jid=jid, timestamp=ts, body=title + " note", sender_name=title + " author")
    build_ai_archive(db, root)
    for allowed, excluded in ((ids[:1], b"GoldRoom"), (ids[1:], b"BlueRoom"), ([], b"GoldRoom"), (None, None)):
        report = build_ai_archive(db, root, allowed_chat_ids=allowed)
        assert report.filtered == (allowed is not None)
        if excluded:
            assert all(excluded not in p.read_bytes() for p in root.rglob("*") if p.is_file())
        _compare_full(db, root, allowed)


@pytest.mark.parametrize("damage", ["missing", "edited", "forged_hashes", "broken_state", "interrupted"])
def test_repair_modified_outputs_and_untrusted_sync_state(db, tmp_path, damage):
    root = tmp_path / "live"
    allowed = [db.upsert_chat(TEAM)]
    db.insert_message(chat_jid=OTHER, timestamp=JAN, body="Private note")
    db.insert_message(chat_jid=TEAM, timestamp=JAN, body="Public note")
    db.insert_message(chat_jid=TEAM, timestamp=FEB, body="Unchanged")
    build_ai_archive(db, root, allowed_chat_ids=iter(allowed))
    state_path = root / STATE
    state = json.loads(state_path.read_bytes())
    views = list(root.rglob("2025-01.*"))
    assert len(views) == 3  # Both CSV views and the Markdown conversation.
    for path in views:
        if damage == "missing":
            path.unlink()
            continue
        times = path.stat()
        forged = path.read_bytes().replace(b"Public note", b"Secret note")
        assert b"Secret note" in forged
        path.write_bytes(forged)
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        state["file_hashes"][path.relative_to(root).as_posix()] = hashlib.sha256(forged).hexdigest()
    if damage == "forged_hashes":
        state_path.write_text(json.dumps(state), encoding="utf-8")
    elif damage == "broken_state":
        state_path.write_bytes(b'{"file_hashes":')
    elif damage == "interrupted":
        state_path.write_bytes(b'{"complete":false}')
    if damage == "missing":
        # Repair while another month needs new pages. Any retry must carry
        # forward the same selection, including when provided as an iterator.
        db.insert_message(chat_jid=TEAM, timestamp=MAR, body="New arrival")
    build_ai_archive(db, root, allowed_chat_ids=iter(allowed))
    assert all(b"Public note" in path.read_bytes() for path in views)
    _compare_full(db, root, allowed)
