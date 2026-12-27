"""Synthetic, local MobileSync and Vault USB folders. No real device or home discovery."""

import hashlib
import os
import plistlib
import stat
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import apple_backups as apple
from whatsapp_vault.original_sources import (
    discover_original_sources,
    require_original_source,
)
from whatsapp_vault.usb_sync import _checkpoint

PHONE = "00008123-DEMO"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
FID = hashlib.sha1(f"{DOMAIN}-ChatStorage.sqlite".encode()).hexdigest()


@pytest.fixture
def roots(tmp_path, monkeypatch):
    stage = tmp_path.resolve() / "USB staging"
    mobile = tmp_path.resolve() / "Apple/MobileSync/Backup"
    stage.mkdir()
    mobile.mkdir(parents=True)
    monkeypatch.setattr(apple, "_backup_roots", lambda _: [mobile])
    if apple.sys.platform == "darwin":  # Synthetic temp folders are outside /Users.
        monkeypatch.setattr(apple, "_local_drive", lambda _: True)
    return stage, mobile


def _backup(folder, *, phone=PHONE, day=1, encrypted=False):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "Lockdown": {"UniqueDeviceID": phone, "DeviceName": "Sample phone"}, "IsEncrypted": encrypted,
    }))
    (folder / "Info.plist").write_bytes(plistlib.dumps({
        "Target Identifier": phone, "Unique Identifier": phone.lower(),
    }))
    (folder / "Status.plist").write_bytes(plistlib.dumps({
        "SnapshotState": "finished", "Date": datetime(2026, 1, day, 8, 30),
    }))
    (folder / "Manifest.db").write_bytes(b"opaque synthetic manifest")
    (folder / FID[:2]).mkdir()
    (folder / FID[:2] / FID).write_bytes(b"opaque synthetic database")
    return folder


def test_only_standard_matching_backups_newest_first_without_reading_payloads(roots, monkeypatch, capsys):
    stage, mobile = roots
    apple_folder = _backup(mobile / "archived snapshot", encrypted=True, day=3)
    vault_folder = _backup(stage / "default" / PHONE, day=2)
    _checkpoint(vault_folder.parent, PHONE).write_bytes(b"media")
    _backup(mobile / PHONE, phone="OTHER", day=8)
    _backup(mobile / "wrapper" / PHONE)
    _backup(mobile / ".partial")
    _backup(stage / ".pick-chats" / PHONE)
    _backup(stage / ".wv-work-x" / "incoming" / PHONE)
    _backup(stage / "unrecognized" / PHONE)
    (apple_folder / "Media").mkdir()
    (apple_folder / "Media" / "private.jpg").write_bytes(b"never inspect")
    (vault_folder / "ContactsV2.sqlite").write_bytes(b"never inspect")

    scans, opens = [], []
    scan, path_open = os.scandir, Path.open

    def observe_scan(path):
        scans.append(path)
        return scan(path)

    def observe_open(path, mode="r", *args, **kwargs):
        opens.append((path.name, mode))
        return path_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", observe_scan)
        patch.setattr(Path, "open", observe_open)
        assert discover_original_sources(stage, PHONE) == [
            {"path": str(apple_folder), "name": "Sample phone", "date": "2026-01-03T08:30:00Z",
             "encrypted": True, "kind": "apple"},
            {"path": str(vault_folder), "name": "Sample phone", "date": "2026-01-02T08:30:00Z",
             "encrypted": False, "kind": "vault"},
        ]
    assert scans == [mobile]
    assert all(mode == "rb" and (name.endswith(".plist") or name.startswith(".wv-transfer-"))
               for name, mode in opens)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("layout", [(), (PHONE,), ("default",), (PHONE, PHONE), ("default", PHONE)])
def test_legacy_and_standard_vault_layouts_and_flat_chatstorage(roots, layout):
    stage, _ = roots
    folder = _backup(stage.joinpath(*layout))
    (folder / "Info.plist").unlink()
    (folder / FID[:2] / FID).rename(folder / FID)
    assert require_original_source(stage, PHONE, str(folder)) == folder
    _checkpoint(folder, PHONE).write_bytes(b"database")
    assert discover_original_sources(stage, PHONE) == []


def test_large_info_provides_positive_identity_name_and_date(roots):
    stage, mobile = roots
    folder = _backup(mobile / "old")
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    info = {
        "Unique Identifier": PHONE.lower(), "Device Name": "From Info",
        "Last Backup Date": datetime(2026, 1, 6), "Applications": b"x" * (apple._MAX_PLIST + 1),
    }
    (folder / "Info.plist").write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
    row, = discover_original_sources(stage, PHONE)
    assert row["name"] == "From Info" and row["date"] == "2026-01-06T00:00:00Z"
    info["Target Identifier"] = "OTHER"
    (folder / "Info.plist").write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
    assert discover_original_sources(stage, PHONE) == []


