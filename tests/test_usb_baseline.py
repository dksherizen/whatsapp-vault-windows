"""Synthetic local backup copies. No device connection or real backup discovery."""

import errno
import hashlib
import os
import plistlib
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import usb_baseline as seed
from whatsapp_vault.usb_sync import has_prior_backup

DEVICE = "0000-DEMO"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
DB = "ChatStorage.sqlite"
WAL = "ChatStorage.sqlite-wal"


def _fid(name):
    return hashlib.sha1(f"{DOMAIN}-{name}".encode()).hexdigest()


def _payload(folder, name):
    fid = _fid(name)
    return folder / fid[:2] / fid


def _backup(folder, *, device=DEVICE, day=1, encrypted=False, wal=True):
    folder.mkdir(parents=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": encrypted, "Lockdown": {"UniqueDeviceID": device}
    }))
    (folder / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": device.lower(), "Target Identifier": device, "Applications": {"Unrelated": True}
    }))
    (folder / "Status.plist").write_bytes(plistlib.dumps({
        "Date": datetime(2026, 1, day), "SnapshotState": "finished",
    }))
    files = [DB, "ChatStorage.sqlite-shm", "ContactsV2.sqlite", "Message/Media/image.jpg"]
    if wal:
        files.append(WAL)
    for name in files:
        path = _payload(folder, name)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(f"fixture-{day}-{name}".encode())
    if encrypted:
        (folder / "Manifest.db").write_bytes(b"opaque encrypted manifest")
    else:
        with closing(sqlite3.connect(folder / "Manifest.db")) as db:
            db.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)")
            db.executemany("INSERT INTO Files VALUES (?, ?, ?)", [(_fid(name), DOMAIN, name) for name in files])
            db.commit()
    return folder


@pytest.fixture
def roots(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    root = home / "staged"
    target = root / ".pick-chats"
    target.mkdir(parents=True)
    mobile = home / "Apple" / "MobileSync" / "Backup"
    mobile.mkdir(parents=True)
    monkeypatch.setattr(seed.apple, "_backup_roots", lambda _: [mobile])
    if seed.sys.platform == "darwin":
        monkeypatch.setattr(seed.apple, "_local_drive", lambda _: True)
    return root, target, mobile


def _contents(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("quick", [False, True])
def test_seed_newest_matching_backup_without_other_payloads(roots, encrypted, quick):
    root, target, apple = roots
    if quick:
        target = root / seed._QUICK_DIR
        target.mkdir()
    _backup(root / DEVICE / DEVICE)
    _backup(apple / "other", day=5, device="NOT-MINE")
    _backup(root / "default" / DEVICE, day=2)
    source = _backup(apple / "archived", day=4, encrypted=encrypted)
    before = _contents(source)
    assert seed.prepare_baseline(root, target, DEVICE)
    dest = target / DEVICE
    assert has_prior_backup(target, DEVICE, include_media=False)
    paths = [Path("Manifest.plist"), Path("Status.plist"), Path("Manifest.db")]
    paths.extend(_payload(source, name).relative_to(source) for name in [DB, WAL])
    assert _contents(dest) == {path: before[path] for path in paths}
    assert all(not (dest / path).samefile(source / path) for path in paths)
    _payload(dest, DB).write_bytes(b"later transfer")
    assert _contents(source) == before
    if os.name == "posix":
        assert dest.stat().st_mode & 0o077 == 0
    assert list(target.iterdir()) == [dest]


@pytest.mark.parametrize("name", [DEVICE, "default"])
def test_prior_vault_transfer_no_wal_and_no_info(roots, name):
    root, target, _ = roots
    source = _backup(root / name / DEVICE, wal=False)
    (source / "Info.plist").unlink()
    (source.parent / (".wv-transfer-" + DEVICE.lower())).write_bytes(b"database")
    _payload(source, DB).rename(source / _fid(DB))
    assert seed.prepare_baseline(root, target, DEVICE)
    assert (target / DEVICE / _fid(DB)).read_bytes() == (source / _fid(DB)).read_bytes()


@pytest.mark.parametrize("bad_file", [
    "Manifest.db-wal", "Manifest.db-journal", "Manifest.db-shm", "Snapshot", "Manifest.plist",
    "Manifest.db", "Status.plist", "Info.plist", DB, WAL, "empty-wal", "unfinished", "checkpoint",
])
def test_unsafe_or_partial_backup_is_not_used(roots, bad_file):
    root, target, apple = roots
    source = _backup(apple / DEVICE)
    if bad_file in (DB, WAL):
        _payload(source, bad_file).unlink()
    elif bad_file == "empty-wal":
        _payload(source, WAL).write_bytes(b"")
    elif bad_file == "unfinished":
        (source / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "in progress"}))
    elif bad_file == "Info.plist":
        (source / "Info.plist").write_bytes(plistlib.dumps({"Unique Identifier": "other-device"}))
    elif bad_file == "checkpoint":
        (apple / (".wv-transfer-" + DEVICE.lower())).write_bytes(b"incomplete")
    else:
        (source / bad_file).write_bytes(b"bad")
    assert not seed.prepare_baseline(root, target, DEVICE)
    assert list(target.iterdir()) == []


def test_incomplete_newer_backup_does_not_hide_complete_older_one(roots):
    root, target, apple = roots
    source = _backup(apple / DEVICE)
    partial = _backup(root / "default" / DEVICE, day=2)
    _payload(partial, WAL).unlink()
    assert seed.prepare_baseline(root, target, DEVICE)
    assert _payload(target / DEVICE, DB).read_bytes() == _payload(source, DB).read_bytes()


