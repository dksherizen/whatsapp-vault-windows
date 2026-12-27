"""Authenticated local AI folder creation, saved selection and session-only opening."""

import json
import threading
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

import pytest

from whatsapp_vault import server
from whatsapp_vault.config import VaultConfig

CREATE = "/api/ai-archive/folder"
OPEN = "/api/system/open-folder"


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_VAULT_NO_OS_OPEN", "1")
    config = VaultConfig(tmp_path / "vault")
    with closing(server.VaultApp(config)) as app, server.VaultHTTPServer(app) as http:
        worker = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def post(path, body, *, status=200, auth=True):
            headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{http.bound_port}"}
            if auth:
                headers["X-Vault-Token"] = app.token
            with closing(HTTPConnection("127.0.0.1", http.bound_port, timeout=10)) as conn:
                conn.request("POST", path, json.dumps(body), headers)
                response = conn.getresponse()
                result = json.load(response)
                assert response.status == status, result
                assert response.getheader("Cache-Control") == "no-store"
                return result

        try:
            yield app, post
        finally:
            http.shutdown()
            worker.join(timeout=5)


def _scope(app):
    db = app.db
    db.insert_message(chat_jid="one@g.us", chat_title="Project", timestamp=1700000000, body="include this")
    db.insert_message(chat_jid="two@g.us", chat_title="Family", timestamp=1700000001, body="exclude this")
    cid = db.get_chat_by_jid("one@g.us")["id"]
    return db.set_sync_filter(mode="selected", allowed_chat_ids=[cid])


def _open(report):
    return {"target": "ai_snapshot", "expected_path": report["target_dir"]}


def test_estimate_counts_only_selected_unique_originals_before_copy(desktop):
    app, post = desktop
    current = _scope(app)
    route = "/api/ai-archive/estimate"
    body = {"expected_filter": current}
    for i, (jid, data) in enumerate([("one", b"shared"), ("one", b"shared"), ("two", b"extra")]):
        media = app.media_store.store_bytes(data, original_name="example.txt")
        app.db.register_media(media)
        app.db.insert_message(chat_jid=jid + "@g.us", timestamp=i, media_sha256=media.sha256)
    estimate = post(route, body)
    assert estimate["media_files"] == 1 and estimate["media_bytes"] == len(b"shared")
    assert estimate["free_bytes"] > 0
    assert not (app.config.data_dir / "AI Folders").exists()
    post(route, {}, status=400)
    app.db.set_sync_filter(mode="all")
    post(route, body, status=409)
    assert post(route, {"expected_filter": app.db.get_sync_filter()})["media_files"] == 2


def test_build_local_copy_while_offline_and_open_only_this_session(desktop, tmp_path):
    app, post = desktop
    offline = tmp_path / "disconnected"
    app.db.set_setting("sync_folder", str(offline))
    app.db.set_setting("ai_archive_enabled", "0")
    scope = _scope(app)
    result = post(CREATE, {"expected_filter": scope})
    folder = Path(result["target_dir"])
    assert folder.parent == app.config.data_dir.resolve() / "AI Folders"
    assert folder.is_dir() and not offline.exists()
    assert result["filtered"] is True
    assert result["messages_indexed"] == result["chats_total"] == 1
    assert result["media_files"] == result["media_bytes"] == 0
    assert post(OPEN, _open(result))["path"] == str(folder)
    with closing(server.VaultApp(app.config)) as other, pytest.raises(RuntimeError, match="changed"):
        other.resolve_allowed_folder("ai_snapshot", expected_path=str(folder))


def test_reject_bad_or_unsaved_filters_before_writing(desktop, monkeypatch):
    app, post = desktop
    create = Mock()
    monkeypatch.setattr(server, "create_ai_folder", create)
    post(CREATE, {"expected_filter": app.db.get_sync_filter()}, status=400)
    scope = _scope(app)
    body = {"expected_filter": scope}
    post(CREATE, body, status=401, auth=False)
    for payload in (
        {}, [], {"expected_filter": None}, {"expected_filter": {}}, {"expected_filter": []},
        {"expected_filter": dict(scope, allowed_chat_ids=[True])},
        {"expected_filter": dict(scope, effective_chat_ids=[1.0])},
        {"expected_filter": dict(scope, needs_review=0)},
        {"expected_filter": dict(scope, name_patterns=[False])},
        {"expected_filter": dict(scope, unsupported="all")},
        dict(body, target_dir="elsewhere"), dict(body, chat_ids=[]),
        *(dict(body, include_media=value) for value in ("false", 0, 1, [], {}, None)),
    ):
        post(CREATE, payload, status=400)
    empty = app.db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    stale = post(CREATE, body, status=409)
    assert "Privacy settings changed" in stale["error"]
    post(CREATE, {"expected_filter": empty}, status=400)
    app.db.set_setting("sync_filter_mode", "unreadable")
    invalid = app.db.get_sync_filter()
    assert invalid["needs_review"]
    post(CREATE, {"expected_filter": invalid}, status=400)
    create.assert_not_called()


