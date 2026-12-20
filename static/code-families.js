// Sub-sessions in the Code sidebar: a session an agent started (`parent` is its starter's id) is listed
// directly under that session. Pure functions, so the ordering rules can be tested without a page.
//
//   families(items, all) -> [{ root, kids, newest }]
//     items  the sessions to show (already filtered by archive, search, project)
//     all    every known session, so a chain through a hidden session can still be followed
//
// Rules: a session whose nearest shown ancestor exists joins that ancestor's family, one level deep
// (a grandchild sits with its grandparent's family); no shown ancestor, a pinned session, a self-parent or a
// cycle makes it an ordinary row. Families are ordered like single rows: pinned first, then by the newest
// update in the family, so a parent never looks older than a child that just worked. Kids: newest first.
(() => {
  "use strict";
  const at = (s) => Date.parse(s?.updatedAt) || 0;

  function families(items, all) {
    const shown = new Map();
    for (const s of items) shown.set(s.id, s);
    const known = new Map();
    for (const s of all || items) known.set(s.id, s);
    for (const s of items) known.set(s.id, s);

    // the nearest shown ancestor, following `parent` through sessions that are not shown
    const anchor = new Map();
    for (const s of items) {
      let a = null;
      if (!s.pinned && s.parent && s.parent !== s.id) {
        const seen = new Set([s.id]);
        let p = known.get(s.parent);
        while (p && !seen.has(p.id)) {
          if (shown.has(p.id)) { a = p; break; }
          seen.add(p.id);
          p = p.parent ? known.get(p.parent) : null;
        }
      }
      anchor.set(s.id, a);
    }
    // a cycle of anchors has no top: cut it where the walk first meets itself
    const done = new Set();
    for (const s of items) {
      const path = new Set();
      let c = s;
      while (c && !done.has(c.id)) {
        if (path.has(c.id)) { anchor.set(c.id, null); break; }
        path.add(c.id);
        c = anchor.get(c.id);
      }
      for (const id of path) done.add(id);
    }

    const rootOf = (s) => { let c = s; while (anchor.get(c.id)) c = anchor.get(c.id); return c; };
    const fam = new Map();
    for (const s of items) {
      const r = rootOf(s);
      if (!fam.has(r.id)) fam.set(r.id, { root: r, kids: [], newest: at(r) });
      if (r !== s) { const f = fam.get(r.id); f.kids.push(s); f.newest = Math.max(f.newest, at(s)); }
    }
    const out = [...fam.values()];
    for (const f of out) f.kids.sort((a, b) => at(b) - at(a));
    // stable: ties keep the list's own order
    return out.map((f, i) => [f, i]).sort(([a, i], [b, j]) => (!!b.root.pinned - !!a.root.pinned) || (b.newest - a.newest) || (i - j)).map(([f]) => f);
  }

  const api = { families };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else window.CodeFamilies = api;
})();
