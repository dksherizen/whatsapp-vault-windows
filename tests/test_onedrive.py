from contextlib import closing
from unittest.mock import patch

import pytest

from checks.beta_matrix import seed
from whatsapp_vault import cloud_sync, onedrive
from whatsapp_vault.db import VaultDB


@pytest.fixture
def paired(tmp_path, monkeypatch):
    root = tmp_path / "OneDrive"
    folder = root / "test folder"
    folder.mkdir(parents=True)
    monkeypatch.setenv("OneDrive", str(root))
    with closing(VaultDB(tmp_path / "local" / "vault.db")) as db:
        cloud_sync.connect_beta(db, str(folder))
        seed(db, 0, 301, 4)
        db.set_settings({"direct_id": db.get_setting("sync_v2_id"), "direct_review": "1"})
        yield db, folder


def test_retry_and_verify(paired, monkeypatch):
    db, folder = paired
    calls = []

    def fake(self, command, *args, data=b"", **kw):
        if command == "cat":
            return db.get_setting("sync_v2_id").encode()
        calls.append((command, args, data))
        return data if command == "check" else b""

    monkeypatch.setattr(onedrive.Client, "__init__", lambda self, db: setattr(self, "db", db))
    monkeypatch.setattr(onedrive.Client, "call", fake)
    with patch.object(onedrive.Client, "call", return_value=b"other"):
        with pytest.raises(ValueError, match="differs"):
            cloud_sync.push_to_shared_folder(db, folder)
    assert db.count_unpushed_messages() == 301
    with patch.object(onedrive.Client, "call", side_effect=[db.get_setting("sync_v2_id").encode(), b"", b""]):
        with pytest.raises(RuntimeError, match="incomplete"):
            cloud_sync.push_to_shared_folder(db, folder)
    assert db.count_unpushed_messages() == 301
    assert not list((folder / "bundles").iterdir())
    assert cloud_sync.push_to_shared_folder(db, folder)["messages_pushed"] == 301
    assert all("--immutable" in args for cmd, args, data in calls if cmd == "copy")
    assert not list((folder / "media").iterdir())
    count = len(calls)
    assert not cloud_sync.push_to_shared_folder(db, folder)["messages_pushed"]
    assert len(calls) == count


def test_scope_pause_and_corruption(paired):
    db, folder = paired
    db.set_setting("upload_paused", "1")
    with pytest.raises(RuntimeError, match="paused"):
        cloud_sync.push_to_shared_folder(db, folder)
    db.set_setting("upload_paused", "0")
    db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    assert not db.selected_originals()
    db.set_sync_filter(mode="all", allowed_chat_ids=[])
    row = db.selected_originals()[0]
    (db.media_store.root / row["rel_path"]).write_bytes(b"damaged")
    with patch.object(onedrive, "Client") as fake:
        with pytest.raises(ValueError, match="verification"):
            db.set_setting("direct_review", "0")
            onedrive.upload(db, [row], None)
        fake.return_value.call.assert_not_called()
    cloud_sync.connect_beta(db, "")
    assert not db.get_setting("direct_id")
