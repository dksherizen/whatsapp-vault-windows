"""Exercise the same pass used by the tray and launch triggers."""
import shutil
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from checks.beta_matrix import check, seed
from whatsapp_vault.cloud_sync import connect_beta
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
    assert b.auto_sync()["state"] == "pending"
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
