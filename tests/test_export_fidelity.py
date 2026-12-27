"""Regression tests for real-world official chat export formats and ZIP layouts."""

from __future__ import annotations

import hashlib
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest

from whatsapp_vault import export_parser
from whatsapp_vault.db import VaultDB, normalize_jid
from whatsapp_vault.export_parser import (
    import_whatsapp_txt,
    import_whatsapp_txt_content,
    import_whatsapp_zip,
    parse_whatsapp_txt,
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[VaultDB]:
    vault = VaultDB(tmp_path / "vault.db")
    try:
        yield vault
    finally:
        vault.close()


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        ("04/02/25", "13/02/25", "2025-02-04"),
        ("04/02/25", "04/13/25", "2025-04-02"),
        ("4-2-2025", "13-02-2025", "2025-02-04"),
        ("04.02.25", "05.02.25", "2025-02-04"),
        ("04/02/25", "05/02/25", "2025-04-02"),
        ("2025/2/4", "2025/02/13", "2025-02-04"),
    ],
)
def test_date_order_uses_whole_transcript(first: str, last: str, expected: str) -> None:
    sample = f"[{first}, 12:00am] Anne: before\n[{last}, 12:00pm] Anne: after\n"
    before, after = parse_whatsapp_txt(sample)
    assert (
        datetime.fromtimestamp(before["timestamp"], timezone.utc).isoformat() == expected + "T00:00:00+00:00"
    )
    assert datetime.fromtimestamp(after["timestamp"], timezone.utc).hour == 12


def test_localized_clock_and_multiline_captions() -> None:
    sample = (
        "\ufeff\u200e[٣١/١٢/٢٠٢٥، ١١:٠٥:٢١ م] سام: שלום\n"
        "31/12/2025, 11:06\u202fp.\xa0m. – Tú: foto.jpg (archivo adjunto)\n"
        "¡Hola!\n\nUna línea más\n"
        "31/12/2025 23.07 - Messages are end-to-end encrypted.\n"
        "31/12/2025 23.08 - Tú:\nhello"
    )
    one, two, three, four = parse_whatsapp_txt(sample, self_names={"TÚ"})
    assert one["timestamp"] == datetime(2025, 12, 31, 23, 5, 21, tzinfo=timezone.utc).timestamp()
    assert (one["sender_name"], one["body"]) == ("سام", "שלום")
    assert (two["from_me"], two["attached_file"]) == (True, "foto.jpg")
    assert two["body"] == "¡Hola!\n\nUna línea más"
    assert three["message_type"] == "system"
    assert four["from_me"] and four["body"] == "hello"


@pytest.mark.parametrize("bad", ["31/02/25, 9:20", "12/03/25, 13:00 PM", "01/13/25, 10:61"])
def test_invalid_timestamp_does_not_partially_import_or_substitute_now(db: VaultDB, bad: str) -> None:
    text = "05/02/25, 9:15 - Alice: Hi!\n" * 1200 + f"{bad} - Bob: Wrong date"
    with pytest.raises(ValueError, match="line 1201"):
        import_whatsapp_txt_content(db, text)
    assert not db.list_chats() and not db.list_sync_runs()


def test_empty_or_unrelated_file_never_creates_empty_chat(db: VaultDB) -> None:
    assert parse_whatsapp_txt("") == []
    with pytest.raises(ValueError, match="No WhatsApp messages"):
        import_whatsapp_txt_content(db, "Some unrelated notes.")
    assert not db.list_chats()


def test_avoids_legacy_export_id_collisions_and_reuses_existing_title(db: VaultDB) -> None:
    legacy = normalize_jid("Ops 2025")
    db.upsert_chat(legacy, title="Ops 2025", is_group=True, sync_enabled=True)
    db.set_setting("sync_filter_mode", "selected")
    sample = "31/12/25, 11:01 - Alice: Hi"
    titles = ["Ops 2025", "Family 2025", "שלום", "東京"]
    for title in titles:
        assert import_whatsapp_txt_content(db, sample, chat_title=title).messages_added == 1
        assert import_whatsapp_txt_content(db, sample, chat_title=title).messages_skipped == 1
    chats = {c["title"]: c for c in db.list_chats()}
    assert set(chats) == set(titles)
    assert chats["Ops 2025"]["jid"] == legacy
    assert chats["Ops 2025"]["is_group"] == 1
    assert [c["title"] for c in chats.values() if c["sync_enabled"]] == ["Ops 2025"]


def test_repeated_group_replies_and_utf16_streaming(db: VaultDB, tmp_path: Path) -> None:
    path = tmp_path / "WhatsApp Chat with Hikers.txt"
    path.write_text(
        "31/12/25, 22:45 - You: Ready?\r\n31/12/25, 22:46 - Mina: 👍\r\n31/12/25, 22:46 - Silvia: 👍\r\n",
        encoding="utf-16",
    )
    assert import_whatsapp_txt(db, path).messages_added == 3
    assert import_whatsapp_txt(db, path).messages_skipped == 3
    assert db.list_chats()[0]["is_group"] == 1


