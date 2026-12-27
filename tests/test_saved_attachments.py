"""Exact database matches used to avoid re-requesting verified attachments."""

from contextlib import closing

import pytest

from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import apple_ts_to_unix

CHAT = "project@g.us"
STANZA = "Stanza-1"
TIMESTAMP = apple_ts_to_unix(700_123_456.125)


@pytest.fixture
def saved(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        media = vault.media_store.store_bytes(b"example", mime_type="image/jpeg")
        vault.register_media(media)
        vault.insert_message(
            chat_jid=CHAT, external_id=STANZA, timestamp=TIMESTAMP,
            message_type="image", media_sha256=media.sha256,
        )
        yield vault, media


def test_exact_indexed_match_is_only_a_candidate(saved):
    vault, media = saved
    # Database lookup does not depend on the physical file. The planner checks it.
    (vault.media_store.root / media.rel_path).unlink()
    statements = []
    vault._conn.set_trace_callback(statements.append)
    try:
        result = vault.saved_attachment(" Project:2@G.US ", STANZA, TIMESTAMP)
    finally:
        vault._conn.set_trace_callback(None)
    assert result == (media.sha256, media.rel_path, media.size_bytes)
    query, = statements
    plan = vault._conn.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    assert not any("SCAN " in row["detail"] for row in plan)


def test_lookup_never_infers_identity_from_nearby_or_invalid_data(saved):
    vault, media = saved
    vault.insert_message(chat_jid=CHAT, external_id="no-file", timestamp=TIMESTAMP, body="text")
    vault.insert_message(chat_jid=CHAT, timestamp=TIMESTAMP + 1, body="without stanza", media_sha256=media.sha256)
    for jid in ("other@g.us", "project@s.whatsapp.net", None, "", 10, "\x00", "\ud800"):
        assert vault.saved_attachment(jid, STANZA, TIMESTAMP) is None
    for stanza in ("no-file", "stanza-1", STANZA + " ", "", None, "  ", b"Stanza-1", "\x00", "\ud800"):
        assert vault.saved_attachment(CHAT, stanza, TIMESTAMP) is None
    for ts in (int(TIMESTAMP), TIMESTAMP + 0.0001, 0, -1, None, True, str(TIMESTAMP),
               float("nan"), float("inf"), 10 ** 100):
        assert vault.saved_attachment(CHAT, STANZA, ts) is None
    assert vault.saved_attachment(CHAT, "", TIMESTAMP + 1) is None


def test_exact_stanza_in_different_chats_resolves_independently(saved):
    vault, first = saved
    second = vault.media_store.store_bytes(b"other", mime_type="image/jpeg")
    vault.register_media(second)
    vault.insert_message(
        chat_jid="other@g.us", external_id=STANZA, timestamp=TIMESTAMP,
        message_type="image", media_sha256=second.sha256,
    )
    assert vault.saved_attachment(CHAT, STANZA, TIMESTAMP)[0] == first.sha256
    assert vault.saved_attachment("other@g.us", STANZA, TIMESTAMP)[0] == second.sha256


def test_invalid_path_or_size_is_not_a_saved_attachment(saved):
    vault, media = saved
    for path in ("../private.jpg", "other.jpg", "aa/" + "a" * 64 + ".jpg",
                 media.rel_path.upper(), media.rel_path + "/extra", b"bad"):
        vault._conn.execute("UPDATE media SET rel_path = ?", (path,))
        assert vault.saved_attachment(CHAT, STANZA, TIMESTAMP) is None
    for size in (-1, 0, "invalid", 1.5, b"invalid"):
        vault._conn.execute("UPDATE media SET rel_path = ?, size_bytes = ?", (media.rel_path, size))
        assert vault.saved_attachment(CHAT, STANZA, TIMESTAMP) is None
