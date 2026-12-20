// Service worker: shows push notifications and opens the right chat or session when one is tapped, and
// shows offline.html instead of the browser's error page when the server can't be reached at all.
// The app itself is never cached: every page and file loads fresh from the server. The only copies kept
// are the offline page and what it needs, refreshed each time this worker installs. server.py appends a hash
// of those files to this script when serving it, so a release that changes them reinstalls the worker.
"use strict";

const OFFLINE_CACHE = "shiel-offline-1";
const OFFLINE = "/offline.html";
const OFFLINE_FILES = [OFFLINE, "/offline.js", "/shiel.css", "/login.css", "/shiel-mark-light.svg", "/shiel-mark-dark.svg", "/icon.svg"];

self.addEventListener("install", (e) => {
  self.skipWaiting();
  // best effort: a worker without the offline page still does its other jobs
  e.waitUntil(caches.open(OFFLINE_CACHE)
    .then((c) => c.addAll(OFFLINE_FILES.map((u) => new Request(u, { cache: "reload" }))))
    .catch(() => {}));
});
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k.startsWith("shiel-offline-") && k !== OFFLINE_CACHE) await caches.delete(k);
  // start each page's request while this worker wakes up, so pages don't wait on it
  if (self.registration.navigationPreload) await self.registration.navigationPreload.enable().catch(() => {});
  await self.clients.claim();
})()));

// Pages only, and only when the network fails outright: any answer from the server (an error page, a
// sign-in redirect) goes to the browser untouched.
// The offline page's own files (asked for without a version stamp) fall back the same way.
self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  const page = req.mode === "navigate";
  if (!page && !(url.origin === self.location.origin && !url.search && OFFLINE_FILES.includes(url.pathname))) return;
  e.respondWith((async () => {
    try {
      return (page && await e.preloadResponse) || await fetch(req);
    } catch (err) {
      const kept = await caches.match(page ? OFFLINE : url.pathname, { cacheName: OFFLINE_CACHE });
      if (kept) return kept;
      throw err;
    }
  })());
});

async function setBadge(n) {
  if (!("setAppBadge" in self.navigator) || typeof n !== "number") return;
  try { n > 0 ? await self.navigator.setAppBadge(n) : await self.navigator.clearAppBadge(); } catch {}
}

self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = { body: e.data ? e.data.text() : "" }; }
  // Every push must show a notification: Safari ends the subscription of a site that pushes silently.
  e.waitUntil(Promise.all([
    setBadge(d.badge),
    self.registration.showNotification(d.title || "Shiel", {
      body: d.body || "",
      tag: d.tag || undefined,
      renotify: !!d.tag,
      icon: "/icon-192.png",
      badge: "/badge-96.png",   // Android status bar: white on transparent
      requireInteraction: d.kind === "waiting",
      data: { url: d.url || "/", key: d.tag || null },
    }),
  ]));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = new URL(e.notification.data?.url || "/", self.location.origin);
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const win = wins.find((c) => new URL(c.url).origin === url.origin);
    if (win) {
      // the app routes by its hash: tell the open page where to go instead of reloading it
      win.postMessage({ type: "open", hash: url.hash });
      try { await win.focus(); } catch {}
      return;
    }
    await self.clients.openWindow(url.href);
  })());
});

// The browser replaced the subscription (keys rotated, or it expired): register the new one.
self.addEventListener("pushsubscriptionchange", (e) => {
  e.waitUntil((async () => {
    const r = await fetch("/api/push/key", { cache: "no-store" });
    if (!r.ok) return;
    const { key } = await r.json();
    const raw = atob(key.replace(/-/g, "+").replace(/_/g, "/"));
    const sub = await self.registration.pushManager.subscribe({
      userVisibleOnly: true, applicationServerKey: Uint8Array.from(raw, (c) => c.charCodeAt(0)) });
    await fetch("/api/push/subscribe", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ subscription: sub.toJSON(), device: "", prefs: {} }),
    });
  })());
});
