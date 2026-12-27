"""Exact attachment review, stale-source protection and end-to-end desktop imports."""

from __future__ import annotations

import hashlib
import json
import plistlib
import shutil
import sqlite3
import threading
from contextlib import closing, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault import ios_importer as ios
from whatsapp_vault import media_selection as media
from whatsapp_vault import server, usb_sync
from whatsapp_vault.ai_archive import create_ai_folder
from whatsapp_vault.config import VaultConfig

DOMAIN = ios.WHATSAPP_IOS_DOMAINS[1]
DEVICE = "PHONE-123"
PHOTO = "Message/Media/team@g.us/photo.jpg"
VOICE = "Message/Media/team@g.us/note.opus"
PDF = "Message/Media/team@g.us/report.pdf"
VIDEO = "Message/Media/team@g.us/movie.mp4"
OTHER = "Message/Media/other@g.us/photo.jpg"
PLAN = "/api/import/media-plan"
CONFIRM = "/api/import/selected-media"


def apple_id(path, domain=DOMAIN):
    return hashlib.sha1(f"{domain}-{path}".encode()).hexdigest()


def backup(root, *, usb=False, encrypted=False):
    root.mkdir(parents=True)
    (root / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": encrypted, "Lockdown": {"UniqueDeviceID": DEVICE},
    }))
    (root / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    if usb:
        usb_sync._write_checkpoint(root.parent, DEVICE, b"database")
    with closing(sqlite3.connect(root / "Manifest.db")) as manifest:
        manifest.execute("CREATE TABLE Files(fileID TEXT PRIMARY KEY, domain, relativePath, flags, file)")
        for rel in ("ChatStorage.sqlite", PHOTO, VOICE, PDF, VIDEO, OTHER, "ContactsV2.sqlite"):
            info = plistlib.dumps({"$objects": ["$null", {"Size": len(rel)}]}, fmt=plistlib.FMT_BINARY)
            manifest.execute("INSERT INTO Files VALUES(?,?,?,1,?)", (apple_id(rel), DOMAIN, rel, info))
            if rel != "ChatStorage.sqlite" and not usb:
                (root / apple_id(rel)).write_bytes(rel.encode())
        manifest.commit()
    with closing(sqlite3.connect(root / apple_id("ChatStorage.sqlite"))) as conn:
        conn.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZTITLE TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL,
                ZSTANZAID TEXT, ZTEXT TEXT, ZMESSAGETYPE INTEGER, ZMEDIAITEM INTEGER);
            INSERT INTO ZWACHATSESSION VALUES (1,'team@g.us','Team'), (2,'other@g.us','Other');
            INSERT INTO ZWAMEDIAITEM VALUES
                (1,'Media/team@g.us/photo.jpg','Photo caption'),
                (2,'team@g.us/note.opus',''),
                (3,'/Message/Media/team@g.us/report.pdf',''),
                (4,'Media/team@g.us/movie.mp4',''),
                (5,'Media/other@g.us/photo.jpg',''),
                (6,'Media/team@g.us/gone.jpg','Missing photo');
            INSERT INTO ZWAMESSAGE VALUES
                (1,1,700000001,'m1','Welcome',1,1), (2,1,700000002,'m2','',3,2),
                (3,1,700000003,'m3','Here',8,3), (4,1,700000004,'m4','Film',2,4),
                (5,1,700000005,'m5','Again',1,1), (6,1,700000006,'m6','',1,6),
                (7,2,700000007,'m7','Excluded text',1,5);
        """)
    return root


@pytest.fixture
def desktop(tmp_path):
    config = VaultConfig(tmp_path / "local")
    with closing(server.VaultApp(config)) as app, server.VaultHTTPServer(app) as http:
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .02})
        thread.start()

        def post(route, data, status=200, auth=True):
            headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{http.bound_port}"}
            if auth:
                headers["X-Vault-Token"] = app.token
            with closing(HTTPConnection("127.0.0.1", http.bound_port, timeout=10)) as conn:
                conn.request("POST", route, json.dumps(data), headers)
                response = conn.getresponse()
                result = json.load(response)
                assert response.status == status, result
                assert response.getheader("Cache-Control") == "no-store"
                return result

        try:
            yield app, post
        finally:
            http.shutdown()
            thread.join(timeout=5)


def selection(folder):
    return {"path": str(folder), "selected_chat_jids": ["team@g.us"], "media_types": ["photos", "audio"]}


def review(app, post, body):
    summary = post(PLAN, body)
    assert summary["media_files"] == 2
    assert summary["media_bytes"] == len(PHOTO) + len(VOICE)
    assert summary["unavailable"] == 1 and summary["unknown_sizes"] == 0
    assert not any(v in json.dumps(summary) for v in ("team@g.us", "photo.jpg", apple_id(PHOTO)))
    return dict(body, plan_token=summary["plan_token"], expected_filter=app.db.get_sync_filter(), remember_selection=True)


def test_text_first_then_selected_originals_and_standalone_copy(desktop, tmp_path):
    app, post = desktop
    source = backup(tmp_path / "backup")
    body = selection(source)
    ios.import_itunes_backup_folder(app.db, source, include_jids=body["selected_chat_jids"], whatsapp_text_only=True)
    confirmed = review(app, post, body)
    assert app.db.get_stats()["media_count"] == 0
    result = post(CONFIRM, confirmed)
    assert result["report"]["messages_added"] == 0
    assert result["report"]["media_added"] == 2
    assert result["report"]["media_omitted"] == 2 and result["report"]["media_unavailable"] == 1
    assert result["hooks"]["ai_archive"]["messages_indexed"] == 6
    assert app.db.get_stats()["chats_count"] == 1
    restored = post("/api/import/preview-ios", {"path": str(source)})
    assert restored["previous_selection"] == ["team@g.us"]
    for _ in range(2):
        repeat = post(CONFIRM, review(app, post, body))
        assert repeat["report"]["media_added"] == 0
    assert app.db.get_stats()["messages_count"] == 6
    folder = Path(create_ai_folder(app.db, include_media=True)["target_dir"])
    assert {p.read_bytes() for p in folder.glob("media/*/*")} == {PHOTO.encode(), VOICE.encode()}
    assert b"Excluded text" not in b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file())
    post(CONFIRM, confirmed, 409)  # a previous confirmation cannot replay


@pytest.mark.parametrize("case", [
    "selection", "types", "source", "file", "manifest", "chat-db", "token", "window", "expired", "privacy", "space",
])
def test_review_cannot_change_or_widen_after_approval(desktop, tmp_path, case, monkeypatch):
    app, post = desktop
    folder = backup(tmp_path / "backup")
    body = selection(folder)
    confirmed = review(app, post, body)
    status = 409
    if case == "selection":
        confirmed["selected_chat_jids"] = ["team@g.us", "other@g.us"]
    elif case == "types":
        confirmed["media_types"] = ["videos"]
    elif case == "source":
        confirmed["path"] = str(backup(tmp_path / "different"))
    elif case == "file":
        (folder / apple_id(PHOTO)).write_bytes(b"updated photo")
    elif case in ("manifest", "chat-db"):
        path = folder / ("Manifest.db" if case == "manifest" else apple_id("ChatStorage.sqlite"))
        with path.open("ab") as out:
            out.write(b"changed")
    elif case == "token":
        confirmed["plan_token"] = "wrong"
    elif case == "window":
        post(PLAN, body)
    elif case == "expired":
        app.pending_media = replace(app.pending_media, created=app.pending_media.created - 1000)
    elif case == "privacy":
        app.db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    else:
        status = 400
        monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    post(CONFIRM, confirmed, status)
    assert app.db.get_stats()["messages_count"] == app.db.get_stats()["media_count"] == 0


def test_malformed_or_unauthorized_request_cannot_skip_review(desktop, tmp_path):
    app, post = desktop
    body = selection(backup(tmp_path / "backup"))
    post(PLAN, body, 401, auth=False)
    for overrides in ({"media_types": []}, {"media_types": ["video"]}, {"media_types": "audio"},
                      {"selected_chat_jids": []}, {"selected_chat_jids": [False]}, {"backup_password": 23},
                      {"file_ids": [apple_id(OTHER)]}, {"path": ""}):
        post(PLAN, dict(body, **overrides), 400)
    post(CONFIRM, body, 400)
    post(CONFIRM, dict(body, expected_filter=app.db.get_sync_filter()), 409)
    assert app.pending_media is None


@pytest.mark.parametrize("usb", [False, True])
def test_encrypted_plan_reads_only_chat_database_and_selected_metadata(tmp_path, monkeypatch, usb):
    folder = backup(tmp_path / "encrypted", encrypted=True, usb=usb)
    calls = []

    class Provider:
        def save_manifest_file(self, out):
            shutil.copyfile(folder / "Manifest.db", out)

        def extract_file(self, *, relative_path, domain_like, output_filename):
            calls.append(relative_path)
            assert relative_path == "ChatStorage.sqlite" and domain_like == DOMAIN
            shutil.copyfile(folder / apple_id(relative_path), output_filename)

    @contextmanager
    def fake(path, password):
        assert path == folder and password == "fake"
        yield Provider(), PermissionError

    monkeypatch.setattr(ios, "_open_encrypted_backup", fake)
    plan = media.plan_selected_media(folder, frozenset(["team@g.us"]), media.MEDIA_TYPES, usb=usb, password="fake")
    assert plan.sizes == {apple_id(p): len(p) for p in [PHOTO, VOICE, VIDEO, PDF]}
    assert calls == ["ChatStorage.sqlite"]
    assert plan.summary(tmp_path)["requires_usb"] is usb
    assert "fake" not in repr(plan)


def test_ambiguous_foreign_and_unsafe_paths_never_match(tmp_path):
    folder = backup(tmp_path / "ambiguous")
    legacy = "Documents/" + PHOTO
    with closing(sqlite3.connect(folder / "Manifest.db")) as conn:
        conn.execute("INSERT INTO Files VALUES(?,?,?,1,NULL)", (apple_id(legacy), DOMAIN, legacy))
        conn.commit()
    with closing(sqlite3.connect(folder / apple_id("ChatStorage.sqlite"))) as conn:
        conn.execute("INSERT INTO ZWAMESSAGE VALUES(8,1,700000008,'m8','',1,5)")
        conn.commit()
    plan = media.plan_selected_media(folder, frozenset(["team@g.us"]), frozenset(["photos"]),
                                     usb=False, password=None)
    assert not plan.sizes and plan.summary(tmp_path)["unavailable"] == 3
    for path in ("../photo.jpg", "/a/../b", r"C:\private", "Media//file.jpg", "///a.jpg", "\x00"):
        assert not media.matches_chat_path("team@g.us", path)
    assert not media.matches_media_path("photo.jpg", PHOTO)
    assert not media.valid_file_id(DOMAIN, PHOTO, apple_id(OTHER))


@pytest.mark.parametrize("change", ["none", "filter", "share", "source"])
def test_usb_review_imports_only_through_captured_scope(desktop, tmp_path, monkeypatch, change):
    app, post = desktop
    source = backup(app.config.usb_staging_dir / ".pick-chats" / DEVICE, usb=True)
    confirmed = review(app, post, selection(source))
    captured = {}

    def start(**kwargs):
        captured.update(kwargs)
        return {"status": "running"}

    monkeypatch.setattr(app.usb_manager, "start_selected_media", start)
    assert post(CONFIRM, confirmed)["usb"]["status"] == "running"
    assert captured["file_ids"] == {apple_id(PHOTO), apple_id(VOICE)}
    assert not app.db.get_stats()["messages_count"]
    fresh = backup(tmp_path / "transfer")
    if change == "none":
        report = captured["on_ready"](fresh)
        assert report.media_added == 2 and report.messages_added == 6
        assert app.db.get_stats()["chats_count"] == 1
        return
    if change == "filter":
        app.db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    elif change == "share":
        app.db.set_setting("sync_folder", str(tmp_path / "new-share"))
    else:
        (source / "Status.plist").write_bytes(b"replaced")
    with pytest.raises(RuntimeError, match="changed"):
        captured["on_ready"](fresh)
    assert not app.db.get_stats()["messages_count"]
    assert not (tmp_path / "new-share").exists()


@pytest.mark.parametrize("case", ["verified", "missing", "corrupt", "changed-size", "another-reference"])
def test_usb_only_requests_missing_originals(desktop, tmp_path, case):
    app, post = desktop
    staged = backup(app.config.usb_staging_dir / ".pick-chats" / DEVICE, usb=True)
    source = backup(tmp_path / "local-backup")
    confirmed = review(app, post, selection(source))
    post(CONFIRM, confirmed)
    digest = hashlib.sha256(PHOTO.encode()).hexdigest()
    path = app.media_store.root / app.db.get_media(digest)["rel_path"]
    if case == "missing":
        path.unlink()
    elif case == "corrupt":
        path.write_bytes(b"x" * len(PHOTO))
    elif case == "changed-size":
        with closing(sqlite3.connect(staged / "Manifest.db")) as conn:
            blob = plistlib.dumps({"$objects": [{"Size": len(PHOTO) + 1}]}, fmt=plistlib.FMT_BINARY)
            conn.execute("UPDATE Files SET file=? WHERE fileID=?", (blob, apple_id(PHOTO)))
            conn.commit()
    elif case == "another-reference":
        with closing(sqlite3.connect(staged / apple_id("ChatStorage.sqlite"))) as conn:
            conn.execute("INSERT INTO ZWAMESSAGE VALUES(8,1,700000008,'m8','',1,1)")
            conn.commit()
    summary = post(PLAN, selection(staged))
    assert summary["unavailable"] == 1
    if case == "verified":
        assert summary["already_saved"] == 2
        assert not summary["media_files"] and not summary["working_bytes"]
        post(CONFIRM, dict(selection(staged), plan_token=summary["plan_token"],
                           expected_filter=app.db.get_sync_filter()), 400)
    else:
        assert summary["already_saved"] == 1 and summary["media_files"] == 1
        assert set(app.pending_media.sizes) == {apple_id(PHOTO)}
        assert summary["working_bytes"] == 2 * summary["media_bytes"]


def test_usb_counts_temporary_space_before_connecting(desktop, monkeypatch):
    app, post = desktop
    source = backup(app.config.usb_staging_dir / ".pick-chats" / DEVICE, usb=True)
    body = review(app, post, selection(source))
    free = len(PHOTO) + len(VOICE) + 1
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=free))
    assert "space" in str(post(CONFIRM, body, 400)).lower()


def test_new_shared_folder_requires_fresh_review(desktop, tmp_path):
    app, post = desktop
    confirmed = review(app, post, selection(backup(tmp_path / "backup")))
    app.db.set_setting("sync_folder", str(tmp_path / "new-share"))
    post(CONFIRM, confirmed, 409)
    assert app.db.get_stats()["messages_count"] == 0
    assert not (tmp_path / "new-share").exists()


def test_preview_rejects_redirected_manifest_before_querying(tmp_path):
    folder = backup(tmp_path / "backup")
    try:
        (tmp_path / "other").hardlink_to(folder / "Manifest.db")
    except OSError:
        pytest.skip("hardlinks unavailable")
    with pytest.raises(ValueError, match="Unsafe backup entry"):
        media.plan_selected_media(folder, frozenset(["team@g.us"]), media.MEDIA_TYPES, usb=False, password=None)


SOURCES = "/api/import/media-sources"


@pytest.fixture
def paired(desktop, tmp_path, monkeypatch):
    """An immutable text picker plus a local backup of that phone with older content."""
    from whatsapp_vault import apple_backups

    app, post = desktop
    staged = backup(app.config.usb_staging_dir / ".pick-chats" / DEVICE, usb=True)
    local = backup(tmp_path / "mobile" / "archived")
    monkeypatch.setattr(apple_backups, "_backup_roots", lambda _: [local.parent])
    monkeypatch.setattr(apple_backups, "_local_drive", lambda _: True)
    calls = []
    monkeypatch.setattr(app.usb_manager, "start_selected_media", lambda **kwargs: calls.append("usb"))
    with closing(sqlite3.connect(local / apple_id("ChatStorage.sqlite"))) as conn:
        conn.execute("UPDATE ZWAMESSAGE SET ZTEXT='Old private draft' WHERE Z_PK=1")
        conn.execute("INSERT INTO ZWAMESSAGE VALUES(9,1,700000000,'extra','Deleted after this backup',0,NULL)")
        conn.execute("UPDATE ZWACHATSESSION SET ZPARTNERNAME='Former name' WHERE Z_PK=1")
        conn.commit()
    yield app, post, staged, local, dict(selection(staged), originals_path=str(local))
    assert not calls, "No automatic switch to the USB transport is permitted"
    assert not app.usb_manager._manual_import


def test_new_text_with_matching_local_originals_and_offline_export(paired):
    app, post, staged, local, body = paired
    before = {p: p.read_bytes() for root in (staged, local) for p in root.rglob("*") if p.is_file()}
    source, = post(SOURCES, {"path": str(staged)})["sources"]
    assert source["path"] == str(local) and source["kind"] == "apple"
    plan = post(PLAN, body)
    assert plan["local_originals"] and not plan["requires_usb"]
    assert plan["without_checksum"] == 2
    assert plan["media_files"] == 2 and plan["unavailable"] == 1
    assert plan["working_bytes"] == plan["media_bytes"] == len(PHOTO) + len(VOICE)
    assert app.db.get_stats()["messages_count"] == 0
    assert str(local) not in json.dumps(plan)
    confirmed = dict(body, plan_token=plan["plan_token"], expected_filter=app.db.get_sync_filter(), remember_selection=True)
    result = post(CONFIRM, confirmed)
    assert "usb" not in result and "No USB transfer" in result["report"]["detail"]
    assert result["report"]["messages_added"] == 6 and result["report"]["media_added"] == 2
    assert result["report"]["media_unavailable"] == 1
    assert app.db.get_chat_by_jid("team@g.us")["title"] == "Team"
    assert not app.db.get_chat_by_jid("other@g.us")
    assert post("/api/import/preview-ios", {"path": str(staged)})["previous_selection"] == ["team@g.us"]
    assert not post("/api/import/preview-ios", {"path": str(local)}).get("previous_selection")
    export = Path(create_ai_folder(app.db, include_media=True)["target_dir"])
    assert {p.read_bytes() for p in export.glob("media/*/*")} == {PHOTO.encode(), VOICE.encode()}
    data = b"".join(p.read_bytes() for p in export.rglob("*") if p.is_file())
    assert b"Welcome" in data
    for old in (b"Old private draft", b"Deleted after this backup", b"Former name", b"Excluded text"):
        assert old not in data
    assert before == {p: p.read_bytes() for root in (staged, local) for p in root.rglob("*") if p.is_file()}
    again = post(PLAN, body)
    assert again["media_files"] == 0 and again["already_saved"] == 2
    usb = post(PLAN, selection(staged))
    assert usb["media_files"] == 0 and usb["already_saved"] == 2


def test_partial_local_match_counts_only_remaining_files_on_usb(paired):
    app, post, staged, local, body = paired
    (local / apple_id(VOICE)).unlink()
    plan = post(PLAN, body)
    assert plan["media_files"] == 1 and plan["unavailable"] == 2
    result = post(CONFIRM, dict(body, plan_token=plan["plan_token"], expected_filter=app.db.get_sync_filter()))
    assert result["report"]["media_added"] == 1 and result["report"]["media_unavailable"] == 2
    assert not app.db.get_media(hashlib.sha256(VOICE.encode()).hexdigest())
    # The user can explicitly change back to the USB option with a new review.
    plan = post(PLAN, selection(staged))
    assert plan["requires_usb"] and not plan["local_originals"] and plan["already_saved"] == 1
    assert app.pending_media.sizes == {apple_id(VOICE): len(VOICE)}


@pytest.mark.parametrize("case", [
    "source", "to-usb", "from-usb", "donor-db", "donor-files", "live-db", "donor-manifest",
    "donor-plist", "type", "privacy", "folder", "disconnected",
])
def test_both_snapshots_and_transfer_choice_bound_to_confirmation(paired, case):
    app, post, staged, local, body = paired
    reviewed = review(app, post, selection(staged) if case == "from-usb" else body)
    status = 409
    if case == "source":
        reviewed["originals_path"] = str(backup(local.parent / "other-date"))
    elif case == "to-usb":
        reviewed.pop("originals_path")
    elif case == "from-usb":
        reviewed.update(body)
    elif case in ("donor-db", "live-db", "donor-files", "donor-manifest"):
        name = {"donor-files": apple_id(PHOTO), "donor-manifest": "Manifest.db"}.get(case, apple_id("ChatStorage.sqlite"))
        with ((staged if case == "live-db" else local) / name).open("ab") as stream:
            stream.write(b"updated")
    elif case == "donor-plist":
        (local / "Info.plist").write_bytes(plistlib.dumps({"Unique Identifier": DEVICE}))
    elif case == "type":
        reviewed["media_types"].append("videos")
    elif case == "privacy":
        app.db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    elif case == "folder":
        app.db.set_setting("sync_folder", str(local.parent / "other-folder"))
    else:
        local.rename(local.parent / "offline")
        status = 400
    post(CONFIRM, reviewed, status)
    assert not app.db.list_chats() and app.db.get_stats()["media_count"] == 0


def test_only_authenticated_completed_pickers_can_use_known_donors(paired):
    app, post, staged, local, body = paired
    post(SOURCES, {"path": str(staged)}, 401, auth=False)
    post(SOURCES, {"path": str(staged), "password": "secret"}, 400)
    post(SOURCES, {"path": str(local)}, 400)
    post(SOURCES, {}, 400)
    unrelated = backup(local.parent.parent / "unlisted")
    for updates in ({"originals_path": str(unrelated)}, {"originals_path": str(staged)},
                    {"path": str(local)}, {"originals_path": None}, {"originals_password": 99}):
        post(PLAN, dict(body, **updates), 400)
    post(PLAN, dict(selection(staged), originals_password="unexpected"), 400)
    usb_sync._write_checkpoint(staged.parent, DEVICE, b"incomplete")
    post(SOURCES, {"path": str(staged)}, 400)
    post(PLAN, body, 400)
    assert not app.pending_media


@pytest.mark.parametrize("query", [
    "UPDATE ZWAMESSAGE SET ZSTANZAID='other' WHERE Z_PK=1",
    "UPDATE ZWAMESSAGE SET ZSTANZAID=NULL WHERE Z_PK=5",
    "UPDATE ZWAMESSAGE SET ZSTANZAID='m1' WHERE Z_PK=5",
    "UPDATE ZWAMESSAGE SET ZMESSAGEDATE=ZMESSAGEDATE+0.05 WHERE Z_PK=1",
    "UPDATE ZWAMESSAGE SET ZMESSAGETYPE=15 WHERE Z_PK=1",
    "UPDATE ZWAMESSAGE SET ZCHATSESSION=2 WHERE Z_PK=5",
    "ALTER TABLE ZWAMESSAGE ADD ZISFROMME INTEGER; UPDATE ZWAMESSAGE SET ZISFROMME=1 WHERE Z_PK=1",
    "ALTER TABLE ZWAMESSAGE ADD ZFROMJID TEXT; UPDATE ZWAMESSAGE SET ZFROMJID='other@lid' WHERE Z_PK=5",
    "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH='Media/other@g.us/photo.jpg' WHERE Z_PK=1",
    "ALTER TABLE ZWAMEDIAITEM ADD ZFILESIZE INTEGER; UPDATE ZWAMEDIAITEM SET ZFILESIZE=9999 WHERE Z_PK=1",
])
def test_reject_stale_reused_or_unidentified_paths_before_payload_lookup(paired, monkeypatch, query):
    app, post, _, local, body = paired
    with closing(sqlite3.connect(local / apple_id("ChatStorage.sqlite"))) as conn:
        conn.executescript(query)
    inspected = []
    real = ios._selected_payload

    def lookup(path, fid):
        inspected.append(fid)
        return real(path, fid)

    monkeypatch.setattr(ios, "_selected_payload", lookup)
    plan = post(PLAN, body)
    assert plan["media_files"] == 1 and plan["unavailable"] == 2
    assert set(app.pending_media.sizes) == {apple_id(VOICE)}
    if "ZFILESIZE" not in query:
        assert apple_id(PHOTO) not in inspected
    assert apple_id(OTHER) not in inspected and apple_id(VIDEO) not in inspected


def set_photo_metadata(folder, digest, *, size=None):
    if size is None:
        size = len(PHOTO)
    meta = {
        "$top": {"root": plistlib.UID(1)}, "$objects": [
            "$null", {"Digest": plistlib.UID(2), "Size": size}, {"NS.data": digest},
        ],
    }
    with closing(sqlite3.connect(folder / "Manifest.db")) as conn:
        blob = plistlib.dumps(meta, fmt=plistlib.FMT_BINARY)
        conn.execute("UPDATE Files SET file=? WHERE fileID=?", (blob, apple_id(PHOTO)))
        conn.commit()


@pytest.mark.parametrize("case", ["sha1", "sha256", "conflict", "invalid", "corrupt", "size"])
def test_manifest_digests_verified_before_publication(paired, case):
    app, post, staged, local, body = paired
    digest = hashlib.new("sha256" if case == "sha256" else "sha1", PHOTO.encode()).digest()
    set_photo_metadata(staged, b"bad" if case == "invalid" else digest, size=1 if case == "size" else len(PHOTO))
    if case == "conflict":
        set_photo_metadata(local, b"x" * len(digest))
    if case == "corrupt":
        (local / apple_id(PHOTO)).write_bytes(b"x" * len(PHOTO))
    plan = post(PLAN, body)
    assert plan["media_files"] == (1 if case in ("conflict", "invalid", "size") else 2)
    assert plan["without_checksum"] == 1
    confirmed = dict(body, plan_token=plan["plan_token"], expected_filter=app.db.get_sync_filter())
    result = post(CONFIRM, confirmed)
    expected = 2 if case in ("sha1", "sha256") else 1
    assert result["report"]["media_added"] == expected
    # Both messages referring to the same photo are unavailable if it fails.
    assert result["report"]["media_unavailable"] == (1 if expected == 2 else 3)
    assert app.db.get_stats()["media_count"] == expected
    assert len(list(app.media_store.root.glob("*/*"))) == expected


def test_two_encrypted_sources_use_independent_passwords_and_no_media_during_review(paired, monkeypatch):
    app, post, staged, local, body = paired
    for folder in (staged, local):
        (folder / "Manifest.plist").write_bytes(plistlib.dumps({
            "IsEncrypted": True, "Lockdown": {"UniqueDeviceID": DEVICE},
        }))
    calls = []

    @contextmanager
    def fake(path, password):
        assert password == ("current-password" if path == staged else "older-password")

        class Provider:
            def save_manifest_file(self, out):
                shutil.copyfile(path / "Manifest.db", out)

            def extract_file(self, *, relative_path, domain_like, output_filename):
                calls.append((path, relative_path))
                assert domain_like == DOMAIN
                shutil.copyfile(path / apple_id(relative_path), output_filename)

        yield Provider(), PermissionError

    monkeypatch.setattr(ios, "_open_encrypted_backup", fake)
    confirmed = review(app, post, dict(body, backup_password="current-password", originals_password="older-password"))
    assert calls == [(staged, "ChatStorage.sqlite"), (local, "ChatStorage.sqlite")]
    assert "password" not in repr(app.pending_media)
    result = post(CONFIRM, confirmed)
    assert result["report"]["media_added"] == 2
    assert calls[2:] == [(staged, "ChatStorage.sqlite"), (local, PHOTO), (local, VOICE)]
    assert "-password" not in json.dumps(app.db.get_all_settings(redact_secrets=False))
