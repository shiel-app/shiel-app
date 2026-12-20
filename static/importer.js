// Import from another app (Settings): choose the app, get the file out of it, upload, read a preview
// of what will come in, import, then see what's waiting for your OK. The server does the work as a
// background job (importer.py); this page follows it, so it can be left and come back to.
(() => {
  "use strict";
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const plural = (n, one, many = one + "s") => `${n.toLocaleString()} ${n === 1 ? one : many}`;
  const code = (t) => el("code", null, t);

  // How to get the data out of each app.
  const APPS = {
    hermes: {
      steps: () => [
        ["On the computer where Hermes runs, open a terminal and run ", code("hermes backup"),
          ". It saves a zip of your Hermes folder in your home folder, named like ", code("hermes-backup-…zip"), "."],
        ["Choose that zip below. Or zip your ", code(".hermes"), " folder yourself and choose that."],
        ["Only want your chats? Run ", code("hermes sessions export hermes-chats.jsonl"), " and choose the file it writes."],
      ],
      note: "Keys and passwords in the backup are never read. Chats, notes, skills, and MCP servers in config.yaml are imported. Scheduled prompts come in as routines waiting to start; plugins, scripts, and scheduled commands are skipped.",
      accept: ".zip,.tar.gz,.tgz,.jsonl,.db",
      path: (host) => (host === "mac" ? "/Users/name/.hermes" : "/home/name/.hermes"),
    },
    openwebui: {
      steps: () => [
        ["In Open WebUI, open ", el("strong", null, "Settings › Data Controls"), " and choose ", el("strong", null, "Export Chats"),
          ". It saves a file named like ", code("chat-export-….json"), "."],
        ["Choose that file below. Your chats come over with every edited message and regenerated reply."],
        ["Admins bringing the whole team over: zip Open WebUI's data folder (the one holding ", code("webui.db"), " and ",
          code("uploads"), "; in Docker, the ", code("open-webui"), " volume at ", code("/app/backend/data"),
          ") and choose the zip, or read the folder from this server below. You'll choose whose account each person's things go to."],
      ],
      note: "Passwords, API keys, and sign-in tokens are never read. Chats, memories, prompts, skills, and MCP tool servers are imported; tools, functions, and pipelines are code and are skipped. Chat exports only include attachment filenames—import the data folder to include the files.",
      accept: ".json,.ndjson,.jsonl,.zip,.tar.gz,.tgz,.db",
      path: (host) => (host === "mac" ? "/Users/name/open-webui/data" : "/var/lib/docker/volumes/open-webui/_data"),
    },
  };
  const LABEL = { new: "New", updated: "Updated", unchanged: "Already here", kept: "Kept your copy", deleted: "Deleted here",
    too_large: "Too large", skipped: "Unsupported", matched: "Goes to", known: "Already remembered", waiting: "Pending review" };
  const KINDS = [["chats", "Chats"], ["notes", "Notes"], ["skills", "Skills"], ["commands", "Commands"],
    ["servers", "MCP servers"], ["profiles", "Profiles"], ["routines", "Routines"], ["files", "Attached files"]];
  // this device's time zone: imported schedules without one of their own use it
  const zone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; } };

  let info = null;              // GET /api/import: {sources, job, admin}
  let app = "hermes";
  let polling = null, mounted = null, uploading = null, lastState = "";

  const api = (method, path, body) => window.Api.req(method, path, body);
  async function load() { info = await api("GET", "/api/import"); return info; }

  function poll() {
    clearTimeout(polling);
    const st = info?.job?.state;
    if (st !== "reading" && st !== "importing") return;
    polling = setTimeout(async () => {
      if (!mounted?.isConnected) return;
      try { await load(); } catch { /* offline: try again on the next tick */ }
      paint();
      if (info?.job?.state === "done") { window.ChatApp?.refresh?.(); window.Learning?.refresh?.(); }
    }, 1000);
  }

  // ------------------------------------------------------------ the section
  function section() {
    const sec = el("section", "set-section imp");
    sec.id = "set-import";
    const h = el("h2", "heading", "Import from another app");
    h.tabIndex = -1;
    const live = el("p", "imp-live"); live.setAttribute("role", "status"); live.setAttribute("aria-live", "polite");
    const body = el("div", "imp-body");
    sec.append(h, el("p", "field-hint", "Import your chats, memories, and skills from another app. Imported memories and skills wait for your review, and new servers start disabled."), body, live);
    mounted = sec;
    sec._body = body; sec._live = live;
    if (info) paint();
    load().then(paint).catch((e) => { body.replaceChildren(el("p", "field-hint", `Couldn't load imports: ${e.message}`)); });
    return sec;
  }

  function say(text) { if (mounted?._live) mounted._live.textContent = text; }
  function focusFirst(box) { requestAnimationFrame(() => box.querySelector("[data-focus]")?.focus({ preventScroll: false })); }

  function paint() {
    if (!mounted) return;
    const body = mounted._body;
    const j = info?.job;
    const state = j?.state || (uploading ? "uploading" : "idle");
    const changed = state !== lastState;
    lastState = state;
    let view;
    if (uploading) view = progressView("Sending your file…", uploading.pct, uploading.total, () => { uploading.xhr.abort(); });
    else if (!j) view = chooseView();
    else if (j.state === "reading") view = readingView(j);
    else if (j.state === "importing") view = importingView(j);
    else if (j.state === "ready") view = previewView(j);
    else if (j.state === "done") view = doneView(j);
    else view = problemView(j);
    body.replaceChildren(view);
    if (changed) {
      say({ reading: "Reading your file.", ready: "Preview ready.", importing: "Importing.", done: "Import finished.",
        error: "Import failed.", interrupted: "The import was interrupted.", stopped: "The import was stopped." }[state] || "");
      if (state !== "idle") focusFirst(body);
    }
    poll();
  }

  // ------------------------------------------------------------ 1. choose the app, get the file, upload
  function chooseView() {
    const box = el("div", "imp-step");
    const fs = el("fieldset", "imp-apps");
    fs.append(el("legend", "field-label", "Which app are you coming from?"));
    for (const s of info?.sources || []) {
      const soon = !s.available || APPS[s.key]?.soon;
      const lab = el("label", "imp-app" + (soon ? " soon" : ""));
      const r = el("input"); r.type = "radio"; r.name = "imp-app"; r.value = s.key; r.checked = s.key === app; r.disabled = soon;
      r.addEventListener("change", () => { app = s.key; paint(); });
      lab.append(r, el("span", "imp-app-name", s.label));
      if (soon) lab.append(el("span", "tag", "Coming soon"));
      fs.append(lab);
    }
    box.append(fs);
    const a = APPS[app];
    if (!a || a.soon) return box;
    const ol = el("ol", "imp-howto");
    for (const parts of a.steps()) { const li = el("li"); li.append(...parts); ol.append(li); }
    box.append(el("p", "field-label", "Export your data"), ol, el("p", "field-hint", a.note));
    const input = el("input"); input.type = "file"; input.accept = a.accept; input.id = "imp-file"; input.className = "imp-file";
    const pick = el("label", "btn-primary imp-pick", "Choose file…"); pick.htmlFor = "imp-file";
    pick.tabIndex = 0; pick.setAttribute("role", "button");
    pick.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } });
    input.addEventListener("change", () => { if (input.files[0]) upload(input.files[0]); });
    const err = el("p", "imp-err"); err.setAttribute("role", "alert"); err.hidden = !uploadError; err.textContent = uploadError || "";
    const row = el("div", "btn-row"); row.append(input, pick);
    box.append(row, err);
    if (info?.admin) {
      const d = el("details", "imp-server");
      d.append(el("summary", null, "Admins: read it from this server instead"));
      const path = el("input", "input"); path.type = "text"; path.placeholder = typeof a.path === "function" ? a.path(info?.host) : (a.path || ""); path.spellcheck = false;
      path.setAttribute("aria-label", "Folder on the server");
      const go = el("button", "btn-quiet", "Read folder"); go.type = "button";
      go.onclick = async () => {
        if (!path.value.trim()) { path.focus(); return; }
        go.disabled = true;
        try { info.job = (await api("POST", "/api/import/path", { source: app, path: path.value.trim(), tz: zone() })).job; uploadError = ""; paint(); }
        catch (e) { uploadError = e.message; paint(); }
        finally { go.disabled = false; }
      };
      path.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go.click(); } });
      const r2 = el("div", "imp-path"); r2.append(path, window.Browse.attach(path, { kind: "folder", title: "Choose the folder to import" }), go);
      d.append(el("p", "field-hint", "The folder is copied to a scratch area and read from there; the app's own files are never changed."), r2);
      box.append(d);
    }
    return box;
  }

  let uploadError = "";
  function upload(file) {
    uploadError = "";
    const xhr = new XMLHttpRequest();
    uploading = { xhr, pct: 0, total: file.size };
    xhr.open("POST", `/api/import/upload?source=${encodeURIComponent(app)}&tz=${encodeURIComponent(zone())}`);
    xhr.setRequestHeader("X-File-Name", encodeURIComponent(file.name));
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable && uploading) { uploading.pct = Math.round(e.loaded / e.total * 100); paintBar(uploading.pct); } };
    const done = (msg) => { uploading = null; uploadError = msg || ""; paint(); };
    xhr.onload = () => {
      let d = null; try { d = JSON.parse(xhr.responseText); } catch {}
      if (xhr.status === 202 && d?.job) { info.job = d.job; done(); }
      else done(d?.error || (xhr.status === 413 ? "That file is too large." : `The server returned ${xhr.status}. Try again.`));
    };
    xhr.onerror = () => done("Couldn't reach the server. Check your connection and try again.");
    xhr.onabort = () => done("");
    xhr.send(file);
    paint();
  }
  function paintBar(pct) {
    const bar = mounted?.querySelector(".imp-bar");
    if (!bar) return;
    bar.setAttribute("aria-valuenow", String(pct));
    bar.firstChild.style.width = pct + "%";
    const t = mounted.querySelector(".imp-pct"); if (t) t.textContent = `${pct}%`;
  }

  // ------------------------------------------------------------ progress
  function progressView(label, pct, total, onStop, detail) {
    const box = el("div", "imp-step imp-progress");
    const head = el("p", "imp-head");
    const door = el("span", "door sm live"); door.setAttribute("aria-hidden", "true");
    const t = el("span", "live-text", label); t.tabIndex = -1; t.dataset.focus = "";
    head.append(door, t);
    box.append(head);
    if (pct != null) {
      const bar = el("div", "imp-bar"); bar.setAttribute("role", "progressbar"); bar.setAttribute("aria-label", label);
      bar.setAttribute("aria-valuemin", "0"); bar.setAttribute("aria-valuemax", "100"); bar.setAttribute("aria-valuenow", String(pct));
      const fill = el("span"); fill.style.width = pct + "%"; bar.append(fill);
      box.append(bar, el("p", "field-hint imp-pct", detail || `${pct}%${total ? ` of ${(total / 1048576).toFixed(total > 1048576 * 10 ? 0 : 1)} MB` : ""}`));
    } else box.append(el("p", "field-hint", "Large exports can take a few minutes. You can leave this page—the import continues in the background."));
    if (onStop) {
      const b = el("button", "btn-quiet small", "Stop"); b.type = "button"; b.onclick = onStop;
      const row = el("div", "btn-row"); row.append(b); box.append(row);
    }
    return box;
  }
  async function stop() {
    try { const r = await api("POST", "/api/import/cancel", { job: info.job.id }); info.job = r.job; } catch (e) { window.appShell?.toast(e.message, { error: true }); }
    paint();
  }
  const STAGES = { reading: "Reading your file", starting: "Starting", profiles: "Setting up profiles", chats: "Bringing in chats",
    notes: "Adding notes for you to review", skills: "Adding skills for you to review", commands: "Adding commands for you to review", servers: "Adding MCP servers", routines: "Adding routines for you to start" };
  function readingView(j) {   // reading, then the preview going through it: a bar once it knows how much there is
    const p = j.progress || {};
    if (!p.total || p.stage === "reading") return progressView("Reading your file…", null, null, stop);
    const pct = Math.min(100, Math.round(p.done / p.total * 100));
    return progressView("Reading your file…", pct, null, stop, `Scanned ${p.done.toLocaleString()} of ${plural(p.total, "item")}`);
  }
  function importingView(j) {
    const p = j.progress || {};
    const pct = p.total ? Math.min(100, Math.round(p.done / p.total * 100)) : 0;
    return progressView(`${STAGES[p.stage] || "Importing"}…`, pct, null, stop, p.total ? `${p.done.toLocaleString()} of ${plural(p.total, "item")}` : "");
  }

  // ------------------------------------------------------------ 2. preview
  const n = (rep, kind, ...st) => st.reduce((a, s) => a + (rep.counts?.[kind]?.[s] || 0), 0);
  const routineCount = (rep) => n(rep, "routines", "new", "updated", "waiting") || (typeof rep.summary?.routines === "number" ? rep.summary.routines : 0);
  function headline(rep, past) {
    const bits = [];
    const chats = n(rep, "chats", "new", "updated");
    if (chats) bits.push(plural(chats, "chat"));
    const notes = n(rep, "notes", "new");
    if (notes) bits.push(`${plural(notes, "note")} ${past ? "waiting" : "to review"}`);
    const skills = n(rep, "skills", "new", "updated") + n(rep, "commands", "new", "updated");
    if (skills) bits.push(`${plural(skills, "skill")} ${past ? "waiting" : "to review"}`);
    const servers = n(rep, "servers", "new", "updated");
    if (servers) bits.push(`${plural(servers, "MCP server")}, switched off`);
    const profs = n(rep, "profiles", "new");
    if (profs) bits.push(plural(profs, "new profile"));
    const routines = routineCount(rep);
    if (routines) bits.push(`${plural(routines, "routine")} ${past ? "waiting to start" : "to start"}`);
    return bits;
  }
  function list(items) {
    const ul = el("ul", "imp-items");
    for (const it of items) {
      const li = el("li");
      li.append(el("span", "imp-name", it.name || "Untitled"), el("span", "imp-status", LABEL[it.status] || it.status));
      if (it.reason) li.append(el("span", "imp-why", it.reason));
      if (it.describe) li.append(el("span", "imp-why", it.describe));   // a routine's schedule, in words
      for (const w of Array.isArray(it.warnings) ? it.warnings : []) li.append(el("span", "imp-why", w));
      ul.append(li);
    }
    return ul;
  }
  function details(title, count, items, open = false) {
    const d = el("details", "imp-detail"); d.open = open;
    const s = el("summary"); s.append(el("span", null, title), el("span", "imp-n", String(count)));
    d.append(s, list(items));
    return d;
  }
  function notBrought(rep) {
    const out = [...(rep.skipped || []).map((s) => ({ name: s.name, status: "skipped", reason: s.reason }))];
    for (const [k] of KINDS) for (const it of rep.items?.[k] || []) if (it.status === "skipped" || it.status === "too_large") out.push(it);
    return out;
  }
  function report(rep, past) {
    const box = el("div", "imp-report");
    for (const [k, title] of KINDS) {
      const items = (rep.items?.[k] || []).filter((it) => it.status !== "skipped" && it.status !== "too_large");
      const total = Object.entries(rep.counts?.[k] || {}).filter(([s]) => s !== "skipped" && s !== "too_large").reduce((a, [, v]) => a + v, 0);
      if (total) box.append(details(title, total, items));
    }
    const nb = notBrought(rep);
    if (nb.length) box.append(details(past ? "Not imported" : "Unsupported", rep.summary?.not_brought || nb.length, nb, !past));
    if (rep.warnings?.length) {
      const w = el("ul", "imp-warn");
      for (const t of rep.warnings.slice(0, 20)) w.append(el("li", null, t));
      box.append(w);
    }
    return box;
  }
  function previewView(j) {
    const rep = j.preview || {};
    const box = el("div", "imp-step");
    const bits = headline(rep, false);
    const same = n(rep, "chats", "unchanged") + n(rep, "notes", "unchanged") + n(rep, "skills", "unchanged") + n(rep, "servers", "unchanged");
    const h = el("p", "imp-head imp-sum", bits.length ? `Ready to import ${bits.join(", ")}.` : same ? "Everything in this file is already in Shiel." : "Nothing in this file can be imported.");
    h.tabIndex = -1; h.dataset.focus = "";
    box.append(h);
    const extra = [];
    if (same) extra.push(`${plural(same, "item")} already in Shiel will be skipped`);
    if (rep.summary?.not_brought) extra.push(`${plural(rep.summary.not_brought, "item")} can't be imported (see below)`);
    if (extra.length) box.append(el("p", "field-hint", extra.join("; ") + "."));
    box.append(el("p", "field-hint", `From ${j.file || "your file"}. Nothing has been changed yet.`));
    let accounts = null;
    if (rep.users?.length > 1 && !info?.admin) {
      box.append(el("p", "field-hint imp-own", `This export contains data for ${plural(rep.users.length, "person", "people")}. Only your data (matched by email) will be imported; an admin can import all accounts.`));
    }
    if (rep.users?.length && info?.admin) {
      accounts = {};
      const map = el("fieldset", "imp-map");
      map.append(el("legend", "field-label", "Whose account does each person's data go to?"));
      for (const u of rep.users) {
        const lab = el("label", "imp-map-row");
        const inp = el("input", "input"); inp.type = "email"; inp.value = u.email || ""; inp.placeholder = "name@example.com";
        inp.setAttribute("aria-label", `Shiel account for ${u.name || u.email || u.id}`);
        accounts[u.id] = inp.value;
        inp.addEventListener("input", () => { accounts[u.id] = inp.value.trim(); });
        lab.append(el("span", null, u.name || u.email || u.id), inp);
        map.append(lab);
        if (u.known === false) map.append(el("p", "field-hint", "No account has this email yet"));
      }
      map.append(el("p", "field-hint", "Leave one empty to skip that person's data."));
      box.append(map);
    }
    box.append(report(rep, false));
    const go = el("button", "btn-primary", bits.length ? "Import" : "Import anyway"); go.type = "button";
    go.onclick = async () => {
      go.disabled = true;
      try { info.job = (await api("POST", "/api/import/start", { job: j.id, tz: zone(), ...(accounts ? { accounts } : {}) })).job; }
      catch (e) { window.appShell?.toast(e.message, { error: true }); go.disabled = false; return; }
      paint();
    };
    const again = el("button", "btn-quiet", "Choose another file"); again.type = "button"; again.onclick = discard;
    const row = el("div", "btn-row"); row.append(go, again);
    box.append(row);
    return box;
  }
  async function discard() {
    try { if (info?.job) await api("POST", "/api/import/cancel", { job: info.job.id }); } catch {}
    if (info) info.job = null;
    lastState = "";
    paint();
    focusFirst(mounted);
  }

  // ------------------------------------------------------------ 3. done: what's next
  function doneView(j) {
    const rep = j.result || {};
    const box = el("div", "imp-step");
    const bits = headline(rep, true);
    const h = el("p", "imp-head imp-sum", bits.length ? `Done. Imported ${bits.join(", ")}.` : "Nothing new to import.");
    h.tabIndex = -1; h.dataset.focus = "";
    box.append(h);
    const next = el("ul", "imp-next");
    const add = (text, label, fn) => {
      const li = el("li"); li.append(el("span", null, text));
      if (label) { const b = el("button", "btn-quiet small", label); b.type = "button"; b.onclick = fn; li.append(b); }
      next.append(li);
    };
    const chats = n(rep, "chats", "new", "updated");
    if (chats) add(`${plural(chats, "chat")} ${chats === 1 ? "is" : "are"} in your chat list, marked “Imported from ${rep.label}”. Shiel can find them when you mention them.`);
    const notes = n(rep, "notes", "new");
    if (notes) add(`${plural(notes, "note")} ${notes === 1 ? "is" : "are"} pending review. Shiel won't use ${notes === 1 ? "it" : "them"} until you approve.`, "Review notes",
      () => { window.Learning?.jump?.(); window.SettingsView?.show?.(".mem-waiting:not([hidden])"); });
    const skills = n(rep, "skills", "new", "updated") + n(rep, "commands", "new", "updated");
    if (skills) add(`${plural(skills, "skill")} ${skills === 1 ? "is" : "are"} pending review. ${skills === 1 ? "It stays" : "They stay"} disabled until you add ${skills === 1 ? "it" : "them"}.`, "Review skills",
      () => window.SettingsView?.show?.(".cx-waiting"));
    const servers = n(rep, "servers", "new", "updated");
    if (servers) add(`${plural(servers, "MCP server")} ${servers === 1 ? "was" : "were"} added disabled. Review ${servers === 1 ? "it" : "each"}, add any required keys, then enable.`, "Open Connectors",
      () => window.Connectors?.open());
    const routines = routineCount(rep);
    if (routines) add(`${plural(routines, "routine")} ${routines === 1 ? "is" : "are"} waiting to start, switched off. Nothing runs until you start ${routines === 1 ? "it" : "them"}.`, "Review routines",
      () => window.SettingsView?.show?.('.set-page[data-sec="routines"] > h2'));
    if (rep.profiles?.length) add(`New ${rep.profiles.length === 1 ? "profile" : "profiles"}: ${rep.profiles.join(", ")}. Pick one when you start a chat.`);
    if (rep.stopped) add("Import stopped early. Run it again to import the rest—items already imported are skipped.");
    if (next.children.length) box.append(next);
    box.append(report(rep, true));
    const again = el("button", "btn-quiet", "Import something else"); again.type = "button"; again.onclick = discard;
    const row = el("div", "btn-row"); row.append(again);
    box.append(row);
    return box;
  }

  function problemView(j) {
    const box = el("div", "imp-step");
    const msg = j.state === "stopped" ? "Import stopped. Items already imported are kept; running the import again skips them."
      : j.error || "Import failed.";
    const p = el("p", "imp-err", msg); p.setAttribute("role", "alert"); p.tabIndex = -1; p.dataset.focus = "";
    box.append(p);
    const row = el("div", "btn-row");
    if (j.state === "interrupted" || j.state === "stopped") {
      const b = el("button", "btn-primary", j.preview ? "Import again" : "Read again"); b.type = "button";
      b.onclick = async () => { try { info.job = (await api("POST", "/api/import/start", { job: j.id, tz: zone() })).job; } catch (e) { window.appShell?.toast(e.message, { error: true }); } paint(); };
      row.append(b);
    }
    const again = el("button", j.state === "error" ? "btn-primary" : "btn-quiet", "Choose another file"); again.type = "button"; again.onclick = discard;
    row.append(again);
    box.append(row);
    return box;
  }

  window.Importer = {
    section,
    // Welcome / elsewhere: open Settings at this section
    open() { window.SettingsView?.show?.("#set-import"); },
  };
})();
