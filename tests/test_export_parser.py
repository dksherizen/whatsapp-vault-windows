"""Tests for official WhatsApp Export Chat (.txt and .zip) parsing & import."""

from __future__ import annotations

import zipfile
from pathlib import Path

from whatsapp_vault.db import VaultDB
from whatsapp_vault.export_parser import import_whatsapp_txt, import_whatsapp_zip, parse_whatsapp_txt


def test_parse_ios_and_android_formats() -> None:
    ios_sample = (
        "\u200e[12/25/25, 10:15:30 AM] Taylor: Good morning!\n"
        "Line two of the message.\n"
        "\u200e[12/25/25, 10:16:05 AM] You: \u200e<attached: 00000001-PHOTO.jpg>\n"
    )
    parsed = parse_whatsapp_txt(ios_sample, self_names={"You"})
    assert len(parsed) == 2
    assert "Line two" in parsed[0]["body"]
    assert parsed[1]["from_me"] is True
    assert parsed[1]["attached_file"] == "00000001-PHOTO.jpg"

    android_sample = (
        "12/25/25, 10:20 PM - Sam: Running 10 min late\n"
        "12/25/25, 10:21 PM - You: IMG-20251225.jpg (file attached)\n"
    )
    parsed_a = parse_whatsapp_txt(android_sample, self_names={"You"})
    assert len(parsed_a) == 2
    assert parsed_a[1]["attached_file"] == "IMG-20251225.jpg"


def test_import_whatsapp_zip_with_media_and_idempotency(tmp_path: Path) -> None:
    zpath = tmp_path / "WhatsApp Chat - Running Club.zip"
    chat_txt = (
        "[04/02/25, 07:05:00 AM] Danny: Central Park loop at 6:30?\n"
        "[04/02/25, 07:06:12 AM] You: In! Bringing electrolytes.\n"
        "[04/02/25, 07:07:00 AM] Sarah: <attached: route.png>\n"
    )
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("_chat.txt", chat_txt)
        zf.writestr("route.png", b"\x89PNG\r\n\x1a\nROUTE-MAP-BYTES")

    db = VaultDB(tmp_path / "vault.db")
    try:
        r1 = import_whatsapp_zip(db, zpath)
        assert r1.messages_added == 3
        assert r1.media_added == 1
        chats = db.list_chats()
        assert len(chats) == 1
        assert chats[0]["title"] == "Running Club"
        assert chats[0]["is_group"] == 1  # 3 distinct senders

        # Idempotent re-import
        r2 = import_whatsapp_zip(db, zpath)
        assert r2.messages_added == 0
        assert r2.messages_skipped == 3
        assert r2.media_added == 0
    finally:
        db.close()


def test_import_plain_txt_file(tmp_path: Path) -> None:
    tpath = tmp_path / "WhatsApp Chat with Mom.txt"
    tpath.write_text("[05/10/25, 08:00:00 PM] Mom: Call when you land\n", encoding="utf-8")
    db = VaultDB(tmp_path / "vault.db")
    try:
        rep = import_whatsapp_txt(db, tpath)
        assert rep.messages_added == 1
        assert db.list_chats()[0]["title"] == "Mom"
    finally:
        db.close()
