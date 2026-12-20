// What's running, waiting for you or newly finished, across chats, Code sessions and Image mode
// (window.Activity), and push notifications on this device (window.Push).
//
// Activity follows the server with a long poll (GET /api/activity?v=N) while the page is visible.
// Pages say which item they show (Activity.view); a finished item counts as seen once it is shown
// in a visible page, on any device. Presence: while the page is in use (visible, focused, touched
// in the last two minutes) it tells the server, which then holds back pushes.
(() => {
  "use strict";

  // ------------------------------------------------------------ activity
  const items = new Map();
  const viewing = { chat: null, code: null, image: "image" };
  const listeners = new Set();
  let v = -1, ctl = null, wake = null, primed = false;

  const device = (() => {
    let id = localStorage.getItem("shiel.device");
    if (!id) { id = Math.random().toString(36).slice(2, 12); localStorage.setItem("shiel.device", id); }
    return id;
  })();

  const visible = () => document.visibilityState === "visible";
  const currentMode = () => ((document.body.dataset.page === "settings" || document.body.dataset.page === "archive" || document.body.dataset.page === "memory") ? null : document.body.dataset.mode || "chat");
  const kindOf = (key) => String(key).split(":")[0];

  // "waiting" | "running" | "done" | "error" (finished, not seen yet) | null
  function mark(key) {
    const it = items.get(key);
    if (!it) return null;
    if (it.state === "running" || it.state === "waiting") return it.state;
    return it.seen ? null : it.state;
  }

  function summary(kind, { except } = {}) {
    let best = null;
    const rank = { waiting: 3, error: 2, done: 2, running: 1 };
    for (const it of items.values()) {
      if (kindOf(it.key) !== kind || it.key === except) continue;
      const m = mark(it.key);
      if (m && (!best || rank[m] > rank[best])) best = m;
    }
    return best;
  }

  function apply(list) {
    const before = new Map([...items].map(([k, it]) => [k, it.state]));
    items.clear();
    for (const it of list || []) items.set(it.key, it);
    // finished since the last look (not on the first load): worth a card for a while
    const now = Date.now();
    for (const it of items.values()) {
      if ((it.state === "done" || it.state === "error") && !it.seen && primed && before.get(it.key) !== it.state) {
        fresh.set(shutId(it), now + FRESH_MS);
      }
    }
    primed = true;
    seeViewed();
    emit();
  }

  function isViewed(key) {
    const m = currentMode();
    return !!m && viewing[m] === key;
  }

  function seeViewed() {
    if (!visible()) return;
    const key = viewing[currentMode()];
    const it = key && items.get(key);
    if (!it || it.seen || (it.state !== "done" && it.state !== "error")) return;
    it.seen = true;
    window.Api.req("POST", "/api/activity/seen", { key }).catch(() => {});
  }

  function emit() {
    paintTabs();
    paintBadge();
    paintNotices();
    for (const fn of listeners) { try { fn(); } catch (e) { console.warn(e); } }
  }

  function paintTabs() {
    const mode = currentMode();
    for (const b of document.querySelectorAll(".modes [data-mode]")) {
      const m = b.dataset.mode === mode ? null : summary(b.dataset.mode);
      setDot(b, m, { chat: "chat", code: "Code session", image: "render" }[b.dataset.mode] || b.dataset.mode);
    }
    // narrow screens: the list is behind the menu button (Code sessions in Code mode, chats otherwise,
    // Image mode included)
    const open = document.getElementById("openDrawer");
    const list = mode === "code" ? "code" : "chat";
    if (open && mode) setDot(open, summary(list, { except: viewing[list] }), list === "code" ? "Code session" : "chat");
  }

  const LABEL = { waiting: "needs approval", running: "is working", done: "has finished", error: "stopped with an error" };
  function setDot(host, m, what) {
    let dot = host.querySelector(":scope > .act-dot");
    if (!m) { dot?.remove(); return; }
    if (!dot) { dot = document.createElement("span"); dot.className = "act-dot"; host.append(dot); }
    dot.dataset.state = m;
    dot.title = `A ${what} ${LABEL[m]}`;
    dot.setAttribute("aria-label", dot.title);
    dot.setAttribute("role", "img");
  }

  function paintBadge() {
    if (!("setAppBadge" in navigator)) return;
    let n = 0;
    for (const it of items.values()) if (it.state === "waiting" || ((it.state === "done" || it.state === "error") && !it.seen)) n++;
    (n ? navigator.setAppBadge(n) : navigator.clearAppBadge()).catch(() => {});
  }

  // ------------------------------------------------------------ prefs
  // Per device: which events show as a card in the app, and which as a system notification (sent by
  // the server while you're away from the app; its copy goes with the push subscription).
  const PREFS = "shiel.notify.prefs";
  const KINDS = ["waiting", "chat", "code", "image", "reminder"];
  function allPrefs() {
    let raw = {};
    try { raw = JSON.parse(localStorage.getItem(PREFS)) || {}; } catch {}
    const done = raw.done !== false;     // saved before the split: {waiting, done}
    const fill = (o, d) => Object.fromEntries(KINDS.map((k) => [k, typeof o?.[k] === "boolean" ? o[k] : d(k)]));
    return {
      system: fill(raw.system, (k) => (k === "waiting" ? raw.waiting !== false : k === "reminder" ? true : done)),
      inapp: fill(raw.inapp, () => true),
    };
  }
  function savePrefs(p) { localStorage.setItem(PREFS, JSON.stringify(p)); }

  // ------------------------------------------------------------ notices
  // Cards for what isn't on screen: a Code session waiting for an OK (until it's answered), and work
  // that finished while the app was open or in the background (for a while). At the bottom of the
  // sidebar where there is one, else under the top bar. A card goes once its item is opened, or when
  // closed; closing hides that one request, not the next one. The installed app's first launch adds
  // one offering system notifications, and the app's own short messages (Notices.flash) use the same
  // card for a few seconds.
  const FRESH_MS = 12000;
  const fresh = new Map();      // shutId -> show until (ms)
  let freshTimer = 0;
  const SHUT = "shiel.notices.shut";
  const shut = new Set((() => { try { return JSON.parse(sessionStorage.getItem(SHUT)) || []; } catch { return []; } })());
  const shutId = (it) => `${it.key}@${it.at || 0}`;
  const wide = matchMedia("(min-width: 861px)");
  let box = null;

  const svg = (d) => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${d}"/></svg>`;
  const go = (it) => { nav((it.url || "/").replace(/^\/?/, "")); window.appShell?.closeDrawer?.(); };

  function noticeHost() {
    const drawer = document.getElementById("drawer");
    // the sidebar, when it's on screen as a column (narrow screens slide it away; Image mode hides it)
    if (wide.matches && drawer && getComputedStyle(drawer).display !== "none") return drawer;
    return document.body;
  }

  function place() {
    if (!box) return;
    const host = noticeHost();
    const docked = host !== document.body;
    if (docked) {
      const foot = host.querySelector(":scope > .drawer-foot, :scope > .account");
      if (box.parentNode !== host || box.nextElementSibling !== foot) host.insertBefore(box, foot);
    } else if (box.parentNode !== document.body) document.body.append(box);
    box.classList.toggle("docked", docked);
    if (!docked) {
      const bar = document.querySelector(".topbar");
      let bottom = bar && bar.offsetParent ? bar.getBoundingClientRect().bottom : 0;
      // on a phone the open chat's or Code session's title bar holds the rename and (i) Session details taps:
      // the card sits under it rather than over it
      if (!wide.matches) {
        const head = document.querySelector("#chatTitle:not([hidden]), #view-code .code-session:not([hidden])");
        const r = head && head.offsetParent ? head.getBoundingClientRect() : null;
        if (r && r.height && r.bottom > bottom && r.top < innerHeight / 2) bottom = r.bottom;
      }
      box.style.setProperty("--notice-top", `${Math.max(0, Math.round(bottom))}px`);
    }
  }
  // the title bar comes and goes with the open view: while a card floats, follow it
  setInterval(() => { if (box?.childElementCount && !document.hidden && !box.classList.contains("docked")) place(); }, 400);

  function noticeCard(it) {
    const card = document.createElement("div");
    card.className = "notice";
    card.dataset.key = it.key;
    card.dataset.state = it.state;
    const kind = kindOf(it.key);
    const title = it.title || (kind === "chat" ? "A chat" : kind === "image" ? "Image" : kind === "reminder" ? "Reminder" : "A Code session");
    const ask = it.state === "waiting" ? String(it.body || "").replace(/^(?:Needs your OK|Approval needed)\.\s*/, "") : String(it.body || "");
    // a small mark in the state's colour, then what it is and what happened, then Open and close
    const lead = document.createElement("span");
    lead.className = "notice-mark";
    lead.setAttribute("aria-hidden", "true");
    const open = document.createElement("button");
    open.type = "button";
    open.className = "notice-go";
    open.textContent = "Open";
    open.setAttribute("aria-label", `Open ${title}`);
    const text = document.createElement("p");
    text.className = "notice-text";
    const strong = document.createElement("strong");
    strong.className = "notice-title";
    strong.textContent = title;
    const sub = document.createElement("span");
    sub.className = "notice-sub";
    const said = kind === "reminder" ? "reminder" : it.state === "waiting" && ask.startsWith("Question: ") ? "needs an answer" : LABEL[it.state] || "";
    sub.append(said.charAt(0).toUpperCase() + said.slice(1));    // its own line, so a sentence
    if (ask) { const s = document.createElement("span"); s.className = "notice-ask"; s.textContent = ask; sub.append(s); }
    text.append(strong, " ", sub);
    const x = document.createElement("button");
    x.type = "button";
    x.className = "notice-x";
    x.innerHTML = svg("M6 6l12 12M18 6L6 18");
    x.setAttribute("aria-label", "Close this notice");
    x.dataset.tooltip = "Dismiss";
    let dragged = false;
    // opening it is dealing with it: the card doesn't come back (the dot on its row and tab stays
    // until it's answered)
    const open_ = () => { if (!dragged) { go(items.get(card.dataset.key) || it); dismiss(card, it); } };
    open.addEventListener("click", open_);
    text.addEventListener("click", open_);
    x.addEventListener("click", () => dismiss(card, it));
    swipeUp(card, () => dismiss(card, it), (d) => { dragged = d; });
    card.append(lead, text, open, x);
    return card;
  }

  function dismiss(card, it) {
    const cur = items.get(card.dataset.key) || it;
    shut.add(shutId(cur));
    try { sessionStorage.setItem(SHUT, JSON.stringify([...shut].slice(-50))); } catch {}
    paintNotices();
  }

  // Under the top bar (phones): drag the card up and let go to hide it; a short drag springs back.
  // In the sidebar it stays put.
  function swipeUp(card, done, setDragged) {
    let y0 = 0, t0 = 0, dy = 0, id = null;
    const undocked = () => !card.closest(".notices")?.classList.contains("docked");
    const reset = () => { card.style.transition = ""; card.style.translate = ""; card.style.opacity = ""; };
    card.addEventListener("pointerdown", (e) => {
      if (!undocked() || e.button !== 0 || e.target.closest(".notice-x")) return;
      id = e.pointerId; y0 = e.clientY; t0 = e.timeStamp; dy = 0;
      setDragged(false);
      card.style.transition = "none";
    });
    card.addEventListener("pointermove", (e) => {
      if (e.pointerId !== id) return;
      const raw = e.clientY - y0;
      if (Math.abs(raw) > 6 && !card.hasPointerCapture(id)) { card.setPointerCapture(id); setDragged(true); }
      if (!card.hasPointerCapture(id)) return;
      dy = raw < 0 ? raw : raw * 0.25;           // a little give downwards
      card.style.translate = `0 ${dy}px`;
      card.style.opacity = String(Math.max(0.2, 1 + Math.min(0, dy) / (card.offsetHeight * 1.5)));
    });
    const end = (e) => {
      if (e.pointerId !== id) return;
      id = null;
      const fast = dy < -12 && -dy / Math.max(1, e.timeStamp - t0) > 0.5;   // a flick
      if (dy < -card.offsetHeight * 0.4 || fast) {
        card.style.transition = "translate .18s ease-in, opacity .18s ease-in";
        card.style.translate = `0 ${-card.offsetHeight - 24}px`;
        card.style.opacity = "0";
        setTimeout(done, 170);
      } else {
        card.style.transition = "translate .2s ease-out, opacity .2s ease-out";
        card.style.translate = card.style.opacity = "";
        setTimeout(reset, 220);
      }
      // a drag isn't a tap: let the click that follows it pass without opening
      setTimeout(() => setDragged(false), 0);
    };
    card.addEventListener("pointerup", end);
    card.addEventListener("pointercancel", end);
  }

  // A short message from the app itself ("Link copied", an error, "Session archived · Undo"): the same
  // card, with no item behind it, gone after `ms`. One at a time: a new message replaces the last one,
  // as the old toast did. A pointer over it or focus inside it holds it on screen.
  const FLASH_KEY = "__flash";
  let flashMsg = null, flashTimer = 0, flashSeq = 0;
  function flash(text, { error = false, ms = 4000, action = null } = {}) {
    clearTimeout(flashTimer);
    flashMsg = { text: String(text ?? ""), error: !!error, ms, action, n: ++flashSeq };
    armFlash(ms);
    paintNotices();
  }
  function armFlash(ms) {
    clearTimeout(flashTimer);
    if (!flashMsg || ms === Infinity) return;
    const n = flashMsg.n;
    flashTimer = setTimeout(() => {
      const c = box?.querySelector(`:scope > [data-key="${FLASH_KEY}"][data-n="${n}"]`);
      if (c && (c.matches(":hover") || c.contains(document.activeElement))) { armFlash(1500); return; }
      if (flashMsg?.n === n) { flashMsg = null; paintNotices(); }
    }, ms);
  }
  function unflash(n) {
    if (flashMsg?.n !== n) return;
    clearTimeout(flashTimer);
    flashMsg = null;
    paintNotices();
  }
  function flashCard(m) {
    const card = document.createElement("div");
    card.className = "notice notice-flash";
    card.dataset.key = FLASH_KEY;
    card.dataset.state = m.error ? "error" : "info";
    if (m.error) card.setAttribute("role", "alert");
    const lead = document.createElement("span");
    lead.className = "notice-mark";
    lead.setAttribute("aria-hidden", "true");
    const text = document.createElement("p");
    text.className = "notice-text notice-msg";
    text.textContent = m.text;
    card.append(lead, text);
    if (m.action) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "notice-go";
      b.textContent = m.action.label;
      b.addEventListener("click", () => { unflash(m.n); m.action.run(); });
      card.append(b);
    }
    const x = document.createElement("button");
    x.type = "button";
    x.className = "notice-x";
    x.innerHTML = svg("M6 6l12 12M18 6L6 18");
    x.setAttribute("aria-label", "Close this notice");
    x.dataset.tooltip = "Dismiss";
    x.addEventListener("click", () => unflash(m.n));
    swipeUp(card, () => unflash(m.n), () => {});
    card.append(x);
    return card;
  }

  function noticeWanted(it, inapp, now) {
    if (isViewed(it.key) || shut.has(shutId(it))) return false;
    if (it.state === "waiting") return inapp.waiting;
    if (it.state !== "done" && it.state !== "error") return false;
    return !it.seen && inapp[kindOf(it.key)] !== false && (fresh.get(shutId(it)) || 0) > now;
  }

  // Cards come and go through Anim: a new one enters ("item", a message "toast"), a retired one leaves, and the
  // cards that stay close the gap with Anim.flip. The state (`shut`, `items`, `flashMsg`) is already updated; this
  // only defers the teardown. A leaving card is taken out of the flow (.notice-out: docked, absolute at the place
  // it was; pinned, laid over the top of the box) so the others can move at once. A card the person already swiped
  // away has left the screen, and just goes. A card wanted again mid-exit comes back from where it is (revive).
  const presetOf = (c) => (c.dataset.key === FLASH_KEY ? "toast" : "item");
  const leftAt = new WeakMap();   // a retired card -> its distance above the box's bottom edge when it left
  const staying = () => [...box.children].filter((x) => !x.inert && !x.classList.contains("notice-out"));
  function retire(cards) {
    cards = cards.filter((c) => !c.inert);
    if (!cards.length) return Promise.resolve();
    if (!window.Anim) { cards.forEach((c) => c.remove()); return Promise.resolve(); }
    const docked = box.classList.contains("docked");
    const rest = staying().filter((x) => !cards.includes(x));
    const edge = box.getBoundingClientRect().bottom;
    const above = cards.map((c) => edge - c.getBoundingClientRect().bottom);    // from the box's bottom: docked, that edge stays put
    const swiped = cards.filter((c) => c.style.opacity === "0");
    // a phone's notices are top-docked and come in from above (dy -12): they leave upward too, like a swipe
    const gone = cards.filter((c) => !swiped.includes(c)).map((c) => Anim.leave(c, presetOf(c), docked ? undefined : { dy: c.dataset.key === FLASH_KEY ? -8 : -4 }));
    cards.forEach((c, i) => leftAt.set(c, above[i]));
    // if everything goes, the cards fade where they are; if some stay, the leaving ones step out of the flow
    // (docked: absolute at the place they were) and the others close the gap
    Anim.flip(rest, () => cards.forEach((c, i) => {
      if (swiped.includes(c)) { c.remove(); return; }
      if (!rest.length) return;
      c.classList.add("notice-out");
      if (docked) c.style.bottom = `${above[i]}px`;
    }));
    return Promise.all(gone).then(() => {});
  }
  function revive(c) {
    if (!c.inert && !c.classList.contains("notice-out")) return;
    const rest = staying();
    const back = () => { c.classList.remove("notice-out"); c.style.removeProperty("bottom"); };
    if (window.Anim) { Anim.enter(c, presetOf(c)); Anim.flip(rest, back); } else back();
  }

  function paintNotices() {
    const now = Date.now();
    const inapp = allPrefs().inapp;
    for (const [id, until] of fresh) if (until <= now) fresh.delete(id);
    const want = [...items.values()].filter((it) => noticeWanted(it, inapp, now)).sort((a, b) => (a.at || 0) - (b.at || 0));
    // repaint when the next finished card is due to go
    clearTimeout(freshTimer);
    const next = Math.min(...want.filter((it) => it.state !== "waiting").map((it) => fresh.get(shutId(it))));
    if (Number.isFinite(next)) freshTimer = setTimeout(paintNotices, next - now + 50);
    const asking = askDue();
    if (!want.length && !asking && !flashMsg) {
      const b = box;
      if (!b) return;
      b.dataset.more = "";
      retire([...b.children]).then(() => {
        if (box === b && !b.children.length) { b.remove(); box = null; }
      });
      return;
    }
    if (!box) {
      box = document.createElement("section");
      box.className = "notices";
      box.setAttribute("aria-label", "Notices");
      box.setAttribute("aria-live", "polite");
    }
    const keep = new Set(want.map((it) => it.key));
    if (asking) keep.add(ASK_KEY);
    if (flashMsg) keep.add(FLASH_KEY);
    // a new message replaces the card of the last one
    const hadFlash = !!box.querySelector(`:scope > [data-key="${FLASH_KEY}"]:not([inert])`);
    retire([...box.children].filter((c) => !keep.has(c.dataset.key) || (c.dataset.key === FLASH_KEY && c.dataset.n !== String(flashMsg?.n))));
    const order = [], born = [];
    let quiet = false;
    for (const it of want) {
      let c = box.querySelector(`:scope > [data-key="${CSS.escape(it.key)}"]`);
      const sig = `${it.state}|${it.at}|${it.title}|${it.body}`;
      quiet = false;
      if (c && c.dataset.sig !== sig) { c.remove(); c = null; quiet = true; }    // the same card, re-rendered: not an appearance
      if (!c) { c = noticeCard(it); c.dataset.sig = sig; if (!quiet) born.push(c); }
      else revive(c);
      order.push(c);    // oldest first; the newest is last (and the one a phone shows)
    }
    if (asking) {
      let a = box.querySelector(`:scope > [data-key="${ASK_KEY}"]`);
      if (!a) { a = askCard(); born.push(a); } else revive(a);
      order.push(a);
    }
    if (flashMsg) {
      let f = box.querySelector(`:scope > [data-key="${FLASH_KEY}"][data-n="${flashMsg.n}"]`);
      if (!f) { f = flashCard(flashMsg); f.dataset.n = String(flashMsg.n); born.push(f); } else revive(f);
      order.push(f);    // the newest thing said: last, so a phone shows it
    }
    // put the cards in order, moving only what is out of place (a moved node would lose focus)
    order.forEach((c, i) => {
      if (c.parentNode === box) return;
      box.insertBefore(c, order.slice(i + 1).find((x) => x.parentNode === box) || null);
    });
    const here = staying().filter((c) => order.includes(c));
    if (here.some((c, i) => c !== order[i])) order.forEach((c) => box.append(c));
    const live = [...box.children].filter((c) => !c.inert && !c.classList.contains("notice-out"));
    const n = live.length;
    box.dataset.more = n > 1 ? String(n - 1) : "";
    // pinned, only the newest card shows; when it goes, the one under it comes up
    const top = live[live.length - 1];
    const shown = box.querySelector(":scope > [data-top]");
    for (const c of box.children) c.toggleAttribute("data-top", c === top);
    live.forEach((c, i) => c.toggleAttribute("data-over", i < n - 3));    // docked: three cards at most
    place();
    const docked = box.classList.contains("docked");
    // a card that is leaving while another comes in (a new message replacing the last) must not share the flow
    // with it, or the newcomer shoves it aside: lay it out of the flow, where it was, to fade in place
    if (born.length) for (const c of [...box.children]) {
      if (!c.inert || c.classList.contains("notice-out") || !leftAt.has(c)) continue;
      c.classList.add("notice-out");
      if (docked) c.style.bottom = `${leftAt.get(c)}px`;
    }
    if (window.Anim) {
      for (const c of born) Anim.enter(c, presetOf(c), { dy: docked ? (c.dataset.key === FLASH_KEY && hadFlash ? 8 : undefined) : -12 });
      if (!docked && top && shown && shown !== top && !born.includes(top)) Anim.enter(top, presetOf(top), { dy: -12 });
    }
  }

  // First launch of the installed app: offer system notifications. Browsers show their permission
  // dialog only from a tap (iOS insists), so this card's button is what opens it.
  const ASKED = "shiel.notify.asked", ASK_KEY = "__ask";
  let askReady = false;
  function askDue() {
    const P = window.Push;
    return askReady && !!P && P.supported && P.standalone && P.permission() === "default" && !localStorage.getItem(ASKED);
  }
  function askCard() {
    const card = document.createElement("div");
    card.className = "notice notice-offer";
    card.dataset.key = ASK_KEY;
    const lead = document.createElement("span");
    lead.className = "notice-mark door";      // Shiel's own doorway: the offer comes from the app itself
    lead.setAttribute("aria-hidden", "true");
    const text = document.createElement("p");
    text.className = "notice-text";
    const strong = document.createElement("strong");
    strong.className = "notice-title";
    strong.textContent = "Turn on notifications?";
    const sub = document.createElement("span");
    sub.className = "notice-sub";
    sub.textContent = "Get notified when Shiel needs approval or finishes a task, even when the app is closed.";
    text.append(strong, " ", sub);
    const later = document.createElement("button");
    later.type = "button"; later.className = "notice-btn"; later.textContent = "Not now";
    const yes = document.createElement("button");
    yes.type = "button"; yes.className = "notice-btn primary"; yes.textContent = "Turn on";
    const acts = document.createElement("div");
    acts.className = "notice-actions";
    acts.append(later, yes);
    const done = (msg, opts) => { localStorage.setItem(ASKED, String(Date.now())); paintNotices(); if (msg) flash(msg, opts); };
    const notNow = () => done("You can turn them on any time in Settings, under Notifications.");
    later.addEventListener("click", notNow);
    yes.addEventListener("click", async () => {
      yes.disabled = later.disabled = true;
      try { await window.Push.enable(); done("Notifications are on for this device."); }
      catch (e) { done(e.message, { error: true, ms: 7000 }); }
    });
    swipeUp(card, notNow, () => {});
    card.append(lead, text, acts);
    return card;
  }
  // the app's own short messages (app.js `appShell.toast` comes here)
  window.Notices = { flash, clear: () => flashMsg && unflash(flashMsg.n) };
  wide.addEventListener("change", place);
  addEventListener("resize", () => { if (box && !box.classList.contains("docked")) place(); });

  async function loop() {
    let failures = 0;
    for (;;) {
      if (!visible()) await new Promise((res) => { wake = res; });
      wake = null;
      ctl = new AbortController();
      try {
        const d = await window.Api.req("GET", `/api/activity?v=${v}`, undefined, { signal: ctl.signal });
        failures = 0;
        const changed = d.v !== v;
        v = d.v;
        if (changed) apply(d.items);
      } catch (e) {
        if (e.signedOut) { await new Promise((res) => setTimeout(res, 60000)); continue; }
        if (ctl.signal.aborted) continue;
        failures++;
        await new Promise((res) => { wake = res; setTimeout(res, Math.min(2000 * 2 ** failures, 30000)); });
      }
    }
  }
  function refresh() { v = -1; ctl?.abort(); wake?.(); }

  // ------------------------------------------------------------ presence
  let lastInput = Date.now(), sentActive = false, presenceT = 0;
  const inUse = () => visible() && document.hasFocus() && Date.now() - lastInput < 120000;
  function presence(force) {
    const active = inUse();
    if (!active && !sentActive && !force) return;
    sentActive = active;
    fetch("/api/presence", { method: "POST", keepalive: true, cache: "no-store", redirect: "manual",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ active, device }) }).catch(() => {});
  }
  for (const ev of ["pointerdown", "keydown", "wheel", "touchstart"]) {
    addEventListener(ev, () => { const was = inUse(); lastInput = Date.now(); if (!was) presence(); }, { passive: true, capture: true });
  }
  addEventListener("focus", () => { presence(); seeViewed(); });
  addEventListener("blur", () => presence(true));
  document.addEventListener("visibilitychange", () => {
    presence(true);
    if (visible()) { refresh(); seeViewed(); }
    else ctl?.abort();
  });
  addEventListener("pagehide", () => { sentActive = true; presenceOff(); });
  function presenceOff() { if (sentActive) { sentActive = false; fetch("/api/presence", { method: "POST", keepalive: true, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ active: false, device }) }).catch(() => {}); } }
  setInterval(() => { if (inUse()) presence(); else if (sentActive) presence(true); }, 20000);

  addEventListener("modechange", () => { seeViewed(); emit(); });
  addEventListener("hashchange", () => setTimeout(() => { seeViewed(); emit(); }, 0));

  window.Activity = {
    mark, summary, refresh,
    get: (key) => items.get(key) || null,
    // "Mark as read": a finished item counts as seen now
    markSeen(key) {
      const it = items.get(key);
      if (!it || it.seen || (it.state !== "done" && it.state !== "error")) return;
      it.seen = true;
      window.Api.req("POST", "/api/activity/seen", { key }).catch(() => {});
      emit();
    },
    // finished but not seen yet: what "Mark all as read" clears (waiting items stay until answered)
    unread() {
      let n = 0;
      for (const it of items.values()) if ((it.state === "done" || it.state === "error") && !it.seen) n++;
      return n;
    },
    // "Mark everything as read": every finished item counts as seen now, here and on the server.
    // Returns how many the server marked; a failed call puts the local marks back and throws.
    async markAllSeen() {
      const marked = [];
      for (const it of items.values()) {
        if (it.seen || (it.state !== "done" && it.state !== "error")) continue;
        it.seen = true;
        marked.push(it);
      }
      emit();
      try {
        return (await window.Api.req("POST", "/api/activity/seen-all", {}))?.ok ?? 0;
      } catch (e) {
        for (const it of marked) it.seen = false;
        emit();
        throw e;
      }
    },
    // a page shows this item now (key null: nothing in particular)
    view(mode, key) { if (viewing[mode] === key) return; viewing[mode] = key; seeViewed(); emit(); },
    on(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    LABEL,
  };

  // ------------------------------------------------------------ push
  const ua = navigator.userAgent;
  const isIOS = /iPad|iPhone|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window && isSecureContext;
  let reg = null;

  function deviceName() {
    const os = isIOS ? (/iPad/.test(ua) || !/iPhone|iPod/.test(ua) ? "iPad" : "iPhone") : /Android/.test(ua) ? "Android" :
      /Mac/.test(ua) ? "Mac" : /Windows/.test(ua) ? "Windows" : /Linux/.test(ua) ? "Linux" : "this device";
    const br = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome" : /Safari\//.test(ua) ? "Safari" : "Browser";
    return `${standalone ? "Shiel app" : br} on ${os}`;
  }
  const prefs = () => allPrefs().system;
  const keyBytes = (k) => Uint8Array.from(atob(k.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const sameKey = (a, b) => a && b && a.byteLength === b.byteLength && new Uint8Array(a).every((x, i) => x === b[i]);

  async function registration() {
    if (!supported) return null;
    if (!reg) reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    return reg;
  }

  async function currentSub() {
    const r = await registration();
    return r ? r.pushManager.getSubscription() : null;
  }

  async function send(sub, p = prefs()) {
    return window.Api.req("POST", "/api/push/subscribe", { subscription: sub.toJSON(), device: deviceName(), prefs: p });
  }

  async function subscribe() {
    const r = await registration();
    const { key } = await window.Api.req("GET", "/api/push/key");
    const want = keyBytes(key);
    let sub = await r.pushManager.getSubscription();
    if (sub && !sameKey(sub.options?.applicationServerKey, want)) { await sub.unsubscribe(); sub = null; }
    if (!sub) sub = await r.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: want });
    await send(sub);
    return sub;
  }

  window.Push = {
    supported, isIOS, standalone,
    // iPhone and iPad send web pushes only to apps added to the Home Screen
    needsInstall: isIOS && !standalone,
    permission: () => (supported ? Notification.permission : "unsupported"),
    prefs,
    async status() {
      const sub = supported && Notification.permission === "granted" ? await currentSub().catch(() => null) : null;
      return { on: !!sub, permission: this.permission(), prefs: prefs() };
    },
    // call straight from a click: browsers only ask for permission after a user gesture
    async enable() {
      if (!supported) throw new Error("This browser can't show notifications from websites.");
      const perm = await Notification.requestPermission();
      if (perm !== "granted") throw new Error(perm === "denied"
        ? "Notifications are blocked for this site. Allow them in your browser's or device's settings, then try again."
        : "Notifications weren't allowed.");
      await subscribe();
    },
    async disable() {
      const sub = await currentSub();
      if (!sub) return;
      await window.Api.req("POST", "/api/push/unsubscribe", { endpoint: sub.endpoint }).catch(() => {});
      await sub.unsubscribe();
    },
    // Sign-out: drops this device's subscription so the account's pushes stop here. Never blocks or throws.
    async release() {
      try { await Promise.race([this.disable(), new Promise((r) => setTimeout(r, 3000))]); } catch {}
    },
    allPrefs,
    // channel "inapp" or "system"; kind "waiting", "chat", "code", "image" or "reminder"
    async setPref(channel, kind, value) {
      const all = allPrefs();
      all[channel] = { ...all[channel], [kind]: !!value };
      savePrefs(all);
      if (channel === "inapp") { paintNotices(); return; }
      const sub = await currentSub();
      if (sub) await send(sub, all.system);
    },
    async test() {
      const sub = await currentSub();
      if (!sub) throw new Error("Turn notifications on first.");
      await window.Api.req("POST", "/api/push/test", { endpoint: sub.endpoint });
    },
  };

  // ------------------------------------------------------------ start
  if (supported) {
    registration().then(async () => {
      // keep the server's copy of this device's subscription current (it may have been dropped,
      // or the server's key replaced)
      if (Notification.permission === "granted" && await currentSub()) await subscribe();
    }).catch((e) => console.warn("push", e));
    navigator.serviceWorker.addEventListener("message", (e) => {
      if (e.data?.type === "open" && typeof e.data.hash === "string") {
        if (location.hash !== e.data.hash) nav(e.data.hash); else refresh();
      }
    });
  }
  const begin = () => {
    loop(); presence();
    // the offer waits a moment, so it doesn't land on top of the app opening
    setTimeout(() => { askReady = true; paintNotices(); }, 1500);
  };
  if (document.readyState === "loading") addEventListener("DOMContentLoaded", begin); else begin();
})();
