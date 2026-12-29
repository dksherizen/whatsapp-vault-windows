"""Optional browser regression check. Run from the repo via python -m checks.browser_smoke."""

from contextlib import contextmanager
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer


@contextmanager
def synthetic_vault(root):
    app = VaultApp(VaultConfig(root))
    db = app.db
    with db.bulk_write():
        for i in range(723):
            db.insert_message(
                chat_jid="team@g.us", chat_title="Design team", timestamp=1726012800 + i * 3600,
                body="Project update " + str(i), sender_name="Dana", from_me=i % 2 == 0,
                refresh_chat_stats=False,
            )
        db.insert_message(chat_jid="1", chat_title="Pat", timestamp=1726012801,
                          body="Another conversation", sender_name="Pat")
    db.refresh_all_chat_stats()
    server = VaultHTTPServer(app)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.launch_url, db
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        app.close()


def check_search_keyboard(page):
    search = page.locator("#fts-search-input")
    hits = page.locator(".search-hit")
    page.keyboard.press("Control+f")
    expect(search).to_be_focused()
    search.fill("project")
    page.keyboard.press("ArrowDown")  # Also works during the typing delay.
    expect(hits.first).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(hits.nth(1)).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator(".matched")).to_be_focused()
    expect(page.locator(".matched")).to_contain_text("update 721")
    page.keyboard.press("Escape")
    expect(hits.nth(1)).to_be_focused()
    page.keyboard.press("Escape")
    expect(search).to_be_focused()
    page.keyboard.press("Enter")
    expect(hits.nth(1)).to_be_focused()

    # A late timeline must not pull focus out of a newer search.
    held = []
    timeline = "**/api/chats/*/timeline?position=around*"
    page.route(timeline, lambda route: held.append(route), times=1)
    with page.expect_request(timeline):
        page.keyboard.press("Enter")
    page.keyboard.press("Control+f")
    search.fill("Another")
    held.pop().continue_()
    expect(page.locator("#message-timeline")).to_have_attribute("aria-busy", "false")
    expect(search).to_be_focused()
    expect(hits).to_have_count(1)

    # A response from the previous query or wider scope cannot repopulate the list.
    delayed = "**/api/search?*"
    page.route(delayed, lambda route: held.append(route), times=1)
    with page.expect_request(delayed) as request:
        search.fill("conversation")
    assert "preview=1" in request.value.url
    search.fill("Another conversation")
    page.check("#fts-scope-chat")
    expect(page.locator("#search-results-title")).to_have_text("No matching messages found")
    held.pop().continue_()
    page.wait_for_load_state("networkidle")
    expect(hits).to_have_count(0)
    page.uncheck("#fts-scope-chat")
    expect(hits).to_have_count(1)
    page.click("#fts-clear-btn")
    expect(search).to_be_focused()
    expect(page.locator("#search-results-panel")).to_be_hidden()


def check_history(page):
    page.click('[data-view="chats"]')
    expect(page.locator(".bubble").last).to_contain_text("update 722")
    page.locator("#message-timeline").evaluate("el => el.scrollTop = 0")
    expect(page.locator(".bubble").first).to_contain_text("update 523")
    expect(page.locator(".bubble").nth(100)).to_be_in_viewport()
    page.click("#history-bottom")
    expect(page.locator(".bubble").last).to_contain_text("update 722")
    page.click("#history-first")
    expect(page.locator(".bubble").first).to_contain_text("update 0")
    check_search_keyboard(page)
    page.fill("#fts-search-input", "project")
    page.click("#fts-more-btn")
    expect(page.locator(".search-hit")).to_have_count(160)
    expect(page.locator(".search-hit").nth(80)).to_be_focused()
    page.locator(".search-hit").last.click()
    expect(page.locator(".matched")).to_contain_text("update 563")
    expect(page.locator(".matched")).to_be_in_viewport()
    page.click("#fts-show-btn")
    expect(page.locator(".search-hit").last).to_be_focused()
    page.click("#fts-clear-btn")
    page.fill("#history-date", "2024-09-20")
    expect(page.locator("#history-day")).to_contain_text("Sep 20")
    page.fill("#fts-search-input", "Another conversation")
    page.locator(".search-hit").first.click()
    expect(page.locator(".matched")).to_contain_text("Another conversation")
    for width in [1320, 1100, 860, 768, 390]:
        page.set_viewport_size(dict(width=width, height=844))
        assert page.evaluate("""() => ["html", ".chat-detail-pane", ".timeline-controls", ".search-strip"]
            .every(sel => {
                const el = document.querySelector(sel);
                return el.clientWidth >= el.scrollWidth;
            })"""), f"Horizontal overflow at {width}px"


