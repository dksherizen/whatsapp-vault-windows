"""Scope changes while media enrichment is running must apply to pending uploads."""

from __future__ import annotations

import io
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from whatsapp_vault.db import VaultDB
from whatsapp_vault.media_enrich import MediaEnrichmentManager, enrich_single_media


@pytest.fixture
def db(tmp_path: Path) -> Iterator[VaultDB]:
    vault = VaultDB(tmp_path / "vault.db")
    try:
        yield vault
    finally:
        vault.close()


def _attach(db: VaultDB, title: str, filename: str) -> tuple[int, str]:
    media = db.media_store.store_bytes(filename.encode(), original_name=filename)
    db.register_media(media)
    jid = f"{title.lower()}@g.us"
    chat_id = db.upsert_chat(jid, title=title)
    db.insert_message(chat_jid=jid, timestamp=1728000000.0, media_sha256=media.sha256)
    return chat_id, media.sha256


@pytest.mark.parametrize("force", [False, True])
def test_active_job_respects_new_selection_before_next_file(db: VaultDB, force: bool) -> None:
    # Hold the first mocked network operation in flight while the UI changes scope.
    files = {
        name: _attach(db, title, name)
        for name, title in (("one.jpg", "First"), ("two.jpg", "Second"))
    }
    sending = threading.Event()
    resume = threading.Event()
    completed = threading.Event()
    manager = MediaEnrichmentManager(db, on_complete=lambda _: completed.set())
    manager.update_config({"api_key": "test-key"})

    def send(request, timeout):
        sending.set()
        assert resume.wait(5)
        return io.BytesIO(b'{"choices":[{"message":{"content":"Photo"}}]}')

    with patch("urllib.request.urlopen", side_effect=send) as provider:
        manager.start(force=force)
        try:
            assert sending.wait(5)
            current = manager.get_status()["current_file"]
            kept_id, kept_sha = files.pop(current)
            excluded_name, (_, excluded_sha) = files.popitem()
            db.set_sync_filter(mode="selected", allowed_chat_ids=[kept_id])
        finally:
            resume.set()
        assert completed.wait(5)
        provider.assert_called_once()
    state = manager.get_status()
    assert state["status"] == "completed" and state["processed"] == state["total"] == 2
    assert (state["enriched"], state["skipped"], state["failed"]) == (1, 1, 0)
    assert "selection changed" in state["message"] and excluded_name not in str(state["logs"])
    assert db.get_media_enrichment(kept_sha)["status"] == "completed"
    assert db.get_media_enrichment(excluded_sha) is None


@pytest.mark.parametrize("name", ["photo.jpg", "voice.opus"])
def test_revocation_during_payload_preparation_stops_dispatch(db: VaultDB, name: str) -> None:
    _, sha = _attach(db, "Office", name)
    db.set_sync_filter(mode="selected", allowed_chat_ids=[], name_patterns=["OFFICE"])
    [item] = db.list_enrichable_media(allowed_chat_ids=db.get_effective_sync_chat_ids())
    read = Path.read_bytes

    def revoke_after_read(path):
        payload = read(path)
        db.set_sync_filter(name_patterns=[])
        return payload

    with (
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch.object(Path, "read_bytes", revoke_after_read),
        patch("urllib.request.urlopen") as send,
    ):
        result = enrich_single_media(db, item, {"api_key": "test-key"})
        send.assert_not_called()
    assert result == {"action": "skipped", "reason": "out_of_scope"}
    assert db.get_media_enrichment(sha) is None


def test_shared_blob_remains_eligible_only_while_a_referencing_chat_is_allowed(db: VaultDB) -> None:
    work, sha = _attach(db, "Office", "shared.jpg")
    other, _ = _attach(db, "Family", "shared.jpg")
    [item] = db.list_enrichable_media()
    db.set_sync_filter(mode="selected", allowed_chat_ids=[work])
    assert db.is_media_in_sync_scope(sha)
    db.set_sync_filter(allowed_chat_ids=[other])
    assert db.is_media_in_sync_scope(sha)
    db.set_chat_sync_enabled(other, False)

    # No need to rebuild the full list of chats or media for each queued file.
    with (
        patch.object(db, "get_sync_filter", side_effect=AssertionError("full chat scan")),
        patch.object(db, "list_enrichable_media", side_effect=AssertionError("full media scan")),
        patch.object(db.media_store, "resolve_rel_path") as resolve,
        patch("urllib.request.urlopen") as send,
    ):
        result = enrich_single_media(db, item, {"api_key": "test-key"}, force=True)
        resolve.assert_not_called()
        send.assert_not_called()
    assert result["reason"] == "out_of_scope"
    assert db.get_media_enrichment(sha) is None


def test_stale_path_cannot_substitute_an_unselected_file(db: VaultDB) -> None:
    work, allowed_sha = _attach(db, "Office", "work.jpg")
    _, private_sha = _attach(db, "Family", "private.jpg")
    db.set_sync_filter(mode="selected", allowed_chat_ids=[work])
    item = db.get_media(allowed_sha)
    item["rel_path"] = db.get_media(private_sha)["rel_path"]
    with patch("urllib.request.urlopen") as send:
        result = enrich_single_media(db, item, {"api_key": "test-key"})
        send.assert_not_called()
    assert result == {"action": "skipped", "reason": "stale_media"}
    assert db.get_media_enrichment(allowed_sha) is None
