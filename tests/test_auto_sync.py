"""Exercise the same pass used by the tray and launch triggers."""
import shutil
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from checks.beta_matrix import check, seed
from whatsapp_vault.cloud_sync import connect_beta, get_cloud_sync_status
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp


@pytest.fixture
def peers(tmp_path):
    with patch("whatsapp_vault.usb_automation.WindowsPassword.read", return_value=None):
        a, b = (VaultApp(VaultConfig(tmp_path / name)) for name in ("home", "work"))
        folder = tmp_path / "shared"
        folder.mkdir()
        try:
            yield a, b, folder
        finally:
            a.close()
            b.close()


def test_auto_round_trip_and_retries(peers):
    a, b, folder = peers
    assert a.auto_sync()["state"] == "local"
    for app in (a, b):
        connect_beta(app.db, str(folder))
    with a.sync_lock, ThreadPoolExecutor(1) as pool:
        assert pool.submit(a.auto_sync).result(timeout=3)["state"] == "busy"
    with patch.object(a.usb_manager, "_check_idle", side_effect=RuntimeError):
        assert a.auto_sync()["state"] == "busy"
    seed(a.db, 0, 200, 4)
    a._refresh_after_import()
    with patch("whatsapp_vault.server.build_ai_archive", side_effect=OSError):
        assert b.auto_sync()["state"] == "index"
    assert b.sync_snapshot()["state"] == "pending" and b.sync_snapshot()["index_pending"]
    check(b.db, 200, 4)
    assert b.auto_sync()["state"] == "checked"
    assert b.db.get_setting("auto_index_retry") == "0"
    seed(b.db, 200, 400, 4)
    offline = folder.rename(folder.with_name("offline"))
    with pytest.raises(ValueError):
        b.auto_sync()
    assert not folder.exists()
    check(b.db, 400, 4)
    offline.rename(folder)
    assert b.auto_sync()["report"]["messages_pushed"] == 200
    assert a.auto_sync()["report"]["messages_pulled"] == 200
    for app in (a, b):
        for _ in range(3):
            report = app.auto_sync()["report"]
            assert not report["messages_pushed"] and not report["messages_pulled"]
        check(app.db, 400, 4)
    connect_beta(a.db, "")
    assert a.auto_sync()["state"] == "local"
    check(a.db, 400, 4)


def test_auto_privacy_and_partial_delivery(peers):
    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    seed(a.db, 0, 100, 1)
    cid = a.db.get_sync_filter()["effective_chat_ids"][0]
    a.db.insert_message(chat_jid="private", chat_title="Private", body="Local", timestamp=123)
    a.db.set_sync_filter(mode="selected", allowed_chat_ids=[cid], name_patterns=[])
    assert a.auto_sync()["report"]["messages_pushed"] == 100
    media = (folder / "media").rename(folder / "deferred")
    pending = b.auto_sync()
    assert pending["state"] == "pending"
    assert pending["report"]["messages_pulled"] == 99
    assert pending["report"]["bundles_pulled"] == 0
    from whatsapp_vault.ai_archive import get_ai_archive_status
    assert get_ai_archive_status(b.db, b.ai_archive_dir)["messages_indexed"] == 99
    shutil.copytree(media, folder / "media", dirs_exist_ok=True)
    assert b.auto_sync()["state"] == "checked"
    check(b.db, 100, 1)
    assert a.db._conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 101



def test_staging_under_deep_cloud_path(peers):
    a, b, folder = peers
    deep = folder / ("d" * max(1, 150 - len(str(folder))))
    deep.mkdir()
    for app in (a, b):
        connect_beta(app.db, str(deep))
    seed(a.db, 0, 1, 1)
    assert a.auto_sync()["report"]["media_pushed"] == 1
    assert b.auto_sync()["report"]["media_pulled"] == 1
    check(b.db, 1, 1)
    assert not list(deep.rglob("*.tmp"))


