// In-app dialogs: the app's own confirm / prompt, so nothing ever opens the browser's or the
// system's native alert box. Promise-based, built on <dialog> (focus trap, Esc, backdrop) and the
// shared .field / .btn-* styles.
//
//   if (!await Dialog.confirm("Delete this chat?", { title: "Delete chat", ok: "Delete", danger: true })) return;
//   const repo = await Dialog.prompt({ title: "Add GitHub repo", label: "Repository", placeholder: "owner/name",
//                                      hint: "…", ok: "Clone", validate: (v) => v.includes("/") ? "" : "Use owner/name." });
//
// prompt resolves to the trimmed string, or null when cancelled.
(() => {
  "use strict";
  if (window.Dialog) return;

  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  let uid = 0;

  // Close a modal <dialog> from a press on its dimmed backdrop (the <dialog> element itself; the card is a child).
  // Acts on click, never on the press: closing on pointerdown / mousedown lets the rest of the tap (the mouseup, the
  // click, on a phone the whole synthesized mouse sequence) land on whatever sat under the backdrop. The press is
  // remembered only so a drag that starts inside the card and ends on the backdrop does not close it.
  function backdrop(dlg, close) {
    let down = false;
    dlg.addEventListener("pointerdown", (e) => { down = e.target === dlg; });
    dlg.addEventListener("click", (e) => { const hit = down && e.target === dlg; down = false; if (hit) close(); });
  }

  function open({ title, message, field, ok = "OK", cancel = "Cancel", danger = false, validate = null, confirmOnly = false }) {
    return new Promise((resolve) => {
      const d = el("dialog", "dlg");
      const form = el("form", "dlg-card"); form.method = "dialog"; form.noValidate = true;
      const n = ++uid;
      d.setAttribute("role", confirmOnly ? "alertdialog" : "dialog");
      // name the dialog by its heading; a title-less one is named by its message or field label, never a dangling id
      if (title) {
        const head = el("h2", "dlg-title", title); head.id = `dlgT${n}`;
        form.append(head);
        d.setAttribute("aria-labelledby", head.id);
      } else {
        d.setAttribute("aria-label", message || field?.label || "Dialog");
      }
      if (message) {
        const msg = el("p", "dlg-msg", message); msg.id = `dlgM${n}`;
        form.append(msg);
        d.setAttribute("aria-describedby", msg.id);
      }

      let input = null, err = null;
      if (field) {
        const lab = el("label", "field");
        lab.append(el("span", "field-label", field.label || ""));
        if (field.hint) lab.append(el("span", "field-hint", field.hint));
        input = field.multiline ? el("textarea") : el("input");
        if (!field.multiline) input.type = field.type || "text";
        input.value = field.value || ""; input.placeholder = field.placeholder || "";
        input.autocomplete = "off"; input.autocapitalize = "off"; input.spellcheck = false;
        if (field.type === "url") input.inputMode = "url";
        err = el("span", "dlg-err"); err.hidden = true; err.setAttribute("role", "alert");
        input.addEventListener("input", () => { err.hidden = true; lab.classList.remove("error"); input.removeAttribute("aria-invalid"); });
        lab.append(input, err);
        form.append(lab);
      }

      const acts = el("div", "btn-row dlg-acts");
      const no = el("button", "btn-quiet", cancel); no.type = "button";
      const yes = el("button", danger ? "btn-danger" : "btn-primary", ok); yes.type = "submit";
      acts.append(no, yes);
      form.append(acts);
      d.append(form);

      let done = false;
      const finish = (v) => {
        if (done) return; done = true;
        // the answer and the focus go back now; only the teardown waits for the exit animation
        try { prev?.focus?.({ preventScroll: true }); } catch {}
        resolve(v);
        if (window.Anim) Anim.closeDialog(d, "modal").then(() => d.remove()); else { d.close(); d.remove(); }
      };
      no.onclick = () => finish(confirmOnly ? false : null);
      d.addEventListener("cancel", (e) => { e.preventDefault(); finish(confirmOnly ? false : null); });
      backdrop(d, () => finish(confirmOnly ? false : null));
      form.onsubmit = (e) => {
        e.preventDefault();
        if (!input) return finish(true);
        const v = input.value.trim();
        const bad = validate ? validate(v) : (v ? "" : "Enter a value.");
        if (bad) {
          err.textContent = bad; err.hidden = false;
          input.closest(".field").classList.add("error"); input.setAttribute("aria-invalid", "true");
          input.focus();
          return;
        }
        finish(v);
      };

      const prev = document.activeElement;
      document.body.append(d);
      if (window.Anim) { Anim.guardDialog(d, "modal"); Anim.openDialog(d, "modal"); } else d.showModal();
      // a destructive confirm focuses Cancel, so a stray Enter never deletes anything
      (input || (danger ? no : yes)).focus();
      input?.select();
    });
  }

  window.Dialog = {
    backdrop,
    confirm(message, opts = {}) {
      return open({ message, ok: "OK", ...opts, confirmOnly: true });
    },
    prompt(opts = {}) {
      const { label, placeholder, hint, value, type, multiline, ...rest } = opts;
      return open({ ok: "OK", ...rest, field: { label, placeholder, hint, value, type, multiline } });
    },
  };
})();
