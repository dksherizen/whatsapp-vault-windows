import io
import threading
import wave
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import patch

import pytest

from checks.voice_sample import sample
from whatsapp_vault import voice_preview
from whatsapp_vault.server import VaultApp, VaultHTTPServer
from whatsapp_vault.config import VaultConfig


def test_play_and_save(tmp_path, monkeypatch):
    with patch("whatsapp_vault.usb_automation.WindowsPassword.read", return_value=None), closing(
        VaultApp(VaultConfig(tmp_path))
    ) as app, VaultHTTPServer(app) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            data = sample()
            item = app.media_store.store_bytes(data, original_name="sample.opus", mime_type="audio/ogg")
            app.db.register_media(item)

            def fetch(preview=True, token=app.token):
                with closing(HTTPConnection("127.0.0.1", server.bound_port, timeout=10)) as client:
                    client.request("GET", "/media/" + item.sha256 + ("?preview=voice" if preview else ""),
                                   headers={"X-Vault-Token": token})
                    response = client.getresponse()
                    return response.status, response.getheader("Content-Type"), response.read()

            assert fetch(token="invalid")[0] == 401
            status, mime, wav = fetch()
            assert status == 200 and mime == "audio/wav"
            with wave.open(io.BytesIO(wav)) as note:
                assert (note.getframerate(), note.getnchannels(), note.getsampwidth()) == (16000, 1, 2)
                assert abs(note.getnframes() - 32000) < 100
                assert any(note.readframes(32000))
            monkeypatch.setattr(voice_preview, "MAX_SAMPLES", 100)
            assert fetch()[0] == 422
            assert fetch(preview=False)[2] == data
            assert app.media_store.verify_file(item.rel_path, item.sha256)
            with patch("whatsapp_vault.server.shutil.disk_usage", side_effect=OSError):
                assert app.backup_storage()["free_bytes"] is None
        finally:
            server.shutdown()


def test_wrong_format_is_rejected(tmp_path):
    path = tmp_path / "fake.opus"
    path.write_bytes(b"invalid")
    with pytest.raises(ValueError):
        voice_preview.voice_wav(path)
