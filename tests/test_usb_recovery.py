"""Synthetic USB transfers. No physical devices or live Apple services."""

import asyncio
import os
import plistlib
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import usb_sync as usb
from whatsapp_vault.db import VaultDB


@pytest.fixture
def manager(tmp_path):
    db = VaultDB(tmp_path / "vault.db")
    try:
        yield usb.USBSyncManager(db, tmp_path / "staging")
    finally:
        db.close()


def stage(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"Lockdown": {"UniqueDeviceID": name}}))
    (folder / "ChatStorage.sqlite").write_bytes(name.encode())


@pytest.fixture
def phone(monkeypatch):
    state = SimpleNamespace(udid="Z-PHONE", transfers=[], imports=[], error=None)

    class Service:
        def __init__(self, lockdown):
            self.udid = lockdown.udid

        async def backup(self, *, full, backup_directory, filter_callback, **kwargs):
            state.transfers.append(full)
            stage(Path(backup_directory) / self.udid, self.udid)
            if state.error:
                raise state.error

    def import_file(db, path, **kwargs):
        state.imports.append(path.read_text())
        return usb.ImportReport(source="ios_usb")

    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", SimpleNamespace(
        create_using_usbmux=lambda serial=None: SimpleNamespace(udid=state.udid)))
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.mobilebackup2",
                        SimpleNamespace(Mobilebackup2Service=Service))
    monkeypatch.setattr(usb, "is_pymobiledevice3_available", lambda: True)
    monkeypatch.setattr(usb, "detect_usb_devices", lambda: {"devices": []})
    monkeypatch.setattr(usb, "import_chatstorage_sqlite", import_file)
    return state


def run(manager, requested="", media=True):
    directory = manager.staging_root / (requested or "default")
    directory.mkdir(exist_ok=True)
    manager._state = usb.USBJobState(status="running")
    manager._run_worker(directory, requested, media, True, None)
    return manager.get_state()


@pytest.mark.parametrize("connection", ["USB", "Network", None])
def test_saved_password_requires_physical_usb(manager, phone, monkeypatch, connection):
    def connect(serial=None, connection_type=None):
        assert serial == phone.udid and connection_type == "USB"
        mux = SimpleNamespace(connection_type=connection)
        return SimpleNamespace(udid=serial, service=SimpleNamespace(mux_device=mux))

    monkeypatch.setattr(sys.modules["pymobiledevice3.lockdown"], "create_using_usbmux", connect)
    manager.start_backup(udid=phone.udid, backup_password="synthetic", saved_usb=True)
    manager._worker.join(5)
    state = manager.get_state()
    assert "synthetic" not in str(state)
    if connection == "USB":
        assert state["status"] == "completed" and phone.imports == [phone.udid]
    else:
        assert state["status"] == "error" and not phone.transfers


def test_saved_password_no_cli_fallback(manager, phone, monkeypatch):
    monkeypatch.setattr(manager, "_run_subprocess_fallback", lambda *a: pytest.fail("CLI fallback"))
    manager.start_backup(udid=phone.udid, backup_password="synthetic", saved_usb=True)
    manager._worker.join(5)
    assert manager.get_state()["status"] == "error"
    assert not phone.transfers


def test_saved_password_waits_for_unlock_before_connecting(manager, phone, monkeypatch):
    class PasswordRequiredError(Exception):
        pass

    waits = []

    async def connect(serial=None, connection_type=None):
        if not waits:
            raise PasswordRequiredError()
        mux = SimpleNamespace(connection_type=connection_type)
        return SimpleNamespace(udid=serial, service=SimpleNamespace(mux_device=mux))

    monkeypatch.setattr(manager, "_wait_for_unlock", lambda: waits.append(1))
    monkeypatch.setattr(sys.modules["pymobiledevice3.lockdown"], "create_using_usbmux", connect)
    manager.start_backup(udid=phone.udid, backup_password="synthetic", saved_usb=True)
    manager._worker.join(5)
    assert waits == [1] and phone.imports == [phone.udid]