@pytest.mark.parametrize("failure", [
    "Snapshot", "Manifest.db-wal", "Manifest.db-shm", "Manifest.db-journal",
    "malformed", "missing_status", "unfinished", "empty_manifest", "missing_identity",
    "mixed_identity", "empty_database", "duplicate_database", "unknown_encrypted",
])
def test_recheck_rejects_changed_or_incomplete_source(roots, failure):
    stage, mobile = roots
    folder = _backup(mobile / PHONE, encrypted=True)
    raw = discover_original_sources(stage, PHONE)[0]["path"]
    db = folder / FID[:2] / FID
    if failure == "Snapshot":
        (folder / failure).mkdir()
    elif failure.startswith("Manifest.db-"):
        (folder / failure).write_bytes(b"")
    elif failure == "malformed":
        (folder / "Info.plist").write_bytes(b"broken")
    elif failure == "missing_status":
        (folder / "Status.plist").unlink()
    elif failure == "unfinished":
        (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "uploading"}))
    elif failure == "empty_manifest":
        (folder / "Manifest.db").write_bytes(b"")
    elif failure == "missing_identity":
        (folder / "Info.plist").unlink()
        (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
    elif failure == "mixed_identity":
        (folder / "Info.plist").write_bytes(plistlib.dumps({"UniqueDeviceID": "OTHER"}))
    elif failure == "empty_database":
        db.write_bytes(b"")
    elif failure == "duplicate_database":
        (folder / FID).write_bytes(b"conflict")
    elif failure == "unknown_encrypted":
        db.unlink()
    assert discover_original_sources(stage, PHONE) == []
    with pytest.raises(ValueError, match="local backup"):
        require_original_source(stage, PHONE, raw)


def test_transfer_starting_during_metadata_read_is_not_offered(roots, monkeypatch):
    stage, _ = roots
    folder = _backup(stage / "default" / PHONE)
    load = plistlib.load

    def begin_update(stream, *args, **kwargs):
        if getattr(stream, "name", None) == str(folder / "Info.plist"):
            _checkpoint(folder.parent, PHONE).write_bytes(b"incomplete")
        return load(stream, *args, **kwargs)

    monkeypatch.setattr(plistlib, "load", begin_update)
    assert discover_original_sources(stage, PHONE) == []


@pytest.mark.parametrize("marker", [b"incomplete", b"database", b"unknown", b""])
@pytest.mark.parametrize("inside", [False, True])
def test_checkpoint_overrides_finished_plist(roots, marker, inside):
    stage, _ = roots
    folder = _backup(stage / PHONE / PHONE)
    _checkpoint(folder if inside else folder.parent, PHONE).write_bytes(marker)
    assert discover_original_sources(stage, PHONE) == []


@pytest.mark.parametrize("entry", ["Info.plist", "Manifest.db", "Status.plist", "database", "checkpoint"])
def test_rejects_hardlinks(roots, entry):
    stage, _ = roots
    folder = _backup(stage / PHONE)
    path = folder / entry
    if entry == "database":
        path = folder / FID[:2] / FID
    elif entry == "checkpoint":
        path = _checkpoint(stage, PHONE)
        path.write_bytes(b"media")
    (stage.parent / "unrelated").hardlink_to(path)
    assert discover_original_sources(stage, PHONE) == []


@pytest.mark.parametrize("entry", ["root", "folder", "shard", "database", "plist", "sidecar"])
def test_rejects_redirects_and_dangling_links(roots, entry):
    stage, _ = roots
    folder = _backup(stage / PHONE / PHONE)
    path = {
        "root": stage, "folder": folder, "shard": folder / FID[:2], "database": folder / FID[:2] / FID,
        "plist": folder / "Manifest.plist", "sidecar": folder / "Manifest.db-wal",
    }[entry]
    outside = stage.parent / "outside"
    if entry != "sidecar":
        path.rename(outside)
    try:
        path.symlink_to(outside, target_is_directory=outside.is_dir())
    except OSError:
        pytest.skip("Creating symbolic links requires OS privileges")
    assert discover_original_sources(stage, PHONE) == []


def test_untrusted_path_is_never_probed_or_normalized(roots, monkeypatch):
    stage, mobile = roots
    folder = _backup(mobile / "known")
    external = _backup(stage.parent / "private")
    unrelated = _backup(mobile / "unrelated")
    aliases = [
        None, 1, Path(folder), "", str(external), str(folder) + os.sep, str(folder) + "/../known",
        str(folder).upper(), str(folder) + "\x00", "../relative", "//remote/share", r"\\host\share\private",
    ]
    lstat = Path.lstat

    def checked_lstat(path):
        assert path not in (external, unrelated) and not str(path).startswith(("//", "\\"))
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", checked_lstat)
    for raw in aliases:
        with pytest.raises(ValueError, match="local backup") as exc:
            require_original_source(stage, PHONE, raw)
        assert "private" not in str(exc.value)
    assert require_original_source(stage, PHONE, str(folder)) == folder


def test_invalid_device_and_remote_root_are_never_probed(roots, monkeypatch):
    stage, _ = roots
    monkeypatch.setattr(apple, "_entry", lambda _: pytest.fail("untrusted path was probed"))
    for device in (None, "", "..", "../other", "phone/alias", "C:drive", " phone"):
        assert discover_original_sources(stage, device) == []
    monkeypatch.setattr(apple, "_local_drive", lambda _: False)
    assert discover_original_sources(stage, PHONE) == []


def test_reparse_ancestor_hides_only_affected_candidate(roots, monkeypatch):
    stage, mobile = roots
    vault = _backup(stage / PHONE / PHONE)
    local = _backup(mobile / "safe")
    original = Path.lstat

    def reparse(path):
        if path == vault.parent:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    monkeypatch.setattr(Path, "lstat", reparse)
    assert [row["path"] for row in discover_original_sources(stage, PHONE)] == [str(local)]