def test_small_batch_transient_deferral(peers):
    from whatsapp_vault import cloud_sync

    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    seed(a.db, 0, 1, 1)
    copy = cloud_sync._copy_verified_blob
    attempts = []

    def delayed(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise FileNotFoundError()
        return copy(*args, **kwargs)

    with patch.object(cloud_sync, "_copy_verified_blob", delayed):
        assert a.auto_sync()["state"] == "checked"
    assert len(attempts) == 2
    assert b.auto_sync()["report"]["media_pulled"] == 1
    check(b.db, 1, 1)


def test_folder_progress_pending_success_and_offline(peers, monkeypatch):
    from whatsapp_vault import cloud_sync

    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    seed(a.db, 0, 301, 4)
    a.db.insert_message(chat_jid="excluded", timestamp=1, body="local")
    cid = a.db.get_chat_by_jid("10001@s.whatsapp.net")["id"]
    a.db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
    assert a.db.beta_coverage()["originals"] == 4
    assert a.db.beta_coverage()["messages"] == 301
    snapshots = []
    copy = cloud_sync._copy_verified_blob

    def observe(*args, **kwargs):
        snapshots.append(a.sync_snapshot())
        return copy(*args, **kwargs)

    monkeypatch.setattr(cloud_sync, "_copy_verified_blob", observe)
    a.auto_sync()
    assert [s["done"] for s in snapshots] == [0, 1, 2, 3]
    assert all(s["state"] == "running" and s["elapsed"] >= 0 and s["total"] == 4 for s in snapshots)
    assert a.sync_snapshot()["state"] == "complete"
    assert a.sync_snapshot()["report"]["messages_pushed"] == 301
    media = (folder / "media").rename(folder / "delayed")
    b.auto_sync()
    assert b.sync_snapshot()["state"] == "pending"
    assert not cloud_sync.get_cloud_sync_status(b.db)["last_success_ts"]
    shutil.copytree(media, folder / "media", dirs_exist_ok=True)
    b.auto_sync()
    result = cloud_sync.get_cloud_sync_status(b.db)
    assert result["last_success_ts"] == result["last_report"]["synced_at"] > 0
    assert b.sync_snapshot()["state"] == "complete"
    folder.rename(folder.with_name("offline"))
    with pytest.raises(ValueError):
        b.auto_sync()
    assert b.sync_snapshot()["state"] == "failed" and not folder.exists()
    assert cloud_sync.get_cloud_sync_status(b.db)["last_success_ts"] == result["last_success_ts"]
    connect_beta(b.db, "")
    assert cloud_sync.get_cloud_sync_status(b.db)["last_success_ts"] is None


def test_progress_while_writing_and_merging_preserves_bundle(peers):
    from whatsapp_vault.cloud_sync import sync_with_shared_folder

    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    seed(a.db, 0, 1001, 0)
    events = []
    for app in (a, b):
        sync_with_shared_folder(app.db, folder, progress=lambda *args: events.append(args))
    files = [(n, total) for stage, n, total in events if stage == "Saving AI archive files"]
    assert sum(n == 0 for n, total in files) == 2
    for n, total in files:
        assert total > 0 and 0 <= n <= total
    assert files[-1][0] == files[-1][1]
    for prefix in ("Writing messages", "Merging incoming"):
        steps = [(done, total) for stage, done, total in events if stage.startswith(prefix)]
        assert steps[0] == (0, 1001) and steps[-1] == (1001, 1001)
        assert (500, 1001) in steps and steps == sorted(steps)
    check(b.db, 1001, 0)


def test_live_status_during_manual_sync_and_after_import(peers, monkeypatch):
    import json
    import threading
    from contextlib import closing
    from http.client import HTTPConnection
    from whatsapp_vault import cloud_sync
    from whatsapp_vault.server import VaultHTTPServer

    a, _, folder = peers
    connect_beta(a.db, str(folder))
    seed(a.db, 0, 150, 2)
    started, release = threading.Event(), threading.Event()
    original = cloud_sync._copy_verified_blob

    def delayed(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(cloud_sync, "_copy_verified_blob", delayed)
    with VaultHTTPServer(a) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        def request(route, body=None, token=a.token):
            with closing(HTTPConnection("127.0.0.1", srv.bound_port, timeout=10)) as client:
                client.request("GET" if body is None else "POST", "/api/sync/" + route, body,
                               {"X-Vault-Token": token, "Content-Type": "application/json"})
                response = client.getresponse()
                return response.status, json.loads(response.read())

        try:
            assert request("progress", token="invalid")[0] == 401
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(request, "now", "{}")
                try:
                    assert started.wait(5)
                    with a.db._lock:
                        code, progress = request("progress")
                    assert code == 200 and progress["state"] == "running"
                    assert progress["done"] == 0 and progress["total"] == 2
                    assert str(folder) not in str(progress)
                finally:
                    release.set()
                assert future.result()[0] == 200
            done = request("progress")[1]
            assert done["state"] == "complete" and done["report"]["messages_pushed"] == 150
            assert done["run"] == progress["run"]
            seed(a.db, 150, 152, 0)
            a._refresh_after_import()
            second = request("progress")[1]
            assert second["run"] != done["run"] and second["report"]["messages_pushed"] == 2
            status = request("status")[1]["cloud_sync"]
            assert status["local_messages"] == 152 and status["local_originals"] == 2
            assert status["local_folder"] == str(a.db.db_path.parent)
            assert status["last_success_ts"] == second["report"]["synced_at"]
            assert a.auto_sync()["report"]["messages_pushed"] == 0
            status = request("status")[1]["cloud_sync"]
            assert status["last_report"]["messages_pushed"] == 0
            assert status["last_transfer"]["messages_pushed"] == 2
            assert request("config", '{"sync_folder":"","storage_v2":true}')[0] == 200
            assert request("status")[1]["cloud_sync"]["last_transfer"] is None
            assert request("progress")[1]["state"] == "idle"
            other = folder.with_name("new-location")
            other.mkdir()
            params = dict(storage_v2=True, expected_filter=a.db.get_sync_filter(), sync_folder=str(other))
            code, destination = request("config", json.dumps(dict(params, inspect=True)))
            assert code == 200 and destination["identity"] == ""
            assert not list(other.iterdir())
            assert request("config", json.dumps(dict(params, destination=destination)))[0] == 200
            assert request("auto", "{}")[1]["state"] == "checked"
            assert next((other / "Chats").glob("*/INDEX.md")).is_file()
            assert request("status")[1]["cloud_sync"]["readable"]
        finally:
            srv.shutdown()
            thread.join(5)


def test_text_only_folder_reports_archive_writes_separately_from_media(peers):
    app, _, folder = peers
    connect_beta(app.db, str(folder))
    seed(app.db, 0, 40, 0)
    report = app.auto_sync()["report"]
    assert report["messages_pushed"] == 40
    assert report["media_pushed"] == 0
    assert report["ai_archive_files_written"] > 0
    assert app.sync_snapshot()["report"] == report
    assert app.auto_sync()["report"]["ai_archive_files_written"] == 0
    saved = get_cloud_sync_status(app.db)["last_transfer"]
    assert saved["messages_pushed"] == 40 and saved["media_pushed"] == 0
    assert saved["ai_archive_files_written"] == report["ai_archive_files_written"]


def test_existing_pair_automatically_creates_readable_chats_once(peers):
    from whatsapp_vault.cloud_sync import push_to_shared_folder

    app, _, folder = peers
    connect_beta(app.db, str(folder))
    seed(app.db, 0, 3, 1)
    cid = app.db.get_sync_filter()["effective_chat_ids"][0]
    app.db.insert_message(chat_jid="hidden", body="private example", timestamp=123)
    app.db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
    assert push_to_shared_folder(app.db, folder)["messages_pushed"] == 3
    existing = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}
    assert not (folder / "Chats").exists()
    assert not app.db.get_setting("readable_id")
    with pytest.raises(ValueError):
        app.resolve_allowed_folder("readable_chats")

    offline = folder.rename(folder.with_name("offline"))
    with pytest.raises(ValueError):
        app.auto_sync()
    assert not app.db.get_setting("readable_id") and not folder.exists()
    offline.rename(folder)
    result = app.auto_sync()
    assert result["state"] == "checked" and result["report"]["messages_pushed"] == 0
    pages = app.resolve_allowed_folder("readable_chats")
    assert pages.parent == folder / "Chats"
    assert app.open_allowed_folder("readable_chats")["path"] == str(pages)
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == value for p, value in existing.items())
    assert result["report"]["ai_archive_files_written"] > 0
    assert get_cloud_sync_status(app.db)["last_transfer"]["ai_archive_files_written"] == result["report"]["ai_archive_files_written"]
    assert not (pages / "media").exists()
    assert any(b"Test message 2" in p.read_bytes() for p in pages.rglob("*.md"))
    assert all(b"private example" not in p.read_bytes() for p in pages.rglob("*") if p.is_file())
    assert app.auto_sync()["report"]["ai_archive_files_written"] == 0
    assert app.resolve_allowed_folder("readable_chats") == pages
    seed(app.db, 3, 4, 0)
    app._refresh_after_import()
    assert any(b"Test message 3" in p.read_bytes() for p in pages.rglob("*.md"))
    (pages / "chats_index.csv").unlink()
    with pytest.raises(ValueError):
        app.resolve_allowed_folder("readable_chats")
    app.auto_sync()
    assert (pages / "chats_index.csv").is_file()
    app.db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    with pytest.raises(ValueError):
        app.resolve_allowed_folder("readable_chats")
    app.auto_sync()
    assert all(b"Test message" not in p.read_bytes() for p in pages.rglob("*") if p.is_file())