def test_auto_transfer_uses_connected_phone_only(manager, phone):
    root = manager.staging_root / "default"
    stage(root / "A-PHONE", "A-PHONE")
    assert not usb.has_prior_backup(root, phone.udid)
    result = run(manager)
    assert result["status"] == "completed", result
    assert phone.transfers == [True]
    assert phone.imports == ["Z-PHONE"]
    assert result["udid"] == "Z-PHONE"
    assert run(manager)["status"] == "completed"
    assert phone.transfers == [True, False]
    assert phone.imports == ["Z-PHONE", "Z-PHONE"]
    with pytest.raises(ValueError):
        manager.import_staged_backup(path=str(root / "A-PHONE"), udid="Z-PHONE")
    with pytest.raises(ValueError):
        manager.import_staged_backup(path=str(root))
    assert phone.imports == ["Z-PHONE", "Z-PHONE"]


def test_quick_and_media_backups_keep_independent_checkpoints(manager, phone, monkeypatch):
    monkeypatch.setattr("whatsapp_vault.usb_baseline.prepare_baseline", lambda *args: False)

    def backup(**options):
        state = manager.start_backup(udid=phone.udid, **options)
        manager._worker.join(5)
        assert manager.get_state()["status"] == "completed"
        return state

    assert backup(include_media=True)["include_media"]
    media = manager.staging_root / phone.udid
    original = media / phone.udid / "photo.jpg"
    original.write_bytes(b"original")
    assert not backup()["include_media"]
    quick = manager.staging_root / usb._QUICK_DIR
    assert usb._transfer_state(quick, phone.udid) == "database"
    assert usb._transfer_state(media, phone.udid) == "media"
    assert {item["quick"] for item in manager.list_staged_backups()} == {False, True}
    backup(include_media=True)
    backup()
    assert phone.transfers == [True, True, False, False]
    assert original.read_bytes() == b"original"
    assert not (quick / phone.udid / original.name).exists()


def test_reported_device_mismatch_stops_before_backup(manager, phone):
    state = run(manager, "A-PHONE")
    assert state["status"] == "error"
    assert not phone.transfers and not phone.imports


@pytest.mark.parametrize("invalid", ["..", "../phone", "C:\\phone", "/absolute", "a/b", "phone:abc"])
def test_invalid_device_component_rejected_before_staging(manager, phone, invalid):
    with pytest.raises(ValueError):
        manager.start_backup(udid=invalid)
    assert not list(manager.staging_root.iterdir())


@pytest.mark.parametrize("error", [OSError("cable disconnected"), asyncio.CancelledError()])
def test_interrupted_transfer_forces_next_pass_full_then_recovers(manager, phone, error):
    assert run(manager)["status"] == "completed"
    phone.error = error
    assert run(manager)["status"] in ("error", "cancelled")
    assert not manager.list_staged_backups()
    assert phone.imports == ["Z-PHONE"]
    phone.error = None
    assert run(manager)["status"] == "completed"
    assert run(manager)["status"] == "completed"
    assert phone.transfers == [True, False, True, False]
    assert len(manager.list_staged_backups()) == 1


