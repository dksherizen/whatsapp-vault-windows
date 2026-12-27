"""Optional end-to-end picker regression test. Run python -m checks.chat_picker with Playwright."""

from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def fixture(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT);
            CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZTEXT TEXT, ZMESSAGEDATE REAL);
        """)
        conn.executemany(
            "INSERT INTO ZWACHATSESSION VALUES (?, ?, ?)",
            ((i, f"{i}@g.us", f"Team {i}" if i < 60 else f"Personal {i}") for i in range(2500)),
        )
        conn.execute("INSERT INTO ZWACHATSESSION VALUES (2500, '0@g.us', 'Team zero')")
        conn.execute("INSERT INTO ZWAMESSAGE SELECT Z_PK, Z_PK, 'Synthetic ' || Z_PK, 700000000 FROM ZWACHATSESSION")
        conn.commit()


def exercise(page, app, source):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.click('[data-view="import"]')
    page.click("#other-importers-drawer summary")
    page.fill("#local-import-path", str(source))
    page.click("#local-preview-btn")
    checks = page.locator("#local-preview-list input")
    expect(checks).to_have_count(50)
    expect(page.locator("#local-import-btn")).to_be_hidden()
    expect(page.locator("#local-import-selected-btn")).to_be_disabled()
    expect(page.locator("#local-preview-summary")).to_have_text("2,500 chats · 2,501 messages")
    checks.first.focus()
    checks.first.press("Space")
    expect(checks.first).to_be_focused()
    page.click("#local-preview-next")
    expect(page.locator("#local-preview-range")).to_have_text("51–100 of 2,500")
    page.click("#local-preview-prev")
    expect(checks.first).to_be_checked()
    page.click("#preview-select-none")
    page.fill("#preview-chat-search", "team")
    page.click("#preview-select-all")
    expect(page.locator("#local-preview-selected-count")).to_have_text("60 chats selected · 61 messages")
    page.fill("#preview-chat-search", "no match")
    expect(page.locator("#preview-select-all")).to_be_disabled()
    page.click("#local-preview-review")
    expect(checks).to_have_count(50)
    page.click("#local-preview-next")
    expect(checks).to_have_count(10)
    checks.last.click()
    expect(checks).to_have_count(9)
    with page.expect_response("**/api/import/local-path") as result:
        page.click("#local-import-selected-btn")
    assert result.value.ok
    assert len(app.db.list_chats()) == 59
    assert all(chat["title"].startswith("Team") for chat in app.db.list_chats())
    page.fill("#local-import-path", "another source")
    expect(page.locator("#local-preview-panel")).to_be_hidden()
    expect(page.locator("#local-import-btn")).to_be_visible()
    page.select_option("#staged-backup-select", str(source.parent))
    page.click("#staged-preview-btn")
    expect(page.locator("#staged-import-btn")).to_be_hidden()
    page.click("#staged-preview-select-all")
    page.select_option("#staged-backup-select", str(source.parent.parent / "other"))
    expect(page.locator("#staged-preview-panel")).to_be_hidden()
    expect(page.locator("#staged-preview-list")).to_be_empty()
    page.select_option("#staged-backup-select", str(source.parent))
    page.click("#staged-preview-btn")
    expect(page.locator("#staged-import-selected-btn")).to_be_disabled()
    page.fill("#staged-preview-search", "2499@g.us")
    page.click("#staged-preview-select-all")
    expect(page.locator("#staged-preview-selected-count")).to_have_text("1 chat selected · 1 message")
    with page.expect_response("**/api/usb/import-staged") as result:
        page.click("#staged-import-selected-btn")
    assert result.value.ok
    assert result.value.request.post_data_json["selected_chat_jids"] == ["2499@g.us"]
    assert len(app.db.list_chats()) == 60
    assert not errors, errors


def main():
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        app = VaultApp(VaultConfig(data_dir=Path(tmp), open_browser=False))
        app.db.set_setting("ai_archive_enabled", "0")
        source = app.config.usb_staging_dir / "fixture" / "ChatStorage.sqlite"
        fixture(source)
        fixture(app.config.usb_staging_dir / "other" / "ChatStorage.sqlite")
        with VaultHTTPServer(app, port=0) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                browser = pw.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
                page = browser.new_page(locale="en-US")
                page.set_default_timeout(7000)
                page.goto(server.launch_url)
                exercise(page, app, source)
                browser.close()
            finally:
                server.shutdown()
                app.close()
    print("Local and staged chat selection passed")


if __name__ == "__main__":
    main()
