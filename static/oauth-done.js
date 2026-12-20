// The provider's sign-in lands here (via the server's callback). Everything happens in the one window:
// show how it went for a moment, then go straight back to the Connectors panel in the app.
(() => {
  "use strict";
  const q = new URLSearchParams(location.search);
  // The error text comes from the URL, so anyone can craft it. Show it only as a short, quoted detail under
  // fixed copy, and drop anything that looks like a link or an instruction to go elsewhere.
  const cleanDetail = (s) => {
    s = String(s || "").replace(/\s+/g, " ").trim();
    if (!s || s.length > 140 || /https?:|www\.|\w\.(com|net|org|io|dev|app|co|xyz|ru|cn)\b|[<>]/i.test(s)) return "";
    return s;
  };
  const ok = q.get("ok") === "1", error = cleanDetail(q.get("error")), id = (q.get("id") || "").slice(0, 64);
  try {
    const t = localStorage.getItem("shiel.cache.v2") && JSON.parse(localStorage.getItem("shiel.cache.v2"))?.settings?.display?.theme;
    if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  } catch {}
  document.getElementById("title").textContent = ok ? "Connected" : "Connection failed";
  document.getElementById("text").textContent = ok ? "Taking you back to Shiel…" : "The sign-in didn't finish." + (error ? ` The provider said: "${error}"` : "");
  const back = document.getElementById("back");
  const dest = "/?" + new URLSearchParams({ cx_auth: ok ? "ok" : "error", cx_id: id, ...(error ? { cx_error: error } : {}) }) + "#connectors";
  back.href = dest;
  setTimeout(() => location.replace(dest), ok ? 600 : 3500);
  setTimeout(() => { back.hidden = false; }, ok ? 1500 : 0);   // the way back, if the redirect is slow or blocked
})();