def completed_mobile_backup(manager, name, device):
    root = manager.staging_root / name
    folder = root / device
    stage(folder, device)
    (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished", "IsFullBackup": True}))
    (folder / "Manifest.db").write_bytes(b"manifest")
    (folder / "Info.plist").write_bytes(plistlib.dumps({}))
    usb._write_checkpoint(root, device, b"media")
    return folder


@pytest.mark.parametrize("operation", [
    "DLMessageDownloadFiles", "DLMessageUploadFiles", "DLMessageRemoveItems",
    "DLMessageMoveItems", "DLMessageCopyItem", "DLMessageCreateDirectory", "unknown",
])
def test_disconnect_preserves_only_read_only_incremental_attempts(manager, phone, monkeypatch, operation):
    older = completed_mobile_backup(manager, phone.udid, phone.udid)
    latest = completed_mobile_backup(manager, "default", phone.udid)
    os.utime(older / "Status.plist", (100, 100))
    os.utime(older / "Manifest.plist", (2000000000, 2000000000))
    observed = []

    class Service:
        def __init__(self, lockdown):
            pass

        @staticmethod
        def _has_incremental_backup_metadata(folder):
            return (folder / "Manifest.db").is_file()

        @asynccontextmanager
        async def device_link(self, root):
            async def receive(message):
                observed.append(usb._transfer_state(root, phone.udid))
                raise OSError("disconnected")

            handlers = {"DLMessageUploadFiles": receive, operation: receive}
            yield SimpleNamespace(root_path=root, _dl_handlers=handlers, download_files=receive,
                                  remove_items=receive, move_items=receive, copy_item=receive)

        async def backup(self, *, full, backup_directory, filter_callback, **kwargs):
            root = Path(backup_directory)
            assert not full and root == latest.parent
            async with self.device_link(root) as dl:
                await dl._dl_handlers[operation]([operation, {}, 0, 0])

    monkeypatch.setattr(sys.modules["pymobiledevice3.services.mobilebackup2"], "Mobilebackup2Service", Service)
    assert run(manager, phone.udid)["status"] == "error"
    read_only = operation == "DLMessageDownloadFiles"
    assert observed == ["media" if read_only else "incomplete"]
    assert usb.has_prior_backup(latest.parent, phone.udid) is read_only
    assert manager._incremental_root(older.parent, phone.udid, True) == (
        latest.parent if read_only else older.parent
    )


@pytest.mark.parametrize("full", [True, False])
def test_phone_confirms_actual_mode_only_from_new_status(manager, phone, full):
    folder = completed_mobile_backup(manager, "default", phone.udid)
    assert not manager._begin_transfer(folder.parent, phone.udid, True, False)
    manager._observe_backup_mode(folder)
    status = folder / "Status.plist"
    status.write_bytes(b"partial")
    manager._observe_backup_mode(folder)
    assert not manager.get_state()["mode_confirmed"]
    assert manager.get_state()["transfer_mode"] == "incremental"
    for phase in ("uploading", "moving"):
        status.write_bytes(plistlib.dumps({"SnapshotState": phase, "IsFullBackup": True}))
        manager._observe_backup_mode(folder)
        assert not manager.get_state()["mode_confirmed"]
        assert manager.get_state()["transfer_mode"] == "incremental"
    status.write_bytes(plistlib.dumps({"SnapshotState": "finished", "IsFullBackup": full, "UUID": "new"}))
    manager._observe_backup_mode(folder)
    state = manager.get_state()
    assert state["mode_confirmed"]
    assert state["transfer_mode"] == ("full" if full else "incremental")
    assert bool(state["full_reason"]) == full
    manager._observe_backup_mode(folder)
    assert manager.get_state()["logs"] == state["logs"]


def test_enabling_media_after_database_only_requires_full_transfer(manager, phone):
    for media in (False, False, True, True):
        assert run(manager, media=media)["status"] == "completed"
    assert phone.transfers == [True, False, True, False]


def test_incomplete_snapshot_and_empty_payload_are_not_ready(manager):
    root = manager.staging_root / "default"
    folder = root / "A-PHONE"
    stage(folder, "A-PHONE")
    status = folder / "Status.plist"
    for raw in (b"partial", b"<?xml version='1.0'?><plist>", plistlib.dumps({"SnapshotState": "uploading"})):
        status.write_bytes(raw)
        assert not usb.has_prior_backup(root, "A-PHONE")
        assert manager.list_staged_backups() == []
    status.write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    assert usb.has_prior_backup(root, "A-PHONE")
    (folder / "ChatStorage.sqlite").write_bytes(b"")
    assert not usb.has_prior_backup(root, "A-PHONE")
    assert manager.list_staged_backups() == []


def test_cancel_does_not_allow_overlap_while_transfer_is_stopping(manager, phone, monkeypatch):
    started, release = threading.Event(), threading.Event()
    worker = []

    def delayed(*args):
        worker.append(threading.current_thread())
        started.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", delayed)
    manager.start_backup(udid=phone.udid)
    try:
        assert started.wait(timeout=5)
        manager.cancel()
        with pytest.raises(RuntimeError):
            manager.start_backup(udid=phone.udid)
        with pytest.raises(RuntimeError):
            manager.import_staged_backup(udid=phone.udid)
    finally:
        release.set()
        worker[0].join(timeout=5)
    assert manager.get_state()["status"] == "cancelled"
    assert not phone.imports


def test_unknown_auto_selection_with_two_phones_stops_before_any_transfer(manager, phone, monkeypatch):
    monkeypatch.setattr(usb, "detect_usb_devices", lambda: {
        "devices": [{"udid": phone.udid}, {"udid": "OTHER"}],
    })
    state = run(manager)
    assert state["status"] == "error" and "Multiple iPhones" in state["message"]
    assert not phone.transfers and not phone.imports
    assert run(manager, phone.udid)["status"] == "completed"


def test_cli_fallback_is_pinned_to_detected_device_and_retries_after_error(manager, phone, monkeypatch):
    def unavailable(*args):
        raise usb._DirectAPIUnavailable("synthetic fallback")

    def cli(target, udid, include_media, full, pw):
        assert udid == phone.udid
        phone.transfers.append(full)
        stage(target / udid, udid)
        if phone.error:
            raise phone.error

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", unavailable)
    monkeypatch.setattr(manager, "_run_subprocess_fallback", cli)
    assert run(manager)["status"] == "error"
    assert phone.transfers == []
    monkeypatch.setattr(usb, "detect_usb_devices", lambda: {"devices": [{"udid": phone.udid}]})
    stage(manager.staging_root / "default" / "OTHER", "OTHER")
    phone.error = OSError("interrupted")
    assert run(manager)["status"] == "error"
    assert [s["udid"] for s in manager.list_staged_backups()] == ["OTHER"]
    phone.error = None
    assert run(manager)["status"] == "completed"
    assert run(manager)["status"] == "completed"
    assert phone.transfers == [True, True, False]
    assert phone.imports == [phone.udid, phone.udid]


def test_finished_transfer_survives_import_failure(manager, phone, monkeypatch):
    def failed(*args, **kwargs):
        raise ValueError("Password required")

    with monkeypatch.context() as patch:
        patch.setattr(usb, "import_chatstorage_sqlite", failed)
        assert run(manager)["status"] == "error"
    staged = manager.list_staged_backups()
    assert len(staged) == 1
    manager.import_staged_backup(path=staged[0]["path"], udid=phone.udid)
    assert phone.imports == [phone.udid]
    assert phone.transfers == [True]


def test_flat_cli_backup_with_interrupted_writes_is_not_ready(manager, phone, monkeypatch):
    def unavailable(*args):
        raise usb._DirectAPIUnavailable("synthetic fallback")

    def cli(target, udid, *args):
        stage(target, udid)
        raise OSError("interrupted")

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", unavailable)
    monkeypatch.setattr(manager, "_run_subprocess_fallback", cli)
    assert run(manager, phone.udid)["status"] == "error"
    assert not manager.list_staged_backups()
    with pytest.raises(FileNotFoundError):
        manager.import_staged_backup(path=str(manager.staging_root / phone.udid))
    assert not phone.imports


def test_transfer_cannot_fall_back_to_another_phone_with_no_matching_output(manager, phone, monkeypatch):
    root = manager.staging_root / "default"
    stage(root / "A-PHONE", "A-PHONE")
    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", lambda *args: phone.udid)
    assert run(manager)["status"] == "error"
    assert not phone.imports


def test_stale_metadata_in_selected_folder_blocks_incremental_and_import(manager, phone):
    root = manager.staging_root / "default"
    stage(root / phone.udid, "OTHER")
    assert not usb.has_prior_backup(root, phone.udid)
    with pytest.raises(ValueError, match="different iPhone"):
        manager.import_staged_backup(path=str(root / phone.udid), udid=phone.udid)
    assert not phone.imports


def test_cancelled_before_cli_launch_never_starts_process(manager, phone, monkeypatch):
    monkeypatch.setattr(usb, "pymobiledevice3_executable", lambda: "synthetic-cli")
    monkeypatch.setattr(usb.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("Unexpected launch"))
    manager._cancel_event.set()
    with pytest.raises(asyncio.CancelledError):
        manager._run_subprocess_fallback(manager.staging_root, phone.udid, True, True, None)


@pytest.mark.parametrize("nested", [True, False])
def test_stale_metadata_cannot_hide_interruption(manager, phone, nested):
    root = manager.staging_root / ("default" if nested else phone.udid)
    folder = root / phone.udid if nested else root
    stage(folder, "OTHER")
    manager._begin_transfer(root, phone.udid, True, False)
    assert manager.list_staged_backups() == []
    with pytest.raises(FileNotFoundError):
        manager.import_staged_backup(path=str(folder))
    assert not phone.imports


def test_connection_that_cannot_accept_or_confirm_device_id_is_rejected(manager, phone, monkeypatch):
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", SimpleNamespace(
        create_using_usbmux=lambda: SimpleNamespace(udid=None)))
    state = run(manager, phone.udid)
    assert state["status"] == "error" and "identify" in state["message"]
    assert not phone.transfers and not phone.imports


