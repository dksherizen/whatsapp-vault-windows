"""Local calendar boundaries, content isolation and cursor stability."""

from datetime import datetime

import pytest

from whatsapp_vault.db import VaultDB


def test_calendar_across_chats_and_leap_day(tmp_path):
    db = VaultDB(tmp_path / "vault.db")
    try:
        assert not any(d["total"] for d in db.calendar_month()["days"])
        stamp = datetime(2024, 2, 29).timestamp()
        blob = db.media_store.store_bytes(b"voice note", "note.opus")
        db.register_media(blob)
        db.insert_message(chat_jid="a", timestamp=stamp - 0.25, body="previous day")
        for i in range(105):
            db.insert_message(
                chat_jid="a" if i % 2 else "b", timestamp=stamp, body=f"row {i}",
                media_sha256=blob.sha256 if i == 77 else None,
            )
        month = db.calendar_month()
        assert month["month"] == "2024-02"
        assert len(month["days"]) == 29
        assert month["days"][-1] == {"date": "2024-02-29", "total": 105, "media": 1}
        assert month["days"][-2]["total"] == 1
        db.insert_message(chat_jid="b", timestamp=datetime(2024, 3, 1).timestamp(), body="next day")
        assert db.calendar_month()["month"] == "2024-03"
        after = 0
        bodies = []
        for count, more in [(50, True), (50, True), (5, False)]:
            page = db.calendar_day("2024-02-29", after=after)
            assert page["has_more"] is more
            assert len(page["messages"]) == count
            bodies.extend(m["body"] for m in page["messages"])
            after = page["messages"][-1]["id"]
        assert bodies == [f"row {i}" for i in range(105)]
        media = db.calendar_day("2024-02-29", media_only=True)["messages"]
        assert [m["body"] for m in media] == ["row 77"]
        assert media[0]["media_sha256"] == blob.sha256
        with pytest.raises(ValueError):
            db.calendar_day("2024-02-28", after=after)
        for bad in ["2023-02-29", "2024-01", "2024-02-29T12:00", "9999-12-31"]:
            with pytest.raises(ValueError):
                db.calendar_day(bad)
    finally:
        db.close()
