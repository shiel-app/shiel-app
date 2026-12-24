// Side panel shell: the Show/Hide sidebar and Show/Hide panel buttons in the strip, and the right-hand
// panel tile that panel-chat.js, panel-code.js and (Image mode, Create) image.js fill.
//
// ONE PERSISTENT PANEL. On a wide screen (min-width 861px) the panel is a single column beside the work area
// with ONE saved preference, localStorage shiel.panel ("1" | "0"; first run it is taken from the old
// shiel.panel.chat / shiel.panel.code keys: "1" if either was "1"). Switching mode while the panel is wanted
// does not move the column: the track stays open and only the content cross-fades (the outgoing pane stays
// in the DOM, pointer-events none, until its fade ends; the incoming one fades in with a 6px rise; the
// header title does the same; Anim "item" drives both; prefers-reduced-motion: instant). The track itself opens
// and closes with a CSS transition on grid-template-columns: a short tween (--sp-dur, 280 ms, on the design
// --ease; sidepanel.css), not a spring, because a layout property never runs on the compositor and every
// frame re-lays out the work area, so a spring's long tail would only add main-thread frames. Interruptible,
// no bounce. The phone card uses Anim "sheet".
//
// AVAILABILITY. The panel (and #panelToggle, and on phones the round #panelInfo button) only exists when there
// is a subject to show:
//   chat   an existing chat   (window "shiel:chatstate" detail.id non-null; window.appShell.chatState() at load)
//   code   an open session    (window "shiel:codestate" detail.sid non-null; window.CodeView.state() at load)
//   image  Create section on a wide screen (body[data-mode="image"][data-img-section="create"], >= 861px)
//   never  Settings, Image Gallery/LoRAs, phone Image mode
// While unavailable #panelToggle is visibility:hidden + aria-hidden (the strip does not shift), #panelInfo is
// display:none, and the track closes (animating the width when it was open) WITHOUT touching shiel.panel, so
// it reopens by itself with the next existing chat/session. Image Create forces the panel open whatever the
// preference: #panelToggle stays but is aria-disabled, pressed, titled "Generation controls", and the
// header's close button goes away; nothing is saved. Leaving Image returns to the saved preference.
//
// Phone (max-width 860px): the strip buttons stay away; #panelInfo (top right of the response window, only
// when there is an existing chat/session) opens the same panel as a bottom card over a scrim. That state is
// never saved: the card always starts closed, closes on the scrim, the close button and Escape, on a mode
// or subject change, and when the window crosses 861px (the saved preference then applies).
//
// Image mode: #sidebarToggle (and Cmd/Ctrl+B) is the plain sidebar toggle, as in Chat and Code, in every
// section. The drawer holds #drawerImage (image.js moves the Queue tile in) in Create, Gallery and LoRAs;
// the panel (generation controls) is Create only, so in Gallery and LoRAs its track closes and .main takes
// the freed width. The Create/Gallery/LoRAs switch is not here: it is .img-bar inside #view-image, under the
// strip in the centre column.
//
//   window.SidePanel = { register(mode, provider), open(), close(), toggle(), get isOpen(), refresh(), setTitle(text) }
//   mode      "chat" | "code" | "image"
//   provider  { title: "string", mount(bodyEl) {}, show() {}, hide() {}, refresh() {} }   (all optional but title)
//
// mount(bodyEl) runs once per mode, the first time that mode's panel is showing; bodyEl is the provider's
// own container (only the current mode's is displayed). show() follows every time the panel becomes visible
// for that mode (opened, or the mode switched to it while open); hide() when it stops being visible (closed,
// made unavailable, mode switched away, window narrowed), at the start of a mode switch's fade. refresh()
// runs for the header's refresh button and for SidePanel.refresh(), only while the provider is showing.
// open()/close()/toggle() act on the saved preference (phone: the card) and do nothing while the panel is
// unavailable or forced open. isOpen is true while the panel is actually visible. Events on window:
// "sidepanel:open" / "sidepanel:close", detail { mode }, fired as visibility changes (a mode switch with the
// panel open fires close then open).
//
// Saved in localStorage: shiel.sidebar ("hidden" | "shown"), shiel.panel ("1" | "0").
// State for the CSS is on <html>: data-sidebar="shown|hidden", data-panel="open|closed" (the track; open
// also while it is the phone card), data-panel-avail="1|0" (there is a panel to show). image.js feeds in
// body[data-img-section] ("create" | "gallery" | "loras", plus a window "imagesection" event).
(() => {
  "use strict";

  const root = document.documentElement;
  const body = document.body;
  const $ = (s) => document.querySelector(s);
  const els = {
    sidebarBtn: $("#sidebarToggle"), panelBtn: $("#panelToggle"), drawer: $("#drawer"),
    info: $("#panelInfo"), scrim: $("#panelScrim"),
    panel: $("#sidePanel"), body: $("#sidePanelBody"), title: $("#sidePanelTitle"),
    refresh: $("#sidePanelRefresh"), close: $("#sidePanelClose"),
  };
  if (!els.panel || !els.body) return;

  const KEYS = { sidebar: "shiel.sidebar", panel: "shiel.panel" };
  const wide = matchMedia("(min-width: 861px)");
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  const MOD = isMac ? "⌘" : "Ctrl+";
  const read = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
  const write = (k, v) => { try { localStorage.setItem(k, v); } catch {} };

  // ------------------------------------------------------------------ state
  let sidebarShown = read(KEYS.sidebar) !== "hidden";
  let cardMode = null;      // phone: the mode whose panel is open as a card (never saved), or null
  // the one saved preference; first run takes it over from the old per-mode keys (closed if neither was open)
  let prefOpen = (() => {
    const v = read(KEYS.panel);
    if (v === "1" || v === "0") return v === "1";
    const old = read("shiel.panel.chat") === "1" || read("shiel.panel.code") === "1";
    write(KEYS.panel, old ? "1" : "0");
    return old;
  })();
  const subject = { chat: false, code: false };   // is there an existing chat / an open session
  const providers = {};     // mode -> provider
  const panes = {};         // mode -> its container
  const mounted = {};       // mode -> true once mount() ran
  const titles = {};        // mode -> title set with setTitle()
  const leaving = new Set();   // modes whose pane is still fading out (Anim.leave)
  const A = window.Anim;
  let showing = null;       // the mode whose provider is visible right now, or null
  const MODES = ["chat", "code", "image"];

  const has = (v) => v != null && v !== "";
  // from an event's detail, or (no argument) from what app.js / code.js report right now
  function readChat(d) { try { subject.chat = has((d || window.appShell?.chatState?.())?.id); } catch {} }
  function readCode(d) { try { subject.code = has((d || window.CodeView?.state?.())?.sid); } catch {} }
  const readSubjects = () => { readChat(); readCode(); };

  const panelMode = () => {
    const m = body.dataset.mode;
    return MODES.includes(m) ? m : null;
  };
  // the mode whose panel can exist right now: it needs a subject (see the header), and never in Settings
  const availableMode = () => {
    if (body.dataset.page === "settings" || body.dataset.page === "archive" || body.dataset.page === "connectors" || body.dataset.page === "memory") return null;
    const m = panelMode();
    if (m === "chat") return subject.chat ? m : null;
    // The desktop terminal is useful even before a Code session exists.
    if (m === "code") return subject.code || body.classList.contains("shiel-desktop") ? m : null;
    if (m === "image") return wide.matches && body.dataset.imgSection === "create" && !body.dataset.imgNoModel ? m : null;
    return null;
  };
  const BACKGROUND = [$(".topbar"), els.drawer, $(".main")];   // made inert behind the phone card

  // the title is a text span, so the outgoing and incoming titles can cross-fade
  const titleText = document.createElement("span");
  titleText.className = "sp-title-text";
  titleText.textContent = els.title.textContent;
  els.title.replaceChildren(titleText);

  function call(mode, fn) {
    const p = providers[mode];
    if (!p || typeof p[fn] !== "function") return;
    try {
      return p[fn](fn === "mount" ? ensurePane(mode) : undefined);
    } catch (e) { console.error(`SidePanel ${mode}.${fn}`, e); }
  }

  function ensurePane(mode) {
    if (panes[mode]) return panes[mode];
    const pane = document.createElement("div");
    pane.className = "sp-pane";
    pane.dataset.mode = mode;
    pane.hidden = true;
    els.body.append(pane);
    return (panes[mode] = pane);
  }

  function placeholder(mode) {
    const pane = ensurePane(mode);
    if (providers[mode]) { pane.querySelector(":scope > .sp-nothing")?.remove(); return; }
    if (pane.querySelector(":scope > .sp-nothing")) return;
    const p = document.createElement("p");
    p.className = "sp-empty sp-nothing";
    p.textContent = "Nothing to show here yet.";
    pane.append(p);
  }

  function setTitleText(text, swap) {
    const cur = titleText.textContent;
    if (text === cur) return;
    els.title.querySelectorAll(":scope > .sp-title-ghost").forEach((g) => { A?.cancel(g); g.remove(); });
    if (swap) {
      const g = document.createElement("span");
      g.className = "sp-title-text sp-title-ghost";
      g.setAttribute("aria-hidden", "true");
      g.textContent = cur;
      els.title.append(g);
      if (A) A.leave(g, "item"); else g.remove();
      A?.enter(titleText, "item", { dy: 6 });
    }
    titleText.textContent = text;
  }

  function paintHeader(mode, swap) {
    const p = mode && providers[mode];
    setTitleText((mode && titles[mode]) || (typeof p?.title === "string" ? p.title : "Details"), swap);
    els.refresh.hidden = !(p && typeof p.refresh === "function");
    els.close.hidden = mode === "image";   // the generation controls are always there
  }

  // ---- the content transition between two modes (the track stays open)
  function startLeave(mode) {
    const pane = panes[mode];
    if (!pane || pane.hidden) return;
    pane.style.setProperty("--sp-y", els.body.scrollTop + "px");   // it keeps looking scrolled while it fades
    els.body.scrollTop = 0;
    pane.classList.add("sp-leaving");
    leaving.add(mode);
    if (A) A.leave(pane, "item", { then: () => endLeave(mode) }); else endLeave(mode);
  }
  function endLeave(mode) {
    const pane = panes[mode];
    if (!leaving.has(mode)) return;
    leaving.delete(mode);
    if (!pane) return;
    pane.classList.remove("sp-leaving");
    pane.style.removeProperty("--sp-y");
    if (showing !== mode) pane.hidden = true;
  }

  // ------------------------------------------------------------------ sync: make the DOM and the provider match the state
  function sync() {
    const avail = availableMode();
    // Keep the phone control in the active sticky header, below any banner above the thread.
    const infoHost = avail === "code" ? $("#view-code .code-session-in") : avail === "chat" ? $("#chatTitle .chat-title-in") : null;
    if (infoHost && els.info.parentElement !== infoHost) infoHost.append(els.info);
    const w = wide.matches;
    if (w || cardMode !== avail) cardMode = null;   // the card is a phone thing, and only for the mode it was opened in
    const forced = w && avail === "image";          // the generation controls are not optional
    // the mode whose panel should be visible now
    const want = !avail ? null : w ? (forced || prefOpen ? avail : null) : (cardMode === avail ? avail : null);

    let swapFrom = null;
    if (showing && showing !== want) {
      const was = showing;
      showing = null;
      call(was, "hide");
      window.dispatchEvent(new CustomEvent("sidepanel:close", { detail: { mode: was } }));
      if (want && w) swapFrom = was;   // the track stays open: only the content changes
      if (!want && els.panel.contains(document.activeElement)) {
        if (avail && !forced && w) els.panelBtn.focus({ preventScroll: true }); else document.activeElement.blur();
      }
    }

    root.dataset.panel = want ? "open" : "closed";
    root.dataset.panelAvail = avail ? "1" : "0";
    if (want) {
      const swap = !!swapFrom;
      if (swap) startLeave(swapFrom);
      for (const [m, pane] of Object.entries(panes)) if (m !== want && !leaving.has(m)) pane.hidden = true;
      const cameBack = leaving.has(want);   // came straight back: Anim.enter below reverses its fade from where it is
      if (cameBack) { leaving.delete(want); panes[want]?.classList.remove("sp-leaving"); panes[want]?.style.removeProperty("--sp-y"); }
      paintHeader(want, swap);
      placeholder(want);
      const pane = ensurePane(want);
      pane.hidden = false;
      if (swap || cameBack) A?.enter(pane, "item", { dy: 6 });
      if (showing !== want) {
        if (providers[want] && !mounted[want]) { mounted[want] = true; call(want, "mount"); }
        showing = want;
        call(want, "show");
        window.dispatchEvent(new CustomEvent("sidepanel:open", { detail: { mode: want } }));
      }
    }

    syncCard(!!want && !w);
    // the phone's flags pill under the card (CSS shows it): rise in when it appears
    const flags = $(".sp-flags"), flagsOn = !w && !!flags && flags.getClientRects().length > 0;
    if (flagsOn && !flagsWas) A?.enter(flags, "sheet", { dy: "60%" });
    flagsWas = flagsOn;

    // the buttons
    const pb = els.panelBtn;
    if (!avail) {                       // nothing to show: keeps its place in the strip, goes away
      pb.setAttribute("aria-hidden", "true");
      pb.removeAttribute("aria-disabled");
      pb.setAttribute("aria-pressed", "false");
      window.Tooltip?.set(pb, "Show panel");
    } else if (forced) {                // Image Create: always open
      pb.removeAttribute("aria-hidden");
      pb.setAttribute("aria-disabled", "true");
      pb.setAttribute("aria-pressed", "true");
      window.Tooltip?.set(pb, "Generation controls");
    } else {
      pb.removeAttribute("aria-hidden");
      pb.removeAttribute("aria-disabled");
      pb.setAttribute("aria-pressed", String(!!want));
      window.Tooltip?.set(pb, want ? "Hide panel" : "Show panel");
    }
    const sb = els.sidebarBtn;
    sb.setAttribute("aria-pressed", String(sidebarShown));
    window.Tooltip?.set(sb, sidebarShown ? "Hide sidebar" : "Show sidebar");
    if (w && body.dataset.mode === "image" && body.dataset.page === "settings") sb.setAttribute("aria-hidden", "true");
    else sb.removeAttribute("aria-hidden");
    root.dataset.sidebar = sidebarShown ? "shown" : "hidden";
  }

  // The phone card: the scrim, dialog semantics, the rest of the app inert behind it, focus in and back out.
  let cardWas = false, flagsWas = false;
  function syncCard(card) {
    els.info.setAttribute("aria-expanded", String(card));
    if (card) {
      els.panel.setAttribute("role", "dialog");
      els.panel.setAttribute("aria-modal", "true");
      els.panel.tabIndex = -1;
    } else {
      els.panel.removeAttribute("role");
      els.panel.removeAttribute("aria-modal");
      els.panel.removeAttribute("tabindex");
    }
    if (card === cardWas) return;
    cardWas = card;
    const rel = cardRelease;   // a drag-to-dismiss hands over where and how fast it let go
    cardRelease = null;
    cardMotion(card, rel);
    scrimMotion(card, rel);   // after the card: its exit measures the distance the scrim's fade follows
    for (const el of BACKGROUND) if (el) el.inert = card;
    if (card) {
      els.body.scrollTop = 0;   // a card always opens at its top, whatever the tile had scrolled to
      const focusIn = () => els.panel.focus({ preventScroll: true });
      focusIn();
      if (!els.panel.contains(document.activeElement) && document.activeElement !== els.panel) requestAnimationFrame(focusIn);
    } else {
      const a = document.activeElement;
      if ((!a || a === body || els.panel.contains(a)) && els.info.getClientRects().length) els.info.focus({ preventScroll: true });
    }
  }

  // The phone card slides up as a sheet and slides back down; .sp-closing keeps it visible until that ends.
  // the dimming behind it: fades in with the card, and out as the card goes (also from where a drag left it)
  function scrimMotion(card, rel) {
    if (!A) { els.scrim.hidden = !card; return; }
    if (card) { els.scrim.hidden = false; A.enter(els.scrim, "scrim"); return; }
    if (els.scrim.hidden || !els.scrim.getClientRects().length) { A.cancel(els.scrim); els.scrim.hidden = true; return; }
    A.leave(els.scrim, "scrim", { then: () => { els.scrim.hidden = true; }, velocity: rel?.velocity, fromY: rel?.fromY });
  }
  let cardRelease = null;   // { velocity, fromY } of a drag-to-dismiss, for the exit that follows
  function cardMotion(card, rel) {
    if (!A) return;
    if (card) { els.panel.classList.remove("sp-closing"); A.enter(els.panel, "sheet"); return; }
    if (!els.panel.getClientRects().length || wide.matches) { A.cancel(els.panel); els.panel.classList.remove("sp-closing"); return; }
    els.panel.classList.add("sp-closing");
    A.leave(els.panel, "sheet", { then: () => els.panel.classList.remove("sp-closing"), velocity: rel?.velocity, fromY: rel?.fromY });
  }

  // ------------------------------------------------------------------ actions
  function setSidebar(on) {
    if (!wide.matches) return;
    on = !!on;
    if (on === sidebarShown) return;
    if (!on && els.drawer.contains(document.activeElement)) els.sidebarBtn.focus({ preventScroll: true });
    sidebarShown = on;
    write(KEYS.sidebar, on ? "shown" : "hidden");
    sync();
  }

  function setOpen(on) {
    const m = availableMode();
    if (!m) return;
    on = !!on;
    if (!wide.matches) {   // phone: the card, not saved
      if (on === (cardMode === m)) return;
      cardMode = on ? m : null;
      sync();
      return;
    }
    if (m === "image" || on === prefOpen) return;   // Image Create keeps it open
    if (!on && els.panel.contains(document.activeElement)) els.panelBtn.focus({ preventScroll: true });
    prefOpen = on;
    write(KEYS.panel, on ? "1" : "0");
    sync();
  }

  function refresh() {
    if (showing) call(showing, "refresh");
  }

  window.SidePanel = {
    register(mode, provider) {
      if (!MODES.includes(mode)) { console.warn("SidePanel.register: unknown mode", mode); return; }
      if (showing === mode) {   // registered while its panel is already showing: restart it with the new provider
        call(mode, "hide");
        showing = null;
        window.dispatchEvent(new CustomEvent("sidepanel:close", { detail: { mode } }));
      }
      providers[mode] = provider || null;
      mounted[mode] = false;
      panes[mode]?.replaceChildren();
      sync();
    },
    open() { setOpen(true); },
    close() { setOpen(false); },
    toggle() {
      const m = availableMode();
      if (!m) return;
      setOpen(!(wide.matches ? prefOpen : cardMode === m));
    },
    get isOpen() { return !!showing; },
    refresh,
    setTitle(text) {
      const m = showing || availableMode();
      if (!m) return;
      titles[m] = String(text ?? "");
      if (showing === m) paintHeader(m);
    },
  };

  // ------------------------------------------------------------------ wiring
  els.sidebarBtn.addEventListener("click", () => setSidebar(!sidebarShown));
  els.info.addEventListener("click", () => window.SidePanel.toggle());
  els.scrim.addEventListener("click", () => setOpen(false));
  // the phone card follows a downward drag (head, or the body at its top) and dismisses past a threshold or on a flick
  if (window.SheetDrag) SheetDrag.attach(els.panel, { scrim: els.scrim, handle: ".sp-head", enabled: () => !wide.matches && cardWas,
    dismiss: (velocity, fromY) => { cardRelease = { velocity, fromY }; setOpen(false); } });
  els.panelBtn.addEventListener("click", () => window.SidePanel.toggle());
  els.close.addEventListener("click", () => setOpen(false));
  els.refresh.addEventListener("click", refresh);

  // Cmd/Ctrl+B: sidebar. Cmd/Ctrl+. : panel. Esc closes the phone card when it is open and is otherwise
  // left alone: it closes menus and the phone drawer.
  addEventListener("keydown", (e) => {
    if (cardMode && showing) {
      if (e.key === "Escape" && !e.defaultPrevented && !document.querySelector("dialog[open]") && !e.target?.closest?.(".xterm")) { e.preventDefault(); setOpen(false); return; }
      if (e.key === "Tab" && !e.metaKey && !e.ctrlKey && !e.altKey) trapTab(e);
    }
    const K = window.ShielKeys;
    if (!(e.metaKey || e.ctrlKey) || e.shiftKey || e.altKey || e.isComposing) return;
    if (K?.shouldIgnore(e)) return;   // the terminal's Ctrl chords, an open dialog, a key already handled
    if (e.key.toLowerCase() === "b") {
      if (!wide.matches) return;
      e.preventDefault();
      setSidebar(!sidebarShown);
    } else if (e.key === ".") {
      if (!availableMode()) return;
      e.preventDefault();
      window.SidePanel.toggle();
    }
  });

  // keep Tab inside the open card
  function trapTab(e) {
    if (document.querySelector("dialog[open]")) return;
    const list = [...els.panel.querySelectorAll('a[href], button, input, select, textarea, summary, [tabindex]')]
      .filter((n) => !n.disabled && n.tabIndex >= 0 && n.getClientRects().length);
    if (!list.length) { e.preventDefault(); return; }
    const first = list[0], last = list[list.length - 1], a = document.activeElement;
    if (e.shiftKey && (a === first || a === els.panel || !els.panel.contains(a))) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && (a === last || !els.panel.contains(a))) { e.preventDefault(); first.focus(); }
  }

  // the mode or page changed (app.js sets body[data-mode] and body[data-page]), Image mode switched section
  // (image.js sets body[data-img-section]), the open chat / session appeared or went away, or the window
  // crossed 861px
  new MutationObserver(sync).observe(body, { attributes: true, attributeFilter: ["data-mode", "data-page", "data-img-section", "data-img-no-model", "data-code-warn"] });
  wide.addEventListener("change", sync);
  window.addEventListener("modechange", sync);
  window.addEventListener("imagesection", sync);
  window.addEventListener("shiel:chatstate", (e) => { readChat(e.detail || {}); sync(); });
  window.addEventListener("shiel:codestate", (e) => { readCode(e.detail || {}); sync(); });
  // another window changed the saved preference
  window.addEventListener("storage", (e) => {
    if (e.key !== KEYS.panel || (e.newValue !== "1" && e.newValue !== "0")) return;
    prefOpen = e.newValue === "1";
    sync();
  });
  // app.js and code.js load after this file: read their state once they are there
  window.addEventListener("load", () => { readSubjects(); sync(); });

  readSubjects();
  sync();
  // animate from the second frame on, so the saved state shows at once instead of sliding in on load
  requestAnimationFrame(() => requestAnimationFrame(() => { root.dataset.spAnim = ""; }));
})();