@pytest.mark.parametrize("explicit_first", [False, True])
def test_reuse_same_phone_between_auto_and_explicit(manager, phone, explicit_first):
    first, second = (phone.udid, "") if explicit_first else ("", phone.udid)
    assert run(manager, first)["transfer_mode"] == "full"
    result = run(manager, second)
    assert result["transfer_mode"] == "incremental"
    assert result["status"] == "completed" and result["backup_saved"]
    assert phone.transfers == [True, False]
    assert len(manager.list_staged_backups()) == 1


def test_incompatible_media_baseline_is_not_reused(manager, phone):
    assert run(manager, media=False)["status"] == "completed"
    assert run(manager, phone.udid)["transfer_mode"] == "full"
    assert run(manager)["transfer_mode"] == "incremental"
    assert phone.transfers == [True, True, False]


def test_encrypted_transfer_without_password_is_saved(manager, phone, monkeypatch):
    def transfer(target, device, *args):
        folder = target / device
        stage(folder, device)
        (folder / "Manifest.db").write_bytes(b"encrypted")
        return device

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", transfer)
    monkeypatch.setattr(usb, "is_ios_backup_encrypted", lambda folder: True)
    state = run(manager, phone.udid)
    assert (state["status"], state["phase"], state["percent"]) == ("completed", "awaiting_password", 100)
    assert state["backup_saved"] and Path(state["ready_path"]).is_dir()
    assert not phone.imports


