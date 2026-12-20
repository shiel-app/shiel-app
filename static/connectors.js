// Connectors: the panel where an account adds and removes apps (MCP servers), skills and plugins,
// the composer's slash menu (/skill, /app, /app:prompt, /connectors…), and how their steps look in replies.
// Everything here belongs to the signed-in account; the server keeps it (connectors.py).
(() => {
  "use strict";
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const req = (m, p, b) => window.Api.req(m, p, b);
  const toast = (t, o) => window.appShell?.toast(t, o);
  const fmtN = (n) => n >= 1e6 ? (n / 1e6).toFixed(1).replace(/\.0$/, "") + "M" : n >= 1e3 ? Math.round(n / 1e3) + "K" : String(n || 0);
  const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
  let uid = 0;
  const ICON = {
    plug: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 01-11 0zM12 17v4"/></svg>',
    x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>',
    chev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>',
    back: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg>',
    search: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg>',
    book: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4.5h9.5A2.5 2.5 0 0117 7v13H7.5A2.5 2.5 0 015 17.5z"/><path d="M5 17.5A2.5 2.5 0 017.5 15H17"/></svg>',
    cmd: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 7l5 5-5 5M12 17h7"/></svg>',
    box: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7.5L12 3l8 4.5v9L12 21l-8-4.5z"/><path d="M4 7.5l8 4.5 8-4.5M12 12v9"/></svg>',
    tool: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14.5 6.5a4 4 0 00-5.3 5.3L4 17l3 3 5.2-5.2a4 4 0 005.3-5.3l-2.5 2.5-2.5-2.5z"/></svg>',
    new: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 00-2-2H6a2 2 0 00-2 2v8a2 2 0 002 2h2"/></svg>',
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
    warn: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17.5v.01"/></svg>',
    down: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v11M7.5 10.5L12 15l4.5-4.5M5 19.5h14"/></svg>',
  };

  // ------------------------------------------------------------ state
  let data = { servers: [], skills: [], plugins: [], can: {} };
  let loaded = false, loading = null;
  const listeners = new Set();
  async function load() {
    if (loading) return loading;
    loading = req("GET", "/api/connectors").then((d) => { data = d; loaded = true; for (const f of listeners) f(); return d; })
      .catch((e) => { if (!e.signedOut) console.warn("connectors", e); })
      .finally(() => { loading = null; });
    return loading;
  }
  const serverById = (id) => data.servers.find((s) => s.id === id);
  const needsYou = (s) => s.enabled && (s.status === "needs_auth" || s.status === "error");

  // ------------------------------------------------------------ the panel
  // A tile in the chat tile's place (desktop) or a full-height tile inset by the gutter (phones).
  // Tabs: what you have, three directories, and add-your-own. An app's details open in the same tile.
  let dlg = null, shown = false, pendingTab = null, body = null, tabs = null, tab = "yours", detailId = null;
  let pendingFk = null;      // the control that had focus when it went busy (disabled controls drop focus)
  let tabByKey = false;      // a tab chosen with the arrow keys keeps focus (the search doesn't take it)
  const TABS = [["yours", "Installed"], ["apps", "Apps"], ["skills", "Skills"], ["plugins", "Plugins"], ["custom", "Custom"]];

  function build() {
    const root = document.getElementById("view-connectors");
    if (!root) return;
    dlg = el("section", "cx");
    dlg.setAttribute("role", "region");
    dlg.setAttribute("aria-labelledby", "cxTitle");
    const head = el("header", "cx-head");
    const h = el("div", "cx-heading");
    const t = el("h2", "title", "Connectors"); t.id = "cxTitle";
    h.append(t, el("p", "cx-sub", "Apps, skills, and plugins Shiel can use in your chats. Private to your account."));
    const back = el("a", "icon-btn cx-back-page"); back.href = "#"; back.innerHTML = ICON.back;
    back.setAttribute("aria-label", "Back"); back.dataset.tooltip = "Back"; back.addEventListener("click", (e) => { e.preventDefault(); close(); });
    head.append(back, h);
    tabs = el("nav", "cx-tabs segmented scroll-x"); tabs.setAttribute("role", "tablist"); tabs.setAttribute("aria-label", "Connectors");
    for (const [id, label] of TABS) {
      const b = el("button", null, label); b.type = "button"; b.dataset.tab = id; b.setAttribute("role", "tab");
      b.onclick = () => setTab(id);
      tabs.append(b);
    }
    // arrow keys move between tabs (the selected one is the only tab stop)
    tabs.addEventListener("keydown", (e) => {
      const i = TABS.findIndex(([id]) => id === tab);
      const to = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : e.key === "Home" ? 0 : e.key === "End" ? TABS.length - 1 : null;
      if (to === null) return;
      e.preventDefault();
      const id = TABS[(to + TABS.length) % TABS.length][0];
      tabByKey = true;
      setTab(id);
      tabs.querySelector(`[data-tab="${id}"]`).focus();
      setTimeout(() => { tabByKey = false; });
    });
    // the row fades at the edge it continues past; the fade lifts once it's scrolled to its end
    const atEnd = () => {
      tabs.classList.toggle("scrolled", tabs.scrollLeft > 2);
      tabs.classList.toggle("at-end", tabs.scrollLeft + tabs.clientWidth >= tabs.scrollWidth - 2);
    };
    tabs.addEventListener("scroll", atEnd, { passive: true });
    new ResizeObserver(atEnd).observe(tabs);
    tabs._atEnd = atEnd;
    body = el("div", "cx-body");
    dlg.append(head, tabs, body);
    // Esc in an app's details goes back to the list; Esc on the list leaves the page
    addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !shown || e.isComposing || e.defaultPrevented) return;
      if (document.querySelector("dialog[open], .ctx-menu")) return;
      e.preventDefault();
      if (detailId) backToList(); else close();
    });
    root.replaceChildren(dlg);
    listeners.add(() => {
      if (!shown) return;
      if (busyForm()) return;          // don't wipe what someone is typing
      if (detailId) keepFocus(renderDetail);
      else if (tab === "yours") keepFocus(renderYours);
    });
  }

  // the page, like Archive's: app.js shows it for the route #connectors and hides it again
  function open(which) {
    window.appShell?.closeDrawer?.();
    if (shown) { if (which) setTab(which); return; }
    pendingTab = which || null;
    window.nav("connectors");
  }
  function close() { window.nav.back(""); }
  function show() {
    if (!dlg) build();
    if (!dlg) return;
    shown = true;
    const which = pendingTab; pendingTab = null;
    setTab(which || (loaded && !data.servers.length && !data.skills.some((k) => !k.builtin) ? "apps" : "yours"));
    load();
  }
  function hide() {
    if (!shown) return;
    shown = false; detailId = null;
    dlg?.classList.remove("in-detail");
    for (const s of slashMenus) s.close();
  }

  function setTab(id) {
    tab = id; detailId = null; dlg.classList.remove("in-detail");
    for (const b of tabs.children) {
      const on = b.dataset.tab === id;
      b.setAttribute("aria-selected", String(on)); b.tabIndex = on ? 0 : -1;
    }
    const sel = tabs.querySelector(`[data-tab="${id}"]`);     // a narrow screen scrolls the tabs: keep the chosen one in view
    tabs.scrollTo({ left: Math.max(0, sel.offsetLeft - (tabs.clientWidth - sel.offsetWidth) / 2), behavior: "instant" });
    tabs._atEnd();
    body.scrollTop = 0;
    ({ yours: renderYours, apps: renderApps, skills: renderSkills, plugins: renderPlugins, custom: renderCustom })[id]();
  }

  // re-rendering keeps keyboard focus on the same control (data-fk names it)
  function keepFocus(render) {
    const key = document.activeElement?.closest?.(".cx [data-fk]")?.dataset.fk || (document.activeElement === document.body ? pendingFk : null);
    pendingFk = null;
    const top = body.scrollTop;
    render();
    body.scrollTop = top;
    if (key) body.querySelector(`[data-fk="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
  }
  const busyForm = () => [...body.querySelectorAll(".cx-form input, .cx-form textarea")].some((i) => i.value);

  function avatar(icon_p, name, cls = "cx-ico") {
    const box = el("span", cls);
    const letter = () => { box.textContent = (name || "?").trim().charAt(0).toUpperCase(); box.classList.add("letter"); };
    if (icon_p && icon_p.startsWith("/api/img?")) {
      const im = new Image(); im.alt = ""; im.src = icon_p + "&w=64"; im.onerror = () => { im.remove(); letter(); };
      box.append(im);
    } else letter();
    return box;
  }
  function glyph(svg, cls = "cx-ico glyph") { const g = el("span", cls); g.innerHTML = svg; return g; }

  function button(cls, text, fn) {
    const b = el("button", cls, text); b.type = "button";
    b.onclick = async () => {
      if (b.disabled) return;
      if (document.activeElement === b && b.dataset.fk) pendingFk = b.dataset.fk;
      b.disabled = true; const was = b.textContent;
      try { await fn(b); } catch (e) { toast(e.message || "Request failed. Try again.", { error: true, ms: 6000 }); }
      finally { if (b.isConnected) { b.disabled = b.textContent === "Added"; if (b.textContent === "…") b.textContent = was; } }
    };
    return b;
  }

  function sw(checked, label, onChange, fk) {
    const i = el("input"); i.type = "checkbox"; i.className = "switch"; i.checked = checked;
    i.setAttribute("role", "switch"); i.setAttribute("aria-label", label);
    if (fk) i.dataset.fk = fk;
    i.onchange = async () => { if (document.activeElement === i && fk) pendingFk = fk; i.disabled = true; try { await onChange(i.checked); } catch (e) { i.checked = !i.checked; toast(e.message, { error: true }); } finally { i.disabled = false; } };
    return i;
  }

  function searchBox(placeholder, onSearch, initial = "") {
    const wrap = el("label", "cx-search");
    wrap.innerHTML = ICON.search;
    const inp = el("input"); inp.type = "search"; inp.placeholder = placeholder; inp.value = initial; inp.autocomplete = "off";
    inp.setAttribute("aria-label", placeholder);
    let t = 0;
    inp.oninput = () => { clearTimeout(t); t = setTimeout(() => onSearch(inp.value.trim()), 300); };
    wrap.append(inp);
    setTimeout(() => { if (!tabByKey && !matchMedia("(pointer: coarse)").matches) inp.focus(); });
    return wrap;
  }

  const statusText = (s) => !s.enabled ? "Off"
    : s.status === "ok" ? `${s.tools.length} tool${s.tools.length === 1 ? "" : "s"}${s.prompts.length ? ` · ${s.prompts.length} prompt${s.prompts.length === 1 ? "" : "s"}` : ""}`
    : s.status === "needs_auth" ? (s.error || "Needs sign-in") : s.status === "error" ? (s.error || "Couldn't connect") : "Checking…";

  // the state at the end of a row: connected, needs you, off, or still checking
  function stateTag(s) {
    if (!s.enabled) return el("span", "cx-state", "Off");
    if (s.status === "ok") return el("span", "tag ok cx-tag", "Connected");
    if (s.status === "needs_auth") return el("span", "tag signal cx-tag", s.auth === "oauth" ? "Needs sign-in" : "Needs a key");
    if (s.status === "error") return el("span", "tag danger cx-tag", "Couldn't connect");
    return el("span", "cx-state", "Checking…");
  }

  function rowText(title, sub, warn = false) {
    const t = el("div", "cx-text");
    // the whole name and line on hover, where a wide screen cuts them short (a phone wraps them)
    const name = el("span", "cx-title", title); name.title = title;
    t.append(name);
    if (sub) { const m = el("span", "cx-meta" + (warn ? " warn " + (warn === true ? "signal" : warn) : ""), sub); m.title = sub; t.append(m); }
    return t;
  }
  function heading(text, count) {
    const h = el("h3", "cx-h", text);
    if (count != null) h.append(el("span", "cx-count", String(count)));
    return h;
  }
  function empty(title, text, actions = []) {
    const e = el("div", "cx-empty");
    if (title) e.append(el("p", "cx-empty-title", title));
    if (text) e.append(el("p", "cx-empty-text", text));
    if (actions.length) { const row = el("div", "btn-row"); row.append(...actions); e.append(row); }
    return e;
  }
  const loadingLine = () => el("p", "cx-loading", "Loading…");

  // ------------------------------------------------------------ Yours
  function renderYours() {
    if (tab !== "yours" || detailId) return;
    const frag = [];
    if (!loaded) { body.replaceChildren(loadingLine()); return; }
    if (!data.servers.length && !data.skills.some((k) => !k.builtin) && !data.plugins.length) {   // built-in skills are always there
      body.replaceChildren(empty("Nothing connected yet",
        "Add an app like Notion or Linear, or a skill like PDF, and Shiel can use it in any chat.",
        [button("btn-primary", "Browse apps", () => setTab("apps")), button("btn-quiet", "Browse skills", () => setTab("skills"))]));
      return;
    }
    if (data.servers.length) {
      frag.push(heading("Apps", data.servers.length));
      const list = el("div", "cx-list");
      for (const s of data.servers) list.append(serverRow(s));
      frag.push(list);
    }
    const skills = data.skills.filter((k) => k.kind === "skill"), cmds = data.skills.filter((k) => k.kind === "command");
    if (skills.length) {
      frag.push(heading("Skills", skills.length));
      const list = el("div", "cx-list");
      for (const k of skills) list.append(skillRow(k));
      frag.push(list);
    }
    if (cmds.length) {
      frag.push(heading("Commands", cmds.length));
      const list = el("div", "cx-list");
      for (const k of cmds) list.append(skillRow(k));
      frag.push(list);
    }
    if (data.plugins.length) {
      frag.push(heading("Plugins", data.plugins.length));
      const list = el("div", "cx-list");
      for (const p of data.plugins) {
        const row = el("div", "cx-row");
        row.append(glyph(ICON.box), rowText(p.name, [p.skills.length && `${p.skills.length} skill${p.skills.length === 1 ? "" : "s"} and commands`,
          p.servers.length && `${p.servers.length} app${p.servers.length === 1 ? "" : "s"}`].filter(Boolean).join(" · ") || "Installed"));
        const rm = button("btn-quiet small", "Remove", async () => {
          if (!await Dialog.confirm(`Remove the ${p.name} plugin and everything it added?`, { ok: "Remove", danger: true })) return;
          await req("DELETE", `/api/connectors/plugins/${encodeURIComponent(p.id)}`);
          await load(); toast(`Removed ${p.name}.`);
        });
        rm.setAttribute("aria-label", `Remove the ${p.name} plugin`); rm.dataset.fk = `rmp-${p.id}`;
        row.append(rm);
        list.append(row);
      }
      frag.push(list);
    }
    frag.push(el("p", "cx-foot", "Type / in the message box to use a skill or app for a single message."));
    body.replaceChildren(...frag);
  }

  function serverRow(s) {
    const row = el("div", "cx-row cx-item is-link");
    const warn = needsYou(s);
    const more = el("button", "icon-btn cx-more"); more.type = "button"; more.innerHTML = ICON.chev;
    more.setAttribute("aria-label", `Details for ${s.title}`); more.dataset.tooltip = "Details"; more.dataset.fk = `more-${s.id}`;
    more.onclick = () => showDetail(s.id);
    const meta = [`/${s.id}`, !s.enabled ? s.description : s.status === "ok" ? statusText(s) : warn ? s.error : s.description].filter(Boolean).join(" · ");
    const canSignIn = s.enabled && s.status === "needs_auth" && s.auth === "oauth";
    row.append(avatar(s.icon_p, s.title), rowText(s.title, meta, warn && (s.status === "error" ? "danger" : "signal")));
    if (!canSignIn) row.append(stateTag(s));          // a Sign in button says it already
    if (canSignIn) {
      const si = button("btn-primary small", "Sign in", () => signIn(s.id)); si.dataset.fk = `signin-${s.id}`;
      row.append(si);
    }
    row.append(sw(s.enabled, `Use ${s.title}`, async (v) => { await req("PUT", `/api/connectors/servers/${s.id}`, { enabled: v }); await load(); }, `sw-${s.id}`), more);
    // the whole row opens the details; its own controls keep their jobs
    row.onclick = (e) => { if (!e.target.closest("button, input, a, label")) showDetail(s.id); };
    return row;
  }

  function skillRow(k) {
    const row = el("div", "cx-row");
    const src = k.source?.repo ? `from ${k.source.repo}` : k.source?.distilled ? "saved from a chat" : k.source?.pasted ? "added manually" : "";
    row.append(glyph(k.kind === "command" ? ICON.cmd : ICON.book), rowText(`/${k.name}`, [k.description, src].filter(Boolean).join(" · ")));
    // Built-in skills ship with Shiel: always on, so no switch and no Remove
    if (k.builtin) row.append(el("span", "cx-state", "Built in"));
    else {
      if (!k.enabled) row.append(el("span", "cx-state", "Off"));
      row.append(sw(k.enabled, `Use ${k.name}`, async (v) => { await req("PUT", `/api/connectors/skills/${k.id}`, { enabled: v }); await load(); }, `swk-${k.id}`));
    }
    if (k.kind === "skill") {
      // a .zip of the skill's folder, to unzip into ~/.claude/skills (or another app's skills folder)
      const ex = el("button", "icon-btn cx-export"); ex.type = "button"; ex.innerHTML = ICON.down;
      ex.setAttribute("aria-label", `Export ${k.name}`); ex.dataset.tooltip = "Export";
      ex.dataset.fk = `exk-${k.id}`;
      ex.onclick = async () => {
        if (ex.disabled) return;
        ex.disabled = true;
        try { await exportSkill(k); } catch (e) { toast(e.message || "Couldn't export this skill.", { error: true, ms: 6000 }); }
        finally { ex.disabled = false; }
      };
      row.append(ex);
    }
    const rm = el("button", "icon-btn cx-rm"); rm.type = "button"; rm.innerHTML = ICON.x; rm.setAttribute("aria-label", `Remove ${k.name}`); rm.dataset.tooltip = "Remove";
    rm.dataset.fk = `rmk-${k.id}`;
    rm.onclick = async () => {
      if (!await Dialog.confirm(`Remove ${k.name}?`, { ok: "Remove", danger: true })) return;
      try { await req("DELETE", `/api/connectors/skills/${k.id}`); await load(); } catch (e) { toast(e.message, { error: true }); }
    };
    if (!k.builtin) row.append(rm);
    return row;
  }

  async function exportSkill(k) {
    let r;
    try { r = await fetch(`/api/connectors/skills/${encodeURIComponent(k.id)}/export`, { cache: "no-store", redirect: "manual" }); }
    catch { throw new Error("Couldn't reach the server. Check your connection and try again."); }
    if (!r.ok) {
      let msg = null;
      try { msg = (await r.json()).error; } catch {}
      throw new Error(msg || (r.type === "opaqueredirect" ? "You've been signed out." : "Couldn't export this skill."));
    }
    const url = URL.createObjectURL(await r.blob());
    const a = el("a"); a.href = url; a.download = `${k.name}.zip`; a.hidden = true;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    toast(`Downloaded ${k.name}.zip. To use it in Claude Code, unzip it into ~/.claude/skills.`, { ms: 6000 });
  }

  // ------------------------------------------------------------ an app's details
  function showDetail(id) {
    if (!serverById(id)) return;
    if (tab !== "yours") setTab("yours");
    detailId = id; dlg.classList.add("in-detail");
    renderDetail();
    body.scrollTop = 0;
    body.querySelector(".cx-back")?.focus({ preventScroll: true });
  }
  function backToList() {
    const id = detailId;
    setTab("yours");
    body.querySelector(`[data-fk="more-${CSS.escape(id || "")}"]`)?.focus();
  }

  function section(title, count, ...children) {
    const sec = el("section", "cx-sec");
    const h = el("h3", "heading", title);
    if (count != null) { h.append(" "); h.append(el("span", "dim", String(count))); }
    sec.append(h, ...children.filter(Boolean));
    return sec;
  }

  function warnBlock(text, danger = false) {
    const w = el("div", "warn cx-warn" + (danger ? " danger" : ""));
    w.innerHTML = ICON.warn;
    w.append(el("p", null, text));
    return w;
  }

  function renderDetail() {
    const s = serverById(detailId);
    if (!s) { backToList(); return; }
    const d = el("div", "cx-detail");
    const back = el("button", "btn-quiet small cx-back"); back.type = "button"; back.dataset.fk = "back";
    back.innerHTML = ICON.back; back.append("Installed");
    back.setAttribute("aria-label", "Back to installed connectors");
    back.onclick = backToList;

    // who it is, how it is, what you can do
    const ident = el("div", "cx-ident");
    const it = el("div", "cx-ident-text");
    const name = el("h3", "title cx-name", s.title);
    it.append(name);
    if (s.description) it.append(el("p", "cx-desc", s.description));
    const status = el("p", "cx-status");
    status.append(stateTag(s));
    if (s.enabled && s.status === "ok") status.append(el("span", null, statusText(s)));
    status.append(el("span", "mono", `/${s.id}`));
    it.append(status);
    ident.append(avatar(s.icon_p, s.title, "cx-ico big"), it);

    const acts = el("div", "btn-row cx-acts");
    if (s.auth === "oauth" && s.status === "needs_auth") acts.append(button("btn-primary", "Sign in", () => signIn(s.id)));
    acts.append(button(acts.childElementCount ? "btn-quiet" : "btn", "Check again", async (b) => {
      b.textContent = "…";
      const r = await req("POST", `/api/connectors/servers/${s.id}/refresh`, {});
      await load();
      toast(r.status === "ok" ? `${r.title} is connected.` : `${r.title}: ${r.error || "couldn't connect"}`, { error: r.status !== "ok" });
    }));
    if (s.auth === "oauth" && s.signed_in) acts.append(button("btn-quiet", "Sign out", async () => { await req("POST", `/api/connectors/servers/${s.id}/signout`, {}); await load(); }));
    for (const b of acts.children) b.dataset.fk = "act-" + b.textContent;
    const on = el("label", "switch-row cx-on");
    on.append(el("span", "cx-on-text", "Use in chats"),
      sw(s.enabled, `Use ${s.title}`, async (v) => { await req("PUT", `/api/connectors/servers/${s.id}`, { enabled: v }); await load(); }, "sw-detail"));
    const bar = el("div", "cx-actbar"); bar.append(acts, on);

    d.append(back, ident, bar);
    if (needsYou(s)) d.append(warnBlock(s.error || statusText(s), s.status === "error"));
    if (s.status === "needs_auth" && (s.headers.length || s.needs.length)) d.append(section("Key", null, headerForm(s)));

    if (s.tools.length) {
      const list = el("div", "cx-tools");
      for (const t of s.tools) {
        const r = el("div", "cx-tool");
        const tx = el("div", "cx-text");
        tx.append(el("span", "cx-tool-name", t.name));
        if (t.description) tx.append(el("span", "cx-meta", t.description));
        r.append(tx, policyControl(s, t));
        list.append(r);
      }
      d.append(section("Tools", s.tools.length,
        el("p", "cx-hint", "Always allow runs a tool automatically. Ask requires your approval in chat. Never hides the tool from Shiel."), list));
    }
    if (s.prompts.length) {
      const list = el("div", "cx-tools");
      for (const p of s.prompts) {
        const r = el("div", "cx-tool");
        const tx = el("div", "cx-text");
        tx.append(el("span", "cx-tool-name", `/${s.id}:${p.name}`));
        if (p.description) tx.append(el("span", "cx-meta", p.description));
        r.append(tx); list.append(r);
      }
      d.append(section("Prompts", s.prompts.length, list));
    }

    // where it lives and how it signs in
    const conn = section("Connection", null);
    const where = s.url || (s.stdio ? [s.stdio.command, ...(s.stdio.args || [])].join(" ") : "");
    if (where) conn.append(copyRow(where, s.url ? "Copy address" : "Copy command"));
    const how = s.auth === "oauth" ? (s.signed_in ? "Signs in with OAuth. Connected." : "Signs in with OAuth.")
      : s.auth === "headers" ? `Authenticates with header: ${s.headers.join(", ") || "Authorization"}.`
      : s.auth === "stdio" ? "Runs locally on this server."
      : "No authentication required.";
    conn.append(el("p", "cx-hint", how + (s.plugin ? ` Added by the ${s.plugin.split(":").pop()} plugin.` : "")));
    if (s.url && !(s.status === "needs_auth" && (s.headers.length || s.needs.length))) {
      const keyed = s.headers.length > 0;
      const kb = button("btn small", keyed ? "Change key" : "Use a key instead", () => {
        if (!conn.querySelector(".cx-form")) { const f = headerForm(s, keyed, () => { f.remove(); kb.hidden = false; kb.focus(); }); conn.append(f); }
        kb.hidden = true;
        conn.querySelector(".cx-form input")?.focus();
      });
      kb.dataset.fk = "key";
      conn.append(kb);
    }
    d.append(conn);

    const danger = section("Remove", null, el("p", "cx-hint", `Shiel stops using ${s.title} and its sign-in is deleted.`));
    const rm = button("btn-danger", `Remove ${s.title}`, async () => {
      if (!await Dialog.confirm(`Remove ${s.title}? Its sign-in is deleted too.`, { ok: "Remove", danger: true })) return;
      await req("DELETE", `/api/connectors/servers/${s.id}`); detailId = null; await load(); toast(`Removed ${s.title}.`);
      setTab("yours");
    });
    danger.append(rm);
    danger.classList.add("cx-danger");
    d.append(danger);
    body.replaceChildren(d);
  }

  // When Shiel may use a tool: Ask / Always allow / Never (auto / ask / off on the server)
  function policyControl(s, t) {
    const seg = el("div", "segmented cx-policy");
    seg.setAttribute("role", "radiogroup"); seg.setAttribute("aria-label", `When Shiel uses ${t.name}`);
    const opts = [["ask", "Ask"], ["auto", "Always allow"], ["off", "Never"]];
    const paint = () => { for (const b of seg.children) { const on = b.dataset.v === t.policy; b.setAttribute("aria-checked", String(on)); b.classList.toggle("on", on); b.tabIndex = on ? 0 : -1; } };
    const set = async (v) => {
      if (v === t.policy) return;
      const was = t.policy; t.policy = v; paint();
      try { await req("PUT", `/api/connectors/servers/${s.id}`, { policy: { [t.name]: v } }); }
      catch (e) { t.policy = was; paint(); toast(e.message, { error: true }); }
    };
    for (const [v, label] of opts) {
      const b = el("button", null, label); b.type = "button"; b.dataset.v = v; b.setAttribute("role", "radio");
      b.dataset.fk = `pol-${t.name}-${v}`;
      b.onclick = () => set(v);
      seg.append(b);
    }
    seg.addEventListener("keydown", (e) => {
      const i = opts.findIndex(([v]) => v === t.policy);
      const to = e.key === "ArrowRight" || e.key === "ArrowDown" ? i + 1 : e.key === "ArrowLeft" || e.key === "ArrowUp" ? i - 1 : null;
      if (to === null) return;
      e.preventDefault();
      const v = opts[(to + opts.length) % opts.length][0];
      set(v); seg.querySelector(`[data-v="${v}"]`).focus();
    });
    paint();
    return seg;
  }

  function copyRow(text, label) {
    const row = el("div", "copy-row cx-copy");
    const v = el("code", "copy-value", text);
    const b = el("button", "icon-btn"); b.type = "button"; b.innerHTML = ICON.copy; b.setAttribute("aria-label", label); b.dataset.tooltip = "Copy";
    b.onclick = async () => {
      try { await navigator.clipboard.writeText(text); }
      catch { const ta = el("textarea"); ta.value = text; document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove(); }
      b.innerHTML = ICON.check; setTimeout(() => { b.innerHTML = ICON.copy; }, 1400);
    };
    row.append(v, b);
    return row;
  }

  // ------------------------------------------------------------ forms
  // One column of shared fields: label, hint, input, and what to fix right under it.
  function input(label, type, placeholder, required = false, hint = "") {
    const lab = el("label", "field cx-field");
    lab.append(el("span", "field-label", label));
    if (hint) lab.append(el("span", "field-hint", hint));
    const i = type === "textarea" ? el("textarea", "cx-textarea") : el("input");
    if (type !== "textarea") i.type = type;
    i.placeholder = placeholder || ""; i.required = required; i.autocomplete = "off";
    if (type === "url") i.inputMode = "url";
    const err = el("span", "cx-err"); err.id = `cxErr${++uid}`; err.hidden = true;
    i.setAttribute("aria-describedby", err.id);
    i.addEventListener("input", () => clearError({ label: lab, input: i, err }));
    lab.append(i, err);
    return { label: lab, input: i, err };
  }
  function fieldError(fd, msg) {
    fd.label.classList.add("error"); fd.err.textContent = msg; fd.err.hidden = false; fd.input.setAttribute("aria-invalid", "true");
  }
  function clearError(fd) {
    if (fd.err.hidden) return;
    fd.label.classList.remove("error"); fd.err.hidden = true; fd.input.removeAttribute("aria-invalid");
  }
  // [field, message-if-wrong-or-null] pairs: marks every wrong one, focuses the first; true when all are fine
  function validate(checks) {
    let first = null;
    for (const [fd, msg] of checks) { if (msg) { fieldError(fd, msg); first = first || fd; } else clearError(fd); }
    first?.input.focus();
    return !first;
  }
  function formError(form, msg) {
    let p = form.querySelector(".cx-form-err");
    if (!msg) { p?.remove(); return; }
    if (!p) {
      p = el("p", "cx-form-err"); p.setAttribute("role", "alert");
      const acts = form.querySelector(".cx-form-acts");
      if (acts) acts.before(p); else form.append(p);
    }
    p.textContent = msg;
  }
  function actions(primary, cancel) {
    const row = el("div", "btn-row cx-form-acts");
    if (cancel) row.append(cancel);
    row.append(primary);
    return row;
  }
  const isUrl = (v) => /^https?:\/\/[^\s/]+\.[^\s]*/i.test(v) || /^https?:\/\/(localhost|[\d.]+|\[[\da-f:]+\])(:\d+)?(\/|$)/i.test(v);

  // A key or token for a server that doesn't sign in with OAuth (or one a plugin left blank).
  function headerForm(s, change = false, onCancel = null) {
    const f = el("form", "cx-form"); f.noValidate = true;
    const names = s.needs.length ? s.needs : s.headers.length ? s.headers : ["Authorization"];
    f.append(el("p", "cx-hint", change ? "Replace the key this app uses." : "This app needs a key or token. It is kept on the server and never shown again."));
    const fields = names.map((n) => {
      const fd = input(n === "Authorization" ? "Token (sent as “Bearer …”)" : n, "password", "", true);
      fd.input.dataset.name = n; f.append(fd.label); return fd;
    });
    const go = el("button", "btn-primary", "Save"); go.type = "submit";
    let cancel = null;
    if (onCancel) { cancel = el("button", "btn-quiet", "Cancel"); cancel.type = "button"; cancel.onclick = onCancel; }
    f.append(actions(go, cancel));
    f.onsubmit = async (e) => {
      e.preventDefault();
      formError(f, "");
      if (!validate(fields.map((fd) => [fd, fd.input.value.trim() ? null : `Enter the ${fd.input.dataset.name === "Authorization" ? "token" : fd.input.dataset.name}.`]))) return;
      go.disabled = true;
      try {
        const headers = {};
        for (const { input: i } of fields) headers[i.dataset.name] = i.dataset.name === "Authorization" && !/^\w+\s/.test(i.value.trim()) ? `Bearer ${i.value.trim()}` : i.value.trim();
        const r = await req("PUT", `/api/connectors/servers/${s.id}`, { headers });
        for (const { input: i } of fields) i.value = "";
        await load();
        toast(r.status === "ok" ? `${r.title} is connected.` : `${r.title}: ${r.error}`, { error: r.status !== "ok" });
      } catch (err) { formError(f, err.message || "Request failed. Try again."); }
      finally { go.disabled = false; }
    };
    return f;
  }

  // ------------------------------------------------------------ OAuth sign-in
  // No popup window: the provider's own consent page replaces this one (it can't be typed into from
  // here), and /oauth-done.html brings the person straight back to the Connectors panel.
  async function signIn(id) {
    const { url } = await req("POST", `/api/connectors/servers/${id}/auth`, {});
    try { sessionStorage.setItem("shiel.cx.auth", id); } catch {}
    location.assign(url);
  }
  // back from a sign-in that happened in this window: say how it went
  function finishReturn() {
    const q = new URLSearchParams(location.search);
    if (!q.has("cx_auth")) return;
    // cx_error comes from the URL, so show it only as a short quoted detail under fixed copy, never as Shiel's own words
    const detail = String(q.get("cx_error") || "").replace(/\s+/g, " ").trim();
    const error = detail && detail.length <= 140 && !/https?:|www\.|\w\.(com|net|org|io|dev|app|co|xyz|ru|cn)\b|[<>]/i.test(detail) ? detail : "";
    const ok = q.get("cx_auth") === "ok", id = (q.get("cx_id") || "").slice(0, 64);
    history.replaceState(null, "", location.pathname + location.hash);
    load().then(() => {
      const s = serverById(id);
      if (ok) toast(`${s?.title || "The app"} is connected.`);
      else toast(error ? `The sign-in didn't finish. The provider said: "${error}"` : "The sign-in didn't finish.", { error: true, ms: 7000 });
      if (shown) { if (detailId && detailId === id) renderDetail(); else setTab("yours"); }
    });
  }
  setTimeout(finishReturn, 0);

  // ------------------------------------------------------------ Apps directory
  let appsQuery = "";
  function renderApps() {
    const top = el("div", "cx-top");
    const results = el("div", "cx-results");
    top.append(searchBox("Search apps and tools", (q) => { appsQuery = q; fill(); }, appsQuery));
    body.replaceChildren(top, results);
    async function fill() {
      results.replaceChildren(loadingLine());
      let d;
      try { d = await req("GET", `/api/connectors/directory/mcp?q=${encodeURIComponent(appsQuery)}`); }
      catch (e) { results.replaceChildren(empty(null, e.message, [button("btn", "Try again", fill)])); return; }
      if (tab !== "apps") return;
      const out = [];
      if (d.featured.length) {
        out.push(heading("Popular apps"));
        const grid = el("div", "cx-grid");
        for (const f of d.featured) grid.append(appCard(f));
        out.push(grid);
      }
      if (appsQuery) {
        out.push(heading("More apps and tools"), el("p", "cx-hint cx-src", "From the official MCP Registry, a public list of app servers."));
        if (d.error) out.push(empty(null, d.error));
        else if (!d.results.length) out.push(empty(null, "Nothing found. Try different search terms, or add a server by URL under Custom.",
          [button("btn", "Add custom", () => setTab("custom"))]));
        const list = el("div", "cx-list");
        for (const r of d.results) list.append(appCard(r, true));
        if (d.results.length) out.push(list);
      } else out.push(el("p", "cx-foot", "Search to find thousands more apps and tools (from the official MCP Registry)."));
      results.replaceChildren(...out);
    }
    fill();
  }

  function appCard(f, row = false) {
    const card = el("div", row ? "cx-row cx-dir" : "cx-card");
    const text = el("div", "cx-text");
    text.append(el("span", "cx-title", f.title));
    if (f.description) text.append(el("span", "cx-meta" + (row ? "" : " clamp"), f.description));
    const tag = f.auth === "oauth" ? "Sign in" : f.auth === "token" ? "API key" : f.auth === "stdio" ? "Runs locally" : f.auth === "none" ? "No sign-in" : "";
    const foot = el("div", "cx-card-foot");
    if (tag) foot.append(el("span", "tag cx-kind", tag));
    const add = button(f.added ? "btn-quiet small" : "btn-primary small", f.added ? "Added" : "Connect", (b) => connect(f, card, b));
    add.setAttribute("aria-label", f.added ? `${f.title} is added` : `Connect ${f.title}`);
    if (f.added) add.disabled = true;
    foot.append(add);
    if (row) card.append(avatar(f.icon_p, f.title), text, foot);
    else { const head = el("div", "cx-card-head"); head.append(avatar(f.icon_p, f.title), text); card.append(head, foot); }
    return card;
  }

  async function connect(f, card, b) {
    const needsHeaders = (f.headers || []).filter((h) => h.required || h.secret);
    if (f.auth === "token" || needsHeaders.length || (f.stdio && (f.env || []).some((v) => v.required))) {
      if (card.querySelector(".cx-form")) { card.querySelector(".cx-form input")?.focus(); return; }
      card.classList.add("has-form");
      card.append(connectForm(f, card, b));
      card.querySelector(".cx-form input")?.focus();
      return;
    }
    await add(f, {}, b);
  }

  async function add(f, extra, b) {
    if (b) b.textContent = "…";
    const body = f.stdio ? { stdio: { ...f.stdio, env: extra.env || {} }, title: f.title, ref: `registry:${f.id}`, site: f.site }
      : { url: f.url, title: f.title, transport: f.transport, site: f.site, description: f.description,
          ref: f.source === "featured" ? `featured:${f.id}` : `registry:${f.id}`, headers: extra.headers || {} };
    const s = await req("POST", "/api/connectors/servers", body);
    await load();
    if (b) { b.textContent = "Added"; b.className = "btn-quiet small"; }
    if (s.status === "needs_auth" && s.auth === "oauth") {
      toast(`Taking you to ${s.title} to sign in…`);
      await signIn(s.id);
    } else if (s.status === "ok") toast(`${s.title} is connected: ${s.tools.length} tools.`);
    else toast(`${s.title}: ${s.error || "couldn't connect"}`, { error: true, ms: 7000 });
    setTimeout(() => { if (shown && tab !== "yours") showDetail(s.id); }, 400);
  }

  function connectForm(f, card, addBtn) {
    const form = el("form", "cx-form"); form.noValidate = true;
    const fields = [];
    if (f.stdio) {
      for (const v of f.env || []) fields.push({ kind: "env", name: v.name, label: v.name, hint: v.description, secret: v.secret, required: v.required });
    } else if ((f.headers || []).length) {
      for (const h of f.headers) {
        if (!h.required && !h.secret) continue;
        fields.push({ kind: "header", name: h.name, label: h.description || h.name, template: h.value, secret: true, required: h.required });
      }
    } else fields.push({ kind: "header", name: "Authorization", label: "Token", hint: f.token_hint, template: "Bearer {token}", secret: true, required: true });
    for (const fd of fields) {
      fd.fd = input(fd.label, fd.secret ? "password" : "text", "", !!fd.required, fd.hint || "");
      fd.input = fd.fd.input;
      form.append(fd.fd.label);
    }
    const go = el("button", "btn-primary", "Connect"); go.type = "submit";
    const cancel = el("button", "btn-quiet", "Cancel"); cancel.type = "button";
    cancel.onclick = () => { form.remove(); card.classList.remove("has-form"); addBtn?.focus(); };
    form.append(actions(go, cancel));
    form.onsubmit = async (e) => {
      e.preventDefault();
      formError(form, "");
      if (!validate(fields.map((fd) => [fd.fd, fd.required && !fd.input.value.trim() ? `Enter the ${fd.kind === "env" ? fd.name : fd.label.toLowerCase() === "token" ? "token" : fd.name}.` : null]))) return;
      go.disabled = true;
      const headers = {}, env = {};
      for (const fd of fields) {
        const v = fd.input.value.trim();
        if (!v) continue;
        if (fd.kind === "env") env[fd.name] = v;
        else headers[fd.name] = fd.template && /\{[^}]+\}/.test(fd.template) ? fd.template.replace(/\{[^}]+\}/, v)
          : fd.name === "Authorization" && !/^\w+\s/.test(v) ? `Bearer ${v}` : v;
      }
      try { await add(f, { headers, env }, card.querySelector(".cx-card-foot .btn-primary")); form.remove(); card.classList.remove("has-form"); }
      catch (err) { formError(form, err.message || "That didn't work."); }
      finally { go.disabled = false; }
    };
    return form;
  }

  // ------------------------------------------------------------ Skills directory
  let skillsQuery = "";
  function renderSkills() {
    const top = el("div", "cx-top");
    const results = el("div", "cx-results");
    top.append(searchBox("Search skills on skills.sh", (q) => { skillsQuery = q; fill(); }, skillsQuery));
    body.replaceChildren(top, results);
    async function fill() {
      results.replaceChildren(loadingLine());
      let d;
      try { d = await req("GET", `/api/connectors/directory/skills?q=${encodeURIComponent(skillsQuery)}`); }
      catch (e) { results.replaceChildren(empty(null, e.message, [button("btn", "Try again", fill)])); return; }
      if (tab !== "skills") return;
      const out = [heading(skillsQuery ? "From skills.sh" : "Featured skills from Anthropic")];
      if (!d.results.length) out.push(empty(null, "No skills found. Try different search terms.", [button("btn", "Add custom", () => setTab("custom"))]));
      const list = el("div", "cx-list");
      for (const r of d.results) {
        const row = el("div", "cx-row cx-dir");
        const meta = [r.description, r.source, r.installs ? `${fmtN(r.installs)} installs` : ""].filter(Boolean).join(" · ");
        const b = button(r.added ? "btn-quiet small" : "btn-primary small", r.added ? "Added" : "Add", async (btn) => {
          btn.textContent = "…";
          const k = await req("POST", "/api/connectors/skills", { source: r.source, skill: r.skill });
          btn.textContent = "Added"; btn.className = "btn-quiet small"; r.added = true;
          await load(); toast(`Added /${k.name}.`);
        });
        b.setAttribute("aria-label", r.added ? `${r.name} is added` : `Add ${r.name}`);
        if (r.added) b.disabled = true;
        row.append(glyph(ICON.book), rowText(r.name, meta), b);
        list.append(row);
      }
      if (d.results.length) out.push(list);
      out.push(el("p", "cx-foot", "In Chat mode, Shiel follows a skill's instructions without executing bundled scripts."));
      results.replaceChildren(...out);
    }
    fill();
  }

  // ------------------------------------------------------------ Plugins directory
  let pluginsQuery = "";
  function renderPlugins() {
    const top = el("div", "cx-top");
    const results = el("div", "cx-results");
    top.append(searchBox("Search Claude plugin directories", (q) => { pluginsQuery = q; fill(); }, pluginsQuery));
    body.replaceChildren(top, results);
    async function fill() {
      results.replaceChildren(loadingLine());
      let d;
      try { d = await req("GET", `/api/connectors/directory/plugins?q=${encodeURIComponent(pluginsQuery)}`); }
      catch (e) { results.replaceChildren(empty(null, e.message, [button("btn", "Try again", fill)])); return; }
      if (tab !== "plugins") return;
      const out = [el("p", "cx-hint cx-lead", "Plugins bundle skills, commands, and apps. Agents and hooks only work in Claude Code, so they're skipped.")];
      const list = el("div", "cx-list");
      for (const p of d.results.slice(0, 120)) {
        const row = el("div", "cx-row cx-dir");
        const meta = [p.description, p.author && `by ${p.author}`].filter(Boolean).join(" · ");
        const b = button(p.added || !p.installable ? "btn-quiet small" : "btn-primary small", p.added ? "Added" : p.installable ? "Add" : "Not on GitHub", async (btn) => {
          btn.textContent = "…";
          const r = await req("POST", "/api/connectors/plugins", { marketplace: p.marketplace, name: p.name });
          btn.textContent = "Added"; btn.className = "btn-quiet small"; p.added = true;
          await load();
          const parts = [r.skills.length && `${r.skills.length} skill${r.skills.length === 1 ? "" : "s"} or commands`, r.servers.length && `${r.servers.length} app${r.servers.length === 1 ? "" : "s"}`].filter(Boolean).join(" and ");
          toast(`Added ${p.name}: ${parts}.` + (r.skipped.length ? ` Skipped: ${r.skipped.join("; ")}` : ""), { ms: r.skipped.length ? 9000 : 4000 });
          const waiting = r.servers.map(serverById).find((s) => s && s.status === "needs_auth");
          if (waiting) { showDetail(waiting.id); if (waiting.auth === "oauth") signIn(waiting.id).catch((e) => toast(e.message, { error: true })); }
        });
        b.setAttribute("aria-label", p.added ? `${p.name} is added` : p.installable ? `Add ${p.name}` : `${p.name} is not on GitHub`);
        if (p.added || !p.installable) b.disabled = true;
        row.append(glyph(ICON.box), rowText(p.name, meta));
        if (p.category) row.append(el("span", "tag cx-kind", p.category));
        row.append(b);
        list.append(row);
      }
      if (!d.results.length) out.push(empty(null, "No plugins found."));
      else out.push(list);
      results.replaceChildren(...out);
    }
    fill();
  }

  // ------------------------------------------------------------ Add your own
  function renderCustom() {
    const out = [];
    // a remote MCP server
    {
      const f = el("form", "cx-form"); f.noValidate = true;
      const url = input("Server address", "url", "https://example.com/mcp", true);
      const name = input("Name (optional)", "text", "");
      const hn = input("Header (optional)", "text", "Authorization");
      const hv = input("Header value", "password", "Bearer …");
      const pair = el("div", "cx-pair"); pair.append(hn.label, hv.label);
      const go = el("button", "btn-primary", "Connect"); go.type = "submit";
      f.append(url.label, name.label, pair, actions(go));
      f.onsubmit = async (e) => {
        e.preventDefault();
        formError(f, "");
        const u = url.input.value.trim();
        if (!validate([[url, !u ? "Enter the server's address." : !isUrl(u) ? "Enter a full address, starting with https://" : null]])) return;
        go.disabled = true;
        try {
          const headers = hv.input.value.trim() ? { [hn.input.value.trim() || "Authorization"]: hv.input.value.trim() } : {};
          await add({ url: u, title: name.input.value.trim(), source: "custom", id: "custom" }, { headers }, null);
          f.reset();
        } catch (err) { formError(f, err.message || "Request failed. Try again."); }
        finally { go.disabled = false; }
      };
      out.push(customSection("Remote MCP server", "URL of a remote MCP server (Streamable HTTP or SSE). Servers that use OAuth take you to their sign-in page, then bring you back here.", f));
    }
    // a skill
    {
      const f = el("form", "cx-form"); f.noValidate = true;
      const link = input("GitHub link", "url", "https://github.com/owner/repo/tree/main/skills/name");
      const ta = input("…or paste SKILL.md", "textarea", "---\nname: my-skill\ndescription: When to use it\n---\nInstructions…");
      ta.input.rows = 6;
      const go = el("button", "btn-primary", "Add skill"); go.type = "submit";
      f.append(link.label, ta.label, actions(go));
      f.onsubmit = async (e) => {
        e.preventDefault();
        formError(f, "");
        const l = link.input.value.trim(), text = ta.input.value.trim();
        if (!validate([[link, !l && !text ? "Give a GitHub link, or paste a SKILL.md below." : l && !text && !isUrl(l) ? "Enter a full link, starting with https://github.com/" : null]])) return;
        go.disabled = true;
        try {
          const k = await req("POST", "/api/connectors/skills", text ? { content: ta.input.value } : { url: l });
          await load(); toast(`Added /${k.name}.`); f.reset();
        } catch (err) { formError(f, err.message || "Request failed. Try again."); }
        finally { go.disabled = false; }
      };
      out.push(customSection("Custom skill", "Enter a GitHub link to a skill folder containing SKILL.md, or paste SKILL.md directly.", f));
    }
    // a local (stdio) server, admins only
    if (data.can?.stdio) {
      const f = el("form", "cx-form"); f.noValidate = true;
      const cmd = input("Command", "text", "npx", true, "A command name, or the path to a program.");
      const cmdRow = el("div", "browse-row");
      cmd.input.replaceWith(cmdRow);
      cmdRow.append(cmd.input, window.Browse.attach(cmd.input, { kind: "file", title: "Choose the program to run" }));
      const args = input("Arguments", "text", "-y @modelcontextprotocol/server-everything");
      const env = input("Environment (one NAME=value a line)", "textarea", "");
      env.input.rows = 3;
      const go = el("button", "btn-primary", "Add"); go.type = "submit";
      f.append(cmd.label, args.label, env.label, actions(go));
      f.onsubmit = async (e) => {
        e.preventDefault();
        formError(f, "");
        const bad = env.input.value.split("\n").find((line) => line.trim() && !/^\s*([A-Za-z_]\w*)\s*=/.test(line));
        if (!validate([[cmd, cmd.input.value.trim() ? null : "Enter the command that starts the server."],
          [env, bad ? `Write each line as NAME=value: “${bad.trim().slice(0, 40)}” isn't.` : null]])) return;
        go.disabled = true;
        try {
          const envs = {};
          for (const line of env.input.value.split("\n")) { const m = /^\s*([A-Za-z_]\w*)\s*=\s*(.*)$/.exec(line); if (m) envs[m[1]] = m[2]; }
          const argv = (args.input.value.match(/"[^"]*"|'[^']*'|\S+/g) || []).map((a) => a.replace(/^(["'])(.*)\1$/, "$2"));
          await add({ stdio: { command: cmd.input.value.trim(), args: argv }, title: "", id: "local" }, { env: envs }, null);
          f.reset();
        } catch (err) { formError(f, err.message || "Request failed. Try again."); }
        finally { go.disabled = false; }
      };
      const sec = customSection("Local server (stdio)", null, f);
      sec.querySelector(".cx-sec-head").append(warnBlock("Runs as a local process on the host with server permissions. Only add servers you trust."));
      out.push(sec);
    }
    body.replaceChildren(...out);
  }
  function customSection(title, hint, form) {
    const sec = el("section", "cx-sec cx-custom");
    const head = el("div", "cx-sec-head");
    head.append(el("h3", "heading", title));
    if (hint) head.append(el("p", "cx-hint", hint));
    sec.append(head, form);
    return sec;
  }

  // ------------------------------------------------------------ slash menu
  const slashMenus = new Set();
  function attachSlash(input, form, opts = {}) {
    const box = form?.querySelector(".box");
    if (!input || !box) return { close() {}, update() {} };
    const idPrefix = opts.idPrefix || "slash";
    const narrow = matchMedia("(max-width: 860px)");
    const menuId = `${idPrefix}Menu`;
    const menu = el("div", "slash-menu pop"); menu.setAttribute("role", "listbox"); menu.setAttribute("aria-label", "Skills and apps");
    menu.id = menuId; menu.hidden = true;
    box.prepend(menu);
    let items = [], active = 0, shown = false, q = "";

    const BUILTIN = [
      { name: "connectors", desc: "Add or remove apps, skills, and plugins", kind: "Built-in", icon: ICON.plug, run: () => open() },
      { name: "skills", desc: "Browse skills", kind: "Built-in", icon: ICON.book, run: () => open("skills") },
      { name: "plugins", desc: "Browse plugins", kind: "Built-in", icon: ICON.box, run: () => open("plugins") },
      { name: "new", desc: opts.newDesc || "Start a new chat", kind: "Built-in", icon: ICON.new,
        run: () => (opts.onNew ? opts.onNew() : document.getElementById("newChatSide")?.click()) },
      { name: "compact", desc: "Summarize the conversation so far to free up context", kind: "Built-in", icon: ICON.book, hint: "[what to keep]" },
    ];
    const GROUP = { Skill: "Skills", Command: "Commands", App: "Apps", Prompt: "Prompts", "Built-in": "Built-in" };
    function all() {
      const out = [];
      for (const k of data.skills) if (k.enabled) out.push({ name: k.name, desc: k.description || "", kind: k.builtin ? "Built-in" : k.kind === "command" ? "Command" : "Skill", hint: k.argument_hint, icon: k.kind === "command" ? ICON.cmd : ICON.book });
      for (const s of data.servers) {
        if (!s.enabled) continue;
        out.push({ name: s.id, desc: s.status === "ok" ? `Use ${s.title} for this message` : `${s.title}: ${statusText(s)}`, kind: "App", icon_p: s.icon_p, title: s.title });
        if (s.status === "ok") for (const p of s.prompts) out.push({ name: `${s.id}:${p.name}`, desc: p.description || `${s.title} prompt`, kind: "Prompt", icon_p: s.icon_p, title: s.title,
          hint: p.arguments.map((a) => a.required ? a.name : `[${a.name}]`).join(" ") });
      }
      // a page's own commands (Code mode: the coding agent's), where no skill or built-in has the name
      const extra = (opts.extra?.() || []).filter((x) => !out.some((o) => o.name === x.name) && !BUILTIN.some((b) => b.name === x.name));
      return out.concat(extra.map((x) => ({ icon: ICON.cmd, ...x })), BUILTIN);
    }
    // The /name a message starts with becomes one item (a chip) inside the box. The textarea keeps only the
    // rest; its `value` still reads and writes the whole "/name rest", so sending, drafts and queues are untouched.
    const nativeValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value");
    const chip = el("span", "slash-chip"); chip.hidden = true; chip.setAttribute("aria-hidden", "true");
    box.append(chip);
    const baseHold = input.placeholder, baseLabel = input.getAttribute("aria-label");
    let chipName = null;
    const known = (name) => all().find((i) => !i.run && i.name.toLowerCase() === name.toLowerCase());
    function setChip(item) {
      chipName = item ? item.name : null;
      chip.hidden = !item;
      input.classList.toggle("has-chip", !!item);
      if (item) {
        chip.textContent = `/${item.name}`;
        input.style.setProperty("--chip-w", chip.getBoundingClientRect().width + "px");
        input.placeholder = "Add details";
        input.setAttribute("aria-label", `${baseLabel}, starting with /${item.name}`);
      } else {
        input.style.removeProperty("--chip-w");
        input.placeholder = baseHold;
        if (baseLabel) input.setAttribute("aria-label", baseLabel);
      }
    }
    Object.defineProperty(input, "value", {
      configurable: true,
      get() { return chipName ? `/${chipName} ${nativeValue.get.call(input)}` : nativeValue.get.call(input); },
      set(v) {
        v = v == null ? "" : String(v);
        const m = loaded && !opts.disabled?.() ? /^\/([\w.:-]+)(?:\s+|$)/.exec(v) : null, it = m && known(m[1]);
        nativeValue.set.call(input, it ? v.slice(m[0].length) : v);
        setChip(it || null);
      },
    });
    // typing "/name " (or picking it) turns it into the chip; Backspace at the very start takes it back out
    function adopt() {
      if (chipName || opts.disabled?.()) return;
      const v = nativeValue.get.call(input), m = /^\/([\w.:-]+)\s+/.exec(v), it = m && known(m[1]);
      if (!it) return;
      const at = Math.max(0, (input.selectionStart ?? v.length) - m[0].length);
      nativeValue.set.call(input, v.slice(m[0].length));
      setChip(it);
      input.setSelectionRange(at, at);
      input.dispatchEvent(new Event("input", { bubbles: true }));   // the box's height follows the new indent
    }
    input.addEventListener("keydown", (e) => {
      if (!chipName || e.key !== "Backspace" || e.isComposing || input.selectionStart || input.selectionEnd) return;
      e.preventDefault();
      setChip(null);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    function query() {
      if (opts.disabled?.() || chipName) return null;
      const caret = input.selectionStart ?? input.value.length;
      const m = /^\/([\w.:-]*)$/.exec(input.value.slice(0, caret));
      return m ? m[1].toLowerCase() : null;
    }
    function update() {
      const nq = query();
      if (nq === null) return close();
      q = nq;
      const list = all();
      const starts = list.filter((i) => i.name.toLowerCase().startsWith(q));
      const has = list.filter((i) => !starts.includes(i) && (i.name.toLowerCase().includes(q) || (q.length > 1 && i.desc.toLowerCase().includes(q))));
      // grouped by kind, groups in the order their best match comes
      const ranked = starts.concat(has), order = [];
      for (const it of ranked) if (!order.includes(it.kind)) order.push(it.kind);
      items = order.flatMap((k) => ranked.filter((i) => i.kind === k)).slice(0, 80);
      active = Math.min(active, Math.max(items.length - 1, 0));
      paint();
    }
    // the name with the typed part marked
    function nameNode(name) {
      const n = el("span", "slash-name", "/");
      const at = q ? name.toLowerCase().indexOf(q) : -1;
      if (at < 0) n.append(name);
      else n.append(name.slice(0, at), el("span", "slash-tok", name.slice(at, at + q.length)), name.slice(at + q.length));
      return n;
    }
    function paint() {
      if (!items.length) {
        const none = el("div", "slash-none");
        none.append(el("p", null, `Nothing matches “/${q}”.`), el("p", "slash-none-hint", "Add apps and skills in Connectors, or keep typing to send this as it is."));
        menu.replaceChildren(none);
        input.removeAttribute("aria-activedescendant");
      } else {
        const groups = [];
        let g = null;
        items.forEach((it, i) => {
          if (!g || g.kind !== it.kind) {
            g = el("div", "slash-group"); g.kind = it.kind; g.setAttribute("role", "group"); g.setAttribute("aria-label", GROUP[it.kind] || it.kind);
            const lab = el("div", "slash-kind", GROUP[it.kind] || it.kind); lab.setAttribute("aria-hidden", "true");
            g.append(lab); groups.push(g);
          }
          const o = el("div", "slash-item" + (i === active ? " active" : ""));
          o.id = `${idPrefix}-${i}`; o.setAttribute("role", "option"); o.setAttribute("aria-selected", String(i === active));
          const ic = it.icon_p ? avatar(it.icon_p, it.title || it.name, "slash-ico") : el("span", "slash-ico glyph");
          if (!it.icon_p) ic.innerHTML = it.icon || ICON.tool;
          const tx = el("span", "slash-text");
          tx.append(nameNode(it.name), el("span", "slash-desc", it.desc));
          o.append(ic, tx);
          if (it.hint) o.append(el("span", "slash-hint", it.hint));
          // Pick on click, never on press: a finger that lands on a row and then scrolls the list must
          // scroll it, not pick that row. Holding back the mousedown (sent for a mouse press and for a
          // finished tap, never for a scroll) keeps the caret and the keyboard in the message box.
          o.addEventListener("mousedown", (e) => e.preventDefault());
          o.addEventListener("click", () => choose(i));
          o.addEventListener("pointermove", (e) => { if (e.pointerType === "mouse" && active !== i) setActive(i); });
          g.append(o);
        });
        menu.replaceChildren(...groups);
        input.setAttribute("aria-activedescendant", `${idPrefix}-${active}`);
      }
      const fresh = !shown;
      menu.hidden = false; shown = true;
      fit();
      // only a fresh open animates, from the composer; re-filtering the open menu leaves it alone. Typing
      // again while it was leaving counts as fresh: Anim.enter brings it back from where it had got to.
      if (fresh) { Anim.origin(menu, input.getBoundingClientRect(), { up: true }); Anim.enter(menu, "pop"); }
      input.setAttribute("aria-controls", menuId);
      document.getElementById(`${idPrefix}-${active}`)?.scrollIntoView({ block: "nearest" });
    }
    // Phones: the composer tile can also hold Code's checklist and a waiting card, so the menu sits right
    // above the text itself (over those) and is never taller than the room between it and the view's top.
    function fit() {
      menu.style.bottom = ""; menu.style.maxHeight = "";
      const cb = menu.offsetParent;
      if (!narrow.matches || !cb) return;
      const gap = 8, pr = cb.getBoundingClientRect(), ir = input.getBoundingClientRect();
      // the ceiling: the view's top, or the bottom of the sticky title bar inside it (Chat's .chat-title, Code's
      // .code-session) when one is showing, plus a gap, so the first rows never end up under it
      const view = input.closest(".view");
      const bar = [...(view?.querySelectorAll(".chat-title, .code-session") ?? [])].find((b) => !b.hidden && b.offsetParent);
      const top = Math.max(view?.getBoundingClientRect().top ?? 0, bar ? bar.getBoundingClientRect().bottom + 4 : 0, window.visualViewport?.offsetTop ?? 0);
      const at = ir.top - pr.top < 24 ? pr.top : ir.top;   // nothing over the text: above the whole tile, as on wide screens
      menu.style.bottom = Math.round(pr.bottom - at + gap) + "px";
      const css = parseFloat(getComputedStyle(menu).maxHeight) || Infinity;
      menu.style.maxHeight = Math.round(Math.max(120, Math.min(css, at - gap - top))) + "px";
    }
    function setActive(i) {
      document.getElementById(`${idPrefix}-${active}`)?.classList.remove("active");
      document.getElementById(`${idPrefix}-${active}`)?.setAttribute("aria-selected", "false");
      active = i;
      const o = document.getElementById(`${idPrefix}-${active}`);
      o?.classList.add("active"); o?.setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", `${idPrefix}-${active}`);
      o?.scrollIntoView({ block: "nearest" });
    }
    function close() {
      if (!shown) return;
      shown = false; items = []; active = 0;
      if (window.Anim) Anim.leave(menu, "pop", { then: () => { menu.hidden = true; menu.inert = false; } });
      else menu.hidden = true;
      input.removeAttribute("aria-activedescendant");
    }
    function choose(i) {
      const it = items[i];
      if (!it) return;
      const caret = input.selectionStart ?? input.value.length;
      const rest = input.value.slice(caret).replace(/^\S*/, "").replace(/^\s*/, "");
      close();
      if (it.run) {
        input.value = rest;
        it.run();
      } else {
        input.value = `/${it.name} ${rest}`;
        const at = it.name.length + 2;
        input.setSelectionRange(at, at);
      }
      input.dispatchEvent(new Event("input", { bubbles: true }));
      if (!it.run) input.focus();
    }
    input.addEventListener("input", (e) => {
      if (!loaded && input.value.startsWith("/")) load().then(update);
      if (!e.isComposing) adopt();
      update();
    });
    input.addEventListener("click", update);
    input.addEventListener("blur", () => setTimeout(close, 120));
    // capture on the form: runs before the message box's own Enter-to-send
    form.addEventListener("keydown", (e) => {
      if (!shown || e.target !== input || e.isComposing) return;
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); return; }
      if (!items.length) { if (e.key === "Enter") close(); return; }   // nothing to pick: Enter sends as usual
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault(); e.stopPropagation();
        setActive((active + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length);
      } else if (e.key === "Enter" || e.key === "Tab") {
        // a complete name typed and nothing else to pick: let Enter send it
        if (e.key === "Enter" && items.length === 1 && q === items[0].name.toLowerCase() && !items[0].run) { close(); return; }
        e.preventDefault(); e.stopPropagation(); choose(active);
      }
    }, true);
    const api = { close, update };
    slashMenus.add(api);
    listeners.add(() => { adopt(); if (shown) update(); });
    return api;
  }
  attachSlash(document.getElementById("input"), document.getElementById("composer"));

  // ------------------------------------------------------------ steps in replies
  const isStep = (name) => /^mcp__/.test(name) || ["use_skill", "read_skill_file", "find_tools", "call_tool", "save_vault_note"].includes(name);
  const esc = (t) => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  function appOf(st) {
    const name = st.name === "call_tool" ? String(st.args?.name || "") : st.name;
    const m = /^mcp__([a-z0-9_-]+?)__(.+)$/.exec(name);
    const s = m ? serverById(m[1]) : null;
    return { app: st.app || s?.title || (m ? m[1] : "an app"), tool: st.tool || (m ? m[2] : name), icon_p: st.icon_p || s?.icon_p, known: !!(st.app || s || m) };
  }
  function stepLabel(st) {
    if (st.name === "save_vault_note") return { label: st.approval ? "Approve Obsidian note" : st.running ? "Saving Obsidian note" : st.ok === false ? "Obsidian note wasn't saved" : "Saved Obsidian note", icon: ICON.book };
    if (st.name === "use_skill") return { label: st.running ? `Loading the ${st.args?.name || ""} skill` : st.ok === false ? "Couldn't load the skill" : `Used the ${st.summary || st.args?.name || ""} skill`, icon: ICON.book };
    if (st.name === "read_skill_file") return { label: st.running ? "Reading a skill file" : `Read ${st.summary || st.args?.path || "a skill file"}`, icon: ICON.book };
    if (st.name === "find_tools") return { label: st.running ? `Looking for app tools: ${st.args?.query || ""}` : `Looked for app tools: ${st.args?.query || ""}`, icon: ICON.search };
    const a = appOf(st);
    const tool = String(a.tool).replace(/[_-]+/g, " ");
    // the app's own icon as a small tile; its first letter when it has none
    let icon = ICON.plug;
    if (a.icon_p && a.icon_p.startsWith("/api/img?")) icon = `<img class="step-app" alt="" src="${esc(a.icon_p)}&amp;w=32">`;
    else if (a.known && a.app !== "an app") icon = `<span class="step-app letter" aria-hidden="true">${esc(a.app.trim().charAt(0).toUpperCase())}</span>`;
    const label = st.approval ? `${a.app}: approve ${tool}` : st.running ? `${a.app}: ${tool}` : st.ok === false ? `${a.app}: couldn't ${tool}` : `${a.app}: ${tool}`;
    return { label, icon };
  }
  // a mono block that folds when it's long
  function argsBlock(text) {
    const pre = el("pre", "step-args", text);
    const long = text.split("\n").length > 8 || text.length > 480;
    if (!long) return pre;
    const wrap = el("div", "step-args-wrap folded");
    const more = el("button", "step-more", "Show all"); more.type = "button";
    more.setAttribute("aria-expanded", "false");
    more.onclick = () => {
      const folded = wrap.classList.toggle("folded");
      more.textContent = folded ? "Show all" : "Show less"; more.setAttribute("aria-expanded", String(!folded));
    };
    wrap.append(pre, more);
    return wrap;
  }
  function stepBody(st, m) {
    if (!/^mcp__/.test(st.name) && st.name !== "call_tool" && st.name !== "save_vault_note") return null;
    const d = el("div", "step-app-body");
    if (st.approval) {
      // the "needs your OK" moment: the reply waits here until you answer
      const card = el("div", "approve");
      card.setAttribute("role", "group"); card.setAttribute("aria-label", "Approval needed");
      const head = el("div", "approve-head");
      const a = appOf(st);
      head.append(el("span", "approve-dot"), el("span", "approve-label", "Approval needed"));
      const who = el("span", "approve-app");
      who.append(avatar(a.icon_p, st.approval.app || a.app, "approve-ico"), el("span", null, st.approval.app || a.app));
      head.append(who);
      card.append(head, el("p", "approve-q", st.name === "save_vault_note" ? "Save this note to your Obsidian vault?" : `Allow ${st.approval.app} to use ${st.approval.tool}?`));
      if (st.approval.args && st.approval.args !== "{}") card.append(argsBlock(pretty(st.approval.args)));
      const row = el("div", "btn-row approve-acts");
      const said = { once: "Allowed once.", always: "Always allowed.", deny: "Denied." };
      const send = (decision) => {
        const b = button(decision === "once" ? "btn-primary small" : "btn-quiet small",
          decision === "once" ? "Allow once" : decision === "always" ? "Always allow" : "Deny", async () => {
            if (!m?.jobId) throw new Error("This reply is no longer running.");
            await req("POST", `/api/jobs/${m.jobId}/approve`, { call: st.id, decision });
            for (const x of row.querySelectorAll("button")) x.disabled = true;
            card.classList.add("answered");
            row.replaceChildren(el("p", "approve-done", said[decision]));
          });
        if (decision === "deny") b.classList.add("approve-deny");
        return b;
      };
      row.append(send("once"));
      if (!st.approval.once_only) row.append(send("always"));
      row.append(send("deny"));
      card.append(row);
      d.classList.add("asking");
      d.append(card);
      return d;
    }
    const args = st.args && Object.keys(st.args).length ? JSON.stringify(st.name === "call_tool" ? st.args.arguments || {} : st.args, null, 2) : "";
    if (args && args !== "{}") { d.append(el("div", "step-cap", "Sent")); d.append(argsBlock(args)); }
    if (st.decision === "deny") d.append(el("p", "step-cap denied", "You didn't allow this."));
    if (st.detail) { d.append(el("div", "step-cap", "Result")); d.append(argsBlock(st.detail)); }
    return d.childNodes.length ? d : null;
  }
  const pretty = (s) => { try { return JSON.stringify(JSON.parse(s), null, 2); } catch { return s; } };

  // ------------------------------------------------------------ save a chat as a skill
  // Shiel writes down how a chat's task was done (a minute or two on a local model), you read and edit it,
  // and nothing is kept until you press Save. Opened from a chat's menu: Connectors.draftSkillFromChat(id).
  const sk = { dlg: null, body: null, run: 0, source: null, dirty: false, writing: false };
  const POLL_MS = 2500, GIVE_UP_MS = 6 * 60 * 1000;
  const toSkillName = (t) => String(t || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64).replace(/-+$/, "");
  // written inside double quotes in the file: one line, no quotes, backslashes or tags
  const toDescription = (t) => String(t || "").replace(/"/g, "'").replace(/\\/g, "/").replace(/[<>]/g, "").replace(/\s+/g, " ").trim().slice(0, 1024);

  function buildDraft() {
    const d = el("dialog", "cx-sk");
    d.setAttribute("aria-labelledby", "cxSkTitle");
    const head = el("header", "cx-head");
    const h = el("div", "cx-heading");
    const t = el("h2", "title", "Save as a skill"); t.id = "cxSkTitle";
    h.append(t, el("p", "cx-sub", "Turn this chat's workflow into a reusable skill. Nothing is saved until you click Save."));
    const close = el("button", "icon-btn cx-close"); close.type = "button"; close.innerHTML = ICON.x;
    close.setAttribute("aria-label", "Close"); close.dataset.tooltip = "Close"; close.onclick = () => closeDraft();
    head.append(h, close);
    sk.body = el("div", "cx-sk-body");
    sk.body.setAttribute("aria-live", "polite");
    d.append(head, sk.body);
    d.addEventListener("cancel", (e) => { e.preventDefault(); closeDraft(); });          // Esc
    d.addEventListener("click", (e) => { if (e.target === d) closeDraft(); });            // the backdrop
    d.addEventListener("close", () => {                                                   // stop waiting for a draft
      sk.run++; sk.dirty = false;
      // still writing: the server drops it and frees this account's slot (the model call itself runs out)
      if (sk.writing) { sk.writing = false; req("POST", "/api/connectors/skills/draft/cancel", sk.source).catch(() => {}); }
    });
    document.body.append(d);
    sk.dlg = d;
  }

  async function closeDraft() {
    if (sk.dirty && !await Dialog.confirm("Discard this draft? It hasn't been saved.", { ok: "Discard", danger: true })) return;
    sk.dirty = false;
    window.Anim ? Anim.closeDialog(sk.dlg, "modal") : sk.dlg.close();
  }

  function draftSkillFromChat(chatId) {
    if (!chatId) return;
    if (!sk.dlg) buildDraft();
    sk.source = { chat_id: String(chatId) };
    sk.dirty = false;
    if (window.Anim) Anim.openDialog(sk.dlg, "modal");   // reopened mid-exit: it springs back and stays
    else if (!sk.dlg.open) sk.dlg.showModal();
    runDraft();
  }

  async function runDraft() {
    const run = ++sk.run;
    draftWaiting();
    const started = Date.now();
    sk.writing = true;
    try {
      let r = await req("POST", "/api/connectors/skills/draft", sk.source);
      // still writing: ask again every few seconds (a long request would be cut off on the way)
      while (r?.pending) {
        if (Date.now() - started > GIVE_UP_MS) throw new Error("Shiel is taking too long to write this draft.");
        await new Promise((ok) => setTimeout(ok, POLL_MS));
        if (run !== sk.run) return;
        r = await req("GET", `/api/connectors/skills/draft/${encodeURIComponent(r.draft_id)}`);
      }
      if (run !== sk.run) return;
      sk.writing = false;
      draftReview(r);
    } catch (e) {
      if (run !== sk.run) return;
      sk.writing = false;
      draftFailed(e.message || "Shiel couldn't write the draft.");
    }
  }

  function draftWaiting() {
    const wait = el("div", "cx-sk-wait");
    const door = el("span", "door live"); door.setAttribute("aria-hidden", "true");
    wait.append(door, el("p", "live-text", "Drafting skill steps from this chat…"));
    const ghost = el("div", "cx-sk-ghost"); ghost.setAttribute("aria-hidden", "true");
    for (const cls of ["", "", "tall"]) ghost.append(el("span", "skeleton " + cls));
    const cancel = el("button", "btn-quiet", "Cancel"); cancel.type = "button"; cancel.onclick = () => closeDraft();
    const row = el("div", "btn-row cx-form-acts"); row.append(cancel);
    sk.body.replaceChildren(wait, el("p", "cx-hint cx-sk-hint", "This can take a minute or two."), ghost, row);
    sk.body.setAttribute("aria-busy", "true");
    cancel.focus();
  }

  function draftFailed(msg) {
    sk.body.removeAttribute("aria-busy");
    const again = el("button", "btn-primary", "Try again"); again.type = "button"; again.onclick = () => runDraft();
    const cancel = el("button", "btn-quiet", "Cancel"); cancel.type = "button"; cancel.onclick = () => closeDraft();
    sk.body.replaceChildren(warnBlock(msg, true), actions(again, cancel));
    again.focus();
  }

  function draftReview(d) {
    sk.body.removeAttribute("aria-busy");
    const out = [];
    if (d.outside_sources) {
      const used = d.sources_used || [];
      const where = used.includes("web") && used.includes("apps") ? "the web and your apps" : used.includes("web") ? "the web" : "your apps";
      out.push(warnBlock(`This chat used ${where}. Read the draft carefully before you save it: text from outside sources can slip in instructions you didn't mean to keep.`));
    }
    const f = el("form", "cx-form cx-sk-form"); f.noValidate = true;
    const name = input("Name", "text", "", true, "");
    const nameHint = el("span", "field-hint");
    name.label.querySelector(".field-label").after(nameHint);
    const showName = () => { const n = toSkillName(name.input.value); nameHint.textContent = n ? `Saved as /${n}. You can also type /${n} in a message to use it.` : "Letters and numbers; spaces become hyphens."; };
    name.input.value = d.name || ""; name.input.maxLength = 64; name.input.spellcheck = false;
    name.input.addEventListener("input", showName); showName();
    const when = input("When to use", "textarea", "For example: when I ask to organize a folder of invoices.", true,
      "One or two sentences. Shiel reads this to decide when the skill applies.");
    when.input.value = d.description || ""; when.input.rows = 3; when.input.maxLength = 1024;
    when.input.classList.add("cx-sk-text");
    const steps = input("Instructions", "textarea", "", true,
      "Steps to follow, edge cases, and how to verify the result. Edit anything wrong or too specific to this chat.");
    steps.input.value = d.body || ""; steps.input.rows = 14;
    steps.input.classList.add("cx-sk-text", "cx-sk-steps");
    const save = el("button", "btn-primary", "Save skill"); save.type = "submit";
    const cancel = el("button", "btn-quiet", "Cancel"); cancel.type = "button"; cancel.onclick = () => closeDraft();
    f.append(name.label, when.label, steps.label, actions(save, cancel));
    f.addEventListener("input", () => { sk.dirty = true; });
    f.onsubmit = async (e) => {
      e.preventDefault();
      formError(f, "");
      const n = toSkillName(name.input.value), desc = toDescription(when.input.value), body = steps.input.value.trim();
      if (!validate([[name, n ? null : "Give the skill a name."],
        [when, desc ? null : "Say when Shiel should use it."],
        [steps, body ? null : "Write the steps Shiel should follow."]])) return;
      save.disabled = true; save.textContent = "Saving…";
      try {
        const content = `---\nname: ${n}\ndescription: "${desc}"\n---\n\n${body}\n`;
        const k = await req("POST", "/api/connectors/skills", { content, distilled: sk.source });
        sk.dirty = false;
        window.Anim ? Anim.closeDialog(sk.dlg, "modal") : sk.dlg.close();
        await load();
        toast(`Saved /${k.name}. Shiel will use it when a request fits.`);
      } catch (err) {
        formError(f, err.message || "Couldn't save. Try again.");
      } finally {
        if (save.isConnected) { save.disabled = false; save.textContent = "Save skill"; }
      }
    };
    out.push(f);
    sk.body.replaceChildren(...out);
    sk.body.scrollTop = 0;
    name.input.focus({ preventScroll: true });
  }

  // ------------------------------------------------------------ composer button
  const btn = document.getElementById("connectorsBtn");
  if (btn) {
    btn.addEventListener("click", () => open());
    // a small signal mark when an app you turned on needs you (sign in, a key, or it can't connect)
    listeners.add(() => {
      const n = data.servers.filter(needsYou).length;
      btn.classList.toggle("attn", n > 0);
      btn.setAttribute("aria-label", "Connectors: apps, skills, and plugins" + (n ? ` (${plural(n, "app")} need${n === 1 ? "s" : ""} attention)` : ""));
    });
  }
  load();
  if (location.hash === "#connectors") show();    // loaded straight onto the page: the router ran before this file did
  addEventListener("focus", () => { if (shown) load(); });

  window.Connectors = { open, close, show, hide, load, attachSlash, isStep, stepLabel, stepBody, draftSkillFromChat, get data() { return data; } };
})();
