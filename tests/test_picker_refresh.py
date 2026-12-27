"""Exercise recovery across real process exits using only temporary synthetic snapshots."""

import asyncio
import json
import plistlib
import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from whatsapp_vault import picker_refresh as refresh
from whatsapp_vault import usb_sync as usb
from whatsapp_vault.db import VaultDB

DEVICE = "TEST-PHONE"
DB = "ChatStorage.sqlite"


@pytest.fixture
def saved(tmp_path):
    root = tmp_path.resolve() / "usb" / ".pick-chats"
    live = root / DEVICE
    live.mkdir(parents=True)
    (live / "Manifest.plist").write_bytes(plistlib.dumps({"Lockdown": {"UniqueDeviceID": DEVICE}}))
    (live / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    usb._write_checkpoint(root, DEVICE, b"database")
    with closing(sqlite3.connect(live / DB)) as chat:
        chat.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZTEXT TEXT);
            INSERT INTO ZWACHATSESSION VALUES (1, 'office@g.us', 'Office');
            INSERT INTO ZWAMESSAGE VALUES (1, 1, 700000001, 'Original');
        """)
    return root


_CRASH = """
import os, sqlite3, sys
from contextlib import closing
from pathlib import Path
from whatsapp_vault import picker_refresh as refresh
root, device, step = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
with refresh.picker_lock(root):
    job = refresh.PickerRefresh(root, device)
    job.prepare(full=False, check_cancel=lambda: None)
    with closing(sqlite3.connect(job.candidate / "ChatStorage.sqlite")) as chat:
        chat.execute("UPDATE ZWAMESSAGE SET ZTEXT = 'Fresh'")
        chat.commit()
    if step == "transfer":
        os._exit(41)
    move = refresh._move
    def interrupt(src, dst):
        move(src, dst)
        if step == "renamed-old" and src == job.live:
            os._exit(41)
    refresh._move = interrupt
    job.publish(job.candidate_files())
    os._exit(41)