def check_chat_list(page, db):
    with db.bulk_write():
        last_id = db.upsert_chat("910000", title="Oldest & final")
        for i in range(5010):
            db.upsert_chat(str(920000 + i), title=f"Archive {i:04d}")
    page.click("[data-view=chats]")
    sidebar = page.locator("#chat-list")
    rows = sidebar.locator(".chat-row")
    expect(rows.first).to_contain_text("Design team")
    assert 1 < rows.count() < 60

    # Jump to the middle, then the end. Neither move should mount thousands of rows.
    sidebar.evaluate("el => el.scrollTop = el.scrollHeight / 2")
    expect(sidebar.locator('[data-index="2506"]')).to_be_in_viewport()
    sidebar.evaluate("el => el.scrollTop = el.scrollHeight")
    oldest = sidebar.locator(f'[data-chat-id="{last_id}"]')
    expect(oldest).to_be_in_viewport()
    assert rows.count() < 60
    row = oldest.element_handle()
    offset = sidebar.evaluate("el => el.scrollTop")
    oldest.click()
    expect(oldest).to_have_attribute("aria-current", "true")
    expect(page.locator("#active-chat-title")).to_have_text("Oldest & final")
    assert row.evaluate("el => el.isConnected")
    assert sidebar.evaluate("el => el.scrollTop") == offset
    oldest.press("Home")
    expect(sidebar.locator('[data-index="0"]')).to_be_focused()
    page.keyboard.press("End")
    expect(oldest).to_be_focused()
    expect(oldest).to_have_class("chat-row active")
    page.fill("#chat-filter-input", "Oldest &")
    expect(rows).to_have_count(1)
    expect(oldest).to_be_in_viewport()
    page.click('[data-kind="groups"]')
    expect(sidebar).to_contain_text("No archived chats")
    page.click('[data-kind="direct"]')
    expect(oldest).to_have_attribute("aria-current", "true")


def check_usb_picker(page):
    # Use synthetic devices and backups. Never probe a phone or start a real transfer.
    phones = [{"name": "Test iPhone", "udid": "00008000-" + digit * 16} for digit in ("1", "2")]
    responses = iter([
        (200, {"devices": phones}),
        (503, {"error": "USB unavailable"}),
        (200, {"devices": phones[:1]}),
        (200, {"devices": [], "message": "No phone connected"}),
    ])

    def detect(route):
        status, data = next(responses)
        route.fulfill(status=status, json=data)

    page.route("**/api/usb/devices", detect)
    page.route("**/api/usb/start", lambda route: route.fulfill(json={"status": "idle"}))
    staged = [
        {"path": "staging/" + phone["udid"], "udid": phone["udid"], "encrypted": True}
        for phone in phones
    ]
    page.route("**/api/usb/staged", lambda route: route.fulfill(json={"staged": staged}))
    page.route("**/api/import/preview-ios", lambda route: route.fulfill(json={
        "chats": [{"name": "Synthetic chat", "jid": "device-a", "message_count": 1}],
        "total_messages": 1,
    }))
    page.click("[data-view=import]")
    backups = page.locator("#staged-backup-select")
    expect(backups).to_be_visible()
    expect(backups).to_have_value("")
    expect(page.locator("#staged-import-btn")).to_be_disabled()
    backups.select_option(staged[0]["path"])
    password = page.locator("#staged-password")
    password.fill("synthetic")
    page.click("#staged-preview-btn")
    expect(page.locator("#staged-preview-list")).to_contain_text("Synthetic chat")
    page.click("#staged-preview-select-all")
    # The next transfer can reuse the path. Never reuse a preview of the old snapshot.
    staged[0]["updated_at"] = 1234567
    page.click("[data-view=import]")
    expect(password).to_have_value("")
    expect(page.locator("#staged-preview-panel")).to_be_hidden()
    expect(page.locator("#staged-preview-list")).to_be_empty()
    password.fill("synthetic")
    backups.select_option(staged[1]["path"])
    expect(password).to_have_value("")
    expect(page.locator("#staged-import-btn")).to_be_enabled()
    picker = page.locator("#usb-device-select")
    advanced = page.locator("#usb-udid")
    start = page.locator("#usb-start-btn")
    page.click("#usb-detect-btn")
    expect(picker).to_be_visible()
    expect(picker).to_have_value("")
    expect(start).to_be_disabled()
    expect(picker).to_contain_text("22222222")
    picker.select_option(phones[0]["udid"])
    password.fill("saved-only")
    expect(page.locator("#usb-password")).to_be_hidden()
    page.click("#show-usb-password")
    expect(password).to_be_hidden()
    expect(password).to_have_value("")
    page.fill("#usb-password", "synthetic")
    picker.select_option(phones[1]["udid"])
    expect(page.locator("#usb-password")).to_have_value("")
    expect(advanced).to_have_value(phones[1]["udid"])
    with page.expect_request("**/api/usb/start") as request:
        start.click()
    assert request.value.post_data_json["udid"] == phones[1]["udid"]
    assert request.value.post_data_json["include_media"] is True
    page.click("summary:has-text('Advanced (Device UDID)')")
    advanced.fill("")
    expect(start).to_be_disabled()
    advanced.fill(phones[0]["udid"])
    expect(picker).to_have_value(phones[0]["udid"])
    page.click("#usb-detect-btn")
    expect(page.locator("#usb-devices-box")).to_have_text("USB unavailable")
    expect(picker).to_be_hidden()
    expect(advanced).to_have_value("")
    page.click("#usb-detect-btn")
    expect(advanced).to_have_value(phones[0]["udid"])
    expect(picker).to_be_hidden()
    page.click("#usb-detect-btn")
    expect(page.locator("#usb-devices-box")).to_have_text("No phone connected")
    expect(advanced).to_have_value("")


