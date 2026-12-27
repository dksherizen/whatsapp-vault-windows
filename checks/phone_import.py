"""Desktop Sync -> pick multiple chats. No real iPhone, personal files or cloud."""

from __future__ import annotations

import plistlib
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from checks.browser_smoke import synthetic_vault
from whatsapp_vault import apple_backups, server, usb_sync

PHONE = "TEST-01"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
FID = "7c7fba66680ef796b916b067077cc246adacf01d"


def backup(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": False, "Lockdown": {"DeviceName": "Sample iPhone", "UniqueDeviceID": PHONE},
    }))
    with sqlite3.connect(folder / "Manifest.db") as manifest:
        manifest.execute("CREATE TABLE Files(fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER)")
        manifest.execute("INSERT INTO Files VALUES(?,?,?,1)", (FID, DOMAIN, "ChatStorage.sqlite"))
    manifest.close()
    with sqlite3.connect(folder / FID) as chat:
        chat.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZSTANZAID TEXT,
                ZMESSAGEDATE REAL, ZTEXT TEXT);
            INSERT INTO ZWACHATSESSION VALUES (1, 'office1@g.us', 'Office A'),
                (2, 'office2@g.us', 'Office B'), (3, 'private@g.us', 'Personal');
            INSERT INTO ZWAMESSAGE SELECT Z_PK, Z_PK, 'msg'||Z_PK, 700000000+Z_PK, 'Item '||Z_PK FROM ZWACHATSESSION;
        """)
    chat.close()
    return folder


def run(page, url, root, db):
    transfers = []

    def transfer(manager, target_dir, udid, include_media, force_full, password):
        transfers.append(udid)
        assert udid == PHONE and not include_media and not force_full
        manager._begin_transfer(target_dir, udid, include_media, force_full)
        backup(target_dir / udid)
        return udid

    before = db.get_stats()["messages_count"]
    folder = backup(root / "backups" / PHONE)
    devices = [{"name": "iPhone", "udid": PHONE, "connection_type": "USB"}]
    with (
        patch.object(server, "detect_usb_devices", return_value={"devices": devices}),
        patch.object(usb_sync, "is_pymobiledevice3_available", return_value=True),
        patch.object(usb_sync.USBSyncManager, "_run_direct_pymobiledevice3", transfer),
        patch.object(apple_backups, "_backup_roots", return_value=[folder.parent]),
        patch.object(apple_backups, "_local_drive", return_value=True),
    ):
        page.goto(url)
        page.click("[data-view=import]")
        for width in (390, 820, 1230):
            page.set_viewport_size({"width": width, "height": 800})
            assert page.locator(".pick-chats").evaluate("(e) => e.scrollWidth <= e.clientWidth + 1")
        with page.expect_request("**/api/usb/start") as req:
            page.click("#pick-usb-start")
        assert req.value.post_data_json["pick_chats"] and not req.value.post_data_json["include_media"]
        expect(page.locator("#staged-preview-list input")).to_have_count(3)
        expect(page.locator("#staged-import-selected-btn")).to_be_disabled()
        expect(page.locator("#staged-import-btn")).to_be_hidden()
        assert db.get_stats()["messages_count"] == before
        page.fill("#staged-preview-search", "Office")
        page.click("#staged-preview-select-all")
        page.click("#staged-preview-review")
        expect(page.locator("#staged-preview-list input")).to_have_count(2)
        with page.expect_response("**/api/usb/import-staged") as result:
            page.click("#staged-import-selected-btn")
        assert result.value.ok, result.value.text()
        assert db.get_stats()["messages_count"] == before + 2
        assert not db.get_chat_by_jid("private@g.us")
        page.reload()
        page.click("[data-view=import]")
        page.click("#staged-preview-btn")
        expect(page.locator("#staged-preview-list input:checked")).to_have_count(2)
        page.click("#staged-preview-close")
        expect(page.locator("#staged-import-btn")).to_be_hidden()

        page.click("#pick-local-find")
        expect(page.locator("#apple-backup-select")).to_be_visible()
        page.fill("#local-import-password", "not-a-real-password")
        page.select_option("#apple-backup-select", str(folder))
        expect(page.locator("#local-import-password")).to_have_value("")
        expect(page.locator("#apple-text-only")).to_be_checked()
        expect(page.locator("#local-preview-list input")).to_have_count(3)
        expect(page.locator("#local-import-btn")).to_be_hidden()
        expect(page.locator("#local-import-selected-btn")).to_be_disabled()
        page.fill("#preview-chat-search", "Office A")
        page.click("#preview-select-all")
        with page.expect_request("**/api/import/local-path") as importing:
            page.click("#local-import-selected-btn")
        assert importing.value.post_data_json["whatsapp_text_only"] is True
        expect(page.locator("#local-import-result")).to_contain_text("Text-only import")
        assert db.get_stats()["messages_count"] == before + 2
        assert transfers == [PHONE]

        # Exercise a refresh through the real worker and HTTP endpoints. Only
        # the USB transport is simulated. A failed update must stay invisible.
        attempts = []

        def refresh(manager, target_dir, udid, include_media, force_full, password):
            assert udid == PHONE and not include_media and not force_full and not password
            work = manager._picker_destination(target_dir, udid, force_full)
            assert work != target_dir
            attempts.append(manager._begin_transfer(work, udid, include_media, force_full))
            title = "Incomplete transfer" if len(attempts) == 1 else "Updated by retry"
            with closing(sqlite3.connect(work / udid / FID)) as conn:
                conn.execute("UPDATE ZWACHATSESSION SET ZPARTNERNAME=? WHERE Z_PK=1", (title,))
                conn.commit()
            if len(attempts) == 1:
                raise OSError("simulated driver detail to redact")
            return udid

        with patch.object(usb_sync.USBSyncManager, "_run_direct_pymobiledevice3", refresh):
            page.click("#pick-usb-start")
            expect(page.locator("#pick-preview-previous")).to_be_enabled()
            expect(page.locator("#usb-live-log")).not_to_contain_text("driver detail")
            page.click("#pick-preview-previous")
            expect(page.locator("#staged-preview-list")).to_contain_text("Office A")
            expect(page.locator("#staged-preview-list")).not_to_contain_text("Incomplete transfer")
            page.click("#pick-retry")
            expect(page.locator("#staged-preview-list")).to_contain_text("Updated by retry")
            expect(page.locator("#pick-usb-recovery")).to_be_hidden()
            expect(page.locator("#staged-preview-list input:checked")).to_have_count(2)
            assert attempts == [False, False]
            assert db.get_stats()["messages_count"] == before + 2


def check_previous_backup(page, db):
    """An interrupted refresh must never preview, unlock or import the wrong backup."""
    previous = {"path": "staging/previous", "udid": PHONE, "device_name": "Previous iPhone",
                "updated_at": 1746468000, "encrypted": False, "pick_chats": True}
    other = {"path": "staging/other", "udid": "OTHER-02", "device_name": "Another iPhone",
             "updated_at": 1746554400, "encrypted": True, "pick_chats": True}
    staged = [other, previous]
    job = {"status": "error", "phase": "error", "message": "Cable disconnected",
           "pick_chats": True, "udid": PHONE, "ready_path": "", "previous_path": previous["path"]}
    previews, imports = [], []

    def preview(route):
        previews.append(route.request.post_data_json)
        route.fulfill(json={"chats": [{"jid": "old@g.us", "name": "Previous chat", "message_count": 2}]})

    def retry(route):
        job.update(status="running", phase="preparing", protected_backup=True, message="Updating", previous_path="")
        route.fulfill(json=job)

    page.route("**/api/usb/status", lambda route: route.fulfill(json=job))
    page.route("**/api/usb/staged", lambda route: route.fulfill(json={"staged": staged}))
    page.route("**/api/usb/start", retry)
    page.route("**/api/import/preview-ios", preview)
    page.route("**/api/usb/import-staged", lambda route: (imports.append(route.request.url), route.abort()))
    before = db.get_stats()["messages_count"]
    page.reload()
    page.click("[data-view=import]")
    offline = page.locator("#pick-preview-previous")
    details = page.locator("#pick-recovery-details")
    expect(offline).to_be_enabled()
    expect(details).to_contain_text("Previous iPhone")
    expect(details).to_contain_text("2025")
    for width in (390, 1230):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.locator("#pick-usb-recovery").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    assert not previews

    # A different device's staged password must never be reused or submitted.
    page.select_option("#staged-backup-select", other["path"])
    page.fill("#staged-password", "synthetic-other")
    offline.press("Enter")
    expect(page.locator("#staged-preview-list")).to_contain_text("Previous chat")
    assert previews == [{"path": previous["path"], "backup_password": None}]
    expect(page.locator("#staged-import-btn")).to_be_hidden()
    expect(page.locator("#staged-import-selected-btn")).to_be_disabled()

    # Retry the phone identified in the recovery panel, even with a different
    # manual UDID and passwords entered for a different phone.
    refresh = page.locator("#pick-refresh-password")
    expect(refresh).to_be_hidden()
    page.click("summary:has-text('Advanced (Device UDID)')")
    page.fill("#usb-udid", other["udid"])
    expect(page.locator("#usb-password")).to_be_visible()
    page.fill("#usb-password", "synthetic-full-backup")
    expect(refresh).to_have_attribute("autocomplete", "off")
    page.click("#show-refresh-password")
    refresh.fill("synthetic-other-refresh")
    with page.expect_request("**/api/usb/start") as request:
        page.click("#pick-retry")
    assert request.value.post_data_json == {
        "udid": PHONE, "pick_chats": True, "incremental": True, "include_media": False, "password": None,
    }
    expect(page.locator("#pick-recovery-title")).to_contain_text("protected")
    expect(refresh).to_have_value("")
    expect(refresh).to_be_disabled()
    expect(offline).to_be_hidden()
    expect(page.locator("#usb-udid")).to_have_value(other["udid"])
    phase = page.locator("#usb-phase-badge")
    expect(phase).to_have_text("Preparing backup")
    job.update(phase="verifying")
    expect(phase).to_have_text("Verifying backup")
    previous["encrypted"] = True
    job.update(status="cancelled", phase="cancelled", message="Stopped", previous_path=previous["path"])
    expect(details).to_contain_text("Encrypted")
    expect(offline).to_be_enabled()
    password = page.locator("#staged-password")
    password.fill("synthetic-forgotten")
    offline.click()
    expect(password).to_have_value("")
    expect(password).to_be_focused()
    assert len(previews) == 1

    # Early verification is optional and bound to the selected iPhone.
    page.route("**/api/usb/devices", lambda route: route.fulfill(json={"devices": [other, previous]}))
    page.click("#usb-detect-btn")
    expect(refresh).to_be_hidden()
    page.select_option("#usb-device-select", other["udid"])
    page.click("#show-refresh-password")
    refresh.fill("synthetic-other-refresh")
    page.select_option("#usb-device-select", PHONE)
    expect(refresh).to_have_value("")
    expect(page.locator("#pick-refresh-device")).to_contain_text("Previous iPhone")
    page.route("**/api/usb/start", lambda route: route.fulfill(json=job), times=3)
    page.click("#show-staged-password")
    password.fill("synthetic-preview")
    page.click("#show-usb-password")
    page.fill("#usb-password", "synthetic-full-backup")
    with page.expect_request("**/api/usb/start") as request:
        page.click("#pick-usb-start")
    assert request.value.post_data_json["password"] is None
    page.click("#show-refresh-password")
    for button in ("#pick-usb-start", "#pick-retry"):
        refresh.fill(" synthetic verification ")
        with page.expect_request("**/api/usb/start") as request:
            page.click(button)
        assert request.value.post_data_json["udid"] == PHONE
        assert request.value.post_data_json["password"] == " synthetic verification "
        expect(refresh).to_have_value("")
        expect(page.locator("#usb-password")).to_have_value("")
        expect(password).to_have_value("")

    # Reusing the path with a different timestamp invalidates the displayed
    # recovery choice. Leave the new snapshot for explicit review.
    previous.update(encrypted=False, updated_at=1746640800)
    offline.click()
    expect(page.locator("#pick-usb-result")).to_contain_text("previous backup changed")
    expect(offline).to_be_hidden()
    assert len(previews) == 1 and not imports and db.get_stats()["messages_count"] == before


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        root = Path(tmp)
        with synthetic_vault(root / "vault") as (url, db):
            browser = pw.chromium.launch(executable_path=which("google-chrome") or which("chromium"))
            try:
                page = browser.new_page()
                page.set_default_timeout(7000)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                run(page, url, root, db)
                check_previous_backup(page, db)
                assert not errors, errors
            finally:
                browser.close()
    print("Passed USB selection, remembered choices, local Apple backup import and interrupted refresh recovery.")


if __name__ == "__main__":
    main()
