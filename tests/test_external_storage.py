"""Only temporary profiles and simulated volume identities. No user drives."""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from whatsapp_vault import external_storage as ext, storage_space
from whatsapp_vault.cloud_sync import connect_beta, validate_sync_folder
from whatsapp_vault.compact_archive import validate_folder
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer
from whatsapp_vault.usb_automation import WindowsPassword


@pytest.fixture
def disk(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    drive = tmp_path / "ssd"
    drive.mkdir()
    device = SimpleNamespace(path=drive, identity="synthetic-volume")
    monkeypatch.setattr(ext, "_volume", lambda p: device.identity if p.is_relative_to(device.path) else "local")
    monkeypatch.setattr(ext, "_mounts", lambda: [device.path])
    monkeypatch.setattr(ext, "_remount", lambda p, m: m)
    monkeypatch.setattr(WindowsPassword, "read", lambda _: None)
    with closing(VaultApp(VaultConfig(home))) as app:
        device.app = app
        device.original = app.media_store.store_bytes(b"sample media", "sample.jpg")
        app.db.register_media(device.original)
        app.db.insert_message(chat_jid="sample@g.us", chat_title="Sample", body="Offline text",
                              timestamp=1700000000, media_sha256=device.original.sha256)
        app.db.refresh_all_chat_stats()
        device.file = home / "media" / device.original.rel_path
        device.backup = home / "usb_staging" / "test" / ".wv-transfer-sample"
        device.backup.parent.mkdir()
        device.backup.write_bytes(b"synthetic")
        (device.backup.parent / "empty").mkdir()
        # Model an already migrated 2.0.10 profile without invoking retired migration code.
        token = "a" * 32
        (drive / ext.MARKER).write_text(token)
        for tree in ("media", "usb_staging"):
            (home / tree).rename(drive / tree)
        app.db.set_setting(ext.SETTING, json.dumps(dict(id=token, volume=device.identity, path=str(drive),
                                                        receipt="previous-receipt", size=99)))
    with closing(VaultApp(VaultConfig(home))) as app:
        device.app = app
        yield device


def test_existing_external_profile_and_restart_offline(disk, tmp_path):
    app = disk.app
    shared = tmp_path / "shared"
    shared.mkdir()
    connect_beta(app.db, str(shared))
    app.db.set_setting("upload_paused", "1")
    status = app.backup_storage()
    assert status["external"] and not status["offline"] and status["free_bytes"] and status["local_free"]
    assert app.db.get_setting("upload_paused") == "1"
    assert app.db.get_setting("sync_folder") == str(shared)
    assert app.auto_sync()["state"] == "paused"
    assert app.usb_manager.staging_root == Path(status["staging"])
    assert (app.usb_manager.staging_root / "test" / "empty").is_dir()
    assert app.media_store.verify_file(disk.original.rel_path, disk.original.sha256)
    assert "External media" in storage_space.review(app)["summary"]
    assert not disk.file.exists() and not disk.backup.exists()
    assert "cleanup" not in status
    assert (app.usb_manager.staging_root / "test" / disk.backup.name).read_bytes() == b"synthetic"
    disk.identity = "wrong"
    with closing(VaultApp(app.config)) as restarted:
        assert restarted.backup_storage()["offline"]
        assert restarted.usb_auto.store.target == app.usb_auto.store.target
        assert restarted.auto_sync()["state"] == "offline"
        assert restarted.db.search_messages("Offline")[0]["body"] == "Offline text"
        assert restarted.media_store.resolve_rel_path(disk.original.rel_path) is None
        with pytest.raises(ext.Offline):
            restarted.media_store.store_bytes(b"do not store locally")
        with pytest.raises(ext.Offline):
            restarted.usb_manager.list_staged_backups()
        assert not list(app.config.media_dir.rglob("*.*"))
        assert "offline" in storage_space.review(restarted)["summary"]
        old = disk.path
        disk.path = old.rename(tmp_path / "new-letter")
        disk.identity = "synthetic-volume"
        assert not restarted.backup_storage()["offline"]
        assert restarted.media_store.root.is_relative_to(disk.path)
        assert restarted.media_store.verify_file(disk.original.rel_path, disk.original.sha256)
        assert restarted.usb_manager.staging_root.is_relative_to(disk.path)
        assert restarted.auto_sync()["state"] == "paused"


def test_missing_marker_never_recreates_internal_backup(disk):
    app = disk.app
    (disk.path / ext.MARKER).write_text("b" * 32)
    assert app.backup_storage()["offline"]
    with pytest.raises(ext.Offline):
        app.media_store.store_bytes(b"no local fallback")
    assert not list(app.config.media_dir.iterdir())
    assert not list(app.config.usb_staging_dir.iterdir())


@pytest.mark.skipif(os.name != "nt", reason="Windows volume identity")
def test_windows_volume(tmp_path):
    mount = Path(tmp_path.anchor)
    assert mount in ext._mounts()
    assert ext._volume(tmp_path) == ext._volume(mount)
    assert ext._remount(tmp_path, mount) == tmp_path


def test_pending_import_follows_reconnected_drive(disk, tmp_path):
    app = disk.app
    state = app.usb_manager._state
    state.ready_path = str(app.usb_manager.staging_root / "test")
    state.phase = "awaiting_password"
    assert Path(state.ready_path).is_relative_to(disk.path)
    disk.path = disk.path.rename(tmp_path / "other-letter")
    assert not app.backup_storage()["offline"]
    assert Path(state.ready_path).is_relative_to(disk.path)
    assert (Path(state.ready_path) / disk.backup.name).read_bytes() == b"synthetic"


def test_private_paths_and_recovery(disk, monkeypatch):
    app = disk.app
    root = app.db.external.root()
    with pytest.raises(ValueError):
        validate_sync_folder(app.db, root / "usb_staging")
    with pytest.raises(ValueError):
        validate_folder(app.db, str(root / "other"))
    from checks.vault_merge import _snapshot
    from whatsapp_vault.db import VaultDB
    recovery = disk.path.parent / "private"
    recovery.mkdir()
    job = _snapshot(app.db, None, recovery, lambda _: None)
    assert (job / "Local" / "usb_staging" / "test" / disk.backup.name).read_bytes() == b"synthetic"
    with closing(VaultDB(job / "Local" / "vault.db")) as recovered:
        assert not recovered.external.binding
        assert recovered.media_store.verify_file(disk.original.rel_path, disk.original.sha256)


def test_retired_actions_are_unavailable_even_to_desktop(disk):
    app = disk.app
    app.desktop_attached = True
    original = app.db.get_setting(ext.SETTING)
    with VaultHTTPServer(app) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for route in ("storage/upload", "storage/external", "merge", "storage/space"):
                with closing(HTTPConnection("127.0.0.1", server.bound_port, timeout=10)) as client:
                    client.request("POST", "/api/"+route, json.dumps({"action": "cleanup", "verified": "test"}),
                                   headers={"X-Vault-Token": app.token, "Content-Type": "application/json"})
                    assert client.getresponse().status == (400 if route == "storage/space" else 404)
        finally:
            server.shutdown()
    assert app.db.get_setting(ext.SETTING) == original
    assert app.media_store.verify_file(disk.original.rel_path, disk.original.sha256)