def test_device_link_reports_move_counts_and_preserves_callback(manager, tmp_path):
    calls = []
    states = []

    async def move(message):
        for src, dst in message[1].items():
            dl.post_file_receive(dst, src)

    def progress(*args):
        manager._phase(*args)
        states.append(manager.get_state())

    def receive(dst, src):
        calls.append((dst, src))

    dl = SimpleNamespace(root_path=tmp_path, move_items=move, post_file_receive=receive, _dl_handlers={})
    usb.attach_virtual_stubs_to_device_link(dl, "PHONE", {}, progress)
    items = {f"PHONE/Snapshot/{i}": f"PHONE/{i}" for i in range(200)}
    asyncio.run(dl._dl_handlers["DLMessageMoveItems"](["DLMessageMoveItems", items]))
    assert len(calls) == 200 and dl.post_file_receive is receive
    assert any(s["phase"] == "moving" and s["percent"] == 50 for s in states)
    assert states[-1]["phase"] == "finalizing"


def test_import_totals_cannot_replace_incremental_usb_counts(manager, phone, monkeypatch):
    def transfer(target, device, *args):
        stage(target / device, device)
        manager._state.kept_bytes = 512
        manager._state.discarded_files = 4
        return device

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", transfer)
    monkeypatch.setattr(usb, "import_chatstorage_sqlite", lambda *args, **kwargs: usb.ImportReport(
        source="ios_usb", discarded_files=125000, kept_bytes=10000000
    ))
    result = run(manager, phone.udid)
    assert result["status"] == "completed"
    assert result["last_report"]["discarded_files"] == 125000
    assert result["kept_bytes"] == 512 and result["discarded_files"] == 4
    assert "Skipped: 4" in result["diagnostic_log"]


def test_shareable_log_keeps_timings_without_private_driver_details(manager):
    job = manager._state = usb.USBJobState(
        status="running", started_at=100, udid="private-id", ready_path="private-path",
        transfer_mode="incremental", last_report={"detail": "private-text"},
    )
    manager._phase("comparing", "private-message")
    job.milestones["comparing"] = 125
    for _ in range(90):
        manager._append_log_unlocked("private-file.jpg")
    manager._phase("streaming", "private-text")
    job.milestones["streaming"] = 346
    manager._phase("sending_index", "private-index")
    manager._phase("comparing", "private-message")
    assert job.phase == "finalizing"
    job.finished_at = 401
    job.status = job.phase = "error"
    job.failure_stage = "opening"
    report = manager.get_state()["diagnostic_log"]
    assert "private" not in report
    assert "After index to first files: 221s" in report
    assert "Stopped during: Opening saved backup" in report
    assert "+25s  Index sent" in report and "+301s  Error" in report


