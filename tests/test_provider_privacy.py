"""Provider credentials must stay bound to an origin and out of failed-job logs."""

from __future__ import annotations

import io
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from whatsapp_vault.db import VaultDB
from whatsapp_vault.media_enrich import (
    MediaEnrichmentManager,
    describe_image_api,
    read_enrich_config,
    write_enrich_config,
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[VaultDB]:
    vault = VaultDB(tmp_path / "vault.db")
    try:
        yield vault
    finally:
        vault.close()


KEY = "fake-provider-private-key"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.org/v1",
        "https://:443",
        "https://example.org:70001",
        "https://example.org:bad",
        "https://example.org:",
        "https://example.org/path?token=secret",
        "https://secret@example.org/",
        "https://example.org/path#secret",
        "https://example.org/line\nbreak",
        "https://example.org\\foo",
    ],
)
def test_invalid_url_does_not_partially_apply_other_settings(db: VaultDB, url: str) -> None:
    write_enrich_config(db, {"api_key": KEY, "docs_enabled": True})
    initial = db.get_all_settings()
    with pytest.raises(ValueError) as exc:
        write_enrich_config(
            db, {"api_base": url, "docs_enabled": False, "voice_model": "other", "clear_api_key": True}
        )
    assert "secret" not in str(exc.value)
    assert db.get_all_settings() == initial


@pytest.mark.parametrize(
    "changed", ["https://two.invalid/v1", "http://one.invalid", "https://one.invalid:8443"]
)
def test_origin_change_forgets_key_even_when_given_masked_placeholder(db: VaultDB, changed: str) -> None:
    initial = write_enrich_config(db, {"api_base": "https://one.invalid", "api_key": KEY})
    same = write_enrich_config(db, {"api_base": "https://ONE.invalid:443/path/", "api_key": ""})
    assert same["api_key_set"] and db.get_setting("enrich_api_key") == KEY
    updated = write_enrich_config(db, {"api_base": changed, "api_key": initial["api_key_masked"]})
    assert not updated["api_key_set"] and not db.get_setting("enrich_api_key")


def test_explicit_replacement_and_clear_without_key_field(db: VaultDB) -> None:
    write_enrich_config(db, {"api_key": KEY})
    replacement = "mock-replacement"
    new = write_enrich_config(db, {"api_base": "https://other.invalid", "api_key": replacement})
    assert new["api_key_set"] and replacement not in str(new)
    assert read_enrich_config(db, include_secret=True)["api_key"] == replacement
    assert not write_enrich_config(db, {"clear_api_key": True})["api_key_set"]
    assert not db.get_setting("enrich_api_key")


@pytest.mark.parametrize("url", ["http://localhost:1234/v1", "http://127.0.0.1", "http://[::1]:1234"])
def test_local_provider_works_without_sending_previous_key(db: VaultDB, tmp_path: Path, url: str) -> None:
    write_enrich_config(db, {"api_key": KEY})
    write_enrich_config(db, {"api_base": url})
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"synthetic")
    config = read_enrich_config(db, include_secret=True)
    with patch(
        "urllib.request.urlopen", return_value=io.BytesIO(b'{"choices":[{"message":{"content":"OK"}}]}')
    ) as send:
        text, _, _ = describe_image_api(photo, api_base=config["api_base"], api_key=config["api_key"])
    assert text == "OK"
    request = send.call_args.args[0]
    assert request.full_url == f"{url}/chat/completions"
    assert not request.has_header("Authorization")


def test_authorization_header_does_not_follow_provider_redirect(tmp_path: Path) -> None:
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"synthetic")
    reply = io.BytesIO(b'{"choices":[{"message":{"content":"OK"}}]}')
    with patch("urllib.request.urlopen", return_value=reply) as send:
        describe_image_api(photo, api_base="https://one.invalid/v1", api_key=KEY)
    original = send.call_args.args[0]
    assert original.get_header("Authorization") == f"Bearer {KEY}"
    redirect = urllib.request.HTTPRedirectHandler().redirect_request(
        original, None, 302, "Redirect", {}, "https://two.invalid/"
    )
    assert not redirect.has_header("Authorization")


@pytest.mark.parametrize("filename", ["photo.png", "memo.opus"])
def test_provider_errors_cannot_echo_credentials_or_private_data(db: VaultDB, filename: str) -> None:
    write_enrich_config(db, {"api_key": KEY})
    media = db.media_store.store_bytes(b"synthetic", original_name=filename)
    db.register_media(media)
    db.insert_message(chat_jid="group@g.us", timestamp=1728000000.0, media_sha256=media.sha256)
    manager = MediaEnrichmentManager(db)
    echoed = f"private-message-body {KEY}"
    response = io.BytesIO(echoed.encode())
    error = urllib.error.HTTPError("https://example.invalid", 401, echoed, {}, response)
    with (
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch("urllib.request.urlopen", side_effect=error) as send,
    ):
        manager._run_worker(db.list_enrichable_media(), force=True)
    send.assert_called_once()
    assert response.closed
    stored = db.get_media_enrichment(media.sha256)
    state = manager.get_status()
    assert stored["status"] == "error" and "HTTP 401" in stored["error"]
    assert state["failed"] == 1 and "HTTP 401" in str(state["logs"])
    for output in [str(stored), str(state)]:
        assert "private-message-body" not in output
        assert KEY not in output


@pytest.mark.parametrize("replacement", [{"api_base": "https://two.invalid/v1"}, {"clear_api_key": True}])
def test_queued_upload_rechecks_provider_after_encoding(db: VaultDB, replacement: dict) -> None:
    write_enrich_config(db, {"api_key": KEY})
    photo = db.media_store.store_bytes(b"synthetic", original_name="photo.png")
    db.register_media(photo)
    db.insert_message(chat_jid="group@g.us", timestamp=1728000000.0, media_sha256=photo.sha256)
    manager = MediaEnrichmentManager(db)

    def change_provider(_path):
        manager.update_config(replacement)
        return b"synthetic"

    with patch.object(Path, "read_bytes", change_provider), patch("urllib.request.urlopen") as send:
        manager._run_worker(db.list_enrichable_media(), force=True)

    send.assert_not_called()
    assert db.get_media_enrichment(photo.sha256) is None
    assert manager.get_status()["skipped"] == 1


@pytest.mark.parametrize(("filename", "mime", "expected"), [
    ("voice.opus", "audio/ogg", b"Content-Type: audio/ogg\r\n"),
    ("picture.jpg", "image/jpeg", b"data:image/jpeg;base64,"),
])
def test_provider_never_receives_catalog_filename_in_mime_parameters(db, filename, mime, expected):
    original = mime + '; name="personal-family-photo.jpg"'
    media = db.media_store.store_bytes(b"synthetic", original_name=filename, mime_type=original)
    db.register_media(media)
    db.insert_message(chat_jid="work@g.us", timestamp=1, media_sha256=media.sha256)
    manager = MediaEnrichmentManager(db)
    manager.update_config({"api_key": KEY})
    reply = b'{"text":"Meeting","choices":[{"message":{"content":"Report"}}]}'
    with (
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch("urllib.request.urlopen", return_value=io.BytesIO(reply)) as send,
    ):
        manager._run_worker(db.list_enrichable_media(), force=True)
    send.assert_called_once()
    payload = send.call_args.args[0].data
    assert b"personal-family-photo" not in payload
    assert expected in payload
    assert manager.get_status()["enriched"] == 1
