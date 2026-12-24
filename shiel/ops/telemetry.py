"""Telemetry for the admin dashboard: sign-in sessions, activity, model token usage and request timing.

Everything lives in data/telemetry.db (sqlite, WAL), apart from the chats in app.db, so the busy
writes never wait on chat saves. Two processes write to it: server.py (the web UI) and api_proxy.py
(coding agents and the public model API). Writes go through a queue and one writer thread per
process, so recording never slows a request down.

Tables
  sessions  one row per sign-in session: an Access login (or, without Access, a browser at an
            address), with its device, address, country, first/last seen and request count
  requests  every /api/ request: route (ids replaced by :id), status, time taken.  Kept 30 days.
  activity  what people did: replies, uploads, images, Code prompts, deletions ...  Kept 1 year.
  usage     tokens per model call: prompt (of which cached) and completion, by account and source
            (chat, title, helper, code, api).  Kept 1 year.

Admin access: the emails in `admins` (webui.json), or the local account when Access is off.
"""
import hashlib
import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time

from shiel import ROOT

DEFAULT_PATH = os.path.join(ROOT, "data", "telemetry.db")
ONLINE_S = 150            # a session seen this recently counts as connected (the app checks in every 60 s)
KEEP_REQUESTS_S = 30 * 86400
KEEP_HISTORY_S = 365 * 86400
SESSION_GAP_S = 12 * 3600  # without Access, a browser quiet this long starts a new session

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    ip TEXT, country TEXT, ua TEXT, device TEXT, area TEXT, requests INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS sessions_seen ON sessions(last_seen);
CREATE INDEX IF NOT EXISTS sessions_owner ON sessions(owner, last_seen);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, owner TEXT, session TEXT,
    method TEXT, route TEXT, status INTEGER, ms REAL);
CREATE INDEX IF NOT EXISTS requests_at ON requests(at);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, owner TEXT, session TEXT,
    kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS activity_at ON activity(at);
CREATE INDEX IF NOT EXISTS activity_owner ON activity(owner, at);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, owner TEXT, source TEXT NOT NULL,
    model TEXT, prompt INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0,
    completion INTEGER NOT NULL DEFAULT 0, ms REAL, ref TEXT);
CREATE INDEX IF NOT EXISTS usage_at ON usage(at);
CREATE INDEX IF NOT EXISTS usage_owner ON usage(owner, at);
"""

ID_SEGMENT = re.compile(r"/(?=[\w.@%-]*\d)[\w.@%-]{6,}(?=/|$)")


def route_of(path):
    """/api/chats/AbC123xyz -> /api/chats/:id, so the request log groups by route, not by chat."""
    path = path.split("?", 1)[0][:200]
    path = re.sub(r"^(/api/image/loras)/.+?(/preview)?$", r"\1/:name\2", path)
    path = re.sub(r"^(/api/code/plugins)/.+$", r"\1/:name", path)
    path = re.sub(r"^(/api/profiles)/[\w-]+", r"\1/:id", path)
    path = re.sub(r"^(/api/profiles/:id/memories)/[\w-]+$", r"\1/:id", path)
    path = re.sub(r"^(/api/(?:chats|jobs|files|code/sessions|image/jobs|image/gallery|image/downloads))/[\w-]+",
                  r"\1/:id", path)
    path = re.sub(r"^(/api/image/files)/[\w-]+(\.\w+)$", r"\1/:id\2", path)
    return ID_SEGMENT.sub("/:id", path)


def device_of(ua):
    """A short, human name for a browser: "Safari on iPhone", "Chrome on Mac", "curl"."""
    ua = ua or ""
    if not ua:
        return "Unknown"
    for name, pat in (("curl", r"^curl/"), ("Python", r"python-|urllib"), ("Qwen Code", r"qwen-?code"),
                      ("Node", r"^node|undici")):
        if re.search(pat, ua, re.I):
            return name
    os_name = next((n for n, p in (("iPhone", r"iPhone"), ("iPad", r"iPad"), ("Android", r"Android"),
                                   ("Mac", r"Macintosh|Mac OS X"), ("Windows", r"Windows"), ("Linux", r"Linux"))
                    if re.search(p, ua)), "")
    browser = next((n for n, p in (("Edge", r"Edg/"), ("Firefox", r"Firefox/|FxiOS"), ("Chrome", r"Chrome/|CriOS"),
                                   ("Safari", r"Safari/")) if re.search(p, ua)), "Browser")
    return f"{browser} on {os_name}" if os_name else browser


def _num(v):
    """A positive float, or None for anything missing, zero, negative, non-finite or non-numeric."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 and f == f and f != float("inf") else None


