"""Desktop chat selection and database-only backup safeguards."""

import json
import sqlite3
import threading
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

import pytest

from whatsapp_vault import server, usb_sync
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.usb_automation import UsbAutomation


@pytest.fixture
def api(tmp_path):
    app = server.VaultApp(VaultConfig(tmp_path / "vault"))
    srv = server.VaultHTTPServer(app)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    def request(action, body, auth=True):
        headers = {"Origin": f"http://127.0.0.1:{srv.bound_port}"}
        if auth:
            headers["X-Vault-Token"] = app.token
        with closing(HTTPConnection("127.0.0.1", srv.bound_port, timeout=10)) as conn:
            conn.request("POST", "/api/" + action, json.dumps(body), headers)
            response = conn.getresponse()
            return response.status, json.load(response)

    try:
        yield request, app
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()
        app.close()


def test_windows_usb_automation_is_opt_in_and_device_scoped(api, monkeypatch):
    request, app = api
    store = Mock()
    store.read.return_value = None
    monkeypatch.setattr(UsbAutomation, "_watch", lambda self: None)
    auto = app.usb_auto = UsbAutomation(app.usb_manager, store)
    monkeypatch.setattr(app.usb_manager, "list_staged_backups",
                        lambda: [dict(udid="PHONE", encrypted=True)])
    start = Mock(return_value={"status": "running"})
    monkeypatch.setattr(app.usb_manager, "start_backup", start)
    body = dict(action="save", udid="PHONE", password="synthetic-pass", enabled=False, include_media=False)
    assert request("usb/automation", body, auth=False)[0] == 401
    assert request("usb/automation", dict(body, enabled="true"))[0] == 400
    store.write.assert_not_called()
    status, result = request("usb/automation", body)
    assert status == 200 and not result["enabled"] and "password" not in result
    auto.poll({"phone"})
    start.assert_not_called()
    store.read.return_value = store.write.call_args.args[0]
    assert request("usb/start", dict(udid="OTHER", use_saved=True))[0] == 400
    assert request("usb/start", dict(udid="PHONE", use_saved=True, pick_chats=True))[0] == 400
    start.assert_not_called()
    assert request("usb/start", dict(udid="PHONE", use_saved=True))[0] == 200
    assert start.call_args.kwargs["backup_password"] == "synthetic-pass"
    start.reset_mock()
    assert request("usb/automation", dict(action="update", udid="PHONE", enabled=True, include_media=False))[0] == 200
    store.read.return_value = store.write.call_args.args[0]
    auto = app.usb_auto = UsbAutomation(app.usb_manager, store)
    assert auto.status()["enabled"]
    auto.poll({"other"})
    start.assert_not_called()
    auto.poll({"phone"})
    auto.poll({"phone"})
    auto.poll(set())
    auto.poll({"phone"})
    start.assert_called_once_with(udid="PHONE", incremental=True, include_media=False,
                                  saved_usb=True, automatic=True, backup_password="synthetic-pass")
    auto.poll(set())
    auto.poll(set())
    auto.poll({"phone"})
    assert start.call_count == 2
    assert "synthetic-pass" not in json.dumps(app.db.get_all_settings(redact_secrets=False))
    assert request("usb/automation", {"action": "forget"})[0] == 200
    store.forget.assert_called_once()
    assert not auto.status()["udid"] and not auto.status()["enabled"]
    auto.poll({"phone"})
    assert start.call_count == 2


def test_windows_usb_credential_failures_are_private(api, monkeypatch):
    request, app = api
    store = Mock()
    store.read.return_value = None
    store.write.side_effect = ValueError("synthetic-pass")
    app.usb_auto = UsbAutomation(app.usb_manager, store)
    monkeypatch.setattr("whatsapp_vault.usb_automation.attached_phones", lambda: {"phone"})
    body = dict(action="save", udid="PHONE", password="synthetic-pass", enabled=True, include_media=True)
    status, response = request("usb/automation", body)
    assert status == 409 and "synthetic-pass" not in str(response)
    assert not app.usb_auto.status()["enabled"]
    body["udid"] = "wrong"
    assert request("usb/automation", body)[0] == 400


