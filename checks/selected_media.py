"""Exercise local attachment import and a simulated second USB transfer in Chromium."""

import hashlib
import plistlib
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from checks.browser_smoke import synthetic_vault
from checks.phone_import import DOMAIN, FID, PHONE, backup
from whatsapp_vault import usb_sync

PLAN = "**/api/import/media-plan"
COMMIT = "**/api/import/selected-media"
PHOTO = b"Synthetic office photo"
VIDEO = b"Synthetic office video"
PRIVATE = b"Synthetic excluded photo"


def media_backup(folder, *, staged=False, approved=None):
    backup(folder)
    with (
        closing(sqlite3.connect(folder / "Manifest.db")) as manifest,
        closing(sqlite3.connect(folder / FID)) as chat,
    ):
        manifest.execute("ALTER TABLE Files ADD COLUMN file BLOB")
        chat.executescript("""
            ALTER TABLE ZWAMESSAGE ADD COLUMN ZMESSAGETYPE INTEGER DEFAULT 0;
            ALTER TABLE ZWAMESSAGE ADD COLUMN ZMEDIAITEM INTEGER;
            CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT,
                ZFILESIZE INTEGER, ZTITLE TEXT);
        """)
        for mid, cid, kind, name, content in (
            (10, 1, 1, "office1@g.us/example.jpg", PHOTO),
            (11, 1, 2, "office1@g.us/example.mp4", VIDEO),
            (12, 3, 1, "private@g.us/example.jpg", PRIVATE),
        ):
            relative = "Message/Media/" + name
            fid = hashlib.sha1((DOMAIN + "-" + relative).encode()).hexdigest()
            blob = plistlib.dumps({"$objects": [{"Size": len(content)}]}, fmt=plistlib.FMT_BINARY)
            manifest.execute("INSERT INTO Files VALUES(?,?,?,1,?)", (fid, DOMAIN, relative, blob))
            if not staged and (approved is None or fid in approved):
                (folder / fid[:2]).mkdir(exist_ok=True)
                (folder / fid[:2] / fid).write_bytes(content)
            chat.execute("INSERT INTO ZWAMEDIAITEM VALUES(?,?,?,?)", (mid, "Media/" + name, len(content), name))
            chat.execute("INSERT INTO ZWAMESSAGE VALUES(?,?,?,?,?,?,?)",
                         (mid, cid, f"att-{mid}", 700000000 + mid, "Attachment", kind, mid))
        manifest.commit()
        chat.commit()
    if staged:
        usb_sync._write_checkpoint(folder.parent, PHONE, b"database")
    return folder


def local_import(page, db, source):
    page.click("#other-importers-drawer summary")
    page.fill("#local-import-path", str(source))
    page.check("#apple-text-only")
    page.click("#local-preview-btn")
    choices = page.locator("#local-media-options")
    expect(choices).to_be_visible()
    expect(choices.locator("input:checked")).to_have_count(0)
    page.locator("#local-preview-list label", has_text="Office A").click()
    photo = choices.locator('[value="photos"]')
    audio = choices.locator('[value="audio"]')
    preview = page.locator("#local-media-plan")
    confirm = page.locator("#local-media-confirm")
    audio.check()
    expect(page.locator("#local-import-selected-btn")).to_be_hidden()
    preview.click()
    expect(page.locator("#local-media-info")).to_contain_text("No files")
    expect(confirm).to_be_disabled()
    audio.uncheck()
    photo.check()
    # A delayed preview cannot authorize a different selection.
    held = []
    page.route(PLAN, lambda route: held.append(route), times=1)
    with page.expect_request(PLAN):
        preview.click()
    expect(preview).to_be_disabled()
    page.fill("#local-import-password", "temporary synthetic password")
    held.pop().fulfill(json={"plan_token": "stale", "media_files": 9, "media_bytes": 12,
                            "free_bytes": 99, "unknown_sizes": 0, "unavailable": 0, "requires_usb": False})
    page.wait_for_load_state("networkidle")
    expect(confirm).to_be_hidden()
    expect(choices).not_to_contain_text("temporary synthetic password")
    page.fill("#local-import-password", "")
    preview.click()
    expect(confirm).to_be_enabled()
    page.locator("#local-preview-list label", has_text="Office B").click()
    expect(confirm).to_be_hidden()
    page.locator("#local-preview-list label", has_text="Office B").click()
    with page.expect_response(PLAN) as planned:
        preview.press("Enter")
    assert planned.value.ok, planned.value.text()
    plan = planned.value.json()
    assert plan["media_files"] == 1 and not plan["requires_usb"]
    expect(page.locator("#local-media-info")).to_contain_text("free")
    for width in (390, 1120, 1320):
        page.set_viewport_size({"width": width, "height": 820})
        assert choices.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    with page.expect_response(COMMIT) as response:
        confirm.click()
    assert response.value.ok, response.value.text()
    sent = response.value.request.post_data_json
    assert sent["plan_token"] == plan["plan_token"]
    assert sent["selected_chat_jids"] == ["office1@g.us"] and sent["media_types"] == ["photos"]
    assert sent["remember_selection"] and "expected_filter" in sent
    expect(page.locator("#local-import-result")).to_be_visible()
    assert db.get_media(hashlib.sha256(PHOTO).hexdigest())
    for excluded in (VIDEO, PRIVATE):
        assert not db.get_media(hashlib.sha256(excluded).hexdigest())
    assert not db.get_chat_by_jid("private@g.us")


