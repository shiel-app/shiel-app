// In-app navigation. In the installed app (standalone) every move replaces the current history
// entry instead of adding one: with no history behind it, iOS has nothing to swipe back to, so the
// left-edge swipe is free to open the sidebar (app.js) and the app never slides away under the finger.
(() => {
  "use strict";
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  let prev = location.hash;
  function nav(hash) {
    hash = String(hash ?? "").replace(/^#/, "");
    const from = location.hash;
    if (("#" + hash) === from || (!hash && !from)) return;
    prev = from;
    if (!standalone) { location.hash = hash; return; }
    const old = location.href;
    history.replaceState(null, "", hash ? "#" + hash : location.pathname + location.search);
    const now = location.href;   // fired a moment later, like the browser's own
    setTimeout(() => dispatchEvent(new HashChangeEvent("hashchange", { oldURL: old, newURL: now })));
  }
  // where to go back to (settings' back arrow); the browser's own history in a tab
  nav.back = (fallback = "") => {
    if (!standalone && history.length > 1) { history.back(); return; }
    nav(prev && prev !== location.hash ? prev : fallback);
  };
  nav.standalone = standalone;
  addEventListener("hashchange", (e) => { if (!standalone && e.oldURL) prev = new URL(e.oldURL).hash; });
  // in-page links (#settings, chat rows, image tiles) go through nav too
  if (standalone) document.addEventListener("click", (e) => {
    const a = e.target.closest?.('a[href^="#"]');
    if (!a || e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const h = a.getAttribute("href");
    if (h.length < 2 || document.getElementById(h.slice(1))) return;   // a real in-page anchor
    e.preventDefault();
    nav(h);
  });
  window.nav = nav;
})();

// Shared by Chat and Code: the Enter check that leaves input method text alone, and approvals waiting.
(() => {
  "use strict";
  // Japanese, Chinese and Korean input uses Enter to accept the text being composed. Safari fires that
  // keydown after compositionend, with isComposing false, and only keyCode 229 says what it was.
  const composing = (e) => !!e.isComposing || e.keyCode === 229;
  window.Keys = { composing, enter: (e) => e.key === "Enter" && !composing(e) };

  // Approvals waiting for an answer: each is said once (index.html #approvalLive) and marks the page title.
  // ask(key, sentence) when one appears, done(key or key prefix) when it is answered or its reply ends.
  const waiting = new Set(), said = new Set();
  const paint = () => { document.title = waiting.size ? "Approval needed · Shiel" : "Shiel"; };
  window.Approvals = {
    paint,
    ask(key, sentence) {
      waiting.add(key);
      paint();
      if (said.has(key)) return;
      said.add(key);
      const live = document.getElementById("approvalLive");
      if (!live) return;
      live.textContent = "";
      setTimeout(() => { live.textContent = sentence; }, 50);
    },
    done(prefix) {
      for (const key of [...waiting]) if (key === prefix || (prefix.endsWith(":") && key.startsWith(prefix))) waiting.delete(key);
      paint();
    },
  };
})();

// Talks to the server: settings and chats per account, file uploads.
// Keeps a small local copy so the page opens instantly and still shows chats offline.
(() => {
  "use strict";

  const CACHE = "shiel.cache.v2";
  // chats and unsent text are stored per account (account.js)
  const acct = (name) => window.Account?.key(name) || name;
  const OLD_SETTINGS = "shiel.settings.v1";

  const DEFAULT_SETTINGS = {
    profile: { name: "", about: "" },
    instructions: "",
    defaults: {
      web: true,
      lora: false,
      profile: "normal",
      midSession: "queue",
      pauseQueueOnStop: true,
      upArrowEditsQueue: true,
    },
    profiles: [],
    display: { theme: "system", font: "serif", size: "m", enterSends: true },
  };

  async function req(method, path, body, opts = {}) {
    // redirect: "manual" so an expired Cloudflare Access session shows as "signed out",
    // not as a network failure (the login redirect would otherwise fail on CORS).
    const init = { method, cache: "no-store", headers: {}, redirect: "manual" };
    if (opts.signal) init.signal = opts.signal;
    if (opts.keepalive) init.keepalive = true;
    if (body !== undefined) {
      if (body instanceof Blob) { init.body = body; Object.assign(init.headers, opts.headers || {}); }
      else { init.body = JSON.stringify(body); init.headers["Content-Type"] = "application/json"; }
    }
    let r;
    try { r = await fetch(path, init); }
    catch { throw Object.assign(new Error("Couldn't reach the server. Check your connection and try again."), { offline: true }); }
    if (r.type === "opaqueredirect" || r.status === 401 || (r.status === 403 && !(r.headers.get("Content-Type") || "").includes("json"))) {
      dispatchEvent(new Event("shiel:signedout"));
      throw Object.assign(new Error("You've been signed out."), { signedOut: true, status: 401 });
    }
    let data = null;
    try { data = await r.json(); } catch {}
    // 403 reauth_required / enroll_required (two-step sign-in gate): confirm, then retry once (stepup.js)
    if (r.status === 403 && window.Stepup && await Stepup.gate(data, { retried: !!opts.retried })) return req(method, path, body, { ...opts, retried: true });
    if (!r.ok) throw Object.assign(new Error(data?.error || `The server returned ${r.status}.`), { status: r.status, data });
    return data;
  }

  // ------------------------------------------------------------ settings
  const listeners = new Set();
  let settings = merge(DEFAULT_SETTINGS, readCache().settings || {});
  let saveTimer = null, pendingPatch = {};

  function merge(base, over) {
    const out = structuredClone(base);
    for (const [k, v] of Object.entries(over || {})) {
      if (v && typeof v === "object" && !Array.isArray(v) && out[k] && typeof out[k] === "object") out[k] = { ...out[k], ...v };
      else out[k] = v;
    }
    return out;
  }

  async function loadSettings() {
    const s = await req("GET", "/api/settings");
    const fresh = !s._updated;
    settings = merge(DEFAULT_SETTINGS, s);
    // first visit with server storage: bring over this browser's old composer choices
    if (fresh) {
      try {
        const old = JSON.parse(localStorage.getItem(OLD_SETTINGS));
        if (old) {
          settings.defaults = { ...settings.defaults, ...pick(old, ["effort", "web", "lora"]) };
          setSettings({ defaults: settings.defaults }, { now: true });
        }
      } catch {}
    }
    writeCache({ settings });
    emit();
    return settings;
  }

  function pick(o, keys) { const r = {}; for (const k of keys) if (o[k] !== undefined) r[k] = o[k]; return r; }

  // Changes top-level settings keys (pass whole sub-objects) and saves them shortly after.
  function setSettings(patch, { now = false } = {}) {
    settings = { ...settings, ...structuredClone(patch) };
    Object.assign(pendingPatch, structuredClone(patch));
    blocked = false;
    writeCache({ settings });
    emit();
    clearTimeout(saveTimer);
    const p = new Promise((res) => { saveTimer = setTimeout(() => res(flushSettings()), now ? 0 : 600); });
    return p;
  }
  // One PUT at a time, so a retry can't pass a newer save. A failed save keeps its patch and, when the cause
  // is transient (no connection, a 5xx), retries on a backoff timer (5 s, doubling to 60 s), when the
  // connection returns, and when the page comes back to view. A step-up dialog the user cancelled (403) is not
  // retried on its own, and a patch the server rejects (other 4xx) is dropped instead of resent forever.
  // Leaving the page sends what is pending with keepalive, right away even if a PUT is in flight.
  let flushing = null, retryTimer = null, retryDelay = 5000, blocked = false;
  function flushSettings(opts = {}) {
    if (opts.keepalive) return doFlush(opts);
    if (flushing) return flushing.then(() => flushSettings(opts));
    return (flushing = doFlush(opts).finally(() => { flushing = null; }));
  }
  const transient = (e) => !!e.offline || (e.status >= 500 && e.status < 600);
  async function doFlush(opts) {
    const patch = pendingPatch; pendingPatch = {};
    if (!Object.keys(patch).length) return;
    clearTimeout(retryTimer); retryTimer = null;
    if (!opts.keepalive) status("saving");
    try { await req("PUT", "/api/settings", patch, opts.keepalive ? { keepalive: true } : {}); retryDelay = 5000; blocked = false; status("saved"); }
    catch (e) {
      status("error", e.message);
      if (e.signedOut) { Object.assign(pendingPatch, patch, pendingPatch); return; }
      if (e.cancelled || e.status === 403) { blocked = true; Object.assign(pendingPatch, patch, pendingPatch); return; }
      if (e.status >= 400 && e.status < 500) return;   // rejected for good: don't resend it with every later save
      Object.assign(pendingPatch, patch, pendingPatch);
      if (transient(e) && !opts.keepalive) {
        retryTimer = setTimeout(() => { retryTimer = null; retryPending(); }, retryDelay);
        retryDelay = Math.min(retryDelay * 2, 60000);
      }
    }
  }
  function retryPending() {
    if (blocked || !Object.keys(pendingPatch).length) return;
    clearTimeout(saveTimer);
    flushSettings();
  }
  function flushOnLeave() {
    if (blocked || !Object.keys(pendingPatch).length) return;
    clearTimeout(saveTimer);
    flushSettings({ keepalive: true });
  }
  addEventListener("online", retryPending);
  addEventListener("pagehide", flushOnLeave);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") flushOnLeave();
    else retryPending();
  });
  let saveState = { state: "idle" };
  function status(state, msg) { saveState = { state, msg }; emit(); }
  function emit() { for (const fn of listeners) try { fn(settings, saveState); } catch (e) { console.error(e); } }

  // ------------------------------------------------------------ profiles and their memories
  const P = (pid) => `/api/profiles/${encodeURIComponent(pid)}`;
  const listMemories = (pid) => req("GET", `${P(pid)}/memories`).then((r) => r.memories);
  const greetingLine = (pid) => req("GET", `${P(pid)}/greeting`).then((r) => r.line || "");
  const addMemory = (pid, text) => req("POST", `${P(pid)}/memories`, { text });
  const deleteMemory = (pid, id) => req("DELETE", `${P(pid)}/memories/${id}`);
  const clearMemories = (pid) => req("DELETE", `${P(pid)}/memories`);
  // suggestions waiting for the user's OK (see learning.js)
  const listProposals = () => req("GET", "/api/proposals");
  const approveProposal = (id, text) => req("POST", `/api/proposals/${encodeURIComponent(id)}/approve`, text == null ? {} : { text });
  const dismissProposal = (id) => req("POST", `/api/proposals/${encodeURIComponent(id)}/dismiss`, {});
  const decideProposals = (decisions, chat) => req("POST", "/api/proposals/decide", { decisions, ...(chat ? { chat } : {}) });
  async function deleteProfile(pid) {
    clearTimeout(saveTimer);
    await flushSettings();  // an unsent edit must not bring the profile back
    settings = merge(DEFAULT_SETTINGS, await req("DELETE", P(pid)));
    writeCache({ settings });
    emit();
    return settings;
  }

  // ------------------------------------------------------------ reminders sent and not dismissed yet
  const dueReminders = () => req("GET", "/api/routines/unseen").then((r) => r.reminders);
  const dismissReminder = (id) => req("POST", `/api/routines/${encodeURIComponent(id)}/seen`, {});

  // ------------------------------------------------------------ tool approvals in a reply
  const answerApproval = (job, call, decision) => req("POST", `/api/jobs/${encodeURIComponent(job)}/approve`, { call, decision });

  // ------------------------------------------------------------ local cache
  function readCache() { try { return JSON.parse(localStorage.getItem(acct(CACHE))) || {}; } catch { return {}; } }
  let expired = false;   // signed out: no chats are written back to this device
  function writeCache(part) {
    if (expired) return;
    const c = { ...readCache(), ...part };
    try { localStorage.setItem(acct(CACHE), JSON.stringify(c)); }
    catch { try { delete c.docs; localStorage.setItem(acct(CACHE), JSON.stringify(c)); } catch {} }
    const theme = part.settings?.display?.theme;   // for the sign-in page, which doesn't know the account
    if (theme && acct(CACHE) !== CACHE) { try { localStorage.setItem(CACHE, JSON.stringify({ settings: { display: { theme } } })); } catch {} }
  }
  // the session ended: the chats leave this device; unsent text stays, under its account
  addEventListener("shiel:signedout", () => {
    expired = true;
    try { localStorage.removeItem(acct(CACHE)); } catch {}
  });

  // ------------------------------------------------------------ chats
  const TRANSIENT = ["thinkingOpen", "reconnecting", "thinkingLive", "seen", "_local", "cancelRequested"];
  // also the messages kept with earlier versions of an edited message (alts[k].tail), at any depth
  function cleanMsg(m) {
    const x = { ...m };
    for (const k of TRANSIENT) delete x[k];
    if (x.role === "user" && Array.isArray(x.alts)) {
      x.alts = x.alts.map((a) => (a && Array.isArray(a.tail) ? { ...a, tail: a.tail.map(cleanMsg) } : a));
    }
    return x;
  }
  function clean(chat) {
    const c = { ...chat, messages: chat.messages.map(cleanMsg) };
    delete c.rev; delete c._loaded;
    return c;
  }

  const listChats = () => req("GET", "/api/chats").then((r) => r.chats);
  const getChat = (id) => req("GET", `/api/chats/${encodeURIComponent(id)}`);
  const deleteChat = (id) => req("DELETE", `/api/chats/${encodeURIComponent(id)}`);
  const deleteAllChats = () => req("DELETE", "/api/chats");

  // Saves the chat; on a conflict the caller gets {conflict: serverDoc}, if it was deleted elsewhere {gone: true}.
  async function putChat(chat) {
    try {
      const r = await req("PUT", `/api/chats/${encodeURIComponent(chat.id)}`, { chat: clean(chat), rev: chat.rev || 0 });
      chat.rev = r.rev;
      return { ok: true };
    } catch (e) {
      if (e.status === 409 && e.data?.chat) return { conflict: e.data.chat };
      if (e.status === 409 && e.data?.error === "gone") return { gone: true };   // deleted on another device
      throw e;
    }
  }

  // refreshCtx: take the profile's memory and skills afresh for this chat (else they stay as they were
  // on its first turn, so the model server can reuse its cache of the conversation)
  async function startJob(chat, assistantId, web, params, { refreshCtx = false } = {}) {
    try {
      const { mode, ...rest } = params || {};   // mode (Fast / Balanced / Quality) is read by the server, never sent upstream
      const body = { chat: clean(chat), rev: chat.rev || 0, assistant_id: assistantId, web, params: rest };
      if (mode) body.mode = mode;
      // this device's time zone and clock: reminders and routines use them (routines.js; the server keeps the zone)
      try {
        body.tz = Intl.DateTimeFormat().resolvedOptions().timeZone || undefined;
        const hc = new Intl.DateTimeFormat(undefined, { hour: "numeric" }).resolvedOptions().hourCycle;
        body.clock = hc === "h11" || hc === "h12" ? "12" : "24";
      } catch {}
      if (refreshCtx) body.refresh_ctx = true;
      const r = await req("POST", "/api/jobs", body);
      chat.rev = r.rev;
      return r;
    } catch (e) {
      if (e.status === 409 && e.data?.chat) return { conflict: e.data.chat };
      if (e.status === 409 && e.data?.error === "gone") return { gone: true };   // deleted on another device
      throw e;
    }
  }

  // ------------------------------------------------------------ files
  async function upload(blob, name, extraHeaders = {}) {
    return req("POST", "/api/files", blob, {
      headers: { "Content-Type": blob.type || "application/octet-stream", "X-File-Name": encodeURIComponent(name), ...extraHeaders },
    });
  }

  const fileUrl = (id, opts = {}) => `/api/files/${encodeURIComponent(id)}${opts.download ? "?download=1" : ""}`;
  // Pictures load only through addresses the server signed ("/api/img?u=…&s=…"), uploads, or
  // YouTube thumbnails; any other URL gives "" so the page never fetches an arbitrary address.
  const YT_THUMB = /^https:\/\/i\.ytimg\.com\/vi\/[\w-]{11}\/hqdefault\.jpg$/;
  const imgUrl = (url, w) => {
    if (!url) return "";
    if (url.startsWith("/api/img?")) return url + (w ? `&w=${w}` : "");
    if (/^(data:image\/|blob:|\/api\/files\/)/.test(url)) return url;
    if (YT_THUMB.test(url)) return `/api/img?u=${encodeURIComponent(url)}${w ? `&w=${w}` : ""}`;
    return "";
  };

  // ------------------------------------------------------------ one-time import of browser-only chats
  const OLD_CHATS = "shiel.chats.v1";
  async function importLocalChats(onProgress) {
    let old;
    try { old = JSON.parse(localStorage.getItem(acct(OLD_CHATS))); } catch { return 0; }
    if (!Array.isArray(old) || !old.length) return 0;
    let done = 0;
    const failed = [];
    for (const c of old) {
      if (!c?.id || !c.messages?.length) continue;
      let imageFailed = false;
      const messages = [];
      let n = 0;
      for (const m of c.messages) {
        const id = `${c.id}-${n++}`;
        if (m.role === "user") {
          const files = [];
          for (const [i, src] of (m.images || []).entries()) {
            try {
              const blob = await (await fetch(src)).blob();
              const f = await upload(blob, `image-${i + 1}.jpg`);
              files.push(fileRef(f));
            } catch (e) { imageFailed = true; if (e.offline || e.signedOut) break; }
          }
          messages.push({ id, role: "user", text: m.text || "", files });
        } else {
          const a = { id, role: "assistant", content: m.content || "" };
          for (const k of ["reasoning", "steps", "thinkMs", "tps", "lora", "stopped", "error"]) if (m[k]) a[k] = m[k];
          if (m.streaming) { a.error = "This reply was still being written when chats moved to your account."; }
          messages.push(a);
        }
      }
      const chat = { id: c.id, title: c.title || "Chat", created: c.created || Date.now(), updated: c.updated || Date.now(), messages };
      let saved = false;
      if (!imageFailed) {
        try { const r = await putChat(chat); saved = !!(r.ok || r.conflict); if (r.ok) done++; }  // conflict: already imported
        catch {}
      }
      if (!saved) failed.push(c);
      onProgress?.(done, old.length);
    }
    // Only chats confirmed on the server leave this browser; the rest stay for the next visit.
    try {
      if (failed.length) localStorage.setItem(acct(OLD_CHATS), JSON.stringify(failed));
      else localStorage.removeItem(acct(OLD_CHATS));
    } catch {}
    return done;
  }

  function fileRef(f) {
    const r = { id: f.id, name: f.name, kind: f.kind, size: f.size };
    for (const k of ["w", "h", "pages", "chars", "lines", "note", "mime"]) if (f[k] !== undefined) r[k] = f[k];
    return r;
  }

  // Sign-out: removes this account's data from the device (chat cache, settings, drafts, queues, Code and
  // image state). Only the theme survives, so the login page keeps its look.
  const LOCAL_KEYS = ["shiel.chatDrafts.v1", "shiel.chatQueues.v1", "shiel.chatOutbox.v1", "shiel.codeDrafts.v1",
                      "shiel.codeQueues.v1", "shiel.chats.v1", "shiel.image.v1", "code.project", "code.prefs", "code.collapsed"];
  function wipeLocal() {
    let theme;
    try { theme = readCache().settings?.display?.theme; } catch {}
    try { localStorage.removeItem(acct(CACHE)); } catch {}
    for (const k of LOCAL_KEYS) { try { localStorage.removeItem(acct(k)); localStorage.removeItem(k); } catch {} }
    if (theme) { try { localStorage.setItem(CACHE, JSON.stringify({ settings: { display: { theme } } })); } catch {} }
  }

  window.Api = {
    req, DEFAULT_SETTINGS, wipeLocal,
    get settings() { return settings; },
    loadSettings, setSettings, flushSettings,
    onSettings(fn) { listeners.add(fn); fn(settings, saveState); return () => listeners.delete(fn); },
    readCache, writeCache,
    listChats, getChat, putChat, deleteChat, deleteAllChats, startJob, clean,
    upload, fileRef, fileUrl, imgUrl, importLocalChats,
    listMemories, greetingLine, addMemory, deleteMemory, clearMemories, deleteProfile,
    listProposals, approveProposal, dismissProposal, decideProposals,
    dueReminders, dismissReminder, answerApproval,
  };
})();