def test_media_choice_survives_restart_password_refresh_pause_and_manual_quick(api, monkeypatch):
    request, app = api
    store = Mock()
    store.read.return_value = None
    store.write.side_effect = lambda value: setattr(store.read, "return_value", value)
    monkeypatch.setattr(UsbAutomation, "_watch", lambda self: None)
    monkeypatch.setattr("whatsapp_vault.usb_automation.attached_phones", lambda: {"phone"})
    start = Mock(return_value={"status": "running"})
    monkeypatch.setattr(app.usb_manager, "start_backup", start)
    app.usb_auto = UsbAutomation(app.usb_manager, store)
    options = dict(udid="PHONE", enabled=True, include_media=True)
    assert request("usb/automation", dict(options, action="save", password="synthetic-only"))[1]["include_media"]
    auto = app.usb_auto = UsbAutomation(app.usb_manager, store)
    assert auto.status()["include_media"] and auto.status()["enabled"]
    assert auto.remember_after_import("PHONE")("PHONE", "synthetic-refresh")
    auto.poll({"other"})
    start.assert_not_called()
    auto.poll({"phone"})
    auto.poll({"phone"})
    start.assert_called_once_with(udid="PHONE", include_media=True, incremental=True, saved_usb=True,
                                  automatic=True, backup_password="synthetic-refresh")
    assert request("usb/start", dict(udid="PHONE", use_saved=True))[0] == 200
    assert not start.call_args.kwargs["include_media"] and not start.call_args.kwargs["automatic"]
    assert auto.status()["include_media"]
    assert request("usb/automation", dict(options, action="update", include_media="true"))[0] == 400
    assert request("usb/automation", dict(options, action="update", udid="OTHER"))[0] == 400
    assert not request("usb/automation", dict(options, action="update", enabled=False))[1]["enabled"]
    auto.poll({"phone"})
    assert start.call_count == 2 and auto.status()["include_media"]
    assert request("usb/automation", dict(options, action="update", include_media=False))[0] == 200
    auto.poll({"phone"})
    assert start.call_count == 3 and not start.call_args.kwargs["include_media"]
    assert "synthetic-refresh" not in str(auto.status())
    assert not request("usb/automation", {"action": "forget"})[1]["include_media"]


def test_quick_by_default_media_only_on_explicit_request(api, monkeypatch):
    request, app = api
    start = Mock(return_value={"status": "running"})
    monkeypatch.setattr(app.usb_manager, "start_backup", start)
    assert request("usb/start", {})[0] == 200
    assert not start.call_args.kwargs["include_media"]
    assert request("usb/start", {"include_media": "false"})[0] == 400
    assert request("usb/start", {"include_media": True})[0] == 200
    assert start.call_args.kwargs["include_media"]


def test_compact_folder_follows_imports_and_privacy(api, tmp_path):
    request, app = api
    app.db.set_setting("ai_archive_enabled", "0")
    folder = tmp_path / "Compact"
    app.db.insert_message(chat_jid="1", chat_title="One", timestamp=1700000000, body="Private")
    body = dict(action="save", folder=str(folder), previous_folder="")
    assert request("sync/compact", body)[0] == 400
    body["expected_filter"] = app.db.get_sync_filter()
    code, resp = request("sync/compact", body)
    assert code == 200 and resp["compact"]["last"]["messages"] == 1
    app.db.insert_message(chat_jid="2", chat_title="Two", timestamp=1700000001, body="Keep")
    assert app._post_import_hooks()["compact"]["messages"] == 2
    assert not app.db.get_setting("sync_folder")
    code, _ = request("sync/filter", {"mode": "selected", "allowed_chat_ids": [2]})
    assert code == 200
    content = next(folder.glob("*.csv")).read_text()
    assert "Private" not in content and "Keep" in content
    code, _ = request("sync/compact", {"action": "disconnect", "previous_folder": str(folder)})
    assert code == 200 and not app.db.get_setting("compact_archive_folder")
    assert next(folder.glob("*.csv")).read_text() == content


def test_discovery_is_explicit_and_authenticated(api, monkeypatch):
    request, app = api
    discover = Mock(return_value=[{"name": "Test phone"}])
    monkeypatch.setattr(server, "discover_apple_backups", discover)
    assert request("import/apple-backups", {}, auth=False)[0] == 401
    assert not discover.called
    assert request("import/apple-backups", {}) == (200, {"backups": discover.return_value})
    discover.assert_called_once_with()
    start = Mock(return_value={"status": "running"})
    monkeypatch.setattr(app.usb_manager, "start_backup", start)
    assert request("usb/start", {"pick_chats": "true"})[0] == 400
    assert request("usb/start", {"pick_chats": True, "password": ["unsafe"]})[0] == 400
    assert not start.called
    assert request("usb/start", {"pick_chats": True, "include_media": True})[0] == 200
    assert not start.call_args.kwargs["include_media"] and start.call_args.kwargs["pick_chats"]


