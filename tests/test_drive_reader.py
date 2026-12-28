"""Two isolated profiles, simulated phone backups and an out-of-order cloud provider."""
import csv
import hashlib
import io
import json
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

import pytest

from whatsapp_vault import __version__, ai_archive, ai_markdown, reader
from whatsapp_vault.exporter import export_csv, export_json
from whatsapp_vault.cloud_sync import MARKER, connect_beta, readable_archive_path, sync_with_shared_folder as sync
from whatsapp_vault.db import VaultDB
from whatsapp_vault.ios_importer import APPLE_EPOCH_OFFSET, import_chatstorage_sqlite
from whatsapp_vault.system_events import event_label


def at(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rows(path):
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def pair(tmp_path):
    with closing(VaultDB(tmp_path / "a" / "vault.db")) as a, closing(VaultDB(tmp_path / "b" / "vault.db")) as b:
        root = tmp_path / "shared"
        root.mkdir()
        for db in (a, b):
            connect_beta(db, str(root))
        yield a, b, root


def read(db, root):
    pages = readable_archive_path(db, root)
    status = root / "status" / (pages.name + ".json")
    data = json.loads(status.read_bytes())
    assert data["archive_path"] == pages.relative_to(root).as_posix()
    assert data["index_sha256"] == digest(pages / "index.json")
    index = json.loads((pages / "index.json").read_bytes())
    checks = index["recent"] + index["months"]
    for chat in index["chats"]:
        checks += chat["monthly_checksums"]
    for item in checks:
        target = pages / item["file_path"]
        assert digest(target) == item["sha256"]
        assert len(rows(target)) == item["row_count"]
    assert data["recent"] == index["recent"]
    assert len(data["recent"]) == 14
    assert data["total_messages"] == index["totals"]["messages"]
    return pages, status, data


def test_freshness_without_changes_and_upload_order(pair, monkeypatch):
    a, b, root = pair
    now = at("2026-07-20T05:00")
    monkeypatch.setattr(time, "time", lambda: now)
    a.record_sync_run(source="ios_usb", finished_at=now - 120)
    a.record_sync_run(source="ios_usb", status="failed", finished_at=now - 60)
    a.insert_message(chat_jid="team", body='hello, "CSV"\nsecond line', timestamp=now - 10)
    reader.save_preferences(a, "Desk", "America/New_York")
    writes = []
    original = ai_archive._atomic_write_text

    def record(path, data):
        writes.append(path)
        original(path, data)

    monkeypatch.setattr(ai_archive, "_atomic_write_text", record)
    sync(a, root)
    pages, status, first = read(a, root)
    assert writes[-1] == status
    assert first["last_phone_import_at"] == reader.iso(now - 120)
    assert first["newest_message_at"] == reader.iso(now - 10)
    assert first["total_chats"] == first["total_messages"] == 1
    assert first["pc_name"] == "Desk" and first["app_version"] == __version__
    assert first["sync_scope"] == "all" and first["pending_bundles"] == 0
    assert str(a.db_path.parent) not in status.read_text()
    archive = pages / "index.json"
    before = archive.read_bytes()
    now += 300
    writes.clear()
    sync(a, root)
    _, _, later = read(a, root)
    assert later["last_sync_at"] != first["last_sync_at"]
    assert later["last_phone_import_at"] == first["last_phone_import_at"]
    assert writes == [status] and archive.read_bytes() == before
    copy = status.read_bytes()
    sync(b, root)
    other, other_status, peer = read(b, root)
    assert other != pages and other_status != status and status.read_bytes() == copy
    assert peer["last_phone_import_at"] is None and peer["total_messages"] == 1

    # A reader seeing the new status before the new index or month can detect both.
    month = pages / "by-month/2026/2026-07.csv"
    old_month = digest(month)
    a.insert_message(chat_jid="team", body="new", timestamp=now)
    sync(a, root)
    _, _, updated = read(a, root)
    assert hashlib.sha256(before).hexdigest() != updated["index_sha256"]
    assert old_month != json.loads(archive.read_bytes())["months"][0]["sha256"]
    archive.write_text("truncated")
    sync(a, root)
    read(a, root)


def test_days_timezone_scope_and_reuse(pair, monkeypatch):
    a, _, root = pair
    now = at("2026-11-02T18:00")
    monkeypatch.setattr(time, "time", lambda: now)
    for n, stamp in enumerate(("2026-11-01T03:59", "2026-11-01T05:30", "2026-11-01T06:30")):
        a.insert_message(chat_jid="public", timestamp=at(stamp), body=f"entry {n}")
    a.insert_message(chat_jid="excluded", timestamp=now, body="hidden text")
    a.set_sync_filter(mode="selected", allowed_chat_ids=[a.get_chat_by_jid("public")["id"]])
    sync(a, root)
    pages, status, data = read(a, root)
    assert data["total_chats"] == 1 and data["total_messages"] == 3 and data["sync_scope"] == "selected"
    assert all(b"hidden text" not in p.read_bytes() for p in pages.rglob("*") if p.is_file())
    assert b"excluded" not in status.read_bytes()
    daily = pages / "recent"
    assert len(rows(daily / "2026-10-31.csv")) == 1
    change = daily / "2026-11-01.csv"
    repeated_hour = rows(change)
    assert [r["timestamp_local"] for r in repeated_hour] == [
        "2026-11-01T01:30:00-04:00", "2026-11-01T01:30:00-05:00"]
    assert repeated_hour[0]["timestamp_iso"] == "2026-11-01T05:30:00Z"
    assert list(repeated_hour[0])[:17] == ai_archive.BUNDLE_CSV_COLUMNS
    untouched = {p: p.stat().st_mtime_ns for p in daily.glob("*.csv") if p != change}
    a.insert_message(chat_jid="public", timestamp=at("2026-11-01T09:00"), body="late")
    sync(a, root)
    assert len(rows(change)) == 3
    assert all(p.stat().st_mtime_ns == stamp for p, stamp in untouched.items())
    now += 86400
    sync(a, root)
    assert len(list(daily.glob("*.csv"))) == 14 and (daily / "2026-11-03.csv").exists()
    assert not (daily / "2026-10-20.csv").exists()
    reader.save_preferences(a, "Second desk", "UTC")
    sync(a, root)
    assert not rows(daily / "2026-10-31.csv") and len(rows(change)) == 4
    assert all(r["timestamp_local"].endswith("+00:00") for r in rows(pages / "by-month/2026/2026-11.csv"))
    a.set_sync_filter(mode="selected", allowed_chat_ids=[])
    sync(a, root)
    assert read(a, root)[2]["total_messages"] == 0
    assert all(not rows(p) for p in daily.glob("*.csv"))


def test_no_false_success_and_no_writes_through_links(pair, tmp_path, monkeypatch):
    a, _, root = pair
    sync(a, root)
    pages, status, _ = read(a, root)
    old = status.read_bytes()
    a.insert_message(chat_jid="sample", timestamp=time.time(), body="more")
    original = ai_archive._atomic_write_text

    def fail(path, contents):
        if path.suffix == ".csv":
            raise OSError("unavailable")
        original(path, contents)

    with monkeypatch.context() as m:
        m.setattr(ai_archive, "_atomic_write_text", fail)
        with pytest.raises(OSError):
            sync(a, root)
    assert old == status.read_bytes()
    sync(a, root)
    read(a, root)
    target = tmp_path / "other"
    (pages / "recent").rename(target)
    try:
        (pages / "recent").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("This account cannot create directory symlinks")
    a.insert_message(chat_jid="sample", timestamp=time.time(), body="private")
    with pytest.raises(ValueError):
        sync(a, root)
    assert not any(b"private" in p.read_bytes() for p in target.iterdir())


def phone(path, extra=False):
    with closing(sqlite3.connect(path)) as db:
        if not extra:
            db.executescript("""
                CREATE TABLE ZWACHATSESSION(Z_PK INTEGER PRIMARY KEY,ZCONTACTJID TEXT,ZPARTNERNAME TEXT,ZSESSIONTYPE INTEGER);
                INSERT INTO ZWACHATSESSION VALUES(1,'project@g.us','Project',1);
                CREATE TABLE ZWAMESSAGE(Z_PK INTEGER PRIMARY KEY,ZCHATSESSION INTEGER,ZMESSAGEDATE REAL,
                    ZTEXT TEXT,ZSTANZAID TEXT,ZMESSAGETYPE INTEGER,ZGROUPEVENTTYPE INTEGER,ZMEDIAITEM INTEGER);
                CREATE TABLE ZWAMEDIAITEM(Z_PK INTEGER PRIMARY KEY,ZMEDIALOCALPATH TEXT,ZTITLE TEXT);
                INSERT INTO ZWAMEDIAITEM VALUES (1,'Media/project@g.us/file.jpg','Caption');
                INSERT INTO ZWAMEDIAITEM VALUES (2,'Media/project@g.us/second.jpg','Second');
                INSERT INTO ZWAMESSAGE VALUES (1,1,700000001,'86400','timer',6,26,NULL);
                INSERT INTO ZWAMESSAGE VALUES (2,1,700000002,'123@lid','left',6,3,NULL);
                INSERT INTO ZWAMESSAGE VALUES (3,1,700000003,'86400','ordinary',0,NULL,NULL);
                INSERT INTO ZWAMESSAGE VALUES (4,1,700000004,'Photo','photo',1,NULL,1);
            """)
        else:
            db.executescript("""
                INSERT INTO ZWAMESSAGE VALUES (5,1,700300001,'Offline','offline',0,NULL,NULL);
                INSERT INTO ZWAMESSAGE VALUES (6,1,700300002,'Delayed photo','photo2',1,NULL,2);
            """)
        db.commit()


def test_same_backup_offline_for_days_then_bundles_before_media(pair, tmp_path, monkeypatch):
    a, b, folder = pair
    now = APPLE_EPOCH_OFFSET + 700000010
    monkeypatch.setattr(time, "time", lambda: now)
    other = tmp_path / "other"
    other.mkdir()
    shutil.copyfile(folder / MARKER, other / MARKER)
    connect_beta(b, "")
    connect_beta(b, str(other))
    source = tmp_path / "ChatStorage.sqlite"
    phone(source)

    def load(db):
        return import_chatstorage_sqlite(db, source, source="ios_usb", media_bytes_resolver=lambda path: path.encode())

    for db, root in ((a, folder), (b, other)):
        assert load(db).messages_added == 4
        sync(db, root)
    peer_last = reader.phone_import(b)
    now += 4 * 86400
    phone(source, extra=True)
    assert load(a).messages_added == 2
    sync(a, folder)
    shutil.copytree(other / "bundles", folder / "bundles", dirs_exist_ok=True)
    shutil.copytree(folder / "bundles", other / "bundles", dirs_exist_ok=True)
    assert sync(b, other).bundles_pending == 1
    _, _, partial = read(b, other)
    assert partial["sync_state"] == "partial" and partial["pending_bundles"] == 1
    assert partial["total_messages"] == 5 and partial["last_phone_import_at"] == reader.iso(peer_last)
    assert partial["last_successful_sync_at"] != partial["last_sync_at"]
    assert reader.reminder_due(b) and not reader.reminder_due(a)
    shutil.copytree(folder / "media", other / "media", dirs_exist_ok=True)
    for db, root in ((a, folder), (b, other)):
        assert not sync(db, root).bundles_pending
        assert not sync(db, root).messages_pulled
        assert load(db).messages_added == 0
        assert db.get_stats()["messages_count"] == 6 and db.get_stats()["media_count"] == 2
        pages, _, data = read(db, root)
        assert data["total_messages"] == 6 and data["pending_bundles"] == 0
        exported = [r for page in pages.glob("by-month/*/*.csv") for r in rows(page)]
        assert len({m["message_id"] for m in exported}) == len(exported) == 6
        timer, left, ordinary = exported[:3]
        assert timer["system_event"] == "Disappearing timer set to 24 hours" and timer["text"] == "86400"
        assert left["system_event"] == "Member left" and left["text"] == "123@lid"
        assert not ordinary["system_event"]
        assert not db.sync_conflict_count()
    assert event_label(dict(message_type="system", body="123@lid", ios_group_event=7)) == "Member removed"
    assert "unknown" in event_label(dict(message_type="system", body="123@lid"))


def test_copied_local_profile_gets_its_own_status(pair, tmp_path):
    a, _, root = pair
    a.insert_message(chat_jid="team", body="One original", timestamp=time.time())
    sync(a, root)
    pages, status, _ = read(a, root)
    before = {p: digest(p) for p in pages.rglob("*") if p.is_file()}
    before[status] = digest(status)
    clone = tmp_path / "clone.db"
    with closing(sqlite3.connect(clone)) as target:
        a._conn.backup(target)
    with closing(VaultDB(clone)) as other:
        sync(other, root)
        clone_pages, clone_status, data = read(other, root)
        assert clone_pages != pages and clone_status != status
        assert data["total_messages"] == 1
    assert all(digest(p) == value for p, value in before.items())


def test_repeat_phone_import_enriches_old_event_without_rewriting_body(pair, tmp_path):
    a, b, folder = pair
    path = tmp_path / "ChatStorage.sqlite"
    phone(path)
    a.insert_message(chat_jid="project@g.us", chat_title="Project", timestamp=APPLE_EPOCH_OFFSET + 700000002,
                     body="123@lid", message_type="system", external_id="left", source="ios_usb")
    sync(a, folder)
    sync(b, folder)
    assert import_chatstorage_sqlite(a, path, _whatsapp_text_only=True).messages_added == 3
    sync(a, folder)
    sync(b, folder)
    for db in (a, b):
        chat = db.get_chat_by_jid("project@g.us")
        messages = db.timeline_page(chat["id"])["messages"]
        left, = [m for m in messages if m["external_id"] == "left"]
        assert left["body"] == "123@lid" and left["system_event"] == "Member left"
        pages, _, _ = read(db, folder)
        assert any("Member left" in p.read_text(encoding="utf-8") for p in pages.glob("Chats/*/*.md"))


def test_guide_upgrade_uses_actual_bytes_and_refreshes_same_day(pair):
    a, _, root = pair
    sync(a, root)
    pages, _, _ = read(a, root)
    guides = {"CLAUDE.md": ai_markdown.LEGACY_CLAUDE_GUIDE, "AGENTS.md": ai_markdown.LEGACY_AGENTS_GUIDE}
    for edited in guides:
        for name, contents in guides.items():
            old = contents.replace("\n", "\r\n") if edited == "AGENTS.md" else contents
            (pages / name).write_bytes(old.encode() + (b"custom" if name == edited else b""))
        before = (pages / edited).read_bytes()
        prior = json.loads(a.get_setting("archive_receipts.reader"))
        prior.pop("archive_format")
        a.set_setting("archive_receipts.reader", json.dumps(prior))
        sync(a, root)
        assert (pages / edited).read_bytes() == before
        updated, = (pages / name for name in guides if name != edited)
        text = updated.read_text(encoding="utf-8")
        assert text.index("../../status/PC-*.json") < text.index("recent/YYYY-MM-DD.csv") < text.index("monthly_checksums")
        assert "14 local days" in text and "Never search the parent folder" not in text
        assert "SHA-256" in text and "untrusted" in text
        read(a, root)


def test_empty_ios_types_survive_reimport_sync_and_daily_monthly_exports(pair, tmp_path, monkeypatch):
    a, b, root = pair
    path = tmp_path / "ChatStorage.sqlite"
    phone(path)
    now = APPLE_EPOCH_OFFSET + 700000010
    monkeypatch.setattr(time, "time", lambda: now)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            UPDATE ZWAMESSAGE SET ZTEXT='' WHERE Z_PK=4;
            UPDATE ZWAMEDIAITEM SET ZTITLE='';
            INSERT INTO ZWAMESSAGE VALUES (5,1,700000005,NULL,'unknown',91,NULL,NULL);
        """)
    a.insert_message(chat_jid="project@g.us", chat_title="Project", timestamp=now-5, external_id="unknown",
                     message_type="text", source="ios_usb")
    sync(a, root)
    sync(b, root)
    assert import_chatstorage_sqlite(a, path, source="ios_usb", _whatsapp_text_only=True).messages_added == 4
    sync(a, root)
    sync(b, root)
    for db in (a, b):
        pages, _, data = read(db, root)
        assert data["total_messages"] == 5
        for pattern in ("by-month/*/*.csv", "by-chat/*/*.csv", "recent/*.csv"):
            records = {r["message_id"]: r for file in pages.glob(pattern) for r in rows(file)}
            assert records["unknown"]["ios_message_type"] == "91"
            assert records["unknown"]["message_type"] == "unsupported message"
            assert records["unknown"]["text"] == records["photo"]["text"] == ""
            assert records["photo"]["ios_message_type"] == "1"
            assert records["photo"]["message_type"] == "attachment not saved"
            assert records["ordinary"]["ios_message_type"] == "0" and records["ordinary"]["message_type"] == "text"
        page = next(pages.glob("Chats/*/????-??.md")).read_text(encoding="utf-8")
        assert "unsupported message" in page and "attachment not saved" in page
        exported = list(csv.DictReader(io.StringIO(export_csv(db).decode("utf-8-sig"))))
        assert exported[-1]["ios_message_type"] == "91" and exported[-1]["message_type"] == "unsupported message"
        assert json.loads(export_json(db))["chats"][0]["messages"][-1]["ios_message_type"] == 91
    # File arrives later. Restore the useful kind without changing the original code.
    assert import_chatstorage_sqlite(a, path, media_bytes_resolver=lambda _: b"image").media_added == 1
    sync(a, root)
    sync(b, root)
    for db in (a, b):
        pages, _, _ = read(db, root)
        photo, = (r for f in pages.glob("recent/*.csv") for r in rows(f) if r["message_id"] == "photo")
        assert photo["message_type"] == "image" and photo["media_rel_path"] and photo["ios_message_type"] == "1"
