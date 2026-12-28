"""Archive navigation, filtered exports, and bounded-size HTTP transfers."""

import json
import threading
import urllib.error
import urllib.request
from contextlib import closing

import pytest

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.server import VaultApp, VaultHTTPServer


@pytest.fixture
def server(tmp_path):
    app = VaultApp(VaultConfig(tmp_path / "vault"))
    srv = VaultHTTPServer(app)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    def request(route, headers=None, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.bound_port}" + route,
            headers={"X-Vault-Token": app.token, **(headers or {})},
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    try:
        yield app, request
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()
        app.close()


def test_history_search_and_scope(server):
    app, request = server
    db = app.db
    cid = db.upsert_chat("1")
    with db.bulk_write():
        for i in range(612):
            db.insert_message(chat_jid="1", body=f"hello {i}", timestamp=1000 + i // 4,
                              refresh_chat_stats=False)
    db.refresh_all_chat_stats()
    base = f"/api/chats/{cid}/timeline?"

    def page(qs):
        status, _, data = request(base + qs)
        assert status == 200
        return json.loads(data)

    latest = page("")
    assert "jumps" not in latest
    jumps = page("position=latest&jumps=1")["jumps"]
    assert jumps[0][1] == 1000 and jumps[-1][0] == latest["messages"][-1]["id"]
    assert len(jumps) == 26
    assert page(f"position=around&anchor={jumps[12][0]}")["messages"][50]["body"] == "hello 300"
    assert "jumps" not in page("position=latest&media_only=1&jumps=1")
    assert latest["has_older"] and not latest["has_newer"]
    assert latest["messages"][-1]["body"] == "hello 611"
    first = page("position=first")
    assert not first["has_older"] and first["has_newer"]
    assert first["messages"][0]["body"] == "hello 0"
    assert page("position=date&from=1010")["messages"][0]["body"] == "hello 40"
    assert page("position=date&from=2000")["messages"] == []
    results = json.loads(request("/api/search?q=hello")[2])
    assert results["has_more"] and len(results["results"]) == 80
    cursor = results["results"][-1]["id"]
    more = json.loads(request(f"/api/search?q=hello&before={cursor}")[2])
    assert more["results"][0]["id"] == cursor - 1
    anchor = more["results"][-1]["id"]
    focused = page(f"position=around&anchor={anchor}")
    assert focused["messages"][50]["id"] == anchor
    assert focused["has_older"] and focused["has_newer"]
    assert request(base + "position=around&anchor=0")[0] == 400
    for invalid in ("", "1&chat_id=2", "x", "0", "888", "-1", "9" * 25):
        assert request("/api/export/json?chat_id=" + invalid)[0] in (400, 404)
    assert request("/api/sync/config", body={"sync_folder": str(app.config.data_dir)})[0] == 400
    assert db.get_setting("sync_folder") == ""


def test_search_preview_omits_full_documents_and_unrelated_metadata(server):
    app, request = server
    db = app.db
    media = db.media_store.store_bytes(b"synthetic", original_name="sensitive-filename.pdf")
    db.register_media(media)
    db.upsert_media_enrichment(media.sha256, kind="document",
                               extracted_text="budget " + "sample " * 50000 + "private appendix")
    msg = db.insert_message(chat_jid="1", timestamp=1, sender_name="Hana", body="Project outline",
                            media_sha256=media.sha256, reply_preview="sensitive reply")
    status, _, raw = request("/api/search?preview=1&q=hana+bud")
    assert status == 200 and len(raw) < 1500
    hit, = json.loads(raw)["results"]
    assert set(hit) == {"id", "chat_id", "chat_title", "sender_name", "timestamp", "snippet_html"}
    assert hit["id"] == msg.message_id
    assert "<mark>Hana</mark>" in hit["snippet_html"] and "<mark>budget</mark>" in hit["snippet_html"]
    assert b"private appendix" not in raw and b"sensitive" not in raw
    full, = json.loads(request("/api/search?q=hana+bud")[2])["results"]
    assert full["media_ai_text"].endswith("private appendix")
    assert full["body"] == "Project outline"
    assert request("/api/search?preview=1&q=" + "x" * 513)[0] == 400


