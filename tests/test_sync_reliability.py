"""Retry, integrity, and privacy regressions for multi-PC sync."""

from __future__ import annotations

import gzip
import json
from contextlib import closing

import pytest

from whatsapp_vault.cloud_sync import (
    get_cloud_sync_status,
    push_to_shared_folder,
    sync_with_shared_folder,
    validate_sync_folder,
)
from whatsapp_vault.db import VaultDB


@pytest.fixture
def pcs(tmp_path):
    shared = tmp_path / "shared"
    with closing(VaultDB(tmp_path / "home" / "vault.db")) as home, \
         closing(VaultDB(tmp_path / "work" / "vault.db")) as work:
        for db in (home, work):
            db.set_setting("sync_folder", str(shared))
        yield home, work, shared


def _bundle(shared, bundle_id):
    return json.loads(gzip.decompress((shared / "bundles" / f"{bundle_id}.json.gz").read_bytes()))


def _seed(db):
    stored = db.media_store.store_bytes(b"photo", original_name="photo.png")
    db.register_media(stored)
    db.insert_message(chat_jid="team@g.us", timestamp=100, body="text")
    # No external ID. Losing the hash would change the message fingerprint on retry.
    db.insert_message(chat_jid="team@g.us", timestamp=200, body="caption",
                      message_type="image", media_sha256=stored.sha256)
    return stored


def test_pull_does_not_reenable_or_rename_unchecked_chat(pcs):
    home, work, shared = pcs
    jid = "100@S.WhatsApp.Net"
    home.insert_message(chat_jid=jid, timestamp=100, body="personal message")
    approved = home.upsert_chat("allowed@g.us", "Approved")
    home.insert_message(chat_jid="allowed@g.us", timestamp=100, body="work message")
    home.set_sync_filter(mode="selected", allowed_chat_ids=[approved], name_patterns=["Office"])
    work.insert_message(chat_jid=jid, chat_title="Office team", timestamp=200, body="remote")
    work.insert_message(chat_jid="new@g.us", chat_title="Team", timestamp=300, body="incoming")
    push_to_shared_folder(work, shared)

    report = sync_with_shared_folder(home, shared)
    assert report.messages_pulled == 2
    assert home.get_effective_sync_chat_ids() == {approved}
    assert home.get_chat_by_jid(jid)["title"] == "100"
    assert home.get_chat_by_jid("new@g.us")["sync_enabled"] == 0
    assert [m["body"] for m in _bundle(shared, report.bundle_pushed)["messages"]] == ["work message"]
    for csv in (shared / "ai-archive").rglob("*.csv"):
        assert b"personal message" not in csv.read_bytes()

    home.insert_message(chat_jid=jid, timestamp=400, body="also private")
    assert sync_with_shared_folder(home, shared).messages_pushed == 0
    assert home.count_unpushed_messages() == 2


def test_shared_attachment_never_exposes_private_original_filename(pcs):
    home, _, shared = pcs
    stored = home.media_store.store_bytes(b"book", original_name="private-family-name.pdf")
    home.register_media(stored)
    home.insert_message(chat_jid="1", timestamp=100, media_sha256=stored.sha256)
    home.insert_message(chat_jid="2", timestamp=100, media_sha256=stored.sha256)
    home.set_sync_filter(mode="selected", allowed_chat_ids=[home.get_chat_by_jid("2")["id"]])

    report = sync_with_shared_folder(home, shared)
    bundle = _bundle(shared, report.bundle_pushed)
    assert bundle["media"][0]["sha256"] == stored.sha256
    assert "private-family-name" not in json.dumps(bundle)
    assert home.get_media(stored.sha256)["original_name"] == "private-family-name.pdf"


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_pending_pull_retries_only_unavailable_messages_without_duplicates(pcs, damage):
    home, work, shared = pcs
    stored = _seed(home)
    home.upsert_media_enrichment(stored.sha256, kind="image", summary="image summary")
    bundle_id = push_to_shared_folder(home, shared)["bundle_id"]
    blob = shared / "media" / stored.rel_path
    if damage == "missing":
        blob.unlink()
    else:
        blob.write_bytes(b"wrong")

    report = sync_with_shared_folder(work, shared)
    assert report.to_dict()["bundles_pending"] == 1
    assert report.bundles_pulled == report.messages_pushed == 0
    assert report.messages_pulled == 1
    assert work.get_chat_by_jid("team@g.us")["message_count"] == 1
    assert not work.get_media(stored.sha256)
    assert not work.get_media_enrichment(stored.sha256)
    assert bundle_id not in work.get_applied_bundle_ids()
    assert get_cloud_sync_status(work)["pending_remote_bundles"] == 1
    assert work.list_sync_runs()[0]["status"] == "partial"
    assert not list(work.media_store.root.rglob("*.tmp"))
    assert sync_with_shared_folder(work, shared).messages_pulled == 0

    blob.write_bytes(b"photo")
    retry = sync_with_shared_folder(work, shared)
    assert retry.bundles_pulled == retry.messages_pulled == retry.media_pulled == 1
    assert retry.enrichments_pulled == 1
    assert retry.bundles_pending == 0
    assert work.search_messages("caption")[0]["media_sha256"] == stored.sha256
    assert work.get_chat_by_jid("team@g.us")["message_count"] == 2
    assert work.check_integrity()["ok"]
    assert sync_with_shared_folder(work, shared).messages_pulled == 0


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_push_defers_only_damaged_messages_until_restored(pcs, damage):
    home, work, shared = pcs
    stored = _seed(home)
    home.upsert_media_enrichment(stored.sha256, kind="image", summary="image summary")
    src = home.media_store.root / stored.rel_path
    if damage == "missing":
        src.unlink()
    else:
        src.write_bytes(b"wrong")
    report = sync_with_shared_folder(home, shared, refresh_ai_archive=False)
    assert report.messages_pushed == report.to_dict()["messages_deferred"] == 1
    assert _bundle(shared, report.bundle_pushed)["media"] == []
    assert report.enrichments_pushed == 0
    assert home.count_unpushed_messages() == 1
    assert not (shared / "media" / stored.rel_path).exists()
    assert not list(shared.rglob("*.tmp"))
    assert sync_with_shared_folder(home, shared).bundle_pushed is None

    src.write_bytes(b"photo")
    retry = sync_with_shared_folder(home, shared)
    assert retry.messages_pushed == retry.media_pushed == 1
    assert retry.messages_deferred == 0
    assert retry.enrichments_pushed == 1
    assert sync_with_shared_folder(work, shared).messages_pulled == 2
    assert work.check_integrity()["ok"]


