from contextlib import closing
from unittest.mock import patch

import pytest

from checks.beta_matrix import seed
from whatsapp_vault import cloud_sync, storage_space
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp


def test_review_and_recheck(tmp_path, monkeypatch):
    monkeypatch.setenv("OneDrive", str(tmp_path / "drive"))
    folder = tmp_path / "drive" / "paired"
    folder.mkdir(parents=True)
    with patch("whatsapp_vault.usb_automation.WindowsPassword.read", return_value=None), closing(
        VaultApp(VaultConfig(tmp_path / "local"))
    ) as app:
        stage = app.config.usb_staging_dir / "baseline"
        stage.parent.mkdir(exist_ok=True)
        stage.write_bytes(b"keep")
        assert "eligible" not in storage_space.review(app)
        cloud_sync.connect_beta(app.db, str(folder))
        seed(app.db, 0, 30, 4)
        app._refresh_after_import()
        report = storage_space.review(app)
        assert report.get("eligible") == str(folder), report
        assert "USB backups" in report["summary"]
        with pytest.raises(ValueError):
            storage_space.check_cleanup(app, tmp_path)
        app.folder_progress["state"] = "pending"
        assert "eligible" not in storage_space.review(app)
        app.folder_progress["state"] = "complete"
        monkeypatch.delenv("OneDrive")
        assert "eligible" not in storage_space.review(app)
        assert stage.read_bytes() == b"keep"


def test_sparse_and_partial(tmp_path):
    (tmp_path / "original").write_bytes(b"synthetic")
    with patch.object(storage_space, "allocated", return_value=0):
        assert storage_space.measure(tmp_path, {"*": "files"}) == ({"files": [0, 9]}, 0)
    with patch.object(storage_space, "allocated", side_effect=PermissionError):
        assert storage_space.measure(tmp_path, {"*": "files"})[1] == 1


def test_reserve_and_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_sync, "_WINDOWS", True)
    src = tmp_path / "source"
    src.write_bytes(b"synthetic")
    with patch.object(cloud_sync.shutil, "disk_usage") as usage:
        usage.return_value.free = 5 * 2**30 + 10
        with cloud_sync._headroom(src, tmp_path, True):
            with pytest.raises(RuntimeError, match="paused"):
                with cloud_sync._headroom(src, tmp_path, True):
                    pytest.fail()
        with cloud_sync._headroom(src, tmp_path, True):
            pass
