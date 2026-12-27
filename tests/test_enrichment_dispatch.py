"""Changing a saved processing policy must not authorize a pending request."""

import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from whatsapp_vault.db import VaultDB
from whatsapp_vault.media_enrich import MediaEnrichmentManager, extract_document_text


@pytest.fixture
def manager(tmp_path):
    def no_upload(*args, **kwargs):
        pytest.fail("A request was dispatched after its approval changed")

    with (
        closing(VaultDB(tmp_path / "vault.db")) as db,
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch("urllib.request.urlopen", side_effect=no_upload),
    ):
        job = MediaEnrichmentManager(db)
        job.update_config({"api_base": "https://first.invalid/v1", "api_key": "fake-key"})
        yield job


def _attach(manager, name):
    db = manager.db
    media = db.media_store.store_bytes(name.encode(), original_name=name)
    db.register_media(media)
    db.insert_message(chat_jid="work@g.us", timestamp=1728000000.0, media_sha256=media.sha256)
    return media.sha256


def _start_paused(manager, *, force=False):
    # Preserve the actual arguments supplied by start(), but let the test
    # choose the point at which the worker sees the next saved settings.
    with patch.object(threading.Thread, "start", autospec=True) as start:
        assert manager.start(force=force)["status"] == "running"
        start.assert_called_once()
        return start.call_args.args[0]


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("initial", "later"),
    [
        ({}, {"api_base": "https://second.invalid/v1", "api_key": "second-key"}),
        ({"images_enabled": False}, {"images_enabled": True}),
    ],
)
def test_pending_job_cannot_adopt_a_new_provider_or_permission(manager, force, initial, later):
    sha = _attach(manager, "brief.jpg")
    manager.update_config(initial)
    worker = _start_paused(manager, force=force)
    manager.update_config(later)
    worker.run()
    assert manager.get_status()["status"] == "completed"
    assert manager.db.get_media_enrichment(sha) is None


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("photo.jpg", {"images_enabled": False}),
        ("memo.opus", {"voice_enabled": False}),
        ("photo.jpg", {"vision_model": "other-model"}),
        ("memo.opus", {"voice_model": "other-model"}),
        ("photo.jpg", {"local_only": True}),
        ("memo.opus", {"local_only": True}),
    ],
)
def test_saved_edits_while_preparing_upload_skip_dispatch_and_cache(manager, name, change):
    sha = _attach(manager, name)
    worker = _start_paused(manager, force=True)
    read = Path.read_bytes

    def edit(path):
        payload = read(path)
        manager.update_config(change)
        return payload

    with patch.object(Path, "read_bytes", edit):
        worker.run()
    state = manager.get_status()
    assert state["status"] == "completed"
    assert (state["skipped"], state["enriched"], state["failed"]) == (1, 0, 0)
    assert manager.db.get_media_enrichment(sha) is None


@pytest.mark.parametrize("name", ["memo.opus", "photo.jpg"])
def test_cancel_during_last_payload_preparation_stays_cancelled(manager, name):
    sha = _attach(manager, name)
    worker = _start_paused(manager)
    read = Path.read_bytes

    def cancel(path):
        payload = read(path)
        manager.cancel()
        return payload

    with patch.object(Path, "read_bytes", cancel):
        worker.run()
    assert manager.get_status()["status"] == "cancelled"
    assert manager.db.get_media_enrichment(sha) is None


def test_disabling_document_extraction_skips_remaining_files(manager):
    shas = {_attach(manager, name) for name in ("first.txt", "second.txt")}
    worker = _start_paused(manager, force=True)

    def disable_after_extracting(path, **kw):
        result = extract_document_text(path, **kw)
        shas.remove(path.stem)
        manager.update_config({"docs_enabled": False})
        return result

    with patch("whatsapp_vault.media_enrich.extract_document_text", side_effect=disable_after_extracting) as read:
        worker.run()
        read.assert_called_once()
    assert manager.get_status()["status"] == "completed"
    [pending] = shas
    assert manager.db.get_media_enrichment(pending) is None


@pytest.mark.parametrize("base", ["http://127.0.0.1:1234/v1", "https://first.invalid/v1"])
def test_local_only_blocks_both_api_kinds_but_keeps_offline_documents(manager, base):
    images = _attach(manager, "brief.jpg")
    voice = _attach(manager, "memo.opus")
    document = _attach(manager, "brief.txt")
    manager.update_config({"local_only": True, "api_base": base, "api_key": "fake-key"})
    assert manager.get_config()["local_only"] is True
    _start_paused(manager, force=True).run()
    assert manager.db.get_media_enrichment(images) is None
    assert manager.db.get_media_enrichment(voice) is None
    assert manager.db.get_media_enrichment(document)["extracted_text"] == "brief.txt"


@pytest.mark.parametrize(
    "flag", ["images_enabled", "voice_enabled", "docs_enabled", "prefer_local_whisper", "local_only", "clear_api_key"]
)
def test_string_booleans_do_not_silently_broaden_or_mutate_settings(manager, flag):
    settings = manager.db.get_all_settings()
    with pytest.raises(ValueError):
        manager.update_config({"vision_model": "not-saved", flag: "false"})
    assert manager.db.get_all_settings() == settings


def test_stale_tab_cannot_restore_uploads_or_clear_a_new_key(manager):
    old_tab = manager.get_config()
    current = manager.update_config({"local_only": True, "api_key": "second-key"})
    with pytest.raises(RuntimeError):
        manager.update_config({
            "expected_revision": old_tab["revision"],
            "local_only": False,
            "clear_api_key": True,
        })
    assert current["revision"] != old_tab["revision"]
    assert manager.get_config() == current
