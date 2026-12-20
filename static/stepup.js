// Two-step sign-in, front end, shared pieces (security spec L0.7):
//
//   Stepup.gate(data, { retried })   called by api.js and code.js when a request came back 403 with a JSON body.
//                                    "reauth_required": opens the "Confirm it's you" dialog (one dialog for any
//                                    number of callers) and resolves true so the caller retries once; rejects if the
//                                    person cancels. "enroll_required": shows the banner and resolves false.
//   Stepup.ensure(info)              the dialog itself, as a shared promise. Rejects (err.cancelled) on cancel.
//   Stepup.form(opts)                a small in-app dialog with fields and inline errors (also used by account-2fa.js).
//   Stepup.codeBody(text)            { code } for six digits, otherwise { recovery }.
//
// No native dialogs: everything is a <dialog class="dlg"> like dialog.js, opened and closed through Anim.
(() => {
  "use strict";
  if (window.Stepup) return;

  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const coarse = () => matchMedia("(pointer: coarse)").matches;
  let uid = 0;

  // stylesheet for the banner and the key / codes blocks, added once so index.html needs script tags only
  try {
    if (!document.querySelector('link[href$="stepup.css"]')) {
      const l = document.createElement("link"); l.rel = "stylesheet"; l.href = "stepup.css"; document.head.append(l);
    }
  } catch {}

  const digits = (s) => String(s || "").replace(/\D/g, "");
  const recoveryText = (s) => String(s || "").replace(/[\s-]/g, "").toUpperCase();
  function codeBody(text) {
    const d = digits(text);
    return /^\d{6}$/.test(String(text || "").replace(/\s/g, "")) ? { code: d } : { recovery: recoveryText(text) };
  }

  const FRIENDLY = {
    reauth_required: "Confirm it's you to continue.",
    enroll_required: "Turn on two-step sign-in to use this from here.",
  };

  // ------------------------------------------------------------ dialog
  // opts: { title, message, fields: [{ name, label, type, hint, autocomplete, kind: "code" }], ok, cancel,
  //         recoveryToggle, build(card) to add content under the message, locked (Esc and backdrop don't close), cancel: false
//         (no Cancel button), submit(values) -> result (throw Error to show it inline), noFocus }
  // Resolves to submit's result (or true), or null when cancelled.
  function form(opts) {
    return new Promise((resolve) => {
      const d = el("dialog", "dlg stepup-dlg");
      const f = el("form", "dlg-card"); f.method = "dialog"; f.noValidate = true;
      d.setAttribute("role", "dialog");
      if (opts.title) {
        const head = el("h2", "dlg-title", opts.title); head.id = `stepT${++uid}`;
        d.setAttribute("aria-labelledby", head.id);
        f.append(head);
      } else {
        // No heading to point at: name the dialog directly instead of pointing at a missing heading.
        d.setAttribute("aria-label", opts.message || (opts.fields && opts.fields[0] && opts.fields[0].label) || "Dialog");
        ++uid;
      }
      if (opts.message) {
        const msg = el("p", "dlg-msg", opts.message); msg.id = `stepM${uid}`;
        d.setAttribute("aria-describedby", msg.id);
        f.append(msg);
      }

      const inputs = {};
      if (opts.build) opts.build(f);
      let recovery = false, codeInput = null, codeLabel = null, toggle = null;
      const paintCode = () => {
        if (!codeInput) return;
        const spec = opts.fields.find((x) => x.kind === "code");
        codeLabel.textContent = recovery ? "Recovery code" : (spec.label || "6-digit code");
        codeInput.value = "";
        if (recovery) { codeInput.type = "text"; codeInput.inputMode = "text"; codeInput.maxLength = 24; codeInput.autocomplete = "off"; codeInput.placeholder = "XXXXXXXXXX"; }
        else { codeInput.type = "text"; codeInput.inputMode = "numeric"; codeInput.maxLength = 7; codeInput.autocomplete = "one-time-code"; codeInput.placeholder = "123456"; }
        if (toggle) toggle.textContent = recovery ? "Use the code from my app" : "Use a recovery code";
      };
      for (const spec of opts.fields || []) {
        const lab = el("label", "field");
        const span = el("span", "field-label", spec.label || "");
        lab.append(span);
        if (spec.hint) lab.append(el("span", "field-hint", spec.hint));
        const input = el("input", "input");
        input.name = spec.name; input.autocapitalize = "off"; input.spellcheck = false;
        if (spec.kind === "code") { codeInput = input; codeLabel = span; input.setAttribute("aria-describedby", "stepErr" + uid); }
        else { input.type = spec.type || "text"; input.autocomplete = spec.autocomplete || "off"; }
        lab.append(input);
        f.append(lab);
        inputs[spec.name] = input;
      }
      if (opts.recoveryToggle && codeInput) {
        toggle = el("button", "btn-quiet small stepup-switch"); toggle.type = "button";
        toggle.onclick = () => { recovery = !recovery; paintCode(); showErr(""); codeInput.focus(); };
        f.append(toggle);
      }
      paintCode();
      const err = el("p", "dlg-err"); err.id = "stepErr" + uid; err.hidden = true; err.setAttribute("role", "alert");
      f.append(err);
      const showErr = (m) => { err.textContent = m || ""; err.hidden = !m; };

      const acts = el("div", "btn-row dlg-acts");
      const no = el("button", "btn-quiet", opts.cancel || "Cancel"); no.type = "button"; no.hidden = opts.cancel === false;
      const yes = el("button", "btn-primary", opts.ok || "Continue"); yes.type = "submit";
      acts.append(no, yes); f.append(acts); d.append(f);

      let done = false;
      const prev = document.activeElement;
      const finish = (v) => {
        if (done) return; done = true;
        try { prev?.focus?.({ preventScroll: true }); } catch {}
        resolve(v);
        if (window.Anim) Anim.closeDialog(d, "modal").then(() => d.remove()); else { d.close(); d.remove(); }
      };
      no.onclick = () => finish(null);
      d.addEventListener("cancel", (e) => { e.preventDefault(); if (!yes.disabled && !opts.locked) finish(null); });
      // Chrome closes a modal on a repeated Escape even when "cancel" is prevented: stop the key itself while the
      // dialog must stay, and if it closes anyway, show it again (locked) or settle the promise (otherwise).
      d.addEventListener("keydown", (e) => { if (e.key === "Escape" && (opts.locked || yes.disabled)) e.preventDefault(); });
      d.addEventListener("close", () => {
        if (done) return;
        if (opts.locked || yes.disabled) { try { d.showModal(); } catch { finish(null); } }
        else finish(null);
      });
      if (window.Dialog?.backdrop) Dialog.backdrop(d, () => { if (!yes.disabled && !opts.locked) finish(null); });
      f.onsubmit = async (e) => {
        e.preventDefault();
        const values = {};
        for (const spec of opts.fields || []) {
          const raw = inputs[spec.name].value;
          if (spec.kind === "code") {
            if (recovery) { const r = recoveryText(raw); if (r.length < 8) return bad(inputs[spec.name], "Enter one of your recovery codes."); values.recovery = r; }
            else { const c = digits(raw); if (c.length !== 6) return bad(inputs[spec.name], "Enter the 6-digit code from your app."); values.code = c; }
          } else {
            if (!raw && !spec.optional) return bad(inputs[spec.name], `Enter your ${(spec.label || "value").toLowerCase()}.`);
            values[spec.name] = raw;
          }
        }
        showErr(""); yes.disabled = true; no.disabled = true;
        try {
          const out = opts.submit ? await opts.submit(values) : true;
          yes.disabled = false; no.disabled = false;
          finish(out ?? true);
        } catch (ex) {
          yes.disabled = false; no.disabled = false;
          showErr(ex?.message || "That didn't work. Try again.");
          const first = (codeInput && !recovery ? codeInput : null) || codeInput || Object.values(inputs)[0];
          if (first) { first.select?.(); first.focus(); }
        }
      };
      function bad(input, msg) { showErr(msg); input.focus(); }

      document.body.append(d);
      if (window.Anim) { Anim.guardDialog(d, "modal"); Anim.openDialog(d, "modal"); } else d.showModal();
      const first = Object.values(inputs)[0];
      if (first && !(opts.noFocus && coarse())) first.focus(); else { d.tabIndex = -1; d.focus(); }
    });
  }

  // ------------------------------------------------------------ step-up
  let pending = null;
  async function postStepup(body) {
    let r;
    try {
      r = await fetch("/api/auth/stepup", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    } catch { throw new Error("Couldn't reach the server. Check your connection and try again."); }
    let data = null; try { data = await r.json(); } catch {}
    // a wrong code is a 401 here too: it means "didn't work", not "signed out" (the next request tells that)
    if (!r.ok) {
      throw new Error(r.status === 429 ? "Too many tries. Wait a minute and try again."
        : body.password !== undefined ? "That password didn't work. Try again."
        : "That code didn't work. Try the newest code in your app.");
    }
    return data;
  }

  function ensure(info) {
    if (pending) return pending;
    const methods = Array.isArray(info?.methods) && info.methods.length ? info.methods : ["totp"];
    if (methods.includes("access")) {
      // Cloudflare Access: only signing in again through Access refreshes it (the usual signed-out flow)
      dispatchEvent(new Event("shiel:signedout"));
      return Promise.reject(Object.assign(new Error("Sign in again to continue."), { signedOut: true, status: 401 }));
    }
    const usesCode = methods.includes("totp");
    pending = form({
      title: "Confirm it's you",
      message: info?.message || (usesCode ? "Enter the 6-digit code from your authenticator app to continue." : "Enter your password to continue."),
      fields: usesCode
        ? [{ name: "code", kind: "code", label: "6-digit code" }]
        : [{ name: "password", type: "password", label: "Password", autocomplete: "current-password" }],
      recoveryToggle: usesCode,
      ok: "Confirm",
      submit: (v) => postStepup(v.password !== undefined ? { password: v.password } : v.code ? { code: v.code } : { recovery: v.recovery }),
    }).then((res) => {
      if (res) return true;
      throw Object.assign(new Error("Confirmation cancelled. Try again when you're ready."), { cancelled: true });
    }).finally(() => { pending = null; });
    return pending;
  }

  // ------------------------------------------------------------ enrollment banner
  let banner = null, dismissedAt = 0;
  function showBanner() {
    if (banner || Date.now() - dismissedAt < 10 * 60 * 1000) return;
    const b = el("div", "stepup-banner"); b.setAttribute("role", "status");
    const text = el("p", "stepup-banner-text", "Turn on two-step sign-in to use Code and admin settings from other devices");
    const go = el("button", "btn-primary small", "Turn on"); go.type = "button";
    const later = el("button", "btn-quiet small", "Not now"); later.type = "button";
    go.onclick = () => { if (window.TwoFactor?.open) TwoFactor.open().then((ok) => { if (ok) hideBanner(); }); else window.appShell?.openSettings?.(); };
    later.onclick = () => { dismissedAt = Date.now(); hideBanner(); };
    b.append(text, el("div", "btn-row stepup-banner-acts"));
    b.lastChild.append(later, go);
    document.body.append(b);
    banner = b;
    if (window.Anim) Anim.enter(b, "pop", { up: true });
  }
  function hideBanner() {
    const b = banner; banner = null;
    if (!b) return;
    if (window.Anim) Anim.leave(b, "fade", { then: () => b.remove() }); else b.remove();
  }
  addEventListener("shiel:enroll-required", showBanner);
  addEventListener("shiel:2fa-changed", hideBanner);

  // ------------------------------------------------------------ entry for callers
  // true: retry the request once. false: don't (the banner is up, or this was the retry). Rejects on cancel.
  async function gate(data, { retried = false } = {}) {
    const code = data?.error;
    if (code !== "reauth_required" && code !== "enroll_required") return false;
    const msg = data.message || FRIENDLY[code];
    if (code === "enroll_required") { dispatchEvent(new Event("shiel:enroll-required")); data.error = msg; return false; }
    if (retried) { data.error = msg; return false; }
    await ensure(data);
    return true;
  }

  window.Stepup = { gate, ensure, form, codeBody };
})();