def test_seeking_across_identical_timestamps_and_filter_boundaries(tmp_path):
    with closing(VaultDB(tmp_path / "history.db")) as db:
        media = db.media_store.store_bytes(b"abc")
        db.register_media(media)
        cid = db.upsert_chat("1")
        for i in range(12):
            db.insert_message(chat_jid="1", body=str(i), timestamp=11,
                              media_sha256=media.sha256 if i % 2 else None)
        other = db.insert_message(chat_jid="2", body="private", timestamp=11)
        for only in (False, True):
            args = dict(limit=3, media_only=only)
            page = db.timeline_page(cid, **args)
            messages = page["messages"]
            while page["has_older"]:
                page = db.timeline_page(cid, position="older", anchor=messages[0]["id"], **args)
                messages = page["messages"] + messages
            assert [int(m["body"]) for m in messages] == list(range(12))[int(only)::1 + int(only)]
            newer = db.timeline_page(cid, position="newer", anchor=messages[2]["id"], **args)
            assert newer["messages"] == messages[3:6]
        with pytest.raises(ValueError):
            db.timeline_page(cid, position="around", anchor=other.message_id)
        with pytest.raises(ValueError):
            db.timeline_page(cid, position="around", anchor=1, media_only=True)


def test_media_ranges_and_passive_types(server):
    app, request = server
    payload = bytes(range(256)) * 4096
    media = app.media_store.store_bytes(payload, "clip.mp4")
    app.db.register_media(media)
    url = "/media/" + media.sha256
    status, headers, data = request(url)
    assert status == 200 and headers["Accept-Ranges"] == "bytes" and data == payload
    assert headers["Cache-Control"] == "no-store"
    for spec, start, end in [("5-13", 5, 14), ("-4", len(payload)-4, len(payload)),
                            ("22-", 22, len(payload)), ("0-999999999", 0, len(payload))]:
        status, headers, data = request(url, {"Range": "bytes=" + spec})
        assert status == 206
        assert headers["Content-Range"] == f"bytes {start}-{end-1}/{len(payload)}"
        assert data == payload[start:end]
    for spec in ("999999999-", "-0", "10-1", "0-2,4-5"):
        status, headers, data = request(url, {"Range": "bytes=" + spec})
        assert status == 416 and headers["Content-Range"] == f"bytes */{len(payload)}"
    doc = app.media_store.store_bytes(b"example", "doc.html", "text/html")
    app.db.register_media(doc)
    _, headers, _ = request("/media/" + doc.sha256)
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"] == "attachment"


def test_privacy_selection_rejects_invalid_requests_atomically(server, tmp_path):
    app, request = server
    db = app.db
    private = db.upsert_chat("15551019999")
    work = db.upsert_chat("2", title="101 Project")
    db.set_sync_filter(mode="selected", name_patterns=["101"])
    assert db.get_effective_sync_chat_ids() == {work}
    for body in (
        {"chat_id": private, "sync_enabled": "false"},
        {"mode": "all", "allowed_chat_ids": ["oops"]},
        {"mode": "all", "allowed_chat_ids": [True]},
        {"mode": "all", "name_patterns": [{}]},
    ):
        assert request("/api/sync/filter", body=body)[0] == 400
        assert db.get_effective_sync_chat_ids() == {work}

    transcript = tmp_path / "Family.txt"
    transcript.write_text("[12/25/25, 09:00:00 AM] Mom: Hello!")
    assert request("/api/import/local-path", body={
        "path": str(transcript), "selected_chat_jids": ["2@s.whatsapp.net"]
    })[0] == 400
    assert db.get_stats()["messages_count"] == 0


def test_offline_verification_of_http_download(server, tmp_path):
    app, request = server
    app.db.insert_message(chat_jid="123", timestamp=1234567, body="sensitive")
    status, headers, data = request("/api/export/zip")
    assert status == 200 and int(headers["Content-Length"]) == len(data)
    path = tmp_path / "A test backup.zip"
    path.write_bytes(data)
    status, _, raw = request("/api/backup/verify", body={"path": f'"{path}"'})
    assert status == 200 and b"sensitive" not in raw
    assert json.loads(raw) == {
        "scope": "full_archive", "chats_count": 1, "messages_count": 1, "media_files_count": 0,
    }
    path.write_bytes(data[:-32])
    assert request("/api/backup/verify", body={"path": str(path)})[0] == 400
    assert request("/api/backup/verify", body={"path": str(app.config.db_path)})[0] == 400
