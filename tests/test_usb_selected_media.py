"""A synthetic, filtered second USB stream with disposable backup files."""

import asyncio
import hashlib
import plistlib
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from whatsapp_vault import usb_baseline
from whatsapp_vault import usb_sync as usb
from whatsapp_vault.db import VaultDB

PHONE = "TEST-ABCD"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
PHOTO = "Message/Media/team@g.us/private-name.jpg"
PASSWORD = "synthetic-password"


def fid(rel):
    return hashlib.sha1(f"{DOMAIN}-{rel}".encode()).hexdigest()


DB = fid("ChatStorage.sqlite")
MEDIA = fid(PHOTO)
OTHER = fid("Message/Media/other@g.us/private-name.jpg")
ADDRESSBOOK = hashlib.sha1(b"HomeDomain-Library/AddressBook/AddressBook.sqlitedb").hexdigest()


def payload(folder, file_id):
    return folder / file_id[:2] / file_id


def snapshot(folder, device=PHONE):
    folder.mkdir(parents=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": False, "Lockdown": {"UniqueDeviceID": device},
    }))
    (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    with closing(sqlite3.connect(folder / "Manifest.db")) as conn:
        conn.execute("CREATE TABLE Files(fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT)")
        conn.executemany("INSERT INTO Files VALUES (?, ?, ?)", [(DB, DOMAIN, "ChatStorage.sqlite"),
                                                              (MEDIA, DOMAIN, PHOTO)])
        conn.commit()
    db_path = payload(folder, DB)
    db_path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL,
                                     ZSTANZAID TEXT, ZMEDIAITEM INTEGER, ZMESSAGETYPE INTEGER, ZTEXT TEXT);
            CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT);
            INSERT INTO ZWACHATSESSION VALUES (1, 'team@g.us', 'Team'), (2, 'other@g.us', 'Other');
            INSERT INTO ZWAMEDIAITEM VALUES (1, 'Media/team@g.us/private-name.jpg');
            INSERT INTO ZWAMESSAGE VALUES (1, 1, 700000001, 'photo-id', 1, 1, 'Photo');
            INSERT INTO ZWAMESSAGE VALUES (2, 2, 700000002, 'other-id', NULL, 0, 'Other');
        """)


def contents(folder):
    return {file.relative_to(folder): file.read_bytes() for file in folder.rglob("*") if file.is_file()}


@pytest.fixture
def phone(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    hooks = Mock()
    db = VaultDB(root / "vault.db")
    manager = usb.USBSyncManager(db, root / "usb_staging", hooks)
    folder = manager.staging_root / ".pick-chats" / PHONE
    snapshot(folder)
    usb._write_checkpoint(folder.parent, PHONE, b"database")
    state = SimpleNamespace(
        manager=manager, folder=folder, hooks=hooks, mode="", udid=PHONE, connection="USB",
        calls=[], transfers=[], roots=[], confirmations=[], closed=0, failures=[],
    )

    async def connect(serial=None, connection_type=None):
        state.calls.append((serial, connection_type))

        async def close():
            state.closed += 1

        mux = SimpleNamespace(connection_type=state.connection)
        return SimpleNamespace(udid=state.udid, service=SimpleNamespace(mux_device=mux), close=close)

    class Service:
        def __init__(self, lockdown):
            self.lockdown = lockdown

        @asynccontextmanager
        async def device_link(self, directory, callback):
            def preserve(file_name, device_name):
                return file_name.endswith("Manifest.db") or callback(
                    SimpleNamespace(file_name=file_name, device_name=device_name)
                )

            yield SimpleNamespace(root_path=directory, preserve_file=preserve,
                                  post_file_receive=lambda *pair: state.confirmations.append(pair))

        async def backup(self, *, full, backup_directory, filter_callback, progress_callback, password):
            destination = Path(backup_directory)
            state.roots.append(destination)
            state.transfers.append((full, self.lockdown.udid))
            assert password == PASSWORD
            assert destination.parent == root and destination != manager.staging_root
            fresh = destination / PHONE
            snapshot(fresh, "WRONG" if state.mode == "wrong-metadata" else PHONE)
            async with self.device_link(destination, filter_callback) as dl:
                for file_id in ("Manifest.db", DB, MEDIA, OTHER, ADDRESSBOOK):
                    pair = (f"{PHONE}/Snapshot/{file_id[:2]}/{file_id}", f"private-{file_id}")
                    kept = dl.preserve_file(*pair)
                    assert kept == (file_id in ("Manifest.db", DB, MEDIA))
                    if state.mode != "receipt" or file_id != MEDIA:
                        dl.post_file_receive(*pair)
                    if kept and file_id == MEDIA and state.mode != "missing":
                        payload(fresh, file_id).parent.mkdir(exist_ok=True)
                        payload(fresh, file_id).write_bytes(b"" if state.mode == "empty" else b"photo")
            progress_callback(80)
            if state.mode == "changed":
                self.lockdown.udid = "WRONG"
            if state.mode == "broken-db":
                payload(fresh, DB).write_bytes(b"invalid SQLite payload")
            if state.mode == "unfinished":
                (fresh / "Status.plist").unlink()
            if state.mode == "cancel":
                manager.cancel()
            if state.mode == "disconnect":
                raise OSError(f"{PASSWORD} {PHOTO}")
            if state.mode == "cancel-exception":
                raise asyncio.CancelledError

    def unexpected(*args, **kwargs):
        state.failures.append("unexpected fallback or indexing")
        raise AssertionError

    for key in ("USBMUXD_SOCKET_ADDRESS", "PYMOBILEDEVICE3_USBMUX"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(usb, "is_pymobiledevice3_available", lambda: True)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", SimpleNamespace(create_using_usbmux=connect))
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.mobilebackup2",
                        SimpleNamespace(Mobilebackup2Service=Service))
    monkeypatch.setattr(usb_baseline, "prepare_baseline", unexpected)
    monkeypatch.setattr(usb, "bootstrap_virtual_stubs_from_manifest", unexpected)
    monkeypatch.setattr(usb, "save_virtual_stubs", unexpected)
    monkeypatch.setattr(manager, "_run_subprocess_fallback", unexpected)
    try:
        yield state
    finally:
        db.close()
    assert not state.failures
    assert not list(root.glob(".wv-selected-*"))
    assert all(not p.exists() for p in state.roots)
    hooks.assert_not_called()


def run(phone, callback):
    manager = phone.manager
    before = contents(manager.staging_root)
    initial = manager.start_selected_media(
        path=str(phone.folder), file_ids={MEDIA}, backup_password=PASSWORD, on_ready=callback
    )
    assert initial["status"] == "running" and initial["include_media"] and initial["pick_chats"]
    assert not initial["incremental"]
    manager._worker.join(5)
    assert not manager._worker.is_alive()
    result = manager.get_state()
    assert not result["ready_path"] and before == contents(manager.staging_root)
    for private in (MEDIA, DB, PHOTO, "private-", PASSWORD):
        assert private not in str(result)
    assert not list(manager.db.db_path.parent.glob(".wv-selected-*"))
    return result


def test_filter_accepts_only_exact_ids_and_consistent_metadata():
    def accepts(**fields):
        return usb._matches_selected_media(SimpleNamespace(**fields), frozenset({MEDIA}))

    assert accepts(file_id=MEDIA)
    assert accepts(file_name=f"{PHONE}/Snapshot/{MEDIA[:2]}/{MEDIA}", device_name=f"{DOMAIN}-{PHOTO}")
    assert accepts(file_name=f"{PHONE}\\{MEDIA[:2]}\\{MEDIA}")
    assert accepts(domain=DOMAIN, file_id=MEDIA, relative_path=PHOTO)
    assert accepts(file_id=DB)
    assert accepts(device_name=f"{DOMAIN}-ChatStorage.sqlite")
    assert accepts(file_name=fid("ChatStorage.sqlite-wal"))
    for fields in (
        {"file_name": MEDIA + ".jpg"}, {"file_name": MEDIA + "/image.jpg"},
        {"file_name": MEDIA.upper()}, {"file_id": MEDIA.upper()}, {"file_id": OTHER},
        {"file_id": ADDRESSBOOK}, {"file_id": MEDIA, "file_name": OTHER},
        {"file_id": DB, "file_name": MEDIA}, {"file_id": MEDIA, "domain": "HomeDomain"},
        {"file_name": MEDIA, "device_name": "HomeDomain-Library/AddressBook/AddressBook.sqlitedb"},
        {"file_name": MEDIA, "device_name": f"{DOMAIN}-Message/Media/unrelated.jpg"},
        {"file_id": MEDIA, "relative_path": "Message/Media/unrelated.jpg", "domain": DOMAIN},
        {"relative_path": PHOTO, "domain": DOMAIN}, {"device_name": f"{DOMAIN}-{PHOTO}"},
        {"file_name": "ChatStorage.sqlite"}, {"file_id": fid("ContactsV2.sqlite")},
    ):
        assert not accepts(**fields), fields


def test_private_second_pass_completes_without_replacing_text_picker(phone):
    manager = phone.manager
    assert manager.selected_media_device(phone.folder) == PHONE
    called = []

    def ready(folder):
        called.append(folder)
        assert manager.get_state()["status"] == "importing"
        assert payload(folder, MEDIA).read_bytes() == b"photo"
        assert not payload(folder, OTHER).exists()
        with pytest.raises(RuntimeError, match="still running"):
            manager.start_backup()
        return usb.ImportReport(source="ios_usb", media_added=1, detail="Imported selected photo.")

    for _ in range(2):
        result = run(phone, ready)
        assert result["status"] == result["phase"] == "completed", result
        assert result["message"] == "Imported selected photo."
        assert result["last_report"]["media_added"] == 1
        assert result["kept_files"] == 2 and result["discarded_files"] == 2
    assert len(set(called)) == 2 and phone.closed == 2
    assert phone.calls == [(PHONE, "USB")] * 2
    assert phone.transfers == [(True, PHONE)] * 2
    assert len(phone.confirmations) == 10


@pytest.mark.parametrize("mode", [
    "wrong-metadata", "changed", "receipt", "broken-db", "unfinished", "missing", "empty",
    "disconnect", "cancel", "cancel-exception",
])
def test_incomplete_or_cancelled_stream_never_imports(phone, mode):
    phone.mode = mode
    ready = Mock()
    result = run(phone, ready)
    assert result["status"] == ("cancelled" if mode.startswith("cancel") else "error")
    assert result["last_report"] is None and phone.closed == 1
    ready.assert_not_called()


@pytest.mark.parametrize("udid,connection", [("WRONG", "USB"), (None, "USB"), (PHONE, "Network")])
def test_device_or_connection_mismatch_never_transfers(phone, udid, connection):
    phone.udid, phone.connection = udid, connection
    ready = Mock()
    assert run(phone, ready)["status"] == "error"
    assert phone.closed == 1 and not phone.transfers
    ready.assert_not_called()


def test_no_fallback_if_driver_cannot_filter(phone, monkeypatch):
    def unsupported(self, **kwargs):
        phone.failures.append("unfiltered transfer")

    monkeypatch.setattr(sys.modules["pymobiledevice3.services.mobilebackup2"].Mobilebackup2Service,
                        "backup", unsupported)
    result = run(phone, Mock())
    assert result["status"] == "error" and "filtering" in result["message"]
    assert not phone.calls


@pytest.mark.parametrize("failure", [
    RuntimeError("Privacy settings changed. Review the saved selection."),
    RuntimeError("The Apple backup changed. Review the selection."),
    ValueError(usb.INCORRECT_PASSPHRASE_MSG), RuntimeError(PASSWORD + PHOTO),
])
def test_safe_callback_errors_preserved_and_private_errors_hidden(phone, failure):
    callback = Mock(side_effect=failure)
    result = run(phone, callback)
    callback.assert_called_once()
    assert result["status"] == "error"
    if PASSWORD not in str(failure):
        assert result["message"] == str(failure)


def test_invalid_selection_rejected_before_connection(phone, monkeypatch):
    manager = phone.manager
    for ids in (None, set(), [MEDIA], {MEDIA + "0"}, {MEDIA.upper()}, {MEDIA, ""}, {DB}, {ADDRESSBOOK}):
        with pytest.raises(ValueError):
            manager.start_selected_media(path=str(phone.folder), file_ids=ids, backup_password=None, on_ready=Mock())
    monkeypatch.setenv("USBMUXD_SOCKET_ADDRESS", "example.invalid:27015")
    with pytest.raises(ValueError, match="local USB"):
        manager.start_selected_media(path=str(phone.folder), file_ids={MEDIA}, backup_password=None, on_ready=Mock())
    assert not phone.calls


def test_source_must_be_finished_picker_for_verified_device(phone):
    manager = phone.manager
    for folder in (manager.staging_root, phone.folder.parent, phone.folder / "nested", manager.db.db_path.parent):
        with pytest.raises(ValueError):
            manager.selected_media_device(folder)
    for state in (b"incomplete", b"media"):
        usb._write_checkpoint(phone.folder.parent, PHONE, state)
        with pytest.raises(ValueError):
            manager.selected_media_device(phone.folder)
    usb._write_checkpoint(phone.folder.parent, PHONE, b"database")
    (phone.folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    with pytest.raises(ValueError):
        manager.selected_media_device(phone.folder)
    assert not phone.calls


def test_attachment_pass_enriches_already_imported_text_without_other_chats(phone):
    from whatsapp_vault.media_selection import plan_selected_media

    manager = phone.manager
    picked = frozenset({"team@g.us"})
    first = usb.import_itunes_backup_folder(
        manager.db, phone.folder, include_jids=picked, whatsapp_text_only=True, source="ios_usb",
    )
    assert first.messages_added == 1 and first.media_added == 0
    plan = plan_selected_media(phone.folder, picked, frozenset({"photos"}), usb=True, password=None)
    assert set(plan.sizes) == {MEDIA}

    def import_ready(folder):
        plan.check_source()
        return usb.import_itunes_backup_folder(
            manager.db, folder, include_jids=picked, selected_media=plan.selected, source="ios_usb"
        )

    result = run(phone, import_ready)
    assert result["status"] == "completed", result
    report = result["last_report"]
    assert report["messages_added"] == 0 and report["messages_skipped"] == 1
    assert report["media_added"] == 1
    chat, = manager.db.list_chats()
    assert chat["jid"] == "team@g.us"
    photo, = manager.db.get_chat_messages(chat["id"])
    assert photo["media_sha256"] == hashlib.sha256(b"photo").hexdigest()


def test_picker_identity_accepts_large_driver_inventory_but_not_conflicting_ids(phone):
    info = phone.folder / "Info.plist"
    info.write_bytes(plistlib.dumps({
        "Unique Identifier": PHONE.lower(), "Applications": {"demo": b"x" * (8 * 1024 * 1024)},
    }, fmt=plistlib.FMT_BINARY))
    assert phone.manager.selected_media_device(phone.folder) == PHONE
    info.write_bytes(plistlib.dumps({"Unique Identifier": PHONE, "Target Identifier": "OTHER"}))
    with pytest.raises(ValueError):
        phone.manager.selected_media_device(phone.folder)


def test_no_connection_if_driver_cannot_enforce_usb(phone, monkeypatch):
    def unsupported(serial=None):
        phone.failures.append("unrestricted transport")

    monkeypatch.setattr(sys.modules["pymobiledevice3.lockdown"], "create_using_usbmux", unsupported)
    assert run(phone, Mock())["status"] == "error"
    assert not phone.calls
