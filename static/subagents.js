// Subagents in Code mode: when the main agent hands work to subagents (the `agent` tool), each one is a
// card (its role, task, state, time and steps, and its report), and cards fold into the run of actions
// around them (steps.js). The steps of a subagent arrive as ordinary tool frames carrying `parent`
// (the id of the tool call that started it) and its words as `sub_chunk` frames: code.js files them under
// the card, and asks for this module only to draw it. See code_subagents.py and
// docs/superpowers/specs/2026-12-06-code-subagents-design.md.
(() => {
  "use strict";
  const ROLES = ["scout", "builder", "checker"];   // code_subagents.ROLE_NAMES
  const managed = (t) => ROLES.includes(t.delegate?.type);
  // a scripted workflow (Claude Code's Workflow tool) is its own kind of launch: it starts several agents, so it is
  // neither one of Shiel's roles nor an unmanaged agent that edits on its own
  const workflow = (t) => t?.delegate?.type === "workflow";
  const isAgent = (t) => !!t && t.type === "tool" && t.name === "agent";
  const live = (t) => t.status === "pending" || t.status === "in_progress";
  const waiting = (t) => t.perm?.state === "pending" || (t.kids || []).some((k) => k.perm?.state === "pending");
  const state = (t) => waiting(t) ? "waiting" : t.status === "failed" ? "failed" : live(t) ? "running" : "done";
  const task = (t) => (t.description || t.title || "").replace(/^Agent:\s*/i, "").trim() || "Subagent";
  const clock = (ms) => ms < 1000 ? "" : ms < 60000 ? `${Math.round(ms / 1000)}s` : `${Math.floor(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`;
  const steps = (n) => `${n} step${n === 1 ? "" : "s"}`;

  // text for the "asked by" line of an approval card: the role of the subagent a step belongs to
  function who(t, tools) {
    const p = t?.parent ? tools.get(t.parent) : null;
    return p ? (p.delegate?.type || t.agent?.name || "") : (t?.agent?.name || "");
  }
  // a second-by-second repaint is only needed while one is running
  const running = (items) => items.some((t) => isAgent(t) && live(t));

  // Motion: a card is redrawn from scratch on every change (code.js rebuilds its group), so what enters is
  // decided here by id: the first time a card is drawn while env.motion is set (the session is showing and the
  // group was already on screen) it enters with "item". A redraw takes over the animation still running on the
  // node it replaces, so it neither replays nor jumps.
  const drawn = new Map();   // id -> the card's current node
  const born = new Set();    // ids already drawn once

  // env: { h, md(text) -> html or null, textOf(content), renderTool(t), stop(t), open: Set, icon, motion }
  function card(t, env) {
    const d = build(t, env), prev = drawn.get(t.id);
    drawn.set(t.id, d);
    if (prev && prev !== d) { try { for (const a of prev.getAnimations()) a.effect.target = d; } catch (e) { /* shown at rest */ } }
    else if (!born.has(t.id) && env.motion && window.Anim) window.Anim.enter(d, "item");
    born.add(t.id);
    return d;
  }

  function build(t, env) {
    const { h } = env;
    const s = state(t);
    const kids = t.kids || [];
    const report = (s === "running" || s === "waiting" ? t.report : "") || env.textOf(t.content) || t.report || "";
    const d = h("details", { class: `sa-card ${s}` });
    if (env.open.has(t.id)) d.open = true;
    d.ontoggle = () => { if (d.open) env.open.add(t.id); else env.open.delete(t.id); };
    const sum = h("summary", { class: "sa-sum" });
    sum.append(h("span", { class: s === "running" ? "door sm live" : s === "waiting" ? "code-wait-dot" : "sa-dot " + s, "aria-hidden": "true" }));
    sum.append(h("span", { class: "sa-role", text: workflow(t) ? "workflow" : t.delegate?.type || "agent" }));
    sum.append(h("span", { class: "sa-task" + (s === "running" ? " live-text" : ""), text: task(t) }));
    const elapsed = t.startedAt && (live(t) || t.endedAt) ? clock((t.endedAt || Date.now()) - t.startedAt) : "";
    // the state word sits apart so a phone can drop it (the dot and the group line say it too) and keep the task
    const word = s === "waiting" ? "needs approval" : s === "failed" ? "stopped" : "";
    const count = [kids.length ? steps(kids.length) : "", elapsed].filter(Boolean).join(" · ");
    if (t.delegate?.isolation) sum.append(h("span", { class: "sa-tag", text: "own worktree", title: "Works on its own copy of the project" }));
    const metaEl = h("span", { class: "sa-meta" });
    if (word) metaEl.append(h("span", { class: "sa-state", text: word + (count ? " · " : "") }));
    if (count) metaEl.append(document.createTextNode(count));
    sum.append(metaEl);
    if (live(t) && env.stop && t.perm?.state !== "pending") {   // before its launch is approved there is nothing to stop
      sum.append(h("button", { type: "button", class: "sa-stop", text: "Stop", onclick: (e) => { e.preventDefault(); e.stopPropagation(); e.currentTarget.disabled = true; env.stop(t); } }));
    }
    d.append(sum);
    const body = h("div", { class: "sa-body" });
    if (kids.length) body.append(h("div", { class: "steps sa-steps" }, kids.map((k) => env.renderTool(k))));
    if (report.trim()) {
      const r = h("div", { class: "sa-report body" });
      const html = env.md ? env.md(report.trim()) : null;
      if (html) r.innerHTML = html; else r.textContent = report.trim();
      body.append(h("p", { class: "sa-label", text: s === "done" ? "Report" : "Writing its report" }), r);
    }
    if (!body.childNodes.length) sum.classList.add("bare"); else d.append(body);
    return d;
  }

  // a card as one row of a step group (steps.js)
  function row(t, env) {
    const s = state(t);
    const icon = s === "waiting" ? '<span class="code-wait-dot" aria-hidden="true"></span>' : `<span class="sa-dot ${s}" aria-hidden="true"></span>`;
    return { node: card(t, env), cat: "agent", id: t.id, running: s === "running", waiting: s === "waiting", failed: s === "failed",
             ask: "needs approval", what: task(t), icon };
  }

  window.Subagents = { isAgent, row, who, running, state, managed, workflow };
})();
