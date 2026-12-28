"""No real names, devices or chat exports. Exercise the review boundary."""
import csv
from contextlib import closing
from datetime import datetime

import pytest

from whatsapp_vault import legacy_csv, reader
from whatsapp_vault.db import VaultDB


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "older.csv"
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        yield db, path


def write(path, entries, header="datetime"):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([header, "chat", "sender", "message", "in reply to"])
        writer.writerows(entries)


def test_matching_preserves_existing_fields_dry_run_and_idempotence(sample):
    db, path = sample
    original = datetime.fromisoformat("2026-07-04T16:30:58-04:00").timestamp()
    db.insert_message(chat_jid="example@g.us", chat_title="Team", timestamp=original,
                      body="a\n  café", sender_name="Member", external_id="existing", source="ios_usb")
    db.set_setting("archive_time_zone", "UTC")
    before = tuple(db._conn.execute("SELECT * FROM messages").fetchone())
    write(path, [
        ("2026-07-04 16:30", " team ", "Other", "A CAFE\u0301", "must not replace"),
        ("7/4/2026 4:30 PM", "TEAM", "Me", "A café", "a reply"),
        ("2026-07-04 16:30", "Team", "me", "A    CAFÉ", ""),
        ("2026-07-04 16:31", "Team", "Member", "a café", ""),
        ("2026-07-04 16:31", "New chat", "Other", 'Text, "quoted"\nnext line', ""),
        ("bad", "Test", "Me", "text", ""),
        ("2026-07-04 16:32", "Test"),
    ])
    preview = legacy_csv.review(db, str(path))
    assert preview["new"] == 3 and preview["matched"] == preview["duplicates"] == 1
    assert preview["invalid"] == 2 and preview["new_chats"] == 1
    assert db.get_stats()["messages_count"] == 1 and db.get_stats()["chats_count"] == 1
    assert not db.list_sync_runs()
    report = legacy_csv.review(db, str(path), confirmed_plan=preview["plan"])
    assert report == preview
    assert tuple(db._conn.execute("SELECT * FROM messages WHERE external_id='existing'").fetchone()) == before
    assert db.get_stats()["messages_count"] == 4
    new = db._conn.execute("SELECT * FROM messages WHERE from_me=1").fetchone()
    assert new["timestamp"] == original - 58 and new["source"] == "legacy_csv"
    assert new["external_id"] is None and new["reply_preview"] == "a reply"
    assert db.list_sync_runs()[0]["source"] == "legacy_csv" and reader.phone_import(db) is None
    assert legacy_csv.review(db, str(path))["new"] == 0
    assert db.search_messages("quoted")[0]["body"] == 'Text, "quoted"\nnext line'


def test_ambiguous_chat_and_dst_rows_do_not_guess(sample):
    db, path = sample
    db.upsert_chat("group@g.us", "Same")
    db.upsert_chat("other@g.us", "SAME")
    stamp = datetime.fromisoformat("2026-11-01T01:30:12-05:00").timestamp()
    db.insert_message(chat_jid="day", chat_title="Day", timestamp=stamp, body="Match")
    write(path, [
        ("2026-07-04 16:30", "Same", "Me", "unknown chat", ""),
        ("2026-03-08 02:30", "Day", "Me", "does not exist", ""),
        ("2026-11-01 01:30", "Day", "Me", "ambiguous", ""),
        ("2026-11-01 01:30", "Day", "Other", "MATCH", ""),
    ], "datetime (America/New_York, to the minute)")
    plan = legacy_csv.review(db, str(path))
    assert plan["matched"] == plan["ambiguous_chats"] == plan["ambiguous_times"] == plan["invalid"] == 1
    assert plan["new"] == 0


