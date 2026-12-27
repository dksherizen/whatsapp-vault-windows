"""End-to-end HTTP server, security header, and REST API tests."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def _req(url: str, *, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    r = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_server_security_and_full_api(tmp_path: Path) -> None:
    cfg = VaultConfig(data_dir=tmp_path / "vault_data", host="127.0.0.1", port=0, open_browser=False)
    app = VaultApp(cfg, token="test-secret-token-123")
    srv = VaultHTTPServer(app, host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{srv.bound_port}"
    auth = {"X-Vault-Token": "test-secret-token-123"}

    try:
        # 1. Unauthorized rejected
        st, _, _ = _req(f"{base}/api/overview")
        assert st == 401

        # 2. Bad Host header rejected (DNS rebinding guard)
        st, _, _ = _req(f"{base}/api/overview", headers={**auth, "Host": "evil.example.com"})
        assert st == 403

        # 3. Bad Origin on POST rejected (CSRF guard)
        st, _, _ = _req(
            f"{base}/api/integrity",
            method="POST",
            headers={**auth, "Origin": "https://attacker.example"},
            data=b"{}",
        )
        assert st == 403

        # 4. Path traversal blocked
        st, _, _ = _req(f"{base}/static/../../pyproject.toml", headers=auth)
        assert st in (400, 404)

        # 5. Security headers present on HTML
        st, hdrs, body = _req(f"{base}/", headers=auth)
        assert st == 200
        assert "Content-Security-Policy" in hdrs
        assert hdrs.get("X-Frame-Options") == "DENY"
        assert b"WhatsApp Vault" in body

        # 6. Upload .txt chat export via API
        sample_txt = b"[12/25/25, 09:00:00 AM] Sarah: Happy Hanukkah!\n[12/25/25, 09:01:00 AM] You: Thank you Sarah!\n"
        st, _, raw = _req(
            f"{base}/api/import/upload",
            method="POST",
            headers={**auth, "X-Filename": "WhatsApp Chat with Sarah.txt"},
            data=sample_txt,
        )
        assert st == 200
        up_json = json.loads(raw)
        assert up_json["report"]["messages_added"] == 2

        # 7. Overview, Chats, Messages, FTS5 Search
        st, _, raw = _req(f"{base}/api/overview", headers=auth)
        assert st == 200
        ov = json.loads(raw)
        assert ov["stats"]["messages_count"] == 2

        st, _, raw = _req(f"{base}/api/chats", headers=auth)
        chats = json.loads(raw)["chats"]
        assert len(chats) == 1
        cid = chats[0]["id"]

        st, _, raw = _req(f"{base}/api/chats/{cid}/messages", headers=auth)
        assert len(json.loads(raw)["messages"]) == 2

        st, _, raw = _req(f"{base}/api/search?q=Hanukkah", headers=auth)
        hits = json.loads(raw)["results"]
        assert len(hits) == 1

        assert _req(f"{base}/api/calendar")[0] == 401
        assert _req(f"{base}/api/calendar?month=2024-13", headers=auth)[0] == 400
        st, _, raw = _req(f"{base}/api/calendar", headers=auth)
        assert st == 200
        day = next(d for d in json.loads(raw)["days"] if d["total"])
        st, _, raw = _req(f"{base}/api/calendar?day={day['date']}", headers=auth)
        assert st == 200 and len(json.loads(raw)["messages"]) == 2

        # 8. Configure Multi-PC Sync + Sync Now + AI Archive rebuild
        sync_dir = tmp_path / "cloud_sync"
        st, _, _ = _req(
            f"{base}/api/sync/config",
            method="POST",
            headers={**auth, "Content-Type": "application/json"},
            data=json.dumps({"sync_folder": str(sync_dir), "ai_archive_enabled": True}).encode(),
        )
        assert st == 200

        st, _, raw = _req(f"{base}/api/sync/now", method="POST", headers=auth, data=b"{}")
        assert st == 200
        assert json.loads(raw)["report"]["messages_pushed"] == 2
        assert (sync_dir / "ai-archive" / "INDEX.md").is_file()

        # 9. Integrity check + All 4 Exports
        st, _, raw = _req(f"{base}/api/integrity", method="POST", headers=auth, data=b"{}")
        assert st == 200 and json.loads(raw)["ok"] is True

        for fmt in ("html", "json", "csv", "zip"):
            st, _, data = _req(f"{base}/api/export/{fmt}", headers=auth)
            assert st == 200 and len(data) > 50
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()
