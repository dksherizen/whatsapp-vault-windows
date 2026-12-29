"""Synthetic MobileBackup2 snapshots. Run the actual importer and folder sync on connection."""
import hashlib
import json
import plistlib
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from whatsapp_vault import usb_sync as usb
from whatsapp_vault.cloud_sync import connect_beta, readable_archive_path, sync_with_shared_folder
from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB
from whatsapp_vault.server import VaultApp
from whatsapp_vault.usb_automation import UsbAutomation

DEVICE = "SAMPLE-USB"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
CHAT = "ChatStorage.sqlite"


def fid(name):
    return hashlib.sha1(f"{DOMAIN}-{name}".encode()).hexdigest()


def payload(folder, name):
    key = fid(name)
    return folder / key[:2] / key


def snapshot(folder, count, full, keep):
    folder.mkdir(parents=True, exist_ok=True)
    old = 0 if full else plistlib.loads((folder / "Status.plist").read_bytes())["generation"]
    names = [CHAT] + [f"Message/Media/photo-{n}.jpg" for n in range(1, count+1)]
    received = []
    for name in [CHAT, *names[old+1:]]:
        if not keep(SimpleNamespace(domain=DOMAIN, relative_path=name, file_id=fid(name))):
            continue
        dest = payload(folder, name)
        dest.parent.mkdir(exist_ok=True)
        if name != CHAT:
            received.append(name)
            dest.write_bytes(name.encode())
            continue
        with closing(sqlite3.connect(dest)) as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS ZWACHATSESSION(Z_PK INTEGER PRIMARY KEY,ZCONTACTJID TEXT,ZPARTNERNAME TEXT);
                INSERT OR IGNORE INTO ZWACHATSESSION VALUES(1,'room@g.us','Room');
                CREATE TABLE IF NOT EXISTS ZWAMESSAGE(Z_PK INTEGER PRIMARY KEY,ZCHATSESSION INTEGER,ZMESSAGEDATE REAL,
                    ZTEXT TEXT,ZSTANZAID TEXT,ZMESSAGETYPE INTEGER,ZMEDIAITEM INTEGER);
                CREATE TABLE IF NOT EXISTS ZWAMEDIAITEM(Z_PK INTEGER PRIMARY KEY,ZMEDIALOCALPATH TEXT);
            """)
            for n in range(1, count+1):
                c.execute("INSERT OR IGNORE INTO ZWAMEDIAITEM VALUES(?,?)", (n, names[n]))
                c.execute("INSERT OR IGNORE INTO ZWAMESSAGE VALUES(?,1,?,'',?,1,?)", (n, 700000000+n, f"entry-{n}", n))
            c.commit()
    with closing(sqlite3.connect(folder / "Manifest.db")) as c:
        c.execute("CREATE TABLE IF NOT EXISTS Files(fileID TEXT PRIMARY KEY,domain TEXT,relativePath TEXT)")
        c.executemany("INSERT OR IGNORE INTO Files VALUES(?,?,?)", [(fid(name), DOMAIN, name) for name in names])
        c.commit()
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"Lockdown": {"UniqueDeviceID": DEVICE}}))
    (folder / "Status.plist").write_bytes(plistlib.dumps({
        "SnapshotState": "finished", "IsFullBackup": full, "generation": count,
    }))
    return received


@pytest.fixture
def phone(tmp_path, monkeypatch):
    state = SimpleNamespace(count=1, transfers=[], usable=True)

    def connect(serial=None, connection_type=None):
        assert serial == DEVICE and connection_type == "USB"
        return SimpleNamespace(udid=serial, service=SimpleNamespace(mux_device=SimpleNamespace(connection_type="USB")))

    class Service:
        def __init__(self, lockdown):
            assert lockdown.udid == DEVICE

        def _has_incremental_backup_metadata(self, folder):
            return state.usable and (folder / "Manifest.db").is_file()

        async def backup(self, *, full, backup_directory, filter_callback, password, **kwargs):
            assert password == "synthetic-only"
            root = Path(backup_directory)
            received = snapshot(root / DEVICE, state.count, full, filter_callback)
            state.transfers.append((root.name, full, received))

    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", SimpleNamespace(create_using_usbmux=connect))
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.mobilebackup2", SimpleNamespace(Mobilebackup2Service=Service))
    monkeypatch.setattr(usb, "is_pymobiledevice3_available", lambda: True)
    monkeypatch.setattr("whatsapp_vault.usb_baseline.prepare_baseline", lambda *args: False)
    monkeypatch.setattr("whatsapp_vault.usb_automation.WindowsPassword.read", lambda self: None)
    monkeypatch.setattr(UsbAutomation, "_watch", lambda self: None)
    with closing(VaultApp(VaultConfig(tmp_path / "local"))) as app:
        state.app = app
        state.manager = app.usb_manager
        state.store = Mock()
        state.store.read.return_value = dict(udid=DEVICE, password="synthetic-only", enabled=True, include_media=True)
        state.auto = app.usb_auto = UsbAutomation(state.manager, state.store)
        state.root = app.usb_manager.staging_root
        state.shared = tmp_path / "shared"
        state.shared.mkdir()
        connect_beta(app.db, str(state.shared))
        yield state


def connect(phone, *, expect="completed"):
    auto = phone.auto
    auto.poll(set())
    auto.poll(set())
    auto.poll({DEVICE.lower()})
    worker = phone.manager._worker
    worker.join(10)
    result = phone.manager.get_state()
    assert not worker.is_alive() and result["status"] == expect, result
    assert result["automatic"] and "synthetic-only" not in str(result)
    auto.poll({DEVICE.lower()})
    assert phone.manager._worker is worker
    return result


def test_plug_in_catches_up_from_previous_media_index_and_sends_changes_once(phone, tmp_path):
    first = connect(phone)
    assert first["last_report"]["media_added"] == 1 and first["transfer_mode"] == "full"
    original = payload(phone.root / DEVICE / DEVICE, "Message/Media/photo-1.jpg")
    stamp = original.stat().st_mtime_ns
    with closing(VaultDB(tmp_path / "peer" / "vault.db")) as peer:
        connect_beta(peer, str(phone.shared))
        sync_with_shared_folder(peer, phone.shared)
        # The previously enabled Quick mode saw photo 2's message but skipped the file.
        phone.count = 2
        phone.auto.start_saved(DEVICE, include_media=False, incremental=True)
        phone.manager._worker.join(10)
        assert phone.manager.get_state()["last_report"]["media_added"] == 0
        sync_with_shared_folder(peer, phone.shared)
        assert peer.get_stats()["messages_count"] == 2 and peer.get_stats()["media_count"] == 1
        phone.count = 3
        second = connect(phone)
        assert second["include_media"] and second["transfer_mode"] == "incremental" and second["mode_confirmed"]
        assert second["last_report"]["messages_added"] == 1 and second["last_report"]["media_added"] == 2
        assert phone.manager.last_import_hooks["cloud_sync"]["media_pushed"] == 2
        sync_with_shared_folder(peer, phone.shared)
        for db in (phone.app.db, peer):
            stats = db.get_stats()
            assert stats["messages_count"] == stats["media_count"] == 3
            assert db.check_integrity()["ok"]
    third = connect(phone)
    assert third["last_report"]["messages_added"] == third["last_report"]["media_added"] == 0
    assert phone.manager.last_import_hooks["cloud_sync"]["media_pushed"] == 0
    assert phone.transfers == [(DEVICE, True, ["Message/Media/photo-1.jpg"]), (usb._QUICK_DIR, True, []),
                               (DEVICE, False, ["Message/Media/photo-2.jpg", "Message/Media/photo-3.jpg"]),
                               (DEVICE, False, [])]
    assert original.stat().st_mtime_ns == stamp
    pages = readable_archive_path(phone.app.db, phone.shared)
    status = json.loads((phone.shared / "status" / (pages.name + ".json")).read_bytes())
    assert status["pc_id"] == pages.name and phone.shared / status["archive_path"] == pages
    assert status["total_messages"] == 3 and status["sync_state"] == "complete"
    index = json.loads((phone.shared / status["archive_path"] / "index.json").read_bytes())
    assert index["totals"]["media_references"] == 3


@pytest.mark.parametrize("damage", ["interrupted", "wrong-device", "missing-index", "database-only"])
def test_no_silent_full_retry_over_a_damaged_or_mismatched_backup(phone, damage):
    parent = phone.root / "default"
    folder = parent / DEVICE
    snapshot(folder, 1, True, lambda _: True)
    usb._write_checkpoint(parent, DEVICE, b"media")
    if damage == "wrong-device":
        (folder / "Manifest.plist").write_bytes(plistlib.dumps({"Lockdown": {"UniqueDeviceID": "OTHER"}}))
    elif damage == "missing-index":
        (folder / "Manifest.db").unlink()
    else:
        usb._write_checkpoint(parent, DEVICE, b"incomplete" if damage == "interrupted" else b"database")
    before = {f: f.read_bytes() for f in parent.rglob("*") if f.is_file()}
    result = connect(phone, expect="error")
    assert not phone.transfers and "before a full transfer" in result["message"]
    quick = phone.root / usb._QUICK_DIR
    snapshot(quick / DEVICE, 1, True, usb._matches_pick_file)
    usb._write_checkpoint(quick, DEVICE, b"database")
    result = connect(phone)
    assert result["media_notice"] and not result["include_media"]
    assert phone.transfers == [(usb._QUICK_DIR, False, [])]
    assert {f: f.read_bytes() for f in parent.rglob("*") if f.is_file()} == before


def test_compatible_default_folder_is_used_and_provider_refusal_stops_before_writes(phone):
    parent = phone.root / "default"
    snapshot(parent / DEVICE, 1, True, lambda _: True)
    usb._write_checkpoint(parent, DEVICE, b"media")
    phone.count = 2
    phone.usable = False
    assert "before a full transfer" in connect(phone, expect="error")["message"]
    assert usb._transfer_state(parent, DEVICE) == "media" and not phone.transfers
    phone.usable = True
    connect(phone)
    assert phone.transfers == [("default", False, ["Message/Media/photo-2.jpg"])]


def test_existing_external_profile_keeps_incremental_backup(phone, tmp_path, monkeypatch):
    from whatsapp_vault import external_storage as ext
    drive = tmp_path / "ssd"
    drive.mkdir()
    monkeypatch.setattr(ext, "_volume", lambda path: "external" if path.is_relative_to(drive) else "local")
    monkeypatch.setattr(ext, "_mounts", lambda: [])
    assert connect(phone)["transfer_mode"] == "full"
    app = phone.app
    # Recreate a 2.0.10 profile whose backups have already been moved off this PC.
    token = "b" * 32
    (drive / ext.MARKER).write_text(token)
    for local in (app.config.media_dir, phone.root):
        local.rename(drive / local.name)
        local.mkdir()
    app.db.set_setting(ext.SETTING, json.dumps(dict(id=token, path=str(drive), volume="external")))
    app.db.external = app.media_store.external = ext.ExternalStorage(app.db)
    assert len(phone.manager.list_staged_backups()) == 1
    marker = app.db.external.root() / ext.MARKER
    key = marker.read_bytes()
    marker.unlink()
    phone.auto.poll(set())
    phone.auto.poll(set())
    phone.auto.poll({DEVICE.lower()})
    assert len(phone.transfers) == 1 and phone.auto.enabled
    assert not any(p.is_file() for p in phone.root.rglob("*"))
    marker.write_bytes(key)
    phone.count = 2
    phone.auto.poll({DEVICE.lower()})
    phone.manager._worker.join(10)
    result = phone.manager.get_state()
    assert result["status"] == "completed" and result["transfer_mode"] == "incremental", result
    assert phone.transfers[-1] == (DEVICE, False, ["Message/Media/photo-2.jpg"])
    assert result["last_report"]["messages_added"] == result["last_report"]["media_added"] == 1
    assert app.db.get_stats()["media_count"] == 2 and app.db.check_integrity()["ok"]
    assert phone.manager.last_import_hooks["cloud_sync"]["media_pushed"] == 1
    assert not any(p.is_file() for p in app.config.media_dir.rglob("*"))
