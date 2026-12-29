"""Only temporary profiles and simulated volume identities. No user drives."""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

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
    monkeypatch.setattr(ext, "_remount", lambda p, m: m / p.name)
    monkeypatch.setattr(WindowsPassword, "read", lambda _: None)
    with closing(VaultApp(VaultConfig(home))) as app:
        device.app = app
        device.copy = dict(action="copy", confirm=True, folder=str(drive))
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
        yield device


def test_move_then_clean_and_restart_offline(disk, tmp_path):
    app = disk.app
    shared = tmp_path / "shared"
    shared.mkdir()
    connect_beta(app.db, str(shared))
    app.db.set_setting("upload_paused", "1")
    assert app.backup_storage()["external"] is False
    app.change_storage(disk.copy)
    status = app.backup_storage()
    assert status["external"] and not status["offline"] and status["free_bytes"] and status["local_free"]
    assert app.db.get_setting("upload_paused") == "1"
    assert app.db.get_setting("sync_folder") == str(shared)
    assert app.auto_sync()["state"] == "paused"
    assert app.usb_manager.staging_root == Path(status["staging"])
    assert (app.usb_manager.staging_root / "test" / "empty").is_dir()
    assert app.media_store.verify_file(disk.original.rel_path, disk.original.sha256)
    assert "External media" in storage_space.review(app)["summary"]
    assert disk.file.exists() and disk.backup.exists()
    extra = disk.backup.parent / "new"
    extra.write_bytes(b"keep")
    with pytest.raises(ValueError):
        app.change_storage(dict(action="cleanup", confirm=True))
    app.change_storage(dict(action="cleanup", confirm=status["cleanup"]))
    assert not disk.file.exists() and not disk.backup.exists() and extra.read_bytes() == b"keep"
    assert not app.backup_storage()["cleanup"]
    with pytest.raises(ValueError):
        app.change_storage(dict(action="cleanup", confirm=status["cleanup"]))
    assert app.media_store.verify_file(disk.original.rel_path, disk.original.sha256)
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


@pytest.mark.parametrize("problem", ["receipt", "wrong-marker", "source", "target", "missing"])
def test_cleanup_never_starts_if_verification_fails(disk, problem):
    app = disk.app
    app.change_storage(disk.copy)
    body = dict(action="cleanup", confirm=app.backup_storage()["cleanup"])
    root = app.db.external.root()
    target = root / "usb_staging" / "test" / disk.backup.name
    if problem == "missing":
        target.unlink()
    else:
        {"receipt": root / ext.RECEIPT, "wrong-marker": root / ext.MARKER, "source": disk.backup,
         "target": target}[problem].write_bytes(b"tamper")
    with pytest.raises((RuntimeError, ValueError, OSError)):
        app.change_storage(body)
    assert disk.backup.exists() and disk.file.exists()
    assert app.backup_storage()["offline"] == (problem == "wrong-marker")


def test_preflight_and_no_switch_on_corruption(disk, monkeypatch):
    app = disk.app
    other = disk.path.parent / "other"
    other.mkdir()
    with pytest.raises(ValueError, match="different disk"):
        app.change_storage(dict(disk.copy, folder=str(other)))
    with patch.object(ext.shutil, "disk_usage", return_value=SimpleNamespace(free=1)):
        with pytest.raises(ValueError, match="GiB"):
            app.change_storage(disk.copy)
    with app.usb_manager.previous_import_session(), pytest.raises(RuntimeError):
        app.change_storage(disk.copy)
    assert not list(disk.path.iterdir())
    monkeypatch.setattr("whatsapp_vault.vault_merge._digest", lambda _: "bad")
    with pytest.raises(ValueError, match="verification"):
        app.change_storage(disk.copy)
    assert not app.db.get_setting(ext.SETTING) and not app.db.external.progress
    assert disk.file.exists() and disk.backup.exists() and app.media_store.root == app.config.media_dir


@pytest.mark.skipif(os.name != "nt", reason="Windows volume identity")
def test_windows_volume(tmp_path):
    mount = Path(tmp_path.anchor)
    assert mount in ext._mounts()
    assert ext._volume(tmp_path) == ext._volume(mount)
    assert ext._remount(tmp_path, mount) == tmp_path


def test_pending_import_follows_reconnected_drive(disk, tmp_path):
    app = disk.app
    state = app.usb_manager._state
    state.ready_path = str(disk.backup.parent)
    state.phase = "awaiting_password"
    app.change_storage(disk.copy)
    assert Path(state.ready_path).is_relative_to(disk.path)
    disk.path = disk.path.rename(tmp_path / "other-letter")
    assert not app.backup_storage()["offline"]
    assert Path(state.ready_path).is_relative_to(disk.path)
    assert (Path(state.ready_path) / disk.backup.name).read_bytes() == b"synthetic"


def test_private_paths_and_recovery(disk, monkeypatch):
    app = disk.app
    monkeypatch.setenv("OneDrive", str(disk.path))
    with pytest.raises(ValueError):
        app.change_storage(disk.copy)
    monkeypatch.delenv("OneDrive")
    app.change_storage(disk.copy)
    root = app.db.external.root()
    with pytest.raises(ValueError):
        validate_sync_folder(app.db, root / "usb_staging")
    with pytest.raises(ValueError):
        validate_folder(app.db, str(root / "other"))
    from whatsapp_vault.vault_merge import _snapshot
    from whatsapp_vault.db import VaultDB
    recovery = disk.path.parent / "private"
    recovery.mkdir()
    app.change_storage(dict(action="cleanup", confirm=app.backup_storage()["cleanup"]))
    job = _snapshot(app.db, None, recovery, lambda _: None)
    assert (job / "Local" / "usb_staging" / "test" / disk.backup.name).read_bytes() == b"synthetic"
    with closing(VaultDB(job / "Local" / "vault.db")) as recovered:
        assert not recovered.external.binding
        assert recovered.media_store.verify_file(disk.original.rel_path, disk.original.sha256)


def test_desktop_only_and_confirmed(disk):
    app = disk.app
    with VaultHTTPServer(app) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        def post(data):
            with closing(HTTPConnection("127.0.0.1", server.bound_port, timeout=10)) as client:
                client.request("POST", "/api/storage/external", json.dumps(data),
                               headers={"X-Vault-Token": app.token, "Content-Type": "application/json"})
                response = client.getresponse()
                return response.status
        try:
            assert post(disk.copy) == 404
            app.desktop_attached = True
            assert post(dict(disk.copy, confirm=False)) >= 400
            assert post(disk.copy) == 200
            assert post(disk.copy) >= 400
        finally:
            server.shutdown()