@pytest.mark.parametrize("where", ["headers", "body"])
def test_polling_tab_disconnect_does_not_trigger_second_response(where):
    request = Mock()
    if where == "headers":
        request.end_headers.side_effect = ConnectionResetError()
    else:
        request.wfile.write.side_effect = BrokenPipeError()
    server.VaultRequestHandler._send_json(request, {"status": "running"})
    assert request.close_connection is True
    assert request.send_response.call_count == 1


def _snapshot(folder):
    folder.mkdir(parents=True)
    with closing(sqlite3.connect(folder / "ChatStorage.sqlite")) as db:
        db.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZTEXT TEXT);
            INSERT INTO ZWACHATSESSION VALUES (1, 'team@g.us', 'Office'), (2, 'personal@g.us', 'Family');
            INSERT INTO ZWAMESSAGE VALUES (1, 1, 700000001, 'Work'), (2, 2, 700000002, 'Excluded');
        """)
    usb_sync._write_checkpoint(folder.parent, folder.name, b"database")
    return {"path": str(folder), "udid": folder.name}


def test_selection_is_private_scoped_and_never_auto_imports(api):
    request, app = api
    root = app.config.usb_staging_dir / ".pick-chats"
    first = _snapshot(root / "PHONE1")
    other = _snapshot(root / "PHONE2")
    for payload in (first, dict(first, selected_chat_jids=[]), dict(first, selected_chat_jids=[" "])):
        assert request("usb/import-staged", payload)[0] == 400
        assert request("import/local-path", payload)[0] == 400
    assert request("import/local-path", {"path": str(root / "PHONE1" / "ChatStorage.sqlite")})[0] == 400
    assert app.db.get_stats()["messages_count"] == 0
    selection = dict(first, selected_chat_jids=["team@g.us"], remember_selection=True,
                     expected_filter=app.db.get_sync_filter())
    app.db.set_sync_filter(mode="selected", allowed_chat_ids=[], name_patterns=[])
    assert request("usb/import-staged", selection)[0] == 409
    assert app.db.get_stats()["messages_count"] == 0
    selection["expected_filter"] = app.db.get_sync_filter()
    status, data = request("usb/import-staged", selection)
    assert status == 200 and data["report"]["messages_added"] == 1
    assert data["sync_filter"] == app.db.get_sync_filter()
    assert request("import/preview-ios", first)[1]["previous_selection"] == ["team@g.us"]
    assert not request("import/preview-ios", other)[1].get("previous_selection")
    assert not any(k.startswith("backup_selection.") for k in app.db.get_all_settings(redact_secrets=True))
    selection.update(remember_selection=False, expected_filter=data["sync_filter"])
    assert request("usb/import-staged", selection)[0] == 200
    assert not request("import/preview-ios", first)[1].get("previous_selection")
    assert app.db.get_stats()["messages_count"] == 1
    assert app.db.get_chat_by_jid("personal@g.us") is None


def test_hidden_or_incomplete_snapshot_cannot_be_previewed_by_path(api):
    request, app = api
    root = app.config.usb_staging_dir / ".pick-chats"
    previous = _snapshot(root / "PHONE1")
    working = _snapshot(root / ".wv-work-synthetic" / "incoming" / "PHONE1")
    assert request("import/preview-ios", working)[0] == 400
    assert request("import/preview-ios", previous)[0] == 200
    usb_sync._write_checkpoint(root, "PHONE1", b"incomplete")
    assert request("import/preview-ios", previous)[0] == 400
    assert not app.db.list_chats()


def test_local_text_only_cannot_fall_back_to_all_or_standalone(api, tmp_path):
    request, app = api
    target = tmp_path / "local"
    target.mkdir()
    body = {"path": str(target), "whatsapp_text_only": True}
    assert request("import/local-path", dict(body, selected_chat_jids=["team@g.us"]))[0] == 400
    (target / "Manifest.db").write_bytes(b"mock")
    assert request("import/local-path", body)[0] == 400
    assert request("import/local-path", dict(body, selected_chat_jids=[]))[0] == 400
    assert not app.db.list_chats()


def test_text_only_manifest_skips_unrelated_disk_probes(tmp_path, monkeypatch):
    kept = next(iter(usb_sync.CHATSTORAGE_FILE_IDS))
    (tmp_path / kept).write_bytes(b"db")
    with closing(sqlite3.connect(tmp_path / "Manifest.db")) as conn:
        conn.execute("CREATE TABLE Files (fileID, flags)")
        conn.executemany("INSERT INTO Files VALUES (?,1)", ((f"{i:040x}",) for i in range(1000)))
        conn.execute("INSERT INTO Files VALUES (?,1)", (kept,))
        conn.commit()
    is_file = Path.is_file
    probes = []

    def observed(path):
        if len(path.name) == 40:
            probes.append(path.name)
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", observed)
    assert usb_sync.bootstrap_virtual_stubs_from_manifest(tmp_path, chat_database_only=True) == 1000
    assert probes == [kept, kept]
    assert kept not in usb_sync.load_virtual_stubs(tmp_path).get(kept[:2], {})


def test_password_only_after_verified_import_and_reuse_without_auto_backup(api, monkeypatch):
    """A remembered password and a subscription to automatic transfers are independent."""
    import plistlib

    request, app = api
    store = Mock()
    store.read.return_value = None
    auto = app.usb_auto = UsbAutomation(app.usb_manager, store)
    transferred = []
    imported = []

    def transfer(target, device, media, full, password):
        transferred.append((device, media))
        folder = target / device
        folder.mkdir(exist_ok=True)
        (folder / "Manifest.db").write_bytes(b"encrypted")
        (folder / "Manifest.plist").write_bytes(plistlib.dumps({
            "IsEncrypted": True, "Lockdown": {"UniqueDeviceID": device}
        }))
        return device

    def load(db, path, **kwargs):
        if kwargs["backup_password"] != "verified-example":
            raise ValueError(usb_sync.INCORRECT_PASSPHRASE_MSG)
        imported.append(path)
        return usb_sync.ImportReport(source="ios_usb")

    monkeypatch.setattr(usb_sync, "is_pymobiledevice3_available", lambda: True)
    monkeypatch.setattr(app.usb_manager, "_run_direct_pymobiledevice3", transfer)
    monkeypatch.setattr(usb_sync, "import_itunes_backup_folder", load)
    monkeypatch.setattr(app.usb_manager, "on_import_complete", Mock(return_value={}))
    start = dict(udid="PHONE", include_media=True)
    assert request("usb/start", start)[0] == 200
    app.usb_manager._worker.join(5)
    state = app.usb_manager.get_state()
    assert state["phase"] == "awaiting_password"
    resume = dict(path=state["ready_path"], ready_session=state["log_session"], udid="PHONE",
                  expected_filter=app.db.get_sync_filter(), remember_password=True, password="verified-example")
    for invalid in (dict(ready_session="stale"), dict(path=str(app.config.usb_staging_dir)),
                    dict(udid="OTHER"), dict(remember_password="true"), dict(expected_filter={})):
        assert request("usb/import-staged", dict(resume, **invalid))[0] != 200
    assert not imported
    assert request("usb/import-staged", dict(resume, password="bad-example"))[0] == 400
    assert app.usb_manager.get_state()["phase"] == "awaiting_password"
    store.write.assert_not_called()
    assert request("usb/import-staged", resume)[0] == 200
    assert imported == [Path(state["ready_path"])] and len(transferred) == 1
    assert request("usb/import-staged", resume)[0] == 400
    store.write.assert_called_once()
    record = store.write.call_args.args[0]
    assert record == dict(udid="PHONE", enabled=False, include_media=False, password="verified-example")
    assert not auto.enabled and not auto.thread
    store.read.return_value = record
    auto = app.usb_auto = UsbAutomation(app.usb_manager, store)
    auto.poll({"phone"})
    assert len(transferred) == 1
    assert request("usb/start", {"udid": "OTHER", "use_saved": True})[0] == 400
    assert request("usb/start", {"udid": "PHONE", "use_saved": True})[0] == 200
    app.usb_manager._worker.join(5)
    assert app.usb_manager.get_state()["phase"] == "completed"
    assert len(imported) == 2 and transferred == [("PHONE", True), ("PHONE", False)]
    assert app.usb_manager.on_import_complete.call_count == 2
    for result in (auto.status(), app.usb_manager.get_state(), app.db.get_all_settings(redact_secrets=False)):
        assert "verified-example" not in str(result) and "bad-example" not in str(result)


def test_remember_does_not_override_forget_or_enable_automatic_usb(api):
    request, app = api
    store = Mock()
    store.read.return_value = None
    auto = app.usb_auto = UsbAutomation(app.usb_manager, store)
    remember = auto.remember_after_import("PHONE")
    assert not remember("OTHER", "unused")
    assert request("usb/automation", {"action": "forget"})[0] == 200
    assert not remember("PHONE", "unused")
    store.write.assert_not_called()
    for invalid in (dict(pick_chats=True), dict(remember_password=1), dict(udid=""), dict(password="")):
        body = dict(udid="PHONE", remember_password=True, password="unused")
        assert request("usb/start", dict(body, **invalid))[0] == 400
    assert not auto.enabled and not auto.device


def test_reconnection_cannot_displace_a_pending_encrypted_import(api, monkeypatch):
    _, app = api
    store = Mock()
    store.read.return_value = dict(udid="PHONE", password="test-only", enabled=True, include_media=False)
    monkeypatch.setattr(UsbAutomation, "_watch", lambda self: None)
    automatic = app.usb_auto = UsbAutomation(app.usb_manager, store)
    start = Mock()
    monkeypatch.setattr(app.usb_manager, "start_backup", start)
    for pending in ("PHONE", "OTHER"):
        app.usb_manager._state = usb_sync.USBJobState(
            udid=pending, status="completed", phase="awaiting_password", ready_path="saved", backup_saved=True
        )
        automatic.poll({"phone"})
        assert "password" in automatic.status()["notice"]
        start.assert_not_called()
        app.usb_manager._state.status = app.usb_manager._state.phase = "error"
        automatic.poll({"phone"})
        assert "Retry the saved import" in automatic.status()["notice"]
        start.assert_not_called()


def test_legacy_csv_api_review_confirmation_and_reader_preferences(api, tmp_path):
    request, app = api
    from whatsapp_vault.cloud_sync import connect_beta
    folder = tmp_path / "shared"
    folder.mkdir()
    connect_beta(app.db, str(folder))
    settings = dict(time_zone="America/Chicago", pc_name="My desk")
    assert request("reader/preferences", settings) == (200, settings)
    for bad in ("unknown", "/etc", "../other", None):
        assert request("reader/preferences", dict(settings, time_zone=bad))[0] == 400
    csv_file = tmp_path / "old.csv"
    csv_file.write_text("datetime,chat,sender,message,in reply to\n2026-01-01 13:20,Team,Me,Test upload,\n")
    args = dict(path=str(csv_file))
    status, result = request("import/legacy-csv", args)
    assert status == 200 and result["dry_run"] and result["new"] == 1
    apply = dict(args, plan=result["plan"], dry_run=False, expected_filter=result["sync_filter"])
    assert request("import/legacy-csv", apply)[0] == 400
    assert request("import/legacy-csv", dict(apply, confirm=True, plan="wrong"))[0] == 400
    assert app.db.get_stats()["messages_count"] == 0
    status, done = request("import/legacy-csv", dict(apply, confirm=True))
    assert status == 200 and done["new"] == 1
    assert next((folder / "status").glob("PC-*.json")).exists()
    assert any("Test upload" in p.read_text(encoding="utf-8") for p in (folder / "Chats").rglob("*.md"))
    assert request("import/legacy-csv", args)[1]["new"] == 0


def test_phone_reminder_is_once_a_day_only_for_a_real_local_phone_import(api, monkeypatch):
    import time
    request, app = api
    now = 1800000000
    monkeypatch.setattr(time, "time", lambda: now)
    action = "usb/backup-reminder"
    app.db.record_sync_run(source="legacy_csv", finished_at=now - 99999)
    assert not request(action, {})[1]["due"]
    app.db.record_sync_run(source="ios_usb", finished_at=now - 86400)
    assert not request(action, {})[1]["due"]
    now += 1
    app.db.record_sync_run(source="cloud_sync", finished_at=now)
    app.db.record_sync_run(source="ios_usb", finished_at=now, status="failed")
    assert request(action, {})[1]["due"]
    assert not request(action, {})[1]["due"]
    now += 86400
    assert request(action, {})[1]["due"]
    app.db.record_sync_run(source="ios_usb", finished_at=now)
    now += 86400
    assert not request(action, {})[1]["due"]
