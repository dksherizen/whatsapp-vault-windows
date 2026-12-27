"""Full-text results must correspond to the exact message and visible match."""

import re
from contextlib import closing

import pytest

from whatsapp_vault.db import VaultDB


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        yield vault


def document(db, *, summary="", text=""):
    stored = db.media_store.store_bytes(b"synthetic document", original_name="test.pdf")
    db.register_media(stored)
    db.upsert_media_enrichment(stored.sha256, kind="document", summary=summary, extracted_text=text)
    return stored.sha256


def test_terms_can_span_sender_caption_and_attachment_without_crossing_messages(db):
    sha = document(db, summary="Approved", text="Quarterly estimate")
    first = db.insert_message(chat_jid="1", timestamp=1, sender_name="Alice", media_caption="August",
                              media_sha256=sha)
    db.insert_message(chat_jid="1", timestamp=2, sender_name="Alex", body="August", media_sha256=sha)
    db.insert_message(chat_jid="2", timestamp=3, sender_name="Alice", body="August")
    db.insert_message(chat_jid="3", timestamp=4, sender_name="Alice", media_sha256=sha)

    hits = db.search_messages("alice August estim")
    assert [hit["id"] for hit in hits] == [first.message_id]
    assert "<mark>estimate</mark>" in hits[0]["snippet_html"]
    assert "<mark>Alice</mark>" in hits[0]["snippet_html"] and "<mark>August</mark>" in hits[0]["snippet_html"]
    both, = db.search_messages("Alice Approved August estimate")
    assert all(f"<mark>{word}</mark>" in both["snippet_html"] for word in ("Alice", "Approved", "August", "estimate"))
    assert len(db.search_messages("estimate ALICE aug", media_only=True)) == 1
    assert not db.search_messages("estim August Alice")  # Only the final word is a prefix.
    assert not db.search_messages("Alice Approved August", chat_id=db.get_chat_by_jid("3")["id"])


@pytest.mark.parametrize("statement", [
    "DELETE FROM media_enrichments",
    "UPDATE media_enrichments SET status = 'failed'",
    "UPDATE media_enrichments SET extracted_text = 'replacement'",
])
def test_stale_attachment_index_never_supplies_obsolete_previews(db, statement):
    sha = document(db, text="private text")
    db.insert_message(chat_jid="1", timestamp=1, sender_name="Alice", media_sha256=sha)
    db._conn.execute(statement)
    assert db.search_messages("private", preview=True) == []
    assert db.search_messages("Alice private") == []
    assert len(db.search_messages("Alice")) == 1


def test_tied_pages_deduplicate_before_limiting_and_keep_chat_and_media_scope(db):
    sha = document(db, text="winter budget")
    ids = []
    for i, (body, media) in enumerate([
        ("winter budget", None), ("winter", sha), ("winter budget", sha), ("budget", sha),
        ("winter budget", None), ("winter budget", sha), ("newsletter", sha),
    ]):
        result = db.insert_message(chat_jid="1", timestamp=42, body=f"{body} {i}", media_sha256=media)
        ids.append(result.message_id)
    db.insert_message(chat_jid="2", timestamp=43, body="winter budget", media_sha256=sha)
    cid = db.get_chat_by_jid("1")["id"]
    for media_only in [False, True]:
        actual = []
        cursor = None
        while hits := db.search_messages("winter budget", limit=2, chat_id=cid, media_only=media_only,
                                         before_id=cursor):
            assert len(hits) <= 2
            cursor = hits[-1]["id"]
            assert cursor not in actual
            actual.extend(hit["id"] for hit in hits)
        assert actual == [mid for i, mid in reversed(list(enumerate(ids))) if not media_only or i not in (0, 4)]


@pytest.mark.parametrize(("body", "query", "match"), [
    ("spreadsheet total sheet", "sheet", "sheet"),
    ("school " * 80 + "café", "cafe", "café"),
    ("The coöperative", "co\u0308operative", "coöperative"),
    ("arrive at the gate", "gate_arr", "gate"),
    ("מחר פגישת עבודה", "עבודה פגיש", "פגישת"),
    ("Привет мир", "ПРИВЕТ", "Привет"),
])
def test_preview_marks_indexed_words_in_original_spelling(db, body, query, match):
    db.insert_message(chat_jid="1", timestamp=1, body=body)
    hit, = db.search_messages(query)
    snippet = hit["snippet_html"]
    assert f"<mark>{match}</mark>" in snippet
    assert "spread<mark>" not in snippet


def test_preview_from_matched_field_even_when_the_displayed_document_omits_it(db):
    sha = document(db, summary='Review <b>Paris</b> & "Lyon"', text="Other text")
    db.insert_message(chat_jid="1", timestamp=1, media_sha256=sha)
    hit, = db.search_messages("paris")
    assert hit["media_ai_text"] == "[Document] Other text"
    assert "&lt;b&gt;<mark>Paris</mark>&lt;/b&gt; &amp; &quot;Lyon&quot;" in hit["snippet_html"]


def test_preview_escapes_user_markup_and_bounds_long_tokens(db):
    body = '<mark>FAKE</mark> <img src="missing"> ' + "unbroken" * 6000
    db.insert_message(chat_jid="1", timestamp=1, body=body)
    snippet = db.search_messages("fake")[0]["snippet_html"]
    assert "&lt;mark&gt;<mark>FAKE</mark>&lt;/mark&gt;" in snippet
    assert "&lt;img" in snippet and "<img" not in snippet
    for query in ("fake", "unbroken"):
        snippet = db.search_messages(query)[0]["snippet_html"]
        assert snippet.count("<mark>") == snippet.count("</mark>") == 1
        assert len(re.sub(r"</?mark>", "", snippet)) < 300


def test_empty_and_operator_like_queries_are_literal_and_bounded(db):
    db.insert_message(chat_jid="1", timestamp=1, body="review OR draft")
    db.insert_message(chat_jid="1", timestamp=2, body="draft")
    assert not db.search_messages(" _ ! --- ?")
    assert len(db.search_messages('review" OR (dr*')) == 1
    assert len(db.search_messages("review " * 70)) == 1
    with pytest.raises(ValueError, match="512"):
        db.search_messages("x" * 513)
    assert not db._conn.in_transaction