def check_usb_auto_import(page):
    """Remember only an explicitly opted-in USB password for the original phone."""
    start = page.locator("#usb-start-btn")
    remember = page.locator("#usb-remember")
    sent = []

    def finish(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json=dict(status="completed", phase="completed", percent=100, udid="PHONE-A",
                                started_at=len(sent), last_report={"detail": "Imported."}))

    page.route("**/api/usb/start", finish)
    remember.check()
    expect(page.locator("#usb-password")).to_be_visible()
    page.fill("#usb-password", "synthetic")
    start.click()
    expect(page.locator("#usb-auto-note")).to_contain_text("HONE-A")
    expect(page.locator("#usb-password")).to_have_value("")
    start.click()
    expect(start).to_be_enabled()
    assert sent[1]["udid"] == "PHONE-A" and sent[1]["password"] == "synthetic"
    remember.uncheck()
    start.click()
    expect(start).to_be_enabled()
    assert sent[2]["password"] is None and not sent[2]["udid"]
    assert all(job["include_media"] and job["incremental"] for job in sent)
    page.check("#usb-text-only")
    start.click()
    expect(start).to_be_enabled()
    assert sent[-1]["include_media"] is False and sent[-1]["incremental"]
    page.uncheck("#usb-text-only")
    start.click()
    expect(start).to_be_enabled()
    assert sent[-1]["include_media"] is True
    page.unroute("**/api/usb/start", finish)


def check_compact_folder(page, folder):
    page.click("[data-view=exports]")
    page.click("[data-subtab=sync]")
    page.fill("#compact-path", str(folder.resolve()))
    page.click("#compact-save")
    expect(page.locator("#compact-badge")).to_have_text("Automatic")
    expect(page.locator("#compact-result")).to_contain_text("724 messages")
    assert len(list(folder.glob("*.csv"))) >= 1 and not (folder / "media").exists()
    page.click("#compact-save")
    expect(page.locator("#compact-result")).to_contain_text("0 files written")
    page.click("#compact-disconnect")
    expect(page.locator("#compact-badge")).to_have_text("Off")
    assert (folder / "WhatsApp Vault index.md").is_file()
    page.click("[data-subtab=ai]")
    page.click("[data-view=overview]")


def check_updates(page):
    sample = dict(current="1.0.0", latest="1.1.0", phase="available", size=10, received=0, desktop=True)

    def respond(route):
        action = (route.request.post_data_json or {}).get("action")
        if action == "download":
            sample.update(phase="ready", received=10)
        route.fulfill(json=sample)

    page.route("**/api/updates", respond)
    page.click("#update-open")
    expect(page.locator("#update-status")).to_contain_text("v1.1.0 available")
    page.click("#update-action")
    expect(page.locator("#update-action")).to_have_text("Quit Vault and install")
    expect(page.locator("#update-status")).to_contain_text("verified")
    page.click("#update-dialog button[aria-label='Close updates']")
    page.unroute("**/api/updates")


