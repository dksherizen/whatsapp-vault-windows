"""Synthetic USB phone, staging snapshots and selected-only imports. No actual devices."""

import asyncio
import hashlib
import plistlib
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import apple_backups, picker_refresh, usb_baseline
from whatsapp_vault import usb_sync as usb
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import preview_ios_chats


PHONE = "DEMO-PHONE"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
REL = "ChatStorage.sqlite"
FID = hashlib.sha1(f"{DOMAIN}-{REL}".encode()).hexdigest()


def snapshot(folder, udid, *, raw=False, text="Visible"):
    folder.mkdir(exist_ok=True, parents=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": False, "Lockdown": {"UniqueDeviceID": udid},
    }))
    (folder / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": udid.upper(), "Target Identifier": udid, "Device Name": "Synthetic iPhone",
    }))
    (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    target = folder / REL if raw else folder / FID[:2] / FID
    if not raw:
        with closing(sqlite3.connect(folder / "Manifest.db")) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS Files(fileID, domain, relativePath, flags, file)")
            conn.execute("DELETE FROM Files")
            conn.execute("INSERT INTO Files VALUES (?, ?, ?, 1, NULL)", (FID, DOMAIN, REL))
            conn.commit()
    target.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(target)) as conn:
        conn.executescript("""
            DROP TABLE IF EXISTS ZWACHATSESSION;
            DROP TABLE IF EXISTS ZWAMESSAGE;
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZTEXT TEXT);
            INSERT INTO ZWACHATSESSION VALUES (1, 'one@g.us', 'First'), (2, 'two@g.us', 'Second');
        """)
        conn.execute("INSERT INTO ZWAMESSAGE VALUES (1, 1, 700000001, ?), (2, 2, 700000002, 'Excluded')", (text,))
        conn.commit()
    return target


@pytest.fixture
def phone(tmp_path, monkeypatch):
    state = SimpleNamespace(udid=PHONE, type="USB", connected=[], transfers=[], hooks=[], released=0,
                            raw=False, error=None, swapped=False, no_write=False, no_payload=False,
                            calls=[], baseline=False, text="Visible", after_write=None)
    with closing(VaultDB(tmp_path / "vault.db")) as db:
        state.manager = usb.USBSyncManager(db, tmp_path / "usb", state.hooks.append)
        state.root = state.manager.staging_root / ".pick-chats"

        async def close():
            state.released += 1

        async def connect(serial=None, connection_type=None):
            state.connected.append((serial, connection_type))
            mux = SimpleNamespace(connection_type=state.type)
            return SimpleNamespace(udid=state.udid, service=SimpleNamespace(mux_device=mux), close=close)

        class Service:
            def __init__(self, lockdown):
                self.lockdown = lockdown

            async def backup(self, *, full, backup_directory, filter_callback, **kwargs):
                device = self.lockdown.udid
                folder = Path(backup_directory) / device
                state.transfers.append((folder, full))
                if not state.no_write:
                    assert filter_callback(SimpleNamespace(file_name=f"{device}/Snapshot/{FID[:2]}/{FID}"))
                    assert not filter_callback(SimpleNamespace(domain=DOMAIN, relative_path="ContactsV2.sqlite"))
                    target = snapshot(folder, device, raw=state.raw, text=state.text)
                    if state.no_payload:
                        target.write_bytes(b"")
                    if state.after_write:
                        state.after_write(folder, target)
                if state.swapped:
                    self.lockdown.udid = "DIFFERENT"
                if state.error:
                    raise state.error

        def seed(staging_root, target_root, udid):
            state.calls.append((staging_root, target_root, udid))
            if state.baseline:
                snapshot(target_root / udid, udid)
            return state.baseline

        monkeypatch.delenv("USBMUXD_SOCKET_ADDRESS", raising=False)
        monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", SimpleNamespace(create_using_usbmux=connect))
        monkeypatch.setitem(sys.modules, "pymobiledevice3.services.mobilebackup2",
                            SimpleNamespace(Mobilebackup2Service=Service))
        monkeypatch.setattr(usb, "is_pymobiledevice3_available", lambda: True)
        monkeypatch.setattr(usb, "detect_usb_devices", lambda *, usb_only: {"devices": [{"udid": PHONE}]})
        monkeypatch.setattr(apple_backups, "discover_apple_backups", lambda: [])
        state.real_seed = usb_baseline.prepare_baseline
        monkeypatch.setattr(usb_baseline, "prepare_baseline", seed)
        yield state


