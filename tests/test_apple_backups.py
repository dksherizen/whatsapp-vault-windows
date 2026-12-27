"""Synthetic local MobileSync folders only. Never probe the machine's own backups."""

import os
import plistlib
import stat
from datetime import datetime
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from whatsapp_vault import apple_backups as backups

CHAT_ID = "7c7fba66680ef796b916b067077cc246adacf01d"


def test_standard_roots_only(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    roaming = tmp_path / "roaming"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("HOME", str(home))
    assert backups._backup_roots("win32") == [
        home / "Apple/MobileSync/Backup",
        roaming / "Apple Computer/MobileSync/Backup",
    ]
    assert backups._backup_roots("darwin") == [home / "Library/Application Support/MobileSync/Backup"]
    assert backups._backup_roots("linux") == []
    assert not backups._local_drive(PureWindowsPath(r"\\remote\share\MobileSync\Backup"))
    assert not backups._local_drive(home / ".." / "Backup")
    assert not backups._local_drive(Path("relative"))


@pytest.fixture
def root(tmp_path, monkeypatch):
    folder = tmp_path.resolve() / "MobileSync/Backup"
    folder.mkdir(parents=True)
    monkeypatch.setattr(backups, "_backup_roots", lambda _: [folder])
    if backups.sys.platform == "darwin":
        # macOS pytest's temporary folder is outside /Users.
        monkeypatch.setattr(backups, "_local_drive", lambda _: True)
    return folder


def _snapshot(folder, *, encrypted=False, day=1):
    folder.mkdir(parents=True)
    (folder / "Manifest.db").write_bytes(b"synthetic manifest")
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "Lockdown": {"DeviceName": "Demo Phone", "UniqueDeviceID": "hidden"},
        "IsEncrypted": encrypted,
    }, fmt=plistlib.FMT_BINARY))
    (folder / "Status.plist").write_bytes(plistlib.dumps({
        "SnapshotState": "finished", "Date": datetime(2026, 2, day, 5, 30)
    }))
    return folder


def test_shallow_read_only_and_newest_first(root, monkeypatch, capsys):
    older = _snapshot(root / "archived")
    newer = _snapshot(root / "recent", encrypted=True, day=2)
    (newer / CHAT_ID[:2]).mkdir()
    (newer / CHAT_ID[:2] / CHAT_ID).write_bytes(b"encrypted payload")
    (older / CHAT_ID).write_bytes(b"")
    _snapshot(root / "unrelated" / "deep")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    scandir, path_open = os.scandir, Path.open
    scanned, opened = [], []

    def record_scan(path):
        scanned.append(path)
        return scandir(path)

    def record_open(path, mode="r", *args, **kwargs):
        opened.append((path.name, mode))
        return path_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", record_scan)
        patch.setattr(Path, "open", record_open)
        assert backups.discover_apple_backups() == [
            {"path": str(newer), "name": "Demo Phone", "date": "2026-02-02T05:30:00Z",
             "encrypted": True, "whatsapp": True},
            {"path": str(older), "name": "Demo Phone", "date": "2026-02-01T05:30:00Z",
             "encrypted": False, "whatsapp": False},
        ]
    assert scanned == [root]
    assert sorted(opened) == [("Manifest.plist", "rb")] * 2 + [("Status.plist", "rb")] * 2
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert capsys.readouterr() == ("", "")


def test_encrypted_unknown_and_legacy_flat_payload(root):
    folder = _snapshot(root / "archived", encrypted=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (folder / "Info.plist").write_bytes(plistlib.dumps({"Device Name": "Second Phone"}))
    first, = backups.discover_apple_backups()
    assert first["name"] == "Second Phone"
    assert first["whatsapp"] is None
    (folder / CHAT_ID).write_bytes(b"synthetic payload")
    second, = backups.discover_apple_backups()
    assert second["whatsapp"] is True


def test_skip_unfinished_partial_and_broken_snapshots(root):
    _snapshot(root / "valid")
    (_snapshot(root / "empty") / "Manifest.db").write_bytes(b"")
    (_snapshot(root / "missing") / "Status.plist").unlink()
    (_snapshot(root / "corrupt") / "Status.plist").write_bytes(b"<plist>")
    (_snapshot(root / "malformed") / "Status.plist").write_bytes(b"<plist><date>invalid</date></plist>")
    (_snapshot(root / "unfinished") / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "uploading"}))
    (_snapshot(root / "oversize") / "Manifest.plist").write_bytes(b"x" * (backups._MAX_PLIST + 1))
    assert [r["path"] for r in backups.discover_apple_backups()] == [str(root / "valid")]


def test_no_redirected_ancestors_folders_metadata_or_payloads(root, monkeypatch):
    other = _snapshot(root.parent / "outside")
    (other / CHAT_ID).write_bytes(b"synthetic payload")
    try:
        (root / "linked").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symbolic links requires OS privileges")
    metadata = _snapshot(root / "metadata") / "Status.plist"
    metadata.unlink()
    metadata.symlink_to(other / "Status.plist")
    safe = _snapshot(root / "safe")
    (safe / CHAT_ID[:2]).symlink_to(other, target_is_directory=True)
    (safe / CHAT_ID).symlink_to(other / CHAT_ID)
    result, = backups.discover_apple_backups()
    assert result["path"] == str(safe)
    assert result["whatsapp"] is False
    redirect = root.parent.parent / "redirect"
    redirect.symlink_to(root.parent, target_is_directory=True)
    monkeypatch.setattr(backups, "_backup_roots", lambda _: [redirect / "Backup"])
    monkeypatch.setattr(os, "scandir", lambda _: pytest.fail("redirect was followed"))
    assert backups.discover_apple_backups() == []


def test_reparse_folder_skipped_before_scanning(root, monkeypatch):
    real_lstat = Path.lstat

    def reparse(path):
        if path == root.parent:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", reparse)
    monkeypatch.setattr(os, "scandir", lambda _: pytest.fail("junction was followed"))
    assert backups.discover_apple_backups() == []


def test_bad_timestamp_does_not_hide_other_folders(root, monkeypatch):
    missing_date = _snapshot(root / "bad-date")
    (missing_date / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    valid = _snapshot(root / "valid")
    regular_file = backups._file

    def corrupted_time(path):
        if path == missing_date / "Manifest.db":
            return SimpleNamespace(st_mtime=1e100)
        return regular_file(path)

    monkeypatch.setattr(backups, "_file", corrupted_time)
    assert [r["path"] for r in backups.discover_apple_backups()] == [str(valid)]


def test_mapped_drives_are_skipped_without_probing(monkeypatch):
    import ctypes

    remote = PureWindowsPath(r"Z:\profile\Apple\MobileSync\Backup")
    kernel = SimpleNamespace(GetDriveTypeW=lambda _: 4)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(backups, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(backups, "_backup_roots", lambda _: [remote])
    monkeypatch.setattr(backups, "_entry", lambda _: pytest.fail("network path was probed"))
    assert backups.discover_apple_backups() == []
