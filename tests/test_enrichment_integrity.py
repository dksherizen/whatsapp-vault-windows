"""Media enrichment must process only the content approved by the local chat selection."""

from __future__ import annotations

import base64
import io
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from whatsapp_vault.ai_archive import build_ai_archive
from whatsapp_vault.db import VaultDB
from whatsapp_vault.media_enrich import enrich_single_media


@pytest.fixture
def vault(tmp_path):
    with closing(VaultDB(tmp_path / "vault" / "vault.db")) as db:
        yield db


def _work_attachment(vault, name, data=b"ALLOWED"):
    stored = vault.media_store.store_bytes(data, original_name=name)
    vault.register_media(stored)
    chat_id = vault.upsert_chat("office@g.us", title="Office")
    vault.insert_message(chat_jid="office@g.us", timestamp=100, media_sha256=stored.sha256)
    vault.set_sync_filter(mode="selected", allowed_chat_ids=[chat_id])
    [item] = vault.list_enrichable_media(allowed_chat_ids=vault.get_effective_sync_chat_ids())
    return item, vault.media_store.root / stored.rel_path


@pytest.mark.parametrize(
    ("filename", "local"),
    [
        ("brief.txt", False), ("brief.docx", False), ("brief.pdf", False),
        ("note.opus", True), ("note.opus", False), ("image.png", False),
    ],
)
def test_replacement_bytes_cannot_be_processed_or_shared(vault, tmp_path, filename, local):
    item, blob = _work_attachment(vault, filename)
    # Replace bytes while preserving the approved path, metadata, and file size.
    blob.write_bytes(b"PRIVATE")
    whisper = Mock()
    with (
        patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=whisper)}),
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=local),
        patch("urllib.request.urlopen") as send,
    ):
        result = enrich_single_media(vault, item, {"api_key": "fake-key", "prefer_local_whisper": local})
    assert result["action"] == "error"
    assert "SHA-256" in result["record"]["error"]
    assert "PRIVATE" not in str(result)
    send.assert_not_called()
    whisper.assert_not_called()
    assert vault.get_media_enrichment(item["sha256"])["status"] == "error"
    assert not vault.get_unpushed_enrichments(allowed_chat_ids=vault.get_effective_sync_chat_ids())
    mirror = tmp_path / "shared" / "ai-archive"
    report = build_ai_archive(vault, mirror, allowed_chat_ids=vault.get_effective_sync_chat_ids())
    assert report.messages_indexed == 1 and report.media_enriched == 0
    assert all(b"PRIVATE" not in p.read_bytes() for p in mirror.rglob("*.csv"))


def test_text_verifies_bytes_beyond_the_extraction_prefix_and_retries(vault):
    original = b"Office" + b" " * (600 * 1024) + b"x"
    item, blob = _work_attachment(vault, "notes.md", original)
    blob.write_bytes(original[:-1] + b"y")
    assert enrich_single_media(vault, item, {})["action"] == "error"
    blob.write_bytes(original)
    result = enrich_single_media(vault, item, {})
    assert result["action"] == "enriched"
    assert result["record"]["extracted_text"] == "Office"


@pytest.mark.parametrize("padding", [0, 8 * 1024 * 1024])
def test_local_whisper_receives_verified_snapshot_even_if_file_changes(vault, padding):
    item, blob = _work_attachment(vault, "note.opus", b" " * padding + b"ALLOWED")

    def decode(stream):
        blob.write_bytes(b"PRIVATE")
        # Mimic a decoder that seeks and emits segments lazily.
        def segments():
            stream.seek(padding)
            yield SimpleNamespace(text=stream.read().decode())

        return segments(), None

    whisper = Mock()
    whisper.return_value.transcribe.side_effect = decode
    with (
        patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=whisper)}),
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=True),
        patch("urllib.request.urlopen") as send,
    ):
        result = enrich_single_media(vault, item, {"prefer_local_whisper": True})
    send.assert_not_called()
    assert whisper.call_args.kwargs["local_files_only"] is True
    assert result["record"]["transcript"] == "ALLOWED"