def test_same_size_damage_repaired_in_both_directions_with_different_extensions(pcs):
    home, work, shared = pcs
    stored = _seed(home)
    remote_file = shared / "media" / stored.rel_path
    remote_file.parent.mkdir(parents=True)
    remote_file.write_bytes(b"wrong")
    other = work.media_store.store_bytes(b"photo", original_name="other.jpg")
    work.register_media(other)
    local_file = work.media_store.root / other.rel_path
    local_file.write_bytes(b"wrong")

    assert push_to_shared_folder(home, shared)["media_pushed"] == 1
    assert remote_file.read_bytes() == b"photo"
    assert sync_with_shared_folder(work, shared).media_pulled == 1
    assert local_file.read_bytes() == b"photo"
    assert work.check_integrity()["ok"]


def test_invalid_bundles_do_not_partially_write_rows_or_block_valid_ones(pcs):
    home, work, shared = pcs
    home.insert_message(chat_jid="1", timestamp=100, body="valid")
    push_to_shared_folder(home, shared)
    bundles = shared / "bundles"
    bad_docs = [
        [],
        {"schema_version": 42},
        {"messages": ["wrong type"]},
        {"messages": [{"chat_jid": "2", "timestamp": 100}, {"timestamp": 200}]},
        {"messages": [{"chat_jid": "2", "timestamp": "NaN"}]},
        {"messages": [{"chat_jid": "2", "timestamp": 100, "body": ["not text"]}]},
        {"messages": [{"chat_jid": "2", "timestamp": 100, "body": "\ud800"}]},
    ]
    for i, doc in enumerate(bad_docs):
        (bundles / f"bad{i}.json.gz").write_bytes(gzip.compress(json.dumps(doc).encode()))
    (bundles / "incomplete.json.gz").write_bytes(b"unfinished")

    report = sync_with_shared_folder(work, shared)
    assert report.messages_pulled == report.bundles_pulled == 1
    assert report.bundles_pending == len(bad_docs) + 1
    assert work.get_chat_by_jid("2") is None
    assert work.get_stats()["messages_count"] == 1


def test_sync_folder_may_not_overlap_private_storage(pcs):
    home, _, _ = pcs
    local = home.db_path.parent
    for folder in (local, local.parent, local / "media", local / "media" / "sub",
                   local / "usb_staging", local / "ai-archive" / "sub"):
        with pytest.raises(ValueError, match="dedicated"):
            sync_with_shared_folder(home, folder)
    assert validate_sync_folder(home, local / "sync") == local / "sync"


def test_redirected_media_directory_is_rejected(pcs):
    home, _, shared = pcs
    stored = _seed(home)
    dest = shared / "media" / stored.sha256[:2]
    dest.parent.mkdir(parents=True)
    other = shared.parent / "other"
    other.mkdir()
    try:
        dest.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    assert push_to_shared_folder(home, shared)["messages_deferred"] == 1
    assert not list(other.iterdir())