def test_index_exchange_is_not_incoming_file_progress(manager, phone, monkeypatch):
    observed = []

    async def download(message):
        observed.append(manager.get_state()["phase"])

    dl = SimpleNamespace(root_path=manager.staging_root, download_files=download,
                         _dl_handlers={"DLMessageDownloadFiles": download})
    usb.attach_virtual_stubs_to_device_link(dl, phone.udid, {}, manager._phase)
    asyncio.run(dl._dl_handlers["DLMessageDownloadFiles"](["DLMessageDownloadFiles", ["PHONE/Manifest.db"]]))
    assert observed == ["sending_index"]
    assert manager.get_state()["phase"] == "comparing"
    sent = manager.get_state()["index_sent_at"]
    asyncio.run(dl._dl_handlers["DLMessageDownloadFiles"](["DLMessageDownloadFiles", ["PHONE/Info.plist"]]))
    assert manager.get_state()["phase"] == "comparing"
    assert manager.get_state()["index_sent_at"] == sent
    assert manager.get_state()["activity_age"] < 5

    class Service:
        def __init__(self, lockdown):
            pass

        async def backup(self, *, backup_directory, progress_callback, filter_callback, **kwargs):
            progress_callback(0)
            assert manager.get_state()["phase"] == "waiting_device"
            filter_callback(SimpleNamespace(file_name="item", device_name="item"))
            assert manager.get_state()["phase"] == "streaming"
            stage(Path(backup_directory) / phone.udid, phone.udid)

    monkeypatch.setattr(sys.modules["pymobiledevice3.services.mobilebackup2"], "Mobilebackup2Service", Service)
    assert run(manager)["status"] == "completed"


def test_session_list_cache_and_phone_waits(manager, tmp_path):
    async def respond(*args, **kwargs):
        pass

    dl = SimpleNamespace(root_path=tmp_path, status_response=respond, _dl_handlers={},
                         preserve_file=lambda *args: True, cleanup_discarded_files=lambda: None)
    usb.attach_virtual_stubs_to_device_link(dl, "PHONE", {}, manager._phase, manager._usb_timing)
    dl.cleanup_discarded_files()
    job = manager._state
    assert "finalizing" not in job.milestones
    job.status = "running"
    manager._phase("comparing", "sent")
    manager._usb_timing("wait", 3)
    listing = dl._dl_handlers["DLContentsOfDirectory"]
    for _ in range(2):
        asyncio.run(listing(["DLContentsOfDirectory", "PHONE/ab"]))
    assert job.list_hits == 1
    dl.preserve_file("PHONE/ab/file", "file")
    asyncio.run(listing(["DLContentsOfDirectory", "PHONE/ab"]))
    assert job.list_hits == 1
    manager._phase("streaming", "files")
    manager._phase("sending_index", "return")
    manager._phase("comparing", "returned")
    manager._usb_timing("wait", 7)
    log = manager.get_state()["diagnostic_log"]
    assert "during comparison: 3.00s" in log and "After index return: 7.00s" in log
    assert log.index("Index sent") < log.index("Index returned")


def test_full_log_incremental_poll_and_new_session(manager):
    for number in range(250):
        manager._append_log_unlocked(f"event {number} " + "x" * 280)
    first = manager.get_state()
    assert len(first["logs"]) == 250
    assert first["logs"][0].endswith("event 0 " + "x" * 280)
    manager._append_log_unlocked("new entry")
    delta = manager.get_state(first["log_session"], 250)
    assert delta["log_from"] == 250 and len(delta["logs"]) == 1
    assert first["logs"] + delta["logs"] == manager.get_state()["logs"]
    assert manager.get_state(first["log_session"], 251)["logs"] == []
    manager._state = usb.USBJobState(status="importing")
    manager._import_progress(5, 23, 1)
    new = manager.get_state(first["log_session"], 251)
    assert new["log_from"] == 0 and len(new["logs"]) == 1
    assert new["stage_label"] == "Importing messages" and new["percent"] == 21.7


