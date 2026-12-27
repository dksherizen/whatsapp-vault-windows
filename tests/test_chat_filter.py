"""Literal text filtering in the conversation sidebar."""

from contextlib import closing

import pytest

from whatsapp_vault.db import VaultDB


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        yield vault


def _titles(db, term, **filters):
    return [chat["title"] for chat in db.list_chats(search=term, **filters)]


def test_literal_underscore_in_title_and_jid(db):
    db.upsert_chat("1", title="Ops_1")
    db.upsert_chat("2", title="OpsA1")
    db.upsert_chat("user_123@local.export", title="Office")
    db.upsert_chat("userA123@local.export", title="Personal")
    assert _titles(db, " ops_1 ") == ["Ops_1"]
    assert _titles(db, "USER_123@") == ["Office"]
    assert set(_titles(db, "_")) == {"Ops_1", "Office"}


def test_literal_percent_in_preview(db):
    db.insert_message(chat_jid="1", chat_title="Project", timestamp=1, body="Budget 50% used")
    db.insert_message(chat_jid="2", chat_title="Family", timestamp=2, body="Budget 500 used")
    assert _titles(db, "%") == ["Project"]
    assert _titles(db, "50% used") == ["Project"]
    assert _titles(db, "budget") == ["Family", "Project"]


@pytest.mark.parametrize("term", ["!", "!%", "!%_", "\\", "\\!%_"])
def test_backslash_and_escape_character_are_literal(db, term):
    db.upsert_chat("1", title=r"Files\!%_")
    db.upsert_chat("2", title="Files%_")
    db.upsert_chat("3", title="Files abc")
    assert _titles(db, term) == [r"Files\!%_"]


def test_filter_still_respects_chat_kind_and_limit(db):
    db.upsert_chat("1@g.us", title="Ops_Alpha", pinned=True)
    db.upsert_chat("2@g.us", title="Ops_Beta")
    db.upsert_chat("3", title="Ops_Gamma")
    db.upsert_chat("4", title="OpsDelta")
    assert _titles(db, "ops_", kind="direct") == ["Ops_Gamma"]
    assert _titles(db, "OPS_", kind="groups", limit=1) == ["Ops_Alpha"]
    assert _titles(db, "ops", kind="groups", limit=None) == ["Ops_Alpha", "Ops_Beta"]
    assert len(_titles(db, "  ")) == 4
