"""Synthetic snapshots to guard replacement of a completed chat picker."""

import asyncio
import hashlib
import os
import plistlib
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import picker_validation as checks

PHONE = "DEMO-123"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
NAME = "ChatStorage.sqlite"
PASSWORD = "fixture-secret"


def _id(relative):
    return hashlib.sha1(f"{DOMAIN}-{relative}".encode()).hexdigest()


def _hashed(folder, name=NAME):
    fid = _id(name)
    return folder / fid[:2] / fid


def _fixture(tmp_path, *, wal=True, raw=False, restart=False, uncommitted=False):
    root = tmp_path / PHONE
    root.mkdir()
    (root / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": False, "Lockdown": {"UniqueDeviceID": PHONE.lower()},
    }))
    (root / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    (root / "Info.plist").write_bytes(plistlib.dumps({"Target Identifier": PHONE}))

    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE ZWACHATSESSION(Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT);
            INSERT INTO ZWACHATSESSION VALUES(1,'example@g.us');
            PRAGMA wal_checkpoint(TRUNCATE);
            CREATE TABLE ZWAMESSAGE(Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZTEXT TEXT);
            INSERT INTO ZWAMESSAGE VALUES(1, 1, 'Synthetic');
        """)
        if restart:
            db.executescript("PRAGMA wal_checkpoint(PASSIVE); INSERT INTO ZWAMESSAGE VALUES(2, 1, 'More');")
        if uncommitted:
            before = Path(str(source) + "-wal").stat().st_size
            db.executescript("PRAGMA cache_size=1; BEGIN; INSERT INTO ZWAMESSAGE VALUES(5, 1, zeroblob(131072));")
            assert Path(str(source) + "-wal").stat().st_size > before
        if not wal:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        payloads = {NAME: source.read_bytes()}
        if wal:
            # Unless restarted, the entire message table exists only in the WAL.
            payloads[NAME + "-wal"] = Path(str(source) + "-wal").read_bytes()
    for name, data in payloads.items():
        dest = root / name if raw else _hashed(root, name)
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(data)
    if not raw:
        with closing(sqlite3.connect(root / "Manifest.db")) as conn:
            conn.execute("CREATE TABLE Files(fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
            for name in (*payloads, "ContactsV2.sqlite", "Message/Media/ChatStorage.sqlite"):
                conn.execute("INSERT INTO Files VALUES(?, ?, ?, 1, NULL)", (_id(name), DOMAIN, name))
            conn.commit()
    return root


def _contents(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _rejected(root, password=None):
    with pytest.raises(ValueError, match="Reconnect") as exc:
        checks.validate_refresh(root, PHONE, password)
    assert all(secret not in str(exc.value) for secret in (str(root), PHONE, PASSWORD, "raw failure"))


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("wal,restart", [(False, False), (True, False), (True, True)])
def test_validation_replays_committed_wal_only_on_private_copy(tmp_path, raw, wal, restart):
    folder = _fixture(tmp_path, raw=raw, wal=wal, restart=restart)
    before = _contents(folder)
    checks.validate_refresh(folder, PHONE, None)
    assert _contents(folder) == before
    # Windows must be able to move the candidate immediately after validation.
    folder.rename(tmp_path / "published")


@pytest.mark.parametrize("damage", [
    "manifest_missing_wal", "id", "flags", "duplicate", "wrong_domain", "case_redirect",
    "missing_db", "missing_wal", "short_db", "broken_page", "partial_frame", "corrupt_tail",
    "wrong_wal", "duplicate_layout", "journal", "snapshot", "unexpected_raw", "short_manifest",
])
def test_inconsistent_snapshot_never_passes(tmp_path, damage):
    folder = _fixture(tmp_path, restart=True)
    database = _hashed(folder)
    wal = _hashed(folder, NAME + "-wal")
    edits = {
        "manifest_missing_wal": "DELETE FROM Files WHERE relativePath = ?",
        "id": "UPDATE Files SET fileID='bad' WHERE relativePath = ?",
        "flags": "UPDATE Files SET flags=4 WHERE relativePath = ?",
        "duplicate": "INSERT INTO Files SELECT * FROM Files WHERE relativePath = ?",
        "wrong_domain": "UPDATE Files SET domain='OtherApp' WHERE relativePath = ?",
        "case_redirect": "UPDATE Files SET domain=lower(domain) WHERE relativePath = ?",
    }
    if damage in edits:
        with closing(sqlite3.connect(folder / "Manifest.db")) as conn:
            conn.execute(edits[damage], (NAME + "-wal",))
            conn.commit()
    elif damage == "missing_db":
        database.unlink()
    elif damage == "missing_wal":
        wal.unlink()
    elif damage == "short_db":
        database.write_bytes(database.read_bytes()[:-1])
    elif damage == "short_manifest":
        manifest = folder / "Manifest.db"
        manifest.write_bytes(manifest.read_bytes()[:-1])
    elif damage == "broken_page":
        with database.open("r+b") as stream:
            stream.seek(100)
            stream.write(b"x")
    elif damage == "partial_frame":
        wal.write_bytes(wal.read_bytes()[:-1])
    elif damage == "corrupt_tail":
        with wal.open("r+b") as stream:
            stream.seek(128)
            stream.write(b"damage")
    elif damage == "wrong_wal":
        wal.write_bytes(b"unrelated")
    elif damage == "duplicate_layout":
        (folder / database.name).write_bytes(database.read_bytes())
    elif damage == "journal":
        (folder / "Manifest.db-wal").write_bytes(b"uncommitted")
    elif damage == "snapshot":
        (folder / "Snapshot").mkdir()
    elif damage == "unexpected_raw":
        (folder / NAME).write_bytes(database.read_bytes())
    before = _contents(folder)
    _rejected(folder)
    assert _contents(folder) == before


@pytest.mark.parametrize("invalid", ["wrong_device", "conflict", "no_identity", "no_status", "partial", "wrong_schema"])
def test_requires_identity_finished_state_and_whatsapp_schema(tmp_path, invalid):
    folder = _fixture(tmp_path, wal=False)
    if invalid == "wrong_device":
        with pytest.raises(ValueError):
            checks.validate_refresh(folder, "OTHER", None)
        return
    if invalid == "conflict":
        (folder / "Info.plist").write_bytes(plistlib.dumps({"Unique Identifier": "OTHER"}))
    elif invalid == "no_identity":
        (folder / "Info.plist").unlink()
        (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    elif invalid == "no_status":
        (folder / "Status.plist").unlink()
    elif invalid == "partial":
        (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "uploading"}))
    elif invalid == "wrong_schema":
        with closing(sqlite3.connect(_hashed(folder))) as db:
            db.execute("DROP TABLE ZWAMESSAGE")
            db.commit()
    _rejected(folder)


@pytest.mark.parametrize("kind", ["file", "shard", "folder", "hardlink", "windows_reparse"])
def test_no_redirects_or_shared_payloads(tmp_path, monkeypatch, kind):
    root = _fixture(tmp_path)
    target = _hashed(root)
    if kind == "windows_reparse":
        real = Path.lstat

        def lstat(path, *args, **kwargs):
            if path == target:
                mode = stat.S_IFREG | 0o600
                return SimpleNamespace(st_mode=mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                       st_size=123, st_nlink=1)
            return real(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)
    elif kind == "hardlink":
        os.link(target, tmp_path / "sibling")
    else:
        linked = {"folder": root, "file": target, "shard": target.parent}[kind]
        dest = tmp_path / "other"
        linked.rename(dest)
        try:
            linked.symlink_to(dest, target_is_directory=dest.is_dir())
        except OSError:
            pytest.skip("Creating symlinks is disabled")
    _rejected(root)


def test_encrypted_backup_can_be_unlocked_later_or_validated_now(tmp_path, monkeypatch):
    root = _fixture(tmp_path)
    (root / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": True, "Lockdown": {"UniqueDeviceID": PHONE},
    }))
    plaintext = _contents(root)
    for path in (root / "Manifest.db", _hashed(root), _hashed(root, NAME + "-wal")):
        path.write_bytes(b"synthetic cipher" * 64)
    calls = []

    class Provider:
        def save_manifest_file(self, target):
            Path(target).write_bytes(plaintext[Path("Manifest.db")])

        def extract_file(self, *, domain_like, relative_path, output_filename):
            calls.append((domain_like, relative_path))
            source = _hashed(root, relative_path)
            Path(output_filename).write_bytes(plaintext[source.relative_to(root)])

    @contextmanager
    def decrypt(folder, password):
        assert folder == root
        if password != PASSWORD:
            raise RuntimeError(f"raw failure {folder} {PASSWORD}")
        yield Provider(), PermissionError

    monkeypatch.setattr(checks.ios, "_open_encrypted_backup", decrypt)
    checks.validate_refresh(root, PHONE, None)
    assert not calls
    _rejected(root, "incorrect")
    _hashed(root).write_bytes(b"synthetic cipher")
    _rejected(root)
    _hashed(root).write_bytes(b"synthetic cipher" * 64)
    checks.validate_refresh(root, PHONE, PASSWORD)
    assert calls == [(DOMAIN, NAME), (DOMAIN, NAME + "-wal")]
    plaintext[_hashed(root).relative_to(root)] = b"truncated"
    _rejected(root, PASSWORD)
    _hashed(root).unlink()
    _rejected(root)


@pytest.mark.parametrize("kind", ["empty", "uncommitted"])
def test_live_wal_with_no_pending_commit_and_stale_apple_sizes(tmp_path, kind):
    root = _fixture(tmp_path, restart=kind == "empty", uncommitted=kind == "uncommitted")
    if kind == "empty":
        # SQLite has already checkpointed the schema pages into the main file.
        _hashed(root, NAME + "-wal").write_bytes(b"")
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.execute("UPDATE Files SET file = ?", (plistlib.dumps({"Size": 1}),))
        conn.commit()
    before = _contents(root)
    checks.validate_refresh(root, PHONE, None)
    assert _contents(root) == before


def test_cancel_during_manifest_query_closes_database_and_propagates(tmp_path):
    root = _fixture(tmp_path)
    with closing(sqlite3.connect(root / "Manifest.db")) as conn:
        conn.executemany(
            "INSERT INTO Files VALUES (?, 'OtherApp', 'Other', 1, NULL)",
            ((str(i),) for i in range(3000)),
        )
        conn.commit()
    called = []

    def cancel():
        called.append(1)
        if len(called) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        checks.validate_refresh(root, PHONE, None, check_cancel=cancel)
    root.rename(tmp_path / "discard")