def test_fast_discovery_after_restart_and_interrupted_update(manager, monkeypatch):
    folder = completed_mobile_backup(manager, "default", "PHONE")
    other = completed_mobile_backup(manager, "OTHER", "OTHER")
    usb._write_checkpoint(other.parent, "OTHER", b"incomplete")
    reopened = usb.USBSyncManager(manager.db, manager.staging_root)
    monkeypatch.setattr(usb, "_scan_staging_disk", lambda *_: pytest.fail("unnecessary media scan"))
    summary = {}
    entry, = reopened.list_staged_backups(summary=summary)
    assert entry["path"] == str(folder) and summary == {"incomplete": 1}
    assert (other / "Manifest.db").read_bytes() == b"manifest"


def test_ready_import_retry_keeps_log_and_never_restarts_usb(manager, phone, monkeypatch):
    folder = completed_mobile_backup(manager, "default", phone.udid)
    manager._state = usb.USBJobState(status="completed", phase="awaiting_password",
                                    ready_path=str(folder), backup_saved=True)
    manager._append_log_unlocked("Transfer saved")
    first = manager.get_state()

    def load(db, path, **kwargs):
        assert path == folder
        if kwargs["backup_password"] != "test-only":
            raise ValueError("Check password")
        return usb.ImportReport(source="ios_usb")

    monkeypatch.setattr(usb, "import_itunes_backup_folder", load)
    with pytest.raises(ValueError, match="Check password"):
        manager.import_staged_backup(path=str(folder), backup_password="bad-test-input")
    failed = manager.get_state()
    assert failed["ready_path"] == str(folder) and failed["backup_saved"]
    manager.import_staged_backup(path=failed["ready_path"], backup_password="test-only")
    done = manager.get_state()
    assert done["status"] == "completed" and not done["ready_path"]
    assert done["log_session"] == first["log_session"]
    assert done["logs"][0] == first["logs"][0] and len(done["logs"]) > len(failed["logs"])
    assert "test-only" not in str(done) and "bad-test-input" not in str(done)
    assert not phone.transfers and (folder / "Manifest.db").read_bytes() == b"manifest"


@pytest.mark.parametrize("media", [False, True])
@pytest.mark.parametrize("outcome", ["success", "wrong", "store_failure", "one_time"])
def test_standard_encrypted_backup_continues_without_an_import_click(manager, phone, monkeypatch, media, outcome):
    saved = []
    calls = []

    def transfer(root, device, with_media, full, password):
        assert with_media == media
        stage(root / device, device)
        (root / device / "Manifest.db").write_bytes(b"encrypted")
        return device

    def load(db, path, **kwargs):
        assert kwargs["whatsapp_text_only"] == (not media)
        assert kwargs["backup_password"] == "example-password"
        if outcome == "wrong":
            raise ValueError(usb.INCORRECT_PASSPHRASE_MSG)
        calls.append("import")
        return usb.ImportReport(source="ios_usb")

    def remember(device, password):
        assert calls == ["import"]
        if outcome == "store_failure":
            raise OSError(password)
        saved.append((device, password))
        return True

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", transfer)
    monkeypatch.setattr(usb, "is_ios_backup_encrypted", lambda folder: True)
    monkeypatch.setattr(usb, "import_itunes_backup_folder", load)
    manager.on_import_complete = lambda report: calls.append("archive and sync")
    manager.start_backup(udid=phone.udid, include_media=media, backup_password="example-password",
                         remember_verified=remember if outcome != "one_time" else None)
    manager._worker.join(5)
    result = manager.get_state()
    assert "example-password" not in str(result)
    assert saved == ([(phone.udid, "example-password")] if outcome == "success" else [])
    if outcome == "wrong":
        assert result["phase"] == "awaiting_password" and result["ready_path"] and not calls
    else:
        assert result["phase"] == "completed" and not result["ready_path"]
        assert calls == ["import", "archive and sync"]
        if outcome == "store_failure":
            assert "not saved" in result["credential_notice"]


def test_backup_password_cannot_be_echoed_into_copyable_log(manager, phone, monkeypatch):
    def transfer(root, device, with_media, full, password):
        raise RuntimeError("Synthetic provider error " + password)

    monkeypatch.setattr(manager, "_run_direct_pymobiledevice3", transfer)
    manager.start_backup(udid=phone.udid, backup_password="synthetic-secret")
    manager._worker.join(5)
    result = manager.get_state()
    assert result["status"] == "error" and "synthetic-secret" not in str(result)