def staged_import(page, db, staged):
    # Exercise the real USB worker, replacing only the phone transport.
    page.click("#staged-preview-btn")
    page.locator("#staged-preview-list label", has_text="Office A").click()
    choices = page.locator("#staged-media-options")
    info = page.locator("#staged-media-info")
    confirm = page.locator("#staged-media-confirm")
    choices.locator('[value="photos"]').check()
    with page.expect_response(PLAN) as photos:
        page.click("#staged-media-plan")
    assert photos.value.ok, photos.value.text()
    saved = photos.value.json()
    assert saved["already_saved"] == 1 and saved["media_files"] == 0
    expect(info).to_contain_text("No USB transfer needed")
    expect(info).to_contain_text("Uncheck all attachment types")
    expect(page.locator("#staged-media-notice")).to_be_hidden()
    expect(confirm).to_be_disabled()
    choices.locator('[value="videos"]').check()
    expect(info).to_be_empty()
    expect(page.locator("#staged-import-selected-btn")).to_be_hidden()
    expect(page.locator("#staged-media-notice")).to_contain_text("second full Apple backup")
    # The video would fit once, but not alongside the temporary copy.
    short = dict(saved, media_files=1, media_bytes=len(VIDEO), free_bytes=len(VIDEO),
                 working_bytes=2 * len(VIDEO), requires_usb=True)
    page.route(PLAN, lambda route: route.fulfill(json=short), times=1)
    page.click("#staged-media-plan")
    expect(info).to_contain_text("Free up disk space")
    expect(confirm).to_be_disabled()
    with page.expect_response(PLAN) as response:
        page.click("#staged-media-plan")
    assert response.value.ok, response.value.text()
    plan = response.value.json()
    assert plan["requires_usb"] and plan["media_files"] == 1 and plan["already_saved"] == 1
    assert plan["media_bytes"] == len(VIDEO) and plan["working_bytes"] == 2 * len(VIDEO)
    expect(info).to_contain_text("1 file to import · 1 already saved")
    expect(info).to_contain_text(f"{2 * len(VIDEO)} B of disk space needed")
    expect(confirm).to_contain_text("Second USB Transfer")
    expect(confirm).to_be_enabled()
    release = Event()

    def transfer(manager, root, device, include_media, force_full, password, *, selected_file_ids):
        assert device == PHONE and include_media and force_full and password is None
        assert selected_file_ids == {hashlib.sha1(f"{DOMAIN}-Message/Media/office1@g.us/example.mp4".encode()).hexdigest()}
        assert release.wait(15)
        media_backup(root / device, approved=selected_file_ids)
        return device

    before = {path: path.read_bytes() for path in staged.iterdir() if path.is_file()}
    with (
        patch.object(usb_sync, "is_pymobiledevice3_available", return_value=True),
        patch.object(usb_sync.USBSyncManager, "_run_direct_pymobiledevice3", transfer),
    ):
        try:
            with page.expect_response(COMMIT) as result:
                confirm.click()
            assert result.value.ok, result.value.text()
            payload = result.value.request.post_data_json
            assert payload["media_types"] == ["photos", "videos"] and payload["plan_token"] == plan["plan_token"]
            expect(page.locator("#pick-usb-progress")).to_contain_text("second iPhone transfer")
            expect(page.locator("#staged-preview-btn")).to_be_disabled()
        finally:
            release.set()
        expect(page.locator("#usb-phase-badge")).to_have_text("Completed")
    expect(page.locator("#usb-progress-msg")).to_contain_text("Imported")
    expect(page.locator("#staged-preview-panel")).to_be_hidden()
    assert before == {path: path.read_bytes() for path in staged.iterdir() if path.is_file()}
    assert db.get_media(hashlib.sha256(VIDEO).hexdigest())
    assert not db.get_media(hashlib.sha256(PRIVATE).hexdigest())

    # Even when the status headline is short, include the worker's partial report.
    partial = {"status": "completed", "phase": "completed", "pick_chats": True,
               "message": "Import finished.", "last_report": {
                   "media_unavailable": 1, "detail": "One selected attachment was unavailable."}}
    page.route("**/api/usb/status", lambda route: route.fulfill(json=partial), times=1)
    page.click("[data-view=import]")
    expect(page.locator("#usb-progress-msg")).to_contain_text("Import finished. One selected attachment was unavailable.")
    expect(page.locator("#usb-progress-msg")).to_contain_text("retry missing files")


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        root = Path(tmp)
        source = media_backup(root / "backups" / PHONE)
        staged = media_backup(root / "vault" / "usb_staging" / ".pick-chats" / PHONE, staged=True)
        with synthetic_vault(root / "vault") as (url, db):
            browser = pw.chromium.launch(executable_path=which("google-chrome") or which("chromium"))
            try:
                page = browser.new_page()
                page.set_default_timeout(7000)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                for endpoint in ("**/api/usb/start", "**/api/usb/import-staged", "**/api/import/local-path"):
                    page.route(endpoint, lambda route: (errors.append(route.request.url), route.abort()))
                page.goto(url)
                page.click("[data-view=import]")
                local_import(page, db, source)
                staged_import(page, db, staged)
                assert not errors, errors
            finally:
                browser.close()
    print("Passed selected attachment import, stale preview and explicit second USB confirmation.")


if __name__ == "__main__":
    main()
