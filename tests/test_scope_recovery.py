"""Changing the work-chat selection must survive outages and stale browser tabs."""

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection

import pytest

from whatsapp_vault.ai_archive import build_ai_archive
from whatsapp_vault.cloud_sync import get_cloud_sync_status, sync_with_shared_folder
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.server import VaultApp, VaultHTTPServer


@contextmanager
def desktop(tmp_path):
    with closing(VaultApp(VaultConfig(data_dir=tmp_path / "pc"))) as app, VaultHTTPServer(app) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def post(path, body, *, expected=200):
            with closing(HTTPConnection("127.0.0.1", server.bound_port, timeout=5)) as conn:
                conn.request("POST", "/api/" + path, json.dumps(body), {
                    "X-Vault-Token": app.token, "Content-Type": "application/json",
                })
                response = conn.getresponse()
                payload = json.loads(response.read())
                assert response.status == expected, payload
                return payload

        try:
            yield app, post
        finally:
            server.shutdown()
            worker.join(timeout=5)


def seed(app, share):
    db = app.db
    db.set_setting("sync_folder", str(share))
    db.insert_message(chat_jid="1@g.us", chat_title="Family", timestamp=100, body="private plan")
    db.insert_message(chat_jid="2@g.us", chat_title="Office", timestamp=200, body="work plan")
    build_ai_archive(db, app.ai_archive_dir)
    sync_with_shared_folder(db, share)
    return db.get_chat_by_jid("2@g.us")["id"]


def mirror_text(root):
    return "\n".join(f.read_text(encoding="utf-8") for f in (root / "ai-archive").rglob("*") if f.is_file())


@pytest.mark.parametrize("paused", [False, True])
def test_offline_filter_save_retries_on_reconnect_even_when_paused(tmp_path, paused):
    share = tmp_path / "shared"
    offline = tmp_path / "offline"
    with desktop(tmp_path) as (app, post):
        work_id = seed(app, share)
        app.db.set_setting("ai_archive_enabled", "0" if paused else "1")
        share.rename(offline)
        result = post("sync/filter", {"mode": "selected", "allowed_chat_ids": [work_id]})
        assert result["sync_filter"]["effective_chat_ids"] == [work_id]
        assert result["cloud_sync"]["ai_cleanup_pending"] and result["sync_ai_warning"]
        post("sync/now", {}, expected=409)
        assert not share.exists()
        assert "private plan" in mirror_text(offline)

    # Restart with the drive still disconnected. A different share cannot clear its retry.
    with desktop(tmp_path) as (app, post):
        post("sync/config", {"sync_folder": str(tmp_path / "other")})
        assert not post("sync/now", {})["cloud_sync"]["ai_cleanup_pending"]
        offline.rename(share)
        assert post("sync/config", {"sync_folder": str(share)})["cloud_sync"]["ai_cleanup_pending"]
        result = post("sync/now", {})
        assert not result["cloud_sync"]["ai_cleanup_pending"]
        assert "private plan" not in mirror_text(share)
        assert ("work plan" in mirror_text(share)) == (not paused)
        # 2.0 scopes the live local AI view, even while automatic updates are paused.
        assert "private plan" not in mirror_text(app.config.data_dir)
        assert app.db._conn.execute("select count(*) from messages where body='private plan'").fetchone()[0]==1
        assert post("sync/now", {})["report"]["ai_archive_files_written"] == 0