def test_local_only_missing_model_never_downloads_or_falls_back_to_provider(vault):
    item, _ = _work_attachment(vault, "memo.opus")
    whisper = Mock(side_effect=FileNotFoundError("synthetic cache miss"))
    with (
        patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=whisper)}),
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=True),
        patch("urllib.request.urlopen") as send,
    ):
        result = enrich_single_media(vault, item, {"local_only": True, "api_key": "fake-key"})
    assert whisper.call_args.kwargs["local_files_only"] is True
    send.assert_not_called()
    assert result["action"] == "error"
    assert "base model" in result["record"]["error"]
    assert not vault.get_unpushed_enrichments()


@pytest.mark.parametrize("filename", ["photo.png", "memo.opus"])
def test_api_request_encodes_the_same_bytes_it_verified(vault, filename):
    item, blob = _work_attachment(vault, filename)
    read = Path.read_bytes

    def replace_after_read(path):
        payload = read(path)
        blob.write_bytes(b"PRIVATE")
        return payload

    reply = b'{"choices":[{"message":{"content":"OK"}}]}' if item["kind"] == "image" else b'{"text":"OK"}'
    with (
        patch("whatsapp_vault.media_enrich.is_local_whisper_available", return_value=False),
        patch.object(Path, "read_bytes", replace_after_read),
        patch("urllib.request.urlopen", return_value=io.BytesIO(reply)) as send,
    ):
        result = enrich_single_media(vault, item, {"api_key": "fake-key"})
    assert result["action"] == "enriched"
    send.assert_called_once()
    payload = send.call_args.args[0].data
    if item["kind"] == "image":
        assert base64.b64encode(b"ALLOWED") in payload
        assert base64.b64encode(b"PRIVATE") not in payload
    else:
        assert b"ALLOWED" in payload and b"PRIVATE" not in payload


def test_pdf_fallback_rewinds_verified_stream_instead_of_reopening_source(vault):
    item, blob = _work_attachment(vault, "notes.pdf", b"BT (ALLOWED) Tj ET")

    def unavailable_reader(stream):
        stream.read()
        blob.write_bytes(b"BT (PRIVATE) Tj ET")
        raise ValueError("Try the fallback reader")

    reader = Mock(side_effect=unavailable_reader)
    with patch.dict(sys.modules, {"pypdf": SimpleNamespace(PdfReader=reader)}):
        result = enrich_single_media(vault, item, {})
    reader.assert_called_once()
    assert result["record"]["extracted_text"] == "ALLOWED"


def test_shared_sync_never_stages_replacement_bytes(vault, tmp_path, monkeypatch):
    from whatsapp_vault.cloud_sync import push_to_shared_folder

    item, blob = _work_attachment(vault, "work.txt")
    share = tmp_path / "shared"
    staged = []
    original_open = Path.open
    original_unlink = Path.unlink
    reads = 0

    def replace_between_reads(path, mode="r", *args, **kwargs):
        nonlocal reads
        if path == blob and mode == "rb":
            reads += 1
            if reads > 1:
                return io.BytesIO(b"PRIVATE")
        return original_open(path, mode, *args, **kwargs)

    def inspect_cleanup(path, *args, **kwargs):
        if path.is_relative_to(share) and path.suffix == ".tmp" and path.is_file():
            staged.append(path.read_bytes())
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", replace_between_reads)
    monkeypatch.setattr(Path, "unlink", inspect_cleanup)
    result = push_to_shared_folder(vault, share)
    assert b"PRIVATE" not in staged
    assert result["messages_pushed"] == result["media_pushed"] == 1
    assert (share / "media" / item["rel_path"]).read_bytes() == b"ALLOWED"
    assert reads == 1
