"""Ordinary OneDrive folders work. A legacy direct upload must never fall back to a mirror."""
from contextlib import closing
from http.client import HTTPConnection
import json
import threading
from unittest.mock import patch

import pytest

from checks.beta_matrix import seed
from whatsapp_vault import cloud_sync
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer


@pytest.fixture
def paired(tmp_path, monkeypatch):
    root = tmp_path / "OneDrive"
    folder = root / "test folder"
    folder.mkdir(parents=True)
    monkeypatch.setenv("OneDrive", str(root))
    monkeypatch.setattr("whatsapp_vault.usb_automation.WindowsPassword.read", lambda _: None)
    with closing(VaultApp(VaultConfig(tmp_path / "local"))) as app:
        cloud_sync.connect_beta(app.db, str(folder))
        seed(app.db, 0, 30, 1)
        yield app, folder


def test_legacy_direct_profile_keeps_settings_and_never_mirrors(paired):
    app, folder = paired
    db = app.db
    direct = db.get_setting("sync_v2_id")
    db.set_settings({"direct_id": direct, "direct_review": "1"})
    before = list(folder.rglob("*"))
    assert app.auto_sync() == {"state": "legacy"}
    with pytest.raises(RuntimeError, match="2.0.10"):
        cloud_sync.sync_with_shared_folder(db, folder)
    with pytest.raises(RuntimeError, match="2.0.10"):
        cloud_sync.push_to_shared_folder(db, folder)
    with pytest.raises(RuntimeError, match="2.0.10"):
        cloud_sync.connect_beta(db, "")
    assert "2.0.10" in app._refresh_after_import()["cloud_sync_error"]
    assert list(folder.rglob("*")) == before
    assert db.get_setting("direct_id") == direct
    assert db.get_setting("sync_folder") == str(folder)
    assert db.get_stats()["messages_count"] == 30


def test_low_space_resume_requires_current_location_and_filter(paired, monkeypatch):
    app, folder = paired
    db = app.db
    monkeypatch.setattr(cloud_sync, "_WINDOWS", True)
    with patch.object(cloud_sync.shutil, "disk_usage") as usage:
        usage.return_value.free = 1
        with pytest.raises(RuntimeError, match="paused"):
            cloud_sync.push_to_shared_folder(db, folder)
    assert app.auto_sync()["state"] == "paused"
    with VaultHTTPServer(app) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def resume(**changes):
            data = dict(folder=str(folder), expected_filter=db.get_sync_filter())
            data.update(changes)
            with closing(HTTPConnection("127.0.0.1", server.bound_port, timeout=10)) as client:
                client.request("POST", "/api/sync/resume", json.dumps(data),
                               headers={"X-Vault-Token": app.token, "Content-Type": "application/json"})
                return client.getresponse().status
        try:
            assert resume(folder="other") >= 400
            assert resume(expected_filter={}) >= 400
            assert db.get_setting("upload_paused") == "1"
            assert resume() == 200
            db.set_settings({"upload_paused": "1", "direct_id": db.get_setting("sync_v2_id")})
            assert resume() >= 400
            assert db.get_setting("upload_paused") == "1"
        finally:
            server.shutdown()


def test_normal_onedrive_folder_sync_stays_incremental(paired):
    app, folder = paired
    report = app.auto_sync()["report"]
    assert report["messages_pushed"] == 30 and report["media_pushed"] == 1
    assert (folder / "Chats").is_dir()
    repeat = app.auto_sync()["report"]
    assert repeat["messages_pushed"] == repeat["media_pushed"] == 0