def test_readable_archive_keeps_available_text_when_media_is_delayed(peers):
    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    seed(a.db, 0, 2, 1)
    a.auto_sync()
    media = (folder / "media").rename(folder / "late")
    assert b.auto_sync()["state"] == "pending"
    pages = b.resolve_allowed_folder("readable_chats")
    assert any(b"Test message 1" in p.read_bytes() for p in pages.rglob("*.md"))
    assert pages != a.resolve_allowed_folder("readable_chats")
    shutil.copytree(media, folder / "media", dirs_exist_ok=True)
    assert b.auto_sync()["state"] == "checked"
    assert any(b"Test message 0" in p.read_bytes() for p in pages.rglob("*.md"))
    connect_beta(b.db, "")
    with pytest.raises(ValueError):
        b.resolve_allowed_folder("readable_chats")
    assert pages.exists()


def test_saved_apple_progress_and_usb_progress_are_independent(peers):
    from whatsapp_vault.usb_sync import USBJobState

    app, _, folder = peers
    app.usb_manager._state = USBJobState(status="running", phase="comparing", started_at=100, percent=0)

    def read(db, path, **kwargs):
        kwargs["progress_callback"](20, 100, 2)
        saved = app.sync_snapshot()["saved_import"]
        assert saved["done"] == 20 and saved["total"] == 100
        assert "2 media" in saved["stage"] and str(folder) not in str(saved)
        assert app.usb_manager.get_state()["phase"] == "comparing"
        raise ValueError("synthetic interrupted read")

    with patch("whatsapp_vault.server.import_itunes_backup_folder", read), pytest.raises(ValueError):
        app.import_apple_folder(folder)
    assert "saved_import" not in app.sync_snapshot()
    app.usb_manager._state = USBJobState(status="importing", phase="archiving", started_at=100)
    app._archive_files(1500, 6727)
    with patch("whatsapp_vault.usb_sync.time.time", return_value=360):
        status = app.usb_manager.get_state()
    assert status["elapsed"] == 260 and status["percent"] == 22.3
    assert "1,500 of 6,727" in status["message"]


