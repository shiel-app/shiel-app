// Interactive Code cards shared by agents: plans, forms, questions, task lists and findings. code.js owns
// the session and the server; everything here takes what to show and calls back with what was chosen.
(() => {
  "use strict";
  function h(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const c of kids.flat()) if (c != null && c !== false) n.append(c.nodeType ? c : String(c));
    return n;
  }
  function markdown(text, cls) {
    const body = h("div", { class: "body " + (cls || "") });
    if (window.renderMarkdown) body.innerHTML = window.renderMarkdown(text);
    else body.textContent = text;
    try { window.enhanceMarkdown?.(body); } catch {}
    return body;
  }
  // Text someone is asked to allow: a long one shows its first lines, "N more lines" and always its last
  // lines, so an ending like "| sh" can't sit out of sight. Lines are counted as drawn, so one very long
  // command folds too.
  function folded(text) {
    const short = matchMedia("(max-height: 760px)").matches, tiny = matchMedia("(max-height: 500px)").matches;
    const top = tiny ? 1 : short ? 2 : 4, end = short ? 2 : 3;
    const code = h("code", { class: "cc-fold-text", text });
    const head = h("div", { class: "cc-fold-head" }, code);
    const tail = h("div", { class: "cc-fold-tail", "aria-hidden": "true", hidden: true }, h("code", { class: "cc-fold-text", text }));
    const more = h("button", { type: "button", class: "cc-fold-more", "aria-expanded": "false", hidden: true });
    let open = false;
    const paint = () => {
      const line = parseFloat(getComputedStyle(code).lineHeight);
      if (!line || !code.offsetHeight) return;
      const hidden = Math.round(code.offsetHeight / line) - top - end;
      const long = hidden > 1, fold = long && !open;
      head.style.maxHeight = fold ? `${top * line}px` : "";
      tail.hidden = !fold; tail.style.height = `${end * line}px`;
      more.hidden = !long;
      more.textContent = open ? "Show less" : `${hidden} more lines`;
      more.setAttribute("aria-expanded", String(open));
    };
    more.onclick = (e) => { e.preventDefault(); open = !open; paint(); };
    new ResizeObserver(paint).observe(code);   // fires once it is on screen, and when the width changes
    return h("div", { class: "cc-fold" }, head, more, tail);
  }
  // a web address: the site's name on its own line, then the whole address
  function address(url) {
    let site = "";
    try { site = new URL(url).host; } catch {}
    return h("div", { class: "cc-addr" }, h("strong", { class: "cc-host", text: site || "Unknown site" }),
      h("div", { class: "code-path" }, folded(url)));
  }
  // while part of a card's body is below what shows, say so above the buttons (pressing it scrolls down)
  function watchBelow(card) {
    const body = card.querySelector(".code-card-body");
    if (!body || card.querySelector(".code-card-below")) return;
    const below = h("button", { type: "button", class: "code-card-below", hidden: true, text: "More below" });
    const paint = () => { below.hidden = body.scrollHeight - body.scrollTop - body.clientHeight <= 2; };
    below.onclick = (e) => { e.preventDefault(); body.scrollBy({ top: body.clientHeight * 0.8, behavior: window.Anim?.reduced?.() ? "auto" : "smooth" }); };
    body.after(below);
    body.addEventListener("scroll", paint, { passive: true });
    const sizes = new ResizeObserver(paint);
    for (const el of [body, ...body.children]) sizes.observe(el);
  }

  // the pinned "waiting for you" card; the composer is a form, so nothing inside may submit it
  function card(label, more, body, actions) {
    return h("div", { class: "code-card cc-card", role: "group", "aria-label": label },
      h("div", { class: "code-card-head" },
        h("span", { class: "code-card-dot", "aria-hidden": "true" }), h("span", { class: "code-card-ask", text: label }),
        more ? h("span", { class: "code-card-more", text: `+${more} more` }) : null),
      body, h("div", { class: "code-card-actions" }, actions));
  }
  // one answer at a time; the buttons come back if sending it failed
  function sender(buttons, answer, onError) {
    return async (allow, reply) => {
      for (const b of buttons) b.disabled = true;
      try { await answer(allow, reply); }
      catch (e) { onError(e); for (const b of buttons) b.disabled = false; }
    };
  }

  // ---------------------------------------------------------------- plan approval
  function planCard(ask, { more, draft, auto, answer, onError }) {
    const note = h("textarea", { class: "input cc-feedback", rows: "2", maxlength: "8000", placeholder: "What should change? (optional)", "aria-label": "What should change in the plan" });
    note.value = draft.feedback || "";
    note.oninput = () => { draft.feedback = note.value; };
    const keep = h("button", { type: "button", class: "btn-quiet", text: "Keep planning" });
    const ok = h("button", { type: "button", class: "btn-primary", text: "Approve" });
    const run = auto ? h("button", { type: "button", class: "btn", text: "Approve with Auto" }) : null;
    const send = sender([keep, ok, run].filter(Boolean), answer, onError);
    keep.onclick = () => send(false, { feedback: note.value.trim() });
    ok.onclick = () => send(true, { mode: "manual" });
    if (run) run.onclick = () => send(true, { mode: "auto" });
    const body = h("div", { class: "code-card-body" },
      ask.plan ? markdown(ask.plan, "cc-plan") : h("p", { class: "code-why", text: "Claude Code didn't include the plan's text. It is described in the replies above." }),
      note,
      h("p", { class: "code-why", text: auto ? "Approve asks before commands. Auto also runs the project's own." : "Edits go ahead; commands still ask." }));
    return card("Plan ready", more, body, [keep, run, ok]);
  }

  // ---------------------------------------------------------------- an app asks for input
  function field(f, draft, name) {
    const id = `${name}-${f.name}`;
    const label = f.title + (f.required ? "" : " (optional)");
    if (draft[f.name] === undefined && f.default !== undefined) draft[f.name] = f.default;
    const help = f.description ? h("small", { class: "cc-help", text: f.description }) : null;
    if (f.type === "boolean") {
      const box = h("input", { type: "checkbox" });
      draft[f.name] = box.checked = draft[f.name] === true;
      box.onchange = () => { draft[f.name] = box.checked; };
      return h("label", { class: "code-q-opt" }, box, h("span", {}, f.title, help));
    }
    if (f.options) {
      const many = f.type === "array";
      const chosen = () => (many ? [].concat(draft[f.name] || []).map(String) : [String(draft[f.name] ?? "")]);
      const boxes = f.options.map((o) => {
        const box = h("input", { type: many ? "checkbox" : "radio", name: id });
        box.checked = chosen().includes(o.value);
        box.onchange = () => { draft[f.name] = many ? f.options.filter((_, i) => boxes[i].checked).map((x) => x.value) : o.value; };
        return box;
      });
      return h("fieldset", { class: "code-q" }, h("legend", { text: label }), help,
        f.options.map((o, i) => h("label", { class: "code-q-opt" }, boxes[i], h("span", { text: o.label }))));
    }
    const number = f.type === "number" || f.type === "integer";
    const type = number ? "number" : { email: "email", uri: "url", date: "date" }[f.format] || "text";
    const input = h("input", { type, id, class: "input", step: f.type === "number" ? "any" : null, maxlength: number ? null : "8000", autocomplete: "off" });
    input.value = draft[f.name] ?? "";
    input.oninput = () => { draft[f.name] = input.value; };
    return h("div", { class: "cc-field" }, h("label", { for: id, text: label }), help, input);
  }

  function formCard(ask, { more, draft, rid, answer, onError }) {
    const values = draft.values || (draft.values = {});
    const no = h("button", { type: "button", class: "btn-quiet", text: "Decline" });
    const yes = h("button", { type: "button", class: "btn-primary", text: "Send" });
    const send = sender([no, yes], answer, onError);
    no.onclick = () => send(false);
    yes.onclick = () => send(true, { content: values });
    const body = h("div", { class: "code-card-body" },
      h("p", { class: "code-card-what" }, h("span", { text: ask.message || `${ask.server} needs a few details` })),
      (ask.fields || []).map((f) => field(f, values, `cc-${rid}`)));
    body.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || window.Keys.composing(e) || e.target.tagName === "TEXTAREA") return;
      e.preventDefault(); if (!yes.disabled) yes.click();
    });
    return card(`${ask.server} asks`, more, body, [no, yes]);
  }

  function urlCard(ask, { more, answer, onError }) {
    const no = h("button", { type: "button", class: "btn-quiet", text: "Decline" });
    const done = h("button", { type: "button", class: "btn", text: "I've finished" });
    const open = h("a", { class: "btn-primary", href: ask.url, target: "_blank", rel: "noopener noreferrer", text: "Open page" });
    const send = sender([no, done], answer, onError);
    no.onclick = () => send(false);
    done.onclick = () => send(true);
    const body = h("div", { class: "code-card-body" },
      h("p", { class: "code-card-what" }, h("span", { text: ask.message || `${ask.server} needs you to visit a page` })),
      address(ask.url));
    return card(`${ask.server} asks`, more, body, [no, done, open]);
  }

  // ---------------------------------------------------------------- the plan, once answered, in the thread
  function planBlock(text, state, open) {
    const d = h("details", { class: "cc-block cc-planblock" },
      h("summary", {}, h("span", { class: "cc-block-title", text: "Plan" }),
        state ? h("span", { class: "tag" + (state === "Approved" ? " ok" : ""), text: state }) : null),
      markdown(text, "cc-plan"));
    d.open = open.has;
    d.ontoggle = () => open.set(d.open);
    return d;
  }

  // ---------------------------------------------------------------- review findings
  function findings(list) {
    const head = h("p", { class: "cc-block-head" }, h("span", { class: "cc-block-title", text: "Review findings" }),
      h("span", { class: "tag", text: list.length ? String(list.length) : "None" }));
    if (!list.length) return h("div", { class: "cc-block cc-findings" }, head, h("p", { class: "code-why", text: "No problems found." }));
    return h("div", { class: "cc-block cc-findings" }, head, h("ol", {}, list.map((f) => {
      const where = f.file ? `${f.file}${f.line ? ":" + f.line : ""}` : "";
      const tags = [f.severity, f.category, f.verdict].filter(Boolean);
      return h("li", {},
        h("p", { class: "cc-find-sum", text: f.summary }),
        h("p", { class: "cc-find-meta" }, where ? h("code", { text: where }) : null, tags.map((t) => h("span", { class: "tag", text: t.replace(/_/g, " ").toLowerCase() }))),
        f.detail ? h("p", { class: "cc-find-detail", text: f.detail }) : null);
    })));
  }

  // ---------------------------------------------------------------- what a command printed
  function commandOutput(command, text) {
    const rich = /^#{1,4} |\n#{1,4} |\n\|[-: |]+\|/.test(text);
    return h("div", { class: "cc-block cc-output" },
      command ? h("p", { class: "cc-block-head" }, h("span", { class: "cc-block-title cc-mono", text: "/" + command })) : null,
      rich ? markdown(text) : h("pre", {}, h("code", { text })));
  }

  // ---------------------------------------------------------------- the task checklist
  const MARK = { completed: "Done", in_progress: "In progress", pending: "To do" };
  // pinned above the message box while there is work left on it
  function todos(items, { busy, open, onToggle }) {
    const done = items.filter((t) => t.status === "completed").length;
    const now = items.find((t) => t.status === "in_progress") || items.find((t) => t.status === "pending");
    const d = h("details", { class: "cc-todos" },
      h("summary", {},
        h("span", { class: busy && now ? "door sm live" : "door sm off", "aria-hidden": "true" }),
        h("span", { class: "cc-todos-now" + (busy && now ? " live-text" : ""), text: now ? (busy && now.status === "in_progress" && now.active) || now.subject : "All tasks done" }),
        h("span", { class: "cc-todos-count", text: `${done} of ${items.length}` })),
      h("ul", {}, items.map((t) => h("li", { class: "cc-todo " + t.status },
        h("span", { class: "cc-todo-mark", "aria-hidden": "true" }),
        h("span", { class: "cc-todo-text", text: t.subject }),
        h("span", { class: "sr-only", text: `, ${MARK[t.status]}` })))));
    d.open = open;
    d.ontoggle = () => onToggle(d.open);
    return d;
  }

  window.CodeCards = { folded, address, watchBelow, planCard, formCard, urlCard, planBlock, findings, commandOutput, todos };
})();
