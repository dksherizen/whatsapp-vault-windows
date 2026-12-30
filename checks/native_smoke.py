"""Exercise the compiled WPF views with an isolated synthetic vault on Windows."""
from pathlib import Path
import json
import time
import subprocess
import tempfile
import threading
from unittest.mock import patch

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.ios_importer import ImportReport
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def main():
    with tempfile.TemporaryDirectory() as temp, patch(
        "whatsapp_vault.usb_automation.WindowsPassword.read", return_value=None
    ) as read, patch("whatsapp_vault.usb_automation.WindowsPassword.write") as save, patch(
        "whatsapp_vault.usb_automation.UsbAutomation._watch", return_value=None
    ):
        def store(record):
            read.return_value = record

        save.side_effect = store
        from whatsapp_vault.cloud_sync import connect_beta, inspect_destination, readable_archive_path, sync_with_shared_folder
        from whatsapp_vault.db import VaultDB
        # Windows runners can supply a short (8.3) alias for TEMP.
        temp = Path(temp).resolve()
        app = VaultApp(VaultConfig(temp / "local"))
        folder = temp / "mirror"
        folder.mkdir()
        connect_beta(app.db, str(folder), reviewed=inspect_destination(app.db, str(folder)))
        peer = VaultDB(temp / "peer" / "vault.db")
        connect_beta(peer, str(folder))
        # Simulate a completed, encrypted transfer awaiting user input.
        from whatsapp_vault.usb_sync import USBJobState
        import plistlib
        saved = app.usb_manager.staging_root / "default" / "SAMPLE"
        for device in (saved, saved.with_name("OTHERPHONE")):
            device.mkdir(parents=True)
            (device / "Manifest.db").write_bytes(b"synthetic")
            (device / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
        app.usb_manager._state = USBJobState(
            status="completed", phase="awaiting_password", percent=100, backup_saved=True,
            message="Saved on this PC", ready_path=str(saved), udid="SAMPLE",
            logs=[f"Synthetic event {i}" for i in range(201)],
        )
        app.db.record_sync_run(source="ios_usb", finished_at=time.time()-90000)
        automatic = app.auto_sync

        def deliver_after_launch():
            result = automatic()
            if result.get("report", {}).get("messages_pushed") == 320:
                assert sync_with_shared_folder(peer, folder).messages_pulled == 320
                peer.insert_message(chat_jid="456@s.whatsapp.net", chat_title="Peer",
                                    timestamp=1700000500, body="Sent to tray")
                peer.refresh_all_chat_stats()
                assert sync_with_shared_folder(peer, folder).messages_pushed == 1
            return result

        def import_sample(db, path, **kwargs):
            assert path == saved and kwargs["backup_password"] == "test-only"
            db.insert_message(chat_jid="123@s.whatsapp.net", chat_title="Sample",
                              timestamp=1700000600, body="Resumed encrypted transfer")
            db.refresh_all_chat_stats()
            return ImportReport(source="ios_usb", messages_added=1)

        app.auto_sync = deliver_after_launch
        app.desktop_attached = True
        server = VaultHTTPServer(app)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            from checks.voice_sample import sample
            voice = app.media_store.store_bytes(sample(), original_name="sample.opus", mime_type="audio/ogg")
            app.db.register_media(voice)
            for n in range(320):
                app.db.insert_message(chat_jid="123@s.whatsapp.net", chat_title="Sample",
                                      timestamp=1700000000+n, from_me=n % 2 == 0, body=f"Sample message {n}",
                                      message_type="voice" if n == 319 else "text",
                                      media_sha256=voice.sha256 if n == 319 else None)
            app.db.refresh_all_chat_stats()
            with patch("whatsapp_vault.usb_sync.import_itunes_backup_folder", import_sample), patch.object(
                app.usb_manager, "start_backup"
            ) as start:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-STA", "-File", "checks/native_smoke.ps1"],
                    input=server.launch_url+"\n", text=True, check=False, timeout=55,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            # Surface the failed assertion before the traceback in the CI annotations.
            if result.returncode:
                print(ascii(result.stdout[-2400:]), flush=True)
            else:
                print(ascii(result.stdout))
            result.check_returncode()
            start.assert_not_called()
            assert [call.args[0] for call in save.call_args_list] == [
                dict(udid="SAMPLE", enabled=enabled, password="test-only", include_media=media)
                for enabled, media in [(False, False), (True, True), (False, True)]
            ]
            assert not app.usb_auto.enabled
            assert app.db.get_setting("last_backup_reminder")
            assert app.db.get_setting("archive_time_zone") == "America/Chicago"
            # Either PC can come first in the directory. Check the one whose preferences we changed.
            pages = readable_archive_path(app.db, folder)
            peer_pages = readable_archive_path(peer, folder)
            assert pages != peer_pages and (folder / "status" / (peer_pages.name + ".json")).is_file()
            status = json.loads((folder / "status" / (pages.name + ".json")).read_bytes())
            assert status["pc_id"] == pages.name
            assert status["pc_name"] == "Sample PC" and status["time_zone"] == "America/Chicago"
            assert len(status["recent"]) == 14 and status["total_messages"] == 322
            assert (pages / "INDEX.md").is_file()
            assert any("Resumed encrypted transfer" in page.read_text(encoding="utf-8")
                       for page in pages.rglob("*.md"))
            assert sync_with_shared_folder(peer, folder).messages_pulled == 1
        finally:
            server.shutdown()
            server.server_close()
            app.close()
            peer.close()


if __name__ == "__main__":
    main()