@pytest.mark.parametrize("transcript", ["nested/_chat.txt", "WhatsApp Chat with Hikers.txt"])
def test_zip_streams_only_referenced_files(
    db: VaultDB,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transcript: str,
) -> None:
    path = tmp_path / "WhatsApp Chat - Hikers.zip"
    payload = b"synthetic-image" * 50000
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("notes.txt", "This is a text attachment.")
        archive.writestr("__MACOSX/_chat.txt", "Ignore")
        archive.writestr("unrelated.mp4", b"unused")
        archive.writestr("media\\cafe\u0301.PNG", payload)
        archive.writestr(
            transcript,
            (
                "[04/02/25, 07:05:00 AM] Danny: <attached: café.png>\n"
                "[04/02/25, 07:06:00 AM] Sam: <attached: notes.txt>\n"
                "[04/02/25, 07:07:00 AM] Sam: <attached: café.png> Again!"
            ).encode("utf-8-sig"),
        )

    opened = []
    original_open = zipfile.ZipFile.open

    def track_open(self, name, *args, **kwargs):
        opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
        return original_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", track_open)
    monkeypatch.setattr(zipfile.ZipFile, "read", lambda *_: pytest.fail("Read whole ZIP member"))
    report = import_whatsapp_zip(db, path)
    # zipfile normalizes Windows separators at write time on Windows.
    assert [name.replace("\\", "/") for name in opened] == [transcript, "media/cafe\u0301.PNG", "notes.txt"]
    assert report.media_added == 2 and report.media_deduped == 1 and report.messages_added == 3
    chat = db.list_chats()[0]
    assert chat["title"] == "Hikers"
    image, note, repeated = db.get_chat_messages(chat["id"])
    assert image["media_sha256"] == repeated["media_sha256"] == hashlib.sha256(payload).hexdigest()
    assert note["media_original_name"] == "notes.txt" and repeated["body"] == "Again!"


def test_zip_reports_ambiguous_missing_and_oversized_media(
    db: VaultDB,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(export_parser, "MAX_ATTACHMENT_BYTES", 4)
    path = tmp_path / "Hikers.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "_chat.txt",
            (
                "31/12/25, 11:01 - Luis: a.png (file attached)\n"
                "31/12/25, 11:02 - Luis: b.png (file attached)\n"
                "31/12/25, 11:03 - Luis: c.png (file attached)"
            ),
        )
        archive.writestr("images/a.png", b"one")
        archive.writestr("files/A.png", b"two")
        archive.writestr("b.png", b"large")
    report = import_whatsapp_zip(db, path)
    assert report.messages_added == 3 and report.media_added == 0
    assert report.discarded_files == 3 and "attachment" in report.detail
    assert db.list_sync_runs()[0]["discarded_files"] == 3


def test_multiple_transcripts_report_ambiguity_instead_of_guessing(db: VaultDB, tmp_path: Path) -> None:
    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("one/_chat.txt", "[04/02/25, 07:05:00 AM] Danny: Hi")
        archive.writestr("two/_chat.txt", "[04/02/25, 07:05:00 AM] Sam: Hi")
    with pytest.raises(ValueError, match="Multiple possible"):
        import_whatsapp_zip(db, path)
    assert not db.list_chats()


def test_txt_then_zip_recovers_distinct_attachments_in_the_same_minute(db: VaultDB, tmp_path: Path) -> None:
    sample = "31/12/25, 12:00 - Ann: one.jpg (file attached)\n31/12/25, 12:00 - Ann: two.jpg (file attached)"
    assert import_whatsapp_txt_content(db, sample, chat_title="Hikers").messages_added == 2
    path = tmp_path / "Hikers.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("_chat.txt", sample)
        archive.writestr("one.jpg", b"one")
        archive.writestr("two.jpg", b"two")
    report = import_whatsapp_zip(db, path)
    assert report.messages_added == 0 and report.media_added == 2
    messages = db.get_chat_messages(db.list_chats()[0]["id"])
    assert [m["media_original_name"] for m in messages] == ["one.jpg", "two.jpg"]


def test_reimport_attaches_id_to_legacy_media_message(db: VaultDB) -> None:
    stored = db.media_store.store_bytes(b"image", original_name="a.jpg")
    db.register_media(stored)
    db.insert_message(
        chat_jid=normalize_jid("Hikers"),
        chat_title="Hikers",
        sender_name="Ann",
        timestamp=datetime(2025, 12, 31, 12, tzinfo=timezone.utc).timestamp(),
        message_type="image",
        media_sha256=stored.sha256,
        source="wa_export",
    )
    sample = "31/12/25, 12:00 - Ann: a.jpg (file attached)"
    report = import_whatsapp_txt_content(db, sample, chat_title="Hikers", media_files={"a.jpg": b"image"})
    assert report.messages_added == 0 and report.messages_skipped == 1
    assert import_whatsapp_txt_content(db, sample, chat_title="Hikers").messages_added == 0


def test_damaged_attachment_does_not_lose_valid_transcript(db: VaultDB, tmp_path: Path) -> None:
    path = tmp_path / "Hikers.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("_chat.txt", "31/12/25, 12:00 - Ann: a.jpg (file attached)")
        archive.writestr("a.jpg", b"original payload")
    path.write_bytes(path.read_bytes().replace(b"original payload", b"modified payload"))
    report = import_whatsapp_zip(db, path)
    assert report.messages_added == 1 and report.media_added == 0
    assert report.discarded_files == 1
    assert not list(db.media_store.root.rglob("*.tmp"))
