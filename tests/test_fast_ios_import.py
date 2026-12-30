"""Exact, bounded repeat imports of synthetic iOS ChatStorage snapshots."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

from whatsapp_vault import db as db_module
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import import_chatstorage_sqlite


@contextmanager
def _source(path):
    with closing(sqlite3.connect(path)) as conn:
        yield conn
        conn.commit()


@pytest.fixture
def archive(tmp_path):
    source = tmp_path / "ChatStorage.sqlite"
    with _source(source) as db:
        db.executescript("""
            CREATE TABLE ZWACHATSESSION(
                Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INTEGER DEFAULT 1
            );
            CREATE TABLE ZWAMESSAGE(
                Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL,
                ZTEXT TEXT, ZSTANZAID TEXT, ZFROMJID TEXT, ZPUSHNAME TEXT,
                ZPARENTMESSAGE INTEGER, ZMEDIAITEM INTEGER
            );
            CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZTITLE TEXT);
        """)
        db.executemany("INSERT INTO ZWACHATSESSION VALUES(?,?,?,1)",
                       ((n, f"team{n}@g.us", f"Group {n}") for n in range(1, 12)))
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        yield source, vault


def _text(vault, source, **kwargs):
    return import_chatstorage_sqlite(vault, source, _whatsapp_text_only=True, **kwargs)


def test_repeat_uses_bounded_index_lookups_and_keeps_progress_and_local_choices(archive, monkeypatch):
    source, vault = archive
    count = 1201
    with _source(source) as db:
        db.executemany("""
            INSERT INTO ZWAMESSAGE(Z_PK,ZCHATSESSION,ZMESSAGEDATE,ZTEXT,ZSTANZAID,ZPUSHNAME)
            VALUES(?,?,?,?,?,?)
        """, ((i, i % 11 + 1, 701000000 + i, f"Letter {i}", f"msg-{i}", "Alice") for i in range(count)))
    vault.set_setting("sync_filter_mode", "selected")
    vault.upsert_chat("team1@g.us", pinned=True, sync_enabled=True)
    upserts = []
    upsert = vault.upsert_chat

    def tracked(*args, **kwargs):
        upserts.append(args[0])
        return upsert(*args, **kwargs)

    monkeypatch.setattr(vault, "upsert_chat", tracked)
    first = _text(vault, source)
    assert first.messages_added == count and len(upserts) == 11
    chats = vault.list_chats()
    assert sum(chat["message_count"] for chat in chats) == count
    assert [chat["jid"] for chat in chats if chat["sync_enabled"]] == ["team1@g.us"]
    assert chats[0]["pinned"] and chats[0]["title"] == "Group 1"
    progress, batches = [], []
    batch = vault.existing_text_stanzas

    def lookup(keys):
        batches.append(len(keys))
        return batch(keys)

    def unexpected(*args, **kwargs):
        pytest.fail("Settled text was reinserted or fingerprinted")

    monkeypatch.setattr(vault, "existing_text_stanzas", lookup)
    monkeypatch.setattr(db_module, "compute_fingerprint", unexpected)
    monkeypatch.setattr(vault, "insert_message", unexpected)
    repeated = _text(vault, source, progress_callback=lambda *args: progress.append(args))
    assert repeated.messages_skipped == count and repeated.messages_added == 0
    assert len(upserts) == 22 and sum(batches) == count and max(batches) <= 256
    assert progress == [(1000, count, 0), (count, count, 0)]
    assert vault.list_chats() == chats


def test_repeat_finds_older_messages_repairs_sender_reply_and_later_media(archive):
    source, vault = archive
    with _source(source) as db:
        db.executescript("""
            INSERT INTO ZWAMEDIAITEM VALUES (1, 'Media/team1@g.us/photo.jpg', 'A caption');
            INSERT INTO ZWAMESSAGE VALUES(1,1,701000100,'Later','same',NULL,NULL,NULL,1);
            INSERT INTO ZWAMESSAGE VALUES(2,2,701000100,'Other chat','same',NULL,'Bob',NULL,NULL);
        """)
    initial = _text(vault, source)
    assert initial.messages_added == 2 and initial.media_added == 0
    chat = vault.get_chat_by_jid("team1@g.us")
    unrelated = vault.get_chat_by_jid("team2@g.us")
    vault._conn.execute("UPDATE messages SET sync_pushed_at=99")
    vault._conn.commit()
    with _source(source) as db:
        db.executescript("""
            INSERT INTO ZWAMESSAGE VALUES(3,1,701000001,'Late arrival','old',NULL,'Parent',NULL,NULL);
            UPDATE ZWAMESSAGE SET ZPUSHNAME='Avery', ZPARENTMESSAGE=3 WHERE Z_PK=1;
            UPDATE ZWAMESSAGE SET ZPUSHNAME='Excluded' WHERE Z_PK=2;
        """)
    scope = {"include_jids": ["team1@g.us"]}
    second = _text(vault, source, **scope)
    assert second.messages_added == second.messages_skipped == 1
    parent, reply = vault.get_chat_messages(chat["id"])
    assert parent["body"] == "Late arrival" and reply["reply_preview"] == "Late arrival"
    assert reply["sender_name"] == "Avery" and reply["media_caption"] == "A caption"
    assert vault.search_messages("Avery")[0]["external_id"] == "same"
    assert vault._conn.execute("SELECT sync_pushed_at FROM messages WHERE id=?", (reply["id"],)).fetchone()[0] is None
    assert vault.get_chat_by_jid("team2@g.us") == unrelated
    assert vault.get_chat_messages(unrelated["id"])[0]["sender_name"] == "Bob"
    latest = vault.get_chat_by_jid("team1@g.us")
    assert latest["message_count"] == 2 and latest["last_message_preview"] == "Later"
    media = import_chatstorage_sqlite(vault, source, media_bytes_resolver=lambda _: b"photo", **scope)
    assert media.media_added == 1 and media.messages_skipped == 2
    assert vault.get_chat_messages(chat["id"])[1]["media_sha256"] == hashlib.sha256(b"photo").hexdigest()


def test_cross_source_fingerprints_distinct_stanzas_and_missing_ids(archive):
    source, vault = archive
    vault.insert_message(chat_jid="team1@g.us", timestamp=978307200 + 701000001, body="Hi", sender_name="Alice")
    with _source(source) as db:
        db.executescript("""
            INSERT INTO ZWAMESSAGE VALUES(1,1,701000001,'Hi','first',NULL,'Alice',NULL,NULL);
            INSERT INTO ZWAMESSAGE VALUES(2,1,701000002,'Hi','second',NULL,'Alice',NULL,NULL);
            INSERT INTO ZWAMESSAGE VALUES(3,1,701000002,'Hi',NULL,'321@s.whatsapp.net','Bob',NULL,NULL);
            INSERT INTO ZWAMESSAGE VALUES(4,2,701000002,'Hi','first',NULL,'Alice',NULL,NULL);
        """)
    report = _text(vault, source)
    assert report.messages_added == 3 and report.messages_skipped == 1
    repeat = _text(vault, source)
    assert repeat.messages_skipped == 4 and repeat.messages_added == 0
    rows = vault.get_chat_messages(vault.get_chat_by_jid("team1@g.us")["id"])
    assert [row["external_id"] for row in rows] == ["first", "second", None]
    assert [row["sender_name"] for row in rows] == ["Alice", "Alice", "Bob"]


def test_duplicate_session_metadata_and_stale_counts_are_repaired(archive):
    source, vault = archive
    with _source(source) as db:
        db.executescript("""
            INSERT INTO ZWACHATSESSION VALUES(12,'100@s.whatsapp.net','Person',0);
            INSERT INTO ZWACHATSESSION VALUES(13,'100:4@s.whatsapp.net','Alias',1);
            INSERT INTO ZWAMESSAGE VALUES(1,13,701000001,'First','a',NULL,NULL,NULL,NULL);
            INSERT INTO ZWAMESSAGE VALUES(2,12,701000002,'Last','b',NULL,NULL,NULL,NULL);
        """)
    _text(vault, source)
    chat = vault.get_chat_by_jid("100@s.whatsapp.net")
    assert not chat["is_group"] and chat["title"] == "Person"
    vault._conn.execute("UPDATE chats SET message_count=0, last_message_preview='' WHERE id=?", (chat["id"],))
    vault._conn.commit()
    assert _text(vault, source).messages_skipped == 2
    fixed = vault.get_chat_by_jid("100@s.whatsapp.net")
    assert not fixed["is_group"] and fixed["message_count"] == 2 and fixed["last_message_preview"] == "Last"


def test_exact_match_enriches_reactions_without_fingerprinting(archive, monkeypatch):
    _, vault = archive
    original = dict(chat_jid="team1@g.us", timestamp=1700000001, external_id="receipt", body="Hello")
    first = vault.insert_message(**original, sync_pushed_at=100)
    monkeypatch.setattr(db_module, "compute_fingerprint", lambda **kwargs: pytest.fail("unexpected fingerprint"))
    reactions = [{"emoji": "👍"}]
    retry = vault.insert_message(**original, reactions=reactions)
    assert not retry.inserted and first.message_id == retry.message_id
    result = vault._conn.execute("SELECT reactions_json,sync_pushed_at FROM messages WHERE id=?", (first.message_id,)).fetchone()
    assert json.loads(result[0]) == reactions and result[1] is None


@pytest.mark.parametrize("encrypted", [True, False])
def test_repeat_media_reuses_only_present_attachments(archive, encrypted, monkeypatch):
    source, vault = archive
    with _source(source) as db:
        db.executescript("""
            INSERT INTO ZWAMEDIAITEM VALUES (1, 'Media/team1@g.us/photo.jpg', 'Caption');
            INSERT INTO ZWAMESSAGE VALUES(1,1,701000100,'Photo','id',NULL,NULL,NULL,1);
        """)
    calls = []
    original = source.parent / "photo.jpg"
    original.write_bytes(b"image")

    def resolve(path):
        calls.append(path)
        return b"image" if encrypted else original

    def run():
        arg = "media_bytes_resolver" if encrypted else "media_resolver"
        return import_chatstorage_sqlite(vault, source, **{arg: resolve})

    assert run().media_added == 1
    with monkeypatch.context() as clean:
        clean.setattr(vault, "insert_message", lambda **kw: pytest.fail("unchanged media reinserted"))
        assert run().media_deduped == 1 and len(calls) == 1
    with _source(source) as db:
        db.execute("UPDATE ZWAMESSAGE SET ZPUSHNAME='Sample sender' WHERE Z_PK=1")
    assert run().media_deduped == 1 and len(calls) == 1
    assert vault.get_chat_messages(vault.get_chat_by_jid("team1@g.us")["id"])[0]["sender_name"] == "Sample sender"
    sha = hashlib.sha256(b"image").hexdigest()
    path = vault.media_store.resolve_rel_path(vault.get_media(sha)["rel_path"])
    path.unlink()
    run()
    assert len(calls) == 2 and path.read_bytes() == b"image"


def test_sender_labels_reject_plus_prefixed_metadata_without_rewriting_history(archive):
    _, vault = archive
    vault.upsert_chat("123456789@lid", title="Ada")
    for n, jid in enumerate(("123456789@lid", "987654321@lid")):
        vault.insert_message(chat_jid="test@g.us", sender_jid=jid, sender_name="+IAA=",
                             timestamp=100+n, body=f"hello {n}", external_id=str(n))
    cid = vault.get_chat_by_jid("test@g.us")["id"]
    rows = vault.timeline_page(cid)["messages"]
    assert [m["sender_name"] for m in rows] == ["Ada", "Member …54321"]
    assert vault.get_chat_messages(cid)[0]["sender_name"] == "+IAA="
    assert not db_module.is_garbled_base64_name("+12025550123")
