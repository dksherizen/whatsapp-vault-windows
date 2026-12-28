"""Run live AI archive refreshes against a synthetic local vault and filtered shared copy."""

from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from checks.browser_smoke import synthetic_vault

UPDATE = "**/api/ai-archive/rebuild"


def run_update(page, db, button, *, full=False, pause=False):
    held = []
    if pause:
        page.route(UPDATE, lambda route: held.append(route), times=1)
    with page.expect_response(UPDATE) as result:
        with page.expect_request(UPDATE):
            page.locator(button).press("Enter")
        if pause:
            expect(page.locator("[data-archive-update]:disabled")).to_have_count(4)
            expect(page.locator("#ai-refresh-result")).to_contain_text("Checking for changed months")
            held.pop().continue_()
    assert result.value.ok, result.value.text()
    assert result.value.request.post_data_json == {"full_rebuild": full, "expected_filter": db.get_sync_filter()}
    expect(page.locator("[data-archive-update]:disabled")).to_have_count(0)
    reports = result.value.json()
    return reports["local_report"], reports["sync_folder_report"]


def exercise(page, db, shared):
    page.click("[data-view=exports]")
    expect(page.locator("#ai-live-label")).to_contain_text("Shared")
    result = page.locator("#ai-refresh-result")
    local_row = result.locator("div", has_text="Local")
    shared_row = result.locator("div", has_text="Shared")

    local, mirror = run_update(page, db, "#ai-rebuild-btn", full=True)
    assert local["messages_indexed"] == 1 and mirror["messages_indexed"] == 1
    expect(result).to_contain_text("Full rebuild complete")
    expect(local_row).to_contain_text("1 month rebuilt · 1 message indexed")
    expect(shared_row).to_contain_text("1 month rebuilt · 1 message indexed")
    expect(result).not_to_contain_text("reused")

    local, mirror = run_update(page, db, "#ai-refresh-btn", pause=True)
    assert local["months_reused"] == 1 and local["messages_reused"] == 1
    assert mirror["messages_reused"] == 1 and local["files_written"] == mirror["files_written"] == 0
    expect(local_row).to_contain_text("1 of 1 month reused · 1 of 1 message reused · 0 files written")
    expect(shared_row).to_contain_text("1 of 1 message reused")
    for width in (390, 920, 1280):
        page.set_viewport_size({"width": width, "height": 840})
        assert page.locator("#ai-live-card").evaluate("e => e.scrollWidth <= e.clientWidth + 1")

    # The excluded chat gained one month. Neither archive may include it.
    db.insert_message(chat_jid="team@g.us", chat_title="Design team", timestamp=1731628800,
                      sender_name="Dana", body="Local November project")
    page.click("[data-view=overview]")
    local, mirror = run_update(page, db, "#ov-refresh-ai")
    assert local["months_reused"] == 1 and local["files_written"] == 0 and local["messages_indexed"] == 1
    assert mirror["messages_indexed"] == 1 and mirror["files_written"] == 0
    expect(page.locator("#ov-ai-refresh-result")).to_contain_text("1 of 1 month reused · 1 of 1 message reused")
    assert not list((shared / "ai-archive").rglob("2024-11.*"))

    # A missing shared destination must not leave the earlier success visible.
    page.click("[data-view=exports]")
    offline = shared.with_name("offline")
    shared.rename(offline)
    page.click("#ai-refresh-btn")
    expect(result).to_contain_text("Archive update incomplete")
    expect(result).not_to_contain_text("Refresh complete")
    expect(page.locator("#ai-rebuild-btn")).to_be_enabled()
    offline.rename(shared)

    # An edit made while a request is pending invalidates the old report.
    held = []
    page.route(UPDATE, lambda route: held.append(route), times=1)
    with page.expect_request(UPDATE):
        page.click("#ai-refresh-btn")
    page.click("[data-subtab=privacy]")
    page.click("#scope-mode-all")
    held.pop().continue_()
    page.wait_for_load_state("networkidle")
    expect(result).to_be_empty()
    page.click("[data-subtab=ai]")
    page.click("#ai-refresh-btn")
    expect(page.locator("#scope-save-btn")).to_be_focused()
    page.click("#scope-discard-btn")
    expect(page.locator("#scope-unsaved")).to_be_hidden()

    # Exercise automatic refresh feedback from a real, local text import.
    page.click("[data-view=import]")
    page.click("#other-importers-drawer summary")
    with page.expect_response("**/api/import/upload") as imported:
        page.set_input_files("#file-upload-input", {
            "name": "WhatsApp Chat with Demo.txt", "mimeType": "text/plain",
            "buffer": b"2024-12-15, 09:15 - Demo: December note\n",
        })
    assert imported.value.ok, imported.value.text()
    report = imported.value.json()["hooks"]["ai_archive"]
    assert report["messages_reused"] == 1 and report["messages_indexed"] == 1
    expect(page.locator("#upload-result")).to_contain_text("Local AI archive updated. 1 of 1 month reused")

    # A rule change from a different window must require a fresh review.
    page.click("[data-view=exports]")
    page.click("[data-subtab=ai]")
    expect(page.locator("#ai-live-label")).to_contain_text("Shared")
    expect(page.locator("#ai-copy-review")).to_be_enabled()
    expect(page.locator("#ai-review-prompt")).to_contain_text("media_ai_text")
    expect(page.locator("#ai-folder-card")).to_be_hidden()
    db.set_sync_filter(mode="selected", allowed_chat_ids=[])
    with page.expect_response(UPDATE) as stale:
        page.click("#ai-refresh-btn")
    assert stale.value.status == 409
    expect(page.locator("#scope-discard-btn")).to_be_focused()
    expect(result).to_be_empty()


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        root = Path(tmp).resolve()
        shared = root / "shared"
        shared.mkdir()
        with synthetic_vault(root / "vault") as (url, db):
            db.set_sync_filter(mode="selected", allowed_chat_ids=[db.get_chat_by_jid("1")["id"]])
            db.set_setting("sync_folder", str(shared))
            browser = pw.chromium.launch(executable_path=which("google-chrome") or which("chromium"))
            try:
                page = browser.new_page()
                page.set_default_timeout(7000)
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(url)
                exercise(page, db, shared)
                assert not errors, errors
            finally:
                browser.close()
    print("Passed full, unchanged, incremental and automatic archive updates, failure and privacy handling.")


if __name__ == "__main__":
    main()
