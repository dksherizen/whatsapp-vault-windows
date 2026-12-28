/* WhatsApp Vault Desktop UI Controller */

(function () {
  "use strict";

  const state = {
    view: "overview",
    subtab: "ai",
    chats: [],
    chatKind: "all",
    chatFilter: "",
    activeChatId: null,
    mediaOnly: false,
    usbDevices: [],
    usbBusy: false,
    usbRunning: false,
    importingStaged: false,
    usbPollTimer: null,
    usbElapsedTimer: null,
    usbStartedAt: null,
    usbFinishedAt: null,
    enrichPollTimer: null,
    toastTimer: null,
    scopeMode: "all",
    scopeDirty: false,
    scopeReloadReason: "",
    savedScope: null,
    scopeChats: [],
    scopeCheckedIds: new Set(),
    scopePatterns: [],
    scopeSearch: "",
    previewSelectedJids: new Set(),
    stagedBackups: [],
    stagedPreviewSelectedJids: new Set(),
    aiSkills: [],
  };

  function $(id) {
    return document.getElementById(id);
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  }

  const shortDate = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" });
  const timeOfDay = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
  const fullDate = new Intl.DateTimeFormat(undefined, {
    month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit",
  });

  function fmtDateShort(ts) {
    if (!ts) return "Never";
    return shortDate.format(Number(ts) * 1000);
  }

  function fmtDateTime(ts) {
    if (!ts) return "Never";
    return fullDate.format(Number(ts) * 1000);
  }

  function fmtTimeOnly(ts) {
    if (!ts) return "";
    return timeOfDay.format(Number(ts) * 1000);
  }

  function fmtElapsed(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds || 0)));
    const hrs = Math.floor(total / 3600);
    const mins = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const pad = (n) => (n < 10 ? "0" + n : String(n));
    return hrs > 0 ? pad(hrs) + ":" + pad(mins) + ":" + pad(secs) : pad(mins) + ":" + pad(secs);
  }

  function initials(name) {
    const parts = String(name || "?").trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return "?";
    if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  }

  function showToast(msg) {
    const el = $("toast-banner");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add("hidden"), 3400);
  }

  async function copyTextWithFeedback(text, btn) {
    const clean = String(text || "").trim();
    if (!clean || clean === "—" || clean === "Not configured") {
      showToast("Nothing to copy yet.");
      return;
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(clean);
      } else {
        const ta = document.createElement("textarea");
        ta.value = clean;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        try {
          if (!document.execCommand("copy")) throw new Error("Manual copy needed");
        } finally {
          ta.remove();
        }
      }
      if (btn) {
        const prev = btn.dataset.origLabel || btn.textContent;
        btn.dataset.origLabel = prev;
        btn.textContent = "Copied";
        clearTimeout(btn._copyTimer);
        btn._copyTimer = setTimeout(() => {
          btn.textContent = prev;
        }, 1800);
      }
      showToast("Copied to clipboard.");
      return true;
    } catch (_err) {
      showToast("Could not copy automatically — select the text manually.");
      return false;
    }
  }

  async function openVaultFolder(targetKey) {
    const body = { target: targetKey };
    if (targetKey === "ai_snapshot") {
      body.expected_path = $("ai-folder-path").textContent;
      if (!body.expected_path || pendingScope()) return;
    }
    try {
      const res = await api("/api/system/open-folder", {
        method: "POST",
        body: JSON.stringify(body),
      });
      showToast(res.opened ? "Opened folder." : "Folder ready: " + (res.path || ""));
    } catch (err) {
      if (body.expected_path && body.expected_path === $("ai-folder-path").textContent &&
          (err.status === 409 || err.status === 404)) {
        clearAiFolderResult(err.message, true);
      }
      showToast(err.message);
    }
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      ...opts,
      headers: {
        ...(opts.body && typeof opts.body === "string" ? { "Content-Type": "application/json" } : {}),
        ...(opts.headers || {}),
      },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const error = new Error(data.error || "Request failed (" + res.status + ")");
      error.status = res.status;
      throw error;
    }
    return data;
  }

  // ── Navigation, Sub-Tabs & Theme ──

  function markHistoryStale() {
    state.historyStale = true;
    if (state.view === "chats" && !$("search-results-panel").classList.contains("hidden")) {
      runFtsSearch();
    }
  }

  function setView(viewName) {
    state.view = viewName;
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    const target = $("view-" + viewName);
    if (target) target.classList.add("active");

    if (viewName === "overview") loadOverview();
    if (viewName === "chats") {
      loadChats();
      if (state.historyStale) {
        if (state.activeChatId) selectChat(state.activeChatId);
        if ($("fts-search-input").value.trim()) runFtsSearch();
      }
      state.historyStale = false;
    }
    if (viewName === "import") {
      loadUsbStatus();
      loadStagedBackups();
    }
    if (viewName === "exports" && !state.scopeDirty) loadSyncAndSettings();
  }

  function setSubtab(tabName) {
    state.subtab = tabName;
    document.querySelectorAll(".subtab-btn").forEach((b) => {
      const isActive = b.dataset.subtab === tabName;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-selected", isActive ? "true" : "false");
    });
    document.querySelectorAll(".subtab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === "subtab-" + tabName);
    });
  }

  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
    $("theme-toggle").textContent = t === "dark" ? "Light mode" : "Dark mode";
  }

  function closeExportDropdown() {
    const menu = $("chat-export-menu");
    const trigger = $("chat-export-trigger");
    if (menu) menu.classList.add("hidden");
    if (trigger) trigger.setAttribute("aria-expanded", "false");
  }

  function bindCalendar() {
    const dialog = $("calendar");
    const month = $("calendar-month");
    const grid = $("calendar-grid");
    const media = $("calendar-media");
    const items = $("calendar-items");
    const more = $("calendar-more");
    const status = $("calendar-status");
    let selected = "";
    let cursor = 0;
    let generation = 0;

    async function loadDay(date, append = false) {
      if (!date) return;
      const request = ++generation;
      selected = date;
      for (const cell of grid.querySelectorAll("button")) {
        cell.setAttribute("aria-pressed", String(cell.dataset.date === date));
      }
      $("calendar-date").textContent = new Date(date + "T12:00").toLocaleDateString(undefined,
        { weekday: "short", month: "short", day: "numeric", year: "numeric" });
      if (!append) {
        cursor = 0;
        items.replaceChildren();
        $("calendar-scroll").scrollTop = 0;
      }
      status.textContent = "Loading messages…";
      more.disabled = true;
      try {
        const qs = new URLSearchParams({ day: date, after: cursor, media_only: media.checked ? 1 : 0 });
        const data = await api("/api/calendar?" + qs);
        if (request !== generation) return;
        for (const m of data.messages) {
          const row = document.createElement("article");
          const sender = m.from_me ? "You" : m.sender_name;
          const body = [m.body, m.media_caption !== m.body && m.media_caption].filter(Boolean).join("\n");
          row.innerHTML = '<div class="calendar-line"><strong dir="auto">' + esc(m.chat_title) +
            '</strong><time>' + esc(fmtTimeOnly(m.timestamp)) + '</time></div>' +
            '<div class="muted-text" dir="auto">' + esc(sender) + '</div>' +
            '<div class="bubble-body" dir="auto">' + esc(body || (!m.media_sha256 && m.message_type) || "") + '</div>';
          if (m.media_sha256) {
            const link = document.createElement("a");
            link.href = "/media/" + encodeURIComponent(m.media_sha256);
            const ext = /^[a-z0-9]{1,10}$/i.test(m.media_ext || "") ? m.media_ext : "bin";
            link.download = m.media_sha256 + "." + ext;
            link.textContent = "Download attachment · " + m.message_type;
            row.append(link);
          }
          items.append(row);
          cursor = m.id;
        }
        more.classList.toggle("hidden", !data.has_more);
        status.textContent = items.childElementCount
          ? items.childElementCount.toLocaleString() + " shown" : "No messages match this view.";
      } catch (err) {
        if (request === generation) {
          status.textContent = err.message;
          more.classList.remove("hidden");
        }
      } finally {
        if (request === generation) more.disabled = false;
      }
    }

    async function loadMonth(value) {
      const request = ++generation;
      grid.replaceChildren();
      items.replaceChildren();
      selected = "";
      more.classList.add("hidden");
      $("calendar-date").textContent = "Choose a day";
      status.textContent = "";
      const total = $("calendar-total");
      total.textContent = "Loading archive…";
      try {
        const data = await api("/api/calendar?" + new URLSearchParams({ month: value }));
        if (request !== generation) return;
        month.value = data.month;
        $("calendar-prev").disabled = data.month === month.min;
        $("calendar-next").disabled = data.month === month.max;
        const days = data.days;
        const sum = (key) => days.reduce((n, d) => n + d[key], 0).toLocaleString();
        total.textContent = sum("total") + " messages · " + sum("media") + " with media";
        const peak = Math.max(...days.map((d) => d.total));
        for (const label of ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]) {
          const span = document.createElement("span");
          span.textContent = label;
          grid.append(span);
        }
        let latest = "";
        days.forEach((d, i) => {
          const cell = document.createElement("button");
          cell.dataset.date = d.date;
          cell.textContent = i + 1;
          cell.disabled = !d.total;
          cell.title = d.date + " · " + d.total.toLocaleString() + " messages · " + d.media.toLocaleString() + " with media";
          cell.setAttribute("aria-label", cell.title);
          if (!i) cell.style.gridColumnStart = (new Date(d.date + "T12:00").getDay() + 6) % 7 + 1;
          if (d.total) {
            latest = d.date;
            cell.style.setProperty("--density", Math.round(10 + 42 * Math.sqrt(d.total / peak)) + "%");
            cell.addEventListener("click", () => loadDay(d.date));
          }
          grid.append(cell);
        });
        if (latest) loadDay(latest);
        else status.textContent = "No messages archived this month. Try another month.";
      } catch (err) {
        if (request === generation) total.textContent = err.message;
      }
    }

    $("calendar-open").addEventListener("click", () => {
      dialog.showModal();
      media.checked = false;
      loadMonth("");
    });
    dialog.addEventListener("close", () => {
      ++generation;
      items.replaceChildren();
    });
    month.addEventListener("change", () => loadMonth(month.value));
    function step(delta) {
      if (!month.value) return;
      const date = new Date(month.value + "-01T00:00Z");
      date.setUTCMonth(date.getUTCMonth() + delta);
      if (!Number.isFinite(date.getTime())) return;
      month.value = date.toISOString().slice(0, 7);
      loadMonth(month.value);
    }
    $("calendar-prev").addEventListener("click", () => step(-1));
    $("calendar-next").addEventListener("click", () => step(1));
    media.addEventListener("change", () => loadDay(selected));
    more.addEventListener("click", () => loadDay(selected, true));
  }

  // ── Overview ──

  let overviewRequest = 0;

  async function loadOverview() {
    const request = ++overviewRequest;
    const stagedVersion = stagedListRequest;
    try {
      const data = await api("/api/overview");
      if (request !== overviewRequest) return;
      const st = data.stats || {};
      // The overview also has sync actions before the user visits Privacy.
      if (!state.savedScope && data.sync_filter) state.savedScope = data.sync_filter;
      const localMode = !(data.cloud_sync?.configured || data.compact?.folder || data.enrich?.config?.api_key_set);
      $("sidebar-version").textContent = (localMode ? "Offline" : "Local vault") + " · v" + data.version;
      $("ov-data-dir").textContent = data.data_dir || "—";
      $("settings-data-dir").textContent = data.data_dir || "—";

      $("kpi-chats").textContent = Number(st.chats_count || 0).toLocaleString();
      $("kpi-chats-sub").textContent =
        Number(st.direct_count || 0).toLocaleString() +
        " direct · " +
        Number(st.groups_count || 0).toLocaleString() +
        " groups";
      $("kpi-messages").textContent = Number(st.messages_count || 0).toLocaleString();
      $("kpi-last-backup").textContent = st.last_backup_ts
        ? "Updated " + fmtDateTime(st.last_backup_ts)
        : "No backups yet";
      $("kpi-media").textContent = Number(st.media_count || 0).toLocaleString();
      $("kpi-media-size").textContent = fmtBytes(st.media_bytes || 0) + " deduplicated";
      $("kpi-total-size").textContent = fmtBytes(st.total_bytes || 0);

      // USB summary
      const usb = data.usb || {};
      const usbLabel = String(usb.status || "idle");
      $("ov-usb-badge").textContent = usbLabel.charAt(0).toUpperCase() + usbLabel.slice(1);
      $("ov-usb-status").textContent = usb.message || "Ready for USB connection.";
      if (stagedVersion === stagedListRequest && !state.usbBusy && !state.usbRunning && Array.isArray(data.staged_backups)) {
        renderStagedBackups(data.staged_backups);
      }

      // Cloud Sync + AI summary
      const cs = data.cloud_sync || {};
      const ai = data.ai_archive || {};
      showCleanupWarning(cs);
      const compactOnly = !cs.configured && data.compact?.folder;
      $("ov-sync-badge").textContent = cs.configured ? (cs.reachable ? "Connected" : "Offline") :
        compactOnly ? (data.compact.pending ? "Update pending" : "Text only") : "Local Only";
      $("ov-sync-badge").className = "badge " + (cs.configured && cs.reachable ? "badge-safe" : "");
      $("ov-sync-folder-wrap").querySelector("[data-open-folder]").dataset.openFolder = compactOnly ? "compact_archive" : "cloud_sync_dir";
      if (cs.sync_folder || compactOnly) {
        $("ov-sync-folder").textContent = cs.sync_folder || compactOnly;
        $("ov-sync-folder-wrap").classList.remove("hidden");
      } else {
        $("ov-sync-folder").textContent = "Not configured";
        $("ov-sync-folder-wrap").classList.add("hidden");
      }
      $("ov-sync-bundles").textContent = cs.configured
        ? (cs.applied_bundles || 0) + " applied · " + (cs.pending_remote_bundles || 0) + " remote pending"
        : compactOnly ? "Compact text archive · " + Number(data.compact.last?.messages || 0).toLocaleString() + " messages"
        : "Shared folder not configured";
      $("ov-sync-now").textContent = compactOnly ? "Update text archive" : "Sync Now";
      $("ov-sync-now").dataset.compact = compactOnly || "";
      $("ov-ai-status").textContent = ai.index_exists
        ? Number(ai.months_indexed || 0).toLocaleString() +
          " months · " +
          Number(ai.chats_indexed || 0).toLocaleString() +
          " chats in ai-archive."
        : ai.refresh_interrupted ? "AI archive update incomplete. Rebuild before using it." : "Ready to build the AI archive.";
      if (cs.configured) {
        $("ov-ai-status").textContent += " Manual archive updates also refresh the shared copy using saved Privacy settings.";
      }

      if (data.settings && data.settings.theme) {
        applyTheme(data.settings.theme);
      }

      // Recent runs (compact max 5 rows)
      const tbody = $("runs-tbody");
      const runs = (data.recent_runs || []).slice(0, 5);
      if (!runs.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">No runs recorded yet.</td></tr>';
      } else {
        const labelMap = {
          ios_usb: "iPhone USB",
          itunes_backup: "iTunes Folder",
          ios_sqlite: "iOS SQLite",
          wa_export: "WhatsApp Export",
          cloud_sync: "Multi-PC Sync",
        };
        tbody.innerHTML = runs
          .map((r) => {
            const srcLabel = labelMap[r.source] || r.source;
            return (
              "<tr>" +
              "<td><strong>" + esc(srcLabel) + "</strong></td>" +
              '<td><span class="badge badge-safe">' + esc(r.status) + "</span></td>" +
              "<td>" + Number(r.messages_added || 0).toLocaleString() + "</td>" +
              "<td>" + Number(r.messages_skipped || 0).toLocaleString() + "</td>" +
              "<td>" + Number(r.media_added || 0).toLocaleString() + "</td>" +
              "<td>" + esc(r.detail || "") + "</td>" +
              "</tr>"
            );
          })
          .join("");
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  // ── Chats & FTS5 Search ──

  let chatListRequest = 0;
  let chatFilterTimer = null;
  let chatListQuery = "";
  const chatRowHeight = 62;
  const chatCount = new Intl.NumberFormat();
  let timelineRequest = 0;
  let searchRequest = 0;
  let searchCursor = null;
  let historyWindow = null;
  let historyFrame = 0;
  let scrubMarks = null;

  async function loadChats() {
    clearTimeout(chatFilterTimer);
    const request = ++chatListRequest;
    try {
      const qs = new URLSearchParams({
        search: state.chatFilter,
        kind: state.chatKind,
        limit: "all",
      });
      const data = await api("/api/chats?" + qs.toString());
      if (request !== chatListRequest) return;
      state.chats = data.chats || [];
      renderChatList(qs.toString());
      if (!state.activeChatId && state.chats.length > 0) {
        selectChat(state.chats[0].id);
      }
    } catch (err) {
      if (request === chatListRequest) showToast(err.message);
    }
  }

  function renderChatList(query) {
    const list = $("chat-list");
    const offset = query === chatListQuery ? list.scrollTop : 0;
    chatListQuery = query;
    if (!state.chats.length) {
      list.innerHTML = '<div class="empty-state">No archived chats match this filter.</div>';
      return;
    }
    const rows = document.createElement("div");
    rows.className = "chat-window";
    rows.style.setProperty("--row-height", chatRowHeight + "px");
    rows.style.height = state.chats.length * chatRowHeight + "px";
    list.replaceChildren(rows);
    list.scrollTop = offset;
    renderChatWindow();
  }

  function renderChatRow(c, index) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "chat-row";
    button.dataset.chatId = c.id;
    button.dataset.index = index;
    button.style.top = index * chatRowHeight + "px";
    const time = new Date(c.last_message_ts * 1000);
    const date = c.last_message_ts && Number.isFinite(time.getTime()) ? shortDate.format(time) : "";
    const preview = c.last_message_preview || (c.is_group ? "No messages · Group" : "No messages");
    button.innerHTML =
      '<div class="avatar">' + esc(initials(c.title)) + "</div>" +
      '<div style="min-width:0"><div class="chat-row-top">' +
      '<span class="chat-row-title">' + esc(c.title) + "</span>" +
      '<span class="chat-row-time">' + esc(date) + "</span></div>" +
      '<div class="chat-row-sub"><span class="chat-row-preview">' + esc(preview) + "</span>" +
      '<span class="count-pill">' + chatCount.format(c.message_count || 0) + "</span></div></div>";
    return button;
  }

  function markActiveChatRow() {
    for (const row of $("chat-list").querySelectorAll(".chat-row")) {
      const active = Number(row.dataset.chatId) === state.activeChatId;
      row.classList.toggle("active", active);
      if (active) row.setAttribute("aria-current", "true");
      else row.removeAttribute("aria-current");
    }
  }

  function renderChatWindow() {
    const list = $("chat-list");
    const rows = list.firstElementChild;
    if (!state.chats.length || !list.clientHeight) return;
    // Keep a buffer on both sides and recycle only at eight-row boundaries.
    const first = Math.floor(list.scrollTop / chatRowHeight / 8) * 8;
    const start = Math.max(0, first - 8);
    const end = Math.min(state.chats.length, first + Math.ceil(list.clientHeight / chatRowHeight) + 16);
    if (rows.dataset.range === start + "-" + end) return;
    rows.dataset.range = start + "-" + end;
    // Preserve overlapping rows and the focused button even on a long scrollbar jump.
    for (const row of Array.from(rows.children)) {
      const index = Number(row.dataset.index);
      if ((index < start || index >= end) && row !== document.activeElement) row.remove();
    }
    let next = rows.firstElementChild;
    if (next && Number(next.dataset.index) < start) next = next.nextElementSibling;
    for (let i = start; i < end; ++i) {
      if (next && Number(next.dataset.index) === i) next = next.nextElementSibling;
      else rows.insertBefore(renderChatRow(state.chats[i], i), next);
    }
    markActiveChatRow();
  }

  function bindChatList() {
    const list = $("chat-list");
    list.addEventListener("scroll", renderChatWindow, { passive: true });
    new ResizeObserver(renderChatWindow).observe(list);
    list.addEventListener("click", (e) => {
      const row = e.target.closest(".chat-row");
      if (row) selectChat(Number(row.dataset.chatId));
    });
    list.addEventListener("keydown", (e) => {
      const index = e.target.dataset.index;
      if (index === undefined) return;
      let next;
      if (e.key === "ArrowDown") next = Number(index) + 1;
      else if (e.key === "ArrowUp") next = Number(index) - 1;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = state.chats.length - 1;
      else return;
      e.preventDefault();
      if (next < 0 || next >= state.chats.length) return;
      const top = next * chatRowHeight;
      if (top < list.scrollTop) list.scrollTop = top;
      else if (top + chatRowHeight + 12 > list.scrollTop + list.clientHeight) {
        list.scrollTop = top + chatRowHeight + 12 - list.clientHeight;
      }
      renderChatWindow();
      list.querySelector('[data-index="' + next + '"]').focus({ preventScroll: true });
    });
  }

  async function selectChat(chatId, position = "latest", anchor = null, fromScrub = false) {
    if (!chatId) return;
    const request = ++timelineRequest;
    historyWindow = null;
    const scrub = $("history-scrub");
    if (!fromScrub) {
      scrub.classList.add("hidden");
      scrubMarks = null;
    }
    $("history-preview").classList.add("hidden");
    $("history-bottom").classList.add("hidden");
    $("history-status").classList.add("hidden");
    $("history-retry").classList.add("hidden");
    const openedHit = position === "around" ? currentSearchHit : null;
    const switching = state.activeChatId !== chatId;
    state.activeChatId = chatId;
    closeExportDropdown();
    const timeline = $("message-timeline");
    if (!fromScrub) timeline.classList.remove("whole-chat");
    const controls = $("timeline-controls");
    const title = $("active-chat-title");
    const meta = $("active-chat-meta");
    if (switching) {
      markActiveChatRow();
      title.textContent = "Opening conversation…";
      title.title = "";
      meta.textContent = "";
      if ($("fts-scope-chat").checked) runFtsSearch();
    }
    if (position !== "date") $("history-date").value = "";
    if (!fromScrub) controls.classList.add("hidden");
    $("chat-export-trigger").disabled = true;
    timeline.setAttribute("aria-busy", "true");
    if (!fromScrub) timeline.replaceChildren();
    try {
      const qs = new URLSearchParams({
        position: position === "jump" ? "around" : position,
        media_only: state.mediaOnly ? "1" : "0", jumps: fromScrub ? "0" : "1",
      });
      if (anchor) qs.set("anchor", String(anchor));
      if (position === "date") {
        // A date-only ISO string parses as UTC. Use the same local day as the dividers.
        qs.set("from", String(new Date($("history-date").value + "T00:00:00").getTime() / 1000));
      }
      const data = await api("/api/chats/" + chatId + "/timeline?" + qs.toString());
      if (request !== timelineRequest) return;
      const ch = data.chat;
      const msgs = data.messages;
      title.textContent = ch.title;
      title.title = ch.jid || "";
      meta.textContent = (ch.is_group ? "Group" : "Direct") + " · " +
        Number(ch.message_count || 0).toLocaleString() + " messages";
      $("history-day").textContent = "Jump to date";
      $("history-first").disabled = $("history-latest").disabled = false;
      controls.classList.remove("hidden");
      $("chat-export-trigger").disabled = false;
      if (!msgs.length) {
        timeline.innerHTML = position === "date"
          ? '<div class="empty-state">No messages on or after this date. Try an earlier date or choose Latest.</div>'
          : '<div class="empty-state">No messages match this view.</div>';
        return;
      }
      const page = historyPage(ch, msgs);
      timeline.replaceChildren(page.element);
      if (!fromScrub) scrubMarks = data.jumps;
      if (scrubMarks) {
        scrub.max = scrubMarks.length - 1;
        scrub.classList.remove("hidden");
        timeline.classList.add("whole-chat");
      }
      historyWindow = {
        chat: ch, media: state.mediaOnly, pages: [page], older: data.has_older, newer: data.has_newer,
        jumps: scrubMarks, fetching: false, retry: null, bubbles: page.bubbles,
      };
      if (position === "jump") {
        const target = $("message-" + anchor);
        if (target) timeline.scrollTop += target.getBoundingClientRect().top - timeline.getBoundingClientRect().top - 14;
      } else if (position === "around") {
        const target = $("message-" + anchor);
        if (target && openedHit?.isConnected) {
          target.classList.add("matched");
          // The user may have returned to the results while the timeline loaded.
          if (document.activeElement === $("fts-show-btn")) {
            target.focus({ preventScroll: true });
            target.scrollIntoView({ block: "center" });
          }
        }
      } else {
        timeline.scrollTop = position === "latest" ? timeline.scrollHeight : 0;
      }
      scheduleHistory();
    } catch (err) {
      if (request !== timelineRequest) return;
      title.textContent = "Could not open conversation";
      meta.textContent = "";
      timeline.textContent = err.message;
      showToast(err.message);
    } finally {
      if (request === timelineRequest) timeline.setAttribute("aria-busy", "false");
    }
  }

  function renderMediaPart(m) {
    if (!m.media_sha256) return "";
    const url = "/media/" + encodeURIComponent(m.media_sha256);
    const mime = m.media_mime_type || "";
    const name = m.media_original_name || "attachment";
    if (mime.startsWith("image/")) {
      return (
        '<img class="media-img" src="' + url + '" alt="' + esc(name) + '" data-full="' + url + '" data-cap="' + esc(name) + '" loading="lazy">'
      );
    }
    if (mime.startsWith("audio/")) {
      return '<audio class="media-audio" controls preload="none" src="' + url + '"></audio>';
    }
    if (mime.startsWith("video/")) {
      return '<video class="media-video" controls preload="none" src="' + url + '"></video>';
    }
    return '<a class="media-doc" href="' + url + '" download="' + esc(name) + '">Document · ' + esc(name) + "</a>";
  }

  function historyPage(chat, msgs) {
    const el = document.createElement("div");
    el.className = "history-page";
    let html = "";
    let lastDay = "";
    for (const m of msgs) {
      const day = fmtDateShort(m.timestamp);
      if (day !== lastDay) {
        html += '<div class="day-divider"><span>' + esc(day) + "</span></div>";
        lastDay = day;
      }
      const cls = m.from_me ? "out" : "in";
      const sender = chat.is_group && !m.from_me ? '<div class="bubble-sender">' + esc(m.sender_name || "") + "</div>" : "";
      const reply = m.reply_preview ? '<div class="bubble-reply">' + esc(m.reply_preview) + "</div>" : "";
      const media = renderMediaPart(m);
      const aiNote = m.media_ai_text ? '<div class="bubble-ai-note">' + esc(m.media_ai_text) + "</div>" : "";
      const body = [m.body, m.media_caption !== m.body && m.media_caption]
        .filter(Boolean)
        .map((text) => '<div class="bubble-body" dir="auto">' + esc(text) + "</div>").join("");
      const rx = (m.reactions || []).length
        ? '<div class="bubble-reactions">' +
          m.reactions.map((r) => '<span class="rx-pill">' + esc(typeof r === "string" ? r : r.emoji || "") + "</span>").join("") +
          "</div>"
        : "";
      html +=
        '<article id="message-' + m.id + '" data-ts="' + Number(m.timestamp) + '" tabindex="-1" class="bubble ' + cls + '">' +
        sender +
        reply +
        media +
        aiNote +
        body +
        '<div class="bubble-meta" title="' + esc(fmtDateTime(m.timestamp)) + '"><span>' + esc(fmtTimeOnly(m.timestamp)) + "</span></div>" +
        rx +
        "</article>";
    }
    el.innerHTML = html;

    return {element: el, start: msgs[0].id, end: msgs[msgs.length - 1].id,
            bubbles: Array.from(el.querySelectorAll(".bubble")), firstDay: el.firstElementChild, lastDay};
  }

  function syncScrubber(view, bubble, atBottom) {
    if (!view.jumps || view.dragging) return;
    const ts = Number(bubble.dataset.ts);
    const id = Number(bubble.id.slice(8));
    let lo = 0, hi = view.jumps.length;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      const [midId, midTime] = view.jumps[mid];
      if (midTime < ts || (midTime === ts && midId <= id)) lo = mid;
      else hi = mid;
    }
    const control = $("history-scrub");
    control.value = atBottom ? control.max : lo;
    control.setAttribute("aria-valuetext", fmtDateShort(view.jumps[control.value][1]));
  }

  function scheduleHistory() {
    if (historyFrame) return;
    historyFrame = requestAnimationFrame(() => {
      historyFrame = 0;
      const view = historyWindow;
      const el = $("message-timeline");
      if (!view || !el.clientHeight) return;
      const top = el.scrollTop;
      const bottom = el.scrollHeight - el.clientHeight - top;
      $("history-first").disabled = !view.older && top <= 1;
      $("history-latest").disabled = !view.newer && bottom <= 1;
      $("history-bottom").classList.toggle("hidden", !view.newer && bottom < el.clientHeight);
      // Keep the calendar on the visible day, even while crossing long gaps.
      let lo = 0, hi = view.bubbles.length - 1;
      const edge = el.getBoundingClientRect().top + 12;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (view.bubbles[mid].getBoundingClientRect().bottom <= edge) lo = mid + 1;
        else hi = mid;
      }
      const day = fmtDateShort(view.bubbles[lo].dataset.ts);
      if ($("history-day").textContent !== day) $("history-day").textContent = day;
      syncScrubber(view, view.bubbles[lo], !view.newer && bottom <= 1);
      if (view.fetching || view.retry) return;
      const ahead = Math.max(900, el.clientHeight * 2);
      if (view.older && top < ahead && (!view.newer || top <= bottom)) extendHistory(view, "older");
      else if (view.newer && bottom < ahead) extendHistory(view, "newer");
    });
  }

  async function extendHistory(view, direction) {
    const el = $("message-timeline");
    const pages = view.pages;
    const older = direction === "older";
    const anchor = older ? pages[0].start : pages[pages.length - 1].end;
    const qs = new URLSearchParams({position: direction, anchor, media_only: view.media ? "1" : "0"});
    view.fetching = true;
    el.setAttribute("aria-busy", "true");
    const slow = setTimeout(() => {
      if (historyWindow !== view) return;
      $("history-status").textContent = older ? "Loading earlier messages…" : "Loading later messages…";
      $("history-status").classList.remove("hidden");
    }, 240);
    try {
      const data = await api("/api/chats/" + view.chat.id + "/timeline?" + qs.toString());
      if (historyWindow !== view) return;
      // A fast reversal can leave the reader at the other end during a fetch.
      const distance = older ? el.scrollTop : el.scrollHeight - el.clientHeight - el.scrollTop;
      if (!el.clientHeight || distance > Math.max(1800, el.clientHeight * 4)) return;
      view[direction] = data.messages.length > 0 && data["has_" + direction];
      if (!data.messages.length) return;
      const page = historyPage(view.chat, data.messages);
      // Preserve a retained message's screen coordinate across both insertion
      // and eviction. Reusing the existing nodes also preserves media playback.
      const marker = older ? pages[0].element.querySelector(".bubble") : pages[pages.length - 1].element.lastElementChild;
      const before = marker.getBoundingClientRect().top;
      if (older) {
        pages.unshift(page);
        el.prepend(page.element);
      } else {
        pages.push(page);
        el.append(page.element);
      }
      if (pages.length > 5) {
        const removed = older ? pages.pop() : pages.shift();
        if (removed.element.contains(document.activeElement)) el.focus({preventScroll: true});
        removed.element.remove();
        view[older ? "newer" : "older"] = true;
      }
      // A day can span multiple pages. Hide only its repeated headers.
      view.bubbles = [];
      let lastDay = "";
      for (const part of pages) {
        part.firstDay.hidden = part.firstDay.textContent === lastDay;
        lastDay = part.lastDay;
        view.bubbles.push(...part.bubbles);
      }
      const shift = marker.getBoundingClientRect().top - before;
      if (shift) el.scrollTop += shift;
    } catch (err) {
      if (historyWindow !== view) return;
      view.retry = direction;
      $("history-retry").classList.remove("hidden");
      showToast(err.message);
    } finally {
      clearTimeout(slow);
      if (historyWindow === view) {
        view.fetching = false;
        $("history-status").classList.add("hidden");
        el.setAttribute("aria-busy", "false");
        scheduleHistory();
      }
    }
  }

  let currentSearchHit = null;
  let pendingSearchKey = null;

  // Keep a single tab stop even after the user loads hundreds of hits.
  function setCurrentSearchHit(btn) {
    if (currentSearchHit) currentSearchHit.tabIndex = -1;
    currentSearchHit = btn;
    btn.tabIndex = 0;
  }

  function showSearchResults(key = "ArrowDown") {
    if (!currentSearchHit) {
      if ($("search-results-list").getAttribute("aria-busy") === "true") pendingSearchKey = key;
      return;
    }
    $("search-results-panel").classList.remove("hidden");
    $("fts-show-btn").classList.add("hidden");
    const target = key === "ArrowUp" ? $("search-results-list").lastElementChild : currentSearchHit;
    target.focus();
  }

  async function runFtsSearch(append = false, debounce = false) {
    const request = ++searchRequest;
    const q = $("fts-search-input").value.trim();
    const panel = $("search-results-panel");
    const list = $("search-results-list");
    const more = $("fts-more-btn");
    const title = $("search-results-title");
    const scoped = $("fts-scope-chat").checked;
    if (!append) {
      currentSearchHit = null;
      pendingSearchKey = null;
      searchCursor = null;
      $("fts-show-btn").classList.add("hidden");
      $("fts-clear-btn").classList.toggle("hidden", !q);
      $("fts-search-input").placeholder = scoped ? "Search this chat…" : "Search all messages…";
      document.querySelector(".bubble.matched")?.classList.remove("matched");
      panel.classList.toggle("hidden", !q);
      more.classList.add("hidden");
      more.removeAttribute("aria-disabled");
      list.replaceChildren();
      panel.scrollTop = 0;
      title.textContent = q ? "Searching…" : "";
    }
    if (!q || (scoped && !state.activeChatId)) {
      if (q) title.textContent = "Select a conversation to search this chat.";
      list.setAttribute("aria-busy", "false");
      return;
    }
    list.setAttribute("aria-busy", "true");
    more.setAttribute("aria-disabled", "true");
    try {
      if (debounce) {
        await new Promise((resolve) => setTimeout(resolve, 180));
        if (request !== searchRequest) return;
      }
      const qs = new URLSearchParams({ q, preview: "1" });
      if (scoped) qs.set("chat_id", String(state.activeChatId));
      if (state.mediaOnly) qs.set("media_only", "1");
      if (searchCursor) qs.set("before", String(searchCursor));
      const data = await api("/api/search?" + qs.toString());
      if (request !== searchRequest) return;
      const hits = data.results || [];
      const previousCount = list.childElementCount;
      if (hits.length) searchCursor = hits[hits.length - 1].id;
      for (const h of hits) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "search-hit";
        btn.tabIndex = -1;
        if (!currentSearchHit) setCurrentSearchHit(btn);
        btn.addEventListener("focus", () => setCurrentSearchHit(btn));
        btn.innerHTML =
          '<div class="search-hit-head"><span>' + esc(h.chat_title) + " · " + esc(h.sender_name) + "</span>" +
          "<span>" + esc(fmtDateShort(h.timestamp)) + "</span></div>" +
          '<div class="search-hit-snippet" dir="auto">' + (h.snippet_html || esc(h.body || "")) + "</div>";
        btn.addEventListener("click", () => {
          setCurrentSearchHit(btn);
          panel.classList.add("hidden");
          $("fts-show-btn").classList.remove("hidden");
          $("fts-show-btn").focus();
          selectChat(h.chat_id, "around", h.id);
        });
        list.appendChild(btn);
      }
      const count = list.childElementCount;
      title.textContent = count
        ? count + (data.has_more ? "+" : "") + (count === 1 ? " match" : " matches")
        : "No matching messages found";
      if (append && document.activeElement === more) {
        (list.children[previousCount] || list.lastElementChild).focus();
      }
      more.classList.toggle("hidden", !data.has_more);
      if (pendingSearchKey && currentSearchHit && document.activeElement === $("fts-search-input")) {
        showSearchResults(pendingSearchKey);
      }
    } catch (err) {
      if (request === searchRequest) {
        title.textContent = append ? "Could not load more results." : "Search failed.";
        showToast(err.message);
      }
    } finally {
      if (request === searchRequest) {
        list.setAttribute("aria-busy", "false");
        more.removeAttribute("aria-disabled");
        pendingSearchKey = null;
      }
    }
  }

  // ── Backup (USB & Local Importers) ──

  let usbStatusRequest = 0;
  let stagedListRequest = 0;
  let openedTransfer = "";
  let openingTransfer = false;
  let followTransfer = true;
  let protectedRefresh = false;
  let previousTransfer = null;
  let refreshPasswordDevice = "";

  function requiresChatSelection(prefix) {
    return prefix === "local" ? $("apple-text-only").checked : Boolean(getSelectedStagedBackup()?.pick_chats);
  }

  function pickStatus(message, error = false) {
    const out = $("pick-usb-result");
    out.className = error ? "result-note error" : "muted-text";
    out.textContent = message;
    out.classList.toggle("hidden", !message);
  }

  function usbDeviceLabel(device) {
    return [device.name || device.device_name || "iPhone", device.product_type, device.ios_version && "iOS " + device.ios_version,
      "…" + device.udid.trim().slice(-8)].filter(Boolean).join(" · ");
  }

  function previousPickerBackup() {
    if (!previousTransfer) return null;
    return state.stagedBackups.find((item) => item.pick_chats && item.path === previousTransfer.path &&
      (!previousTransfer.udid || item.udid?.toLowerCase() === previousTransfer.udid.toLowerCase()));
  }

  function updateRecoveryControls(busy) {
    const previous = previousPickerBackup();
    $("pick-usb-recovery").classList.toggle("hidden", !protectedRefresh && !previous);
    $("pick-recovery-actions").classList.toggle("hidden", !previous);
    $("pick-preview-previous").disabled = busy || !previous;
    $("pick-retry").disabled = busy || !previous?.udid;
    if (!protectedRefresh && !previous) return;
    const title = previous ? "Your last successful backup is still available" : "Your last successful backup is protected";
    const details = previous
      ? [previous.device_name || "iPhone", previous.udid && "…" + previous.udid.slice(-8),
        previous.updated_at && fmtDateTime(previous.updated_at), previous.encrypted && "Encrypted"].filter(Boolean).join(" · ") +
        ". Preview chats without the phone, or reconnect this iPhone to retry."
      : "Vault is updating a separate copy. If the transfer stops, you can still use the previous chats offline.";
    // Avoid repeating the same announcement on each USB status poll.
    if ($("pick-recovery-title").textContent !== title) $("pick-recovery-title").textContent = title;
    if ($("pick-recovery-details").textContent !== details) $("pick-recovery-details").textContent = details;
  }

  // A saved snapshot, a refresh and a full transfer can target different phones.
  const passwordFields = {
    staged: ["staged-password-wrap", "staged-password"],
    usb: ["usb-password-wrap", "usb-password"],
    refresh: ["pick-refresh-field", "pick-refresh-password"],
  };
  let passwordTarget = "usb";
  // Never persist a passphrase or send it to an unverified replacement phone.
  // Bind it only after the original full USB job completes in this window.
  let rememberedUsb = null;
  let pendingUsb = null;
  let usbWindows = {};
  let savingUsb = false;

  function usbSaveTarget() {
    const selected = $("usb-udid").value.trim();
    if (selected) return selected;
    if (state.usbDevices.length > 1) return "";
    if (usbWindows.udid) return usbWindows.udid;
    const staged = getSelectedStagedBackup();
    return staged?.encrypted ? staged.udid : "";
  }

  function useWindowsPassword() {
    return usbWindows.udid && usbSaveTarget() === usbWindows.udid && !$("usb-password").value &&
      !rememberedUsb && !$("usb-remember").checked;
  }

  function renderWindowsUsb(busy) {
    $("usb-windows").classList.toggle("hidden", !usbWindows.available);
    if (!usbWindows.available) return;
    const device = usbSaveTarget();
    const saved = usbWindows.udid;
    const wrong = saved && device !== saved;
    const label = saved ? "iPhone …" + saved.slice(-6) : "";
    $("usb-windows-device").textContent = saved
      ? "Password saved for " + label + "." + (wrong ? " Forget it before saving another iPhone." : "")
      : device ? "Save the USB password above for iPhone …" + device.slice(-6) + " across restarts."
      : "Use Detect iPhone or select an encrypted backup above to choose the phone.";
    $("usb-save-password").textContent = saved ? "Update saved password" : "Save password in Windows";
    $("usb-save-password").disabled = Boolean(busy || savingUsb || !device || wrong);
    $("usb-forget-password").classList.toggle("hidden", !saved && !usbWindows.notice);
    $("usb-forget-password").disabled = busy || savingUsb;
    const toggle = $("usb-on-connect");
    const media = $("usb-auto-media");
    toggle.disabled = Boolean(!saved || busy || savingUsb || wrong);
    media.disabled = toggle.disabled;
    if (!savingUsb) {
      toggle.checked = Boolean(usbWindows.enabled);
      media.checked = Boolean(usbWindows.include_media);
    }
    $("usb-auto-scope").textContent = (usbWindows.enabled
      ? "On for " + label + (usbWindows.include_media ? " · Messages + media." : " · Messages only.")
      : (saved ? "" : "Save a password first. ") + "Turning on automatic backup can start a transfer immediately if connected.") +
      " Vault requests changes first and uses your saved sync settings. Keep Vault running in the tray. Unlock the iPhone if prompted.";
    $("usb-windows-status").textContent = usbWindows.notice || "";
  }

  async function configureUsb(action) {
    const body = { action, udid: usbWindows.udid, enabled: $("usb-on-connect").checked,
      include_media: $("usb-auto-media").checked };
    if (action === "save") {
      if (!$("usb-password").value) {
        showBackupPassword("usb", true);
        showToast("Enter your USB backup password, then click Save again.");
        return;
      }
      body.udid = usbSaveTarget();
      body.password = $("usb-password").value;
    }
    savingUsb = true;
    ++usbStatusRequest;
    updateUsbControls();
    try {
      usbWindows = await api("/api/usb/automation", { method: "POST", body: JSON.stringify(body) });
      forgetUsbPassword();
      $("usb-password").value = "";
      showToast(action === "forget" ? "Saved password removed and automatic backups turned off."
        : action === "save" ? "Password saved in Windows Credential Manager."
        : usbWindows.enabled ? "Automatic USB backups enabled." : "Automatic USB backups off.");
    } catch (err) {
      showToast(err.message);
    } finally {
      savingUsb = false;
      updateUsbControls();
    }
  }

  function forgetUsbPassword() {
    rememberedUsb = pendingUsb = null;
    $("usb-remember").checked = false;
  }

  function describeAutoImport() {
    const typed = Boolean($("usb-password").value);
    const pinned = rememberedUsb?.device;
    $("usb-auto-note").textContent = useWindowsPassword()
      ? "Vault will use the Windows password saved for iPhone …" + usbWindows.udid.slice(-6) + "."
      : pinned
      ? "Automatic import is ready for iPhone …" + pinned.slice(-6) + ". Uncheck Remember to forget the password."
      : typed ? "Vault will import automatically. This password stays in memory unless you save it in Windows."
      : "Enter the password before starting to import automatically. Otherwise, encrypted backups wait for you to unlock them after transfer.";
    if (pendingUsb) $("usb-auto-note").textContent = "Automatic import is enabled for this transfer.";
  }

  function showBackupPassword(target, focus = false) {
    const available = { staged: getSelectedStagedBackup()?.encrypted, usb: true, refresh: refreshPasswordDevice };
    passwordTarget = available[target] ? target : available.staged ? "staged" : "usb";
    for (const [key, [wrap, id]] of Object.entries(passwordFields)) {
      const active = key === passwordTarget;
      $(wrap).classList.toggle("hidden", !active);
      $("show-" + key + "-password").classList.toggle("hidden", active || !available[key]);
      if (!active && $(id).value) {
        $(id).value = "";
        $(id).dispatchEvent(new Event("input"));
      }
    }
    if (focus) $(passwordFields[passwordTarget][1]).focus();
  }

  function updateUsbControls() {
    const input = $("usb-udid");
    const select = $("usb-device-select");
    const udid = input.value.trim();
    const count = state.usbDevices.length;
    const busy = state.usbBusy || state.usbRunning || state.importingStaged || openingTransfer || savingUsb;
    renderWindowsUsb(busy);
    updateRecoveryControls(busy);
    // Never carry a password between phones or reuse an offline preview password.
    const encrypted = udid && state.stagedBackups.find((item) =>
      item.pick_chats && item.encrypted && item.udid?.toLowerCase() === udid.toLowerCase());
    const refreshPassword = $("pick-refresh-password");
    if (!encrypted || refreshPasswordDevice !== udid || state.usbRunning) refreshPassword.value = "";
    refreshPasswordDevice = encrypted ? udid : "";
    refreshPassword.disabled = busy || !encrypted;
    showBackupPassword(passwordTarget);
    for (const key of Object.keys(passwordFields)) $("show-" + key + "-password").disabled = busy;
    $("usb-password").disabled = busy;
    $("usb-remember").disabled = busy;
    describeAutoImport();
    $("pick-refresh-device").textContent = encrypted ? usbDeviceLabel(encrypted) : "";
    const staged = getSelectedStagedBackup();
    const result = $("staged-import-result");
    if (result.classList.contains("hidden")) result.replaceChildren();
    $("staged-backup-select").disabled = busy;
    $("staged-password").disabled = busy && !openingTransfer;
    $("staged-media-options").disabled = busy;
    $("staged-preview-btn").disabled = busy || !staged;
    $("staged-import-btn").disabled = busy || !staged || Boolean(staged.pick_chats);
    $("staged-import-selected-btn").disabled = busy || !staged || !state.stagedPreviewSelectedJids.size;
    $("staged-preview-panel").inert = busy;
    $("usb-detect-btn").disabled = input.disabled = select.disabled = busy;
    $("pick-usb-start").disabled = $("usb-start-btn").disabled = $("usb-media-btn").disabled = busy || (count > 1 && !udid);
    $("usb-picker").classList.toggle("hidden", count < 2);
    if (!count) return;

    const selected = state.usbDevices.find((device) => device.udid === udid);
    select.value = selected ? udid : "";
    select.options[0].textContent = udid && !selected ? "Manual UDID" : "Choose an iPhone…";
    const box = $("usb-devices-box");
    if (selected) box.textContent = "Selected " + selected.label;
    else if (udid) box.textContent = "Using the device UDID entered in Advanced.";
    else if (count > 1) box.textContent = count + " iPhones connected. Choose one before starting the backup.";
    else box.textContent = "One iPhone connected. The backup will detect it automatically.";
  }

  async function detectUsb() {
    forgetUsbPassword();
    const box = $("usb-devices-box");
    const select = $("usb-device-select");
    state.usbBusy = true;
    pickStatus("");
    state.usbDevices = [];
    $("usb-udid").value = "";
    $("usb-password").value = "";
    select.replaceChildren();
    updateUsbControls();
    box.textContent = "Checking USB for connected iPhones…";
    try {
      const data = await api("/api/usb/devices");
      if (!data.devices?.length) {
        box.textContent = data.message || "No iPhone detected over USB.";
        return;
      }
      const devices = data.devices.filter((device) => (device.connection_type || "USB").toUpperCase() === "USB");
      if (!devices.length) {
        box.textContent = "No iPhone connected by USB. Check the cable and unlock your phone.";
        return;
      }
      if (devices.some((device) => !device.udid?.trim())) {
        box.textContent = "Could not identify every iPhone. Unlock the phones and try Detect iPhone again.";
        return;
      }
      state.usbDevices = devices.map((device) => ({ udid: device.udid.trim(), label: usbDeviceLabel(device) }));
      select.add(new Option("", ""));
      state.usbDevices.forEach((device) => select.add(new Option(device.label, device.udid)));
      if (state.usbDevices.length === 1) $("usb-udid").value = state.usbDevices[0].udid;
    } catch (err) {
      box.textContent = err.message;
    } finally {
      state.usbBusy = false;
      updateUsbControls();
    }
  }

  function updateUsbElapsedDisplay() {
    const el = $("usb-elapsed");
    if (!state.usbStartedAt) {
      el.textContent = "00:00";
      return;
    }
    const endTs = state.usbFinishedAt || Date.now() / 1000;
    el.textContent = fmtElapsed(endTs - state.usbStartedAt);
  }

  let usbDiagnosticLog = "";

  function renderUsbState(st) {
    if (st.automation && !savingUsb) usbWindows = st.automation;
    const slot = st.staged_import ? $("staged-usb-progress")
      : st.pick_chats ? $("pick-usb-progress") : $("backup-usb-progress");
    if ($("usb-progress-panel").parentElement !== slot) {
      slot.append($("usb-progress-panel"), $("usb-cancel-btn"));
    }
    const report = st.status === "completed" ? st.last_report : null;
    const missing = Number(report?.media_unavailable || 0);
    const progress = $("usb-progress-msg");
    let message = st.message || report?.detail || "Ready for USB backup.";
    if (st.phase === "streaming" && st.transfer_mode === "incremental" && st.kept_files >= 1000) {
      message = "The iPhone is sending a large transfer despite the request for changes only. Filtering files on this PC…";
    }
    if (report?.detail && !message.includes(report.detail)) message += " " + report.detail;
    if (missing) message += " Check the source and preview attachments again to retry missing files.";
    const waiting = ["waiting_device", "sending", "sending_index", "comparing", "listing", "returning_index", "finalizing"].includes(st.phase);
    const comparing = st.index_sent_at && !st.first_files_at && ["waiting_device", "listing", "comparing"].includes(st.phase);
    if (comparing) {
      const elapsed = fmtElapsed(Date.now() / 1000 - st.index_sent_at);
      message = "Index sent " + elapsed + " ago. Waiting for the iPhone to send changes.";
      if (st.directory_requests) message += " File lists sent: " + st.directory_requests.toLocaleString() + ".";
    }
    if (st.phase === "finalizing" && st.index_returned_at) {
      message = "Index returned " + fmtElapsed(Date.now() / 1000 - st.index_returned_at) +
        " ago. Waiting for the iPhone to finish.";
    }
    if (waiting && st.activity_age >= 15) {
      message += " Last USB update " + fmtElapsed(st.activity_age) + " ago.";
      if (st.activity_age >= 60) message += " Keep it connected and check for a prompt. This can take several minutes.";
    }
    if (st.automatic) {
      message = (st.include_media ? "Automatic · Messages + media. " : "Automatic · Messages only. ") + message;
      if (st.media_notice && st.phase !== "error") message += " " + st.media_notice;
      if (st.transfer_mode === "full" && st.full_reason) message += " " + st.full_reason + ".";
    }
    progress.textContent = message;
    progress.classList.toggle("result-note", missing > 0);
    progress.classList.toggle("error", missing > 0);
    const pctVal = Math.max(0, Math.min(100, Number(st.percent || 0)));
    const running = st.status === "running" || st.status === "importing";
    const measured = ["preparing", "streaming", "moving", "importing"].includes(st.phase) && pctVal > 0;
    const busy = running && !measured;
    const track = $("usb-track");
    track.classList.toggle("busy", busy);
    track.setAttribute("aria-valuetext", message);
    if (busy) track.removeAttribute("aria-valuenow");
    else track.setAttribute("aria-valuenow", String(pctVal));
    $("usb-progress-pct").textContent = busy ? "Working…" :
      (pctVal > 0 && pctVal < 100 ? pctVal.toFixed(1) : Math.round(pctVal)) + "%";
    $("usb-progress-bar").style.width = busy ? "100%" : pctVal + "%";
    $("usb-progress-panel").querySelector(".progress-metrics").classList.toggle("hidden", !!st.staged_import);
    const gb = n => (n > 0 && n < 1e7 ? "<0.01" : (n / 1e9).toFixed(2)) + " GB";
    $("usb-kept-mb").textContent = gb(st.kept_bytes || 0);
    if (st.storage) {
      const free = st.storage.free_bytes;
      $("usb-storage").textContent = "USB backup · " + (st.backup_folder || st.storage.staging)
        + " · " + (free == null ? "Free space unavailable" : gb(free) + " free")
        + " · Imported chats and media · " + st.storage.vault;
    }
    $("usb-kept-files").textContent = Number(st.kept_files || 0).toLocaleString();
    $("usb-discarded-files").textContent = Number(st.discarded_files || 0).toLocaleString();

    const phaseLabels = {
      idle: "Idle",
      connecting: "Connecting",
      preparing: "Preparing backup",
      verifying: "Verifying backup",
      waiting_unlock: "Waiting for Unlock",
      waiting_passcode: "Waiting for Passcode",
      stopping: "Stopping",
      waiting_device: "Waiting for iPhone",
      sending_index: "Sending backup index",
      returning_index: "Returning backup index",
      reindexing: "Updating backup index",
      sending: "Sending data to iPhone",
      comparing: "Waiting for changes",
      listing: "Checking file lists",
      updating: "Updating files",
      streaming: "Receiving files",
      moving: "Moving files",
      cleanup: "Cleaning up",
      indexing: "Backup index",
      opening: "Opening backup",
      awaiting_password: "Saved · Import pending",
      saving: "Saving chats",
      archiving: "Updating AI archive",
      syncing: "Syncing shared folder",
      finalizing: "Finalizing",
      importing: "Importing",
      choose_chats: "Ready to pick chats",
      completed: "Completed",
      cancelled: "Cancelled",
      error: "Error",
    };
    const phaseKey = String(st.phase || st.status || "idle").toLowerCase();
    const badge = $("usb-phase-badge");
    const phase = comparing ? "Waiting for changes" : phaseLabels[phaseKey] || phaseKey;
    if (["archiving", "syncing"].includes(phaseKey)) {
      progress.textContent = "Import complete. You can browse Chats now. " + message;
      if (!state.usbChatsReady) markHistoryStale();
      state.usbChatsReady = true;
    } else {
      state.usbChatsReady = false;
    }
    if (pendingUsb && pendingUsb.started !== st.started_at) forgetUsbPassword();
    if (!running && pendingUsb) {
      if (st.status === "completed" && st.last_report && st.udid && !st.pick_chats &&
          !st.staged_import && $("usb-remember").checked) {
        rememberedUsb = { device: st.udid, password: pendingUsb.password };
      } else {
        forgetUsbPassword();
      }
      pendingUsb = null;
    }
    const mode = st.transfer_mode === "incremental" ? (st.mode_confirmed ? "Incremental backup" : "Incremental requested") :
      st.transfer_mode === "full" ? "Full backup" : "";
    const step = $("usb-step");
    const saved = st.backup_saved && !st.staged_import ? "Backup saved · 100%" : "";
    const current = st.backup_saved && st.status === "error" ? "Import stopped" : phase;
    step.textContent = [mode, st.full_reason, saved, current].filter(Boolean).join("  /  ");
    step.classList.toggle("hidden", st.status === "idle");
    badge.textContent = current;
    if (st.status === "error" || missing) {
      badge.className = "badge badge-warn";
    } else if (st.status === "completed" || phaseKey === "streaming" || phaseKey === "importing") {
      badge.className = "badge badge-safe";
    } else if (phaseKey === "waiting_passcode" || phaseKey === "waiting_unlock") {
      badge.className = "badge badge-warn";
    } else {
      badge.className = "badge";
    }

    $("usb-progress-panel").classList.toggle("is-error", st.status === "error");

    state.usbStartedAt = st.started_at || null;
    state.usbFinishedAt = running ? null : st.finished_at || null;
    updateUsbElapsedDisplay();
    if (running && !state.usbElapsedTimer) {
      state.usbElapsedTimer = setInterval(updateUsbElapsedDisplay, 1000);
    } else if (!running && state.usbElapsedTimer) {
      clearInterval(state.usbElapsedTimer);
      state.usbElapsedTimer = null;
    }

    const logEl = $("usb-live-log");
    const logDetails = $("usb-log-details");
    usbDiagnosticLog = st.diagnostic_log || "";
    $("usb-copy-log").classList.toggle("hidden", !usbDiagnosticLog);
    const logs = Array.isArray(st.logs) ? st.logs : [];
    $("usb-copy-full").classList.toggle("hidden", !logs.length);
    const jobKey = String(st.log_session || st.started_at || (st.status === "idle" ? "idle" : "active"));
    const newJob = logDetails.dataset.job !== jobKey;
    if (newJob) {
      logDetails.dataset.job = jobKey;
      logDetails.open = running || st.status === "error";
      $("usb-copy-manual").classList.add("hidden");
      $("usb-copy-manual").value = "";
    }
    const logText = logs.length ? logs.join("\n") : st.status === "error" && st.message
      ? "Error: " + st.message : "Waiting to start USB backup…";
    if (newJob || logEl.textContent !== logText) {
      const follow = newJob || logEl.scrollHeight - logEl.clientHeight - logEl.scrollTop < 8;
      const top = logEl.scrollTop;
      logEl.textContent = logText;
      logEl.scrollTop = follow ? logEl.scrollHeight : top;
      $("usb-log-hint").textContent = logs.length ?
        logs.length + (logs.length === 1 ? " event" : " events") : "";
    }

    protectedRefresh = running && st.pick_chats && st.protected_backup;
    previousTransfer = st.pick_chats && ["error", "cancelled"].includes(st.status) && st.previous_path
      ? { path: st.previous_path, udid: st.udid } : null;
    state.usbRunning = running;
    updateUsbControls();
    $("usb-cancel-btn").classList.toggle("hidden", st.status !== "running" || phaseKey === "stopping");
    if (running) {
      openedTransfer = "";
      if (!state.usbPollTimer) {
        let polling = false;
        state.usbPollTimer = setInterval(async () => {
          if (polling) return;
          polling = true;
          await loadUsbStatus();
          polling = false;
        }, 1000);
      }
      return;
    }
    const wasPolling = Boolean(state.usbPollTimer);
    clearInterval(state.usbPollTimer);
    state.usbPollTimer = null;
    if (phaseKey === "awaiting_password" && st.ready_path) {
      if (state.view === "import" && openedTransfer !== st.ready_path) {
        openedTransfer = st.ready_path;
        loadStagedBackups("", null, st.ready_path);
      }
      return;
    }
    if (st.pick_chats && st.status === "completed" && phaseKey === "choose_chats") {
      if (!st.ready_path) {
        pickStatus("The transfer finished without a matching WhatsApp database. Check the transfer log.", true);
        return;
      }
      const transfer = JSON.stringify([st.ready_path, st.started_at, st.finished_at]);
      if (state.view === "import" && followTransfer && openedTransfer !== transfer) {
        openedTransfer = transfer;
        loadStagedBackups(st.ready_path);
      } else if (wasPolling) {
        loadStagedBackups();
      }
    } else if (wasPolling && !st.staged_import) {
      loadStagedBackups();
      if (st.status === "completed") {
        markHistoryStale();
        loadOverview();
      }
    }
  }

  async function loadUsbStatus() {
    const request = ++usbStatusRequest;
    try {
      const st = await api("/api/usb/status");
      if (request === usbStatusRequest) renderUsbState(st);
    } catch (_e) {
      if (request === usbStatusRequest && state.usbRunning) {
        $("usb-progress-msg").textContent = "Waiting for a status update from Vault. Retrying automatically…";
      }
    }
  }

  async function startUsbBackup(pickChats = false, retryDevice = "", media = false) {
    if ((retryDevice ? $("pick-retry") : $("usb-start-btn")).disabled || pendingScope()) return;
    if (pickChats && !retryDevice && !$("usb-udid").value.trim()) {
      await detectUsb();
      if (!$("usb-udid").value.trim()) {
        if (state.usbDevices.length > 1) $("usb-device-select").focus();
        return;
      }
      if ($("pick-usb-start").disabled || pendingScope()) return;
    }
    if (!pickChats && $("usb-remember").checked && !rememberedUsb && !$("usb-password").value) {
      showBackupPassword("usb", true);
      $("usb-auto-note").textContent = "Enter the backup password first, or uncheck Remember to continue without one.";
      return;
    }
    ++usbStatusRequest;
    ++stagedListRequest;
    openedTransfer = "";
    followTransfer = pickChats;
    state.usbBusy = true;
    pickStatus(pickChats ? "Starting the transfer. Keep your iPhone connected…" : "");
    updateUsbControls();
    try {
      const requested = retryDevice || $("usb-udid").value.trim();
      if (rememberedUsb && requested && requested.toLowerCase() !== rememberedUsb.device.toLowerCase()) {
        forgetUsbPassword();
      }
      const saved = !pickChats && useWindowsPassword();
      const device = requested || (!pickChats && rememberedUsb?.device) || (saved && usbWindows.udid) || "";
      const verify = refreshPasswordDevice && refreshPasswordDevice.toLowerCase() === device.toLowerCase();
      const payload = {
        udid: device,
        pick_chats: pickChats,
        include_media: !pickChats && media,
        incremental: pickChats || $("usb-incremental").checked,
        password: pickChats ? (verify && $("pick-refresh-password").value) || null
          : $("usb-password").value || rememberedUsb?.password || null,
      };
      if (saved) payload.use_saved = true;
      $("pick-refresh-password").value = "";
      $("usb-password").value = "";
      const st = await api("/api/usb/start", { method: "POST", body: JSON.stringify(payload) });
      if (!pickChats && payload.password && $("usb-remember").checked && st.started_at) {
        pendingUsb = { password: payload.password, started: st.started_at };
      }
      ++usbStatusRequest;
      pickStatus("");
      renderUsbState(st);
      if (!pickChats) showToast(media ? "Media Backup started." : "Quick Backup started. Existing media stays in your vault.");
    } catch (err) {
      if (pickChats) pickStatus(err.message, true);
      else showToast(err.message);
    } finally {
      state.usbBusy = false;
      updateUsbControls();
    }
  }

  function getSelectedStagedBackup() {
    if (!state.stagedBackups.length) return null;
    const sel = $("staged-backup-select");
    return state.stagedBackups.find((b) => b.path === sel.value) || null;
  }

  function stagedIdentity(item) {
    return item ? JSON.stringify([item.path, item.udid, item.updated_at, item.encrypted, item.pick_chats]) : "";
  }

  function updateSelectedStagedDisplay() {
    // An incremental transfer can replace the contents of the same folder.
    const item = getSelectedStagedBackup();
    const key = stagedIdentity(item);
    $("staged-backup-description").textContent = item?.pick_chats
      ? "Pick chats from the database on this PC. Text needs no further transfer. Your saved privacy settings apply to configured sync."
      : "Use a backup already on this PC without another USB transfer.";
    if (stagedKey !== key) {
      stagedKey = key;
      if (item?.encrypted) passwordTarget = "staged";
      ++stagedPreviewRequest;
      stagedPicker.reset();
      $("staged-import-result").classList.add("hidden");
      $("staged-password").value = "";
    }
    if (!item) {
      $("staged-backup-card").classList.toggle("hidden", !state.stagedBackups.length);
      $("staged-size-badge").classList.add("hidden");
      $("staged-encrypted-badge").classList.add("hidden");
      $("staged-backup-meta").textContent = "Choose a backup to preview or import.";
      $("staged-backup-path").textContent = "—";
      updateUsbControls();
      return;
    }
    $("staged-backup-card").classList.remove("hidden");
    updateUsbControls();
    $("staged-size-badge").classList.remove("hidden");
    $("staged-size-badge").textContent = fmtBytes(item.size_bytes || 0);
    $("staged-encrypted-badge").classList.toggle("hidden", !item.encrypted);
    $("staged-backup-path").textContent = item.path || "—";
    const devLabel = item.device_name ? item.device_name : item.udid ? item.udid.slice(0, 14) : "iPhone";
    const tsLabel = item.updated_at ? "Updated " + fmtDateTime(item.updated_at) : "";
    $("staged-backup-meta").textContent = [devLabel, tsLabel].filter(Boolean).join(" · ");
  }

  function renderStagedBackups(list, readyPath = "") {
    state.stagedBackups = Array.isArray(list) ? list : [];
    const sel = $("staged-backup-select");
    const prevVal = readyPath || sel.value;
    const keep = state.stagedBackups.some((b) => b.path === prevVal);
    const choose = state.stagedBackups.length > 1 || (prevVal && !keep);
    sel.replaceChildren();
    if (choose) sel.add(new Option("Choose a backup…", ""));
    for (const item of state.stagedBackups) {
      const name = item.device_name || "iPhone Backup";
      const label = [name, item.udid && "…" + item.udid.slice(-8), item.pick_chats ? "Pick chats" : item.quick ? "Quick Backup" : "USB backup", fmtBytes(item.size_bytes),
        item.updated_at && fmtDateTime(item.updated_at), item.encrypted && "Encrypted"];
      sel.add(new Option(label.filter(Boolean).join(" · "), item.path));
    }
    if (keep) sel.value = prevVal;
    $("staged-select-wrap").classList.toggle("hidden", !choose);
    updateSelectedStagedDisplay();
  }

  async function loadStagedBackups(readyPath = "", previous = null, savedPath = "") {
    if (openingTransfer) return;
    const request = ++stagedListRequest;
    if (readyPath) {
      openingTransfer = true;
      updateUsbControls();
      pickStatus(previous ? "Checking the last successful backup…" : "Locating the transferred WhatsApp database…");
    }
    try {
      const data = await api("/api/usb/staged");
      if (request !== stagedListRequest) return;
      if (!readyPath) return renderStagedBackups(data.staged || [], savedPath);
      // A different staged backup, even from the same phone, must never
      // receive the selection or password intended for this transfer.
      const item = data.staged?.find((entry) => entry.path === readyPath && entry.pick_chats);
      if (previous && (stagedIdentity(previous) !== stagedIdentity(item) ||
          stagedIdentity(previous) !== stagedIdentity(previousPickerBackup()))) {
        previousTransfer = null;
        renderStagedBackups(data.staged || []);
        throw new Error("The previous backup changed or is no longer available. Review the available backups before choosing one.");
      }
      if (!item) throw new Error("The transferred database is unavailable. Check the transfer log and try again.");
      if (state.view !== "import" || !followTransfer) {
        openedTransfer = "";
        pickStatus("");
        return;
      }
      // Recovery always starts a fresh preview, even if the same directory
      // was already selected before the interruption. Never reuse a password.
      if (previous) stagedKey = "";
      renderStagedBackups(data.staged, readyPath);
      $("staged-backup-card").scrollIntoView({ block: "start" });
      if (item.encrypted) {
        pickStatus("Enter the backup password below, then choose Preview & Pick Chats.");
        showBackupPassword("staged");
        $("staged-password").focus({ preventScroll: true });
      } else {
        pickStatus("");
        openingTransfer = false;
        await previewStagedBackupChats();
      }
    } catch (err) {
      if (readyPath && request === stagedListRequest) {
        openedTransfer = "";
        pickStatus(err.message, true);
      }
    } finally {
      if (readyPath) {
        openingTransfer = false;
        updateUsbControls();
      }
    }
  }

  async function postImportWithScope(url, body) {
    if (!state.savedScope) {
      const filter = await api("/api/sync/filter");
      if (pendingScope()) throw new Error("Save or discard privacy changes before importing.");
      if (!state.savedScope) applySavedScope(filter);
    }
    const scope = state.savedScope;
    const res = await postWithScope(url, body);
    // Imports may add effective chat IDs. Preserve any newer privacy edits.
    if (!state.scopeDirty && state.savedScope === scope && res.sync_filter) {
      state.savedScope = res.sync_filter;
      renderAiFolderScope();
    }
    return res;
  }

  function showImportResult(out, res) {
    markHistoryStale();
    const report = res.report || {};
    const hooks = res.hooks || {};
    const sync = hooks.cloud_sync || {};
    const warnings = [];
    if (hooks.ai_archive_error) warnings.push("AI archive refresh failed. " + hooks.ai_archive_error);
    if (hooks.cloud_sync_error) warnings.push("Sync failed. " + hooks.cloud_sync_error);
    if (hooks.compact_error) warnings.push(hooks.compact_error);
    if (sync.ai_cleanup_pending) {
      warnings.push("The shared AI archive may still include removed chats. Use Sync Now to retry cleanup.");
    }
    if (sync.bundles_pending || sync.messages_deferred) {
      warnings.push("Some messages are waiting for attachments. Check the shared folder and sync again.");
    }
    out.className = warnings.length ? "result-note error" : "result-note";
    out.textContent = [report.detail || "Imported into the local vault.", ...warnings].join(" ");
    const archive = archiveUpdateSummary(hooks.ai_archive, false);
    if (!archiveUpdating && (archive || hooks.ai_archive_error)) clearArchiveUpdate();
    if (archive && !hooks.ai_archive_error) out.textContent += " Local AI archive updated. " + archive + ".";
    out.classList.remove("hidden");
    showToast(warnings.length ? "Imported locally. Check the warnings." : "Imported into the local vault.");
  }

  async function importStagedBackup(selectedJids) {
    if (stagedPicker.wantsMedia() || pendingScope()) return;
    const item = getSelectedStagedBackup();
    const out = $("staged-import-result");
    out.classList.add("hidden");
    if (!item || (item.pick_chats && !selectedJids?.length)) return;
    ++stagedListRequest;

    const btn = $("staged-import-btn");
    const selBtn = $("staged-import-selected-btn");
    const prevLabel = btn.textContent;
    state.importingStaged = true;
    updateUsbControls();
    btn.textContent = "Importing backup…";
    const monitor = setInterval(() => {
      if (!state.usbPollTimer) loadUsbStatus();
    }, 1000);

    try {
      const pw = item.encrypted ? $("staged-password").value || null : null;
      const body = {
        path: item.path,
        udid: item.udid,
        backup_password: pw,
      };
      if (Array.isArray(selectedJids)) {
        if (!selectedJids.length) {
          throw new Error("Select at least one chat to import.");
        }
        if (requiresChatSelection("staged")) body.remember_selection = $("staged-remember").checked;
        body.selected_chat_jids = selectedJids;
      }
      const res = await postImportWithScope("/api/usb/import-staged", body);
      $("staged-password").value = "";
      pickStatus("");
      showImportResult(out, res);
      if (Array.isArray(res.staged)) renderStagedBackups(res.staged);
      loadOverview();
    } catch (err) {
      out.className = "result-note error";
      out.textContent = err.message;
      out.classList.remove("hidden");
    } finally {
      clearInterval(monitor);
      loadUsbStatus();
      btn.disabled = false;
      selBtn.disabled = !state.stagedPreviewSelectedJids.size;
      btn.textContent = prevLabel;
      state.importingStaged = false;
      updateUsbControls();
    }
  }

  let stagedPreviewRequest = 0;
  let localPreviewRequest = 0;
  let stagedKey = "";

  async function previewStagedBackupChats() {
    const request = ++stagedPreviewRequest;
    const item = getSelectedStagedBackup();
    const out = $("staged-import-result");
    out.classList.add("hidden");
    if (!item) return;
    stagedPicker.loading();
    try {
      state.usbBusy = true;
      updateUsbControls();
      const pw = item.encrypted ? $("staged-password").value || null : null;
      const data = await api("/api/import/preview-ios", {
        method: "POST",
        body: JSON.stringify({ path: item.path, backup_password: pw }),
      }).finally(() => {
        state.usbBusy = false;
        updateUsbControls();
      });
      if (request !== stagedPreviewRequest) return;
      stagedPicker.reset(data.chats || [], data.previous_selection || []);
    } catch (err) {
      if (request !== stagedPreviewRequest) return;
      stagedPicker.reset();
      out.className = "result-note error";
      out.textContent = err.message;
      out.classList.remove("hidden");
    }
  }

  function setLocalImportBusy(busy) {
    $("local-import-controls").inert = busy;
    $("pick-local-find").disabled = busy || $("find-apple-backups").disabled;
  }

  // The desktop session retains only one attachment review, across both sources.
  let invalidateMediaReview = null;

  function createOriginalsPicker(invalidate, notice, confirm) {
    const find = $("staged-originals-find");
    const status = $("staged-originals-status");
    const field = $("staged-originals-field");
    const select = $("staged-originals-select");
    const path = $("staged-originals-path");
    const password = $("staged-originals-password");
    const hint = status.textContent;
    const usb = select.options[0];
    const usbNotice = notice.textContent;
    const usbConfirm = confirm.textContent;
    let generation = 0;

    function renderSource() {
      const option = select.selectedOptions[0];
      const local = Boolean(select.value && option !== usb);
      password.value = "";
      password.disabled = !local || option.dataset.encrypted !== "true";
      password.required = !password.disabled;
      $("staged-originals-unlock").classList.toggle("hidden", password.disabled);
      path.classList.toggle("hidden", !local);
      path.textContent = local ? select.value : "";
      notice.classList.toggle("error", !local);
      notice.textContent = local
        ? "Vault imports messages from the current staged backup and only matching originals from " +
          option.dataset.label + ". Missing files are skipped. No USB transfer will start."
        : select.value ? usbNotice : "";
      confirm.textContent = local ? "Import Without USB" : usbConfirm;
    }

    function reset() {
      ++generation;
      find.disabled = false;
      field.classList.add("hidden");
      select.replaceChildren(usb);
      select.value = usb.value;
      status.textContent = hint;
      renderSource();
    }

    find.addEventListener("click", async () => {
      const item = getSelectedStagedBackup();
      if (!item?.pick_chats || find.disabled) return;
      const request = ++generation;
      // Once asked for local files, never fall back to USB on a miss or an error.
      find.disabled = true;
      field.classList.add("hidden");
      select.replaceChildren(new Option("Choose a backup or USB…", ""));
      status.textContent = "Looking for backups of this iPhone on this computer…";
      renderSource();
      invalidate();
      try {
        const { sources } = await api("/api/import/media-sources", {
          method: "POST", body: JSON.stringify({ path: item.path }),
        });
        if (request !== generation) return;
        for (const source of sources) {
          const date = Date.parse(source.date);
          const when = Number.isFinite(date) ? new Date(date).toLocaleString() : "Unknown date";
          const kind = source.kind === "vault" ? "Vault" : "Apple";
          const label = [source.name, when, kind, source.encrypted && "Encrypted"].filter(Boolean).join(" · ");
          const option = new Option(label + " · " + source.path, source.path);
          option.dataset.encrypted = String(source.encrypted);
          option.dataset.label = label;
          select.add(option);
        }
        status.textContent = sources.length
          ? sources.length.toLocaleString() + (sources.length === 1 ? " local backup" : " local backups") + " found for this iPhone."
          : "No local backup found for this iPhone. Try again, choose USB or import text only.";
      } catch (err) {
        if (request !== generation) return;
        status.textContent = err.message;
      }
      select.add(usb);
      select.value = "";
      find.disabled = false;
      field.classList.remove("hidden");
      if (state.view === "import" && [find, document.body].includes(document.activeElement)) select.focus();
    });
    select.addEventListener("change", () => {
      renderSource();
      invalidate();
    });
    password.addEventListener("input", invalidate);

    return {
      reset,
      clearPassword() { password.value = ""; },
      ready() { return Boolean(select.value && (password.disabled || password.value)); },
      requestFields() {
        if (select.value === usb.value) return {};
        return { originals_path: select.value, originals_password: password.disabled ? null : password.value };
      },
    };
  }

  function createMediaOptions(prefix, selected, textButton) {
    const staged = prefix === "staged";
    const fields = $(prefix + "-media-options");
    const boxes = Array.from(fields.querySelectorAll('input[type="checkbox"]'));
    const preview = $(prefix + "-media-plan");
    const confirm = $(prefix + "-media-confirm");
    const info = $(prefix + "-media-info");
    const notice = $(prefix + "-media-notice");
    const output = $(prefix + "-import-result");
    const password = staged ? $("staged-password") : $("local-import-password");
    const originals = staged ? createOriginalsPicker(invalidate, notice, confirm) : null;
    let revision = 0;
    let checking = false;
    let review = null;

    function wantsMedia() {
      return !fields.classList.contains("hidden") && boxes.some((box) => box.checked);
    }

    function update() {
      const chosen = wantsMedia();
      textButton.classList.toggle("hidden", chosen);
      $(prefix + "-media-review").classList.toggle("hidden", !chosen);
      preview.disabled = checking || !selected.size || !chosen || Boolean(originals && !originals.ready());
      confirm.disabled = !review || preview.disabled;
    }

    function invalidate() {
      if (invalidateMediaReview === invalidate) invalidateMediaReview = null;
      ++revision;
      review = null;
      checking = false;
      info.textContent = "";
      notice.classList.toggle("hidden", !notice.textContent);
      confirm.classList.add("hidden");
      update();
    }

    function reset(available) {
      fields.classList.toggle("hidden", !available);
      boxes.forEach((box) => { box.checked = false; });
      originals?.reset();
      invalidate();
    }

    function selectionChanged() {
      if (wantsMedia()) originals?.clearPassword();
      else originals?.reset();
      invalidate();
    }

    // Re-read the password for each request. Never cache it with the plan.
    function requestBody() {
      return {
        path: staged ? getSelectedStagedBackup()?.path : $("local-import-path").value.trim(),
        backup_password: staged && !getSelectedStagedBackup()?.encrypted ? null : password.value || null,
        selected_chat_jids: Array.from(selected),
        media_types: boxes.filter((box) => box.checked).map((box) => box.value),
        ...originals?.requestFields(),
      };
    }

    boxes.forEach((box) => box.addEventListener("change", selectionChanged));
    password.addEventListener("input", selectionChanged);
    preview.addEventListener("click", async () => {
      if (preview.disabled || fields.disabled || !wantsMedia() || pendingScope()) return;
      if (invalidateMediaReview) invalidateMediaReview();
      invalidate();
      invalidateMediaReview = invalidate;
      const request = revision;
      checking = true;
      update();
      if (staged) {
        state.usbBusy = true;
        updateUsbControls();
      }
      output.classList.add("hidden");
      info.className = "muted-text";
      info.textContent = "Checking attachments for the selected chats…";
      try {
        const body = requestBody();
        const usb = staged && !body.originals_path;
        const plan = await api("/api/import/media-plan", {
          method: "POST", body: JSON.stringify(body),
        });
        if (request !== revision) return;
        const count = plan.media_files;
        if (Boolean(plan.local_originals) !== Boolean(body.originals_path) ||
            ((count || body.originals_path) && plan.requires_usb !== usb)) {
          throw new Error("The backup source changed. Preview the chats again.");
        }
        const saved = plan.already_saved || 0;
        const working = plan.working_bytes ?? plan.media_bytes * (usb ? 2 : 1);
        const tooLarge = working > plan.free_bytes;
        const minimum = plan.unknown_sizes ? "at least " : "";
        const notes = [
          count.toLocaleString() + (count === 1 ? " file" : " files") + " to import",
          saved.toLocaleString() + " already saved",
          plan.unavailable.toLocaleString() + " unavailable",
        ];
        const allSaved = !count && saved && !plan.unavailable;
        info.className = allSaved || (count && !tooLarge && !plan.unavailable) ? "result-note" : "result-note error";
        if (!count) {
          notice.classList.toggle("hidden", usb);
          info.textContent = notes.join(" · ") + ". " + (allSaved
            ? "All matching files are in the vault. No USB transfer needed."
            : "No files available to import. Change your selection or try another backup.") +
            " Uncheck all attachment types to import text only.";
        } else {
          notes.push(minimum + fmtBytes(plan.media_bytes) + " of attachments");
          if (plan.without_checksum) notes.push(plan.without_checksum.toLocaleString() + " without a backup checksum");
          if (plan.unknown_sizes) notes.push(plan.unknown_sizes.toLocaleString() + " with unknown size");
          notes.push(minimum + fmtBytes(working) + " of disk space needed", fmtBytes(plan.free_bytes) + " free");
          info.textContent = notes.join(" · ") + ". " +
            (usb ? "This estimate includes a temporary copy. USB traffic can be much larger. " : "") +
            (tooLarge ? "Free up disk space or choose fewer attachments."
              : "Allow extra space for the database and metadata. Confirm within 15 minutes.");
        }
        if (count > 0 && !tooLarge && plan.plan_token) {
          review = { token: plan.plan_token, originals: body.originals_path };
        }
        confirm.classList.remove("hidden");
      } catch (err) {
        if (request !== revision) return;
        info.className = "result-note error";
        info.textContent = err.message;
      } finally {
        if (staged) {
          state.usbBusy = false;
          updateUsbControls();
        }
        if (request === revision) {
          checking = false;
          update();
        }
      }
    });

    confirm.addEventListener("click", async () => {
      if (fields.disabled || confirm.disabled || !review || !wantsMedia() || !requiresChatSelection(prefix) || pendingScope()) return;
      const body = { ...requestBody(), plan_token: review.token, remember_selection: $(prefix + "-remember").checked };
      if (review.originals !== body.originals_path) return invalidate();
      const usb = staged && !body.originals_path;
      originals?.clearPassword();
      invalidate();
      if (staged) {
        ++usbStatusRequest;
        ++stagedListRequest;
        followTransfer = false;
        state.importingStaged = true;
        updateUsbControls();
      } else {
        setLocalImportBusy(true);
      }
      output.className = "muted-text";
      output.textContent = usb ? "Starting the second USB transfer…" : "Importing selected chats and attachments…";
      try {
        const res = await postImportWithScope("/api/import/selected-media", body);
        password.value = "";
        if (staged) {
          ++usbStatusRequest;
          pickStatus("");
          stagedPicker.reset();
        }
        if (usb) {
          output.classList.add("hidden");
          renderUsbState(res.usb);
          if (state.view === "import") $("pick-usb-progress").scrollIntoView({ block: "center" });
        } else {
          showImportResult(output, res);
          loadOverview();
        }
      } catch (err) {
        output.className = "result-note error";
        output.textContent = err.message + " Use Preview Attachments to review the selection again.";
      } finally {
        if (staged) {
          state.importingStaged = false;
          updateUsbControls();
        } else {
          setLocalImportBusy(false);
        }
      }
    });

    return { reset, invalidate: selectionChanged, wantsMedia };
  }

  // Both backup sources submit JIDs, so combine multiple sessions for the same
  // JID into one selectable chat and count all messages the importer will see.
  function createChatPicker(prefix, search, selectAll, selectNone, selected) {
    const panel = $(prefix + "-preview-panel");
    const list = $(prefix + "-preview-list");
    const submit = $(prefix + "-import-selected-btn");
    const media = createMediaOptions(prefix, selected, submit);
    const open = $(prefix + "-preview-btn");
    const importAll = $(prefix + "-import-btn");
    const openLabel = open.textContent;
    const review = $(prefix + "-preview-review");
    const range = $(prefix + "-preview-range");
    const previous = $(prefix + "-preview-prev");
    const next = $(prefix + "-preview-next");
    const summary = $(prefix + "-preview-selected-count");
    const pageSize = 50;
    let chats = [];
    let matches = [];
    let page = 0;
    let reviewing = false;
    let selectedMessages = 0;
    let selectionChanged = false;

    function updateSummary() {
      if (selectionChanged) media.invalidate();
      selectionChanged = false;
      summary.textContent = selected.size.toLocaleString() + (selected.size === 1 ? " chat" : " chats") +
        " selected · " + selectedMessages.toLocaleString() + (selectedMessages === 1 ? " message" : " messages");
      submit.disabled = !selected.size;
      review.disabled = !selected.size && !reviewing;
      selectNone.disabled = !selected.size;
    }

    function toggle(chat, checked) {
      if (checked === selected.has(chat.jid)) return;
      selectionChanged = true;
      if (checked) selected.add(chat.jid);
      else selected.delete(chat.jid);
      selectedMessages += checked ? chat.count : -chat.count;
    }

    function render() {
      const start = page * pageSize;
      const rows = matches.slice(start, start + pageSize);
      range.textContent = rows.length
        ? (start + 1).toLocaleString() + "–" + (start + rows.length).toLocaleString() +
          " of " + matches.length.toLocaleString()
        : "0 matches";
      previous.disabled = page === 0;
      next.disabled = start + pageSize >= matches.length;
      selectAll.disabled = reviewing || !matches.length;
      selectAll.textContent = "Select all matches (" + matches.length.toLocaleString() + ")";
      review.textContent = reviewing ? "Back to results" : "Review selected";
      review.setAttribute("aria-pressed", String(reviewing));
      search.classList.toggle("hidden", reviewing);
      list.replaceChildren();
      list.scrollTop = 0;
      if (!rows.length) list.textContent = reviewing ? "No chats selected." : "No chats match this filter.";
      for (const chat of rows) {
        const label = document.createElement("label");
        const checked = selected.has(chat.jid);
        label.className = "check-item" + (checked ? " is-selected" : "");
        label.innerHTML =
          '<span class="check-item-left"><input type="checkbox">' +
          '<span class="check-item-text"><span class="check-item-title" dir="auto">' + esc(chat.name) +
          '</span><span class="check-item-sub">' + (chat.is_group ? "Group" : "Direct") +
          " · " + chat.count.toLocaleString() + " messages" +
          (chat.last_message_at ? " · " + esc(fmtDateShort(chat.last_message_at)) : "") + "</span></span></span>";
        const box = label.querySelector("input");
        box.checked = checked;
        box.addEventListener("change", () => {
          toggle(chat, box.checked);
          if (reviewing) {
            const index = rows.indexOf(chat);
            filter(false);
            const boxes = list.querySelectorAll("input");
            (boxes[Math.min(index, boxes.length - 1)] || review).focus();
          } else {
            label.classList.toggle("is-selected", box.checked);
            updateSummary();
          }
        });
        list.append(label);
      }
      updateSummary();
    }

    function filter(resetPage = true) {
      const query = search.value.trim().toLowerCase();
      matches = chats.filter((chat) => reviewing ? selected.has(chat.jid) : chat.key.includes(query));
      page = resetPage ? 0 : Math.min(page, Math.max(0, Math.ceil(matches.length / pageSize) - 1));
      render();
    }

    function reset(rows = null, previousSelection = [], sourceKind = "") {
      open.disabled = false;
      open.textContent = openLabel;
      open.classList.toggle("hidden", !!rows);
      importAll.classList.toggle("hidden", !!rows || requiresChatSelection(prefix));
      panel.classList.toggle("hidden", !rows);
      selected.clear();
      media.reset(Boolean(rows) && requiresChatSelection(prefix) &&
        (prefix === "staged" || sourceKind === "itunes_backup"));
      selectedMessages = 0;
      reviewing = false;
      search.value = "";
      if (!rows) {
        chats = [];
        matches = [];
        list.replaceChildren();
        updateSummary();
        return;
      }
      const byId = new Map();
      for (const row of rows) {
        if (!row.jid) continue;
        const name = row.name || row.jid;
        const chat = byId.get(row.jid) || { ...row, name, key: row.jid.toLowerCase(), count: 0 };
        chat.key += "\n" + name.toLowerCase();
        chat.count += Number(row.message_count || 0);
        byId.set(row.jid, chat);
      }
      chats = Array.from(byId.values());
      const remember = requiresChatSelection(prefix);
      $(prefix + "-remember-field").classList.toggle("hidden", !remember);
      $(prefix + "-remember").checked = true;
      if (remember) {
        for (const jid of previousSelection) {
          if (byId.has(jid)) toggle(byId.get(jid), true);
        }
      }
      const restored = $(prefix + "-restored");
      restored.classList.toggle("hidden", !selected.size);
      restored.textContent = selected.size
        ? "Restored your previous selection. Review it before importing. New chats stay unchecked." : "";
      $(prefix + "-preview-summary").textContent = chats.length.toLocaleString() + " chats · " +
        chats.reduce((sum, chat) => sum + chat.count, 0).toLocaleString() + " messages";
      filter();
      search.focus({ preventScroll: true });
    }

    search.addEventListener("input", () => filter());
    selectAll.addEventListener("click", () => {
      matches.forEach((chat) => toggle(chat, true));
      render();
    });
    selectNone.addEventListener("click", () => {
      selected.clear();
      selectionChanged = true;
      selectedMessages = 0;
      reviewing = false;
      filter();
    });
    review.addEventListener("click", () => {
      reviewing = !reviewing;
      filter();
    });
    previous.addEventListener("click", () => { page--; render(); });
    next.addEventListener("click", () => { page++; render(); });
    $(prefix + "-preview-close").addEventListener("click", () => {
      reset();
      open.focus();
    });
    function loading() {
      reset();
      open.disabled = true;
      open.textContent = "Reading chats…";
      importAll.classList.add("hidden");
    }
    return { reset, loading, wantsMedia: media.wantsMedia };
  }

  const localPicker = createChatPicker("local", $("preview-chat-search"),
    $("preview-select-all"), $("preview-select-none"), state.previewSelectedJids);
  const stagedPicker = createChatPicker("staged", $("staged-preview-search"),
    $("staged-preview-select-all"), $("staged-preview-select-none"), state.stagedPreviewSelectedJids);

  async function findAppleBackups() {
    followTransfer = false;
    const button = $("find-apple-backups");
    const status = $("apple-backup-status");
    const field = $("apple-backup-field");
    const select = $("apple-backup-select");
    $("other-importers-drawer").open = true;
    button.scrollIntoView({ block: "center" });
    field.classList.add("hidden");
    $("pick-local-find").disabled = button.disabled = true;
    status.textContent = "Checking the standard backup folders on this computer…";
    try {
      const { backups } = await api("/api/import/apple-backups", { method: "POST", body: "{}" });
      select.replaceChildren(new Option("Choose a backup…", ""));
      for (const backup of backups) {
        const date = Date.parse(backup.date);
        const when = Number.isFinite(date) ? new Date(date).toLocaleString() : "Unknown date";
        const detail = backup.whatsapp === false ? "WhatsApp database not found" :
          backup.whatsapp === null ? "Encrypted · preview to check" :
            backup.encrypted ? "Encrypted · WhatsApp found" : "WhatsApp found";
        const option = new Option([backup.name, when, detail].join(" · "), backup.path);
        option.dataset.encrypted = String(Boolean(backup.encrypted || backup.whatsapp === null));
        option.disabled = backup.whatsapp === false;
        select.add(option);
      }
      field.classList.toggle("hidden", backups.length === 0);
      status.textContent = backups.some(b => b.whatsapp !== false)
        ? "Choose a backup to see its WhatsApp chats. No USB transfer is needed."
        : "No usable backup found here. You can enter another backup path below.";
      if (backups.length) select.focus();
    } catch (err) {
      status.textContent = err.message;
    } finally {
      $("pick-local-find").disabled = button.disabled = false;
    }
  }

  async function importLocalPath(selectedJids) {
    if (localPicker.wantsMedia() || pendingScope() || (requiresChatSelection("local") && !selectedJids?.length)) return;
    const out = $("local-import-result");
    out.classList.add("hidden");
    setLocalImportBusy(true);
    try {
      const pw = $("local-import-password").value || null;
      const body = {
        path: $("local-import-path").value.trim(),
        media_dir: $("apple-text-only").checked ? "" : $("local-media-dir").value.trim(),
        whatsapp_text_only: $("apple-text-only").checked,
        backup_password: pw,
      };
      if (Array.isArray(selectedJids)) {
        if (!selectedJids.length) {
          throw new Error("Select at least one chat to import.");
        }
        if (requiresChatSelection("local")) body.remember_selection = $("local-remember").checked;
        body.selected_chat_jids = selectedJids;
      }
      const res = await postImportWithScope("/api/import/local-path", body);
      $("local-import-password").value = "";
      showImportResult(out, res);
      loadOverview();
    } catch (err) {
      out.className = "result-note error";
      out.textContent = err.message;
      out.classList.remove("hidden");
    } finally {
      setLocalImportBusy(false);
    }
  }

  async function previewLocalIosChats() {
    const request = ++localPreviewRequest;
    const out = $("local-import-result");
    out.classList.add("hidden");
    const rawPath = $("local-import-path").value.trim();
    if (!rawPath) {
      out.className = "result-note error";
      out.textContent = "Enter an iTunes/Apple Devices backup folder or ChatStorage.sqlite path first.";
      out.classList.remove("hidden");
      return;
    }
    localPicker.loading();
    try {
      const pw = $("local-import-password").value || null;
      const data = await api("/api/import/preview-ios", {
        method: "POST",
        body: JSON.stringify({ path: rawPath, backup_password: pw }),
      });
      if (request !== localPreviewRequest) return;
      localPicker.reset(data.chats || [], data.previous_selection || [], data.source_kind);
      if ($("apple-backup-select").value && state.view === "import") {
        $("local-preview-panel").scrollIntoView({ block: "nearest" });
      }
    } catch (err) {
      if (request !== localPreviewRequest) return;
      localPicker.reset();
      out.className = "result-note error";
      out.textContent = err.message;
      out.classList.remove("hidden");
    }
  }

  async function uploadFile(file) {
    if (pendingScope()) return;
    if (!file) return;
    const out = $("upload-result");
    out.className = "result-note";
    out.textContent = "Importing " + file.name + "…";
    out.classList.remove("hidden");
    try {
      const res = await api("/api/import/upload", {
        method: "POST",
        headers: { "X-Filename": encodeURIComponent(file.name) },
        body: file,
      });
      showImportResult(out, res);
      loadOverview();
    } catch (err) {
      out.className = "result-note error";
      out.textContent = err.message;
    }
  }

  // ── Standalone AI folders and skills ──

  let folderScopeKey = "";
  let folderRevision = 0;
  let folderBusy = false;
  let estimatingMedia = false;

  function aiFolderStatus(message, error = false) {
    const status = $("ai-folder-status");
    status.className = error ? "result-note error" : "result-note";
    status.textContent = message;
  }

  function clearAiFolderResult(message = "", error = false) {
    ++folderRevision;
    estimatingMedia = false;
    $("ai-folder-result").classList.add("hidden");
    $("ai-folder-path").textContent = "";
    aiFolderStatus(message, error);
  }

  function renderAiFolderScope() {
    const scope = state.savedScope;
    const dirty = state.scopeDirty;
    const key = !scope || dirty ? "" : JSON.stringify([scope.mode, scope.needs_review,
      scope.effective_chat_ids, scope.allowed_chat_ids, scope.name_patterns]);
    // A folder is an immutable copy. Never present an old or delayed result
    // as matching a newly edited selection, even when the count is unchanged.
    if (key !== folderScopeKey) {
      folderScopeKey = key;
      $("ai-folder-media").checked = false;
      const stale = folderBusy || Boolean($("ai-folder-path").textContent);
      clearAiFolderResult(stale ? "Privacy settings changed. Earlier copies remain on disk." : "", stale);
    }
    const included = scope?.effective_chat_ids?.length || 0;
    const total = Number(scope?.total_chats || 0);
    let label;
    if (dirty) label = "Review your unsaved Privacy changes before creating a folder.";
    else if (!scope || scope.needs_review) label = "Review Privacy to confirm which chats to include.";
    else if (!total) label = "Import chats before creating a folder.";
    else if (!included) label = "No chats selected. Choose chats in Privacy.";
    else if (scope.mode === "all") label = "All chats included (" + total.toLocaleString() + ")";
    else label = included.toLocaleString() + " of " + total.toLocaleString() + " chats included";
    $("ai-folder-scope").textContent = label;
    const unavailable = !included || scope?.needs_review;
    $("ai-folder-media").disabled = folderBusy || dirty || unavailable;
    $("ai-folder-create").disabled = folderBusy || estimatingMedia || (!dirty && unavailable);
  }

  async function estimateAiFolderMedia() {
    clearAiFolderResult();
    estimatingMedia = $("ai-folder-media").checked;
    renderAiFolderScope();
    if (!estimatingMedia) return;
    const revision = folderRevision;
    const current = () => revision === folderRevision;
    aiFolderStatus("Checking space for original attachments…");
    try {
      const result = await postWithScope("/api/ai-archive/estimate", {}, current);
      if (!current()) return;
      const { media_files: count, media_bytes: bytes, free_bytes: free } = result;
      const short = bytes > free;
      const summary = count.toLocaleString() + (count === 1 ? " unique file" : " unique files") +
        " · " + fmtBytes(bytes) + " extra for originals · " + fmtBytes(free) + " available";
      aiFolderStatus(summary + (short ? ". Not enough space. Omit original attachments or free up disk space." : ""), short);
    } catch (_err) {
      if (current()) aiFolderStatus("Estimate unavailable. You can still create the folder. Vault checks disk space during creation.", true);
    } finally {
      if (current()) {
        estimatingMedia = false;
        renderAiFolderScope();
      }
    }
  }

  async function createAiFolder() {
    if ($("ai-folder-create").disabled || pendingScope()) return;
    const media = $("ai-folder-media");
    const button = $("ai-folder-create");
    const label = button.textContent;
    clearAiFolderResult();
    const revision = folderRevision;
    folderBusy = media.disabled = button.disabled = true;
    button.textContent = "Creating folder…";
    aiFolderStatus("Writing a standalone copy on this PC. Large archives can take several minutes.");
    try {
      const result = await postWithScope("/api/ai-archive/folder", { include_media: media.checked });
      if (revision !== folderRevision) return;
      if (!result.target_dir || result.filtered !== (state.savedScope.mode === "selected")) {
        throw new Error("Could not verify the folder or its privacy selection. Check your settings before sharing.");
      }
      $("ai-folder-path").textContent = result.target_dir;
      $("ai-folder-result").classList.remove("hidden");
      const attachments = media.checked
        ? result.media_files.toLocaleString() + (result.media_files === 1 ? " original" : " originals") +
          " (" + fmtBytes(result.media_bytes) + ")"
        : "No original attachments";
      aiFolderStatus("Folder ready · " + result.chats_total.toLocaleString() +
        (result.chats_total === 1 ? " chat" : " chats") + " · " + result.messages_indexed.toLocaleString() +
        (result.messages_indexed === 1 ? " message" : " messages") + " · " + attachments);
    } catch (err) {
      if (revision === folderRevision) clearAiFolderResult(err.message, true);
    } finally {
      folderBusy = media.disabled = false;
      button.textContent = label;
      renderAiFolderScope();
    }
  }

  function renderAiSkills(skills) {
    state.aiSkills = Array.isArray(skills) ? skills : [];
    const grid = $("ai-skills-grid");
    if (!state.aiSkills.length) {
      grid.innerHTML = '<div class="muted-text">No AI skills available.</div>';
      return;
    }
    grid.innerHTML = state.aiSkills
      .map((s) => {
        return (
          '<div class="skill-tile">' +
          '<div class="skill-tile-head">' +
          '<div class="skill-tile-title">' + esc(s.name) + "</div>" +
          '<span class="badge">' + esc(s.format_label || "") + "</span>" +
          "</div>" +
          "<p>" + esc(s.summary || "") + "</p>" +
          '<div class="skill-tile-actions">' +
          '<a class="btn btn-primary btn-xs" href="' + esc(s.download_url) + '" download="' + esc(s.filename) + '">Download</a>' +
          '<button class="btn btn-secondary btn-xs" data-copy-skill="' + esc(s.id) + '" type="button">Copy Instructions</button>' +
          "</div>" +
          "</div>"
        );
      })
      .join("");

    grid.querySelectorAll("[data-copy-skill]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const match = state.aiSkills.find((item) => item.id === btn.dataset.copySkill);
        if (match) {
          copyTextWithFeedback(match.copy_text, btn);
        }
      });
    });
  }

  // ── Privacy Scope, AI Archive, Media Reader & Cloud Sync ──

  function parsePatternsInput(raw) {
    return String(raw || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }

  let settingsRequest = 0;
  let cleanupWarning = "";

  function showCleanupWarning(cloud, warning = "") {
    if (!warning && typeof cloud?.ai_cleanup_pending !== "boolean") return;
    if (warning) cleanupWarning = warning;
    else if (!cloud.ai_cleanup_pending) cleanupWarning = "";
    else if (!cleanupWarning) {
      cleanupWarning = "The shared AI archive may still include removed chats. Reconnect the shared folder and sync again.";
    }
    document.querySelectorAll("[data-cleanup-warning]").forEach((note) => {
      note.textContent = cleanupWarning;
      note.classList.toggle("hidden", !cleanupWarning);
    });
  }

  function applySavedScope(data) {
    const sf = data.sync_filter;
    if (!sf || !["all", "selected"].includes(sf.mode)) throw new Error("Could not verify the saved selection.");
    state.scopeChats = data.chats || state.scopeChats;
    state.scopeReloadReason = "";
    state.savedScope = sf;
    if (enrichRevision) updateEnrichControls();
    state.scopeDirty = false;
    state.scopeMode = sf.mode;
    state.scopeCheckedIds = new Set(sf.allowed_chat_ids || []);
    state.scopePatterns = sf.name_patterns || [];
    $("scope-patterns-input").value = state.scopePatterns.join(", ");
    renderSyncScope();
  }

  function editScope() {
    clearArchiveUpdate();
    state.scopeDirty = true;
    renderSyncScope();
  }

  function pendingScope() {
    if (!state.scopeDirty) return false;
    setView("exports");
    setSubtab("privacy");
    $(state.scopeReloadReason ? "scope-discard-btn" : "scope-save-btn").focus();
    showToast(state.scopeReloadReason || "Save or discard your privacy changes first.");
    return true;
  }

  function requireScopeReload(reason) {
    state.scopeReloadReason = reason;
    $("sync-scope-card").inert = false;
    editScope();
    pendingScope();
  }

  async function postWithScope(url, payload = {}, current = () => true) {
    if (!state.savedScope) {
      loadSyncAndSettings();
      throw new Error("Waiting for your saved privacy settings. Try again once they load.");
    }
    payload.expected_filter = state.savedScope;
    try {
      return await api(url, { method: "POST", body: JSON.stringify(payload) });
    } catch (err) {
      if (err.status === 409 && err.message.startsWith("Privacy settings changed") && current()) {
        requireScopeReload(err.message);
      }
      throw err;
    }
  }

  function renderSyncScope() {
    renderAiFolderScope();
    const mode = state.scopeMode === "selected" ? "selected" : "all";
    $("scope-mode-all").classList.toggle("active", mode === "all");
    $("scope-mode-selected").classList.toggle("active", mode === "selected");
    $("scope-mode-all").setAttribute("aria-pressed", String(mode === "all"));
    $("scope-mode-selected").setAttribute("aria-pressed", String(mode === "selected"));
    $("scope-select-none").textContent = state.scopePatterns.length ? "Clear chats and keywords" : "Select none";

    // Hide the huge chat checkbox grid completely when "All Chats" is active!
    $("scope-all-note").classList.toggle("hidden", mode === "selected");
    $("scope-rules-body").classList.toggle("hidden", mode !== "selected");

    const badge = $("scope-privacy-badge");
    if (mode === "selected") {
      badge.textContent = "Work Chats Only";
      badge.className = "badge badge-safe";
    } else {
      badge.textContent = "All Chats";
      badge.className = "badge";
    }

    if (state.scopeDirty) {
      badge.textContent = "Unsaved";
      badge.className = "badge";
    }
    const reload = Boolean(state.scopeReloadReason);
    if (reload) badge.textContent = "Reload required";
    const needsReview = state.savedScope?.needs_review;
    $("scope-unsaved").textContent = state.scopeReloadReason || (needsReview
      ? "Could not read the saved privacy mode. Choose a mode and save your selection to resume sharing."
      : "Unsaved changes. Automatic sync still uses your saved settings. Save before importing or syncing.");
    $("scope-unsaved").classList.toggle("hidden", !state.scopeDirty && !needsReview);
    $("scope-discard-btn").classList.toggle("hidden", !state.scopeDirty);
    $("scope-discard-btn").textContent = reload ? "Reload saved selection" : "Discard";
    $("scope-save-btn").disabled = !state.scopeDirty || reload;
    $("scope-mode-all").disabled = $("scope-mode-selected").disabled = reload;
    $("scope-rules-body").inert = reload;

    const lowPats = state.scopePatterns.map((p) => p.toLowerCase());
    const total = state.scopeChats.length;
    let effectiveCount = 0;

    const matchedByPattern = new Set();
    for (const c of state.scopeChats) {
      const hay = (c.title || "").toLowerCase();
      const unnamed = /^\d+$/.test(hay) && hay === c.jid.split("@")[0];
      const patHit = !unnamed && lowPats.some((p) => hay.includes(p));
      if (patHit) matchedByPattern.add(c.id);
      if (mode === "all" || state.scopeCheckedIds.has(c.id) || patHit) {
        effectiveCount += 1;
      }
    }

    $("scope-counter").textContent =
      Number(effectiveCount).toLocaleString() + " of " + Number(total).toLocaleString() + " chats included";

    if (mode !== "selected") {
      return;
    }

    const list = $("scope-chat-list");
    const q = state.scopeSearch.trim().toLowerCase();
    const visible = state.scopeChats.filter((c) => {
      if (!q) return true;
      return (c.title || "").toLowerCase().includes(q) || (c.jid || "").toLowerCase().includes(q);
    });

    if (!visible.length) {
      list.innerHTML = '<div class="muted-text">No archived chats match this filter.</div>';
      return;
    }

    list.innerHTML = visible
      .map((c) => {
        const checked = state.scopeCheckedIds.has(c.id);
        const patHit = matchedByPattern.has(c.id);
        const effective = checked || patHit;
        return (
          '<label class="check-item' + (effective ? " is-selected" : "") + '">' +
          '<div class="check-item-left">' +
          '<input type="checkbox" data-scope-chat-id="' + c.id + '"' + (checked ? " checked" : "") + ">" +
          '<div class="check-item-text">' +
          '<span class="check-item-title">' + esc(c.title) + "</span>" +
          '<span class="check-item-sub">' +
          (c.is_group ? "Group" : "Direct") +
          " · " +
          Number(c.message_count || 0).toLocaleString() +
          " msgs</span></div></div>" +
          '<div class="check-item-tags">' +
          (patHit ? '<span class="badge badge-safe">Keyword</span>' : "") +
          (!effective ? '<span class="badge">Local only</span>' : "") +
          "</div></label>"
        );
      })
      .join("");

    list.querySelectorAll("input[data-scope-chat-id]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const cid = Number(cb.dataset.scopeChatId);
        if (cb.checked) state.scopeCheckedIds.add(cid);
        else state.scopeCheckedIds.delete(cid);
        editScope();
      });
    });
  }

  async function updateSyncScope(save) {
    if (!state.scopeDirty || (save && (!state.savedScope || state.scopeReloadReason))) return;
    const card = $("sync-scope-card");
    card.inert = true;
    // Invalidate earlier reads even if a save finishes before those reads return.
    ++settingsRequest;
    ++overviewRequest;
    try {
      const res = save ? await postWithScope("/api/sync/filter", {
        mode: state.scopeMode,
        allowed_chat_ids: Array.from(state.scopeCheckedIds),
        name_patterns: state.scopePatterns,
      }) : await api("/api/sync/filter");
      applySavedScope(res);
      showCleanupWarning(res.cloud_sync, res.sync_ai_warning);
      const sf = res.sync_filter;
      if (!save) showToast("Reloaded the saved privacy selection.");
      else if (res.sync_ai_warning) showToast(res.sync_ai_warning);
      else showToast(
        sf.mode === "selected"
          ? "Saved Work-Chats-Only scope (" + sf.synced_chats_count + " of " + sf.total_chats + " chats)."
          : "Saved privacy scope: All Chats."
      );
      loadSyncAndSettings();
      loadOverview();
    } catch (err) {
      // A lost response may follow a committed change. Never restore an old cached
      // selection or resume outgoing operations until the server confirms its state.
      if (err.status === 400 && save) showToast(err.message);
      else if (!state.scopeReloadReason) {
        requireScopeReload("Could not confirm the saved privacy settings. Reload the saved selection before continuing.");
      } else showToast(err.message);
    } finally {
      card.inert = false;
    }
  }

  let enrichRevision = null;
  let enrichRequest = 0;
  let enrichBusy = false;
  let enrichRunning = false;
  let enrichWorkOnly = false;
  let localTranscriptionAvailable = false;

  function selectedMediaKinds() {
    const kinds = [];
    if ($("enrich-voice-enabled").checked) kinds.push("voice");
    if ($("enrich-docs-enabled").checked) kinds.push("document");
    if (!$("enrich-local-only").checked && $("enrich-images-enabled").checked) kinds.push("image");
    return kinds;
  }

  function updateEnrichControls() {
    const blocked = enrichBusy || !enrichRevision;
    const local = $("enrich-local-only").checked;
    $("enrich-local-only").disabled = blocked;
    $("enrich-docs-enabled").disabled = blocked;
    $("enrich-voice-enabled").disabled = blocked;
    $("enrich-images-enabled").disabled = blocked || local;
    $("enrich-image-option").classList.toggle("hidden", local);
    $("enrich-provider").classList.toggle("hidden", local);
    $("enrich-provider-fields").disabled = blocked || local;
    $("enrich-save-btn").disabled = blocked;
    $("enrich-clear-key-btn").disabled = blocked;
    const kinds = selectedMediaKinds();
    const usesProvider = !local && (kinds.includes("voice") || kinds.includes("image"));
    $("enrich-start-btn").disabled = blocked || enrichRunning || !kinds.length;
    $("enrich-start-btn").textContent = usesProvider ? "Review and run…" : "Run selected tools";
    $("enrich-reload-btn").disabled = enrichBusy;
    const workOnly = state.savedScope ? state.savedScope.mode === "selected" : enrichWorkOnly;
    const note = [workOnly ? "Selected work chats only." : "All chats included."];
    if (enrichRunning) {
      note.push("Cancel to stop pending work. Requests already sent cannot be recalled.");
    } else if (usesProvider) {
      note.push("Voice notes and photos you select may be sent to your provider. Charges may apply. Documents stay on this PC.");
    } else if (local && kinds.includes("voice")) {
      note.push(localTranscriptionAvailable
        ? "Offline transcription requires the base model already on this PC."
        : "Vault will skip voice notes on this PC until faster-whisper and its base model are installed.");
    }
    $("enrich-scope-note").textContent = note.join(" ");
  }

  function requireEnrichReload() {
    enrichRevision = null;
    $("enrich-api-key").value = "";
    $("enrich-settings-warning").textContent = "Media settings changed. Reload saved settings and review them before continuing.";
    $("enrich-settings-warning").classList.remove("hidden");
    updateEnrichControls();
  }

  function renderEnrichState(st, populateInputs) {
    const counts = st.counts || {};
    localTranscriptionAvailable = Boolean(st.local_whisper_available);
    const done = (kind) => kind?.total
      ? kind.enriched.toLocaleString() + " of " + kind.total.toLocaleString() + " done"
      : "No files";
    $("enrich-voice-count").textContent = done(counts.voice);
    $("enrich-image-count").textContent = done(counts.image);
    $("enrich-doc-count").textContent = done(counts.document);

    const badge = $("enrich-status-badge");
    const statusStr = String(st.status || "idle").toLowerCase();
    const statusMap = {
      idle: "Ready",
      running: "Running…",
      completed: "Finished",
      cancelled: "Cancelled",
      error: "Error",
    };
    badge.textContent = statusMap[statusStr] || statusStr;
    badge.className = "badge " + (statusStr === "error" ? "badge-warn" : "badge-safe");
    badge.classList.toggle("hidden", statusStr === "idle");

    enrichWorkOnly = Boolean(st.work_only_enforced);
    const cfg = st.config || {};
    if (populateInputs && cfg.revision) {
      enrichRevision = cfg.revision;
      $("enrich-settings-warning").classList.add("hidden");
      $("enrich-local-only").checked = cfg.local_only !== false;
      $("enrich-key-status").textContent = cfg.api_key_set ? "(saved " + cfg.api_key_masked + ")" : "(not set)";
      $("enrich-clear-key-btn").classList.toggle("hidden", !cfg.api_key_set);
      $("enrich-docs-enabled").checked = cfg.docs_enabled !== false;
      $("enrich-voice-enabled").checked = cfg.voice_enabled !== false;
      $("enrich-images-enabled").checked = cfg.images_enabled !== false;
      $("enrich-api-base").value = cfg.api_base || "https://api.openai.com/v1";
      $("enrich-voice-model").value = cfg.voice_model || "whisper-1";
      $("enrich-vision-model").value = cfg.vision_model || "gpt-4.1-mini";
      $("enrich-api-key").value = "";
    } else if (cfg.revision !== enrichRevision) {
      requireEnrichReload();
    }

    $("enrich-progress-panel").classList.toggle("hidden", statusStr === "idle");
    $("enrich-progress-msg").textContent = statusStr === "idle" ? "" : st.message || "";
    const pct = Number(st.percent || 0);
    $("enrich-progress-pct").textContent = Math.round(pct) + "%";
    $("enrich-progress-bar").style.width = Math.max(0, Math.min(100, pct)) + "%";
    $("enrich-progress-panel").classList.toggle("is-error", statusStr === "error");

    const running = statusStr === "running";
    enrichRunning = running;
    updateEnrichControls();
    $("enrich-cancel-btn").classList.toggle("hidden", !running);
    if (running && !state.enrichPollTimer) {
      state.enrichPollTimer = setInterval(pollEnrichStatus, 1200);
    } else if (!running && state.enrichPollTimer) {
      clearInterval(state.enrichPollTimer);
      state.enrichPollTimer = null;
      markHistoryStale();
      if (statusStr === "completed") loadOverview();
    }
  }

  async function pollEnrichStatus() {
    if (enrichBusy) return;
    const request = ++enrichRequest;
    try {
      const st = await api("/api/enrich/status");
      if (request === enrichRequest) renderEnrichState(st, false);
    } catch (_e) {
      // Retry on the next poll.
    }
  }

  function collectEnrichConfigPayload() {
    const payload = {
      expected_revision: enrichRevision,
      local_only: $("enrich-local-only").checked,
      docs_enabled: $("enrich-docs-enabled").checked,
      voice_enabled: $("enrich-voice-enabled").checked,
    };
    if (payload.local_only) return payload;
    payload.images_enabled = $("enrich-images-enabled").checked;
    payload.api_base = $("enrich-api-base").value.trim();
    payload.voice_model = $("enrich-voice-model").value.trim();
    payload.vision_model = $("enrich-vision-model").value.trim();
    const typedKey = $("enrich-api-key").value.trim();
    if (typedKey) payload.api_key = typedKey;
    return payload;
  }

  async function applyEnrichAction(action) {
    if (enrichBusy || (action !== "reload" && !enrichRevision)) return;
    if (action === "start" && (enrichRunning || pendingScope())) return;
    const kinds = selectedMediaKinds();
    if (action === "start") {
      if (!kinds.length) return;
      const uploads = [];
      if (kinds.includes("voice")) uploads.push("voice notes");
      if (kinds.includes("image")) uploads.push("photos");
      if (!$("enrich-local-only").checked && uploads.length) {
        const address = $("enrich-api-base").value.trim() || $("enrich-api-base").placeholder;
        let host;
        try { host = new URL(address).host; }
        catch { return showToast("Review the provider address first."); }
        const scope = state.savedScope?.mode === "selected" ? "selected work chats" : "all chats";
        if (!window.confirm("Allow Vault to send pending " + uploads.join(" and ") +
          " from " + scope + " to " + host + " for processing? Charges may apply.")) return;
      }
    }
    ++enrichRequest;
    enrichBusy = true;
    updateEnrichControls();
    try {
      let st;
      if (action === "reload") {
        st = await api("/api/enrich/status");
      } else if (action === "start") {
        // Validate both the privacy selection and the form before changing either.
        st = await postWithScope("/api/enrich/start", { kinds, config: collectEnrichConfigPayload() });
      } else {
        const payload = action === "clear"
          ? { clear_api_key: true, expected_revision: enrichRevision }
          : collectEnrichConfigPayload();
        const res = await api("/api/enrich/config", { method: "POST", body: JSON.stringify(payload) });
        st = res.status;
      }
      renderEnrichState(st, true);
      showToast({
        reload: "Reloaded saved media settings.", start: "Started the selected tools.",
        clear: "Cleared saved API key.", save: "Saved media settings.",
      }[action]);
    } catch (err) {
      if (err.status === 409 && err.message.startsWith("Media settings changed")) requireEnrichReload();
      showToast(err.message);
    } finally {
      enrichBusy = false;
      updateEnrichControls();
    }
  }

  async function cancelEnrichMedia() {
    ++enrichRequest;
    try {
      const st = await api("/api/enrich/cancel", { method: "POST", body: "{}" });
      renderEnrichState(st, false);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function loadSyncAndSettings() {
    const mediaRequest = enrichRequest;
    const request = ++settingsRequest;
    try {
      const [data, filterData, enrichData, skillsData] = await Promise.all([
        api("/api/sync/status"),
        api("/api/sync/filter"),
        api("/api/enrich/status"),
        api("/api/ai-skills"),
      ]);
      if (request !== settingsRequest) return;
      if (mediaRequest === enrichRequest && !enrichBusy) {
        const initial = !enrichRevision && $("enrich-settings-warning").classList.contains("hidden");
        renderEnrichState(enrichData, initial);
      }
      renderAiSkills(skillsData.skills || []);

      const cs = data.cloud_sync || {};
      const ai = data.ai_archive || {};
      showCleanupWarning(cs);
      if (!state.scopeDirty) {
        applySavedScope(filterData);
        $("sync-scope-card").inert = false;
      }

      $("sync-folder-input").value = cs.sync_folder || "";
      $("sync-machine-input").value = cs.machine_id || "";
      $("sync-status-badge").textContent = cs.configured ? (cs.reachable ? "Connected" : "Unreachable") : "Not Configured";
      $("sync-status-badge").className = "badge " + (cs.configured && cs.reachable ? "badge-safe" : "");
      if (cs.sync_folder) {
        $("sync-folder-display").textContent = cs.sync_folder;
        $("sync-folder-path-box").classList.remove("hidden");
      } else {
        $("sync-folder-display").textContent = "—";
        $("sync-folder-path-box").classList.add("hidden");
      }
      $("sync-unpushed").textContent = Number(cs.unpushed_messages || 0).toLocaleString();
      $("sync-bundles-meta").textContent =
        (cs.applied_bundles || 0) + " applied · " + (cs.remote_bundles || 0) + " remote (" + (cs.pending_remote_bundles || 0) + " new)";
      $("sync-last-ts").textContent = cs.last_sync_ts ? fmtDateTime(cs.last_sync_ts) : "Never";

      renderCompact(data.compact || {});
      const blocked = Boolean(ai.refresh_interrupted || cs.ai_cleanup_pending || (cs.configured && !cs.reachable));
      $("ai-copy-review").disabled = blocked || !ai.index_exists || !ai.messages_indexed;
      $("ai-access-note").textContent = blocked
        ? "Resolve the archive or sync issue before sharing this folder."
        : !ai.index_exists || !ai.messages_indexed
        ? "Import chats and choose Refresh Changes to prepare the archive."
        : ai.mirrored_to_sync_folder
        ? "Connect your assistant to the synced ai-archive subfolder only. It follows saved Privacy settings. A pasted path alone won’t grant access."
        : "This PC’s folder contains all chats. For a cloud assistant, review Privacy and set up a synced folder first.";
      $("ai-enabled-toggle").checked = ai.enabled !== false;
      $("ai-status-badge").textContent = ai.refresh_interrupted ? "Incomplete" : ai.enabled !== false ? "Enabled" : "Paused";
      $("ai-status-badge").className = ai.refresh_interrupted ? "badge badge-warn" : "badge badge-safe";
      $("ai-incomplete").classList.toggle("hidden", !ai.refresh_interrupted);
      $("ai-live-label").textContent = ai.mirrored_to_sync_folder
        ? "Shared ai-archive · Saved Privacy selection"
        : "Local ai-archive · All chats";
      $("ai-target-dir").textContent = ai.target_dir || "—";
      $("ai-counts").textContent =
        Number(ai.messages_indexed || 0).toLocaleString() +
        " messages · " +
        Number(ai.chats_indexed || 0).toLocaleString() +
        " chats" + (ai.media_indexed == null ? "" : " · " + Number(ai.media_indexed).toLocaleString() + " attachment links");
      $("ai-last-ts").textContent = ai.last_updated_ts ? fmtDateTime(ai.last_updated_ts) : "Not yet generated";
      if (ai.refresh_interrupted) {
        $("ai-counts").textContent = "Update incomplete";
        $("ai-last-ts").textContent = "—";
      }
    } catch (err) {
      if (request === settingsRequest) showToast(err.message);
    }
  }

  let compactFolder = "";
  function renderCompact(compact) {
    const folder = compact.folder || "";
    const last = compact.last || {};
    const path = $("compact-path");
    if (folder || compactFolder) path.value = folder;
    compactFolder = folder;
    path.readOnly = Boolean(folder);
    $("compact-scope").textContent = "Saved Privacy selection · " +
      Number(state.savedScope?.effective_chat_ids?.length || 0).toLocaleString() + " chats. Originals stay in your vault.";
    $("compact-save").textContent = folder ? "Update Now" : "Save & Update";
    $("compact-open").classList.toggle("hidden", !folder);
    $("compact-disconnect").classList.toggle("hidden", !folder);
    $("compact-badge").textContent = compact.pending ? "Update pending" : folder ? "Automatic" : "Off";
    $("compact-badge").className = "badge" + (compact.pending ? " badge-warn" : folder ? " badge-safe" : "");
    $("compact-result").className = compact.pending ? "result-note error" : "muted-text";
    $("compact-result").textContent = compact.pending
      ? "Older chats may still be visible. Reconnect the folder and choose Update Now."
      : last.updated_at ? Number(last.messages).toLocaleString() + " messages in " + last.csv_files +
        " CSVs · " + (last.media_references ? Number(last.media_references).toLocaleString() + " attachment entries · " : "") +
        last.written + " files written · " + fmtDateTime(last.updated_at) : "";
    $("compact-hint").textContent = folder
      ? "Your desktop sync app handles uploads. Disconnect stops future updates and leaves existing files in place."
      : "Paste a full path to a new or empty folder in Google Drive, OneDrive, Dropbox or another synced location. Anyone with folder access can read these messages.";
  }

  async function updateCompact(disconnect = false, previous = compactFolder) {
    if (pendingScope() || $("compact-save").disabled) return;
    const action = disconnect ? "disconnect" : previous ? "refresh" : "save";
    const body = {action, previous_folder: previous};
    if (action === "save") body.folder = $("compact-path").value.trim().replace(/^"|"$/g, "");
    $("compact-save").disabled = $("compact-disconnect").disabled = $("ov-sync-now").disabled = true;
    $("compact-result").textContent = disconnect ? "Disconnecting…" : "Checking the text archive…";
    try {
      const res = await postWithScope("/api/sync/compact", body);
      renderCompact(res.compact);
      showToast(disconnect ? "Automatic updates stopped. Files were kept." : "Compact text archive updated.");
      await loadOverview();
    } catch (err) {
      $("compact-result").textContent = err.message;
      $("compact-result").className = "result-note error";
      showToast(err.message);
    } finally {
      $("compact-save").disabled = $("compact-disconnect").disabled = $("ov-sync-now").disabled = false;
    }
  }

  async function saveSyncConfig(event) {
    const toggle = $("ai-enabled-toggle");
    const onlyToggle = event.currentTarget === toggle;
    if (pendingScope()) {
      if (onlyToggle) toggle.checked = !toggle.checked;
      return;
    }
    const body = onlyToggle ? { ai_archive_enabled: toggle.checked } : {
      sync_folder: $("sync-folder-input").value.trim(), machine_id: $("sync-machine-input").value.trim()
    };
    toggle.disabled = $("sync-save-btn").disabled = true;
    try {
      await postWithScope("/api/sync/config", body);
      clearArchiveUpdate();
      showToast(onlyToggle ? "Saved automatic refresh setting." :
        body.sync_folder ? "Folder saved. Choose Sync Now for the first sync." : "Cloud sync disconnected.");
      await loadSyncAndSettings();
      await loadOverview();
    } catch (err) {
      if (onlyToggle) toggle.checked = !toggle.checked;
      showToast(err.message);
    } finally {
      toggle.disabled = $("sync-save-btn").disabled = false;
    }
  }

  async function triggerSyncNow() {
    if (pendingScope()) return;
    try {
      const res = await postWithScope("/api/sync/now");
      const r = res.report || {};
      if (!archiveUpdating) clearArchiveUpdate();
      markHistoryStale();
      const warning = $("sync-warning");
      showCleanupWarning(res.cloud_sync);
      warning.classList.toggle("hidden", !r.bundles_pending && !r.messages_deferred);
      warning.textContent = (r.bundles_pending || 0) + " bundles pending · " +
        (r.messages_deferred || 0) + " messages waiting for valid media. Check file availability and sync again.";
      showToast(
        (r.bundles_pending || r.messages_deferred || r.ai_cleanup_pending ? "Partial sync. Pulled " : "Synced. Pulled ") + (r.messages_pulled || 0) + ", pushed " + (r.messages_pushed || 0) + " msg(s)."
      );
      await loadSyncAndSettings();
      await loadOverview();
    } catch (err) {
      showToast(err.message);
    }
  }

  function archiveUpdateSummary(report, full) {
    if (!report) return "";
    const { months_total: months, messages_indexed: messages, files_written: written,
      months_reused: reusedMonths, messages_reused: reusedMessages, files_pruned: pruned } = report;
    if (![months, messages, written].every(Number.isSafeInteger)) return "";
    const count = (n, unit) => n.toLocaleString() + " " + unit + (n === 1 ? "" : "s");
    const reuse = !full && months && [reusedMonths, reusedMessages].every(Number.isSafeInteger);
    const parts = reuse ? [
      reusedMonths.toLocaleString() + " of " + count(months, "month") + " reused",
      reusedMessages.toLocaleString() + " of " + count(messages, "message") + " reused",
    ] : [
      count(months, "month") + (full ? " rebuilt" : " indexed"),
      count(messages, "message") + " indexed",
    ];
    parts.push(count(written, "file") + " written");
    if (pruned) parts.push(count(pruned, "file") + " removed");
    return parts.join(" · ");
  }

  // Both views control the same operation. A later privacy edit or destination
  // change invalidates the previous result, including one still in flight.
  let archiveUpdating = false;
  let archiveRevision = 0;

  function clearArchiveUpdate() {
    ++archiveRevision;
    document.querySelectorAll("[data-archive-result]").forEach((out) => {
      out.className = "";
      out.replaceChildren();
    });
  }

  function showArchiveUpdate(message, style, details = []) {
    document.querySelectorAll("[data-archive-result]").forEach((out) => {
      const heading = document.createElement("strong");
      heading.textContent = message;
      const rows = details.map(([name, summary]) => {
        const row = document.createElement("div");
        const label = document.createElement("strong");
        const text = document.createElement("span");
        label.textContent = name + " ";
        text.textContent = summary;
        row.append(label, text);
        return row;
      });
      out.className = style;
      out.replaceChildren(heading, ...rows);
    });
  }

  async function updateAiArchive(full) {
    if (archiveUpdating || pendingScope()) return;
    archiveUpdating = true;
    const request = ++archiveRevision;
    const current = () => request === archiveRevision;
    const buttons = document.querySelectorAll("[data-archive-update]");
    const focused = document.activeElement;
    buttons.forEach((button) => { button.disabled = true; });
    showArchiveUpdate(full ? "Rebuilding the full AI archive…" : "Checking for changed months…", "muted-text");
    try {
      const res = await postWithScope("/api/ai-archive/rebuild", { full_rebuild: full }, current);
      if (!current()) return;
      const details = [["Local", archiveUpdateSummary(res.local_report, full)]];
      if (res.sync_folder_report) details.push(["Shared", archiveUpdateSummary(res.sync_folder_report, full)]);
      if (details.some(([, summary]) => !summary)) {
        throw new Error("Could not verify the archive report. Check the archive before using it.");
      }
      showArchiveUpdate(full ? "Full rebuild complete" : "Refresh complete", "result-note", details);
    } catch (err) {
      if (current()) showArchiveUpdate("Archive update incomplete. " + err.message, "result-note error");
    } finally {
      archiveUpdating = false;
      buttons.forEach((button) => { button.disabled = false; });
      if (current()) {
        if (document.activeElement === document.body && focused?.matches("[data-archive-update]")) {
          focused.focus({ preventScroll: true });
        }
        // A failed shared update can still leave a successful local build.
        loadSyncAndSettings();
        loadOverview();
      }
    }
  }

  async function verifyBackup(event) {
    event.preventDefault();
    const output = $("verify-result");
    const path = $("verify-path");
    output.className = "result-note";
    output.textContent = "Checking the ZIP and its attachments. Large backups can take several minutes.";
    $("verify-btn").disabled = true;
    path.readOnly = true;
    try {
      const result = await api("/api/backup/verify", {
        method: "POST", body: JSON.stringify({ path: path.value }),
      });
      output.textContent = (result.scope === "full_archive" ? "Full backup" : "Single-chat export") +
        " verified · " + result.chats_count.toLocaleString() + " chats · " +
        result.messages_count.toLocaleString() + " messages · " +
        result.media_files_count.toLocaleString() + " attachments";
    } catch (err) {
      output.className = "result-note error";
      output.textContent = "Verification failed. " + err.message;
    } finally {
      path.readOnly = false;
      $("verify-btn").disabled = false;
    }
  }

  async function runIntegrityCheck() {
    const out = $("integrity-result");
    const repair = $("repair-search");
    $("integrity-btn").disabled = true;
    repair.classList.add("hidden");
    out.className = "result-note";
    out.textContent = "Checking SQLite, search indexes and attachment checksums…";
    try {
      const res = await api("/api/integrity", { method: "POST", body: "{}" });
      out.className = res.ok ? "result-note" : "result-note error";
      out.textContent = "SQLite: " + res.sqlite_status +
        " · Broken references: " + res.foreign_key_errors +
        " · Search: " + (res.search_ok ? "OK" : "check failed") +
        " · Media verified: " + res.media_verified + "/" + res.media_checked;
      if (res.media_corrupt_or_missing.length) {
        out.textContent += ". Missing or damaged attachments. Reimport the original backup and check again.";
      }
      if (!res.search_ok && res.sqlite_status === "ok" && !res.foreign_key_errors) {
        repair.classList.remove("hidden");
      }
    } catch (err) {
      out.className = "result-note error";
      out.textContent = err.message;
    } finally {
      $("integrity-btn").disabled = false;
    }
  }

  async function repairSearch() {
    const btn = $("repair-search");
    btn.disabled = true;
    $("integrity-btn").disabled = true;
    $("integrity-result").textContent = "Rebuilding search from the archived messages and media text…";
    try {
      await api("/api/search/rebuild", { method: "POST", body: "{}" });
      markHistoryStale();
      await runIntegrityCheck();
    } catch (err) {
      $("integrity-result").textContent = err.message;
    } finally {
      btn.disabled = false;
      $("integrity-btn").disabled = false;
    }
  }

  // ── Event Binding ──

  function bindUpdates() {
    const dialog = $("update-dialog"), open = $("update-open"), action = $("update-action");
    const refresh = $("update-refresh");
    let info = {}, timer, busy = false, pendingCheck = false;
    function render() {
      const phase = info.phase, version = info.latest ? "v" + info.latest : "";
      const newer = ["available", "ready", "downloading"].includes(phase);
      open.classList.toggle("available", newer);
      open.textContent = newer ? "Update to " + version : "Check for updates";
      $("update-current").textContent = info.current ? "Installed version " + info.current : "";
      $("update-auto").checked = Boolean(info.automatic);
      $("update-auto").disabled = phase === "installing";
      $("update-status").textContent = ({
        idle: "Check for a newer Windows version.",
        checking: "Checking GitHub for a stable release…",
        current: "You’re up to date.",
        available: version + " available · " + fmtBytes(info.size),
        downloading: "Downloading " + fmtBytes(info.received) + " of " + fmtBytes(info.size),
        ready: version + " downloaded and verified." + (info.error ? " Couldn’t confirm the latest version. " + info.error : ""),
        installing: "Setup is starting. You can close this window.",
        error: info.error,
      })[phase] || "";
      const progress = $("update-progress");
      progress.classList.toggle("hidden", phase !== "downloading");
      progress.max = info.size || 1;
      progress.value = info.received || 0;
      $("update-hint").textContent = newer && !info.desktop
        ? "Use View releases for the portable ZIP or Windows installer. Quit Vault before replacing files."
        : phase === "ready" ? "Save your work first. Vault will quit and open Windows Setup. Keep the same folder to preserve your data."
        : phase === "available" ? "You’ll confirm before Setup starts." : "";
      action.textContent = phase === "ready" ? "Quit Vault and install" : phase === "available" && info.desktop
        ? "Download update" : "Check again";
      action.disabled = ["checking", "downloading", "installing"].includes(phase);
      refresh.classList.toggle("hidden", !(phase === "ready" || (phase === "available" && info.desktop)));
      refresh.disabled = false;
      if (phase === "installing") setTimeout(() => window.close(), 1200);
      clearTimeout(timer);
      if (phase === "checking" || phase === "downloading") timer = setTimeout(() => request(), 600);
    }
    async function request(kind, enabled) {
      if (busy) {
        if (kind === "check") pendingCheck = true;
        return;
      }
      busy = true;
      refresh.disabled = action.disabled = $("update-auto").disabled = true;
      try {
        const install = kind === "install";
        info = await api(install ? "/api/updates/install" : "/api/updates", kind ? {
          method: "POST", body: JSON.stringify({action: kind, version: info.latest, confirm: install, enabled})
        } : {});
        render();
      } catch (err) {
        render();
        $("update-status").textContent = err.message;
      } finally {
        busy = false;
        if (pendingCheck) {
          pendingCheck = false;
          request("check");
        }
      }
    }
    open.addEventListener("click", () => {
      dialog.showModal();
      request("check");
    });
    refresh.addEventListener("click", () => request("check"));
    $("update-auto").addEventListener("change", e => request("preference", e.target.checked));
    action.addEventListener("click", () => {
      if (info.phase === "ready" && state.scopeDirty) {
        $("update-status").textContent = "Save or discard your Privacy changes first.";
        return;
      }
      request(info.phase === "ready" ? "install" : info.phase === "available" && info.desktop ? "download" : "check");
    });
    request("daily");
    setInterval(() => { if (info.automatic && !dialog.open) request("daily"); }, 3600000);
  }

  function bindEvents() {
    bindUpdates();
    bindCalendar();
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.addEventListener("click", () => setView(b.dataset.view));
    });
    document.querySelectorAll("[data-jump]").forEach((b) => {
      b.addEventListener("click", () => setView(b.dataset.jump));
    });
    document.querySelectorAll(".subtab-btn").forEach((b) => {
      b.addEventListener("click", () => setSubtab(b.dataset.subtab));
    });

    // Global 1-click Open Folder & Copy Path buttons
    async function copyBackupLog(event) {
      const text = event.currentTarget.id === "usb-copy-full" ? $("usb-live-log").textContent : usbDiagnosticLog;
      const manual = $("usb-copy-manual");
      manual.classList.add("hidden");
      if (text && !await copyTextWithFeedback(text, event.currentTarget)) {
        manual.value = text;
        manual.classList.remove("hidden");
        manual.select();
      }
    }
    $("usb-copy-log").addEventListener("click", copyBackupLog);
    $("usb-copy-full").addEventListener("click", copyBackupLog);
    document.querySelectorAll("[data-open-folder]").forEach((b) => {
      b.addEventListener("click", () => openVaultFolder(b.dataset.openFolder));
    });
    document.querySelectorAll("[data-copy-from]").forEach((b) => {
      b.addEventListener("click", () => {
        const src = $(b.dataset.copyFrom);
        copyTextWithFeedback(src ? src.textContent : "", b);
      });
    });

    $("theme-toggle").addEventListener("click", async () => {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      const next = cur === "dark" ? "light" : "dark";
      applyTheme(next);
      try {
        await api("/api/settings", { method: "POST", body: JSON.stringify({ theme: next }) });
      } catch (_e) {
        // local toggle still applied
      }
    });

    $("ov-sync-now").addEventListener("click", () => {
      const folder = $("ov-sync-now").dataset.compact;
      if (folder) updateCompact(false, folder);
      else triggerSyncNow();
    });
    document.querySelectorAll("[data-archive-update]").forEach((button) => {
      button.addEventListener("click", () => updateAiArchive(button.dataset.archiveUpdate === "full"));
    });

    // Chat filters
    bindChatList();
    $("chat-filter-input").addEventListener("input", (e) => {
      state.chatFilter = e.target.value;
      ++chatListRequest;
      clearTimeout(chatFilterTimer);
      chatFilterTimer = setTimeout(loadChats, 100);
    });
    document.querySelectorAll("#view-chats .chat-list-pane .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#view-chats .chat-list-pane .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.chatKind = btn.dataset.kind;
        loadChats();
      });
    });

    // Messages | Media toggle
    document.querySelectorAll("#timeline-mode-tabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#timeline-mode-tabs .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.mediaOnly = btn.dataset.media === "1";
        if (state.activeChatId) selectChat(state.activeChatId);
        runFtsSearch();
      });
    });

    const history = $("message-timeline");
    const scrub = $("history-scrub");
    const preview = $("history-preview");
    scrub.addEventListener("input", () => {
      if (!scrubMarks) return;
      if (historyWindow) historyWindow.dragging = true;
      const date = fmtDateShort(scrubMarks[scrub.value][1]);
      scrub.setAttribute("aria-valuetext", date);
      preview.textContent = date;
      preview.style.top = 24 + (scrub.clientHeight - 40) * scrub.value / scrub.max + "px";
      preview.classList.remove("hidden");
    });
    scrub.addEventListener("change", () => {
      if (!scrubMarks) return;
      const position = scrub.value === "0" ? "first" : scrub.value === scrub.max ? "latest" : "jump";
      selectChat(state.activeChatId, position, position === "jump" ? scrubMarks[scrub.value][0] : null, true);
    });
    function endScrub() {
      if (historyWindow) historyWindow.dragging = false;
      preview.classList.add("hidden");
      scheduleHistory();
    }
    scrub.addEventListener("pointercancel", endScrub);
    scrub.addEventListener("pointerup", endScrub);
    scrub.addEventListener("blur", endScrub);
    history.addEventListener("scroll", scheduleHistory, {passive: true});
    new ResizeObserver(scheduleHistory).observe(history);
    history.addEventListener("click", (event) => {
      const img = event.target.closest(".media-img");
      if (!img) return;
      $("lightbox-img").src = img.dataset.full;
      $("lightbox-cap").textContent = img.dataset.cap || "";
      $("lightbox").classList.remove("hidden");
    });
    $("history-retry").addEventListener("click", () => {
      if (!historyWindow?.retry) return;
      historyWindow.retry = null;
      $("history-retry").classList.add("hidden");
      scheduleHistory();
    });
    $("history-bottom").addEventListener("click", () => selectChat(state.activeChatId));
    $("history-first").addEventListener("click", () => selectChat(state.activeChatId, "first"));
    $("history-latest").addEventListener("click", () => selectChat(state.activeChatId));
    $("history-date").addEventListener("change", (e) => {
      if (e.target.value) selectChat(state.activeChatId, "date");
    });

    // Sleek Export dropdown
    $("chat-export-trigger").addEventListener("click", (e) => {
      e.stopPropagation();
      const menu = $("chat-export-menu");
      const open = menu.classList.toggle("hidden") === false;
      $("chat-export-trigger").setAttribute("aria-expanded", open ? "true" : "false");
    });
    document.addEventListener("click", (e) => {
      const dd = $("chat-export-dropdown");
      if (dd && !dd.contains(e.target)) closeExportDropdown();
    });

    // FTS5 search
    const searchInput = $("fts-search-input");
    const more = $("fts-more-btn");
    searchInput.addEventListener("input", () => runFtsSearch(false, true));
    searchInput.addEventListener("blur", () => { pendingSearchKey = null; });
    $("fts-scope-chat").addEventListener("change", () => runFtsSearch());
    more.addEventListener("click", () => {
      if (!more.hasAttribute("aria-disabled")) runFtsSearch(true);
    });
    $("fts-show-btn").addEventListener("click", () => showSearchResults());
    document.addEventListener("keydown", (event) => {
      if (state.view !== "chats" || event.isComposing || event.defaultPrevented ||
          document.querySelector("dialog[open]") || !$("lightbox").classList.contains("hidden")) return;
      const { key, target } = event;
      if ((event.ctrlKey || event.metaKey) && key.toLowerCase() === "f") {
        event.preventDefault();
        searchInput.focus();
        searchInput.select();
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      if (target === searchInput && ["ArrowDown", "ArrowUp", "Enter"].includes(key) && searchInput.value.trim()) {
        event.preventDefault();
        showSearchResults(key);
      } else if ($("search-results-panel").contains(target)) {
        const list = $("search-results-list");
        let next;
        if (key === "Escape") next = searchInput;
        else if (key === "Home") next = list.firstElementChild;
        else if (key === "End") next = list.lastElementChild;
        else if (key === "ArrowUp") {
          next = target === more ? list.lastElementChild : target.previousElementSibling || searchInput;
        }
        else if (key === "ArrowDown") next = target.nextElementSibling || more;
        else return;
        event.preventDefault();
        if (next && !next.classList.contains("hidden")) next.focus();
      } else if (key === "Escape" && !$("fts-show-btn").classList.contains("hidden") &&
                 (target === $("fts-show-btn") || $("message-timeline").contains(target))) {
        event.preventDefault();
        showSearchResults();
      }
    });
    $("fts-clear-btn").addEventListener("click", () => {
      searchInput.value = "";
      runFtsSearch();
      searchInput.focus();
    });

    // Per-chat exports
    document.querySelectorAll("[data-chat-export]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeExportDropdown();
        if (!state.activeChatId) {
          showToast("Select a chat first.");
          return;
        }
        window.location.href = "/api/export/" + btn.dataset.chatExport + "?chat_id=" + state.activeChatId;
      });
    });

    // Full exports
    document.querySelectorAll("[data-full-export]").forEach((btn) => {
      btn.addEventListener("click", () => {
        window.location.href = "/api/export/" + btn.dataset.fullExport;
      });
    });

    // USB & Local import
    $("pick-usb-start").addEventListener("click", () => startUsbBackup(true));
    $("pick-preview-previous").addEventListener("click", () => {
      const previous = previousPickerBackup();
      if (!previous || $("pick-preview-previous").disabled) return;
      ++usbStatusRequest;
      followTransfer = true;
      loadStagedBackups(previous.path, previous);
    });
    $("pick-retry").addEventListener("click", () => {
      const previous = previousPickerBackup();
      if (previous?.udid) startUsbBackup(true, previous.udid);
    });
    $("pick-local-find").addEventListener("click", () => $("find-apple-backups").click());
    for (const key of Object.keys(passwordFields)) {
      $("show-" + key + "-password").addEventListener("click", () => showBackupPassword(key, true));
    }
    window.addEventListener("pagehide", forgetUsbPassword);
    $("usb-save-password").addEventListener("click", () => configureUsb("save"));
    $("usb-forget-password").addEventListener("click", () => configureUsb("forget"));
    $("usb-on-connect").addEventListener("change", () => configureUsb("update"));
    $("usb-auto-media").addEventListener("change", () => configureUsb("update"));
    setInterval(() => {
      if (usbWindows.enabled && !state.usbPollTimer && !document.hidden && state.view === "import"
          && !state.usbBusy && !savingUsb && !state.importingStaged) loadUsbStatus();
    }, 4000);
    $("usb-remember").addEventListener("change", () => {
      if (!$("usb-remember").checked) forgetUsbPassword();
      else if (!$("usb-password").value) showBackupPassword("usb", true);
      describeAutoImport();
    });
    $("usb-password").addEventListener("input", () => {
      if (rememberedUsb && $("usb-password").value) forgetUsbPassword();
      describeAutoImport();
    });
    $("usb-detect-btn").addEventListener("click", detectUsb);
    $("usb-device-select").addEventListener("change", (event) => {
      forgetUsbPassword();
      $("usb-udid").value = event.target.value;
      $("usb-password").value = "";
      updateUsbControls();
    });
    $("usb-udid").addEventListener("input", () => {
      forgetUsbPassword();
      $("usb-password").value = "";
      updateUsbControls();
    });
    const refreshUsb = () => {
      if (!document.hidden && state.view === "import" && !state.usbBusy) loadUsbStatus();
    };
    document.addEventListener("visibilitychange", refreshUsb);
    window.addEventListener("focus", refreshUsb);
    $("usb-start-btn").addEventListener("click", () => startUsbBackup());
    $("usb-media-btn").addEventListener("click", () => startUsbBackup(false, "", true));
    $("usb-cancel-btn").addEventListener("click", async () => {
      await api("/api/usb/cancel", { method: "POST", body: "{}" });
      loadUsbStatus();
    });
    $("staged-backup-select").addEventListener("change", () => {
      followTransfer = false;
      ++usbStatusRequest;
      ++stagedListRequest;
      pickStatus("");
      updateSelectedStagedDisplay();
    });
    $("staged-import-btn").addEventListener("click", () => importStagedBackup(null));
    $("staged-preview-btn").addEventListener("click", previewStagedBackupChats);
    $("staged-import-selected-btn").addEventListener("click", () => {
      importStagedBackup(Array.from(state.stagedPreviewSelectedJids));
    });
    $("find-apple-backups").addEventListener("click", findAppleBackups);
    $("apple-backup-select").addEventListener("change", (event) => {
      const path = $("local-import-path");
      path.value = event.target.value;
      $("local-media-dir").value = "";
      $("apple-text-only").checked = Boolean(path.value);
      $("local-media-dir").disabled = $("apple-text-only").checked;
      path.dispatchEvent(new Event("input"));
      if (!path.value) return;
      if (event.target.selectedOptions[0].dataset.encrypted === "true") {
        $("apple-backup-status").textContent = "Enter the backup password below, then choose Preview & Pick Chats.";
        $("local-import-password").focus();
      } else {
        $("apple-backup-status").textContent = "Review the list and confirm which chats to import.";
        previewLocalIosChats();
      }
    });
    $("apple-text-only").addEventListener("change", () => {
      $("local-media-dir").disabled = $("apple-text-only").checked;
      // Changing scope must never carry restored selections into a full import.
      ++localPreviewRequest;
      localPicker.reset();
    });
    $("local-import-btn").addEventListener("click", () => importLocalPath(null));
    $("local-import-path").addEventListener("input", () => {
      followTransfer = false;
      const backups = $("apple-backup-select");
      if (backups.value !== $("local-import-path").value) backups.value = "";
      ++localPreviewRequest;
      localPicker.reset();
      $("local-import-password").value = "";
      $("local-import-result").classList.add("hidden");
    });
    $("local-preview-btn").addEventListener("click", previewLocalIosChats);
    $("local-import-selected-btn").addEventListener("click", async () => {
      const button = $("local-import-selected-btn");
      button.disabled = true;
      try {
        await importLocalPath(Array.from(state.previewSelectedJids));
      } finally {
        button.disabled = !state.previewSelectedJids.size;
      }
    });

    // Privacy scope controls
    $("scope-mode-all").addEventListener("click", () => {
      state.scopeMode = "all";
      editScope();
    });
    $("scope-mode-selected").addEventListener("click", () => {
      if (state.scopeMode === "all" && state.savedScope.mode === "all" &&
          state.scopeCheckedIds.size === state.scopeChats.length) {
        state.scopeCheckedIds.clear();
      }
      state.scopeMode = "selected";
      editScope();
    });
    $("scope-chat-search").addEventListener("input", (e) => {
      state.scopeSearch = e.target.value;
      renderSyncScope();
    });
    $("scope-patterns-input").addEventListener("input", (e) => {
      state.scopePatterns = parsePatternsInput(e.target.value);
      if (state.scopePatterns.length > 0 && state.scopeMode !== "selected") {
        state.scopeMode = "selected";
      }
      editScope();
    });
    $("scope-select-all").addEventListener("click", () => {
      state.scopeMode = "selected";
      state.scopeChats.forEach((c) => state.scopeCheckedIds.add(c.id));
      editScope();
    });
    $("scope-select-none").addEventListener("click", () => {
      state.scopeMode = "selected";
      state.scopeCheckedIds.clear();
      state.scopePatterns = [];
      $("scope-patterns-input").value = "";
      editScope();
    });
    $("sync-scope-card").inert = true;
    $("scope-discard-btn").addEventListener("click", () => updateSyncScope(false));
    $("scope-save-btn").addEventListener("click", () => updateSyncScope(true));

    // Dropzone upload
    const dz = $("dropzone");
    const fileInput = $("file-upload-input");
    dz.addEventListener("click", () => fileInput.click());
    dz.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
        uploadFile(e.dataTransfer.files[0]);
      }
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files[0]) {
        uploadFile(fileInput.files[0]);
        fileInput.value = "";
      }
    });

    // Sync, AI Media Reader & Integrity
    $("sync-save-btn").addEventListener("click", saveSyncConfig);
    $("sync-now-btn").addEventListener("click", triggerSyncNow);
    $("compact-save").addEventListener("click", () => updateCompact());
    $("compact-disconnect").addEventListener("click", () => updateCompact(true));
    $("compact-privacy").addEventListener("click", () => $("ai-privacy").click());
    $("ai-compact").addEventListener("click", () => {
      setSubtab("sync");
      $("compact-path").focus();
    });
    $("ai-enabled-toggle").addEventListener("change", saveSyncConfig);
    $("ai-cloud").addEventListener("click", () => {
      setSubtab("sync");
      $("sync-folder-input").focus();
    });
    $("ai-privacy").addEventListener("click", () => {
      setSubtab("privacy");
      document.querySelector('[data-subtab="privacy"]').focus();
    });
    $("ai-folder-create").addEventListener("click", createAiFolder);
    $("ai-folder-media").addEventListener("change", estimateAiFolderMedia);
    $("ai-folder-privacy").addEventListener("click", () => {
      setSubtab("privacy");
      document.querySelector('[data-subtab="privacy"]').focus();
    });
    for (const id of ["enrich-local-only", "enrich-docs-enabled", "enrich-voice-enabled", "enrich-images-enabled"]) {
      $(id).addEventListener("change", updateEnrichControls);
    }
    $("enrich-save-btn").addEventListener("click", () => applyEnrichAction("save"));
    $("enrich-start-btn").addEventListener("click", () => applyEnrichAction("start"));
    $("enrich-cancel-btn").addEventListener("click", cancelEnrichMedia);
    $("enrich-clear-key-btn").addEventListener("click", () => applyEnrichAction("clear"));
    $("enrich-reload-btn").addEventListener("click", () => applyEnrichAction("reload"));
    $("repair-search").addEventListener("click", repairSearch);
    $("verify-form").addEventListener("submit", verifyBackup);
    $("verify-path").addEventListener("input", () => $("verify-result").classList.add("hidden"));
    $("integrity-btn").addEventListener("click", runIntegrityCheck);

    // Lightbox & Escape close
    $("lightbox-close").addEventListener("click", () => $("lightbox").classList.add("hidden"));
    $("lightbox").addEventListener("click", (e) => {
      if (e.target === $("lightbox")) $("lightbox").classList.add("hidden");
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        $("lightbox").classList.add("hidden");
        closeExportDropdown();
      }
    });
  }

  bindEvents();
  loadOverview();
})();
