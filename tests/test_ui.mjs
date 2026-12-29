import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const webDir = path.resolve(import.meta.dirname, "..", "whatsapp_vault", "web");
const html = fs.readFileSync(path.join(webDir, "index.html"), "utf8");
const css = fs.readFileSync(path.join(webDir, "styles.css"), "utf8");
const js = fs.readFileSync(path.join(webDir, "app.js"), "utf8");

test("index.html has semantic landmarks, bespoke icon, calm layout, and the current version", () => {
  assert.match(html, /<meta name="viewport" content="width=device-width, initial-scale=1">/);
  assert.match(html, /<title>WhatsApp Vault/);
  assert.match(html, /<link rel="icon" type="image\/svg\+xml" href="\/static\/icon\.svg">/);
  const version = fs.readFileSync(path.resolve(webDir, "../../version.txt"), "utf8").trim();
  assert.ok(html.includes("Offline · v" + version));
  assert.match(html, /Google Drive, OneDrive, Dropbox/);
  assert.match(html, /id="usb-start-btn" class="btn btn-primary" type="button">Back Up Now/);
  assert.doesNotMatch(html, /id="usb-media-btn"/);
  assert.match(html, /id="usb-text-only"/);
  assert.doesNotMatch(html, /id="usb-include-media"/);
  assert.match(html, /Compact text archive/);
  assert.match(html, /AI Archive/);
  assert.match(html, /Optional assistant instructions/);
  assert.match(html, /Work-Chats-Only Privacy/);
  assert.match(html, /Preview &amp; Pick Chats/);
  assert.match(html, /Live Transfer Log/);
  assert.match(html, /<strong>Advanced<\/strong>\s*<span class="drawer-sub">Optional voice note transcription/);
  assert.match(html, /Already-Downloaded Backup Ready/);
  assert.match(html, /Import Ready Backup Now \(No USB Needed\)/);
  assert.match(html, /Encrypted Backup/);
  assert.match(html, /Other Import Sources \(iTunes folder, SQLite, Export Chat \.zip\)/);
  assert.match(html, /data-subtab="ai"/);
  assert.match(html, /data-subtab="privacy"/);
  assert.match(html, /data-subtab="sync"/);
  // Calm v1.2.0 invariants: no noisy sidebar trust-pill, no truncated path class, no unofficial clients
  assert.doesNotMatch(html, /class="trust-pill"/);
  assert.doesNotMatch(html, /mono-trunc/);
  assert.doesNotMatch(html, /baileys|whatsmeow|Pair via QR|Linked Device/i);
});

test("optional transcription and provider configuration are tucked away by default", () => {
  const advanced = html.split('<details class="drawer-card" id="media-enrich-drawer">')[1].split('id="subtab-privacy"')[0];
  assert.match(advanced, /id="enrich-voice-enabled"[^>]*>\s*<span>Transcribe voice notes/);
  assert.match(advanced, /id="enrich-local-only"[^>]* checked disabled/);
  assert.match(advanced, /class="progress-panel hidden" id="enrich-progress-panel"/);
  const provider = advanced.split('<details class="quiet-details hidden" id="enrich-provider">')[1].split('</details>')[0];
  for (const id of ["enrich-api-base", "enrich-api-key", "enrich-voice-model", "enrich-vision-model", "enrich-clear-key-btn"]) {
    assert.ok(provider.includes('id="' + id + '"'));
  }
  assert.doesNotMatch(html.replace(provider, ""), /API Base URL|API Key|Voice Model|Vision Model|api\.openai\.com/);
});

test("styles.css enforces zero flashing animations and zero truncated file paths", () => {
  assert.doesNotMatch(css, /@keyframes/i);
  assert.doesNotMatch(css, /\banimation\s*:/i);
  assert.match(css, /:focus-visible/);
  assert.doesNotMatch(css, /\.mono-trunc\b/);
  assert.match(css, /\.path-text\s*\{[^}]*overflow-wrap:\s*anywhere/s);
  assert.match(css, /\.path-text\s*\{[^}]*white-space:\s*normal/s);
});

test("app.js has no accidental uninterpolated template literals in plain quotes", () => {
  assert.doesNotMatch(js, /'[^']*\$\{[^}]+\}[^']*'/);
  assert.doesNotMatch(js, /"[^"]*\$\{[^}]+\}[^"]*"/);
});

test("every $('id') in app.js and data-copy-from in index.html exists in index.html", () => {
  const idsInHtml = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]));
  const idsInJs = [...js.matchAll(/\$\("([^"]+)"\)/g)].map((m) => m[1]);
  assert.ok(idsInJs.length > 20, "Expected DOM ID lookups in app.js");
  for (const id of idsInJs) {
    assert.ok(idsInHtml.has(id), `DOM id "${id}" referenced in app.js is missing from index.html`);
  }
  const copyTargets = [...html.matchAll(/\bdata-copy-from="([^"]+)"/g)].map((m) => m[1]);
  assert.ok(copyTargets.length >= 4, "Expected data-copy-from path buttons in index.html");
  for (const id of copyTargets) {
    assert.ok(idsInHtml.has(id), `data-copy-from target "${id}" is missing from index.html`);
  }
});

test("both preview pickers expose all controls used by the shared renderer", () => {
  for (const source of ["local", "staged"]) {
    for (const suffix of [
      "preview-panel", "preview-list", "preview-summary", "preview-selected-count",
      "preview-review", "preview-range", "preview-prev", "preview-next",
      "preview-close", "preview-btn", "import-btn", "import-selected-btn",
      "media-options", "media-review", "media-plan", "media-info", "media-confirm", "media-notice",
    ]) {
      const id = source + "-" + suffix;
      assert.equal(html.split('id="' + id + '"').length, 2, id + " must exist exactly once");
    }
    for (const suffix of ["range", "selected-count"]) {
      assert.match(html, new RegExp('id="' + source + '-preview-' + suffix + '"[^>]*role="status"'));
    }
  }
});

