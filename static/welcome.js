// First-run onboarding: a full-screen, five-step set-up shown once per account (the first visit after sign-in
// or install, in the desktop app, a browser and the installed phone app alike). A scene tile
// (onboarding-scene.js, optional) sits beside the step tile.
//
//   1 You            name, Simple / Technical, reply style and a line about you (optional)
//   2 Appearance     theme, reply text size, Enter sends, generation speed (Technical), live preview
//   3 Answers        default answers, web search, memory, an existing Obsidian vault
//   4 Notifications  system notifications on this device, time zone
//   5 Workspace      import from another app, Code project folders, a note on Unfiltered
//
// Every change is saved as it is made (Api.setSettings, debounced) and on Continue, so closing the tab keeps it.
// In Shiel Desktop it waits until a server is set up and answering, so it comes after the connect / setup
// dialogs and its answers are saved on that server.
//
// "welcomed" (account settings and the per-account localStorage copy) is written only when the person
// finishes or chooses Skip setup (Esc does the same). Opening it again with window.Welcome.show() never
// overwrites an About or Instructions note that already has text. Everything uses endpoints that already
// exist: /api/config, /api/settings, /api/vault, /api/profiles/<id>/vault[/note], /api/routines/zone,
// /api/code/status and /api/code/projects.
(() => {
  "use strict";
  const LOCAL = "shiel.welcomed";   // per-browser copy (per account), in case saving to the account fails
  const STEPS = 5;

  function h(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") e.className = v;
      else if (k === "html") e.innerHTML = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) e.append(kid);
    return e;
  }
  let uid = 0;
  const nextId = (p) => `${p}${++uid}`;

  // Reply styles for Step 1 ("Balanced" adds no instruction).
  const STYLES = [
    ["balanced", "Balanced", ""],
    ["concise", "Concise", "Keep answers short and direct. Skip preamble and filler."],
    ["detailed", "Detailed", "Give thorough explanations with clear structure and examples."],
    ["technical", "Direct and technical", "Assume technical familiarity. Be concise and precise."],
  ];
  const ANSWERS = {
    fast: "Replies sooner, with less thinking.",
    balanced: "A good mix of speed and care.",
    quality: "Thinks longer before replying. Best for hard questions.",
  };

  const FRONT = /^---\n[\s\S]*?\n---\n?/;
  const splitNote = (text) => { const m = FRONT.exec(text || ""); const front = m ? m[0] : ""; return { front, body: (text || "").slice(front.length) }; };
  const bodyEmpty = (body) => body.replace(/^# [^\n]*\n*/, "").trim() === "";

  const getView = () => { try { return localStorage.getItem("shiel.view") === "technical" ? "technical" : "simple"; } catch { return "simple"; } };
  const coarse = () => matchMedia("(pointer: coarse)").matches;
  const tauri = () => !!window.__TAURI_INTERNALS__;

  let dlg = null, who = "", running = null;

  // ------------------------------------------------------------------ the flow
  function open(cfg, settings) {
    if (dlg?.open) { return; }   // already on screen
    dlg?.remove();
    running?.dispose();

    const Api = window.Api;
    const isLocal = !cfg.auth_mode || cfg.auth_mode === "local";
    const isAdmin = isLocal || cfg.admin === true;       // local mode is one person on their own computer
    const hostLabel = cfg.host === "server" ? "this server" : "this computer";
    const S = {
      step: 0, closing: false, disposed: false, scene: null, sceneStep: 0,
      pid: null, vault: null, aboutLocked: false, instrLocked: false,
      style: "balanced", about: "", written: {}, textErr: "",
    };
    const cleanups = [];
    const on = (t, ev, fn, o) => { t.addEventListener(ev, fn, o); cleanups.push(() => t.removeEventListener(ev, fn, o)); };

    const cur = () => Api.settings;
    const set = (key, patch, opts) => Api.setSettings({ [key]: { ...(cur()[key] || {}), ...patch } }, opts);
    const profs = () => (Array.isArray(cur().profiles) ? cur().profiles : []);
    const defProfile = () => {
      const list = profs();
      return list.find((p) => p.id === cur().defaults?.profile) || list[0] || null;
    };
    const setProf = (patch) => {
      const p = defProfile();
      if (!p) return;
      Api.setSettings({ profiles: profs().map((x) => (x.id === p.id ? { ...x, ...patch } : x)) });
    };

    const pulseNow = () => { try { S.scene?.pulse(); } catch {} };
    let pulseT = 0;
    const pulseSoon = () => { clearTimeout(pulseT); pulseT = setTimeout(pulseNow, 350); };

    // ---------------------------------------------------------------- building blocks
    function switchRow(label, hint, checked, onChange, extra = "") {
      const input = h("input", { type: "checkbox", class: "switch", role: "switch" });
      input.checked = checked;
      input.addEventListener("change", () => { onChange(input.checked); pulseNow(); });
      const row = h("label", { class: `switch-row ob-switch ${extra}`.trim() },
        h("span", { class: "switch-text" }, h("span", { class: "field-label" }, label), hint ? h("span", { class: "field-hint" }, hint) : null), input);
      row.input = input;
      return row;
    }
    function radios(name, label, options, value, onChange) {
      const g = h("div", { class: "segmented", role: "radiogroup", "aria-label": label });
      for (const [v, text] of options) {
        const r = h("input", { type: "radio", name, value: v });
        r.checked = v === value;
        r.addEventListener("change", () => { if (r.checked) { onChange(v); pulseNow(); } });
        g.append(h("label", null, r, h("span", null, text)));
      }
      return g;
    }
    const labelled = (label, control, hint) => {
      const id = nextId("ob-l");
      const l = h("span", { class: "field-label", id });
      l.textContent = label;
      control.setAttribute("aria-labelledby", id);
      return h("div", { class: "field" }, l, hint ? h("p", { class: "field-hint" }, hint) : null, control);
    };
    const title = (...kids) => h("h2", { class: "display ob-title", tabindex: "-1" }, ...kids);
    const lead = (text) => h("p", { class: "ob-lead" }, text);
    const head = (...kids) => h("div", { class: "ob-head-text" }, ...kids);
    const tz = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; } };

    // ---------------------------------------------------------------- step 1: you
    function stepYou() {
      const name = (cur().profile?.name || "").trim();
      const h2 = title();
      const paintTitle = (n) => {
        h2.replaceChildren(h("span", { class: "dim" }, n ? "Welcome," : "Welcome to"), " ", n || "Shiel");
      };
      paintTitle(name);
      const input = h("input", { type: "text", id: "obName", maxlength: "80", autocomplete: "given-name", autocapitalize: "words", enterkeyhint: "next", spellcheck: "false" });
      input.value = cur().profile?.name || "";
      input.addEventListener("input", () => {
        paintTitle(input.value.trim());
        set("profile", { name: input.value });
        pulseSoon();
      });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); next(); } });
      const nameField = h("div", { class: "field" },
        h("label", { class: "field-label", for: "obName" }, "Your name"),
        input,
        h("p", { class: "field-hint" }, "Shiel uses it to greet you. You can leave it blank."));

      // Simple / Technical, shared with the chat page (localStorage "shiel.view", settings-mode.js, app.js)
      const view = h("div", { class: "segmented", role: "group", "aria-label": "Detail level" });
      const paintView = () => { for (const b of view.children) b.setAttribute("aria-pressed", String(b.dataset.v === getView())); };
      for (const [v, text] of [["simple", "Simple"], ["technical", "Technical"]]) {
        view.append(h("button", { type: "button", "data-v": v, onclick: () => {
          try { localStorage.setItem("shiel.view", v); } catch {}
          dispatchEvent(new Event("shiel:view"));
          paintView(); pulseNow();
        } }, text));
      }
      paintView();
      const viewField = h("div", { class: "field" }, h("span", { class: "field-label" }, "Detail level"),
        h("p", { class: "field-hint" }, "Simple shows the essentials. Technical adds speeds, model details and extra controls."), view);

      const parts = [head(
        h("img", { class: "ob-mark brand-light", src: "shiel-mark-light.svg", alt: "", width: "216", height: "216" }),
        h("img", { class: "ob-mark brand-dark", src: "shiel-mark-dark.svg", alt: "", width: "216", height: "216" }),
        h2,
        lead(`Running ${cfg.model || "your model"} privately on ${hostLabel}. Set up a few basics now, or change them later in Settings.`)),
        nameField, viewField];

      // reply style and a line about you (optional, closed)
      const more = personalize();
      if (more) parts.push(more);
      return h("div", { class: "ob-step" }, ...parts);
    }

    function personalize() {
      if (!defProfile() || (S.aboutLocked && S.instrLocked)) {
        return defProfile() ? h("p", { class: "field-hint ob-note" }, "Your profile already has notes about you and reply instructions. Edit them in Settings, under Profiles.") : null;
      }
      const body = h("div", { class: "ob-more-body" });
      if (!S.instrLocked) {
        const chips = h("div", { class: "ob-chips", role: "group", "aria-label": "Reply style" });
        const paint = () => { for (const b of chips.children) b.setAttribute("aria-pressed", String(b.dataset.v === S.style)); };
        for (const [v, text] of STYLES) {
          chips.append(h("button", { type: "button", class: "pill", "data-v": v, onclick: () => { S.style = v; paint(); pulseNow(); } }, text));
        }
        paint();
        body.append(h("div", { class: "field" }, h("span", { class: "field-label" }, "How should Shiel reply?"), chips));
      }
      if (!S.aboutLocked) {
        const ta = h("textarea", { id: "obAbout", rows: "3", maxlength: "1200", placeholder: "Role, interests, or background (optional)" });
        ta.value = S.about;
        ta.addEventListener("input", () => { S.about = ta.value; });
        body.append(h("div", { class: "field" }, h("label", { class: "field-label", for: "obAbout" }, "Anything Shiel should know about you?"), ta));
      }
      const d = h("details", { class: "ob-more" }, h("summary", null, "Reply style and about you"), body);
      if (S.style !== "balanced" || S.about) d.open = true;
      return d;
    }

    // ---------------------------------------------------------------- step 2: appearance
    function stepLook() {
      const d = cur().display || {};
      const preview = h("div", { class: "ob-preview", "aria-hidden": "true" },
        h("div", { class: "ob-bubble" }, "What's a good way to start the week?"),
        h("div", { class: "ob-reply" },
          h("p", null, "Pick the one thing that matters most, then give it a time on your calendar before anything else."),
          h("span", { class: "ob-speed" }, "42 tokens/sec")));
      const speed = switchRow("Show generation speed", "Show tokens per second below each reply.", d.techDetails === true,
        (v) => set("display", { techDetails: v }), "ob-tech");
      const enter = switchRow("Enter sends", "Enter sends and Shift-Enter starts a new line.", d.enterSends !== false,
        (v) => set("display", { enterSends: v }), "ob-enter");
      const paintTech = () => { speed.hidden = getView() !== "technical"; };
      paintTech();
      on(window, "shiel:view", paintTech);
      return h("div", { class: "ob-step" },
        head(title("Appearance"), lead("Choose how Shiel looks and reads. The sample updates as you change things.")),
        preview,
        labelled("Theme", radios("obTheme", "Theme", [["system", "Match device"], ["light", "Light"], ["dark", "Dark"]], d.theme || "system", (v) => set("display", { theme: v }))),
        labelled("Reply text size", radios("obSize", "Reply text size", [["xs", "Compact"], ["s", "Small"], ["m", "Medium"], ["l", "Large"]], ["xs", "s", "m", "l"].includes(d.size) ? d.size : "m", (v) => set("display", { size: v }))),
        h("div", { class: "ob-rows" }, enter, speed));
    }

    // ---------------------------------------------------------------- step 3: answers, privacy, memory
    function stepAnswers() {
      const d = cur().defaults || {};
      const p = defProfile();
      const parts = [head(title("Answers and privacy"), lead(`Chats and memories stay on ${hostLabel}. Pick the defaults for new chats.`))];
      if (cfg.thinking !== false) {
        const mode = ["fast", "balanced", "quality"].includes(d.mode) ? d.mode : "balanced";
        const hint = h("p", { class: "field-hint", role: "status" });
        const paintHint = (v) => {
          hint.textContent = v === "quality" && cur().defaults?.checkAnswers !== false
            ? `${ANSWERS.quality} Shiel also reviews each answer for mistakes before showing it.` : ANSWERS[v];
        };
        paintHint(mode);
        const g = radios("obAnswers", "Default answers", [["fast", "Fast"], ["balanced", "Balanced"], ["quality", "Quality"]], mode,
          (v) => { set("defaults", { mode: v }); paintHint(v); });
        parts.push(h("div", { class: "field" }, h("span", { class: "field-label", id: "obAnsL" }, "Default answers"), g, hint));
        g.setAttribute("aria-labelledby", "obAnsL");
      }
      const rows = h("div", { class: "ob-rows" },
        switchRow("Search the web when needed", "Turn off to keep every chat offline. You can still turn it on for a single message.", d.web !== false,
          (v) => set("defaults", { web: v })));
      if (p) {
        const review = switchRow("Ask before remembering", "Review and approve new memories before Shiel saves them.", p.review === true,
          (v) => setProf({ review: v }), "ob-nested");
        const mem = switchRow("Remember across chats", "Save helpful facts across conversations in this profile.", p.memory !== false, (v) => {
          setProf({ memory: v });
          review.hidden = !v;
        });
        review.hidden = p.memory === false;
        rows.append(mem, review);
      }
      parts.push(rows);
      const vault = h("div", { class: "ob-vault" });
      parts.push(vault);
      loadVaultOffer(vault);
      return h("div", { class: "ob-step" }, ...parts);
    }

    // The Obsidian note is only offered where the server allows an existing vault (this computer in local mode, or
    // a vault the host set up for this account).
    async function loadVaultOffer(box) {
      let v;
      try { v = await Api.req("GET", "/api/vault"); } catch { return; }
      if (S.disposed || !box.isConnected || !(v.local_path || v.host_path)) return;
      if (v.connection?.mode === "existing") return;
      const choose = v.local_path;
      const path = h("input", { type: "text", class: "input", id: "obVaultPath", placeholder: "Path to your vault folder", autocapitalize: "off", spellcheck: "false", "aria-label": "Vault folder" });
      const msg = h("p", { class: "field-hint", role: "status" });
      const go = h("button", { type: "button", class: "btn-quiet", onclick: async () => {
        if (choose && !path.value.trim()) { msg.textContent = "Enter the folder of your vault."; path.focus(); return; }
        go.disabled = true; msg.textContent = "";
        try {
          await Api.req("POST", "/api/vault", { mode: "existing", path: choose ? path.value.trim() : "", folders: ["."], instructions: "" });
          msg.textContent = "Vault connected.";
          pulseNow();
        } catch (e) { msg.textContent = e.message || "Couldn't connect the vault."; go.disabled = false; }
      } }, "Connect vault");
      const row = choose ? h("div", { class: "browse-row" }, path, window.Browse?.attach(path, { kind: "folder", title: "Choose your Obsidian vault folder" })) : null;
      const det = h("details", { class: "ob-more" }, h("summary", null, "Use an existing Obsidian vault instead"),
        h("div", { class: "ob-more-body" },
          choose ? h("div", { class: "field" }, h("label", { class: "field-label", for: "obVaultPath" }, "Vault folder"), row) : null,
          h("div", { class: "btn-row" }, go), msg));
      box.append(h("p", { class: "field-hint" }, "Your profile notes and memories are saved as Markdown files."), det);
      window.Anim?.enter(box, "item");
    }

    // ---------------------------------------------------------------- step 4: notifications, time zone
    function stepNotify() {
      const parts = [head(title("Notifications"), lead("Get a message when a reply, image or reminder finishes, even with Shiel in the background."))];
      const box = h("div", { class: "ob-push" });
      parts.push(box);
      paintPush(box);
      parts.push(zoneBlock());
      if (isLocal) {
        parts.push(h("p", { class: "field-hint ob-note" }, "Shiel currently answers only on this computer. To use it from your phone later, turn on sign-in and Tailscale or Cloudflare Tunnel with ",
          h("code", null, tauri() ? "Shiel Setup" : "shiel setup"), "."));
      }
      return h("div", { class: "ob-step" }, ...parts);
    }

    async function paintPush(box) {
      const P = window.Push;
      // paints even while the box is not attached yet: the step is built before it goes into the page, and
      // the branches below without an await paint at once (a stale box from a left step is simply discarded)
      const put = (...kids) => { if (!S.disposed) box.replaceChildren(...kids); };
      const unavailable = () => put(h("p", { class: "field-hint" }, tauri()
        ? "System notifications aren't available here. Shiel still shows alerts in the app."
        : "This browser can't show system notifications. Shiel still shows alerts in the app."));
      const alerts = `Shiel notifies you about finished replies, images${cfg.code ? ", reminders and Code approval requests" : " and reminders"}.`;
      const steps = (items) => h("ol", { class: "ob-steps" }, ...items.map((t) => h("li", null, t)));
      if (!P || (!P.supported && !P.needsInstall)) {
        unavailable();
        return;
      }
      if (P.needsInstall) {
        put(h("p", { class: "ob-status" }, "On iPhone and iPad, notifications work in the Shiel app on your Home Screen (iOS 16.4 or later)."),
          steps(["In Safari, tap the Share button.", "Choose Add to Home Screen, then Add.", "Open Shiel from your Home Screen and turn notifications on there."]));
        return;
      }
      // shown at once, so the row is never empty while the status loads; replaced below
      put(h("p", { class: "field-hint" }, alerts));
      // Push.status() waits on the service worker, which never registers in some webviews
      // (WebKitGTK in Shiel Desktop on Linux): give up after a moment and say so
      const SLOW = {};
      let st;
      try { st = await Promise.race([P.status(), new Promise((ok) => setTimeout(ok, 2500, SLOW))]); }
      catch { st = { on: false, permission: "default" }; }
      if (st === SLOW) {
        unavailable();
        return;
      }
      if (st.permission === "denied") {
        put(h("p", { class: "ob-status", "data-state": "attention" }, "Notifications are blocked for this site."),
          steps([P.isIOS ? "Open the Settings app, then Notifications, then Shiel, and allow notifications."
            : "Allow notifications for this site in your browser's site settings, then reload the page."]));
        return;
      }
      if (st.on) {
        const test = h("button", { type: "button", class: "btn-quiet", onclick: async () => {
          test.disabled = true; msg.textContent = "";
          try { await P.test(); msg.textContent = "Sent. It can take a few seconds to arrive."; }
          catch (e) { msg.textContent = e.message; }
          finally { test.disabled = false; }
        } }, "Send a test");
        const msg = h("p", { class: "field-hint", role: "status" });
        put(h("p", { class: "ob-status", "data-state": "on" }, "Notifications are on for this device"), h("div", { class: "btn-row" }, test), msg);
        return;
      }
      const msg = h("p", { class: "field-hint", role: "alert" });
      const turnOn = h("button", { type: "button", class: "btn-quiet", onclick: async () => {
        turnOn.disabled = true; msg.textContent = "";
        try { await P.enable(); pulseNow(); await paintPush(box); }
        catch (e) { msg.textContent = e.message; turnOn.disabled = false; }
      } }, "Turn on notifications");
      put(h("p", { class: "field-hint" }, alerts), h("div", { class: "btn-row" }, turnOn), msg);
    }

    function zoneBlock() {
      const browser = tz();
      const state = { zone: cur().tz || browser };
      const line = h("p", { class: "ob-zone-line" });
      const paintLine = () => { line.textContent = state.zone ? `Times for reminders and routines use ${state.zone.replace(/_/g, " ")}.` : "Times for reminders and routines use this device's time zone."; };
      paintLine();
      const wrap = h("div", { class: "ob-zone" });
      const msg = h("p", { class: "field-hint", role: "alert" });
      const sel = h("select", { class: "input", "aria-label": "Time zone" });
      const box = h("div", { class: "field ob-zone-pick", hidden: true }, sel);
      const change = h("button", { type: "button", class: "btn-quiet small", "aria-expanded": "false", onclick: () => {
        if (!sel.options.length) {
          let zones = [];
          try { zones = Intl.supportedValuesOf("timeZone"); } catch {}
          if (state.zone && !zones.includes(state.zone)) zones = [state.zone, ...zones];
          for (const z of zones) sel.append(h("option", { value: z }, z.replace(/_/g, " ")));
          sel.value = state.zone;
        }
        const show = box.hidden;
        box.hidden = !show;
        change.setAttribute("aria-expanded", String(show));
        if (show) { window.Anim?.enter(box, "item"); sel.focus({ preventScroll: true }); }
      } }, "Change");
      sel.addEventListener("change", async () => {
        msg.textContent = "";
        try {
          const r = await Api.req("PUT", "/api/routines/zone", { tz: sel.value });
          state.zone = r?.tz || sel.value; paintLine(); box.hidden = true; change.setAttribute("aria-expanded", "false"); S.zoneSet = true;
        } catch (e) { msg.textContent = e.message; }
      });
      wrap.append(h("div", { class: "ob-zone-row" }, line, change), box, msg);
      return wrap;
    }

    // Saves the browser's zone when the account has none, so routines and reminders work at once.
    async function autoZone() {
      const z = tz();
      if (S.zoneSet || cur().tz || !z) return;
      S.zoneSet = true;
      try { await Api.req("PUT", "/api/routines/zone", { tz: z }); } catch { S.zoneSet = false; }
    }

    // ---------------------------------------------------------------- step 5: workspace
    function stepWorkspace() {
      const rows = [];
      if (window.Importer) {
        rows.push(h("div", { class: "ob-card" },
          h("div", { class: "ob-card-text" }, h("h3", null, "Import from another app"),
            h("p", null, "Coming from Open WebUI or Hermes Agent? Bring over your chats, memories, and skills.")),
          h("button", { type: "button", class: "btn-quiet", onclick: () => finish({ after: () => window.Importer?.open() }) }, "Import data")));
      }
      if (cfg.code === true) {
        const box = h("div", { class: "ob-card ob-code" }, h("div", { class: "ob-card-text" }, h("h3", null, "Code project folders"),
          h("p", null, `Code mode works inside folders on ${hostLabel}. Add the ones you want to start with.`)));
        rows.push(box);
        codeProjects(box);
      }
      const spicy = profs().find((p) => p.lora > 0);
      if (cfg.lora_available === true && spicy) {
        rows.push(h("div", { class: "ob-card" }, h("div", { class: "ob-card-text" }, h("h3", null, `${spicy.name || "Unfiltered"} mode is ready`),
          h("p", null, "Switch to it anytime from the profile picker in the sidebar."))));
      }
      const parts = [head(title("Your workspace"), lead("Bring what you already have. Everything here is optional.")), h("div", { class: "ob-cards" }, ...rows)];
      if (isAdmin) {
        parts.push(h("p", { class: "field-hint ob-note" }, "You can add Image generation, Code mode, or remote phone access anytime ",
          tauri() ? "from Shiel Setup." : h("span", null, "by running ", h("code", null, "shiel setup"), ".")));
      }
      return h("div", { class: "ob-step" }, ...parts);
    }

    async function codeProjects(box) {
      const route = window.CodeRoute;
      const api = (m, p, b) => Api.req(m, route ? route.path(p) : p, b);
      const local = !!route?.isLocal?.();
      let status;
      try { await route?.ensure?.(); status = await api("GET", "/api/code/status"); }
      catch (e) { box.append(h("p", { class: "field-hint" }, e.message || "Couldn't load Code mode.")); return; }
      if (S.disposed || !box.isConnected) return;
      let paths = (status.projects || []).filter((p) => !p.container && !p.self).map((p) => p.path);
      const list = h("ul", { class: "ob-projects" });
      const msg = h("p", { class: "field-hint", role: "alert" });
      const input = h("input", { type: "text", class: "input", placeholder: "~/Projects/my-app", autocapitalize: "off", spellcheck: "false", "aria-label": "Folder to add" });
      const info = (p) => (status.projects || []).find((x) => x.path === p);
      const save = async (next) => {
        msg.textContent = "";
        try { const r = await api("PUT", "/api/code/projects", { projects: next }); paths = r.projects || next; paint(); return true; }
        catch (e) { msg.textContent = e.message || "Couldn't save the folders."; return false; }
      };
      const paint = () => {
        list.replaceChildren(...paths.map((p) => {
          const rm = h("button", { type: "button", class: "btn-quiet small", "aria-label": `Remove ${p}`, onclick: async () => {
            rm.disabled = true;
            if (!await save(paths.filter((x) => x !== p))) rm.disabled = false;
          } }, "Remove");
          if (info(p) && info(p).manage === false) rm.disabled = true;
          return h("li", null, h("span", { class: "ob-path" }, p), rm);
        }));
        list.hidden = !paths.length;
      };
      const add = h("button", { type: "button", class: "btn-quiet", onclick: async () => {
        const v = input.value.trim();
        if (!v) { input.focus(); return; }
        if (paths.includes(v)) { input.value = ""; return; }
        add.disabled = true;
        if (await save([...paths, v])) { input.value = ""; pulseNow(); }
        add.disabled = false;
      } }, "Add");
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); add.click(); } });
      let browse;
      if (local && window.ShielDesktop?.pickFolder) {
        browse = h("button", { type: "button", class: "btn-quiet browse-btn", "aria-label": "Browse for project folder", onclick: async () => {
          browse.disabled = true;
          try { const pick = await window.ShielDesktop.pickFolder(); if (pick?.path) input.value = pick.path; }
          catch (e) { msg.textContent = e.message; }
          finally { browse.disabled = false; }
        } }, "Browse…");
      } else if (!local && window.Browse) browse = window.Browse.attach(input, { kind: "folder", title: "Choose a project folder" });
      paint();
      box.append(list, h("div", { class: "browse-row" }, input, browse, add), msg);
    }

    // ---------------------------------------------------------------- notes in the profile (vault or settings)
    async function loadProfileText() {
      const p = defProfile();
      if (!p) return;
      S.pid = p.id;
      let r = null;
      try { r = await Api.req("GET", `/api/profiles/${encodeURIComponent(p.id)}/vault`); } catch {}
      if (r?.vault) {
        S.vault = r;
        const read = async (info) => {
          try {
            const n = await Api.req("GET", `/api/profiles/${encodeURIComponent(p.id)}/vault/note?path=${encodeURIComponent(info.path)}`);
            return !bodyEmpty(splitNote(n.text).body);
          } catch { return true; }   // unreadable: leave it alone
        };
        [S.aboutLocked, S.instrLocked] = await Promise.all([read(r.about), read(r.instructions)]);
      } else {
        S.aboutLocked = !!(p.about || "").trim();
        S.instrLocked = !!(p.instructions || "").trim();
      }
    }

    async function writeNote(kind, value) {
      const info = S.vault[kind];
      const q = `/api/profiles/${encodeURIComponent(S.pid)}/vault/note`;
      const n = await Api.req("GET", `${q}?path=${encodeURIComponent(info.path)}`);
      const { front, body } = splitNote(n.text);
      const mine = S.written[kind] != null && body.trim() === S.written[kind].trim();
      if (!bodyEmpty(body) && !mine) return;          // never overwrite what is already there
      if (!value && !mine) return;
      const text = front + (front && value ? "\n" : "") + (value ? value + "\n" : "");
      await Api.req("PUT", q, { path: info.path, text, base: n.updated ?? null });
      S.written[kind] = value;
    }

    // Reply style (Instructions) and the line about the person (About), written when the first step is left.
    async function saveText() {
      const p = defProfile();
      if (!p || S.pid !== p.id) return;
      const instr = STYLES.find((s) => s[0] === S.style)?.[2] || "";
      const about = S.about.trim();
      try {
        if (S.vault) {
          if (!S.instrLocked && (instr || S.written.instructions)) await writeNote("instructions", instr);
          if (!S.aboutLocked && (about || S.written.about)) await writeNote("about", about);
        } else {
          const patch = {};
          if (!S.instrLocked && instr) patch.instructions = instr;
          if (!S.aboutLocked && about) patch.about = about;
          if (Object.keys(patch).length) setProf(patch);
        }
        S.textErr = "";
      } catch (e) { S.textErr = e.message || "Couldn't save your notes."; }
    }

    // ---------------------------------------------------------------- shell
    const progress = h("div", { class: "ob-progress", role: "progressbar", "aria-label": "Setup progress", "aria-valuemin": "1", "aria-valuemax": String(STEPS) },
      h("span", { class: "ob-bars" }, ...Array.from({ length: STEPS }, () => h("i"))), h("span", { class: "ob-count" }));
    const skip = h("button", { type: "button", class: "btn-quiet ob-skip", onclick: () => finish({}) }, "Skip setup");
    const back = h("button", { type: "button", class: "btn-quiet ob-back", onclick: () => go(S.step - 1) }, "Back");
    const nextBtn = h("button", { type: "button", class: "btn-primary ob-next", onclick: () => next() }, "Continue");
    const body = h("div", { class: "ob-body" });
    const err = h("p", { class: "field-hint ob-err", role: "alert", hidden: true });
    const sceneHost = h("div", { class: "ob-scene-host" });
    const sceneTile = h("div", { class: "ob-scene", "aria-hidden": "true" }, sceneHost);
    const panel = h("div", { class: "ob-panel" },
      h("div", { class: "ob-bar" }, progress, skip),
      body,
      h("div", { class: "ob-foot" }, back, nextBtn));
    const strip = h("div", { class: "ob-strip", "data-tauri-drag-region": "deep", "aria-hidden": "true" });
    dlg = h("dialog", { class: "welcome onboarding", "aria-labelledby": "obLabel", "aria-describedby": "obLabel", tabindex: "-1" },
      h("span", { id: "obLabel", class: "ob-sr" }, "Set up Shiel"), strip, sceneTile, panel);
    const me = dlg;

    const VIEWS = [stepYou, stepLook, stepAnswers, stepNotify, stepWorkspace];
    function render(dir) {
      const node = VIEWS[S.step]();
      body.replaceChildren(node, err);
      body.scrollTop = 0;
      progress.setAttribute("aria-valuenow", String(S.step + 1));
      progress.setAttribute("aria-valuetext", `Step ${S.step + 1} of ${STEPS}`);
      progress.querySelector(".ob-count").textContent = `${S.step + 1} of ${STEPS}`;
      [...progress.querySelectorAll("i")].forEach((b, i) => { b.className = i < S.step ? "done" : i === S.step ? "now" : ""; });
      back.hidden = S.step === 0;
      nextBtn.textContent = S.step === STEPS - 1 ? "Start chatting" : "Continue";
      err.hidden = true;
      if (dir) {
        // one connected gesture: the heading, the lead, then each control group rise in turn, drifting in from
        // the side the step comes from (Back reverses it). No slide on the container, so nothing stacks.
        const parts = [...node.children].flatMap((c) => (c.classList.contains("ob-head-text") ? [...c.children] : [c]));
        window.Anim?.stagger(parts, "item", { each: .075, dx: dir > 0 ? 14 : -14 });
        node.querySelector(".ob-title")?.focus({ preventScroll: true });
      }
    }

    async function go(to) {
      if (S.closing || to < 0 || to >= STEPS || to === S.step) return;
      const dir = to > S.step ? 1 : -1;
      const from = S.step;
      if (from === 0) { await saveText(); if (S.textErr) { err.textContent = S.textErr; } }
      if (from === 3) autoZone();
      S.step = to;
      render(dir);
      try { S.scene?.go(to, { dir }); } catch {}
      if (from === 0 && S.textErr) { err.hidden = false; }
      Api.flushSettings?.();
    }
    function next() { if (S.step === STEPS - 1) finish({}); else go(S.step + 1); }

    function markSeen() {
      try { localStorage.setItem(LOCAL + ":" + who, "1"); } catch {}
      return Api.req("PUT", "/api/settings", { welcomed: Date.now() }).catch((e) => console.warn("welcome", e));
    }

    async function finish({ after } = {}) {
      if (S.closing) return;
      S.closing = true;
      dlg.setAttribute("aria-busy", "true");
      for (const b of dlg.querySelectorAll(".ob-bar button, .ob-foot button")) b.disabled = true;
      await saveText().catch(() => {});
      autoZone();
      try { await Api.flushSettings?.(); } catch {}
      markSeen();
      // the light fills the frame as the screen leaves; never wait on it longer than a second
      if (S.scene) {
        let t;
        try { await Promise.race([Promise.resolve(S.scene.finish()), new Promise((res) => { t = setTimeout(res, 1000); })]); } catch {}
        clearTimeout(t);
      }
      await (window.Anim ? Anim.closeDialog(dlg, "fade") : Promise.resolve(dlg.close()));
      if (dlg?.open) dlg.close();
      dispose();
      try { after?.(); } catch (e) { console.warn("welcome", e); }
    }

    function dispose() {
      if (S.disposed) return;
      S.disposed = true;
      clearTimeout(pulseT);
      for (const fn of cleanups.splice(0)) fn();
      try { S.scene?.destroy(); } catch {}
      S.scene = null;
      me.remove();
      if (dlg === me) dlg = null;
      if (running?.dispose === dispose) running = null;
    }
    running = { dispose };

    // Esc is Skip setup
    me.addEventListener("cancel", (e) => { e.preventDefault(); finish({}); });
    window.Disclose?.register?.(".ob-more");

    render(0);
    document.body.append(me);
    if (window.Anim) Anim.openDialog(dlg, "fade"); else dlg.showModal();
    // phones: focus the dialog, so the keyboard doesn't cover the first screen; elsewhere the name field
    if (coarse()) me.focus({ preventScroll: true });
    else me.querySelector("#obName")?.focus({ preventScroll: true });

    mountScene();
    loadProfileText().then(() => { if (!S.disposed && S.step === 0 && !S.closing && !body.querySelector(".ob-more[open]")) refreshIdentity(); });

    // After the notes are read the closed reply-style section may change (locked fields drop out).
    function refreshIdentity() {
      const old = body.querySelector(".ob-more, .ob-note");
      const fresh = S.step === 0 ? personalize() : null;
      if (!fresh) { old?.remove(); return; }
      if (old) old.replaceWith(fresh); else body.querySelector(".ob-step")?.append(fresh);
    }

    // ---------------------------------------------------------------- the scene (optional, never required)
    async function mountScene() {
      const OS = window.OnboardingScene;
      let inst = null;
      try { if (OS && OS.supported()) inst = await OS.mount(sceneHost, { step: S.step }); } catch (e) { console.warn("onboarding scene", e); }
      if (S.disposed) { try { inst?.destroy(); } catch {} return; }
      if (!inst) {
        sceneTile.classList.add("fallback");
        const door = h("div", { class: "ob-door" }, h("div", { class: "ob-door-light" }));
        sceneHost.append(door);
        window.Anim?.enter(door, "fade");
        return;
      }
      S.scene = inst;
      if (S.step !== 0) { try { inst.go(S.step, { dir: 1 }); } catch {} }
    }

    running.step = () => S.step;
  }

  // ------------------------------------------------------------------ gate
  async function load() {
    const [cfg, settings] = await Promise.all([window.Api.req("GET", "/api/config"), window.Api.loadSettings()]);
    who = cfg.user || "";
    return [cfg, settings];
  }

  // Once per page. Shiel Desktop answers requests itself until a server is set up and answering
  // (cfg.desktop_offline): answers given then would be saved to the app's offline copy and lost, so wait.
  // desktop.js fires "shiel:connected" while it is connected, and this runs again.
  let settled = false, busy = false, again = false;
  async function start() {
    if (settled) return;
    if (busy) { again = true; return; }
    busy = true;
    try { await gate(); } finally {
      busy = false;
      if (again) { again = false; start(); }
    }
  }
  async function gate() {
    let cfg, settings;
    try {
      cfg = await window.Api.req("GET", "/api/config");
      if (cfg.desktop_offline) return;
      settings = await window.Api.loadSettings();
    } catch { return; }  // signed out or offline: try again on the next visit
    settled = true;
    who = cfg.user || "";
    if (settings.welcomed || dlg) return;   // done already, or opened by hand in the meantime
    let seenHere = false;
    // Not in the desktop app: every server is served to it from the same local origin, so the marker can't
    // tell them apart (and one may be left from answering offline). A save made offline is queued there.
    if (!window.ShielDesktop) {
      try { seenHere = localStorage.getItem(LOCAL + ":" + who) === "1"; } catch {}
    }
    // seen in this browser, but saving that to the account failed: save it now rather than show it again
    if (seenHere) { window.Api.req("PUT", "/api/settings", { welcomed: Date.now() }).catch(() => {}); return; }
    open(cfg, settings);
  }

  window.Welcome = {
    async show() {
      const [cfg, settings] = await load();
      open(cfg, settings);
    },
  };
  addEventListener("shiel:connected", start);
  if (document.readyState === "loading") addEventListener("DOMContentLoaded", start); else start();
})();
