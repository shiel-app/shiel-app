// Media pieces for chat: photo grids, video cards, the photo viewer, source chips, file chips.
(() => {
  "use strict";
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const img = (url, w) => window.Api.imgUrl(url, w);
  const web = (u) => (/^https?:\/\//i.test(u || "") ? u : null);
  const host = (u) => { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; } };
  const ratio = (size) => {
    const m = /(\d+)\s*[x×]\s*(\d+)/i.exec(size || "");
    const r = m ? +m[1] / +m[2] : 1.5;
    return Math.min(2.4, Math.max(0.55, r || 1.5));
  };
  const ICON = {
    play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l11-6.5z" fill="currentColor" stroke="none"/></svg>',
    prev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg>',
    next: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>',
    close: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>',
    out: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 5h5v5M19 5l-8 8M17 14v5H5V7h5"/></svg>',
    doc: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/></svg>',
    pdf: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4M9.5 16.5h5M9.5 13h5"/></svg>',
    code: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 8l-4 4 4 4M15 8l4 4-4 4"/></svg>',
    x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>',
    warn: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17.5v.01"/></svg>',
  };

  // ------------------------------------------------------------ photo viewer
  let box = null, list = [], at = 0;
  function ensureBox() {
    if (box) return box;
    box = el("dialog", "lightbox");
    box.setAttribute("aria-label", "Photo viewer");
    box.innerHTML = `
      <div class="lb-stage"><img class="lb-img" alt=""><p class="lb-wait" hidden>Loading…</p></div>
      <div class="lb-bar">
        <div class="lb-text"><p class="lb-cap"></p><a class="lb-link" target="_blank" rel="noopener noreferrer"></a></div>
        <span class="lb-count"></span>
      </div>
      <button type="button" class="lb-btn lb-prev" aria-label="Previous photo" data-tooltip="Previous">${ICON.prev}</button>
      <button type="button" class="lb-btn lb-next" aria-label="Next photo" data-tooltip="Next">${ICON.next}</button>
      <button type="button" class="lb-btn lb-close" aria-label="Close" data-tooltip="Close">${ICON.close}</button>`;
    document.body.append(box);
    box.querySelector(".lb-prev").onclick = () => show(at - 1, "left");
    box.querySelector(".lb-next").onclick = () => show(at + 1, "right");
    // the black stage fades; the photo itself scales in and out like a dialog card (Esc goes the same way)
    const shut = () => {
      if (!window.Anim) return box.close();
      Anim.leave(box.querySelector(".lb-img"), "modal", { then() {} });
      return Anim.closeDialog(box, "fade");
    };
    box.addEventListener("cancel", (e) => { e.preventDefault(); shut(); });
    box.querySelector(".lb-close").onclick = shut;
    box.addEventListener("click", (e) => { if (e.target === box || e.target.classList.contains("lb-stage")) shut(); });
    box.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft") show(at - 1, "left");
      if (e.key === "ArrowRight") show(at + 1, "right");
    });
    // a one-finger sideways swipe changes the photo; a mostly vertical drag, a pinch, or a drag while
    // the page is zoomed in (pinch zoom, to look closer) does not
    let p0 = null;
    box.addEventListener("touchstart", (e) => {
      p0 = e.touches.length === 1 && (window.visualViewport?.scale ?? 1) <= 1.01 ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
    }, { passive: true });
    box.addEventListener("touchmove", (e) => { if (e.touches.length > 1) p0 = null; }, { passive: true });
    box.addEventListener("touchcancel", () => { p0 = null; }, { passive: true });
    box.addEventListener("touchend", (e) => {
      if (!p0 || e.touches.length) { if (!e.touches.length) p0 = null; return; }
      const dx = e.changedTouches[0].clientX - p0.x, dy = e.changedTouches[0].clientY - p0.y; p0 = null;
      if (Math.abs(dx) > 50 && Math.abs(dx) > 1.5 * Math.abs(dy)) show(at + (dx < 0 ? 1 : -1), dx < 0 ? "right" : "left");
    });
    const im = box.querySelector(".lb-img");
    im.addEventListener("load", () => { box.querySelector(".lb-wait").hidden = true; im.classList.remove("waiting"); });
    im.addEventListener("error", () => {
      const cur = list[at];
      if (cur?.fallback && im.dataset.tried !== "1") { im.dataset.tried = "1"; im.src = cur.fallback; return; }
      box.querySelector(".lb-wait").hidden = false;
      box.querySelector(".lb-wait").textContent = "This photo couldn't be loaded.";
    });
    return box;
  }
  // from: the side the photo slides in from when stepping to a neighbour; none = it is opening (the caller animates)
  function show(i, from) {
    if (!list.length) return;
    at = (i + list.length) % list.length;
    const it = list[at], b = ensureBox();
    const im = b.querySelector(".lb-img");
    im.dataset.tried = "";
    im.classList.add("waiting");
    const wait = b.querySelector(".lb-wait");
    wait.hidden = false; wait.textContent = "Loading…";
    im.src = it.src; im.alt = it.caption || "";
    if (from && window.Anim) Anim.enter(im, "slideX", { dir: from });
    b.querySelector(".lb-cap").textContent = it.caption || "";
    const link = b.querySelector(".lb-link");
    link.hidden = !it.link;
    if (it.link) { link.href = it.link; link.innerHTML = `${it.linkText || host(it.link)} ${ICON.out}`; }
    b.querySelector(".lb-count").textContent = list.length > 1 ? `${at + 1} of ${list.length}` : "";
    b.querySelector(".lb-prev").hidden = b.querySelector(".lb-next").hidden = list.length < 2;
  }
  function openViewer(items, index = 0) {
    list = items; ensureBox();
    show(index);
    if (window.Anim) { Anim.openDialog(box, "fade"); Anim.enter(box.querySelector(".lb-img"), "modal"); }   // reopened mid-exit: both spring back
    else if (!box.open) box.showModal();
  }

  // Photos inside reply text open in the viewer too (with every photo of that reply).
  document.addEventListener("click", (e) => {
    const im = e.target.closest(".md-figure img");
    if (!im) return;
    const scope = im.closest(".body") || document;
    const all = [...scope.querySelectorAll(".md-figure img")];
    openViewer(all.map((x) => ({ src: img(x.dataset.full, 1600), fallback: x.src, caption: x.alt, link: web(x.dataset.orig), linkText: "Open original" })),
      all.indexOf(im));
  });

  // ------------------------------------------------------------ photo grid (search results)
  function gallery(items, { max = 8 } = {}) {
    const wrap = el("div", "gallery");
    const grid = el("div", "gal-rows");
    items = items.filter((it) => it.image_p || it.thumbnail_p);
    const viewer = items.map((it) => ({ src: img(it.image_p || it.thumbnail_p, 1600), fallback: img(it.thumbnail_p || it.image_p, 640), caption: it.title, link: web(it.url) }));
    const tiles = items.map((it, i) => {
      const r = ratio(it.size);
      const b = el("button", "gal-tile");
      b.type = "button";
      b.style.flex = `${r} 1 ${(r * 8.25).toFixed(2)}rem`;
      b.style.setProperty("--ar", r.toFixed(3));
      b.setAttribute("aria-label", `Open photo: ${it.title || "untitled"}`);
      const im = el("img");
      im.alt = ""; im.loading = "lazy"; im.decoding = "async";
      im.src = img(it.thumbnail_p || it.image_p, it.thumbnail_p ? null : 480);
      im.addEventListener("error", () => {
        if (it.thumbnail_p && it.image_p && !im.dataset.retry) { im.dataset.retry = "1"; im.src = img(it.image_p, 480); return; }
        if (b.classList.contains("gal-more")) expand();   // the "+N" tile can't go: show the rest instead
        b.remove(); // drop photos that can't be shown
      });
      // search thumbnails are often tiny: swap in a sharper copy once it has loaded
      if (it.thumbnail_p && it.image_p) im.addEventListener("load", () => {
        if (im.dataset.retry || im.naturalWidth >= 360) return;
        const sharp = new Image();
        sharp.onload = () => { if (sharp.naturalWidth > im.naturalWidth) im.src = sharp.src; };
        sharp.src = img(it.image_p, 480);
      }, { once: true });
      const cap = el("span", "gal-src", host(it.url || ""));
      b.append(im, cap);
      b.onclick = () => openViewer(viewer, i);
      return b;
    });
    tiles.forEach((t, i) => { if (i >= max) t.hidden = true; grid.append(t); });
    wrap.append(grid);
    // more than fit: the last tile shown stands for the rest ("+N") and shows them all
    let more = null;
    function expand() {
      if (!more) return;
      const { tile, plus, label, open } = more;
      more = null;
      tiles.forEach((t) => (t.hidden = false));
      plus.remove(); tile.classList.remove("gal-more");
      tile.setAttribute("aria-label", label); tile.onclick = open;
    }
    if (items.length > max) {
      const tile = tiles[max - 1];
      const plus = el("span", "gal-plus", `+${items.length - max + 1}`);
      plus.setAttribute("aria-hidden", "true");
      more = { tile, plus, label: tile.getAttribute("aria-label"), open: tile.onclick };
      tile.classList.add("gal-more"); tile.append(plus);
      tile.setAttribute("aria-label", `Show all ${items.length} photos`);
      tile.onclick = expand;
    }
    return wrap;
  }

  // ------------------------------------------------------------ video cards (search results)
  function videoRow(items) {
    const wrap = el("div", "videos");
    const player = el("div", "vplayer");
    player.hidden = true;
    const row = el("div", "vrow");
    for (const it of items) {
      if (!web(it.url)) continue;
      const card = el("div", "vcard");
      const e = it.embed && /^https:\/\/(www\.youtube-nocookie\.com|player\.vimeo\.com)\//.test(it.embed) ? it.embed : null;
      const thumb = el(e ? "button" : "a", "vcard-thumb");
      if (e) { thumb.type = "button"; thumb.setAttribute("aria-label", `Play: ${it.title || "video"}`); }
      else { thumb.href = it.url; thumb.target = "_blank"; thumb.rel = "noopener noreferrer"; thumb.setAttribute("aria-label", `Open video: ${it.title || ""}`); }
      const tsrc = it.thumbnail_p ? img(it.thumbnail_p, 480) : "";
      if (tsrc) {
        const im = el("img"); im.alt = ""; im.loading = "lazy"; im.src = tsrc;
        im.addEventListener("error", () => im.remove());
        thumb.append(im);
      }
      const ico = el("span", "play-ico"); ico.setAttribute("aria-hidden", "true");
      thumb.append(ico);
      if (it.duration) thumb.append(el("span", "vdur", it.duration));
      const title = el("a", "vcard-title", it.title || it.url);
      title.href = it.url; title.target = "_blank"; title.rel = "noopener noreferrer";
      const meta = el("span", "vcard-meta", [it.author, host(it.url)].filter(Boolean).join(", "));
      card.append(thumb, title, meta);
      if (e) thumb.onclick = () => {
        for (const c of row.querySelectorAll(".vcard.active")) c.classList.remove("active");
        card.classList.add("active");
        player.hidden = false;
        player.dataset.embed = e;
        player.innerHTML = "";
        const f = el("iframe", "md-frame");
        f.src = e + (e.includes("?") ? "&" : "?") + "autoplay=1";
        f.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen";
        f.allowFullscreen = true; f.referrerPolicy = "strict-origin-when-cross-origin"; f.title = it.title || "Video";
        const close = el("button", "vplayer-close"); close.type = "button"; close.innerHTML = ICON.x; close.setAttribute("aria-label", "Close video"); close.dataset.tooltip = "Close";
        close.onclick = () => { player.hidden = true; player.innerHTML = ""; card.classList.remove("active"); };
        player.append(f, close);
      };
      row.append(card);
    }
    wrap.append(player, row);
    fadeEnd(row);
    return wrap;
  }
  // The row fades at its right edge while it scrolls on: .at-end lifts the fade (chat.css .vrow). The class flips
  // only when the answer changes, so a scroll is a passive listener and a cheap compare, not an animation.
  function fadeEnd(row) {
    let end = null;
    const paint = () => {
      const now = row.scrollWidth - row.clientWidth - row.scrollLeft < 2;
      if (now !== end) { end = now; row.classList.toggle("at-end", now); }
    };
    row.addEventListener("scroll", paint, { passive: true });
    if (window.ResizeObserver) new ResizeObserver(paint).observe(row);
    new MutationObserver(paint).observe(row, { childList: true });
    paint();
  }

  // ------------------------------------------------------------ sources
  function sourceChips(sources, { max = 5 } = {}) {
    const seen = new Set();
    const uniq = sources.filter((s) => /^https?:/i.test(s.url || "") && !seen.has(s.url) && seen.add(s.url));
    if (!uniq.length) return null;
    const wrap = el("div", "source-chips");
    wrap.setAttribute("aria-label", "Sources");
    const chips = uniq.map((s) => {
      const a = el("a", "chip");
      a.href = s.url; a.target = "_blank"; a.rel = "noopener noreferrer"; a.title = s.title || s.url;
      const h = host(s.url);
      if (s.icon_p) {
        const fav = el("img", "fav"); fav.alt = ""; fav.loading = "lazy";
        fav.src = img(s.icon_p, null);
        fav.addEventListener("error", () => fav.replaceWith(el("span", "fav blank", h.slice(0, 1).toUpperCase())));
        a.append(fav);
      } else a.append(el("span", "fav blank", h.slice(0, 1).toUpperCase()));
      a.append(el("span", "chip-host", h));
      return a;
    });
    chips.forEach((c, i) => { if (i >= max) c.hidden = true; wrap.append(c); });
    if (uniq.length > max) {
      const more = el("button", "chip more", `+${uniq.length - max} more`);
      more.type = "button";
      more.onclick = () => { chips.forEach((c) => (c.hidden = false)); more.remove(); };
      wrap.append(more);
    }
    return wrap;
  }

  // ------------------------------------------------------------ files
  const fmtSize = (n) => (n > 1048576 ? `${(n / 1048576).toFixed(1)} MB` : n > 1024 ? `${Math.round(n / 1024)} KB` : `${n || 0} B`);
  const fmtT = (s) => `${Math.floor((s || 0) / 60)}:${String(Math.round((s || 0) % 60)).padStart(2, "0")}`;
  function docIcon(name) {
    const ext = (name || "").split(".").pop().toLowerCase();
    if (ext === "pdf") return ICON.pdf;
    if (/^(js|ts|tsx|jsx|py|rb|go|rs|c|cc|cpp|h|java|kt|swift|sh|json|yaml|yml|toml|html|css|sql)$/.test(ext)) return ICON.code;
    return ICON.doc;
  }
  function docMeta(f) {
    if (f.pages) return `${f.pages} page${f.pages === 1 ? "" : "s"}`;
    if (f.lines) return `${f.lines} line${f.lines === 1 ? "" : "s"}`;
    return fmtSize(f.size);
  }

  // One attachment as shown in the composer (a = {state, kind, name, preview, file, error}).
  function attachmentChip(a, onRemove) {
    const failed = a.state === "error";   // any kind shows as a named row with the reason
    const c = el("div", `att ${failed ? "document failed" : a.kind}${a.state === "uploading" ? " busy" : ""}`);
    if (!failed && (a.kind === "image" || a.kind === "video")) {
      const im = el("img"); im.alt = ""; im.src = a.preview || (a.file ? window.Api.fileUrl(a.file.id) : "");
      c.append(im);
      if (a.kind === "video") { const p = el("span", "play-ico small"); p.setAttribute("aria-hidden", "true"); c.append(p); if (a.duration) c.append(el("span", "vdur", fmtT(a.duration))); }
    } else {
      const i = el("span", "att-ico"); i.innerHTML = a.state === "error" ? ICON.warn : docIcon(a.name);
      const t = el("span", "att-text");
      t.append(el("span", "att-name", a.name), el("span", "att-meta", a.state === "error" ? a.error : a.state === "uploading" ? (a.progress || "Uploading…") : docMeta(a.file || {})));
      c.append(i, t);
    }
    if (a.state === "uploading") c.append(el("span", "att-spin"));
    const x = el("button", "att-x"); x.type = "button"; x.innerHTML = ICON.x; x.setAttribute("aria-label", `Remove ${a.name}`); x.dataset.tooltip = "Remove";
    x.onclick = onRemove;
    c.append(x);
    return c;
  }

  // Files on a sent message.
  function messageFiles(files) {
    const wrap = el("div", "msg-files");
    const photos = files.filter((f) => f.kind === "image");
    const viewer = photos.map((f) => ({ src: window.Api.fileUrl(f.id), caption: f.name }));
    for (const f of files) {
      if (f.kind === "image") {
        const b = el("button", "mf-img"); b.type = "button"; b.setAttribute("aria-label", `Open ${f.name}`);
        const im = el("img"); im.alt = f.name || ""; im.loading = "lazy"; im.src = window.Api.fileUrl(f.id);
        b.append(im); b.onclick = () => openViewer(viewer, photos.indexOf(f));
        wrap.append(b);
      } else if (f.kind === "video") {
        const frames = f.frames || [];
        const b = el("button", "mf-img mf-video"); b.type = "button"; b.setAttribute("aria-label", `Show frames from ${f.name}`);
        const im = el("img"); im.alt = ""; im.loading = "lazy"; if (frames[0]) im.src = window.Api.fileUrl(frames[0].id);
        const p = el("span", "play-ico small"); p.setAttribute("aria-hidden", "true");
        b.append(im, p, el("span", "vdur", fmtT(f.duration)));
        b.onclick = () => openViewer(frames.map((fr) => ({ src: window.Api.fileUrl(fr.id), caption: `${f.name}, frame at ${fmtT(fr.t)}` })), 0);
        wrap.append(b);
      } else {
        const a = el("a", "mf-doc");
        a.href = window.Api.fileUrl(f.id); a.target = "_blank"; a.rel = "noopener";
        const i = el("span", "att-ico"); i.innerHTML = docIcon(f.name);
        const t = el("span", "att-text");
        t.append(el("span", "att-name", f.name), el("span", "att-meta", docMeta(f)));
        a.append(i, t);
        wrap.append(a);
      }
    }
    return wrap;
  }

  window.Media = { gallery, videoRow, sourceChips, attachmentChip, messageFiles, openViewer, host, fmtT };
})();
