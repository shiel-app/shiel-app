// Which account this browser's saved state belongs to. server.py stamps <meta name="shiel-account"> into
// index.html, so it is known before anything reads storage. Chats and unsent text (drafts, queued and
// unsent messages) are kept under per-account keys, Account.key(name), and are never read for anyone
// else. The rest of what follows an account is removed when a different one opens the app. Loaded first.
(() => {
  "use strict";

  // This browser's saved state used "qwen." keys before the app was named Shiel: move them over once.
  try {
    for (const k of Object.keys(localStorage)) {
      if (!k.startsWith("qwen.")) continue;
      const to = "shiel." + k.slice(5);
      if (localStorage.getItem(to) == null) localStorage.setItem(to, localStorage.getItem(k));
      localStorage.removeItem(k);
    }
  } catch {}

  const id = document.querySelector('meta[name="shiel-account"]')?.content || "";
  const key = (name) => (id ? `${name}@${id}` : name);
  window.Account = { id, key };
  if (!id) return;

  const CACHE = "shiel.cache.v2", OWNER = "shiel.owner";
  const UNSENT = ["shiel.chatDrafts.v1", "shiel.chatQueues.v1", "shiel.codeDrafts.v1", "shiel.codeQueues.v1", "shiel.chats.v1"];
  const MIRRORS = ["shiel.image.v1", "code.project", "code.prefs", "code.agent", "code.collapsed"];
  try {
    const ls = localStorage;
    // saved before storage was kept per account: unsent text goes to whoever opens the app first
    for (const k of UNSENT) {
      const v = ls.getItem(k);
      if (v == null) continue;
      if (ls.getItem(key(k)) == null) ls.setItem(key(k), v);
      ls.removeItem(k);
    }
    // no one else's chats stay here; the plain key only carries the theme (login.js, oauth-done.js)
    for (const k of Object.keys(ls)) if (k.startsWith(CACHE + "@") && k !== key(CACHE)) ls.removeItem(k);
    const plain = JSON.parse(ls.getItem(CACHE) || "null");
    if (plain && (plain.list || plain.docs)) {
      const theme = plain.settings?.display?.theme;
      ls.setItem(CACHE, JSON.stringify({ settings: { display: theme ? { theme } : {} } }));
    }
    const prev = ls.getItem(OWNER);
    if (prev !== id) ls.setItem(OWNER, id);
    if (prev && prev !== id) {
      for (const k of MIRRORS) ls.removeItem(k);
      sessionStorage.clear();
      // the last person's notifications stop arriving here
      navigator.serviceWorker?.getRegistration().then(async (reg) => {
        for (const n of (await reg?.getNotifications?.()) || []) n.close();
        await (await reg?.pushManager?.getSubscription())?.unsubscribe();
        await navigator.clearAppBadge?.();
      }).catch(() => {});
    }
  } catch {}
  // another tab signed in as someone else: this page must not go on showing or sending the old account's things
  addEventListener("storage", (e) => { if (e.key === OWNER && e.newValue && e.newValue !== id) location.reload(); });
})();
