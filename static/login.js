// Built-in authentication UI: Sign in, Register, Initial Admin Setup, and Invite / Password Reset.
(() => {
  "use strict";

  // Nobody is signed in here: no account's chats stay on this device (unsent text stays, under its account).
  try {
    for (const k of Object.keys(localStorage)) if (k.startsWith("shiel.cache.v2@")) localStorage.removeItem(k);
  } catch {}

  // Match the saved theme preference if available.
  try {
    const raw = localStorage.getItem("shiel.cache.v2");
    const t = raw && JSON.parse(raw)?.settings?.display?.theme;
    if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  } catch {}

  const $ = (id) => document.getElementById(id);
  const titleEl = $("authTitle");
  const subEl = $("authSub");
  const alertEl = $("authAlert");
  const bodyEl = $("authBody");

  const params = new URLSearchParams(location.search);
  // the browser carries a #chat over the server's redirect to this page, but not into ?next=
  let nextPath = params.get("next") || "/";
  if (location.hash && !nextPath.includes("#")) nextPath += location.hash;

  const PROVIDER_ICON = {
    github: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" stroke="none" d="M12 2a10 10 0 0 0-3.16 19.49c.5.09.68-.22.68-.48v-1.7c-2.78.6-3.37-1.18-3.37-1.18-.45-1.15-1.11-1.46-1.11-1.46-.91-.62.07-.61.07-.61 1 .07 1.53 1.03 1.53 1.03.9 1.53 2.35 1.09 2.92.83.09-.65.35-1.09.63-1.34-2.22-.25-4.55-1.11-4.55-4.94 0-1.09.39-1.98 1.03-2.68-.1-.25-.45-1.27.1-2.64 0 0 .84-.27 2.75 1.02a9.58 9.58 0 0 1 5 0c1.91-1.29 2.75-1.02 2.75-1.02.55 1.37.2 2.39.1 2.64.64.7 1.03 1.59 1.03 2.68 0 3.84-2.34 4.69-4.57 4.94.36.31.68.92.68 1.85v2.75c0 .27.18.58.69.48A10 10 0 0 0 12 2Z"/></svg>',
    discord: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" stroke="none" d="M19.54 5.33A16.5 16.5 0 0 0 15.42 4c-.18.32-.39.75-.53 1.09a15.3 15.3 0 0 0-5.78 0C8.97 4.75 8.76 4.32 8.58 4a16.4 16.4 0 0 0-4.12 1.33C1.85 9.25 1.15 13.07 1.5 16.84a16.6 16.6 0 0 0 5.04 2.58c.41-.56.77-1.16 1.08-1.79a10.7 10.7 0 0 1-1.7-.82c.14-.11.28-.22.41-.33a11.7 11.7 0 0 0 11.34 0c.13.11.27.22.41.33-.54.33-1.11.6-1.7.82.31.63.67 1.23 1.08 1.79a16.6 16.6 0 0 0 5.04-2.58c.42-4.37-.71-8.16-2.96-11.51ZM8.68 14.52c-.98 0-1.79-.91-1.79-2.03s.79-2.03 1.79-2.03 1.8.91 1.79 2.03c0 1.12-.79 2.03-1.79 2.03Zm6.64 0c-.98 0-1.79-.91-1.79-2.03s.79-2.03 1.79-2.03 1.8.91 1.79 2.03c0 1.12-.79 2.03-1.79 2.03Z"/></svg>',
  };

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function showError(msg) {
    if (!msg) { alertEl.hidden = true; alertEl.textContent = ""; return; }
    alertEl.textContent = msg;
    alertEl.hidden = false;
  }

  async function postJson(path, body) {
    let r;
    try {
      r = await fetch(path, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch {
      throw new Error("Couldn't reach the server. Check your connection and try again.");
    }
    let data = null;
    try { data = await r.json(); } catch {}
    if (!r.ok) throw Object.assign(new Error(data?.error || `The server returned ${r.status}.`), { status: r.status, data });
    return data;
  }

  let lastStatus = null;   // /api/auth/status, kept so the code step can go back to the first step
  let flash = "";          // a message the next first-step screen shows once (e.g. the code step timed out)

  function field(label, input, hint) {
    const f = el("label", "field");
    f.append(el("span", "field-label", label), input);
    if (hint) f.append(el("span", "field-hint", hint));
    return f;
  }

  function textInput(type, name, placeholder, autoComplete, opts = {}) {
    const i = el("input", "input");
    i.type = type;
    i.name = name;
    if (placeholder) i.placeholder = placeholder;
    if (autoComplete) i.autocomplete = autoComplete;
    if (opts.required) i.required = true;
    if (opts.minLength) i.minLength = opts.minLength;
    if (opts.value) i.value = opts.value;
    if (opts.readOnly) { i.readOnly = true; i.disabled = true; }
    return i;
  }

  function ssoButtons(providers, { inviteToken = null } = {}) {
    if (!providers || !providers.length) return null;
    const list = el("div", "sso-list");
    for (const p of providers) {
      const a = el("a", "btn sso-btn");
      const q = new URLSearchParams();
      if (inviteToken) q.set("invite", inviteToken);
      else if (nextPath && nextPath !== "/") q.set("next", nextPath);
      a.href = `/auth/sso/${encodeURIComponent(p.id)}` + (q.toString() ? `?${q}` : "");
      if (PROVIDER_ICON[p.id]) {
        const ico = el("span");
        ico.innerHTML = PROVIDER_ICON[p.id];
        a.append(ico.firstChild);
      }
      a.append(document.createTextNode(`Continue with ${p.name}`));
      list.append(a);
    }
    return list;
  }

  // ---------------------------------------------------------------- initial setup
  function renderSetup(status) {
    document.title = "Set up Shiel · Shiel";
    titleEl.textContent = "Set up Shiel";
    subEl.textContent = "Create the first admin account and choose who can join this server.";

    const form = el("form", "auth-form");
    let tokenInput = null;
    if (status.setup_needs_token) {
      tokenInput = textInput("text", "setup_token", "Paste setup token", "off", { required: true });
      const where = status.setup_port
        ? " Or open http://127.0.0.1:" + status.setup_port + "/auth/setup on that computer, where none is needed."
        : " Or open the setup page on that computer through its local address, where none is needed.";
      form.append(field("Setup token", tokenInput,
        "Saved in ~/.config/shiel/setup-token on the computer running Shiel." + where));
    }

    const emailIn = textInput("email", "email", "you@example.com", "email", { required: true });
    const nameIn = textInput("text", "name", "Your name", "name");
    const pwIn = textInput("password", "password", "At least 10 characters", "new-password", { required: true, minLength: 10 });
    const pw2In = textInput("password", "password2", "Repeat password", "new-password", { required: true, minLength: 10 });

    const hintEmail = (status.existing_accounts && status.existing_accounts.length)
      ? "Use your existing email to keep your chats, memories, gallery, and API keys."
      : "Your chats, settings, and admin permissions belong to this email.";
    form.append(
      field("Admin email", emailIn, hintEmail),
      field("Display name (optional)", nameIn),
      field("Password", pwIn),
      field("Confirm password", pw2In),
    );

    const choices = el("div", "auth-choices");
    choices.setAttribute("role", "radiogroup");
    choices.setAttribute("aria-label", "Access model");
    const makeChoice = (val, title, desc, checked) => {
      const lbl = el("label", "auth-choice");
      const r = el("input"); r.type = "radio"; r.name = "access_mode"; r.value = val; r.checked = checked;
      const txt = el("span");
      txt.append(el("span", "auth-choice-title", title), el("span", "auth-choice-desc", desc));
      lbl.append(r, txt);
      return lbl;
    };
    choices.append(
      makeChoice("whitelist", "Whitelist (Recommended)", "Only people you invite or pre-approve can create an account or sign in with SSO.", true),
      makeChoice("open", "Open access", "Anyone who can reach this server can sign up with a password or enabled SSO provider.", false),
    );
    const modeWrap = el("div", "field");
    modeWrap.append(el("span", "field-label", "Who can join"), choices);
    form.append(modeWrap);

    const wlChecks = [];
    if (status.existing_accounts && status.existing_accounts.length) {
      const box = el("div", "auth-existing");
      box.append(el("span", "field-label", "Pre-whitelist existing accounts"));
      box.append(el("span", "field-hint", "Checked emails can immediately sign in via SSO or register a password."));
      for (const acc of status.existing_accounts) {
        const lbl = el("label", "auth-check");
        const cb = el("input"); cb.type = "checkbox"; cb.value = acc; cb.checked = true;
        wlChecks.push(cb);
        lbl.append(cb, document.createTextNode(acc));
        box.append(lbl);
      }
      form.append(box);
    }

    const btn = el("button", "btn btn-primary auth-submit", "Create admin account");
    btn.type = "submit";
    form.append(btn);

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      showError("");
      if (pwIn.value !== pw2In.value) { showError("Passwords don't match."); return; }
      btn.disabled = true;
      try {
        const mode = form.querySelector('input[name="access_mode"]:checked')?.value || "whitelist";
        const whitelist = wlChecks.filter((c) => c.checked).map((c) => c.value);
        const res = await postJson("/api/auth/setup", {
          setup_token: tokenInput ? tokenInput.value.trim() : undefined,
          email: emailIn.value.trim(),
          name: nameIn.value.trim(),
          password: pwIn.value,
          access_mode: mode,
          whitelist,
        });
        location.href = res.next || "/";
      } catch (err) {
        showError(err.message);
        btn.disabled = false;
      }
    });

    bodyEl.replaceChildren(form);
    (tokenInput || emailIn).focus();
  }

  // ---------------------------------------------------------------- sign in / register
  function renderLogin(status, initialMode = "signin") {
    let mode = initialMode;
    const draw = () => {
      showError(flash || params.get("error") || ""); flash = "";
      const stack = el("div", "auth-body-stack");
      const isSignup = mode === "register";
      document.title = (isSignup ? "Create account" : "Sign in") + " · Shiel";
      titleEl.textContent = isSignup ? "Create account" : "Sign in";
      subEl.textContent = isSignup
        ? (status.access_mode === "open"
            ? "Create an account with a password or sign in with a linked provider."
            : "If an admin added your email to the whitelist, set a password below or continue with SSO.")
        : "Sign in to your Shiel workspace.";

      if (status.password_enabled && status.access_mode === "open") {
        const tabs = el("div", "segmented auth-tabs");
        const bIn = el("button", null, "Sign in"); bIn.type = "button"; bIn.setAttribute("aria-pressed", String(!isSignup));
        const bUp = el("button", null, "Create account"); bUp.type = "button"; bUp.setAttribute("aria-pressed", String(isSignup));
        bIn.addEventListener("click", () => { mode = "signin"; draw(); });
        bUp.addEventListener("click", () => { mode = "register"; draw(); });
        tabs.append(bIn, bUp);
        stack.append(tabs);
      }

      const sso = ssoButtons(status.providers);
      if (sso) stack.append(sso);
      if (sso && status.password_enabled) stack.append(el("div", "auth-divider", "or"));

      if (status.password_enabled) {
        const form = el("form", "auth-form");
        const emailIn = textInput("email", "email", "you@example.com", "email", { required: true });
        let nameIn = null;
        if (isSignup) nameIn = textInput("text", "name", "Your name", "name");
        const pwIn = textInput("password", "password", isSignup ? "At least 10 characters" : "Password",
          isSignup ? "new-password" : "current-password", { required: true, minLength: isSignup ? 10 : undefined });
        let pw2In = null;
        if (isSignup) pw2In = textInput("password", "password2", "Repeat password", "new-password", { required: true, minLength: 10 });

        form.append(field("Email", emailIn));
        if (nameIn) form.append(field("Display name (optional)", nameIn));
        form.append(field("Password", pwIn));
        if (pw2In) form.append(field("Confirm password", pw2In));

        const btn = el("button", "btn btn-primary auth-submit", isSignup ? "Create account" : "Sign in");
        btn.type = "submit";
        form.append(btn);

        form.addEventListener("submit", async (e) => {
          e.preventDefault();
          showError("");
          if (pw2In && pwIn.value !== pw2In.value) { showError("Passwords don't match."); return; }
          btn.disabled = true;
          try {
            const payload = isSignup
              ? { email: emailIn.value.trim(), name: nameIn.value.trim(), password: pwIn.value, next: nextPath }
              : { email: emailIn.value.trim(), password: pwIn.value, next: nextPath };
            const res = await postJson(isSignup ? "/api/auth/register" : "/api/auth/login", payload);
            if (res?.needs_2fa) { renderTwoStep(res.pending, res.next || nextPath); return; }
            location.href = res.next || nextPath || "/";
          } catch (err) {
            showError(err.message);
            btn.disabled = false;
          }
        });
        stack.append(form);
      } else if (!sso) {
        showError("No sign-in methods are enabled. Ask an admin to enable password or SSO sign-in.");
      }

      if (status.password_enabled && status.access_mode === "whitelist") {
        const foot = el("p", "auth-foot");
        const toggle = el("button", null, isSignup ? "Back to sign in" : "Pre-approved email? Create password");
        toggle.type = "button";
        toggle.addEventListener("click", () => { mode = isSignup ? "signin" : "register"; draw(); });
        foot.append(toggle);
        stack.append(foot);
      }

      bodyEl.replaceChildren(stack);
      const firstInput = stack.querySelector("input");
      if (firstInput) firstInput.focus();
    };
    draw();
  }

  // ---------------------------------------------------------------- second step (authenticator code)
  // `pending` is the token from the first step, held in memory only; after SSO it is null and the server
  // reads it from its own cookie. The first step is gone once this one times out or runs out of tries.
  function renderTwoStep(pending, next) {
    let recovery = false;
    const draw = () => {
      showError("");
      document.title = "Enter your code · Shiel";
      titleEl.textContent = "Enter your code";
      subEl.textContent = recovery
        ? "Enter one of the recovery codes you saved. Each one works once."
        : "Open your authenticator app and enter the 6-digit code for Shiel.";
      const form = el("form", "auth-form");
      const input = textInput("text", "code", recovery ? "XXXXXXXXXX" : "123456", recovery ? "off" : "one-time-code", { required: true });
      input.inputMode = recovery ? "text" : "numeric";
      input.maxLength = recovery ? 24 : 7;
      input.autocapitalize = "off"; input.spellcheck = false;
      if (!recovery) input.pattern = "[0-9 ]*";
      form.append(field(recovery ? "Recovery code" : "6-digit code", input));
      const btn = el("button", "btn btn-primary auth-submit", "Continue");
      btn.type = "submit";
      form.append(btn);

      const foot = el("p", "auth-foot");
      const swap = el("button", null, recovery ? "Use the code from my app" : "Use a recovery code");
      swap.type = "button";
      swap.addEventListener("click", () => { recovery = !recovery; draw(); });
      const back = el("button", null, "Back");
      back.type = "button";
      back.addEventListener("click", () => {
        if (lastStatus) renderLogin(lastStatus); else location.href = "/login";
      });
      foot.append(swap, back);

      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        const raw = input.value;
        const body = {};
        if (pending) body.pending = pending;
        if (recovery) {
          const r = raw.replace(/[\s-]/g, "").toUpperCase();
          if (r.length < 8) { showError("Enter one of your recovery codes."); input.focus(); return; }
          body.recovery = r;
        } else {
          const c = raw.replace(/\D/g, "");
          if (c.length !== 6) { showError("Enter the 6-digit code from your app."); input.focus(); return; }
          body.code = c;
        }
        btn.disabled = true;
        try {
          const res = await postJson("/api/auth/2fa/verify", body);
          location.href = res?.next || next || "/";
        } catch (err) {
          btn.disabled = false;
          const msg = String(err.message || "");
          if (err.offline || /reach the server/i.test(msg)) { showError(msg); return; }
          if (err.status === 410 || err.data?.restart || err.data?.expired || /expired|start over|sign in again|too many wrong/i.test(msg)) {
            flash = "That sign-in timed out. Enter your email and password again.";
            if (lastStatus) renderLogin(lastStatus); else location.href = "/login";
            return;
          }
          showError(err.status === 429
            ? "Too many tries. Wait a few minutes and try again."
            : recovery ? "That recovery code didn't work. Each one works once."
            : "That code didn't work. Try the newest code in your app.");
          input.select();
          input.focus();
        }
      });

      bodyEl.replaceChildren(form, foot);
      input.focus();
    };
    draw();
  }

  // ---------------------------------------------------------------- invite / password reset
  async function renderInvite(token) {
    let info;
    try {
      const r = await fetch(`/api/auth/invite/${encodeURIComponent(token)}`, { cache: "no-store" });
      const d = await r.json().catch(() => null);
      if (!r.ok) throw new Error(d?.error || "This link has expired or was already used.");
      info = d;
    } catch (err) {
      titleEl.textContent = "Link unavailable";
      subEl.textContent = "Ask your admin for a new link.";
      showError(err.message);
      const back = el("a", "btn btn-quiet auth-submit", "Back to sign in");
      back.href = "/login";
      bodyEl.replaceChildren(back);
      return;
    }

    const isReset = info.purpose === "reset";
    document.title = (isReset ? "Reset password" : "Accept invite") + " · Shiel";
    titleEl.textContent = isReset ? "Reset password" : "You're invited";
    subEl.textContent = isReset
      ? `Choose a new password for ${info.email}.`
      : (info.email
          ? `Create your Shiel account for ${info.email} using SSO or a password.`
          : "Create your Shiel account using SSO or a password.");

    const stack = el("div", "auth-body-stack");
    const sso = !isReset ? ssoButtons(info.providers, { inviteToken: token }) : null;
    if (sso) stack.append(sso);
    if (sso && info.password_enabled) stack.append(el("div", "auth-divider", "or set a password"));

    if (info.password_enabled) {
      const form = el("form", "auth-form");
      const emailIn = textInput("email", "email", "you@example.com", "email", {
        required: true, value: info.email || "", readOnly: Boolean(info.email),
      });
      let nameIn = null;
      if (!isReset) nameIn = textInput("text", "name", "Your name", "name");
      const pwIn = textInput("password", "password", "At least 10 characters", "new-password", { required: true, minLength: 10 });
      const pw2In = textInput("password", "password2", "Repeat password", "new-password", { required: true, minLength: 10 });

      form.append(field("Email", emailIn));
      if (nameIn) form.append(field("Display name (optional)", nameIn));
      form.append(field(isReset ? "New password" : "Password", pwIn), field("Confirm password", pw2In));

      const btn = el("button", "btn btn-primary auth-submit", isReset ? "Update password" : "Create account");
      btn.type = "submit";
      form.append(btn);

      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        if (pwIn.value !== pw2In.value) { showError("Passwords don't match."); return; }
        btn.disabled = true;
        try {
          const res = await postJson(`/api/auth/invite/${encodeURIComponent(token)}`, {
            email: emailIn.value.trim(),
            name: nameIn ? nameIn.value.trim() : "",
            password: pwIn.value,
          });
          if (res?.needs_2fa) { renderTwoStep(res.pending, res.next || "/"); return; }
          location.href = res.next || "/";
        } catch (err) {
          showError(err.message);
          btn.disabled = false;
        }
      });
      stack.append(form);
    }

    stack.append(el("p", "auth-privacy",
      "Other members can't see your chats, but whoever runs this computer can read stored data and reset your password"));

    bodyEl.replaceChildren(stack);
    const focusable = stack.querySelector("input:not([disabled])");
    if (focusable) focusable.focus();
  }

  // ---------------------------------------------------------------- boot
  (async () => {
    const invMatch = /^\/auth\/invite\/([A-Za-z0-9_-]+)$/.exec(location.pathname);
    if (invMatch) {
      await renderInvite(invMatch[1]);
      return;
    }
    try {
      const r = await fetch("/api/auth/status", { cache: "no-store" });
      if (!r.ok) throw new Error(`Status ${r.status}`);
      const status = await r.json();
      lastStatus = status;
      if (params.get("2fa") === "1" && !status.needs_setup) {
        renderTwoStep(null, nextPath);
      } else if (status.needs_setup) {
        renderSetup(status);
      } else {
        renderLogin(status);
      }
    } catch (err) {
      titleEl.textContent = "Sign in";
      subEl.textContent = "Could not load sign-in options.";
      showError(err.message);
    }
  })();
})();