def check_windows_usb(page):
    """Exercise save, opt-in, saved manual start and forget without touching the OS."""
    config = dict(available=True, enabled=False, udid="", include_media=False)

    def configure(route):
        body = route.request.post_data_json
        if body["action"] == "save":
            assert body["password"] == "synthetic"
            config["udid"] = body["udid"]
        elif body["action"] == "forget":
            config.update(udid="", enabled=False, include_media=False)
        else:
            assert "password" not in body
            config["enabled"] = body["enabled"]
            config["include_media"] = body["include_media"]
        route.fulfill(json=config)

    page.route("**/api/usb/automation", configure)
    page.route("**/api/usb/status", lambda route: route.fulfill(json=dict(status="idle", automation=config)))
    page.click("[data-view=import]")
    page.fill("#usb-udid", "PHONE-A")
    expect(page.locator("#usb-windows")).to_be_visible()
    expect(page.locator("#usb-on-connect")).to_be_disabled()
    page.fill("#usb-password", "synthetic")
    page.click("#usb-save-password")
    expect(page.locator("#usb-password")).to_have_value("")
    expect(page.locator("#usb-on-connect")).to_be_enabled()
    page.check("#usb-auto-media")
    expect(page.locator("#usb-on-connect")).to_be_enabled()
    assert config["include_media"] and not config["enabled"]
    page.check("#usb-on-connect")
    expect(page.locator("#usb-auto-scope")).to_contain_text("On for iPhone")
    expect(page.locator("#usb-auto-scope")).to_contain_text("Messages + media")
    with page.expect_request("**/api/usb/start") as request:
        page.click("#usb-start-btn")
    payload = request.value.post_data_json
    assert payload["use_saved"] and payload["password"] is None and payload["udid"] == "PHONE-A"
    assert payload["include_media"]
    page.uncheck("#usb-auto-media")
    expect(page.locator("#usb-auto-scope")).to_contain_text("Messages only")
    page.click("#usb-forget-password")
    expect(page.locator("#usb-on-connect")).to_be_disabled()
    expect(page.locator("#usb-on-connect")).not_to_be_checked()
    expect(page.locator("#usb-auto-media")).to_be_disabled()
    page.fill("#usb-udid", "")
    page.unroute("**/api/usb/status")
    page.unroute("**/api/usb/automation")


