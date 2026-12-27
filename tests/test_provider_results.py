"""Successful HTTP status does not guarantee safe or usable AI output."""

from __future__ import annotations

import gzip
import io
import json
import zipfile
from contextlib import closing
from unittest.mock import patch

import pytest

from whatsapp_vault.cloud_sync import sync_with_shared_folder
from whatsapp_vault.db import VaultDB
from whatsapp_vault.exporter import export_zip_bundle
from whatsapp_vault.media_enrich import (
    MediaEnrichmentManager,
    enrich_single_media,
    read_enrich_config,
    write_enrich_config,
)
from whatsapp_vault.verify_bundle import verify_bundle

KEY = "synthetic-provider-secret-12345"


@pytest.fixture
def vault(tmp_path):
    with closing(VaultDB(tmp_path / "local" / "vault.db")) as db:
        write_enrich_config(db, {"api_key": KEY, "api_base": "https://synthetic.invalid/v1"})
        cid = db.upsert_chat("1", title="Work")
        db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
        yield db


def _attach(db, name):
    item = db.media_store.store_bytes(name.encode(), original_name=name)
    db.register_media(item)
    db.insert_message(chat_jid="1", timestamp=123, media_sha256=item.sha256)
    return next(row for row in db.list_enrichable_media() if row["sha256"] == item.sha256)


@pytest.mark.parametrize(("name", "reply"), [
    ("memo.opus", "Authorization failed for " + KEY),
    ("memo.opus", json.dumps({"text": "Echo " + KEY}).replace("synthetic", r"\u0073ynthetic")),
    ("photo.jpg", json.dumps({"choices": [{"message": {"content": "Echo " + KEY}}]})),
    ("photo.jpg", json.dumps({"choices": [{"message": {"content": [{"text": KEY}]}}]})),
])
def test_credential_echo_is_not_cached_logged_or_shared(vault, tmp_path, name, reply):
    row = _attach(vault, name)
    manager = MediaEnrichmentManager(vault)
    with (
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch("urllib.request.urlopen", return_value=io.BytesIO(reply.encode())) as send,
    ):
        manager._run_worker([row], force=True)
        send.assert_called_once()
    state = manager.get_status()
    record = vault.get_media_enrichment(row["sha256"])
    assert state["failed"] == 1 and record["status"] == "error"
    assert KEY not in str(state) and KEY not in str(record)
    assert not vault.search_messages(KEY)
    assert not vault.get_unpushed_enrichments()

    shared = tmp_path / "shared"
    report = sync_with_shared_folder(vault, shared)
    assert report.enrichments_pushed == 0 and report.messages_pushed == 1
    for path in shared.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert KEY.encode() not in (gzip.decompress(data) if path.suffix == ".gz" else data)
    with zipfile.ZipFile(export_zip_bundle(vault, tmp_path / "backup.zip")) as bundle:
        assert all(KEY.encode() not in bundle.read(name) for name in bundle.namelist())


@pytest.mark.parametrize(("name", "reply", "mime"), [
    ("memo.opus", b"", "text/plain"),
    ("memo.opus", b"not json", "application/json"),
    ("memo.opus", b'{"text":"partial', ""),
    ("memo.opus", b'["not a transcript"]', ""),
    ("memo.opus", b"<html>login required</html>", "text/html"),
    ("memo.opus", b'{"error":{"message":"failure"},"text":"ignored"}', ""),
    ("memo.opus", b'{"text":{"message":"failure"}}', ""),
    ("memo.opus", b'{"text":"   "}', ""),
    ("photo.jpg", b'{}', ""),
    ("photo.jpg", b'{"choices":[]}', ""),
    ("photo.jpg", b'{"choices":[{"message":{"content":null}}]}', ""),
    ("photo.jpg", b'{"choices":[{"message":{"content":[{"text":1}]}}]}', ""),
    ("photo.jpg", b'{"choices":[{"message":{"content":" "}}]}', ""),
])
def test_malformed_success_stays_retryable(vault, name, reply, mime):
    item = _attach(vault, name)
    config = read_enrich_config(vault, include_secret=True)
    bad = io.BytesIO(reply)
    bad.headers = {"Content-Type": mime}
    if name.endswith(".opus"):
        good = io.BytesIO(b"   Confirmed   result   ")
        if mime:
            good.headers = {"Content-Type": "text/plain; charset=utf-8"}
    else:
        good = io.BytesIO(b'{"choices":[{"message":{"content":[{"text":"Confirmed"},{"text":"result"}]}}]}')
    with (
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch("urllib.request.urlopen", side_effect=[bad, good]),
    ):
        failed = enrich_single_media(vault, item, config)
        assert failed["action"] == "error" and not vault.get_unpushed_enrichments()
        retried = enrich_single_media(vault, item, config)
        assert retried["action"] == "enriched"
        assert retried["record"]["summary"] == "Confirmed result"


@pytest.mark.parametrize("include_ai", [False, True])
def test_portable_snapshot_omits_legacy_errors_and_deleted_tokens(vault, tmp_path, include_ai):
    failure = _attach(vault, "memo.opus")
    image = _attach(vault, "photo.jpg")
    old_token = "syntheticretiredprovidertoken"
    old_error = f"Provider 401 echoed {KEY}"
    vault.upsert_media_enrichment(failure["sha256"], kind="voice", status="error", error=old_error)
    vault.upsert_media_enrichment(image["sha256"], kind="image", summary=old_token)
    vault.upsert_media_enrichment(image["sha256"], kind="image", summary="Retained summary")
    # Simulate an interrupted legacy index refresh that left a second obsolete copy.
    vault._conn.execute(
        "INSERT INTO media_enrichments_fts(sha256, summary) VALUES (?, 'obsoleteindexcopy')",
        (image["sha256"],),
    )
    vault._conn.commit()

    path = export_zip_bundle(vault, tmp_path / "archive.zip", include_ai_archive=include_ai)
    assert verify_bundle(path)["messages_count"] == 2
    with zipfile.ZipFile(path) as bundle:
        for name in bundle.namelist():
            data = bundle.read(name)
            assert KEY.encode() not in data and old_token.encode() not in data
            assert b"obsoleteindexcopy" not in data
        bundle.extractall(tmp_path / "copy")
    with closing(VaultDB(tmp_path / "copy" / "vault.db")) as restored:
        assert restored.get_media_enrichment(failure["sha256"])["error"] == ""
        assert restored.check_integrity()["ok"]
        assert len(restored.search_messages("Retained")) == 1
    assert vault.get_setting("enrich_api_key") == KEY
    assert vault.get_media_enrichment(failure["sha256"])["error"] == old_error
    assert vault.get_media_enrichment(image["sha256"])["summary"] == "Retained summary"
