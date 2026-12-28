"""Exercise continuous chat history with python -m checks.chat_scrolling."""

from contextlib import closing, contextmanager
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from whatsapp_vault.config import VaultConfig
from whatsapp_vault.server import VaultApp, VaultHTTPServer


def timestamp(index):
    # Even the filtered Media timeline has several pages with the same timestamp.
    hour = 432 if 900 <= index < 1700 else index // 3
    return 1726012800 + hour * 3600


@contextmanager
def history_vault(root):
    with closing(VaultApp(VaultConfig(root))) as app:
        db = app.db
        doc = db.media_store.store_bytes(b"synthetic", original_name="notes.txt", mime_type="text/plain")
        db.register_media(doc)
        messages, media = [], []
        with db.bulk_write():
            for i in range(2607):
                # Ties across page boundaries and different bubble heights expose
                # timestamp-only cursors and guessed scroll offsets.
                attached = i % 3 == 0
                result = db.insert_message(
                    chat_jid="team@g.us", chat_title="Design team", is_group=True,
                    timestamp=timestamp(i), sender_name="Dana", from_me=i % 2 == 0,
                    body=f"Update {i}" + "\nSome extra context." * (i % 4),
                    message_type="document" if attached else "text",
                    media_sha256=doc.sha256 if attached else None, refresh_chat_stats=False,
                )
                messages.append(result.message_id)
                if attached:
                    media.append(result.message_id)
            other = db.insert_message(chat_jid="1", chat_title="Pat", timestamp=1726012801,
                                      body="Another conversation", sender_name="Pat")
        db.refresh_all_chat_stats()
        server = VaultHTTPServer(app)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.launch_url, messages, media, other.message_id
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


def bubble(page, mid):
    return page.locator(f"#message-timeline #message-{mid}.bubble")


def window_ids(timeline, expected):
    ids = timeline.locator(".bubble").evaluate_all("els => els.map(e => Number(e.id.slice(8)))")
    assert 0 < len(ids) <= 700, f"Unbounded or empty timeline ({len(ids)} messages)"
    start = expected.index(ids[0])
    assert ids == expected[start:start + len(ids)], "Missing, duplicate, out-of-order or wrong-chat message"
    return ids


def traverse(page, expected, older):
    """Scroll to one end without buttons. Keep the visible anchor through every merge."""
    timeline = page.locator("#message-timeline")
    edge = 0 if older else -1
    ids = window_ids(timeline, expected)
    trimmed = False
    while ids[edge] != expected[edge]:
        neighbor = expected[expected.index(ids[edge]) + (-1 if older else 1)]
        # Sample a visible bubble before the browser delivers the scroll event.
        anchor, before = timeline.evaluate("""(el, older) => {
            el.scrollTop = older ? 0 : el.scrollHeight;
            const box = el.getBoundingClientRect();
            const middle = box.top + el.clientHeight / 2;
            const anchor = Array.from(el.querySelectorAll('.bubble'))
                .find(e => e.getBoundingClientRect().bottom >= middle);
            return [anchor.id, anchor.getBoundingClientRect().top - box.top];
        }""", older)
        expect(bubble(page, neighbor)).to_be_attached()
        # Allow browser scroll anchoring and any deferred adjustment to run.
        after = timeline.evaluate("""async (el, id) => {
            await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
            return el.querySelector('#' + id)?.getBoundingClientRect().top - el.getBoundingClientRect().top;
        }""", anchor)
        assert abs(after - before) <= 2, f"{anchor} jumped from {before} to {after} while loading {neighbor}"
        updated = window_ids(timeline, expected)
        trimmed |= updated[-1 if older else 0] != ids[-1 if older else 0]
        ids = updated
    assert trimmed, "Long history never evicted the far end"
    timeline.evaluate("(el, older) => el.scrollTop = older ? 0 : el.scrollHeight", older)
    expect(bubble(page, expected[edge])).to_be_in_viewport()


def check_chat_switch(page, messages, other):
    # Release a pending page after the user has opened a different chat.
    held = []
    pattern = "**/api/chats/*/timeline?*"
    page.route(pattern, lambda route: held.append(route), times=1)
    with page.expect_request(pattern):
        page.locator("#message-timeline").evaluate("el => el.scrollTop = 0")
    page.locator("#chat-list .chat-row", has_text="Pat").click()
    expect(bubble(page, other)).to_be_in_viewport()
    expect(page.locator("#history-scrub")).to_be_hidden()
    held.pop().continue_()
    page.wait_for_load_state("networkidle")
    window_ids(page.locator("#message-timeline"), [other])
    page.locator("#chat-list .chat-row", has_text="Design team").click()
    expect(bubble(page, messages[-1])).to_be_in_viewport()


