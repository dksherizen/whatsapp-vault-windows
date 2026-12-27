"""Only a selected message can authorize a filename from the shared blob table."""

from __future__ import annotations

import gzip
import hashlib
import json
import zipfile
from contextlib import closing

import pytest

from whatsapp_vault.cloud_sync import push_to_shared_folder
from whatsapp_vault.db import VaultDB
from whatsapp_vault.export_parser import import_whatsapp_txt_content
from whatsapp_vault.exporter import (
    export_csv,
    export_html,
    export_json,
    export_zip_bundle,
)
from whatsapp_vault.verify_bundle import verify_bundle


@pytest.fixture
def db(tmp_path):
    with closing(VaultDB(tmp_path / "local" / "vault.db")) as db:
        yield db


def _import(db, title, name, data, source="wa_export"):
    return import_whatsapp_txt_content(
        db, f"[01/13/25, 9:01] Sam: <attached: {name}>", chat_title=title, media_files={name: data}, source=source,
    )


def test_private_filename_from_duplicate_import_never_appears_in_work_transfer(db, tmp_path):
    # The duplicate stanza registers the second blob but the existing message
    # keeps its first attachment. Only Work now references the second blob.
    private = "sensitive-name.pdf"
    assert _import(db, "Private", private, b"original").messages_added == 1
    assert _import(db, "Private", private, b"updated").messages_skipped == 1
    assert _import(db, "Work", "project.pdf", b"updated").messages_added == 1
    cid = next(chat["id"] for chat in db.list_chats() if chat["title"] == "Work")
    db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
    neutral = hashlib.sha256(b"updated").hexdigest() + ".pdf"
    for render in (export_json, export_html, export_csv):
        data = render(db, cid)
        assert private.encode() not in data and neutral.encode() in data
    path = export_zip_bundle(db, tmp_path / "work.zip", chat_id=cid)
    assert verify_bundle(path)["messages_count"] == 1
    with zipfile.ZipFile(path) as bundle:
        assert all(private.encode() not in bundle.read(name) for name in bundle.namelist())

    sync = tmp_path / "sync"
    report = push_to_shared_folder(db, sync)
    data = gzip.decompress((sync / "bundles" / f"{report['bundle_id']}.json.gz").read_bytes())
    assert private.encode() not in data
    assert json.loads(data)["media"][0]["original_name"] == neutral
    # Local browsing and full downloads retain the original catalog metadata.
    assert db.get_chat_messages(cid)[0]["media_original_name"] == private
    assert private.encode() in export_json(db)


@pytest.mark.parametrize("source", ["wa_export", "ios_usb"])
def test_scoped_names_require_official_source_and_matching_attachment_identity(db, source):
    _import(db, "Work", "Project.PDF", b"report", source=source)
    message = db.get_chat_messages(1)[0]
    identity = json.dumps(["project.pdf", message["timestamp"], "Sam", ""])
    assert message["external_id"] == "wa-attachment:" + hashlib.sha256(identity.encode()).hexdigest()
    expected = "project.pdf" if source == "wa_export" else message["media_sha256"] + ".pdf"
    assert json.loads(export_json(db, 1))["media"][0]["original_name"] == expected
    assert db.get_unpushed_payload(allowed_chat_ids=[1])["media"][0]["original_name"] == expected
    assert db.get_unpushed_payload()["media"][0]["original_name"] == "Project.PDF"


def test_scoped_verifier_handles_two_names_for_the_same_file(db, tmp_path):
    # Pre-register the name used in the second message. The first message
    # must use a neutral name and the second needs spreadsheet protection.
    db.register_media(db.media_store.store_bytes(b"report", original_name="+memo.txt"))
    _import(db, "Work", "other.txt", b"report")
    _import(db, "Work", "+memo.txt", b"report")
    path = export_zip_bundle(db, tmp_path / "work.zip", chat_id=1)
    with zipfile.ZipFile(path) as bundle:
        assert b"'+memo.txt" in bundle.read("archive.csv")
    assert verify_bundle(path)["messages_count"] == 2


@pytest.mark.parametrize(("mime", "expected"), [
    ('Audio/OGG; name="Family secret.opus"; codecs=opus', "audio/ogg"),
    ('audio/ogg\r\nFamily secret.opus', "application/octet-stream"),
    ('application/vnd.openxmlformats-officedocument.wordprocessingml.document; name=Family secret.opus',
     "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
])
def test_scoped_outputs_drop_private_mime_parameters(db, tmp_path, mime, expected):
    from whatsapp_vault.ai_archive import build_ai_archive

    # A prior registration can leave private metadata behind for a reused file.
    media = db.media_store.store_bytes(b"synthetic", original_name="personal.opus", mime_type=mime)
    db.register_media(media)
    cid = db.upsert_chat("1", title="Work")
    db.insert_message(chat_jid="1", timestamp=100, media_sha256=media.sha256)
    db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
    archive = tmp_path / "archive"
    build_ai_archive(db, archive, allowed_chat_ids=[cid])
    for view in ("by-chat", "by-month"):
        csv, = (archive / view).rglob("*.csv")
        assert b"Family secret" not in csv.read_bytes()
        assert expected.encode() in csv.read_bytes()
    scoped = json.loads(export_json(db, cid))
    assert scoped["media"][0]["mime_type"] == expected
    path = export_zip_bundle(db, tmp_path / "work.zip", chat_id=cid)
    assert verify_bundle(path)["messages_count"] == 1
    with zipfile.ZipFile(path) as bundle:
        assert all(b"Family secret" not in bundle.read(name) for name in bundle.namelist())
    share = tmp_path / "shared"
    report = push_to_shared_folder(db, share)
    payload = gzip.decompress((share / "bundles" / f"{report['bundle_id']}.json.gz").read_bytes())
    assert b"Family secret" not in payload
    assert json.loads(payload)["media"][0]["mime_type"] == expected
    assert db.get_media(media.sha256)["mime_type"] == mime
    assert json.loads(export_json(db))["media"][0]["mime_type"] == mime