def test_write_failure_reports_saved_scope_and_retries_cleanup(tmp_path, monkeypatch):
    share = tmp_path / "shared"
    with desktop(tmp_path) as (app, post):
        work_id = seed(app, share)
        app.db.set_sync_filter(mode="selected", allowed_chat_ids=[1, work_id])
        original = type(share).unlink

        def fail_prune(path, *args, **kwargs):
            if "family__" in path.parent.name:
                raise PermissionError("locked private filename")
            return original(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(type(share), "unlink", fail_prune)
            result = post("sync/filter", {"chat_id": 1, "sync_enabled": False})
            assert result["sync_filter"]["effective_chat_ids"] == [work_id]
            assert result["cloud_sync"]["ai_cleanup_pending"] and result["sync_ai_warning"]
            assert "private filename" not in result["sync_ai_warning"]
            assert "private plan" in mirror_text(share)
            retry = post("sync/now", {})
            assert retry["report"]["ai_cleanup_pending"]
            assert retry["ai_archive_warning"] and "private filename" not in retry["ai_archive_warning"]
            assert app.db.list_sync_runs()[0]["status"] == "partial"

        assert not post("sync/now", {})["cloud_sync"]["ai_cleanup_pending"]
        assert "private plan" not in mirror_text(share)
        assert "work plan" in mirror_text(share)


def test_stale_tab_cannot_replace_newer_selection_or_start_sharing(tmp_path):
    with desktop(tmp_path) as (app, post):
        work_id = seed(app, tmp_path / "shared")
        before = app.db.get_sync_filter()
        saved = post("sync/filter", {
            "mode": "selected", "allowed_chat_ids": [work_id], "expected_filter": before,
        })
        assert not saved["sync_ai_warning"]
        for path in ("sync/filter", "sync/config", "sync/now", "ai-archive/rebuild", "enrich/start"):
            result = post(path, {"mode": "all", "expected_filter": before}, expected=409)
            assert "Privacy settings changed" in result["error"]
        assert app.db.get_effective_sync_chat_ids() == {work_id}
        assert "private plan" not in mirror_text(tmp_path / "shared")


def test_media_start_checks_scope_and_provider_together_before_applying_either(tmp_path):
    with desktop(tmp_path) as (app, post):
        manager = app.enrich_manager
        initial = manager.get_config()
        assert initial["local_only"] is True
        scope = app.db.get_sync_filter()
        updates = {"local_only": False, "api_key": "synthetic", "expected_revision": initial["revision"]}
        start = {"config": updates, "expected_filter": scope}
        app.db.set_sync_filter(mode="selected", allowed_chat_ids=[])
        post("enrich/start", start, expected=409)
        assert manager.get_config() == initial
        saved = post("enrich/config", {"local_only": True, "images_enabled": False})["config"]
        start["expected_filter"] = app.db.get_sync_filter()
        post("enrich/start", start, expected=409)
        post("enrich/config", updates, expected=409)
        assert manager.get_config() == saved
        assert manager.get_status()["status"] == "idle"
        for invalid in ({"force": "false"}, {"config": {}}, {"config": None}, {"kinds": ["invalid"]}):
            post("enrich/start", invalid, expected=400)
        assert manager.get_config() == saved
        # No media are attached. Exercise the success path without making an API call.
        start["config"] = {"expected_revision": saved["revision"], "voice_enabled": False}
        status = post("enrich/start", start)
        assert status["config"]["local_only"] and not status["config"]["voice_enabled"]
        assert not status["config"]["api_key_set"]


def test_pending_cleanup_is_atomic_with_filter_changes(tmp_path):
    with closing(VaultDB(tmp_path / "pc" / "vault.db")) as db:
        db.set_setting("sync_folder", str(tmp_path / "shared"))
        cid = db.upsert_chat("1@g.us", "Family")
        before = db.get_sync_filter()
        db._conn.execute("""
            CREATE TRIGGER fail_cleanup BEFORE INSERT ON settings
            WHEN NEW.key LIKE 'ai_cleanup_pending_%'
            BEGIN SELECT RAISE(ABORT, 'disk full'); END
        """)
        for save in (lambda: db.set_sync_filter(mode="selected"),
                     lambda: db.set_chat_sync_enabled(cid, False)):
            with pytest.raises(sqlite3.IntegrityError):
                save()
            assert db.get_sync_filter() == before
            assert not get_cloud_sync_status(db)["ai_cleanup_pending"]


def test_unknown_persisted_mode_cannot_broaden_sharing(tmp_path):
    with closing(VaultDB(tmp_path / "pc" / "vault.db")) as db:
        db.insert_message(chat_jid="1@g.us", timestamp=20, body="private plan")
        db.set_setting("sync_filter_mode", "selec")
        db.insert_message(chat_jid="2@g.us", timestamp=30, body="another private plan")
        assert db.get_effective_sync_chat_ids() == set()
        assert db.get_chat_by_jid("2@g.us")["sync_enabled"] == 0
        share = tmp_path / "shared"
        assert sync_with_shared_folder(db, share).messages_pushed == 0
        assert "private plan" not in mirror_text(share)


def test_unreadable_mirror_does_not_hide_saved_scope(tmp_path, monkeypatch):
    share = tmp_path / "shared"
    with desktop(tmp_path) as (app, post):
        work_id = seed(app, share)
        app.db.set_setting("ai_archive_enabled", "0")
        original = type(share).stat

        def deny_mirror(path, *args, **kwargs):
            if path.is_relative_to(share / "ai-archive"):
                raise PermissionError("offline mirror")
            return original(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(type(share), "stat", deny_mirror)
            saved = post("sync/filter", {"mode": "selected", "allowed_chat_ids": [work_id]})
            assert saved["sync_filter"]["effective_chat_ids"] == [work_id]
            assert saved["cloud_sync"]["ai_cleanup_pending"]
            assert not saved["ai_archive"]["index_exists"]
        assert not post("sync/now", {})["report"]["ai_cleanup_pending"]
        assert "private plan" not in mirror_text(share)


def test_newer_cleanup_is_not_acknowledged_by_older_refresh(tmp_path):
    with closing(VaultDB(tmp_path / "pc" / "vault.db")) as db:
        share = tmp_path / "shared"
        db.set_setting("sync_folder", str(share))
        db.set_sync_filter(mode="selected")
        old_token = db.pending_archive_cleanup(share)
        db.set_sync_filter(mode="selected", name_patterns=["office"])
        db.finish_archive_cleanup(share, old_token)
        assert db.pending_archive_cleanup(share)
        assert db.pending_archive_cleanup(share) != old_token


def test_lost_mode_does_not_reset_to_all_on_restart(tmp_path):
    db_path = tmp_path / "pc" / "vault.db"
    with closing(VaultDB(db_path)) as db:
        media = db.media_store.store_bytes(b"personal", "personal.txt")
        db.register_media(media)
        db.insert_message(chat_jid="1@g.us", timestamp=100, media_sha256=media.sha256)
        db.set_sync_filter(mode="selected", allowed_chat_ids=[])
        db._conn.execute("DELETE FROM settings WHERE key = 'sync_filter_mode'")
        db._conn.commit()
    with closing(VaultDB(db_path)) as db:
        assert db.get_effective_sync_chat_ids() == set()
        assert not db.is_media_in_sync_scope(media.sha256)
        assert db.get_sync_filter()["needs_review"]
        db.set_sync_filter(mode="selected", allowed_chat_ids=[1])
        assert not db.get_sync_filter().get("needs_review")
        assert db.is_media_in_sync_scope(media.sha256)