def run(phone, *, udid=PHONE, incremental=True):
    manager = phone.manager
    first = manager.start_backup(udid=udid, include_media=True, pick_chats=True, incremental=incremental)
    assert first["pick_chats"] and not first["include_media"] and first["ready_path"] == ""
    manager._worker.join(10)
    assert not manager._worker.is_alive()
    return manager.get_state()


@pytest.mark.parametrize("domain,path", [
    (DOMAIN, REL), ("AppDomain-net.whatsapp.WhatsApp", REL),
    ("AppDomain-net.whatsapp.WhatsApp", "Documents/ChatStorage.sqlite"),
])
def test_exact_database_and_wal_only(domain, path):
    for rel in (path, path + "-wal"):
        file_id = hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest()
        for entry in (
            dict(domain=domain, relative_path=rel), dict(file_id=file_id),
            dict(file_name=f"{PHONE}/{file_id[:2]}/{file_id}"),
            dict(device_name=f"/{domain}/{rel}"), dict(device_name=f"{domain}-{rel}"),
        ):
            assert usb._matches_pick_file(SimpleNamespace(**entry))
    for entry in (
        dict(domain=domain, relative_path=path + "-shm"), dict(domain=domain, relative_path="ContactsV2.sqlite"),
        dict(domain=domain, relative_path="Message/Media/ChatStorage.sqlite"),
        dict(device_name="HomeDomain-Library/AddressBook/AddressBook.sqlitedb"),
        dict(file_name=REL), dict(device_name="/private/files/" + REL), dict(file_name=f"dir/{FID}.png"),
        dict(domain="AppDomain-other", relative_path=path, file_id=FID), dict(file_name=f"{FID}/private.txt"),
        dict(device_name=f"AppDomain-other/{path}"), dict(device_name=f"{domain}/Media/{path}"),
    ):
        assert not usb._matches_pick_file(SimpleNamespace(**entry))


@pytest.mark.parametrize("raw", [False, True])
def test_pause_before_import_and_require_selected_chats(phone, raw):
    phone.raw = raw
    manager = phone.manager
    old = manager.staging_root / PHONE / PHONE
    existing = snapshot(old, PHONE)
    prior = existing.read_bytes()
    result = run(phone)
    folder = phone.root / PHONE
    assert (result["status"], result["phase"], result["percent"]) == ("completed", "choose_chats", 100)
    assert result["ready_path"] == str(folder) and result["last_report"] is None
    assert manager.is_pick_chats_path(folder / REL) and not manager.is_pick_chats_path(old)
    assert phone.connected == [(PHONE, "USB")] and phone.released == 1
    assert phone.transfers == [(folder, True)] and usb._transfer_state(phone.root, PHONE) == "database"
    assert existing.read_bytes() == prior
    assert {item["path"]: item["pick_chats"] for item in manager.list_staged_backups()} == {
        str(old): False, str(folder): True}
    assert preview_ios_chats(folder)["total_chats"] == 2
    for selection in (None, [], [""], [" "], [None], "one@g.us"):
        with pytest.raises(ValueError, match="at least one"):
            manager.import_staged_backup(path=str(folder), include_jids=selection)
    assert not phone.hooks
    assert manager.db.get_stats()["messages_count"] == 0
    report = manager.import_staged_backup(path=str(folder), include_jids=iter(["one@g.us"]))
    assert report.messages_added == 1 and "Text-only" in report.detail
    assert [c["title"] for c in manager.db.list_chats()] == ["First"]
    assert phone.hooks == [report] and manager.get_state()["ready_path"] == ""


def test_seed_after_verifying_device_and_reuse_across_automatic_and_manual_selection(phone):
    phone.baseline = True
    phone.no_write = True
    picked = run(phone, udid="")
    assert picked["phase"] == "choose_chats" and picked["udid"] == PHONE
    assert any("Reused" in msg for msg in picked["logs"])
    assert run(phone)["phase"] == "choose_chats"
    assert phone.calls == [(phone.manager.staging_root, phone.root, PHONE)]
    assert phone.transfers[0] == (phone.root / PHONE, False)
    assert_isolated_refresh(phone)
    assert phone.connected == [(PHONE, "USB")] * 2
    assert not phone.hooks