test("optional iOS attachments start unchecked and require explicit review", () => {
  for (const prefix of ["local", "staged"]) {
    const fields = html.split('<fieldset id="' + prefix + '-media-options"')[1].split("</fieldset>")[0];
    assert.deepEqual([...fields.matchAll(/type="checkbox" value="([^"]+)"/g)].map(m => m[1]),
      ["photos", "videos", "audio", "documents"]);
    assert.doesNotMatch(fields, /<input[^>]* checked/);
    assert.match(fields, /-media-info" role="status"/);
    assert.match(fields, /-media-confirm"[^>]* disabled/);
    if (prefix === "staged") assert.match(fields, /Start Second USB Transfer/);
  }
});

test("alternate originals are opt-in and belong only to the staged attachment review", () => {
  const staged = html.split('<div id="staged-media-review"')[1].split("</fieldset>")[0];
  assert.match(staged, /id="staged-originals-find"[^>]*aria-describedby="staged-originals-status"/);
  assert.match(staged, /id="staged-originals-status"[^>]*role="status"/);
  assert.match(staged, /<label[^>]+class="field hidden">\s*<span>Attachment source<\/span>\s*<select id="staged-originals-select"/);
  assert.match(staged, /id="staged-originals-password"[^>]*type="password" autocomplete="off" disabled/);
  assert.match(staged, /id="staged-originals-path" class="path-text hidden"/);
  assert.doesNotMatch(html.split('<fieldset id="local-media-options"')[1].split("</fieldset>")[0], /staged-originals/);
});

test("interrupted refresh actions are explicit and describe the previous backup", () => {
  const panel = html.match(/<section id="pick-usb-recovery".*?<\/section>/s)?.[0];
  assert.ok(panel);
  assert.match(panel, /class="hidden"/);
  assert.match(panel, /role="status" aria-atomic="true"/);
  for (const id of ["pick-preview-previous", "pick-retry"]) {
    assert.match(panel, new RegExp('id="' + id + '"[^>]*aria-describedby="pick-recovery-details"[^>]* disabled'));
  }
  assert.match(html, /temporary space for a copy of the database and Apple backup index/);
});

test("standalone AI folders start private, labelled and unavailable until scope loads", () => {
  const card = html.match(/<article[^>]+id="ai-folder-card".*?<\/article>/s)?.[0];
  assert.ok(card);
  assert.match(card, /aria-labelledby="ai-folder-title"/);
  assert.match(card, /id="ai-folder-scope" role="status"/);
  assert.match(card, /id="ai-folder-status" role="status"/);
  assert.match(card, /id="ai-folder-create"[^>]* disabled/);
  assert.match(card, /id="ai-folder-media" type="checkbox"/);
  assert.doesNotMatch(card, /id="ai-folder-media"[^>]* checked/);
  assert.match(card, /id="ai-folder-result" class="[^"]*\bhidden\b/);
  assert.match(card, /data-open-folder="ai_snapshot"/);
  assert.match(card, /data-copy-from="ai-folder-path"/);
  assert.match(card, /Read INDEX\.md first/);
  assert.match(html, /<details[^>]*id="ai-export">/);
  assert.ok(html.indexOf('id="ai-folder-card"') > html.indexOf('id="subtab-sync"'));
  assert.ok(html.indexOf('id="ai-live-card"') < html.indexOf('id="subtab-privacy"'));
  assert.match(html, /Ask your assistant to read <code>AGENTS\.md<\/code>/);
  assert.match(html, /<code>Media\.md<\/code> lists attachments/);
  assert.match(html, /data-copy-from="ai-review-prompt"/);
  assert.doesNotMatch(html, /id="ai-folder-assistant"/);
});

test("live archive refresh and full rebuild are distinct, described actions with persistent feedback", () => {
  assert.match(html, /id="ai-live-card" aria-labelledby="ai-live-title"/);
  assert.match(html, /id="ai-refresh-help"[^>]*>Refresh Changes reuses unchanged months/);
  for (const [refresh, full, output] of [
    ["ai-refresh-btn", "ai-rebuild-btn", "ai-refresh-result"],
    ["ov-refresh-ai", "ov-rebuild-ai", "ov-ai-refresh-result"],
  ]) {
    for (const [id, action] of [[refresh, "changes"], [full, "full"]]) {
      assert.match(html, new RegExp('id="' + id + '"[^>]*data-archive-update="' + action + '"[^>]*aria-describedby="ai-refresh-help"'));
    }
    assert.match(html, new RegExp('id="' + output + '" data-archive-result role="status" aria-atomic="true"'));
  }
});

test("opening updates refreshes even a verified download", async () => {
  const calls = [], nodes = {};
  const get = id => nodes[id] ??= {
    classList: { toggle() {} }, showModal() {},
    addEventListener(event, handler) { this[event] = handler; }
  };
  const api = async (_, options) => {
    const {action} = JSON.parse(options.body);
    calls.push(action);
    return {phase: "ready", latest: action === "daily" ? "1.11.2" : "1.11.4"};
  };
  const bind = js.slice(js.indexOf("function bindUpdates()"), js.indexOf("function bindEvents()"));
  new Function("$", "api", "fmtBytes", "setInterval", bind + "bindUpdates();")(get, api, String, () => {});
  get("update-open").click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(get("update-open").textContent, "Update to v1.11.4");
  await get("update-refresh").click();
  assert.deepEqual(calls, ["daily", "check", "check"]);
});