def test_existing_destination_and_invalid_device_never_trigger_discovery(roots, monkeypatch):
    root, target, _ = roots
    monkeypatch.setattr(seed.apple, "discover_apple_backups", lambda: pytest.fail("unexpected scan"))
    assert not seed.prepare_baseline(root, target, "../device")
    assert not seed.prepare_baseline(root, root, DEVICE)
    dest = target / DEVICE
    dest.mkdir()
    assert not seed.prepare_baseline(root, target, DEVICE)
    assert not list(dest.iterdir())
    (dest / "partial").write_bytes(b"preserve")
    assert not seed.prepare_baseline(root, target, DEVICE)
    assert (dest / "partial").read_bytes() == b"preserve"


def test_atomic_publish_will_not_replace_an_empty_directory(roots):
    _, target, _ = roots
    dest, staged = target / DEVICE, target / "candidate"
    dest.mkdir()
    staged.mkdir()
    (staged / "payload").write_bytes(b"copy")
    try:
        assert not seed._publish(staged, dest)
    except FileExistsError:
        assert os.name == "nt"
    assert not list(dest.iterdir())
    assert (staged / "payload").exists()


@pytest.mark.parametrize("kind", ["changed", "interrupted", "copy-error", "low-space", "out-of-space"])
def test_no_partial_publication_and_disk_full_is_actionable(roots, monkeypatch, kind):
    root, target, apple = roots
    source = _backup(apple / DEVICE)
    copy = seed._copy_file

    def changing_backup(path, dest, stamp):
        copy(path, dest, stamp)
        if path.name == _fid(DB):
            if kind == "changed":
                (source / "Status.plist").write_bytes(b"changed")
            elif kind == "interrupted":
                (source / "Manifest.db-wal").write_bytes(b"pending")
            elif kind == "copy-error":
                raise PermissionError("private path")
            elif kind == "out-of-space":
                raise OSError(errno.ENOSPC, "private path")

    monkeypatch.setattr(seed, "_copy_file", changing_backup)
    if kind == "low-space":
        monkeypatch.setattr(seed.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    if kind in {"low-space", "out-of-space"}:
        with pytest.raises(OSError, match="Free disk space") as exc:
            seed.prepare_baseline(root, target, DEVICE)
        assert "private" not in str(exc.value)
    else:
        assert not seed.prepare_baseline(root, target, DEVICE)
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("kind", ["shard", "payload", "metadata", "source", "target"])
def test_reject_redirected_entries(roots, kind):
    root, target, _ = roots
    source = _backup(root / DEVICE / DEVICE)
    path = {
        "shard": _payload(source, DB).parent, "payload": _payload(source, DB),
        "metadata": source / "Manifest.plist", "source": source, "target": target,
    }[kind]
    redirected = root / "outside"
    path.rename(redirected)
    try:
        path.symlink_to(redirected, target_is_directory=redirected.is_dir())
    except OSError:
        pytest.skip("Creating links requires OS privileges")
    assert not seed.prepare_baseline(root, target, DEVICE)
    assert not list(target.iterdir())


def test_legacy_documents_database_and_log_are_seeded(roots):
    root, target, apple = roots
    source = _backup(apple / DEVICE)
    domain = "AppDomain-net.whatsapp.WhatsApp"
    with closing(sqlite3.connect(source / "Manifest.db")) as conn:
        for name in (DB, WAL):
            rel = "Documents/" + name
            fid = hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest()
            dest = source / fid[:2] / fid
            dest.parent.mkdir(exist_ok=True)
            _payload(source, name).rename(dest)
            conn.execute("UPDATE Files SET fileID=?, domain=?, relativePath=? WHERE relativePath=?",
                         (fid, domain, rel, name))
        conn.commit()
    assert seed.prepare_baseline(root, target, DEVICE)
    assert has_prior_backup(target, DEVICE, include_media=False)
    assert (target / DEVICE / dest.relative_to(source)).read_bytes() == dest.read_bytes()


def test_checkpointed_manifest_wal_mode_leaves_no_new_sidecars(roots):
    root, target, apple = roots
    source = _backup(apple / DEVICE)
    with closing(sqlite3.connect(source / "Manifest.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    assert seed.prepare_baseline(root, target, DEVICE)
    assert not list((target / DEVICE).glob("Manifest.db-*"))
    assert not list(source.glob("Manifest.db-*"))


def test_copy_compares_path_and_handle_timestamps_separately(roots, monkeypatch):
    _, target, apple = roots
    source = _backup(apple / DEVICE)
    manifest = source / "Manifest.db"
    snapshot = seed._snapshot(source, DEVICE)
    assert snapshot is not None
    real = os.fstat
    different = False

    def from_handle(fd):
        file = real(fd)
        return SimpleNamespace(st_dev=file.st_dev, st_ino=file.st_ino + int(different),
                               st_size=file.st_size, st_mtime_ns=file.st_mtime_ns,
                               st_ctime_ns=file.st_ctime_ns + 100000)

    with monkeypatch.context() as m:
        m.setattr(seed.os, "fstat", from_handle)
        seed._copy_file(manifest, target / "Manifest.db", snapshot.files[manifest])
        different = True
        with pytest.raises(OSError, match="changed"):
            seed._copy_file(manifest, target / "changed.db", snapshot.files[manifest])
    assert (target / "Manifest.db").read_bytes() == manifest.read_bytes()


def test_each_baseline_file_is_copied_and_verified(roots):
    _, target, apple = roots
    source = _backup(apple / DEVICE)
    snapshot = seed._snapshot(source, DEVICE)
    assert snapshot is not None
    dest = target / "candidate"
    for path, stamp in snapshot.files.items():
        seed._copy_file(path, dest / path.relative_to(source), stamp)
    assert seed._manifest_matches(snapshot, dest)
    assert seed._snapshot(source, DEVICE) == snapshot