def test_existing_vault_snapshot_supplies_incremental_first_pick_without_phone_changes(phone, monkeypatch):
    monkeypatch.setattr(usb_baseline, "prepare_baseline", phone.real_seed)
    if sys.platform == "darwin":
        monkeypatch.setattr(apple_backups, "_local_drive", lambda _: True)
    old = phone.manager.staging_root / "default" / PHONE
    snapshot(old, PHONE)
    (old / "unrelated.jpg").write_bytes(b"not part of the new backup")
    phone.no_write = True
    result = run(phone)
    assert result["phase"] == "choose_chats", result
    assert phone.transfers == [(phone.root / PHONE, False)]
    assert not (phone.root / PHONE / "unrelated.jpg").exists()
    assert not phone.hooks
    report = phone.manager.import_staged_backup(path=result["ready_path"], include_jids=["two@g.us"])
    assert report.messages_added == 1
    assert [c["title"] for c in phone.manager.db.list_chats()] == ["Second"]


def contents(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def assert_selectable(phone, folder, text):
    assert preview_ios_chats(folder)["total_chats"] == 2
    report = phone.manager.import_staged_backup(path=str(folder), include_jids=["one@g.us"])
    assert report.messages_added == 1 and phone.hooks == [report]
    chat, = phone.manager.db.list_chats()
    assert chat["title"] == "First"
    assert [m["body"] for m in phone.manager.db.get_chat_messages(chat["id"])] == [text]


def assert_isolated_refresh(phone, *, full=False):
    work, requested_full = phone.transfers[-1]
    assert requested_full is full
    assert work != phone.root / PHONE and work.name == PHONE and not work.exists()


def assert_previous_preserved(phone, result, before, *, full=False):
    folder = phone.root / PHONE
    assert result["ready_path"] == "" and result["previous_path"] == str(folder)
    assert result["protected_backup"] and result["last_report"] is None and not phone.hooks
    assert phone.manager.db.get_stats()["messages_count"] == 0
    assert_isolated_refresh(phone, full=full)
    assert contents(phone.root) == before
    assert usb._transfer_state(phone.root, PHONE) == "database"
    staged, = phone.manager.list_staged_backups()
    assert staged["path"] == str(folder) and staged["pick_chats"]
    assert_selectable(phone, folder, "Visible")


def assert_incremental_retry(phone):
    phone.no_write = True  # The unchanged phone must be able to reuse the saved snapshot.
    result = run(phone)
    assert result["phase"] == "choose_chats" and result["ready_path"] == str(phone.root / PHONE)
    assert not result["previous_path"]
    assert_isolated_refresh(phone)
    assert len(phone.hooks) == 1  # Only the explicit import of the previous snapshot.


@pytest.mark.parametrize("incremental", [True, False])
def test_refresh_publishes_only_after_success_at_original_path(phone, incremental):
    folder = phone.root / PHONE
    assert run(phone)["ready_path"] == str(folder)
    before = contents(folder)
    during = []

    def observe(work, target):
        during.append((contents(folder), usb._transfer_state(phone.root, PHONE)))
        assert target.read_bytes() != before[target.relative_to(work)]

    phone.after_write = observe
    phone.text = "Latest"
    result = run(phone, incremental=incremental)
    assert during == [(before, "database")]
    assert result["phase"] == "choose_chats" and result["ready_path"] == str(folder)
    assert_isolated_refresh(phone, full=not incremental)
    assert [item["path"] for item in phone.manager.list_staged_backups()] == [str(folder)]
    assert not phone.hooks
    assert_selectable(phone, folder, "Latest")


def test_publish_failure_after_retiring_old_folder_restores_original(phone, monkeypatch):
    folder = phone.root / PHONE
    assert run(phone)["ready_path"] == str(folder)
    before = contents(phone.root)
    phone.text = "Unpublished"
    move = picker_refresh._move
    attempted = []

    def fail_publication(source, destination):
        if source == phone.transfers[-1][0] and destination == folder:
            attempted.append(not folder.exists())
            raise PermissionError("Cannot publish the incoming folder")
        move(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(picker_refresh, "_move", fail_publication)
        result = run(phone)
    assert attempted == [True] and result["status"] == "error"
    assert_previous_preserved(phone, result, before)
    assert_incremental_retry(phone)


def test_forced_full_does_not_seed_or_advertise_stale_payload(phone):
    assert run(phone, incremental=False)["status"] == "completed"
    before = contents(phone.root)
    phone.no_write = True
    result = run(phone, incremental=False)
    assert result["status"] == "error" and not phone.calls
    assert_previous_preserved(phone, result, before, full=True)
    assert_incremental_retry(phone)


def test_unrelated_phone_never_supplies_payload_and_incomplete_transfer_forces_full(phone):
    assert run(phone)["phase"] == "choose_chats"
    phone.udid = "OTHER"
    phone.no_payload = True
    result = run(phone, udid="OTHER")
    assert result["status"] == "error" and not result["ready_path"] and not result["previous_path"]
    assert [entry["udid"] for entry in phone.manager.list_staged_backups()] == [PHONE]
    phone.no_payload = False
    assert run(phone, udid="OTHER")["phase"] == "choose_chats"
    assert run(phone, udid="OTHER")["phase"] == "choose_chats"
    assert [full for _, full in phone.transfers] == [True, True, True, False]
    with pytest.raises(ValueError, match="different iPhone"):
        phone.manager.import_staged_backup(path=str(phone.root / PHONE), udid="OTHER", include_jids=["one@g.us"])


@pytest.mark.parametrize("interruption", ["disconnect", "driver_cancel", "user_cancel", "device_swap"])
def test_interrupted_refresh_preserves_previous_selection(phone, interruption):
    assert run(phone)["status"] == "completed"
    before = contents(phone.root)
    phone.text = "Unfinished"
    if interruption == "disconnect":
        phone.error = OSError("disconnect")
    elif interruption == "driver_cancel":
        phone.error = asyncio.CancelledError()
    elif interruption == "device_swap":
        phone.swapped = True
    else:
        # The driver can still report success after the user presses Cancel.
        phone.after_write = lambda *_: phone.manager.cancel()
    result = run(phone)
    assert result["status"] == ("cancelled" if interruption.endswith("_cancel") else "error")
    assert_previous_preserved(phone, result, before)
    phone.error = phone.after_write = None
    phone.swapped = False
    assert_incremental_retry(phone)


@pytest.mark.parametrize("entry,data", [
    ("Manifest.plist", b"malformed"),
    ("Manifest.db", b"malformed"),
    ("Info.plist", plistlib.dumps({"Unique Identifier": "DIFFERENT"})),
    ("Status.plist", b"malformed"),
    ("Status.plist", plistlib.dumps({"SnapshotState": "uploading"})),
    ("Status.plist", None),
    (REL, None), (REL, b""), (REL, b"invalid SQLite data"),
])
def test_invalid_refresh_does_not_replace_previous_selection(phone, entry, data):
    assert run(phone)["status"] == "completed"
    before = contents(phone.root)

    def invalidate(folder, target):
        path = target if entry == REL else folder / entry
        if data is None:
            path.unlink()
        else:
            path.write_bytes(data)

    phone.after_write = invalidate
    phone.text = "Unverified"
    result = run(phone)
    assert result["status"] == "error"
    assert_previous_preserved(phone, result, before)
    phone.after_write = None
    assert_incremental_retry(phone)


def test_swapped_or_unidentified_phones_rejected_before_seeding_and_after_transfer(phone):
    for phone.udid, phone.type in [("WRONG", "USB"), (None, "USB"), (PHONE, "Network")]:
        assert run(phone)["status"] == "error"
    assert not phone.calls and not phone.transfers
    phone.udid, phone.type, phone.swapped = PHONE, "USB", True
    assert run(phone)["status"] == "error"
    assert not phone.manager.list_staged_backups() and not phone.hooks


def test_wrong_device_in_typed_folder_never_triggers_overwrite(phone):
    existing = snapshot(phone.root / PHONE, "DIFFERENT")
    before = existing.read_bytes()
    result = run(phone)
    assert result["status"] == "error" and "different iPhone" in result["message"]
    assert not phone.transfers and not phone.calls and existing.read_bytes() == before


def test_pick_never_falls_back_to_unscoped_cli_or_implicit_callback(phone, monkeypatch):
    def fallback(*args):
        pytest.fail("Unexpected CLI fallback")

    def unsupported(self, **kwargs):
        pytest.fail("Missing explicit filter support")

    monkeypatch.setattr(phone.manager, "_run_subprocess_fallback", fallback)
    monkeypatch.setattr(sys.modules["pymobiledevice3.services.mobilebackup2"].Mobilebackup2Service, "backup", unsupported)
    result = run(phone)
    assert result["status"] == "error" and "filtering" in result["message"]
    assert not phone.calls and not phone.hooks


@pytest.mark.parametrize("failed", ["database", "wal", "metadata", "media", None])
def test_pick_checks_success_receipts_for_retained_transfers_only(phone, monkeypatch, failed):
    # Even a readable database cannot prove that all required updates arrived.
    assert run(phone)["phase"] == "choose_chats"
    before = contents(phone.root)
    callbacks = []
    wal = hashlib.sha1(f"{DOMAIN}-{REL}-wal".encode()).hexdigest()
    incoming = {"database": FID, "wal": wal, "metadata": "Manifest.db", "media": "photo.jpg"}

    class Service:
        def __init__(self, lockdown):
            self.lockdown = lockdown

        @asynccontextmanager
        async def device_link(self, directory, callback):
            def preserve(file_name, device_name):
                return file_name.endswith("/Manifest.db") or callback(
                    SimpleNamespace(file_name=file_name, device_name=device_name)
                )

            yield SimpleNamespace(root_path=directory, preserve_file=preserve,
                                  post_file_receive=lambda *pair: callbacks.append(pair))

        async def backup(self, *, full, backup_directory, filter_callback, **kwargs):
            folder = Path(backup_directory) / PHONE
            phone.transfers.append((folder, full))
            assert not full
            snapshot(folder, PHONE, text="Changed")
            async with self.device_link(backup_directory, filter_callback) as dl:
                for key, filename in incoming.items():
                    pair = (f"{PHONE}/Snapshot/{filename}", f"private-{key}")
                    assert dl.preserve_file(*pair) == (key != "media")
                    if key == failed:
                        # CODE_ERROR_REMOTE skips the receipt. A later move
                        # touching this destination is not proof of success.
                        dl.post_file_receive(pair[0], "unrelated-source")
                    else:
                        dl.post_file_receive(*pair)

    with monkeypatch.context() as patch:
        patch.setattr(sys.modules["pymobiledevice3.services.mobilebackup2"], "Mobilebackup2Service", Service)
        result = run(phone)
    assert len(callbacks) == len(incoming)
    assert "private-" not in str(result["logs"]) and FID not in str(result["logs"])
    if failed in ("database", "wal", "metadata"):
        assert result["status"] == "error" and "required backup files" in result["message"]
        assert_previous_preserved(phone, result, before)
        assert_incremental_retry(phone)
    else:
        assert result["phase"] == "choose_chats" and not phone.hooks
        assert_selectable(phone, phone.root / PHONE, "Changed")


def test_receipts_optional_on_older_drivers_and_none_callback_allowed():
    pending = set()
    link = SimpleNamespace(preserve_file=lambda *_: True)
    usb._track_pick_receipts(link, pending)
    assert link.preserve_file("target", "source") and not pending
    link.post_file_receive = None
    usb._track_pick_receipts(link, pending)
    assert link.preserve_file("target", "source") and pending
    link.post_file_receive("target", "source")
    assert not pending


def test_legacy_documents_database_and_wal_support_incremental_pick(phone, monkeypatch):
    domain = "AppDomain-net.whatsapp.WhatsApp"
    folder = phone.root / PHONE
    source = snapshot(folder, PHONE)
    for suffix in ("", "-wal"):
        rel = "Documents/ChatStorage.sqlite" + suffix
        fid = hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest()
        target = folder / fid[:2] / fid
        target.parent.mkdir(exist_ok=True)
        if suffix:
            target.write_bytes(b"test wal")
        else:
            source.rename(target)
        assert usb._matches_pick_file(SimpleNamespace(file_name=f"{PHONE}/{fid[:2]}/{fid}"))
    assert usb.has_prior_backup(phone.root, PHONE, include_media=False)
    calls = []

    def bootstrap(path, *, password, chat_database_only):
        calls.append((path, chat_database_only))
        return 0

    monkeypatch.setattr(usb, "bootstrap_virtual_stubs_from_manifest", bootstrap)
    phone.no_write = True
    assert run(phone)["phase"] == "choose_chats"
    assert phone.transfers == [(folder, False)]
    assert calls == [(folder, True), (folder, True)]


def test_password_is_only_passed_to_selected_text_import(phone, monkeypatch):
    folder = Path(run(phone)["ready_path"])
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": True, "Lockdown": {"UniqueDeviceID": PHONE},
    }))
    assert phone.manager.list_staged_backups()[0]["encrypted"]
    calls = []

    def encrypted_import(db, path, **kwargs):
        calls.append((path, kwargs))
        return usb.ImportReport(source="ios_usb")

    monkeypatch.setattr(usb, "import_itunes_backup_folder", encrypted_import)
    phone.manager.import_staged_backup(
        path=str(folder), include_jids=["one@g.us"], backup_password="synthetic-passphrase",
    )
    assert calls == [(folder, {"include_jids": ["one@g.us"], "source": "ios_usb",
                               "progress_callback": phone.manager._import_progress,
                               "backup_password": "synthetic-passphrase", "whatsapp_text_only": True})]
    assert "synthetic-passphrase" not in str(phone.manager.get_state())