def test_resume_large_sync_after_committed_media_batch(peers, monkeypatch):
    from whatsapp_vault import cloud_sync

    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    monkeypatch.setattr(cloud_sync, "_MEDIA_BATCH", 32)
    seed(a.db, 0, 4000, 40)
    copy = cloud_sync._copy_verified_blob
    seen = set()
    first = set()

    def fail_after_checkpoint(src, dst, sha, **kwargs):
        if len(a.db.get_applied_bundle_ids()) == 2:
            raise OSError("synthetic interruption")
        first.add(sha)
        return copy(src, dst, sha, **kwargs)

    def events(stage, done, total):
        if stage == "Checking and copying outgoing originals" and done == 0:
            assert total == 40
            # Another PC can read text even before the first original is checked.
            assert b.auto_sync()["report"]["messages_pulled"] == 3960

    with patch.object(cloud_sync, "_copy_verified_blob", fail_after_checkpoint):
        with pytest.raises(OSError, match="synthetic interruption"):
            cloud_sync.sync_with_shared_folder(a.db, folder, progress=events)
    assert len(first) == 32
    assert a.db.count_unpushed_messages() == 8
    assert b.auto_sync()["report"]["messages_pulled"] == 32

    def observe(src, dst, sha, **kwargs):
        seen.add(sha)
        return copy(src, dst, sha, **kwargs)

    with patch.object(cloud_sync, "_copy_verified_blob", observe):
        result = a.auto_sync()["report"]
    assert result["messages_pushed"] == 8 and not result["messages_deferred"]
    assert len(seen) == 8 and first.isdisjoint(seen)
    assert b.auto_sync()["report"]["messages_pulled"] == 8
    assert not b.auto_sync()["report"]["messages_pulled"]
    check(b.db, 4000, 40)


