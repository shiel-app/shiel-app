// Shiel Desktop client integration: offline/sync status pill, server connection + Cloudflare Access
// sign-in flow, the offline FTS5 message search (a provider for the command palette, static/palette.js, so
// Cmd/Ctrl+K opens one dialog), and desktop shortcuts (routed through window.ShielActions, static/shortcuts.js).
(() => {
  "use strict";

  document.body.classList.add("shiel-desktop");

  const MAC = /Mac/i.test(navigator.platform || navigator.userAgent);

  // Window corners: macOS draws its own rounded outline (see --r-window in desktop.css), except in native
  // full screen where the window is square and the page must fill it edge to edge.
  // This page is served from the loopback gateway and Tauri's JS API is not injected (no withGlobalTauri), so
  // it cannot ask the window itself. The desktop shell can say so: it calls window.ShielDesktop.setFullscreen(bool)
  // on every resize, focus change and page load (and marks <html> .desk-fullscreen, which drops the traffic-light
  // clearance). Until it has, a size check stands in for the corners: the page fills the
  // whole screen. That check is wrong for a zoomed window with the menu bar hidden, hence the explicit call.
  let hostFullscreen = null;
  const syncRound = () => {
    const sized = Math.abs(window.innerWidth - screen.width) <= 1 && Math.abs(window.innerHeight - screen.height) <= 1;
    document.documentElement.classList.toggle("desk-round", !(hostFullscreen ?? sized));
  };
  if (MAC) {
    syncRound();
    window.addEventListener("resize", syncRound);
  }

  const el = (tag, attrs, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k === "html") n.innerHTML = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : String(v));
    }
    for (const c of kids.flat()) if (c != null && c !== false) n.append(c.nodeType ? c : String(c));
    return n;
  };

  async function dapi(method, path, body, signal) {
    const init = { method, cache: "no-store", headers: {}, signal };
    if (body !== undefined) {
      init.body = JSON.stringify(body);
      init.headers["Content-Type"] = "application/json";
    }
    const r = await fetch(path, init);
    let data = null;
    try { data = await r.json(); } catch {}
    if (!r.ok) throw Object.assign(new Error(data?.error || `Desktop gateway returned ${r.status}`), { status: r.status, data });
    return data;
  }

  function fmtBytes(n) {
    if (!n || n < 1024) return `${n || 0} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function fmtAgo(ms) {
    if (!ms) return "Never";
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (s < 15) return "Just now";
    if (s < 60) return `${s}s ago`;
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
  }

  // ------------------------------------------------------------ Topbar Status Pill & Popover
  let status = null;
  // an svg, so tooltip.js counts the pill as an icon button when its label is hidden (narrowest windows)
  const pillDot = el("span", { class: "desk-dot", "aria-hidden": "true", html: '<svg viewBox="0 0 8 8"><circle cx="4" cy="4" r="4"/></svg>' });
  const pillLabel = el("span", { class: "desk-pill-label", text: "Connecting…" });
  const pill = el("button", {
    type: "button",
    class: "desk-pill",
    "data-tooltip": "Sync status",
    "aria-label": "Connecting…",
    "aria-haspopup": "dialog",
    "aria-expanded": "false",
    onclick: (e) => { togglePop(); if (popOpen && e.detail === 0) pop.focus({ preventScroll: true }); },
  }, pillDot, pillLabel);

  const topbar = document.querySelector(".topbar");
  const newBtn = document.getElementById("newChatTop");
  if (topbar) {
    // WKWebView (macOS) and WebKitGTK (Linux) ignore CSS -webkit-app-region: drag.
    // Tauri's built-in drag listener handles `data-tauri-drag-region="deep"` (dragging on the bar
    // and non-interactive children like .brand / .model while skipping buttons, links, and .modes).
    topbar.setAttribute("data-tauri-drag-region", "deep");
    topbar.querySelector(".modes")?.setAttribute("data-tauri-drag-region", "false");
    if (newBtn) topbar.insertBefore(pill, newBtn);
    else topbar.append(pill);
  }

  const popTitle = el("h3", { class: "desk-pop-title", text: "Shiel Desktop" });
  const popBadge = el("span", { class: "tag" });
  const popMeta = el("div", { class: "desk-pop-meta" });
  const statChats = el("span", { class: "desk-stat-v", text: "0" });
  const statCode = el("span", { class: "desk-stat-v", text: "0" });
  const statGallery = el("span", { class: "desk-stat-v", text: "0" });
  const statCache = el("span", { class: "desk-stat-v", text: "0 B" });
  const statSynced = el("span", { class: "desk-stat-v", text: "Never" });
  const statOutbox = el("span", { class: "desk-stat-v", text: "0" });

  const syncBtn = el("button", {
    type: "button",
    class: "btn primary desk-pop-primary",
    text: "Sync now",
    onclick: async () => {
      syncBtn.disabled = true;
      try {
        await dapi("POST", "/_desktop/sync");
        window.appShell?.toast?.("Syncing chat and work history…");
        setTimeout(pollStatus, 800);
        setTimeout(pollStatus, 2500);
      } catch (e) {
        window.appShell?.toast?.(e.message, { error: true });
      } finally {
        syncBtn.disabled = false;
      }
    },
  });
  const signInBtn = el("button", {
    type: "button",
    class: "btn primary desk-pop-primary",
    text: "Sign in",
    hidden: true,
    onclick: async () => {
      closePop();
      try { await dapi("POST", "/_desktop/auth"); }
      catch (e) { window.appShell?.toast?.(e.message, { error: true }); }
    },
  });
  // Secondary actions read as a menu: label left, hint right, one row each.
  function popRow(label, hint, onclick) {
    return el("button", { type: "button", class: "desk-pop-row", onclick },
      el("span", { class: "desk-pop-row-label", text: label }),
      hint ? el("kbd", { class: "desk-pop-row-hint", text: hint }) : null,
    );
  }
  const connectBtn = el("button", {
    type: "button",
    class: "btn primary desk-pop-primary",
    text: "Connect to a server",
    hidden: true,
    onclick: () => { closePop(); openConnect(true, true); },
  });
  const searchRow = popRow("Search history", MAC ? "⌘K" : "Ctrl+K", () => { closePop(); openSearch(); });
  const serverRow = popRow("Change server…", null, () => { closePop(); openConnect(true, true); });
  const setupRow = popRow("Set up this computer…", null, () => { closePop(); openSetup(); });
  const clearBtn = el("button", {
    type: "button",
    class: "desk-stat-link",
    text: "Clear",
    onclick: async () => {
      try {
        await dapi("POST", "/_desktop/cache/clear");
        window.appShell?.toast?.("Media cache cleared.");
        pollStatus();
      } catch (e) {
        window.appShell?.toast?.(e.message, { error: true });
      }
    },
  });
  const popNote = el("p", { class: "desk-pop-note", hidden: true });

  const pop = el("section", { class: "desk-pop", role: "dialog", "aria-label": "Offline sync status", tabindex: "-1", hidden: true },
    el("div", { class: "desk-pop-head" }, popTitle, popBadge),
    popMeta,
    popNote,
    el("div", { class: "desk-stats" },
      el("div", { class: "desk-stat" }, el("span", { class: "desk-stat-k", text: "Offline chats" }), statChats),
      el("div", { class: "desk-stat" }, el("span", { class: "desk-stat-k", text: "Code sessions" }), statCode),
      el("div", { class: "desk-stat" }, el("span", { class: "desk-stat-k", text: "Gallery items" }), statGallery),
      el("div", { class: "desk-stat" }, el("span", { class: "desk-stat-k", text: "Media cache" }),
        el("span", { class: "desk-stat-row" }, statCache, clearBtn)),
      el("div", { class: "desk-stat" }, el("span", { class: "desk-stat-k", text: "Last synced" }), statSynced),
      el("div", { class: "desk-stat" }, el("span", { class: "desk-stat-k", text: "Queued edits" }), statOutbox),
    ),
    el("div", { class: "desk-pop-actions" }, signInBtn, syncBtn, connectBtn),
    el("div", { class: "desk-pop-menu" }, searchRow, serverRow, setupRow),
  );
  document.body.append(pop);

  // window.Anim (static/anim.js) is loaded by index.html before this script is injected at </body>, but
  // every use is optional: without it each overlay just closes in one frame, as before.
  // `popOpen` is the logical state; `pop.hidden` only flips once the exit animation has finished.
  let popOpen = false;
  function closePop({ refocus = false } = {}) {
    if (!popOpen) return;
    popOpen = false;
    pill.setAttribute("aria-expanded", "false");
    const hide = () => { pop.inert = false; pop.hidden = true; };
    if (window.Anim) Anim.leave(pop, "pop", { then: hide });
    else hide();
    if (refocus) pill.focus({ preventScroll: true });
  }
  // Under the pill, right edges aligned, kept inside what is visible (the keyboard, a small window). It is
  // placed again when the window changes size; it never closes on a resize or a scroll.
  function placePop() {
    const vv = window.visualViewport;
    const vw = vv?.width || innerWidth, vh = vv?.height || innerHeight;
    const gap = 8, edge = 12;
    const r = pill.getBoundingClientRect();
    const top = Math.min(Math.max(r.bottom + gap, edge), Math.max(edge, vh - 120));
    pop.style.maxHeight = `${Math.max(120, vh - top - edge)}px`;
    pop.style.overflowY = "auto";
    const w = pop.offsetWidth;
    const left = Math.min(Math.max(r.right - w, edge), Math.max(edge, vw - w - edge));
    pop.style.top = `${Math.round(top)}px`;
    pop.style.left = `${Math.round(left)}px`;
  }
  function togglePop() {
    if (popOpen) { closePop(); return; }
    popOpen = true;
    pop.hidden = false;
    placePop();
    window.Anim?.origin(pop, pill.getBoundingClientRect());
    window.Anim?.enter(pop, "pop");   // mid-exit it springs back from where it is
    pill.setAttribute("aria-expanded", "true");
    pollStatus();
  }
  window.addEventListener("resize", () => { if (popOpen) placePop(); });
  window.visualViewport?.addEventListener("resize", () => { if (popOpen) placePop(); });
  document.addEventListener("pointerdown", (e) => {
    if (popOpen && !pop.contains(e.target) && !pill.contains(e.target)) closePop();
  });
  // Esc closes it and hands focus back to the pill. Capture phase, so it is used up before the app's own Esc
  // (which would stop a running reply). The terminal's Esc is the shell's, and an open dialog keeps its own.
  addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !popOpen) return;
    if (window.ShielKeys?.shouldIgnore(e)) return;
    e.preventDefault();
    closePop({ refocus: true });
  }, true);

  function isLoopbackUrl(u) {
    try {
      const h = new URL(u).hostname;
      return h === "127.0.0.1" || h === "localhost" || h === "[::1]" || h === "::1";
    } catch { return false; }
  }
  // Raw request errors never show as the main text.
  function plainConnectionNote(raw) {
    if (!raw) return "";
    if (/still starting/i.test(raw)) return raw;
    if (/error sending request|connection refused|timed out|timeout|dns|connect error|tcp connect|reqwest|error trying to connect/i.test(raw)) {
      return "Can't reach Shiel right now";
    }
    return raw;
  }

  function paintStatus(s) {
    status = s;
    paintCancel();
    if (s.platform === "macos") document.body.classList.add("platform-macos");
    const state = !s.server_url ? "offline"
      : s.auth_required ? "auth"
      : s.syncing ? "syncing"
      : s.connected ? "online"
      : "offline";
    pill.dataset.state = state;
    // welcome.js holds first-run onboarding back until there is a real server to save to
    if (s.server_url && s.connected && !s.auth_required) window.dispatchEvent(new Event("shiel:connected"));
    const localInstall = isLoopbackUrl(s.server_url);
    pillLabel.textContent = !s.server_url ? "Connect"
      : s.auth_required ? "Sign in"
      : s.syncing ? "Syncing"
      : s.connected ? "Synced"
      : localInstall ? "Can't reach Shiel"
      : "Offline";
    pill.setAttribute("aria-label", pillLabel.textContent);

    popBadge.className = "tag " + (state === "online" ? "ok" : state === "syncing" ? "accent" : "signal");
    popBadge.textContent = state === "online" ? "Online"
      : state === "syncing" ? "Syncing"
      : state === "auth" ? "Sign in needed"
      : localInstall ? "Can't reach Shiel"
      : "Offline mode";
    popMeta.textContent = s.server_url
      ? (localInstall ? "Shiel on this computer" : `${s.server_url}${s.account_email ? " · " + s.account_email : ""}`)
      : "Shiel isn't set up yet.";
    const st = s.stats || {};
    statChats.textContent = String(st.chats || 0);
    statCode.textContent = String(st.code_sessions || 0);
    statGallery.textContent = String(st.gallery_items || 0);
    statCache.textContent = fmtBytes(st.blob_bytes || 0);
    statSynced.textContent = fmtAgo(s.last_sync_at);
    statOutbox.textContent = String(st.outbox_count || 0);
    // The server refused this address outright (it skips Cloudflare Access): only a new URL helps.
    const wrongAddress = !s.connected && /only accepts sign-ins through Cloudflare Access/.test(s.last_error || "");
    signInBtn.hidden = !s.auth_required;
    syncBtn.hidden = !!s.auth_required || !s.server_url || wrongAddress;
    connectBtn.hidden = !!s.server_url && !wrongAddress;
    connectBtn.textContent = wrongAddress ? "Change server…" : "Connect to a server";
    serverRow.hidden = !s.server_url || wrongAddress;
    clearBtn.hidden = !st.blob_bytes;
    // Explain a failed connection in words, unless it just restates the badge.
    const rawNote = s.connected || s.syncing ? "" : (s.last_error || "");
    const note = plainConnectionNote(rawNote);
    popNote.textContent = note;
    popNote.hidden = !note || /sign-?in required/i.test(rawNote);
    popNote.removeAttribute("title");
    if (note && rawNote && note !== rawNote) {
      const more = el("details", { class: "desk-note-more" },
        el("summary", { text: "Details" }),
        el("span", { text: rawNote }),
      );
      popNote.append(" ", more);
    }
  }

  let promptedInitialConnect = false;
  async function pollStatus() {
    try {
      const s = await dapi("GET", "/_desktop/status");
      paintStatus(s);
      if (!s.server_url && !promptedInitialConnect) {
        promptedInitialConnect = true;
        openConnect(false);
      }
    } catch {}
  }

  // ------------------------------------------------------------ Welcome, One-Click Setup & Server Connection Dialog
  const connErr = el("div", { class: "desk-connect-err", hidden: true });
  const setupErr = el("div", { class: "desk-connect-err", hidden: true });
  // Shared "Simple" | "Technical" preference (same key as chat and the setup wizard; all served from
  // the loopback gateway origin, so localStorage is shared).
  const VIEW_KEY = "shiel.view";
  function getView() {
    try { return localStorage.getItem(VIEW_KEY) === "technical" ? "technical" : "simple"; } catch { return "simple"; }
  }
  function setView(v) {
    try { localStorage.setItem(VIEW_KEY, v); } catch {}
    applyView();
  }
  const setupStatusText = el("span", { text: "Preparing setup wizard…" });
  const setupRawLine = el("span", { class: "field-hint", hidden: true });
  const setupStatusRow = el("div", { class: "desk-setup-status", hidden: true },
    el("span", { class: "door sm live", "aria-hidden": "true" }),
    el("span", {}, setupStatusText, setupRawLine),
  );
  const setupStartBtn = el("button", {
    type: "button",
    class: "btn primary",
    text: "Get started",
    onclick: () => launchLocalSetup(),
  });
  const localQuickBtn = el("button", {
    type: "button",
    class: "btn",
    text: "Connect to running local Shiel",
    hidden: true,
    onclick: async () => {
      connInput.value = "http://127.0.0.1:8090";
      connForm.requestSubmit();
    },
  });
  const setupCard = el("div", { class: "desk-setup-card" },
    el("div", { class: "desk-setup-head" },
      el("h3", { class: "desk-setup-title", text: "Set up Shiel on this computer" }),
    ),
    el("p", { text: "Shiel picks an AI model that fits your computer and runs it privately here. Nothing to type." }),
    el("p", { class: "field-hint", text: "Needs an internet connection. Takes a few minutes, then the AI model downloads." }),
    setupStatusRow,
    setupErr,
    el("div", { class: "btn-row" }, setupStartBtn, localQuickBtn),
  );

  const connInput = el("input", {
    class: "input",
    type: "url",
    placeholder: "https://chat.example.com or http://127.0.0.1:8090",
    "aria-label": "Shiel server URL",
    autocomplete: "off",
    spellcheck: "false",
  });
  const connSubmit = el("button", { type: "submit", class: "btn primary", text: "Connect" });
  const connCancel = el("button", {
    type: "button",
    class: "btn",
    text: "Continue offline",
    onclick: () => closeDlg(connDlg),
  });
  const connDetails = el("details", { class: "desk-connect-more" },
    el("summary", { text: "Already have Shiel on another computer? Connect to it" }),
    el("div", { class: "desk-connect-more-body" },
      el("div", { class: "field" },
        el("label", { class: "field-label", text: "Server address" }),
        connInput,
        el("span", { class: "field-hint", text: "Remote servers that need sign-in will open a sign-in window automatically." }),
      ),
      el("div", { class: "desk-presets" },
        el("button", { type: "button", class: "chip", text: "Local (127.0.0.1:8090)", onclick: () => { connInput.value = "http://127.0.0.1:8090"; connInput.focus(); } }),
      ),
      connErr,
      el("div", { class: "btn-row" }, connSubmit, connCancel),
    ),
  );
  const viewBtns = {};
  const viewToggle = el("div", { class: "segmented desk-view-toggle", role: "group", "aria-label": "Detail level" },
    ...["simple", "technical"].map((v) => (viewBtns[v] = el("button", {
      type: "button",
      text: v === "simple" ? "Simple" : "Technical",
      onclick: () => setView(v),
    }))),
  );
  // Dialogs close through Anim (exit animation, then dlg.close so "close" still fires) and reopen
  // cleanly if shown again mid-exit.
  const closeDlg = (dlg) => (window.Anim ? Anim.closeDialog(dlg, "modal") : dlg.close());
  const openDlg = (dlg) => {
    if (window.Anim) Anim.openDialog(dlg, "modal");
    else if (!dlg.open) dlg.showModal();
  };
  const connForm = el("form", { class: "desk-connect" },
    el("h2", { html: 'Welcome <span class="dim">to Shiel</span>' }),
    setupCard,
    connDetails,
    el("div", { class: "desk-view-row" }, viewToggle),
  );
  const connDlg = el("dialog", { class: "desk-dlg", "aria-label": "Set up or connect Shiel" }, connForm);
  // Esc must not leave a dead screen on first run: keep the dialog until Shiel is configured.
  connDlg.addEventListener("cancel", (e) => {
    if (!status?.server_url) { e.preventDefault(); return; }
    if (window.Anim) { e.preventDefault(); Anim.closeDialog(connDlg, "modal"); }
  });
  // A press on the backdrop puts it away once Shiel is configured (opened from "Change server…"); on first run
  // it stays, as Esc does.
  window.Dialog?.backdrop(connDlg, () => { if (status?.server_url) closeDlg(connDlg); });
  document.body.append(connDlg);

  // Setup progress arrives over SSE (/_desktop/setup/stream pushes the snapshot on every change);
  // if the stream errors we fall back to a quick 150 ms status poll.
  let setupPollTimer = null;
  let setupStream = null;
  function stopSetupWatch() {
    clearTimeout(setupPollTimer);
    setupPollTimer = null;
    if (setupStream) { setupStream.close(); setupStream = null; }
  }
  let setupLogs = [];
  const connSummary = connDetails.querySelector("summary");
  function applyView() {
    const tech = getView() === "technical";
    for (const [v, b] of Object.entries(viewBtns)) b.setAttribute("aria-pressed", String(v === (tech ? "technical" : "simple")));
    connSummary.textContent = tech ? "Connect to a Shiel server" : "Already have Shiel on another computer? Connect to it";
    if (tech) connDetails.open = true;
    setupErr.querySelectorAll("details").forEach((d) => { if (tech) d.open = true; });
    paintRawLine();
  }
  function paintRawLine() {
    const raw = getView() === "technical" && !setupStatusRow.hidden ? (setupLogs[setupLogs.length - 1] || "") : "";
    setupRawLine.textContent = raw;
    setupRawLine.hidden = !raw;
    setupRawLine.style.display = raw ? "block" : "none";
  }
  window.addEventListener("storage", (e) => { if (e.key === VIEW_KEY) applyView(); });
  applyView();
  function plainSetupError(raw) {
    if (/download|curl|resolve|uv could not|timed out|timeout|github|network|connection/i.test(raw || "")) {
      return "Shiel couldn't download what it needs. Check your internet connection, then press Try again.";
    }
    return "Setup stopped before it finished. Press Try again.";
  }
  function setupFailed(msg) {
    stopSetupWatch();
    setupStatusRow.hidden = true;
    setupErr.textContent = plainSetupError(msg);
    const detail = [msg, ...setupLogs.slice(-30)].filter(Boolean).join("\n");
    if (detail) {
      setupErr.append(el("details", { class: "desk-note-more", open: getView() === "technical" },
        el("summary", { text: "Details" }),
        el("pre", { class: "desk-setup-log", text: detail }),
      ));
    }
    setupErr.hidden = false;
    setupStartBtn.textContent = "Try again";
    setupStartBtn.disabled = false;
  }
  // Returns true once the watch is finished (navigated or failed).
  function applySetupSnapshot(st) {
    if (!st) return false;
    if (Array.isArray(st.logs)) setupLogs = st.logs;
    paintRawLine();
    if (st.message) setupStatusText.textContent = st.message;
    if (st.ready) {
      stopSetupWatch();
      location.href = "/setup?embedded=1";
      return true;
    }
    if (st.phase === "error") {
      setupFailed(st.error);
      return true;
    }
    return false;
  }
  function pollSetupStatus() {
    setupPollTimer = setTimeout(async () => {
      try {
        const st = await dapi("GET", "/_desktop/setup/status");
        if (!applySetupSnapshot(st)) pollSetupStatus();
      } catch (e) {
        setupFailed(e.message);
      }
    }, 150);
  }
  function watchSetup() {
    stopSetupWatch();
    if (typeof EventSource !== "function") { pollSetupStatus(); return; }
    let done = false;
    setupStream = new EventSource("/_desktop/setup/stream");
    setupStream.onmessage = (ev) => {
      let st = null;
      try { st = JSON.parse(ev.data); } catch { return; }
      done = applySetupSnapshot(st);
    };
    setupStream.onerror = () => {
      if (done || !setupStream) return;
      // Stream closed early or failed: switch to polling.
      setupStream.close();
      setupStream = null;
      pollSetupStatus();
    };
  }
  async function launchLocalSetup() {
    setupErr.hidden = true;
    setupStatusRow.hidden = false;
    setupStatusText.textContent = "Starting Shiel Setup Wizard…";
    setupStartBtn.disabled = true;
    try {
      const res = await dapi("POST", "/_desktop/setup/launch");
      if (applySetupSnapshot(res)) return;
      watchSetup();
    } catch (err) {
      setupFailed(err.message);
    }
  }

  function openSetup() {
    openConnect(true, false);
    launchLocalSetup();
  }

  connForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    connErr.hidden = true;
    connSubmit.disabled = true;
    connSubmit.textContent = "Connecting…";
    try {
      const r = await dapi("POST", "/_desktop/connect", { server_url: connInput.value });
      if (r.requires_auth) {
        closeDlg(connDlg);
        window.appShell?.toast?.("Finish signing in in the new window.");
      } else {
        closeDlg(connDlg);
        window.appShell?.toast?.("Connected to Shiel. Syncing history…");
        await pollStatus();
        window.ChatApp?.refresh?.();
        setTimeout(() => location.reload(), 400);
      }
    } catch (err) {
      connErr.textContent = err.message;
      connErr.hidden = false;
      pollStatus();
    } finally {
      connSubmit.disabled = false;
      connSubmit.textContent = "Connect";
    }
  });

  // "Continue offline" only makes sense when Shiel can't be reached; when it can, the button just backs out.
  function paintCancel() {
    const online = !!status?.server_url && !!status.connected && !status.auth_required;
    connCancel.textContent = online ? "Cancel" : "Continue offline";
  }

  function openConnect(allowCancel, expandServer = false) {
    connErr.hidden = true;
    setupErr.hidden = true;
    connInput.value = status?.server_url || "";
    connDetails.open = Boolean(expandServer || status?.server_url || getView() === "technical");
    connCancel.hidden = !allowCancel && !(status?.stats?.chats || status?.stats?.code_sessions);
    paintCancel();
    openDlg(connDlg);
    dapi("GET", "/_desktop/setup/status").then((st) => {
      localQuickBtn.hidden = !st.local_running;
    }).catch(() => {});
    if (connDetails.open) {
      connInput.focus();
      connInput.select();
    } else {
      setupStartBtn.focus();
    }
  }

  // ------------------------------------------------------------ Offline search, inside the command palette
  // Cmd/Ctrl+K is the palette's (static/palette.js). This adds the local FTS5 index (/_desktop/search: message
  // bodies, branches and Code transcripts, online or offline) as its "Messages" provider, replacing the default
  // one that asks the server.
  function openSearch() {
    if (window.ShielActions?.openPalette) window.ShielActions.openPalette();
    else window.Palette?.open?.();
  }
  window.Palette?.registerProvider(async (q, { signal }) => {
    const res = await dapi("GET", `/_desktop/search?q=${encodeURIComponent(q)}&limit=8`, undefined, signal);
    return (Array.isArray(res?.hits) ? res.hits : []).map((h) => ({
      title: h.title || (h.kind === "code" ? "Code session" : "Chat"),
      snippet: h.snippet || "",
      meta: h.subtitle || h.kind || "",
      run: () => { if (window.nav) window.nav(h.hash); else location.hash = h.hash; },
    }));
  }, { replaceDefault: true });

  // ------------------------------------------------------------ Keyboard Shortcuts & External Links
  // Desktop-only chords (a browser reserves these). Each goes through the shared guard (no terminal Ctrl keys,
  // nothing under an open dialog, exact modifiers) and the app's own action (static/shortcuts.js).
  addEventListener("keydown", (e) => {
    const K = window.ShielKeys, A = window.ShielActions;
    if (!K || !A || K.shouldIgnore(e)) return;
    if (K.chord(e, "n")) { e.preventDefault(); A.newPrimary(); }
    else if (K.chord(e, ",")) { e.preventDefault(); A.openSettings(); }
    else if (K.chord(e, "Digit1")) { e.preventDefault(); A.switchMode("chat"); }
    else if (K.chord(e, "Digit2")) { e.preventDefault(); A.switchMode("image"); }
    else if (K.chord(e, "Digit3")) { e.preventDefault(); A.switchMode("code"); }
    else if (K.chord(e, "s", { shift: true })) {
      e.preventDefault();
      dapi("POST", "/_desktop/sync").then(() => window.appShell?.toast?.("Syncing…")).catch(() => {});
    }
  });

  // Open external http/https links in the system browser instead of navigating the WebView away
  document.addEventListener("click", (e) => {
    const a = e.target.closest?.("a[href]");
    if (!a) return;
    const href = a.getAttribute("href") || "";
    if (/^https?:\/\//i.test(href) && !href.startsWith(location.origin)) {
      e.preventDefault();
      dapi("POST", "/_desktop/open-external", { url: href }).catch(() => {});
    }
  });

  // ------------------------------------------------------------ Expose hook for Rust eval()
  window.ShielDesktop = {
    openSearch,   // the tray's Search: the command palette
    // The shell reports native full screen (true) or windowed (false); see the corner rounding above.
    setFullscreen(on) { hostFullscreen = on == null ? null : !!on; if (MAC) syncRound(); },
    // The system folder chooser, for Code mode: { path, hostname, loopback } or null when cancelled.
    // `loopback` is true when the Shiel server is on this computer.
    async pickFolder() {
      const [r, st] = await Promise.all([dapi("POST", "/_desktop/pick-folder"), dapi("GET", "/_desktop/status")]);
      if (!r.path) return null;
      let host = "";
      try { host = new URL(st.server_url).hostname; } catch {}
      const loopback = !host || host === "localhost" || host.endsWith(".localhost") || host === "::1" || host === "[::1]" || /^127\./.test(host);
      return { path: r.path, hostname: r.hostname || "", loopback };
    },
    openConnect: () => openConnect(true, true),
    openSetup,
    pollStatus,
    onSignedIn() {
      window.appShell?.toast?.("Signed in to Shiel. Syncing…");
      pollStatus();
      setTimeout(() => location.reload(), 500);
    },
  };

  pollStatus();
  setInterval(pollStatus, 15000);
})();
