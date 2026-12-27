"""Archive metadata, reply references and text should describe one committed state."""

import json
import sqlite3
from contextlib import closing

from whatsapp_vault.ai_archive import build_ai_archive
from whatsapp_vault.db import VaultDB


def test_build_hides_uncommitted_chat_and_does_not_finish_an_import_batch(tmp_path):
    path = tmp_path / "source #1.db"
    output = tmp_path / "ai-archive"
    with closing(VaultDB(path)) as db, closing(sqlite3.connect(path)) as peer:
        db.insert_message(chat_jid="1", timestamp=100, body="saved")
        with db.bulk_write():
            db.insert_message(chat_jid="2", chat_title="Pending title", timestamp=200, body="pending")
            report = build_ai_archive(db, output)
            assert (report.chats_total, report.messages_indexed) == (1, 1)
            assert "Pending title" not in (output / "index.json").read_text(encoding="utf-8")
            # Recording the archive timestamp must not publish unrelated writer rows.
            assert peer.execute("SELECT body FROM messages").fetchall() == [("saved",)]

        assert peer.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert db.get_setting("last_ai_archive_ts")
        report = build_ai_archive(db, output)
        assert (report.chats_total, report.messages_indexed) == (2, 2)
        index = json.loads((output / "index.json").read_text(encoding="utf-8"))
        assert any(chat["chat_name"] == "Pending title" for chat in index["chats"])


def test_commit_between_chat_query_and_message_stream_waits_for_next_archive(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        cid = db.upsert_chat("1", title="Office")
        db.insert_message(chat_jid="1", timestamp=200, body="reply", reply_to_external_id="parent")
        db.insert_message(chat_jid="2", timestamp=100, body="private", external_id="parent",
                          sender_name="Other conversation")
        with db.archive_snapshot([cid, cid]) as (chats, messages):
            assert chats == [{"id": cid, "jid": "1@s.whatsapp.net", "title": "Office",
                              "is_group": 0, "message_count": 1}]
            # A late import commits before the first message row is requested.
            db.insert_message(chat_jid="1", timestamp=100, body="earlier", external_id="parent",
                              sender_name="Dana")
            [reply] = messages
            assert reply["body"] == "reply" and reply["reply_sender"] is None
        with db.archive_snapshot([cid]) as (chats, messages):
            assert chats[0]["message_count"] == 2
            parent, reply = messages
            assert parent["body"] == "earlier" and reply["reply_sender"] == "Dana"
        with db.archive_snapshot([]) as (chats, messages):
            assert chats == [] and list(messages) == []
