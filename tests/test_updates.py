import hashlib
import io
from pathlib import Path
from unittest.mock import Mock
from urllib.request import Request

import pytest

from whatsapp_vault import updates as u
from whatsapp_vault.server import VaultApp
from whatsapp_vault.config import VaultConfig


def release():
    return dict(tag_name="v2.10.0", draft=False, prerelease=False, assets=[dict(
        name="WhatsApp-Vault-Setup-2.10.0.exe", state="uploaded", size=4,
        digest="sha256:" + hashlib.sha256(b"test").hexdigest(),
        browser_download_url=u.RELEASES + "/download/v2.10.0/WhatsApp-Vault-Setup-2.10.0.exe")])


def test_stable_releases_only():
    assert u.parse_release(release(), "2.9.8")["version"] == "2.10.0"
    assert u.parse_release(release(), "2.10.0") is None
    assert u.parse_release(release(), "3.0.0") is None
    for invalid in [{"draft": True}, {"prerelease": True}, {"tag_name": "v2.10.0-beta"},
                    {"assets": []}, {"assets": release()["assets"] * 2}, {"tag_name": "../../app.exe"}]:
        with pytest.raises(u.UpdateError):
            u.parse_release({**release(), **invalid}, "2.9.8")
    for value in [dict(size=-1), dict(digest=None), dict(state="new"), dict(size=u.MAX_BYTES+1),
                  dict(browser_download_url="https://example.com/payload.exe")]:
        data = release()
        data["assets"][0].update(value)
        with pytest.raises(u.UpdateError):
            u.parse_release(data, "2.9.8")


@pytest.mark.parametrize("url", ["https://example.com/x", "http://release-assets.githubusercontent.com/",
                                 "https://release-assets.githubusercontent.com@attacker.test/"])
def test_redirects_are_restricted(url):
    with pytest.raises(u.UpdateError):
        u._Redirects().redirect_request(Request(u.RELEASES), None, 302, "", {}, url)


@pytest.mark.parametrize("blob", [b"tes", b"tEst", b"test!"])
def test_bad_download_is_discarded(tmp_path, monkeypatch, blob):
    monkeypatch.setattr(u, "_open", lambda url: io.BytesIO(blob))
    monkeypatch.setattr(u.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(u.UpdateError):
        u.download(u.parse_release(release(), "1.0.0"), lambda n: None)
    assert not list(tmp_path.iterdir())


def test_confirmation_rechecks_installer_and_blocks_busy_vault(tmp_path, monkeypatch):
    app = VaultApp(VaultConfig(tmp_path))
    try:
        updates = app.updates
        assert updates.request({"action": "daily"})["phase"] == "idle"
        assert not updates.status()["desktop"]
        updates.pid, updates.folder = 1234, tmp_path / "Vault with spaces"
        updates.release = u.parse_release(release(), "1.0.0")
        updates.phase = "downloading"
        monkeypatch.setattr(u, "_open", lambda url: io.BytesIO(b"test"))
        launch = Mock()
        monkeypatch.setattr(u.subprocess, "Popen", launch)
        updates._run()
        assert updates.phase == "ready" and updates.received == 4
        installer = updates.file
        app.usb_manager._manual_import = True
        with pytest.raises(RuntimeError):
            app.begin_update("2.10.0")
        app.usb_manager._manual_import = False
        app.active_posts = 1
        with pytest.raises(RuntimeError):
            app.begin_update("2.10.0")
        app.active_posts = 0
        with pytest.raises(u.UpdateError):
            app.begin_update("3.0.0")
        installer.write_bytes(b"edit")
        with pytest.raises(u.UpdateError):
            app.begin_update("2.10.0")
        launch.assert_not_called()
        installer.write_bytes(b"test")
        app.begin_update("2.10.0")
        assert launch.call_args.args[0].endswith("/WVUPDATE=1234 /D=" + str(updates.folder))
        assert Path(launch.call_args.kwargs["executable"]) == installer
        assert app.usb_auto.stop.is_set()
        installer.unlink()
    finally:
        app.close()


def test_refresh_verified_download(tmp_path, monkeypatch):
    updates = u.Updates(Mock())
    installer = tmp_path / 'verified.exe'
    installer.write_bytes(b'test')
    updates.file, updates.phase = installer, 'ready'
    updates.release = u.parse_release(release(), '1.0.0')
    updates.pid = 123
    monkeypatch.setattr(u.threading, 'Thread', Mock())
    latest = Mock(return_value=updates.release.copy())
    monkeypatch.setattr(u, '_latest', latest)

    def refresh():
        assert updates.request({'action': 'check'})['phase'] == 'checking'
        updates._run()
        return updates.status()

    assert refresh()['phase'] == 'ready'
    latest.side_effect = u.UpdateError('offline')
    assert refresh()['error'] == 'offline'
    assert updates.phase == 'ready' and installer.is_file()
    latest.side_effect = None
    latest.return_value = dict(updates.release, version='2.13.0')
    assert refresh()['latest'] == '2.13.0'
    assert updates.phase == 'available' and not installer.exists()
    with pytest.raises(u.UpdateError):
        updates.install('2.10.0')