def test_stale_preview_rolls_back_even_after_a_thousand_rows(sample):
    db, path = sample
    data = [("2026-01-01 00:00", "Room", "Me", f"Test {i}", "") for i in range(1050)]
    write(path, data, "datetime (local time)")
    review = legacy_csv.review(db, str(path))
    assert review["new"] == 1050
    write(path, data + [("2026-01-01 00:00", "Room", "Me", "changed", "")], "datetime (local time)")
    with pytest.raises(ValueError, match="Preview"):
        legacy_csv.review(db, str(path), confirmed_plan=review["plan"])
    assert db.get_stats()["messages_count"] == db.get_stats()["chats_count"] == 0
    assert db.search_messages("Test") == [] and db.check_integrity()["ok"]
    write(path, data, "datetime (local time)")
    db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    with pytest.raises(ValueError, match="Preview"):
        legacy_csv.review(db, str(path), confirmed_plan=review["plan"])
    assert not db.list_chats()
    plan = legacy_csv.review(db, str(path))
    legacy_csv.review(db, str(path), confirmed_plan=plan["plan"])
    assert db.get_stats()["messages_count"] == 1050 and not db.get_effective_sync_chat_ids()


def test_corrupt_csv_does_not_import_part_of_a_file(sample):
    db, path = sample
    path.write_text('datetime,chat,sender,message,in reply to\n2026-01-01 00:00,Room,Me,hello,\n"broken')
    with pytest.raises(ValueError):
        legacy_csv.review(db, str(path))
    assert not db.list_chats()


def test_placeholders_pair_once_and_prioritize_captions(sample):
    db, path = sample
    stamp = datetime.fromisoformat("2026-07-04T16:30:00-04:00").timestamp()
    for i, (kind, text, caption) in enumerate([
        ("image", "", ""), ("image", "", ""), ("video", "Café", ""),
        ("document", "", "Notes"), ("text", "", ""), ("text", "unrelated", ""),
    ]):
        db.insert_message(chat_jid="room", chat_title="Room", external_id=f"row-{i}", timestamp=stamp+i,
                          body=text, media_caption=caption, message_type=kind)
    before = [tuple(r) for r in db._conn.execute("SELECT * FROM messages ORDER BY id")]
    def row(body, sender="Other", minute="30", title="Room"):
        return (f"2026-07-04 16:{minute}", title, sender, body, "")

    write(path, [
        row("[photo]"), row(" [PHOTO] "), row("[no   text]"),
        row("[media]"), row("[video] CAFE\u0301"), row("[document]\nNotes"),
        row("[video] café"), row("[media] unknown"), row("[media]", "Me"),
        row("[media]", minute="31"), row("[media]", title="Unknown"), row("new regular line"),
    ])
    preview = legacy_csv.review(db, str(path))
    assert preview["matched_attachments"] == 5 and preview["uncertain_attachments"] == 6
    assert preview["new"] == 1 and not preview["new_chats"] and not preview["duplicates"]
    assert db.get_stats()["messages_count"] == 6
    assert legacy_csv.review(db, str(path), confirmed_plan=preview["plan"]) == preview
    assert [tuple(r) for r in db._conn.execute("SELECT * FROM messages ORDER BY id LIMIT 6")] == before
    assert db.get_stats()["messages_count"] == 7 and legacy_csv.review(db, str(path))["new"] == 0


def test_bare_placeholder_never_matches_unrelated_text_or_reuses_a_photo(sample):
    db, path = sample
    stamp = datetime.fromisoformat("2026-07-04T16:30:00-04:00").timestamp()
    db.insert_message(chat_jid="room", chat_title="Room", timestamp=stamp, body="Text")
    for n in (1, 2):
        db.insert_message(chat_jid="room", chat_title="Room", timestamp=stamp+n,
                          message_type="image", external_id=f"photo-{n}")
    write(path, [("2026-07-04 16:30", "Room", "Other", "[photo]", "")] * 3)
    report = legacy_csv.review(db, str(path))
    assert report["matched_attachments"] == 2 and report["uncertain_attachments"] == 1
    assert report["new"] == 0


def test_ambiguous_placeholder_during_dst_fold_is_skipped(sample):
    db, path = sample
    for offset in ("-04:00", "-05:00"):
        stamp = datetime.fromisoformat("2026-11-01T01:20:00" + offset).timestamp()
        db.insert_message(chat_jid="room", chat_title="Room", timestamp=stamp, body="Clip", message_type="video")
    write(path, [("2026-11-01 01:20", "Room", "Other", v, "") for v in ("[media]", "[video] Clip")])
    result = legacy_csv.review(db, str(path))
    assert result["uncertain_attachments"] == 2 and result["new"] == result["matched_attachments"] == 0