def speed_from(obj):
    """Speed figures from a model reply or stream chunk: {} when it carries none, else any of
    "gen_tps" (tokens/s generated), "prompt_tps" (tokens/s of the prompt that was computed),
    "ttft_s" (seconds to the first token), "cached" (prompt tokens read from the cache) and
    "prompt_n" (prompt tokens computed, cache excluded). Keys are absent when unknown.
    llama-server reports them in "timings" (prompt_per_second, predicted_per_second, prompt_ms,
    cache_n, prompt_n); the oMLX engine in "usage" (generation_tokens_per_second,
    prompt_tokens_per_second, time_to_first_token or prompt_eval_duration,
    prompt_tokens_details.cached_tokens), in the final stream chunk (empty "choices", sent when
    stream_options.include_usage is set) and in a non-streaming reply. "timings" wins when both
    are present; an all-zero usage block yields {}."""
    out = {}
    if not isinstance(obj, dict):
        return out
    t = obj.get("timings")
    if isinstance(t, dict):
        for key, v in (("gen_tps", _num(t.get("predicted_per_second"))),
                       ("prompt_tps", _num(t.get("prompt_per_second"))),
                       ("ttft_s", (_num(t.get("prompt_ms")) or 0) / 1000 or None),
                       ("cached", int(_num(t.get("cache_n")) or 0) or None),
                       ("prompt_n", int(_num(t.get("prompt_n")) or 0) or None)):
            if v:
                out[key] = v
    u = obj.get("usage")
    if isinstance(u, dict):
        cached = int(_num((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0) \
            if isinstance(u.get("prompt_tokens_details"), dict) else 0
        total = int(_num(u.get("prompt_tokens")) or 0)
        for key, v in (("gen_tps", _num(u.get("generation_tokens_per_second"))),
                       ("prompt_tps", _num(u.get("prompt_tokens_per_second"))),
                       ("ttft_s", _num(u.get("time_to_first_token")) or _num(u.get("prompt_eval_duration"))),
                       ("cached", cached or None),
                       ("prompt_n", max(total - cached, 0) or None)):
            if v and key not in out:
                out[key] = v
    return out


def tokens_from(obj):
    """(prompt, cached, completion) from a model reply or stream chunk, or None.
    llama-server's "timings" are preferred (prompt_n excludes the cached part); else OpenAI or
    Anthropic "usage"."""
    if not isinstance(obj, dict):
        return None
    t = obj.get("timings")
    if isinstance(t, dict) and ("predicted_n" in t or "prompt_n" in t):
        cached = int(t.get("cache_n") or 0)
        return int(t.get("prompt_n") or 0) + cached, cached, int(t.get("predicted_n") or 0)
    u = obj.get("usage")
    if not isinstance(u, dict) and isinstance(obj.get("message"), dict):
        u = obj["message"].get("usage")   # Anthropic message_start
    if isinstance(u, dict):
        if "prompt_tokens" in u or "completion_tokens" in u:
            cached = int(((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
            return int(u.get("prompt_tokens") or 0), cached, int(u.get("completion_tokens") or 0)
        if "input_tokens" in u or "output_tokens" in u:
            cached = int(u.get("cache_read_input_tokens") or 0)
            return int(u.get("input_tokens") or 0) + cached, cached, int(u.get("output_tokens") or 0)
    return None


class Telemetry:
    def __init__(self, path=DEFAULT_PATH):
        self.path = path
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()          # reads and the writer share one connection
        self.q = queue.Queue(maxsize=20000)
        self.seen = {}                        # session id -> last time its row was touched (cuts writes)
        threading.Thread(target=self._writer, daemon=True, name="telemetry").start()

    # ------------------------------------------------------------ writing
    def _put(self, sql, args):
        try:
            self.q.put_nowait((sql, args))
        except queue.Full:
            pass   # never block a request for telemetry

    def _writer(self):
        while True:
            batch = [self.q.get()]
            try:
                while len(batch) < 500:
                    batch.append(self.q.get_nowait())
            except queue.Empty:
                pass
            try:
                with self.lock:
                    self.db.execute("BEGIN")
                    for sql, args in batch:
                        self.db.execute(sql, args)
                    self.db.execute("COMMIT")
            except sqlite3.Error as e:
                sys.stderr.write(f"telemetry: {e}\n")
                try:
                    with self.lock:
                        self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass

    def flush(self, timeout=5):
        """Waits until queued writes are stored (tests and the admin page's own reads)."""
        end = time.time() + timeout
        while not self.q.empty() and time.time() < end:
            time.sleep(0.01)
        with self.lock:
            pass

    def reassign(self, old, new):
        """Everything recorded for account old now counts as new's."""
        self.flush()
        with self.lock:
            for table in ("sessions", "requests", "activity", "usage"):
                self.db.execute(f"UPDATE {table} SET owner=? WHERE owner=?", (new, old))

    def forget(self, owner):
        """Deletes everything recorded for an account. An admin's own record of removing it is the admin's."""
        self.flush()
        with self.lock:
            for table in ("sessions", "requests", "activity", "usage"):
                self.db.execute(f"DELETE FROM {table} WHERE owner=?", (owner,))

    def session_id(self, owner, claims=None, ip="", ua="", explicit_id=None):
        """Built-in auth: the session row's own id. Access: one session per login (the token's
        subject and issue time) and browser. Without auth: per address and browser."""
        if explicit_id:
            return str(explicit_id)
        if claims and claims.get("iat"):
            raw = f"{claims.get('sub') or owner}|{claims.get('iat')}|{ua}"
        else:
            raw = f"{owner}|{ip}|{ua}|{int(time.time() // SESSION_GAP_S)}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def touch(self, sid, owner, ip="", country="", ua="", area=None):
        """Marks a session as active now (a new one is recorded, with a session.start activity)."""
        now = time.time()
        if sid not in self.seen:
            self.seen[sid] = now   # first, so a burst of requests from a new session logs one start
            with self.lock:
                known = self.db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
            if not known:
                self._put("INSERT OR IGNORE INTO sessions(id, owner, first_seen, last_seen, ip, country, ua, device, area, "
                          "requests) VALUES(?,?,?,?,?,?,?,?,?,0)",
                          (sid, owner, now, now, ip, country, ua[:400], device_of(ua), area))
                self.activity(owner, "session.start", {"device": device_of(ua), "ip": ip, "country": country}, sid)
        self.seen[sid] = now
        if len(self.seen) > 5000:
            self.seen.clear()
        self._put("UPDATE sessions SET last_seen=?, requests=requests+1, ip=COALESCE(NULLIF(?, ''), ip), "
                  "country=COALESCE(NULLIF(?, ''), country), area=COALESCE(?, area) WHERE id=?",
                  (now, ip, country, area, sid))

    def request(self, owner, sid, method, path, status, ms):
        self._put("INSERT INTO requests(at, owner, session, method, route, status, ms) VALUES(?,?,?,?,?,?,?)",
                  (time.time(), owner, sid, method, route_of(path), int(status or 0), round(ms, 1)))

    def activity(self, owner, kind, detail=None, sid=None):
        self._put("INSERT INTO activity(at, owner, session, kind, detail) VALUES(?,?,?,?,?)",
                  (time.time(), owner, sid, kind, json.dumps(detail, ensure_ascii=False, default=str)[:4000]
                   if detail else None))

    def usage(self, owner, source, model, prompt, cached, completion, ms=None, ref=None):
        if not (prompt or completion):
            return
        self._put("INSERT INTO usage(at, owner, source, model, prompt, cached, completion, ms, ref) "
                  "VALUES(?,?,?,?,?,?,?,?,?)",
                  (time.time(), owner, source, model, int(prompt), int(cached), int(completion),
                   round(ms, 1) if ms else None, ref))

    def usage_by_refs(self, owner, refs):
        """Chat rounds recorded under these job ids: {"calls", "prompt", "cached", "completion", "last_prompt"}
        (last_prompt: prompt tokens of the most recent round, about how full the context was)."""
        refs = list(dict.fromkeys(r for r in refs if isinstance(r, str)))[-500:]
        out = {"calls": 0, "prompt": 0, "cached": 0, "completion": 0, "last_prompt": 0}
        if not refs:
            return out
        marks = ",".join("?" * len(refs))
        where = f"owner=? AND source='chat' AND ref IN ({marks})"
        r = self._rows("SELECT COUNT(*) AS calls, COALESCE(SUM(prompt),0) AS prompt, COALESCE(SUM(cached),0) AS cached, "
                       f"COALESCE(SUM(completion),0) AS completion FROM usage WHERE {where}", (owner, *refs))[0]
        last = self._rows(f"SELECT prompt FROM usage WHERE {where} ORDER BY at DESC, id DESC LIMIT 1", (owner, *refs))
        return {**r, "last_prompt": last[0]["prompt"] if last else 0}

    def prune(self, now=None):
        now = now or time.time()
        self._put("DELETE FROM requests WHERE at < ?", (now - KEEP_REQUESTS_S,))
        for table, col in (("activity", "at"), ("usage", "at"), ("sessions", "last_seen")):
            self._put(f"DELETE FROM {table} WHERE {col} < ?", (now - KEEP_HISTORY_S,))

    # ------------------------------------------------------------ reading (admin dashboard)
    def _rows(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def online(self, now=None):
        now = now or time.time()
        return self._rows("SELECT * FROM sessions WHERE last_seen >= ? ORDER BY last_seen DESC", (now - ONLINE_S,))

    def sessions(self, owner=None, active_only=False, limit=200, now=None):
        now = now or time.time()
        where, args = ["1=1"], []
        if owner:
            where.append("owner=?")
            args.append(owner)
        if active_only:
            where.append("last_seen >= ?")
            args.append(now - ONLINE_S)
        rows = self._rows(f"SELECT * FROM sessions WHERE {' AND '.join(where)} ORDER BY last_seen DESC LIMIT ?",
                          (*args, int(limit)))
        for r in rows:
            r["online"] = r["last_seen"] >= now - ONLINE_S
        return rows

    def activity_list(self, owner=None, kind=None, before=None, limit=100):
        where, args = ["1=1"], []
        if owner:
            where.append("owner=?")
            args.append(owner)
        if kind:
            where.append("(kind=? OR kind LIKE ?)")
            args += [kind, kind + ".%"]
        if before:
            where.append("id < ?")
            args.append(int(before))
        rows = self._rows(f"SELECT id, at, owner, session, kind, detail FROM activity WHERE {' AND '.join(where)} "
                          "ORDER BY id DESC LIMIT ?", (*args, int(limit)))
        for r in rows:
            try:
                r["detail"] = json.loads(r["detail"]) if r["detail"] else None
            except ValueError:
                pass
        return rows

    def activity_kinds(self, since):
        return self._rows("SELECT kind, COUNT(*) AS n FROM activity WHERE at >= ? GROUP BY kind ORDER BY n DESC",
                          (since,))

    def usage_totals(self, since, until=None, owner=None):
        where, args = ["at >= ?"], [since]
        if until:
            where.append("at < ?")
            args.append(until)
        if owner:
            where.append("owner=?")
            args.append(owner)
        r = self._rows(f"SELECT COUNT(*) AS calls, COALESCE(SUM(prompt),0) AS prompt, COALESCE(SUM(cached),0) AS cached, "
                       f"COALESCE(SUM(completion),0) AS completion FROM usage WHERE {' AND '.join(where)}", args)[0]
        r["total"] = r["prompt"] + r["completion"]
        return r

    def usage_series(self, since, bucket_s, tz_offset_s=0, owner=None):
        """Tokens per time bucket and source: [{"t": bucket start, "source", "prompt", "cached", "completion", "calls"}]."""
        where, args = ["at >= ?"], [since]
        if owner:
            where.append("owner=?")
            args.append(owner)
        return self._rows(
            f"SELECT CAST((at + ?) / ? AS INTEGER) * ? - ? AS t, source, SUM(prompt) AS prompt, SUM(cached) AS cached, "
            f"SUM(completion) AS completion, COUNT(*) AS calls FROM usage WHERE {' AND '.join(where)} "
            "GROUP BY t, source ORDER BY t", (tz_offset_s, bucket_s, bucket_s, tz_offset_s, *args))

    def usage_by(self, field, since, owner=None):
        assert field in ("owner", "source", "model")
        where, args = ["at >= ?"], [since]
        if owner:
            where.append("owner=?")
            args.append(owner)
        return self._rows(
            f"SELECT COALESCE({field}, '') AS key, COUNT(*) AS calls, SUM(prompt) AS prompt, SUM(cached) AS cached, "
            f"SUM(completion) AS completion, MAX(at) AS last FROM usage WHERE {' AND '.join(where)} "
            f"GROUP BY {field} ORDER BY SUM(prompt) + SUM(completion) DESC", args)

    def request_series(self, since, bucket_s, tz_offset_s=0):
        return self._rows(
            "SELECT CAST((at + ?) / ? AS INTEGER) * ? - ? AS t, COUNT(*) AS n, "
            "SUM(status >= 500) AS errors, SUM(status >= 400 AND status < 500) AS refused "
            "FROM requests WHERE at >= ? GROUP BY t ORDER BY t",
            (tz_offset_s, bucket_s, bucket_s, tz_offset_s, since))

    def routes(self, since, limit=30):
        rows = self._rows("SELECT method, route, COUNT(*) AS n, SUM(status >= 500) AS errors, "
                          "SUM(status >= 400 AND status < 500) AS refused, AVG(ms) AS avg_ms, MAX(ms) AS max_ms "
                          "FROM requests WHERE at >= ? GROUP BY method, route ORDER BY n DESC LIMIT ?",
                          (since, int(limit)))
        for r in rows:   # p95 per route (sqlite has no percentile function)
            with self.lock:
                ms = [x[0] for x in self.db.execute(
                    "SELECT ms FROM requests WHERE at >= ? AND method=? AND route=? ORDER BY ms",
                    (since, r["method"], r["route"])).fetchall()]
            r["p95_ms"] = ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else None
        return rows

    def users(self, since, now=None):
        """Every account seen, with its sessions, requests, activity and tokens."""
        now = now or time.time()
        people = {}
        for r in self._rows("SELECT owner, MIN(first_seen) AS first_seen, MAX(last_seen) AS last_seen, "
                            "COUNT(*) AS sessions, SUM(last_seen >= ?) AS online FROM sessions GROUP BY owner",
                            (now - ONLINE_S,)):
            people[r["owner"]] = {**r, "online": bool(r["online"])}
        for r in self._rows("SELECT owner, COUNT(*) AS n FROM requests WHERE at >= ? GROUP BY owner", (since,)):
            people.setdefault(r["owner"], {"owner": r["owner"]})["requests"] = r["n"]
        for r in self._rows("SELECT owner, SUM(kind='chat.reply') AS replies, SUM(kind LIKE 'image.%') AS images, "
                            "SUM(kind LIKE 'code.%') AS code, COUNT(*) AS actions FROM activity WHERE at >= ? "
                            "GROUP BY owner", (since,)):
            people.setdefault(r["owner"], {"owner": r["owner"]}).update(
                {k: r[k] for k in ("replies", "images", "code", "actions")})
        for r in self.usage_by("owner", since):
            p = people.setdefault(r["key"], {"owner": r["key"]})
            p["tokens"] = (r["prompt"] or 0) + (r["completion"] or 0)
            p["completion"] = r["completion"] or 0
        people.pop(None, None)
        people.pop("", None)
        for p in people.values():
            for k in ("sessions", "requests", "replies", "images", "code", "actions", "tokens", "completion"):
                p[k] = p.get(k) or 0
            p.setdefault("online", False)
        return sorted(people.values(), key=lambda p: -(p.get("last_seen") or 0))

    def device_mix(self, since):
        return self._rows("SELECT device, COUNT(*) AS sessions, COUNT(DISTINCT owner) AS people FROM sessions "
                          "WHERE last_seen >= ? GROUP BY device ORDER BY sessions DESC", (since,))

    def daily_people(self, since, tz_offset_s=0):
        """Distinct accounts active per day (from the request log, so the last 30 days at most)."""
        return self._rows("SELECT CAST((at + ?) / 86400 AS INTEGER) * 86400 - ? AS t, COUNT(DISTINCT owner) AS people, "
                          "COUNT(DISTINCT session) AS sessions FROM requests WHERE at >= ? GROUP BY t ORDER BY t",
                          (tz_offset_s, tz_offset_s, since))

    def export(self, table, since):
        assert table in ("usage", "activity", "sessions", "requests")
        col = "last_seen" if table == "sessions" else "at"
        return self._rows(f"SELECT * FROM {table} WHERE {col} >= ? ORDER BY {col}", (since,))


_instance = None
_instance_lock = threading.Lock()


def get(path=None):
    """The process's telemetry store (created on first use)."""
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = Telemetry(path or (os.environ.get("SHIEL_TELEMETRY_DB") or os.environ.get("QWEN4_TELEMETRY_DB")) or DEFAULT_PATH)
        return _instance


_admin_check = None


def set_admin_check(fn):
    """Optional role resolver(email) -> bool used in built-in auth mode."""
    global _admin_check
    _admin_check = fn


def _restricted(cfg):
    mode = (cfg.get("auth_mode") or "").strip().lower()
    if mode:
        return mode != "local"
    return bool(cfg.get("require_access"))


def is_admin(email, cfg):
    if email is None:
        return not _restricted(cfg)
    if _admin_check is not None:
        return bool(_admin_check(email))
    return email.strip().lower() in {a.strip().lower() for a in cfg.get("admins") or [] if isinstance(a, str)}
