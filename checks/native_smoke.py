"""Exercise the compiled WPF views with an isolated synthetic vault on Windows."""
from pathlib import Path
import subprocess
import tempfile
import threading
from unittest.mock import patch

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def main():
    with tempfile.TemporaryDirectory() as temp, patch(
        "whatsapp_vault.usb_automation.WindowsPassword.read", return_value=None
    ):
        from whatsapp_vault.cloud_sync import connect_beta, sync_with_shared_folder
        from whatsapp_vault.db import VaultDB
        app = VaultApp(VaultConfig(Path(temp) / "local"))
        folder = Path(temp) / "mirror"
        folder.mkdir()
        connect_beta(app.db, str(folder))
        peer = VaultDB(Path(temp) / "peer" / "vault.db")
        connect_beta(peer, str(folder))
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

        app.auto_sync = deliver_after_launch
        server = VaultHTTPServer(app)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for n in range(320):
                app.db.insert_message(chat_jid="123@s.whatsapp.net", chat_title="Sample",
                                      timestamp=1700000000+n, from_me=n % 2 == 0, body=f"Sample message {n}")
            app.db.refresh_all_chat_stats()
            result = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-File", "checks/native_smoke.ps1"],
                           input=server.launch_url+"\n", text=True, check=False, timeout=55,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
            print(ascii(result.stdout))
            result.check_returncode()
        finally:
            server.shutdown()
            server.server_close()
            app.close()
            peer.close()


if __name__ == "__main__":
    main()
