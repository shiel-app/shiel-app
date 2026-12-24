// Shiel Desktop updates: a small non-modal notice when a newer version is ready, a rollback notice when the
// last update did not start cleanly, "Update the server too" when the app is newer than the Shiel server it
// installed here, and the "Check for updates automatically" switch in the app's popover. All logic lives in
// the app (src-tauri/src/updater.rs, server_update.rs); this only shows state and sends clicks. Silent when
// there is nothing to say.
(() => {
  "use strict";

  const POLL_MS = 10 * 60 * 1000;
  let note = null;
  let busy = false;
  let shownKey = "";

  async function uapi(method, path, body) {
    const init = { method, cache: "no-store", headers: {} };
    if (method !== "GET") init.headers["x-shiel-update"] = "1";
    if (body !== undefined) {
      init.body = JSON.stringify(body);
      init.headers["Content-Type"] = "application/json";
    }
    const r = await fetch(path, init);
    let data = null;
    try { data = await r.json(); } catch {}
    if (!r.ok) throw Object.assign(new Error(data?.error || `Update request failed (${r.status})`), { status: r.status });
    return data;
  }

  const tell = (msg, error) => window.appShell?.toast?.(msg, error ? { error: true } : undefined);

  function btn(label, onclick, primary) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "upd-btn" + (primary ? " primary" : "");
    b.textContent = label;
    b.addEventListener("click", onclick);
    return b;
  }

  function hide() {
    if (!note) return;
    const n = note;
    shownKey = "";
    if (window.Anim) Anim.leave(n, "pop", { then: () => { n.hidden = true; } });
    else n.hidden = true;
  }

  function show(key, title, body, buttons) {
    if (!note) {
      note = document.createElement("div");
      note.className = "upd-note";
      note.setAttribute("role", "status");
      note.hidden = true;
      document.body.append(note);
    }
    if (shownKey === key && !note.hidden) return;
    shownKey = key;
    const t = document.createElement("div");
    t.className = "upd-title";
    t.textContent = title;
    const b = document.createElement("div");
    b.className = "upd-body";
    b.textContent = body || "";
    const a = document.createElement("div");
    a.className = "upd-actions";
    a.append(...buttons);
    note.replaceChildren(t, b, a);
    note.hidden = false;
    window.Anim?.enter(note, "pop");
  }

  async function act(fn, failMsg) {
    if (busy) return;
    busy = true;
    try { await fn(); }
    catch (e) { tell(e.message || failMsg, true); }
    finally { busy = false; }
  }

  function renderUpdate(u) {
    const buttons = [];
    const go = btn("Update and restart", () => act(async () => {
      go.disabled = true;
      go.textContent = "Updating…";
      try { await uapi("POST", "/_desktop/update/install"); }
      catch (e) { go.disabled = false; go.textContent = "Update and restart"; throw e; }
    }), true);
    buttons.push(
      go,
      btn("Later", hide),
      btn("Skip this version", () => act(async () => {
        await uapi("POST", "/_desktop/update/skip", { version: u.version });
        hide();
      })),
    );
    show(`u:${u.version}`, `Update available: version ${u.version}`, u.notes || "", buttons);
  }

  function renderRollback(r) {
    show(
      `r:${r.new_version}`,
      "Shiel didn't start cleanly after the last update",
      `You can download version ${r.previous_version} again and install it over this one.`,
      [
        btn(`Download version ${r.previous_version}`, () => act(async () => {
          await uapi("POST", "/_desktop/update/rollback/open");
        }), true),
        btn("Skip this version", () => act(async () => {
          await uapi("POST", "/_desktop/update/skip", { version: r.new_version });
          await uapi("POST", "/_desktop/update/rollback/dismiss");
          hide();
        })),
        btn("Dismiss", () => act(async () => {
          await uapi("POST", "/_desktop/update/rollback/dismiss");
          hide();
        })),
      ],
    );
  }

  let serverLater = false;
  function renderServer(o) {
    const go = btn("Update the server too", () => act(async () => {
      go.disabled = true;
      go.textContent = "Updating…";
      try { await uapi("POST", "/_desktop/server-update"); }
      catch (e) { go.disabled = false; go.textContent = "Update the server too"; throw e; }
      tell("Server updated");
      location.reload();   // the server serves the page, so load the new one
    }, "The server update didn't finish."), true);
    show(
      `s:${o.server_version}`,
      "Update the server too",
      `Shiel on this computer is version ${o.server_version}. The app is version ${o.app_version}.`,
      [go, btn("Later", () => { serverLater = true; hide(); })],
    );
  }

  // The popover is desktop.js's; the switch is added to it once. Hidden in builds that can't update themselves.
  let auto = null;
  function paintAuto(s) {
    const menu = document.querySelector(".desk-pop-menu");
    if (!menu) return;
    if (!auto) {
      const row = document.createElement("label");
      row.className = "switch-row desk-auto";
      const text = document.createElement("span");
      text.className = "switch-text";
      text.textContent = "Check for updates automatically";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.className = "switch";
      input.setAttribute("role", "switch");
      input.addEventListener("change", async () => {
        try { await uapi("POST", "/_desktop/update/auto", { enabled: input.checked }); }
        catch (e) { input.checked = !input.checked; tell(e.message, true); }
      });
      row.append(text, input);
      menu.before(row);
      auto = { row, input };
    }
    auto.row.hidden = !s.enabled;
    auto.input.checked = s.auto_check !== false;
  }

  async function refresh() {
    let s;
    try { s = await uapi("GET", "/_desktop/update/status"); } catch { return; }
    if (!s) return;
    paintAuto(s);
    if (s.installing || busy) return;
    if (s.rollback) return renderRollback(s.rollback);
    if (s.enabled && s.available) return renderUpdate(s.available);
    let server = null;
    try { server = (await uapi("GET", "/_desktop/server-update")).offer; } catch {}
    if (busy) return;
    if (server && !serverLater) renderServer(server);
    else if (note && !note.hidden) hide();
  }

  // Menu hook: window.ShielDesktop?.checkForUpdates?.() style entry for a tray or app menu item.
  window.ShielUpdater = {
    async checkNow() {
      try {
        const r = await uapi("POST", "/_desktop/update/check");
        if (r.available) await refresh();
        else tell("Shiel is up to date.");
      } catch (e) { tell(e.message, true); }
    },
    refresh,
  };

  setTimeout(refresh, 2 * 1000);    // at start: the server offer and the switch
  setTimeout(refresh, 35 * 1000);   // after the first background check
  setInterval(refresh, POLL_MS);
  window.addEventListener("focus", refresh);
})();
