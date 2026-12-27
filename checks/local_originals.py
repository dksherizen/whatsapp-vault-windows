"""Exercise the offline attachment source picker with synthetic Apple backups in Chromium."""

import hashlib
import plistlib
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from checks.browser_smoke import synthetic_vault
from checks.phone_import import FID, PHONE
from checks.selected_media import COMMIT, PHOTO, PLAN, PRIVATE, VIDEO, media_backup
from whatsapp_vault import apple_backups, usb_sync

SOURCES = "**/api/import/media-sources"


def exercise(page, db, staged, source, encrypted):
    page.click("[data-view=import]")
    page.click("#staged-preview-btn")
    page.locator("#staged-preview-list label", has_text="Office A").click()
    choices = page.locator("#staged-media-options")
    find = page.get_by_role("button", name="Find Local Originals")
    select = page.get_by_role("combobox", name="Attachment source", exact=True)
    password = page.locator("#staged-originals-password")
    preview = page.locator("#staged-media-plan")
    confirm = page.locator("#staged-media-confirm")
    info = page.locator("#staged-media-info")
    notice = page.locator("#staged-media-notice")
    photos = choices.locator('[value="photos"]')
    videos = choices.locator('[value="videos"]')
    expect(find).to_be_hidden()
    photos.check()
    expect(select).to_be_hidden()

    # Late discovery after cancelling the selection must not reopen a source.
    held = []
    page.route(SOURCES, lambda route: held.append(route), times=1)
    with page.expect_request(SOURCES):
        find.click()
    expect(preview).to_be_disabled()
    photos.uncheck()
    photos.check()
    held.pop().continue_()
    page.wait_for_load_state("networkidle")
    expect(select).to_be_hidden()

    # A miss cannot silently fall back to USB.
    with patch.object(apple_backups, "_backup_roots", return_value=[]):
        find.click()
        expect(page.locator("#staged-originals-status")).to_contain_text("No local backup")
    expect(preview).to_be_disabled()
    expect(select).to_have_value("")

    with page.expect_response(SOURCES) as found:
        find.click()
    assert found.value.ok, found.value.text()
    assert found.value.request.post_data_json == {"path": str(staged)}
    paths = {item["path"] for item in found.value.json()["sources"]}
    assert paths == {str(source), str(encrypted)}
    expect(select).to_have_value("")
    select.select_option(str(encrypted))
    expect(password).to_be_visible()
    expect(preview).to_be_disabled()
    password.fill("separate synthetic password")
    expect(preview).to_be_enabled()
    expect(page.locator("#staged-password")).to_have_value("")
    select.select_option("usb")
    expect(password).to_have_value("")
    expect(password).to_be_hidden()
    expect(notice).to_contain_text("second full Apple backup")
    with page.expect_response(PLAN) as usb:
        preview.click()
    assert usb.value.ok, usb.value.text()
    assert not {"originals_path", "originals_password"}.intersection(usb.value.request.post_data_json)
    expect(confirm).to_be_enabled()

    # An explicit change of source invalidates even a successful USB review.
    select.select_option(str(source))
    expect(confirm).to_be_hidden()
    expect(notice).to_contain_text("Sample iPhone")
    expect(notice).to_contain_text("No USB transfer")
    expect(page.locator("#staged-originals-path")).to_have_text(str(source))
    videos.check()
    for width in (390, 920, 1320):
        page.set_viewport_size({"width": width, "height": 820})
        assert choices.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    with page.expect_response(PLAN) as result:
        preview.press("Enter")
    assert result.value.ok, result.value.text()
    plan = result.value.json()
    assert plan["local_originals"] and not plan["requires_usb"]
    assert plan["unavailable"] == 1 and plan["media_files"] == 1
    assert plan["working_bytes"] == len(PHOTO)
    request = result.value.request.post_data_json
    assert request == {
        "path": str(staged), "backup_password": None, "selected_chat_jids": ["office1@g.us"],
        "media_types": ["photos", "videos"], "originals_path": str(source), "originals_password": None,
    }
    expect(confirm).to_have_text("Import Without USB")
    expect(info).to_contain_text("1 unavailable")
    expect(info).to_contain_text("1 without a backup checksum")
    assert db.get_chat_by_jid("office1@g.us") is None

    # Replacing the local snapshot must require review again, with no USB retry.
    (source / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished", "Revision": 2}))
    with page.expect_response(COMMIT) as replaced:
        confirm.click()
    assert replaced.value.status == 409
    expect(page.locator("#staged-import-result")).to_contain_text("changed")
    expect(select).to_have_value(str(source))
    expect(confirm).to_be_hidden()
    assert db.get_chat_by_jid("office1@g.us") is None
    with page.expect_response(PLAN) as updated:
        preview.click()
    assert updated.value.ok, updated.value.text()
    token = updated.value.json()["plan_token"]
    assert token != plan["plan_token"]
    with page.expect_response(COMMIT) as imported:
        confirm.click()
    assert imported.value.ok, imported.value.text()
    payload = imported.value.request.post_data_json
    assert all(payload[key] == value for key, value in request.items())
    assert payload["plan_token"] == token and "expected_filter" in payload
    assert payload["remember_selection"] and "usb" not in imported.value.json()
    expect(page.locator("#staged-import-result")).to_contain_text("No USB transfer")
    expect(page.locator("#staged-preview-panel")).to_be_hidden()
    assert db.search_messages("freshtext") and not db.search_messages("oldertext")
    assert db.get_media(hashlib.sha256(PHOTO).hexdigest())
    for excluded in (VIDEO, PRIVATE):
        assert not db.get_media(hashlib.sha256(excluded).hexdigest())
    assert not db.get_chat_by_jid("private@g.us")


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        root = Path(tmp).resolve()
        backups = root / "Apple backups" / ("long folder " * 5 + "test")
        staged = media_backup(root / "vault" / "usb_staging" / ".pick-chats" / PHONE, staged=True)
        source = media_backup(backups / PHONE)
        encrypted = media_backup(backups / "encrypted")
        other = media_backup(backups / "other")
        for folder, device in ((encrypted, PHONE), (other, "DIFFERENT-02")):
            (folder / "Manifest.plist").write_bytes(plistlib.dumps({
                "IsEncrypted": folder == encrypted, "Lockdown": {"UniqueDeviceID": device},
            }))
        for folder, text in ((source, "oldertext"), (staged, "freshtext")):
            with closing(sqlite3.connect(folder / FID)) as conn:
                conn.execute("UPDATE ZWAMESSAGE SET ZTEXT=? WHERE Z_PK=1", (text,))
                if folder == source:
                    # Same file path, different message. Only the photo matches.
                    conn.execute("UPDATE ZWAMESSAGE SET ZSTANZAID='stale' WHERE Z_PK=11")
                conn.commit()
        with (
            patch.object(apple_backups, "_backup_roots", return_value=[backups]),
            patch.object(apple_backups, "_local_drive", return_value=True),
            patch.object(usb_sync.USBSyncManager, "start_selected_media") as usb,
            synthetic_vault(root / "vault") as (url, db),
        ):
            browser = pw.chromium.launch(executable_path=which("google-chrome") or which("chromium"))
            try:
                page = browser.new_page()
                page.set_default_timeout(7000)
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(url)
                exercise(page, db, staged, source, encrypted)
                usb.assert_not_called()
                assert not errors, errors
            finally:
                browser.close()
    print("Passed local originals discovery, password isolation and attachment import without a USB transfer.")


if __name__ == "__main__":
    main()