def test_shared_pages_reuse_private_stamps_and_verify_on_demand(peers, monkeypatch):
    from whatsapp_vault import ai_archive
    from whatsapp_vault.cloud_sync import readable_archive_path

    app, _, folder = peers
    connect_beta(app.db, str(folder))
    seed(app.db, 0, 3, 0)
    app.auto_sync()
    pages = readable_archive_path(app.db, folder)
    old = next((pages / "by-chat").rglob("*.csv"))
    expected = old.read_bytes()
    hashed = []
    digest = ai_archive._file_digest

    def track(path):
        hashed.append(path)
        return digest(path)

    monkeypatch.setattr(ai_archive, "_file_digest", track)
    def append(n):
        app.db.insert_message(chat_jid="sample@test", external_id=f"new-{n}",
                              timestamp=1600000000 + n, body=f"sample {n}")
        app.db.refresh_all_chat_stats()
        assert app.auto_sync()["state"] == "checked"

    append(1)
    assert old not in hashed
    old.write_bytes(b"damaged")
    append(2)
    assert old.read_bytes() == expected and old in hashed
    old.unlink()
    append(3)
    assert old.read_bytes() == expected
    # Even with no new messages the explicit folder check must verify bytes.
    hashed.clear()
    app.sync_folder(folder, refresh_ai_archive=False, verify_pages=True)
    assert old in hashed
    from datetime import date
    hashed.clear()
    ai_archive.build_ai_archive(app.db, pages, automatic=True, recent_day=date(2035, 2, 3))
    assert old in hashed


def test_large_sync_defers_linked_enrichment_and_respects_scope(peers):
    a, b, folder = peers
    for app in (a, b):
        connect_beta(app.db, str(folder))
    seed(a.db, 0, 3200, 32)
    cid = a.db.get_sync_filter()["effective_chat_ids"][0]
    private = a.db.media_store.store_bytes(b"excluded", original_name="excluded.txt")
    a.db.register_media(private)
    a.db.insert_message(chat_jid="excluded@test", timestamp=1, body="local",
                        message_type="document", media_sha256=private.sha256)
    a.db.upsert_media_enrichment(private.sha256, kind="document", summary="excluded")
    a.db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])
    original = a.db.get_unpushed_payload(allowed_chat_ids=[cid])["media"][0]
    sha = original["sha256"]
    src = a.db.media_store.root / original["rel_path"]
    data = src.read_bytes()
    src.unlink()
    a.db.upsert_media_enrichment(sha, kind="document", summary="delayed")
    result = a.auto_sync()["report"]
    assert result["messages_deferred"] == 1 and result["messages_pushed"] == 3199
    assert not result["enrichments_pushed"]
    assert b.auto_sync()["report"]["messages_pulled"] == 3199
    assert not b.db.get_media_enrichment(sha)
    src.write_bytes(data)
    retry = a.auto_sync()["report"]
    assert retry["messages_pushed"] == retry["enrichments_pushed"] == 1
    assert b.auto_sync()["report"]["messages_pulled"] == 1
    assert b.db.get_media_enrichment(sha)["summary"] == "delayed"
    assert not b.db.get_chat_by_jid("excluded@test")
    assert not (folder / "media" / private.rel_path).exists()
    assert not b.db.get_media_enrichment(private.sha256)
    check(b.db, 3200, 32)