def check_backup_phases(page):
    job = dict(status="running", phase="comparing", percent=0, transfer_mode="incremental",
               message="Index sent.", activity_age=75, index_sent_at=page.evaluate("Date.now()/1000-75"),
               logs=["private-path"] * 150, diagnostic_log="Vault safe timeline")
    page.route("**/api/usb/status", lambda route: route.fulfill(json=job))
    page.click("[data-view=import]")
    step = page.locator("#usb-step")
    pct = page.locator("#usb-progress-pct")
    expect(step).to_contain_text("Waiting for changes")
    expect(step).to_contain_text("Incremental requested")
    expect(page.locator("#usb-progress-msg")).to_contain_text("Last USB update 01:15 ago")
    expect(pct).to_have_text("Working…")
    expect(page.locator("#usb-progress-msg")).to_contain_text("Waiting for the iPhone to send changes")
    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {configurable: true,
        value: {writeText: async text => {window.copiedBackup = text}}})""")
    log = page.locator("#usb-live-log")
    expect(log).to_be_visible()
    log.evaluate("node => node.scrollTop = 0")
    job["logs"].append("another private event")
    expect(log).to_contain_text("another private event")
    assert log.evaluate("node => node.scrollTop") == 0
    page.click("#usb-log-details summary")
    page.click("#usb-copy-log")
    assert page.evaluate("window.copiedBackup") == "Vault safe timeline"
    page.click("#usb-copy-full")
    assert page.evaluate("window.copiedBackup") == "\n".join(job["logs"])
    page.evaluate("() => { navigator.clipboard.writeText = async () => {throw new Error('denied')}; }")
    page.click("#usb-copy-log")
    expect(page.locator("#usb-copy-manual")).to_have_value("Vault safe timeline")
    expect(page.locator("#usb-copy-manual")).to_be_visible()
    page.evaluate("delete navigator.clipboard")
    job.update(phase="streaming", kept_files=77000, percent=30)
    expect(page.locator("#usb-progress-msg")).to_contain_text("large transfer")
    expect(log).not_to_be_visible()
    expect(step).to_contain_text("Incremental requested")
    job.update(phase="verifying", mode_confirmed=True)
    expect(step).to_contain_text("Incremental backup")
    job.update(transfer_mode="full", full_reason="iPhone reported a full backup after a request for changes")
    expect(step).to_contain_text("Full backup")
    expect(step).to_contain_text("iPhone reported a full backup")
    expect(step).not_to_contain_text("Incremental requested")
    job.update(phase="moving", percent=50, message="Moving backup files into place: 100 of 200")
    expect(step).to_contain_text("Moving files")
    expect(pct).to_have_text("50.0%")
    job.update(phase="cleanup", percent=0, message="Removing temporary files")
    expect(pct).to_have_text("Working…")
    expect(step).to_contain_text("Cleaning up")
    job.update(status="importing", backup_saved=True, phase="importing", percent=20, message="Importing messages")
    expect(step).to_contain_text("Backup saved · 100%")
    expect(pct).to_have_text("20.0%")
    job.update(status="completed", phase="awaiting_password", percent=100, message="Backup saved.")
    expect(pct).to_have_text("100%")
    expect(step).to_contain_text("Import pending")
    page.unroute("**/api/usb/status")


def check_privacy(page, db):
    # Do not enable a default form while the real provider settings are still in flight.
    held = []
    page.route("**/api/enrich/status", lambda route: held.append(route), times=1)
    with page.expect_request("**/api/enrich/status"):
        page.click("[data-view=exports]")
    expect(page.locator("#enrich-start-btn")).to_be_disabled()
    expect(page.locator("#enrich-save-btn")).to_be_disabled()
    held.pop().continue_()
    expect(page.locator("#enrich-start-btn")).to_be_enabled()
    page.click("[data-subtab=privacy]")
    page.click("#scope-mode-selected")
    expect(page.locator("#scope-mode-selected")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#scope-counter")).to_contain_text("0 of 2")
    page.fill("#scope-patterns-input", "Design")
    expect(page.locator("#scope-counter")).to_contain_text("1 of 2")
    page.get_by_role("button", name="Clear chats and keywords").click()
    expect(page.locator("#scope-patterns-input")).to_have_value("")
    expect(page.locator("#scope-counter")).to_contain_text("0 of 2")
    page.locator("[data-scope-chat-id]").first.check()
    page.click("[data-subtab=sync]")
    page.click("#sync-now-btn")
    expect(page.locator("#scope-unsaved")).to_be_visible()
    page.click("#scope-save-btn")
    expect(page.locator("#scope-privacy-badge")).to_contain_text("Work Chats Only")
    assert db.get_effective_sync_chat_ids() == {1}


def check_privacy_races(page, db):
    from whatsapp_vault.media_enrich import write_enrich_config

    page.wait_for_load_state("networkidle")
    held = []
    page.click("[data-subtab=ai]")
    local = page.locator("#enrich-local-only")
    start = page.locator("#enrich-start-btn")
    provider = page.locator("#enrich-provider")
    expect(page.locator("#enrich-voice-enabled")).to_be_hidden()
    expect(page.locator("#enrich-api-key")).to_be_hidden()
    page.click("#media-enrich-drawer > summary")
    expect(page.locator("#enrich-voice-enabled")).to_be_visible()
    expect(page.locator("#enrich-progress-panel")).to_be_hidden()
    expect(provider).to_be_hidden()
    expect(local).to_be_checked()
    expect(page.locator("#enrich-api-key")).to_be_disabled()
    expect(page.locator("#enrich-images-enabled")).to_be_disabled()
    expect(page.locator("#enrich-scope-note")).to_contain_text("Selected work chats only")

    # A stale form cannot adopt a key saved by another window or change its permissions.
    newest = write_enrich_config(db, {"api_key": "synthetic-secret", "images_enabled": False})
    with page.expect_response("**/api/enrich/start") as response:
        start.click()
    assert response.value.status == 409
    expect(page.locator("#enrich-settings-warning")).to_be_visible()
    expect(start).to_be_disabled()
    assert db.get_setting("enrich_config_revision") == newest["revision"]
    page.click("#enrich-reload-btn")
    expect(local).not_to_be_checked()
    expect(provider).to_be_visible()
    expect(page.locator("#enrich-api-key")).to_be_hidden()
    expect(page.locator("#enrich-images-enabled")).not_to_be_checked()
    page.check("#enrich-images-enabled")
    # A stored provider must not start sending files without a fresh confirmation.
    prompts = []
    def decline(dialog):
        prompts.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", decline)
    start.click()
    assert prompts and "voice notes and photos" in prompts[0] and "selected work chats" in prompts[0]
    assert db.get_setting("enrich_config_revision") == newest["revision"]
    page.click("#enrich-provider > summary")
    expect(page.locator("#enrich-api-key")).to_be_visible()
    expect(page.locator("#enrich-api-key")).to_have_value("")
    with page.expect_request("**/api/enrich/config") as clear:
        page.click("#enrich-clear-key-btn")
    assert clear.value.post_data_json == {"clear_api_key": True, "expected_revision": newest["revision"]}
    expect(local).to_be_checked()
    expect(provider).to_be_hidden()
    expect(page.locator("#enrich-images-enabled")).not_to_be_checked()

    # Hold the single start request until another window changes the saved chat selection.
    # A rejected start must leave the saved provider settings untouched.
    before_start = db.get_setting("enrich_config_revision")
    page.uncheck("#enrich-docs-enabled")
    page.uncheck("#enrich-voice-enabled")
    expect(start).to_be_disabled()
    page.check("#enrich-voice-enabled")
    page.route("**/api/enrich/start", lambda route: held.append(route), times=1)
    with page.expect_request("**/api/enrich/start") as request:
        start.click()
    body = request.value.post_data_json
    assert body["kinds"] == ["voice"]
    assert body["expected_filter"] == db.get_sync_filter()
    assert body["config"]["expected_revision"] == before_start
    assert body["config"]["local_only"] and "api_key" not in body["config"]
    db.set_sync_filter(mode="all")
    held.pop().continue_()
    expect(page.get_by_role("button", name="Reload saved selection")).to_be_visible()
    assert db.get_setting("enrich_config_revision") == before_start
    db.set_sync_filter(mode="selected", allowed_chat_ids=[1])
    page.click("#scope-discard-btn")
    expect(page.locator("#scope-unsaved")).to_be_hidden()

    # Unsaved selection changes still prevent sending a start request.
    page.click("#scope-select-none")
    page.click("[data-subtab=ai]")
    start.click()
    expect(page.locator("#toast-banner")).to_contain_text("Save or discard")
    page.click("#scope-discard-btn")
    expect(page.locator("#scope-unsaved")).to_be_hidden()
    page.wait_for_load_state("networkidle")

    # An older GET must not restore a revoked chat after a newer save.
    before = db.get_sync_filter()
    stale = {"sync_filter": before, "chats": db.list_chats()}
    page.route("**/api/sync/filter", lambda route: held.append(route), times=1)
    page.click("[data-view=exports]")
    page.click("#scope-select-none")
    with page.expect_request(lambda req: req.url.endswith("/api/sync/filter") and req.method == "POST") as save:
        page.click("#scope-save-btn")
    assert save.value.post_data_json["expected_filter"] == before
    expect(page.locator("#scope-unsaved")).to_be_hidden()
    held.pop().fulfill(json=stale)
    page.wait_for_load_state("networkidle")
    expect(page.locator("#scope-counter")).to_contain_text("0 of 2")

    # A disconnected drive leaves the stored selection active and cleanup visibly pending.
    with TemporaryDirectory() as drive:
        db.set_setting("sync_folder", str(Path(drive).resolve() / "disconnected"))
        page.locator('[data-scope-chat-id="1"]').check()
        page.click("#scope-save-btn")
        expect(page.locator("#subtab-privacy [data-cleanup-warning]")).to_be_visible()
        page.wait_for_load_state("networkidle")
        expect(page.locator("#scope-privacy-badge")).to_have_text("Work Chats Only")
        assert db.get_effective_sync_chat_ids() == {1}
        (Path(drive) / "disconnected").mkdir()
        page.click("[data-subtab=sync]")
        expect(page.locator("#subtab-sync [data-cleanup-warning]")).to_be_visible()
        page.click("#sync-now-btn")
        expect(page.locator("#subtab-sync [data-cleanup-warning]")).to_be_hidden()
        page.wait_for_load_state("networkidle")
        page.click("[data-subtab=privacy]")
        db.set_setting("sync_folder", "")

    # A second window saves a different selection. The stale window must reload it.
    db.set_sync_filter(mode="all")
    page.click("#scope-select-all")
    page.click("#scope-save-btn")
    reload_button = page.get_by_role("button", name="Reload saved selection")
    expect(reload_button).to_be_visible()
    expect(page.locator("#scope-save-btn")).to_be_disabled()
    reload_button.click()
    expect(page.locator("#scope-privacy-badge")).to_have_text("All Chats")
    page.wait_for_load_state("networkidle")

    # A save can commit before its HTTP response fails. Discard must refetch the truth.
    def lose_response(route):
        db.set_sync_filter(mode="selected", allowed_chat_ids=[1])
        route.fulfill(status=500, json={"error": "Synthetic response failure"})

    page.route("**/api/sync/filter", lose_response, times=1)
    page.click("#scope-mode-selected")
    page.locator('[data-scope-chat-id="1"]').check()
    page.click("#scope-save-btn")
    expect(reload_button).to_be_visible()
    reload_button.click()
    expect(page.locator("#scope-privacy-badge")).to_have_text("Work Chats Only")
    expect(page.locator("#scope-counter")).to_contain_text("1 of 2")


def check_archive_recovery(page, root):
    page.wait_for_load_state("networkidle")
    archive = root / "ai-archive"
    archive.mkdir(exist_ok=True)
    (archive / ".ai-archive-state.json").write_text('{"complete":false}', encoding="utf-8")
    page.click("[data-view=overview]")
    expect(page.locator("#ov-ai-status")).to_contain_text("incomplete")
    page.click("[data-view=exports]")
    page.click("[data-subtab=ai]")
    expect(page.locator("#ai-incomplete")).to_be_visible()
    expect(page.locator("#ai-status-badge")).to_have_text("Incomplete")
    page.click("#ai-rebuild-btn")
    expect(page.locator("#ai-incomplete")).to_be_hidden()
    expect(page.locator("#ai-counts")).to_contain_text("723 messages · 1 chat")


def check_zip(page, path):
    page.click("[data-subtab=sync]")
    with page.expect_download() as download:
        page.click('[data-full-export="zip"]')
    download.value.save_as(path)
    page.fill("#verify-path", str(path))
    page.click("#verify-btn")
    expect(page.locator("#verify-result")).to_contain_text("724 messages")
    page.click("#integrity-btn")
    expect(page.locator("#integrity-result")).to_contain_text("Search: OK")


def check_search_repair(page, db):
    # Remove only the index in this disposable vault, leaving the source intact.
    with db._lock, db._conn:
        db._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('delete-all')")
    page.click("[data-view=chats]")
    page.fill("#fts-search-input", "update 721")
    expect(page.locator("#search-results-title")).to_have_text("No matching messages found")
    page.click("[data-view=exports]")
    page.click("[data-subtab=sync]")
    page.click("#integrity-btn")
    page.click("#repair-search")
    expect(page.locator("#integrity-result")).to_contain_text("Search: OK")
    page.click("[data-view=chats]")
    expect(page.locator(".search-hit")).to_have_count(1)
    expect(page.locator(".search-hit")).to_contain_text("Project update 721")


def check_ai_folder(page, db):
    """Build real standalone folders from a synthetic vault without opening a desktop app."""
    original = b"Synthetic attachment bytes"
    media = db.media_store.store_bytes(original, original_name="notes.txt", mime_type="text/plain")
    db.register_media(media)
    for i in (1, 2):
        db.insert_message(
            chat_jid="team@g.us", chat_title="Design team", timestamp=1726012800 + i,
            message_type="document", media_sha256=media.sha256, sender_name="Dana",
        )
    db.upsert_media_enrichment(media.sha256, kind="document", extracted_text="Project notes extracted")
    db.set_sync_filter(mode="selected", allowed_chat_ids=[db.get_chat_by_jid("team@g.us")["id"]])
    page.click("[data-view=exports]")
    page.click("[data-subtab=ai]")
    page.wait_for_load_state("networkidle")
    expect(page.locator("#ai-live-label")).to_contain_text("All chats")
    expect(page.locator("#ai-live-card")).to_be_visible()
    expect(page.locator("#ai-folder-card")).to_be_hidden()
    expect(page.locator("#ai-live-card")).to_contain_text("AGENTS.md")
    expect(page.locator("#ai-live-card")).to_contain_text("Media.md")
    page.click("#ai-cloud")
    expect(page.locator("#sync-folder-input")).to_be_focused()
    expect(page.locator("#ai-folder-create")).to_be_hidden()
    page.click("#ai-export summary")
    expect(page.locator("#ai-folder-scope")).to_contain_text("1 of 2")
    media_option = page.locator("#ai-folder-media")
    expect(media_option).not_to_be_checked()
    create = page.locator("#ai-folder-create")
    result = page.locator("#ai-folder-result")
    path = page.locator("#ai-folder-path")
    route = "**/api/ai-archive/folder"
    with page.expect_response(route) as response:
        create.press("Enter")
    assert response.value.ok, response.value.text()
    assert response.value.request.post_data_json == {"include_media": False, "expected_filter": db.get_sync_filter()}
    first = response.value.json()
    folder = Path(first["target_dir"])
    expect(path).to_have_text(str(folder))
    assert (folder / "CLAUDE.md").is_file() and (folder / "INDEX.md").is_file()
    assert "missing monthly pages" in (folder / "ChatGPT.md").read_text(encoding="utf-8")
    expect(page.locator("#ai-folder-prompt")).to_contain_text("INDEX.md")
    expect(path).to_have_text(str(folder))
    for width in (390, 860, 1320):
        page.set_viewport_size({"width": width, "height": 820})
        assert page.locator("#ai-folder-card").evaluate("(e) => e.scrollWidth <= e.clientWidth + 1")

    estimate = "**/api/ai-archive/estimate"
    status = page.locator("#ai-folder-status")
    with page.expect_response(estimate) as space:
        media_option.check()
    assert space.value.ok and space.value.request.post_data_json == {"expected_filter": db.get_sync_filter()}
    expect(status).to_contain_text(f"1 unique file · {len(original)} B extra for originals")
    expect(status).to_contain_text("available")
    expect(result).to_be_hidden()
    with page.expect_response(route) as response:
        create.click()
    assert response.value.ok, response.value.text()
    second = response.value.json()
    copied = Path(second["target_dir"])
    expect(path).to_have_text(str(copied))
    assert copied != folder and folder.is_dir()
    assert second["media_files"] == 1 and second["media_bytes"] == len(original)
    assert sum(p.read_bytes() == original for p in copied.rglob("*") if p.is_file()) == 1
    with patch.dict("os.environ", WHATSAPP_VAULT_NO_OS_OPEN="1"):
        with page.expect_response("**/api/system/open-folder") as opened:
            page.click('[data-open-folder="ai_snapshot"]')
        assert opened.value.ok and opened.value.json()["path"] == str(copied)

    # A cancelled estimate cannot override a new choice or leave creation disabled.
    media_option.uncheck()
    pending = []
    page.route(estimate, lambda request: pending.append(request), times=1)
    with page.expect_request(estimate):
        media_option.check()
    expect(create).to_be_disabled()
    media_option.uncheck()
    expect(create).to_be_enabled()
    short = {"media_files": 1, "media_bytes": 42, "free_bytes": 2}
    pending.pop().fulfill(json=short)
    page.wait_for_load_state("networkidle")
    expect(status).to_be_empty()
    page.route(estimate, lambda request: request.fulfill(json=short), times=1)
    media_option.check()
    expect(status).to_contain_text("Omit original attachments")
    media_option.uncheck()
    page.route(estimate, lambda request: request.abort(), times=1)
    media_option.check()
    expect(status).to_contain_text("Estimate unavailable")
    expect(create).to_be_enabled()

    # An earlier response cannot expose a stale path after a privacy edit.
    held = []
    page.route(route, lambda request: held.append(request), times=1)
    with page.expect_request(route):
        create.click()
    expect(create).to_be_disabled()
    expect(result).to_be_hidden()
    page.click("#ai-folder-privacy")
    page.click("#scope-mode-all")
    page.click("[data-subtab=sync]")
    held.pop().fulfill(json=second)
    expect(create).to_be_enabled()
    expect(result).to_be_hidden()
    expect(path).to_be_empty()
    create.click()
    expect(page.locator("#scope-unsaved")).to_be_visible()
    page.click("#scope-discard-btn")
    page.wait_for_load_state("networkidle")
    page.click("[data-subtab=sync]")

    page.wait_for_load_state("networkidle")
    # Another window widened the filter. Fail closed until it is reviewed.
    db.set_sync_filter(mode="all")
    with page.expect_response(route) as conflict:
        create.click()
    assert conflict.value.status == 409
    expect(page.get_by_role("button", name="Reload saved selection")).to_be_visible()
    expect(path).to_be_empty()


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        with synthetic_vault(Path(tmp) / "vault") as (url, db):
            browser = pw.chromium.launch(executable_path=which("google-chrome") or which("chromium"))
            try:
                context = browser.new_context(viewport=dict(width=1320, height=820), locale="en-US", timezone_id="UTC")
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url)
                check_usb_picker(page)
                check_usb_auto_import(page)
                check_windows_usb(page)
                check_backup_phases(page)
                # Keep the first load of the main page's privacy settings unprimed.
                compact_page = page.context.new_page()
                compact_page.on("pageerror", lambda error: errors.append(str(error)))
                compact_page.goto(url)
                check_compact_folder(compact_page, Path(tmp) / "Dropbox")
                compact_page.close()
                check_history(page)
                check_privacy(page, db)
                page.set_viewport_size(dict(width=1320, height=820))
                check_privacy_races(page, db)
                check_archive_recovery(page, Path(tmp) / "vault")
                check_updates(page)
                check_zip(page, Path(tmp) / "portable.zip")
                check_search_repair(page, db)
                check_ai_folder(page, db)
                with synthetic_vault(Path(tmp) / "sidebar") as (sidebar_url, sidebar_db):
                    sidebar_page = context.new_page()
                    sidebar_page.on("pageerror", lambda error: errors.append(str(error)))
                    sidebar_page.goto(sidebar_url)
                    check_chat_list(sidebar_page, sidebar_db)
                    sidebar_page.close()
                assert not errors, errors
            finally:
                browser.close()
    print("Passed USB picker, history, search, privacy, archive recovery, ZIP, integrity and Claude folders.")


if __name__ == "__main__":
    main()