def test_media_requires_opt_in_and_open_uses_latest_result_only(desktop, monkeypatch):
    app, post = desktop
    current = _scope(app)
    scope = {k: current[k] for k in ("mode", "allowed_chat_ids", "effective_chat_ids", "name_patterns")}
    created = Mock(wraps=server.create_ai_folder)
    monkeypatch.setattr(server, "create_ai_folder", created)
    first = post(CREATE, {"expected_filter": scope})
    created.assert_called_once_with(app.db, include_media=False, expected_chat_ids=scope["effective_chat_ids"])
    second = post(CREATE, {"expected_filter": current, "include_media": True})
    created.assert_called_with(app.db, include_media=True, expected_chat_ids=scope["effective_chat_ids"])
    assert first["target_dir"] != second["target_dir"]
    post(OPEN, _open(first), status=409)
    post(OPEN, {"target": "ai_snapshot"}, status=400)
    post(OPEN, {"target": "ai_snapshot", "expected_path": []}, status=400)
    post(OPEN, {"target": "ai_snapshot", "expected_path": str(app.config.data_dir)}, status=409)
    post(OPEN, dict(_open(second), path=str(app.config.data_dir)), status=400)
    assert post(OPEN, _open(second))["path"] == second["target_dir"]


@pytest.mark.parametrize("failure", ["invalid", "bad-body", "stale", "write", "wrong-location"])
def test_failed_request_clears_previous_folder(desktop, monkeypatch, failure):
    app, post = desktop
    body = {"expected_filter": _scope(app)}
    result = post(CREATE, body)
    if failure == "invalid":
        post(CREATE, dict(body, include_media="yes"), status=400)
    elif failure == "bad-body":
        post(CREATE, [], status=400)
    elif failure == "stale":
        app.db.set_sync_filter(mode="all")
        post(CREATE, body, status=409)
    elif failure == "wrong-location":
        outside = Mock(return_value={"target_dir": str(app.config.data_dir)})
        monkeypatch.setattr(server, "create_ai_folder", outside)
        post(CREATE, body, status=400)
    else:
        monkeypatch.setattr(server, "create_ai_folder", Mock(side_effect=ValueError("write failed")))
        post(CREATE, body, status=400)
    post(OPEN, _open(result), status=409)
    assert Path(result["target_dir"]).is_dir()


@pytest.mark.parametrize("swap", ["directory", "link", "parent"])
def test_open_rechecks_directory_and_parent(desktop, tmp_path, swap):
    app, post = desktop
    result = post(CREATE, {"expected_filter": _scope(app)})
    folder = Path(result["target_dir"])
    swapped = folder.parent if swap == "parent" else folder
    original = tmp_path / "moved"
    swapped.rename(original)
    if swap == "directory":
        swapped.mkdir()
        post(OPEN, _open(result), status=409)
    else:
        try:
            swapped.symlink_to(original, target_is_directory=True)
        except OSError:
            pytest.skip("Creating symbolic links requires OS privileges")
        post(OPEN, _open(result), status=400)


def test_scope_lock_is_held_while_building(desktop, monkeypatch):
    app, post = desktop
    body = {"expected_filter": _scope(app)}
    build = server.create_ai_folder

    def verify_lock(db, *, include_media, expected_chat_ids):
        # The request runs on a different thread from the simulated browser.
        acquired = []

        def probe():
            if app.sync_lock.acquire(blocking=False):
                acquired.append(True)
                app.sync_lock.release()

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive() and not acquired
        return build(db, include_media=include_media, expected_chat_ids=expected_chat_ids)

    monkeypatch.setattr(server, "create_ai_folder", verify_lock)
    post(CREATE, body)