"""


@pytest.mark.parametrize("step", ["transfer", "renamed-old", "published"])
def test_restart_preserves_exact_snapshot_and_incremental_retry(saved, step):
    original = (saved / DEVICE / DB).read_bytes()
    child = subprocess.run([sys.executable, "-c", _CRASH, str(saved), DEVICE, step], check=False, timeout=20)
    assert child.returncode == 41
    assert (saved / refresh._JOURNAL).is_file()
    if step == "renamed-old":
        assert not (saved / DEVICE).exists()
    with closing(VaultDB(saved.parent.parent / "vault.sqlite")) as db:
        manager = usb.USBSyncManager(db, saved.parent)
        assert db.get_stats()["messages_count"] == 0
        assert not list(saved.glob(".wv-work-*")) and not (saved / refresh._JOURNAL).exists()
        live = saved / DEVICE
        if step == "published":
            assert manager.get_state()["status"] == "idle"
        else:
            assert manager.get_state()["previous_path"] == str(live)
            assert (live / DB).read_bytes() == original
        assert usb.has_prior_backup(saved, DEVICE, include_media=False)
        # A second startup must have nothing left to repair.
        manager = usb.USBSyncManager(db, saved.parent)
        staged, = manager.list_staged_backups()
        assert staged["path"] == str(live) and staged["pick_chats"]
        manager.import_staged_backup(path=str(live), include_jids=["office@g.us"])
        chat = db.get_chat_by_jid("office@g.us")
        item, = db.get_chat_messages(chat["id"])
        assert item["body"] == ("Fresh" if step == "published" else "Original")


def test_other_instance_cannot_discard_in_flight_work(saved):
    with refresh.picker_lock(saved):
        job = refresh.PickerRefresh(saved, DEVICE)
        job.prepare(full=False, check_cancel=lambda: None)
        with pytest.raises(RuntimeError, match="Another Vault"), refresh.picker_lock(saved):
            pytest.fail("second lock obtained")
        with closing(VaultDB(saved.parent.parent / "vault.sqlite")) as db:
            manager = usb.USBSyncManager(db, saved.parent)
            assert job.candidate.exists()
            assert [entry["path"] for entry in manager.list_staged_backups()] == [str(job.live)]
            with pytest.raises(ValueError, match="incomplete"):
                manager.import_staged_backup(path=str(job.candidate), include_jids=["office@g.us"])
        assert refresh.recover(saved) == (DEVICE, True)
        assert not job.work.exists()


@pytest.mark.parametrize("failure", ["space", "copy", "cancel", "record"])
def test_preparation_failure_always_leaves_published_database(saved, monkeypatch, failure):
    job = refresh.PickerRefresh(saved, DEVICE)
    original = (job.live / DB).read_bytes()
    cancelled = 0

    def check_cancel():
        nonlocal cancelled
        cancelled += 1
        if failure == "cancel" and cancelled > 2:
            raise asyncio.CancelledError()

    def fail(*args, **kwargs):
        raise OSError("test write failure")

    if failure == "space":
        monkeypatch.setattr(refresh.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    elif failure == "copy":
        monkeypatch.setattr(refresh, "_copy_file", fail)
    elif failure == "record":
        monkeypatch.setattr(refresh, "_save_record", fail)
    with refresh.picker_lock(saved):
        with pytest.raises((ValueError, OSError, asyncio.CancelledError)):
            job.prepare(full=False, check_cancel=check_cancel)
        refresh.recover(saved)
    assert (job.live / DB).read_bytes() == original
    assert usb.has_prior_backup(saved, DEVICE, include_media=False)
    assert not list(saved.glob(".wv-work-*"))


@pytest.mark.parametrize("kind", ["unrelated", "symlink", "hardlink", "wrong-shard"])
def test_unrelated_or_linked_files_never_copied_or_removed(saved, kind):
    live = saved / DEVICE
    external = saved.parent / "user-file"
    external.write_bytes(b"leave alone")
    entry = live / "Info.plist"
    try:
        if kind == "unrelated":
            entry = live / "other.txt"
            entry.write_bytes(b"leave alone")
        elif kind == "symlink":
            entry.symlink_to(external)
        elif kind == "hardlink":
            entry.hardlink_to(external)
        else:
            fid = next(iter(usb._PICK_IDS))
            entry = live / ("11" if fid[:2] == "00" else "00") / fid
            entry.parent.mkdir()
            entry.write_bytes(b"leave alone")
    except OSError:
        pytest.skip("link creation requires local permissions")
    with refresh.picker_lock(saved), pytest.raises(ValueError):
        refresh.PickerRefresh(saved, DEVICE).prepare(full=False, check_cancel=lambda: None)
    assert entry.read_bytes() == external.read_bytes() == b"leave alone"
    assert not (saved / refresh._JOURNAL).exists()


def test_refresh_cannot_replace_an_externally_changed_backup(saved):
    job = refresh.PickerRefresh(saved, DEVICE)
    with refresh.picker_lock(saved):
        job.prepare(full=False, check_cancel=lambda: None)
        assert not (job.candidate / DB).samefile(job.live / DB)
        (job.live / DB).write_bytes(b"Changed by another process")
        with pytest.raises(RuntimeError, match="changed"):
            job.publish(job.candidate_files())
        refresh.recover(saved)
    assert (job.live / DB).read_bytes() == b"Changed by another process"


@pytest.mark.parametrize("case", ["outside", "work-id", "renamed-live", "broken", "symlink", "collision"])
def test_invalid_record_or_competing_directory_is_never_overwritten(saved, case):
    job = refresh.PickerRefresh(saved, DEVICE)
    outside = saved.parent / "other"
    outside.mkdir()
    secret = outside / "keep.txt"
    secret.write_bytes(b"unrelated")
    with refresh.picker_lock(saved):
        job.prepare(full=False, check_cancel=lambda: None)
        journal = saved / refresh._JOURNAL
        data = json.loads(journal.read_bytes())
        if case == "outside":
            data["work"] = "../other"
            journal.write_text(json.dumps(data))
        elif case == "work-id":
            data["workspace"] += 1
            journal.write_text(json.dumps(data))
        elif case == "broken":
            journal.write_bytes(b'{"version":1,')
        elif case == "symlink":
            job.work.rename(saved / "moved")
            try:
                job.work.symlink_to(outside, target_is_directory=True)
            except OSError:
                pytest.skip("link creation requires local permissions")
        elif case == "renamed-live":
            job.live.rename(saved / "other-name")
        else:
            job.live.rename(job.work / "previous")
            job.live.mkdir()
            (job.live / "keep").write_bytes(b"new")
        with pytest.raises(RuntimeError, match="recover"):
            refresh.recover(saved)
        assert journal.exists() and secret.read_bytes() == b"unrelated"
        if case == "collision":
            assert (job.live / "keep").read_bytes() == b"new"
            assert (job.work / "previous" / DB).exists()


def test_changed_candidate_after_verification_is_not_published(saved):
    job = refresh.PickerRefresh(saved, DEVICE)
    with refresh.picker_lock(saved):
        job.prepare(full=False, check_cancel=lambda: None)
        verified = job.candidate_files()
        (job.candidate / DB).write_bytes(b"Changed after validation")
        with pytest.raises(RuntimeError, match="changed"):
            job.publish(verified)
        assert refresh.recover(saved) == (DEVICE, True)
        assert (job.live / DB).read_bytes().startswith(b"SQLite format 3")


def test_empty_apple_wal_and_stub_index_survive_private_copy(saved):
    from whatsapp_vault.usb_baseline import _PAYLOADS

    job = refresh.PickerRefresh(saved, DEVICE)
    wal = next(fid for (_, name), fid in _PAYLOADS.items() if name.endswith("-wal"))
    (job.live / wal[:2]).mkdir()
    (job.live / wal[:2] / wal).touch()
    usb.save_virtual_stubs(job.live, {"aa": {"a" * 40: {"size": 25, "mtime": 1000}}})
    with refresh.picker_lock(saved):
        job.prepare(full=False, check_cancel=lambda: None)
        assert (job.candidate / wal[:2] / wal).stat().st_size == 0
        assert usb.load_virtual_stubs(job.candidate) == usb.load_virtual_stubs(job.live)
        assert not (job.candidate / usb.VIRTUAL_STUBS_FILENAME).samefile(job.live / usb.VIRTUAL_STUBS_FILENAME)
        assert refresh.recover(saved) == (DEVICE, True)