def check_scrubber(page, messages, expected, jumps):
    """Drag the actual thumb. Date previews and ID seeks must follow the active filter."""
    slider = page.locator("#history-scrub")
    preview = page.locator("#history-preview")
    timeline = page.locator("#message-timeline")
    end = len(jumps) - 1
    assert jumps[0][0] == expected[0] and jumps[end][0] == expected[-1]
    expect(slider).to_be_visible()
    expect(slider).to_have_value(str(end))

    def landed(index):
        mid = jumps[index][0]
        expect(bubble(page, mid)).to_be_in_viewport()
        expect(slider).to_have_value(str(index))
        expect(preview).to_be_hidden()
        window_ids(timeline, expected)

    def drag(fraction):
        # Use the real thumb centre to start, including after an earlier jump.
        box = slider.bounding_box()
        x = box["x"] + box["width"] / 2
        track = box["height"] - 40
        top = box["y"] + 20
        page.mouse.move(x, top + track * int(slider.input_value()) / end)
        page.mouse.down()
        try:
            page.mouse.move(x, box["y"] + 1 + (box["height"] - 2) * fraction, steps=8)
            expect(preview).to_be_in_viewport()
            index = int(slider.input_value())
            mid, date = jumps[index]
            assert mid in expected and date == timestamp(messages.index(mid))
            label = page.evaluate("""ts => new Intl.DateTimeFormat('en-US',
                {month: 'short', day: 'numeric', year: 'numeric'}).format(ts * 1000)""", date)
            expect(preview).to_have_text(label)
            expect(slider).to_have_attribute("aria-valuetext", label)
        finally:
            page.mouse.up()
        landed(index)
        return index

    middle = drag(0.5)
    assert 0.4 < expected.index(jumps[middle][0]) / len(expected) < 0.6
    assert jumps[middle - 1][1] == jumps[middle][1] == jumps[middle + 1][1]
    # A repeated key press should still reach the slider after the seek.
    slider.focus()
    for key, index in (("ArrowUp", middle - 1), ("ArrowDown", middle)):
        page.keyboard.press(key)
        landed(index)
        expect(slider).to_be_focused()
    assert drag(0) == 0
    assert drag(1) == end
    slider.focus()
    for key, index in (("Home", 0), ("End", end)):
        page.keyboard.press(key)
        landed(index)
        expect(slider).to_be_focused()


def main():
    with TemporaryDirectory() as tmp, history_vault(Path(tmp)) as fixture, sync_playwright() as pw:
        url, messages, media, other = fixture
        executable = which("google-chrome") or which("chromium")
        edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
        if not executable and edge.is_file():
            executable = str(edge)
        browser = pw.chromium.launch(executable_path=executable)
        try:
            page = browser.new_page(viewport={"width": 1320, "height": 820}, locale="en-US", timezone_id="UTC")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url)
            page.click('[data-view="chats"]')
            expect(bubble(page, messages[-1])).to_be_in_viewport()
            traverse(page, messages, older=True)
            traverse(page, messages, older=False)
            page.click("#history-first")
            expect(bubble(page, messages[0])).to_be_in_viewport()
            with page.expect_response("**/api/chats/*/timeline?*") as latest:
                page.click("#history-latest")
            expect(bubble(page, messages[-1])).to_be_in_viewport()
            check_scrubber(page, messages, messages, latest.value.json()["jumps"])
            check_chat_switch(page, messages, other)
            with page.expect_response("**/api/chats/*/timeline?*") as filtered:
                page.click('#timeline-mode-tabs [data-media="1"]')
            expect(bubble(page, media[-1])).to_be_in_viewport()
            expect(bubble(page, messages[-1])).not_to_be_attached()
            check_scrubber(page, messages, media, filtered.value.json()["jumps"])
            traverse(page, media, older=True)
            traverse(page, media, older=False)
            page.click('#timeline-mode-tabs [data-media="0"]')
            expect(bubble(page, messages[-1])).to_be_in_viewport()
            window_ids(page.locator("#message-timeline"), messages)
            assert not errors, errors
        finally:
            browser.close()
    print("Passed scrolling, viewport anchoring, trimming, date previews, jumps, chat switching and media filtering.")


if __name__ == "__main__":
    main()