def test_failed_publication_cleans_temp_and_preserves_watermark(pcs, monkeypatch):
    home, _, shared = pcs
    home.insert_message(chat_jid="team@g.us", timestamp=100, body="text")

    def fail(*args):
        raise OSError("publication failed")

    with monkeypatch.context() as m:
        # Immutable bundle publication uses an exclusive move on Windows and
        # an exclusive link elsewhere. Inject the fault at the actual boundary.
        import os
        m.setattr("whatsapp_vault.cloud_sync.os." + ("rename" if os.name == "nt" else "link"), fail)
        with pytest.raises(OSError, match="publication failed"):
            push_to_shared_folder(home, shared)
    assert not list((shared / "bundles").iterdir())
    assert home.count_unpushed_messages() == 1
    assert push_to_shared_folder(home, shared)["messages_pushed"] == 1


def test_old_enrichment_cannot_overwrite_newer_pending_edit(pcs):
    home, work, shared = pcs
    stored = _seed(home)
    home.upsert_media_enrichment(stored.sha256, kind="image", summary="old",
                                 updated_at="2026-01-01T00:00:00Z")
    push_to_shared_folder(home, shared)
    _seed(work)
    work.upsert_media_enrichment(stored.sha256, kind="image", summary="new",
                                 updated_at="2026-01-02T00:00:00Z")

    report = sync_with_shared_folder(work, shared)
    assert report.enrichments_pulled == 0
    assert report.enrichments_pushed == 1
    assert sync_with_shared_folder(home, shared).enrichments_pulled == 1
    for db in (home, work):
        assert db.get_media_enrichment(stored.sha256)["summary"] == "new"


def test_non_ascii_machine_id_still_makes_discoverable_bundle(pcs):
    home, work, shared = pcs
    home.set_setting("machine_id", "מחשב")
    home.insert_message(chat_jid="team@g.us", timestamp=100, body="text")
    push_to_shared_folder(home, shared)
    assert get_cloud_sync_status(work)["pending_remote_bundles"] == 1
    assert sync_with_shared_folder(work, shared).messages_pulled == 1


def test_partial_pull_preserves_complete_shared_mirror_until_retry(pcs):
    home, work, shared = pcs
    stored = _seed(home)
    sync_with_shared_folder(home, shared)
    mirror = shared / "ai-archive"

    def snapshot():
        return {str(p.relative_to(mirror)): p.read_bytes() for p in mirror.rglob("*") if p.is_file()}

    previous = snapshot()
    assert json.loads(previous["index.json"])["totals"]["messages"] == 2

    blob = shared / "media" / stored.rel_path
    blob.unlink()
    work.insert_message(chat_jid="office@g.us", timestamp=300, body="office update")
    report = sync_with_shared_folder(work, shared)
    assert report.bundles_pending == report.messages_pushed == 1
    assert report.ai_archive_files_written == 0
    assert "archive refresh deferred" in work.list_sync_runs()[0]["detail"]
    assert snapshot() == previous

    blob.write_bytes(b"photo")
    retry = sync_with_shared_folder(work, shared)
    assert retry.bundles_pending == 0
    assert retry.ai_archive_files_written > 0
    assert json.loads(snapshot()["index.json"])["totals"]["messages"] == 3


@pytest.mark.parametrize("field", ["reply_preview", "media_sha256", "reactions", "sender_name", "external_id"])
def test_repair_during_publication_is_sent_on_next_push(pcs, monkeypatch, field):
    home, work, shared = pcs
    blob = home.media_store.store_bytes(b"recovered photo", original_name="photo.png")
    home.register_media(blob)
    original = dict(chat_jid="team@g.us", timestamp=101, body="repair", external_id="m1")
    if field == "external_id":
        original["external_id"] = None
    repair = {
        "reply_preview": "Recovered quote",
        "media_sha256": blob.sha256,
        "reactions": [{"emoji": "👍"}],
        "sender_name": "Alex",
        "external_id": "recovered-id",
    }[field]
    home.insert_message(**original)
    home.insert_message(chat_jid="team@g.us", timestamp=102, body="unchanged")
    record = home.record_bundle

    def repair_before_receipt(**kwargs):
        assert not home.insert_message(**{**original, field: repair}).inserted
        record(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(home, "record_bundle", repair_before_receipt)
        first = push_to_shared_folder(home, shared)
    assert first["messages_pushed"] == 2
    assert _bundle(shared, first["bundle_id"])["messages"][0][field] != repair
    assert home.count_unpushed_messages() == 1
    assert sync_with_shared_folder(work, shared, refresh_ai_archive=False).messages_pulled == 2

    retry = push_to_shared_folder(home, shared)
    assert retry["messages_pushed"] == 1
    assert _bundle(shared, retry["bundle_id"])["messages"][0][field] == repair
    assert home.count_unpushed_messages() == 0
    sync_with_shared_folder(work, shared, refresh_ai_archive=False)
    messages = work.get_chat_messages(work.get_chat_by_jid("team@g.us")["id"])
    assert len(messages) == 2
    assert messages[0][field] == repair
    assert work.check_integrity()["ok"]
