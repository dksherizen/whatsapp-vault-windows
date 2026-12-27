"""Join current messages to explicitly authorized media in a second synthetic Apple backup."""

import hashlib
import io
import plistlib
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from whatsapp_vault import ios_importer as ios
from whatsapp_vault.db import VaultDB

DOMAIN = ios.WHATSAPP_IOS_DOMAINS[1]
CHAT = "team@g.us"
MAIN = "ChatStorage.sqlite"
PHOTO = "Media/team@g.us/private-name.jpg"
OTHER = "Media/other@g.us/private-name.jpg"
MISSING = "Media/team@g.us/missing.mp4"
DATA = b"original photo"
CHECK = (len(DATA), hashlib.sha256(DATA).digest())


def _id(relative):
    return hashlib.sha1(f"{DOMAIN}-{relative}".encode()).hexdigest()


FID = _id("Message/" + PHOTO)
EXCLUDED = _id("Message/" + OTHER)


def _snapshot(folder, *, current):
    folder.mkdir()
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    with closing(sqlite3.connect(folder / "Manifest.db")) as manifest:
        manifest.execute("CREATE TABLE Files(fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
        for path in (MAIN, "Message/" + PHOTO, "Message/" + OTHER, "ContactsV2.sqlite"):
            fid = _id(path)
            manifest.execute("INSERT INTO Files VALUES (?,?,?,1,?)", (fid, DOMAIN, path, folder.name.encode()))
            if path != MAIN:
                (folder / fid).write_bytes(DATA if not current and fid == FID else b"unselected content")
        manifest.commit()
    with closing(sqlite3.connect(folder / _id(MAIN))) as conn:
        conn.executescript("""
            CREATE TABLE ZWACHATSESSION(Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMEDIAITEM(Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZTITLE TEXT);
            CREATE TABLE ZWAMESSAGE(
                Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL, ZSTANZAID TEXT,
                ZTEXT TEXT, ZMESSAGETYPE INTEGER, ZMEDIAITEM INTEGER, ZPARENTMESSAGE INTEGER
            );
            INSERT INTO ZWACHATSESSION VALUES(1, 'team@g.us', 'Team'), (2, 'other@g.us', 'Other');
            INSERT INTO ZWAMESSAGE VALUES(1, 1, 101, 'a', 'Current text', 1, 1, NULL);
            INSERT INTO ZWAMESSAGE VALUES(2, 1, 102, 'b', '', 1, 1, 1);
            INSERT INTO ZWAMESSAGE VALUES(3, 1, 103, 'c', 'No file', 2, 2, NULL);
            INSERT INTO ZWAMESSAGE VALUES(4, 2, 104, 'd', 'Excluded', 1, 3, NULL);
        """)
        conn.executemany("INSERT INTO ZWAMEDIAITEM VALUES (?, ?, ?)", [
            (1, PHOTO, "Current caption"), (2, MISSING, ""), (3, OTHER, "Excluded"),
        ])
        if not current:
            conn.execute("UPDATE ZWAMESSAGE SET ZTEXT='Private old text'")
            conn.execute("UPDATE ZWAMEDIAITEM SET ZTITLE='Private old caption'")
        conn.commit()
    return folder


@pytest.fixture
def sources(tmp_path):
    current = _snapshot(tmp_path / "current", current=True)
    originals = _snapshot(tmp_path / "originals", current=False)
    with closing(VaultDB(tmp_path / "vault.db")) as vault:
        yield vault, current, originals


def _import(sources, **kwargs):
    vault, current, originals = sources
    options = dict(include_jids=[CHAT], selected_media={PHOTO: FID, MISSING: "", OTHER: EXCLUDED},
                   originals_dir=originals, original_checks={FID: CHECK, EXCLUDED: CHECK})
    options.update(kwargs)
    return ios.import_itunes_backup_folder(vault, current, **options)


def _unavailable(sources):
    vault, _, _ = sources
    assert not any(vault.media_store.root.iterdir())
    assert vault._conn.execute("SELECT count(*) FROM media").fetchone()[0] == 0
    chat, = vault.list_chats()
    first, reply, missing = vault.get_chat_messages(chat["id"])
    assert all(row["media_sha256"] is None for row in (first, reply, missing))
    assert first["body"] == reply["reply_preview"] == "Current text"
    assert first["media_caption"] == "Current caption"


@pytest.mark.parametrize("digest", [b"", hashlib.sha1(DATA).digest(), CHECK[1]])
def test_only_originals_media_and_current_messages_are_read(sources, monkeypatch, digest):
    vault, current, originals = sources
    probes = []
    locate = ios._selected_payload

    def guarded(folder, fid):
        assert (folder, fid) in {(current, _id(MAIN)), (originals, FID)}
        probes.append((folder, fid))
        return locate(folder, fid)

    monkeypatch.setattr(ios, "_selected_payload", guarded)
    report = _import(sources, original_checks={FID: (len(DATA), digest), EXCLUDED: CHECK})
    assert probes.count((originals, FID)) == 1
    assert report.messages_added == 3 and report.media_added == 1 and report.media_unavailable == 1
    chat, = vault.list_chats()
    first, reply, missing = vault.get_chat_messages(chat["id"])
    assert first["body"] == reply["reply_preview"] == "Current text"
    assert first["media_caption"] == reply["body"] == "Current caption"
    assert first["media_sha256"] == reply["media_sha256"] == CHECK[1].hex()
    assert missing["media_sha256"] is None
    media = vault.get_media(first["media_sha256"])
    assert (vault.media_store.root / media["rel_path"]).read_bytes() == DATA
    assert "private-name" not in repr([report.to_dict(), media])
    repeated = _import(sources)
    assert repeated.messages_added == repeated.media_added == 0
    assert repeated.messages_skipped == 3 and repeated.media_deduped == 1


@pytest.mark.parametrize("side", [1, 2])
@pytest.mark.parametrize("change", ["missing", "path", "domain", "flags", "duplicate", "no_flags"])
def test_both_manifests_must_authorize_the_exact_file(sources, monkeypatch, side, change):
    edits = {
        "missing": "DELETE FROM Files WHERE fileID=?",
        "path": "UPDATE Files SET relativePath='Message/Media/other@g.us/private-name.jpg' WHERE fileID=?",
        "domain": "UPDATE Files SET domain='OtherApp' WHERE fileID=?",
        "flags": "UPDATE Files SET flags=4 WHERE fileID=?",
        "duplicate": "INSERT INTO Files SELECT * FROM Files WHERE fileID=?",
    }
    with closing(sqlite3.connect(sources[side] / "Manifest.db")) as db:
        if change == "no_flags":
            db.execute("ALTER TABLE Files RENAME COLUMN flags TO unknown")
        else:
            db.execute(edits[change], (FID,))
        db.commit()
    locate = ios._selected_payload

    def guarded(folder, fid):
        assert fid == _id(MAIN) and folder == sources[1]
        return locate(folder, fid)

    monkeypatch.setattr(ios, "_selected_payload", guarded)
    report = _import(sources)
    assert report.media_unavailable == 3
    _unavailable(sources)


@pytest.mark.parametrize("receipt", [None, (0, b""), (True, b""), (len(DATA), b"bad"), (len(DATA), None), 1])
def test_invalid_or_missing_individual_check_skips_before_reading(sources, monkeypatch, receipt):
    locate = ios._selected_payload

    def guarded(folder, fid):
        assert fid != FID
        return locate(folder, fid)

    monkeypatch.setattr(ios, "_selected_payload", guarded)
    report = _import(sources, original_checks={} if receipt is None else {FID: receipt})
    assert report.media_unavailable == 3
    _unavailable(sources)


@pytest.mark.parametrize("substitution", [b"x" * len(DATA), DATA[:-1], DATA + b"extra", None])
def test_changed_during_read_or_missing_original_never_reaches_publication(sources, monkeypatch, substitution):
    vault, _, originals = sources
    original_open = Path.open

    def changed(path, *args, **kwargs):
        # Substitute after the size probe. Only checking the bytes written is safe.
        if path == originals / FID:
            return io.BytesIO(substitution)
        return original_open(path, *args, **kwargs)

    if substitution is None:
        (originals / FID).unlink()
    monkeypatch.setattr(Path, "open", changed)
    monkeypatch.setattr(vault.media_store, "_target_path", lambda *a: pytest.fail("unexpected publication"))
    assert _import(sources).media_unavailable == 3
    _unavailable(sources)


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("valid", [True, False])
def test_independent_passwords_and_plaintext_checks_before_publish(sources, monkeypatch, direct, valid):
    vault, current, originals = sources
    for folder in (current, originals):
        (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (originals / FID).write_bytes(b"ciphertext length differs")
    plaintext = DATA if valid else b"y" * len(DATA)
    calls, copies = [], []

    class Provider:
        def __init__(self, folder):
            self.folder = folder

        def save_manifest_file(self, target):
            copies.append(Path(target))
            shutil.copyfile(self.folder / "Manifest.db", target)

        def extract_file(self, *, relative_path, domain_like, output_filename):
            assert domain_like == DOMAIN
            calls.append((self.folder, relative_path))
            if self.folder == current:
                assert relative_path == MAIN
                shutil.copyfile(current / _id(MAIN), output_filename)
            else:
                assert not direct and relative_path == "Message/" + PHOTO
                Path(output_filename).write_bytes(plaintext)

        if direct:
            def _decrypt_inner_file(self, *, file_id, file_bplist):
                assert self.folder == originals and file_id == FID and file_bplist == b"originals"
                calls.append((self.folder, "Message/" + PHOTO))
                return plaintext

    @contextmanager
    def decrypt(folder, password):
        assert password == ("first" if folder == current else "second")
        yield Provider(folder), PermissionError

    monkeypatch.setattr(ios, "_open_encrypted_backup", decrypt)
    report = _import(sources, backup_password="first", originals_password="second")
    assert calls == [(current, MAIN), (originals, "Message/" + PHOTO)]
    assert len(set(copies)) == 2 and not any(path.exists() for path in copies)
    if valid:
        assert report.media_added == report.media_unavailable == 1
        assert vault.get_media(CHECK[1].hex())
    else:
        assert report.media_unavailable == 3
        _unavailable(sources)


@pytest.mark.parametrize("invalid", [
    {"selected_media": None}, {"originals_dir": None}, {"original_checks": None},
    {"originals_password": 9}, {"whatsapp_text_only": True}, {"include_jids": []},
    {"originals_dir": "current"},
])
def test_invalid_requests_never_fall_back_to_broad_import(sources, invalid):
    if invalid.get("originals_dir") == "current":
        invalid = {"originals_dir": sources[1]}
    with pytest.raises(ValueError):
        _import(sources, **invalid)
    assert not sources[0].list_chats()


def test_cross_snapshot_reads_do_not_create_manifest_sidecars(sources):
    for folder in sources[1:]:
        with closing(sqlite3.connect(folder / "Manifest.db")) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    before = {p: p.read_bytes() for folder in sources[1:] for p in folder.iterdir()}
    assert _import(sources).media_added == 1
    assert {p: p.read_bytes() for folder in sources[1:] for p in folder.iterdir()} == before


@pytest.mark.parametrize("side", [1, 2])
@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_pending_manifests_refused_before_import(sources, tmp_path, side, suffix):
    folder = sources[side]
    sidecar = folder / ("Manifest.db" + suffix)
    sidecar.write_bytes(b"pending")
    with pytest.raises(ValueError, match="pending"):
        _import(sources)
    with pytest.raises(ValueError, match="pending"):
        ios.stage_selected_chatstorage(folder / "Manifest.db", folder, tmp_path, immutable=True)
    assert sidecar.read_bytes() == b"pending" and not sources[0].list_chats()


def test_late_checksum_failure_removes_partial_output(sources, monkeypatch):
    vault, _, originals = sources
    data = b"a" * (1024 * 1024 + 1)
    (originals / FID).write_bytes(data[:-1] + b"b")
    reads = []
    original_open = Path.open

    class Stream(io.BytesIO):
        def read(self, count=-1):
            assert 0 < count <= 256 * 1024
            reads.append(count)
            return super().read(count)

    def streaming(path, *args, **kwargs):
        if path == originals / FID:
            with original_open(path, "rb") as source:
                return Stream(source.read())
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", streaming)
    monkeypatch.setattr(vault.media_store, "_target_path", lambda *a: pytest.fail("unexpected publication"))
    report = _import(sources, original_checks={FID: (len(data), hashlib.sha1(data).digest())})
    assert len(reads) > 4 and report.media_unavailable == 3
    _unavailable(sources)
