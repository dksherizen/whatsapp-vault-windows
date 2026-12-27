"""Tests for v1.2.1: Virtual zero-disk manifest stubs & complete iOS 26 group sender-name resolution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import plistlib
import shutil
import sqlite3
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.db import VaultDB, _needs_sender_name_repair, is_garbled_base64_name
from whatsapp_vault.ios_importer import (
    APPLE_EPOCH_OFFSET,
    _clean_human_name,
    import_chatstorage_sqlite,
    import_itunes_backup_folder,
)
from whatsapp_vault.server import VaultApp, VaultHTTPServer
from whatsapp_vault.usb_sync import (
    VIRTUAL_STUBS_FILENAME,
    attach_virtual_stubs_to_device_link,
    bootstrap_virtual_stubs_from_manifest,
    load_virtual_stubs,
    matches_whatsapp_backup_file,
    save_virtual_stubs,
)


def _ns_keyed_file_bplist(size: int, last_modified: int) -> bytes:
    """Build a realistic Apple Manifest.db Files.file NSKeyedArchiver binary plist."""
    payload = {
        "$archiver": "NSKeyedArchiver",
        "$version": 100000,
        "$top": {"root": plistlib.UID(1)},
        "$objects": [
            "$null",
            {
                "Size": size,
                "LastModified": last_modified,
                "LastStatusChange": last_modified,
                "Birth": last_modified,
                "Mode": 33188,
            },
        ],
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_BINARY)


def test_virtual_stubs_save_load_roundtrip(tmp_path: Path) -> None:
    fid1 = "aa" + "1" * 38
    fid2 = "bb" + "2" * 38
    stubs = {
        "aa": {fid1: {"size": 4096, "mtime": 1700000123.5}},
        "bb": {fid2: {"size": 8192, "mtime": 1700000456.0}},
        "cc": {},  # empty bucket must be pruned
    }
    save_virtual_stubs(tmp_path, stubs)
    assert (tmp_path / VIRTUAL_STUBS_FILENAME).is_file()
    loaded = load_virtual_stubs(tmp_path)
    assert set(loaded.keys()) == {"aa", "bb"}
    assert loaded["aa"][fid1]["size"] == 4096
    assert abs(loaded["aa"][fid1]["mtime"] - 1700000123.5) < 0.01
    assert loaded["bb"][fid2]["size"] == 8192


def test_bootstrap_virtual_stubs_from_unencrypted_manifest(tmp_path: Path) -> None:
    device_dir = tmp_path / "UDID-001"
    device_dir.mkdir()

    # 1 WhatsApp file that EXISTS on disk (must NOT become a virtual stub)
    wa_fid = hashlib.sha1(
        b"AppDomainGroup-group.net.whatsapp.WhatsApp.shared-ChatStorage.sqlite"
    ).hexdigest()
    (device_dir / wa_fid[:2]).mkdir(parents=True, exist_ok=True)
    (device_dir / wa_fid[:2] / wa_fid).write_bytes(b"real-whatsapp-db")

    # 3 non-WhatsApp regular files MISSING on disk (must become virtual stubs)
    missing = [
        ("11" + "a" * 38, "CameraRollDomain", "Media/DCIM/IMG_0001.JPG", 1, 2_500_000, 1710000100),
        ("22" + "b" * 38, "AppDomain-com.apple.mobilesafari", "Library/Safari/History.db", 1, 65_536, 1710000200),
        ("ff" + "c" * 38, "HomeDomain", "Library/SMS/sms.db", 1, 1_048_576, 1710000300),
    ]
    # 1 directory row (flags=2 -> (flags & 54) != 0 -> must NOT become a virtual stub)
    dir_fid = "33" + "d" * 38

    mconn = sqlite3.connect(str(device_dir / "Manifest.db"))
    mconn.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    mconn.execute(
        "INSERT INTO Files VALUES (?, ?, ?, ?, ?)",
        (wa_fid, "AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "ChatStorage.sqlite", 1, _ns_keyed_file_bplist(16, 1710000000)),
    )
    for fid, dom, rel, fl, sz, mt in missing:
        mconn.execute(
            "INSERT INTO Files VALUES (?, ?, ?, ?, ?)",
            (fid, dom, rel, fl, _ns_keyed_file_bplist(sz, mt)),
        )
    mconn.execute(
        "INSERT INTO Files VALUES (?, 'CameraRollDomain', 'Media/DCIM', 2, ?)",
        (dir_fid, _ns_keyed_file_bplist(0, 1710000000)),
    )
    mconn.commit()
    mconn.close()

    cnt = bootstrap_virtual_stubs_from_manifest(device_dir)
    assert cnt == 3

    # Verify ZERO real stub files were created on disk for the missing non-WhatsApp files
    for fid, *_ in missing:
        assert not (device_dir / fid[:2] / fid).exists()
    assert not (device_dir / "ff").exists()

    loaded = load_virtual_stubs(device_dir)
    assert wa_fid not in loaded.get(wa_fid[:2], {})
    assert dir_fid not in loaded.get("33", {})
    assert loaded["11"]["11" + "a" * 38]["size"] == 2_500_000
    assert loaded["11"]["11" + "a" * 38]["mtime"] == 1710000100.0
    assert loaded["ff"]["ff" + "c" * 38]["size"] == 1_048_576


def test_device_link_virtual_stubs_contents_remove_move_and_preserve(tmp_path: Path) -> None:
    udid = "00008110-FAKEUDID"
    device_dir = tmp_path / udid
    (device_dir / "aa").mkdir(parents=True)

    real_fid = "aa" + "0" * 38
    virt_in_aa = "aa" + "1" * 38
    virt_only_ff = "ff" + "2" * 38
    moved_dst_ee = "ee" + "3" * 38
    discarded_dd = "dd" + "4" * 38

    (device_dir / "aa" / real_fid).write_bytes(b"real-payload-bytes")
    # Hidden metadata file must NOT be reported to iOS in DLContentsOfDirectory
    (device_dir / VIRTUAL_STUBS_FILENAME).write_text("{}", encoding="utf-8")

    virtual_stubs = {
        "aa": {virt_in_aa: {"size": 1234, "mtime": 1700000000.0}},
        "ff": {virt_only_ff: {"size": 5678, "mtime": 1700000500.0}},
    }

    responses: list[tuple[int, dict]] = []

    class FakeDeviceLink:
        def __init__(self, root_path: Path) -> None:
            self.root_path = root_path.resolve()
            self._discarded_files: set[Path] = set()
            self.preserve_file = lambda fname, dname: "whatsapp" in dname.lower()
            self._dl_handlers = {
                "DLContentsOfDirectory": self.contents_of_directory,
                "DLMessageRemoveItems": self.remove_items,
                "DLMessageMoveItems": self.move_items,
                "DLMessageCopyItem": self.copy_item,
            }

        async def status_response(self, status_code: int, status_str: str = "", status_dict=None) -> None:
            responses.append((status_code, status_dict))

        async def contents_of_directory(self, message) -> None:
            await self.status_response(0, status_dict={})

        async def remove_items(self, message) -> None:
            for rel in message[1]:
                p = self.root_path / rel
                p.unlink(missing_ok=True)
            await self.status_response(0)

        async def move_items(self, message) -> None:
            await self.status_response(0)

        async def copy_item(self, message) -> None:
            await self.status_response(0)

        def cleanup_discarded_files(self) -> None:
            for rel in list(self._discarded_files):
                (self.root_path / rel).unlink(missing_ok=True)
            self._discarded_files.clear()

    dl = FakeDeviceLink(tmp_path)
    attach_virtual_stubs_to_device_link(dl, udid, virtual_stubs)

    async def _exercise() -> None:
        # 1. Listing <udid> via _dl_handlers includes real bucket 'aa', virtual bucket 'ff', hides .wv_virtual_stubs.json
        await dl._dl_handlers["DLContentsOfDirectory"](["DLContentsOfDirectory", udid])
        code, root_listing = responses[-1]
        assert code == 0
        assert root_listing["aa"]["DLFileType"] == "DLFileTypeDirectory"
        assert root_listing["ff"]["DLFileType"] == "DLFileTypeDirectory"
        assert VIRTUAL_STUBS_FILENAME not in root_listing

        # 2. Listing mixed bucket <udid>/aa returns BOTH real file & virtual stub
        await dl._dl_handlers["DLContentsOfDirectory"](["DLContentsOfDirectory", f"{udid}/aa"])
        code, aa_listing = responses[-1]
        assert code == 0
        assert aa_listing[real_fid]["DLFileSize"] == len(b"real-payload-bytes")
        assert aa_listing[virt_in_aa]["DLFileSize"] == 1234
        assert aa_listing[virt_in_aa]["DLFileType"] == "DLFileTypeRegular"

        # 3. Listing virtual-only bucket <udid>/ff (does NOT exist on disk) returns virtual stub cleanly
        assert not (device_dir / "ff").exists()
        await dl._dl_handlers["DLContentsOfDirectory"](["DLContentsOfDirectory", f"{udid}/ff"])
        code, ff_listing = responses[-1]
        assert code == 0
        assert ff_listing[virt_only_ff]["DLFileSize"] == 5678

        # 4. Moving virtual stub from ff -> ee updates virtual_stubs cleanly
        await dl._dl_handlers["DLMessageMoveItems"](
            ["DLMessageMoveItems", {f"{udid}/ff/{virt_only_ff}": f"{udid}/ee/{moved_dst_ee}"}]
        )
        assert "ff" not in virtual_stubs
        assert virtual_stubs["ee"][moved_dst_ee]["size"] == 5678

        # 5. Removing virtual stub via remove_items clears it cleanly
        await dl._dl_handlers["DLMessageRemoveItems"](
            ["DLMessageRemoveItems", [f"{udid}/ee/{moved_dst_ee}"]]
        )
        assert "ee" not in virtual_stubs

        # 6. Preserving a fileID removes it from virtual_stubs
        assert dl.preserve_file(f"{udid}/aa/{virt_in_aa}", "AppDomainGroup-group.net.whatsapp.WhatsApp.shared/x") is True
        assert virt_in_aa not in virtual_stubs.get("aa", {})

        # 7. cleanup_discarded_files captures discarded fileIDs into virtual_stubs before deleting 0-byte temp file
        (device_dir / "dd").mkdir(parents=True, exist_ok=True)
        temp_stub = device_dir / "dd" / discarded_dd
        temp_stub.touch()
        dl._discarded_files.add(Path(f"{udid}/dd/{discarded_dd}"))
        dl.cleanup_discarded_files()
        assert not temp_stub.exists()
        assert discarded_dd in virtual_stubs["dd"]

    asyncio.run(_exercise())


def test_addressbook_and_lidaccount_match_whatsapp_filter() -> None:
    ab_fid = hashlib.sha1(b"HomeDomain-Library/AddressBook/AddressBook.sqlitedb").hexdigest()
    lid_fid = hashlib.sha1(
        b"AppDomainGroup-group.net.whatsapp.WhatsApp.shared-LIDAccount.sqlite"
    ).hexdigest()

    for include_media in (False, True):
        # Match by domain/relative_path
        assert matches_whatsapp_backup_file(
            SimpleNamespace(domain="HomeDomain", relative_path="Library/AddressBook/AddressBook.sqlitedb"),
            include_media=include_media,
        )
        assert matches_whatsapp_backup_file(
            SimpleNamespace(
                domain="AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
                relative_path="LIDAccount.sqlite",
            ),
            include_media=include_media,
        )
        # Match by opaque SHA-1 file_id alone (real iOS MobileBackup2 wire format)
        assert matches_whatsapp_backup_file(
            SimpleNamespace(file_id=ab_fid, device_name="/.ba/opaque"),
            include_media=include_media,
        )
        assert matches_whatsapp_backup_file(
            SimpleNamespace(file_id=lid_fid, device_name="/.ba/opaque"),
            include_media=include_media,
        )
        # Non-WhatsApp / non-AddressBook files remain rejected
        assert not matches_whatsapp_backup_file(
            SimpleNamespace(
                file_id="0" * 40,
                domain="CameraRollDomain",
                relative_path="Media/DCIM/100APPLE/IMG_0001.JPG",
            ),
            include_media=include_media,
        )


def test_garbled_base64_and_clean_human_name_guardrails() -> None:
    for bad in ("IAA=", "EAA=", "CM3rxMgGIABIAZABAPABAg==", "CM3rxMgGIABIAZAB", "CgkIARgBIAAo"):
        assert is_garbled_base64_name(bad), f"Expected garbled base64: {bad}"
        assert _clean_human_name(bad) == ""
    assert _clean_human_name("987654321012345@lid") == ""
    assert _clean_human_name("19175551234@s.whatsapp.net") == ""
    assert _clean_human_name("~Moishe") == "Moishe"
    # Real 8-char human names MUST NOT be rejected as unpadded base64!
    for good in ("Taylor", "Jonathan", "Michelle", "Danielle", "McDonald", "DeAngelo", "Yossi", "Rabbi Cohen"):
        assert not is_garbled_base64_name(good), f"False positive on real name: {good}"
        assert _clean_human_name(good) == good


def _build_ios26_group_fixture(src_dir: Path) -> Path:
    """Create iOS 26 ChatStorage.sqlite + ContactsV2.sqlite + LIDAccount.sqlite + AddressBook.sqlitedb."""
    src_dir.mkdir(parents=True, exist_ok=True)
    cs_path = src_dir / "ChatStorage.sqlite"
    t0 = 1766620800.0 - APPLE_EPOCH_OFFSET

    conn = sqlite3.connect(str(cs_path))
    conn.executescript(
        """
        CREATE TABLE ZWACHATSESSION (
            Z_PK INTEGER PRIMARY KEY,
            ZCONTACTJID TEXT,
            ZPARTNERNAME TEXT,
            ZSESSIONTYPE INTEGER,
            ZARCHIVED INTEGER
        );
        CREATE TABLE ZWAGROUPMEMBER (
            Z_PK INTEGER PRIMARY KEY,
            ZMEMBERJID TEXT,
            ZCONTACTNAME TEXT,
            ZFIRSTNAME TEXT,
            ZLID TEXT
        );
        CREATE TABLE ZWAPROFILEPUSHNAME (
            Z_PK INTEGER PRIMARY KEY,
            ZJID TEXT,
            ZPUSHNAME TEXT
        );
        CREATE TABLE ZWAMEDIAITEM (
            Z_PK INTEGER PRIMARY KEY,
            ZMEDIALOCALPATH TEXT,
            ZTITLE TEXT,
            ZVCARDNAME TEXT,
            ZFILESIZE INTEGER,
            ZMEDIAURL TEXT
        );
        CREATE TABLE ZWAMESSAGE (
            Z_PK INTEGER PRIMARY KEY,
            ZCHATSESSION INTEGER,
            ZSTANZAID TEXT,
            ZISFROMME INTEGER,
            ZMESSAGEDATE REAL,
            ZTEXT TEXT,
            ZMESSAGETYPE INTEGER,
            ZFROMJID TEXT,
            ZTOJID TEXT,
            ZPUSHNAME TEXT,
            ZGROUPMEMBER INTEGER,
            ZMEDIAITEM INTEGER,
            ZPARENTMESSAGE INTEGER
        );
        """
    )
    conn.execute("INSERT INTO ZWACHATSESSION VALUES (1, '120363000555@g.us', 'Shul Board', 1, 0)")

    # Member 10: ZCONTACTNAME='IAA=' (garbled protobuf), ZFIRSTNAME='Yossi' -> must resolve 'Yossi'!
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (10, '15551112222@s.whatsapp.net', 'IAA=', 'Yossi', NULL)")
    # Member 11: @lid resolved via ContactsV2.sqlite (ZLID -> 'Chaim Gold')
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (11, '987654321012345@lid', 'IAA=', '', '987654321012345@lid')")
    # Member 12: @lid resolved via ZWAPROFILEPUSHNAME ('~Moishe')
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (12, '111222333444555@lid', 'CM3rxMgGIABIAZAB', '', NULL)")
    # Member 13: @lid mapped via LIDAccount.sqlite -> phone -> AddressBook.sqlitedb ('Shlomo Levi')
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (13, '555666777888999@lid', 'IAA=', '', NULL)")
    # Member 14: Phone JID with NO WhatsApp name -> resolved via AddressBook.sqlitedb ('Rabbi Cohen')
    conn.execute("INSERT INTO ZWAGROUPMEMBER VALUES (14, '19175551234@s.whatsapp.net', 'IAA=', '', NULL)")

    conn.execute("INSERT INTO ZWAPROFILEPUSHNAME VALUES (1, '111222333444555@lid', '~Moishe')")

    msgs = [
        (1, "MSG-IAA", t0 + 10, "Kiddush is set for 10:30", 10),
        (2, "MSG-LID-CV2", t0 + 20, "I booked the caterer", 11),
        (3, "MSG-LID-PUSH", t0 + 30, "Bringing seltzer", 12),
        (4, "MSG-LID-AB", t0 + 40, "Keys are with the gabbai", 13),
        (5, "MSG-BARE", t0 + 50, "Gut Shabbos everyone!", 14),
    ]
    for pk, stanza, ts, body, gm_pk in msgs:
        conn.execute(
            "INSERT INTO ZWAMESSAGE VALUES (?, 1, ?, 0, ?, ?, 0, '120363000555@g.us', NULL, NULL, ?, NULL, NULL)",
            (pk, stanza, ts, body, gm_pk),
        )
    conn.commit()
    conn.close()

    # ContactsV2.sqlite with ZLID mapping for Chaim Gold
    cconn = sqlite3.connect(str(src_dir / "ContactsV2.sqlite"))
    cconn.executescript(
        """
        CREATE TABLE ZWAADDRESSBOOKCONTACT (
            Z_PK INTEGER PRIMARY KEY,
            ZWHATSAPPID TEXT,
            ZLID TEXT,
            ZPHONENUMBER TEXT,
            ZFULLNAME TEXT,
            ZFIRSTNAME TEXT,
            ZLASTNAME TEXT
        );
        INSERT INTO ZWAADDRESSBOOKCONTACT VALUES
            (1, '12125550001@s.whatsapp.net', '987654321012345@lid', '+1 212-555-0001', 'Chaim Gold', 'Chaim', 'Gold');
        """
    )
    cconn.commit()
    cconn.close()

    # LIDAccount.sqlite mapping 555666777888999@lid -> 19175559999@s.whatsapp.net
    lconn = sqlite3.connect(str(src_dir / "LIDAccount.sqlite"))
    lconn.executescript(
        """
        CREATE TABLE ZWALIDMAPPING (
            Z_PK INTEGER PRIMARY KEY,
            ZLID TEXT,
            ZPHONENUMBER TEXT
        );
        INSERT INTO ZWALIDMAPPING VALUES (1, '555666777888999@lid', '19175559999');
        """
    )
    lconn.commit()
    lconn.close()

    # Apple iPhone AddressBook.sqlitedb (ABPerson + ABMultiValue property=3 phone)
    aconn = sqlite3.connect(str(src_dir / "AddressBook.sqlitedb"))
    aconn.executescript(
        """
        CREATE TABLE ABPerson (
            ROWID INTEGER PRIMARY KEY,
            First TEXT,
            Last TEXT,
            Organization TEXT
        );
        CREATE TABLE ABMultiValue (
            UID INTEGER PRIMARY KEY,
            record_id INTEGER,
            property INTEGER,
            value TEXT
        );
        INSERT INTO ABPerson VALUES (1, 'Rabbi', 'Cohen', NULL);
        INSERT INTO ABPerson VALUES (2, 'Shlomo', 'Levi', NULL);
        INSERT INTO ABMultiValue VALUES (10, 1, 3, '(917) 555-1234');
        INSERT INTO ABMultiValue VALUES (11, 2, 3, '+1 (917) 555-9999');
        """
    )
    aconn.commit()
    aconn.close()

    return cs_path


def test_ios26_group_sender_names_and_itunes_sidecar_extraction(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw_ios26"
    cs_path = _build_ios26_group_fixture(raw_dir)

    # Build a full unencrypted iTunes backup folder with Manifest.db holding all 4 SQLite DBs
    backup_dir = tmp_path / "itunes_ios26"
    backup_dir.mkdir()

    def put(domain: str, rel: str, src: Path) -> str:
        fid = hashlib.sha1(f"{domain}-{rel}".encode("utf-8")).hexdigest()
        dest = backup_dir / fid[:2] / fid
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return fid

    wa_dom = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
    f_cs = put(wa_dom, "ChatStorage.sqlite", cs_path)
    f_cv = put(wa_dom, "ContactsV2.sqlite", raw_dir / "ContactsV2.sqlite")
    f_lid = put(wa_dom, "LIDAccount.sqlite", raw_dir / "LIDAccount.sqlite")
    f_ab = put("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", raw_dir / "AddressBook.sqlitedb")

    mconn = sqlite3.connect(str(backup_dir / "Manifest.db"))
    mconn.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    for fid, dom, rel in (
        (f_cs, wa_dom, "ChatStorage.sqlite"),
        (f_cv, wa_dom, "ContactsV2.sqlite"),
        (f_lid, wa_dom, "LIDAccount.sqlite"),
        (f_ab, "HomeDomain", "Library/AddressBook/AddressBook.sqlitedb"),
    ):
        mconn.execute("INSERT INTO Files VALUES (?, ?, ?, 1, NULL)", (fid, dom, rel))
    mconn.commit()
    mconn.close()

    db = VaultDB(tmp_path / "vault.db")
    try:
        rep = import_itunes_backup_folder(db, backup_dir)
        assert rep.messages_added == 5
        chats = db.list_chats()
        assert len(chats) == 1
        msgs = {m["external_id"]: m["sender_name"] for m in db.get_chat_messages(chats[0]["id"])}
        assert msgs["MSG-IAA"] == "Yossi"
        assert msgs["MSG-LID-CV2"] == "Chaim Gold"
        assert msgs["MSG-LID-PUSH"] == "Moishe"
        assert msgs["MSG-LID-AB"] == "Shlomo Levi"
        assert msgs["MSG-BARE"] == "Rabbi Cohen"
    finally:
        db.close()


def test_in_place_sender_name_repair_and_fts_sync(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw_repair"
    cs_path = _build_ios26_group_fixture(raw_dir)
    t0 = 1766620800.0

    # Unit check on _needs_sender_name_repair helper
    assert _needs_sender_name_repair("IAA=", "Yossi", is_group=True)
    assert _needs_sender_name_repair("CM3rxMgGIABIAZAB", "Moishe", is_group=True)
    assert _needs_sender_name_repair("19175551234", "Rabbi Cohen", is_group=True)
    assert _needs_sender_name_repair("Shul Board", "Chaim Gold", chat_title="Shul Board", is_group=True)
    assert not _needs_sender_name_repair("Yossi", "IAA=", is_group=True)
    assert not _needs_sender_name_repair("Taylor", "Other", chat_title="Taylor", is_group=False)

    db = VaultDB(tmp_path / "vault.db")
    try:
        # Seed pre-existing broken rows (as produced by v1.1.5 / earlier imports)
        db.insert_message(
            chat_jid="120363000555@g.us",
            chat_title="Shul Board",
            is_group=True,
            external_id="MSG-IAA",
            sender_name="IAA=",
            timestamp=t0 + 10,
            body="Kiddush is set for 10:30",
        )
        db.insert_message(
            chat_jid="120363000555@g.us",
            chat_title="Shul Board",
            is_group=True,
            external_id="MSG-LID-CV2",
            sender_name="Shul Board",
            timestamp=t0 + 20,
            body="I booked the caterer",
        )
        db.insert_message(
            chat_jid="120363000555@g.us",
            chat_title="Shul Board",
            is_group=True,
            external_id="MSG-BARE",
            sender_name="19175551234",
            timestamp=t0 + 50,
            body="Gut Shabbos everyone!",
        )

        # Re-import from iOS 26 ChatStorage + ContactsV2 + AddressBook
        rep = import_chatstorage_sqlite(db, cs_path)
        assert rep.messages_skipped == 3
        assert rep.messages_added == 2  # the 2 remaining new messages

        chat = db.list_chats()[0]
        msgs = {m["external_id"]: m["sender_name"] for m in db.get_chat_messages(chat["id"])}
        assert msgs["MSG-IAA"] == "Yossi"
        assert msgs["MSG-LID-CV2"] == "Chaim Gold"
        assert msgs["MSG-BARE"] == "Rabbi Cohen"

        # Verify FTS5 trigger updated messages_fts with the repaired real names
        hits_cohen = db.search_messages("Rabbi Cohen")
        assert any(h["external_id"] == "MSG-BARE" for h in hits_cohen)
        hits_yossi = db.search_messages("Yossi")
        assert any(h["external_id"] == "MSG-IAA" for h in hits_yossi)
    finally:
        db.close()


def test_api_chats_default_limit_supports_over_200_chats(tmp_path: Path) -> None:
    cfg = VaultConfig(data_dir=tmp_path / "vault_data", host="127.0.0.1", port=0)
    app = VaultApp(cfg)
    with app.db.bulk_write():
        for i in range(250):
            app.db.upsert_chat(f"1555000{i:04d}@s.whatsapp.net", title=f"Contact {i}")

    server = VaultHTTPServer(app, "127.0.0.1", 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/chats",
            headers={"X-Vault-Token": app.token},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert len(data["chats"]) == 250
    finally:
        server.shutdown()
        server.server_close()
        app.close()


@pytest.mark.parametrize("zero_cache", [True, False])
def test_usb_manager_bootstraps_and_injects_virtual_stubs_on_incremental_run(tmp_path: Path, zero_cache) -> None:
    """End-to-end test: USBSyncManager wraps Mobilebackup2Service.device_link and serves virtual stubs during incremental run."""
    import sys
    import types
    from contextlib import asynccontextmanager
    from whatsapp_vault.usb_sync import USBSyncManager

    udid = "00008110-INC-TEST"
    staging_root = tmp_path / "usb_staging"
    device_dir = staging_root / udid / udid
    device_dir.mkdir(parents=True)

    # Prior backup on disk: Manifest.plist + WhatsApp ChatStorage.sqlite + Manifest.db referencing 2 missing non-WhatsApp files
    (device_dir / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    wa_dom = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
    wa_fid = hashlib.sha1(f"{wa_dom}-ChatStorage.sqlite".encode("utf-8")).hexdigest()
    (device_dir / wa_fid[:2]).mkdir(parents=True, exist_ok=True)
    # Build minimal valid ChatStorage.sqlite
    _build_ios26_group_fixture(tmp_path / "cs_src")
    shutil.copy2(tmp_path / "cs_src" / "ChatStorage.sqlite", device_dir / wa_fid[:2] / wa_fid)

    non_wa_1 = "ab" + "9" * 38
    non_wa_2 = "cd" + "8" * 38
    mconn = sqlite3.connect(str(device_dir / "Manifest.db"))
    mconn.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    mconn.execute("INSERT INTO Files VALUES (?, ?, 'ChatStorage.sqlite', 1, ?)", (wa_fid, wa_dom, _ns_keyed_file_bplist(4096, 1710000000)))
    mconn.execute("INSERT INTO Files VALUES (?, 'CameraRollDomain', 'Media/DCIM/1.JPG', 1, ?)", (non_wa_1, _ns_keyed_file_bplist(99999, 1710000100)))
    mconn.execute("INSERT INTO Files VALUES (?, 'HomeDomain', 'Library/SMS/sms.db', 1, ?)", (non_wa_2, _ns_keyed_file_bplist(54321, 1710000200)))
    mconn.commit()
    mconn.close()

    if zero_cache:
        save_virtual_stubs(device_dir, {"ab": {non_wa_1: {"size": 0, "mtime": 1}}})
    preflight_seen: dict[str, dict] = {}
    recorded_full: list[bool] = []

    class FakeDL:
        def __init__(self, root_path: Path) -> None:
            self.root_path = root_path.resolve()
            self._discarded_files: set[Path] = set()
            self.preserve_file = lambda fn, dn: True
            self._dl_handlers = {
                "DLContentsOfDirectory": self.contents_of_directory,
                "DLMessageRemoveItems": self.remove_items,
                "DLMessageMoveItems": self.move_items,
                "DLMessageCopyItem": self.copy_item,
            }
            self.last_dict = None

        async def status_response(self, status_code: int, status_str: str = "", status_dict=None) -> None:
            self.last_dict = status_dict

        async def contents_of_directory(self, message) -> None:
            await self.status_response(0, status_dict={})

        async def remove_items(self, message) -> None:
            await self.status_response(0)

        async def move_items(self, message) -> None:
            await self.status_response(0)

        async def copy_item(self, message) -> None:
            await self.status_response(0)

        def cleanup_discarded_files(self) -> None:
            self._discarded_files.clear()

    pkg = types.ModuleType("pymobiledevice3")
    lockdown_mod = types.ModuleType("pymobiledevice3.lockdown")
    services_mod = types.ModuleType("pymobiledevice3.services")
    mb2_mod = types.ModuleType("pymobiledevice3.services.mobilebackup2")

    async def create_using_usbmux(serial=None):
        return SimpleNamespace(udid=serial or udid)

    class FakeMB2:
        def __init__(self, lockdown) -> None:
            self.lockdown = lockdown

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        @asynccontextmanager
        async def device_link(self, backup_directory, filter_callback=None, password=""):
            yield FakeDL(Path(backup_directory))

        async def backup(self, full=True, backup_directory=".", progress_callback=None, filter_callback=None, password=""):
            recorded_full.append(bool(full))
            async with self.device_link(Path(backup_directory), filter_callback=filter_callback, password=password) as dl:
                await dl._dl_handlers["DLContentsOfDirectory"](["DLContentsOfDirectory", udid])
                preflight_seen["root"] = dict(dl.last_dict or {})
                await dl._dl_handlers["DLContentsOfDirectory"](["DLContentsOfDirectory", f"{udid}/ab"])
                preflight_seen["ab"] = dict(dl.last_dict or {})
                await dl._dl_handlers["DLContentsOfDirectory"](["DLContentsOfDirectory", f"{udid}/cd"])
                preflight_seen["cd"] = dict(dl.last_dict or {})
                if progress_callback:
                    progress_callback(100.0)
                dl.cleanup_discarded_files()

    lockdown_mod.create_using_usbmux = create_using_usbmux
    mb2_mod.Mobilebackup2Service = FakeMB2
    services_mod.mobilebackup2 = mb2_mod
    pkg.lockdown = lockdown_mod
    pkg.services = services_mod

    db = VaultDB(tmp_path / "vault.db")
    mgr = USBSyncManager(db, staging_root)
    saved_mods = {k: sys.modules.get(k) for k in ("pymobiledevice3", "pymobiledevice3.lockdown", "pymobiledevice3.services", "pymobiledevice3.services.mobilebackup2")}
    try:
        sys.modules["pymobiledevice3"] = pkg
        sys.modules["pymobiledevice3.lockdown"] = lockdown_mod
        sys.modules["pymobiledevice3.services"] = services_mod
        sys.modules["pymobiledevice3.services.mobilebackup2"] = mb2_mod

        mgr._run_worker(staging_root / udid, udid, include_media=True, incremental=True, pw_in_memory=None)
        st = mgr.get_state()
        assert st["status"] == "completed", f"Unexpected status: {st}"
        assert recorded_full == [False]  # true incremental!
        # Preflight saw virtual-only buckets 'ab' and 'cd' and exact Manifest.db sizes!
        assert "ab" in preflight_seen["root"] and "cd" in preflight_seen["root"]
        assert preflight_seen["ab"][non_wa_1]["DLFileSize"] == 99999
        assert preflight_seen["cd"][non_wa_2]["DLFileSize"] == 54321
        assert (device_dir / VIRTUAL_STUBS_FILENAME).is_file()
        # Zero real non-WhatsApp files created on disk
        assert not (device_dir / "ab").exists()
        assert not (device_dir / "cd").exists()
    finally:
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        db.close()
