// Desktop-only interactive terminal. All process operations use the desktop gateway;
// server project paths are never used as local working directories.
(() => {
  "use strict";
  // Panel layout: [Overview | Terminal] switch under the panel title, then either the Overview content (env)
  // or the terminal pane: a tab row (one tab per terminal, close x, + to add) over the screens, or a
  // placeholder with "New Terminal" when none is open. Every terminal starts in the open session's folder.
  let root, env, terminalPane, tabs, bar, tabRow, screens, empty, view = "environment", seq = 0, active = null, cwdOf = null, widthSet = false;
  const list = [];
  let pendingDraft = null, libraries;
  const encoder = new TextEncoder();
  const $el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const button = (text, fn, cls = "btn small") => { const b = $el("button", cls, text); b.type = "button"; b.addEventListener("click", fn); return b; };
  const svg = (d) => `<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  const ICON_TERM = "M4 6l6 6-6 6M13 18h7";
  async function api(path, body) {
    const options = { method: body === undefined ? "GET" : "POST", cache: "no-store", headers: { "X-Shiel-Terminal": "1" } };
    if (body !== undefined) { options.headers["Content-Type"] = "application/json"; options.body = JSON.stringify(body); }
    const response = await fetch(`/_desktop/terminal/${path}`, options);
    let data; try { data = await response.json(); } catch { data = {}; }
    if (!response.ok) throw new Error(data.error || `Terminal request failed (${response.status})`);
    return data;
  }
  function script(src) {
    return new Promise((resolve, reject) => { const n = document.createElement("script"); n.src = src; n.onload = resolve; n.onerror = () => reject(new Error("Could not load the terminal")); document.head.append(n); });
  }
  function loadLibraries() {
    return libraries ||= script("vendor/xterm-6.0.0/lib/xterm.js").then(() => script("vendor/xterm-fit-0.11.0/lib/addon-fit.js"));
  }
  function note(t, text) { if (t?.el) t.term.write(`\r\n[${text}]\r\n`); else window.appShell?.toast?.(text); }
  // font and colors follow the UI: terminal text size (--term-size, 13px by default), --mono, and the stage colors of the theme
  function look(t) {
    const cs = getComputedStyle(t.el);
    const px = parseFloat(cs.fontSize) || 13;
    const theme = { background: cs.backgroundColor, foreground: cs.color, cursor: cs.color };
    return { px, family: cs.fontFamily, theme };
  }
  function applyLook(t) {
    if (!t.term) return;
    const l = look(t);
    if (t.term.options.fontSize !== l.px) t.term.options.fontSize = l.px;
    if (t.term.options.fontFamily !== l.family) t.term.options.fontFamily = l.family;
    t.term.options.theme = l.theme;
    if (t === active) resize();
  }
  function resize() {
    const t = active;
    if (!t?.fit || terminalPane.hidden || !terminalPane.isConnected || t.el.hidden) return;
    try { t.fit.fit(); if (t.id) api("resize", { id: t.id, cols: t.term.cols, rows: t.term.rows }).catch(() => {}); } catch {}
  }
  function paintTabs() {
    tabRow.replaceChildren();
    for (const t of list) {
      const tab = $el("div", "local-term-tab"); tab.setAttribute("role", "tab"); tab.setAttribute("aria-selected", String(t === active));
      const name = button(t.name, () => activate(t), "local-term-tab-name"); name.title = "";
      const x = $el("button", "icon-btn local-term-tab-x"); x.type = "button"; x.innerHTML = svg("M6 6l12 12M18 6L6 18");
      x.setAttribute("aria-label", `Close ${t.name}`); x.dataset.tooltip = "Close"; x.addEventListener("click", () => confirmClose(t));
      tab.append(name, x); tabRow.append(tab);
    }
    const add = $el("button", "icon-btn local-term-add"); add.type = "button"; add.innerHTML = svg("M12 5v14M5 12h14");
    add.setAttribute("aria-label", "New terminal"); add.dataset.tooltip = "New terminal"; add.addEventListener("click", () => create());
    tabRow.append(add);
    tabRow.hidden = !list.length; empty.hidden = list.length > 0; screens.hidden = !list.length;
  }
  function activate(t) {
    active = t;
    for (const n of list) n.el.hidden = n !== t;
    paintTabs();
    requestAnimationFrame(() => { resize(); t.term?.focus(); });
  }
  async function poll(t) {
    if (t.closed || !t.id) return;
    const session = t.id;
    try {
      const r = await api(`output?id=${encodeURIComponent(session)}&from=${t.cursor}`);
      if (t.closed || t.id !== session) return;
      t.cursor = r.next;
      if (r.truncated) { t.decoder = new TextDecoder(); t.term.write("\r\n[Earlier output was discarded]\r\n"); }
      if (r.data?.length) t.term.write(t.decoder.decode(new Uint8Array(r.data), { stream: true }));
      if (r.exited) { t.term.write(t.decoder.decode()); t.id = t.sid = null; note(t, "Terminal exited"); return; }
      // the server holds this request until there is new output, so ask again right away
      t.timer = setTimeout(() => poll(t), 0);
    } catch (e) { if (!t.closed && t.id === session) { t.id = null; note(t, e.message); } }
  }
  function write(t, data) {
    if (!t.id || !data) return;
    const session = t.id, bytes = Array.from(encoder.encode(data));
    t.queue = t.queue.then(() => api("input", { id: session, data: bytes })).catch((e) => note(t, e.message));
  }
  function folder() { try { return (cwdOf && cwdOf()) || ""; } catch { return ""; } }
  async function create() {
    const t = { name: `Terminal ${++seq}`, id: null, cursor: 0, timer: 0, queue: Promise.resolve(), decoder: new TextDecoder(), closed: false };
    list.push(t);
    t.el = $el("div", "local-term-screen"); t.el.setAttribute("aria-label", `${t.name} output`); screens.append(t.el);
    activate(t);
    try {
      await loadLibraries();
      const l = look(t);
      t.term = new window.Terminal({ cursorBlink: true, fontFamily: l.family, fontSize: l.px, theme: l.theme, scrollback: 5000, convertEol: false });
      t.fit = new window.FitAddon.FitAddon(); t.term.loadAddon(t.fit); t.term.open(t.el);
      t.term.onData((d) => write(t, d));
      t.el.addEventListener("contextmenu", (e) => menu(t, e));
      t.ro = new ResizeObserver(() => { if (t === active) resize(); }); t.ro.observe(t.el);
      try { t.fit.fit(); } catch {}
      const cwd = folder();
      const r = await api("start", { ...(cwd ? { cwd } : {}), cols: t.term.cols, rows: t.term.rows });
      if (t.closed) { api("close", { id: r.id }).catch(() => {}); return t; }
      t.id = t.sid = r.id; poll(t); if (t === active) t.term.focus();
    } catch (e) {
      if (t.term) note(t, e.message); else { close(t); window.appShell?.toast?.(e.message); }
    }
    return t;
  }
  // Asks first when a program other than the shell (an editor, a dev server) is running; any failure closes quietly.
  async function confirmClose(t) {
    if (t.closed) return;
    if (t.id && !t.confirming) {
      t.confirming = true;
      try {
        const b = await api(`busy?id=${encodeURIComponent(t.id)}`);
        if (b?.busy && !t.closed) {
          const what = b.name ? `${b.name} is still running in ${t.name}.` : `A program is still running in ${t.name}.`;
          if (!await Dialog.confirm(`${what} Closing the terminal stops it.`, { title: "Close terminal?", ok: "Close", danger: true })) return;
        }
      } catch {} finally { t.confirming = false; }
    }
    close(t);
  }
  function menu(t, e) {
    e.preventDefault();
    const copy = () => { const text = t.term.getSelection(); if (text) navigator.clipboard?.writeText(text).catch(() => window.appShell?.toast?.("Couldn't copy")); };
    const paste = async () => {
      try { const text = await navigator.clipboard.readText(); if (text) t.term.paste(text); }
      catch { window.appShell?.toast?.("Couldn't read the clipboard"); }
      t.term.focus();
    };
    window.ContextMenu?.show({ x: e.clientX, y: e.clientY }, [
      { label: "Copy", disabled: !t.term.hasSelection(), run: copy },
      { label: "Paste", run: paste },
      { separator: true },
      { label: "Select All", run: () => { t.term.selectAll(); t.term.focus(); } },
      { label: "Clear", run: () => { t.term.clear(); t.term.focus(); } },
    ], { label: "Terminal" });
  }
  function close(t) {
    if (t.closed) return;
    t.closed = true; clearTimeout(t.timer); t.ro?.disconnect();
    const session = t.id || t.sid; t.id = t.sid = null;
    if (session) api("close", { id: session }).catch(() => {});
    t.term?.dispose(); t.el.remove();
    const i = list.indexOf(t); if (i >= 0) list.splice(i, 1);
    if (active === t) { active = null; if (list.length) activate(list[Math.min(i, list.length - 1)]); }
    paintTabs();
  }
  // the widest the side panel allows while the terminal is showing; the stored width comes back with the Overview
  function width() {
    const w = window.ShielPanelWidth; if (!w) return;
    if (view === "terminal" && !widthSet) { widthSet = true; w.use(w.max); }
    else if (view !== "terminal" && widthSet) { widthSet = false; w.clear(); }
  }
  function selected(which) {
    view = which;
    env.hidden = which !== "environment"; terminalPane.hidden = which !== "terminal";
    root.classList.toggle("term-on", which === "terminal");
    tabs.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === which)));
    width();
    if (which === "terminal") requestAnimationFrame(() => { resize(); active?.term?.focus(); });
  }
  function mount(body) {
    root = $el("div", "local-term-wrap"); tabs = $el("div", "segmented local-term-tabs"); tabs.setAttribute("role", "group"); tabs.setAttribute("aria-label", "Panel view");
    for (const [v, label] of [["environment", "Overview"], ["terminal", "Terminal"]]) { const b = button(label, () => selected(v), ""); b.dataset.view = v; tabs.append(b); }
    env = $el("div", "local-term-environment");
    terminalPane = $el("section", "local-term-panel"); terminalPane.setAttribute("aria-label", "Local terminal");
    tabRow = $el("div", "local-term-tabrow"); tabRow.setAttribute("role", "tablist"); tabRow.hidden = true;
    screens = $el("div", "local-term-screens"); screens.hidden = true;
    empty = $el("div", "local-term-empty");
    const ic = $el("span", "local-term-empty-icon"); ic.innerHTML = svg(ICON_TERM);
    empty.append(ic, $el("p", "local-term-empty-text", "No terminal open"), button("New Terminal", () => create(), "btn"));
    terminalPane.append(tabRow, screens, empty);
    // the switch is its own pill under the panel card (a sibling of #sidePanel), not part of the panel
    bar = $el("div", "sp-views"); bar.hidden = true; bar.append(tabs);
    (document.getElementById("spFlags") || document.getElementById("sidePanel"))?.after(bar);
    root.append(env, terminalPane); body.append(root); selected("environment"); paintTabs();
    new MutationObserver(() => list.forEach(applyLook)).observe(document.documentElement, { attributes: true });
    if (pendingDraft !== null) { const text = pendingDraft; pendingDraft = null; requestAnimationFrame(() => stage(text)); }
    return env;
  }
  // Never pass terminal control sequences from a model response as keyboard input.
  function cleanCommand(text) { return String(text).replace(/\r\n?/g, "\n").replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/g, ""); }
  // Puts a command at the prompt of the active terminal (a new one if none is open) without running it:
  // pasted with bracketed-paste markers so a multi-line command waits for Enter.
  async function stage(text) {
    text = cleanCommand(text);
    window.SidePanel?.open();
    if (!root) { pendingDraft = text; return; }
    selected("terminal");
    const t = active || await create();
    if (!t) return;
    for (let i = 0; i < 40 && !t.id && !t.closed; i++) await new Promise((r) => setTimeout(r, 100));
    if (t.id) { write(t, `\x1b[200~${text}\x1b[201~`); t.term.focus(); }
  }
  // A reload or navigation drops the page's session ids, so the shells would be orphaned (and fill the
  // 4-terminal cap). fetch keepalive survives the unload and, unlike sendBeacon, can send the custom header.
  addEventListener("pagehide", (e) => {
    if (e.persisted) return; // the back/forward cache keeps the page alive; the idle reaper covers the rest
    for (const t of list) {
      if (!t.sid) continue; // t.sid outlives t.id: the unload cancels the output poll, which clears t.id first
      try { fetch("/_desktop/terminal/close", { method: "POST", keepalive: true, headers: { "X-Shiel-Terminal": "1", "Content-Type": "application/json" }, body: JSON.stringify({ id: t.sid }) }).catch(() => {}); } catch {}
    }
  });
  window.LocalTerminal = { mount, show() { if (!root) return; bar.hidden = false; document.body.dataset.spViews = "1"; width(); if (!terminalPane.hidden) requestAnimationFrame(resize); }, hide() { if (bar) bar.hidden = true; delete document.body.dataset.spViews; if (widthSet) { widthSet = false; window.ShielPanelWidth?.clear(); } }, stage,
    // fn() -> the open session's working folder (an absolute local path) or ""
    setCwd(fn) { cwdOf = fn; } };

  // Code blocks are dynamically rendered and re-rendered during streaming.
  function addActions() {
    if (!document.body.classList.contains("shiel-desktop")) return;
    document.querySelectorAll("#view-code .body .code").forEach((block) => {
      const lang = block.querySelector(".code-lang")?.textContent?.trim().toLowerCase();
      if (!["sh", "shell", "bash", "zsh", "powershell", "pwsh", "cmd"].includes(lang) || block.querySelector("[data-local-terminal]")) return;
      const b = document.createElement("button"); b.type = "button"; b.dataset.localTerminal = ""; b.dataset.tooltip = "Open terminal"; b.setAttribute("aria-label", "Review command in local terminal");
      b.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6l6 6-6 6M13 18h7" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      b.addEventListener("click", () => stage(block.querySelector("pre code")?.textContent || ""));
      block.querySelector(".code-head")?.append(b);
    });
  }
  addEventListener("DOMContentLoaded", () => {
    let scheduled = false;
    new MutationObserver(() => { if (!scheduled) { scheduled = true; requestAnimationFrame(() => { scheduled = false; addActions(); }); } }).observe(document.querySelector("#view-code"), { childList: true, subtree: true });
    addActions();
  }, { once: true });
})();
