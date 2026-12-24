#!/usr/bin/env python3
"""Built-in authentication and SSO (GitHub, Discord) for Shiel.

Supports three auth modes configured in ~/.config/shiel/webui.json:
  "local"      single unauthenticated "local" admin (127.0.0.1 only)
  "cloudflare" Cloudflare Access JWT verification (backup / existing deployments)
  "builtin"    first-party sessions with email+password (scrypt) and GitHub/Discord SSO

Data lives in data/auth.db (SQLite WAL, 0600), keeping lowercased email as the canonical
owner_key so existing chats, files, memories, galleries, connectors and API keys carry over
without migration.

CLI:
  venv/bin/python -m shiel.accounts.auth create-admin EMAIL [--name NAME] [--password PASS]
  venv/bin/python -m shiel.accounts.auth invite [--email EMAIL] [--admin] [--code] [--api] [--unfiltered] [--days 7]
  venv/bin/python -m shiel.accounts.auth reset-password EMAIL
  venv/bin/python -m shiel.accounts.auth reset-2fa EMAIL      remove an account's two-step sign-in (it can enroll again)
  venv/bin/python -m shiel.accounts.auth list-users

Two-step sign-in (TOTP, shiel/accounts/totp.py) and the remote Code gate (shiel/accounts/access.py):
  Sign-in from outside this computer by an account with two-step sign-in on answers
  {"needs_2fa": true, "pending": TOKEN, "next": PATH} and sets no session; SSO instead redirects to
  /login?2fa=1 with the token in the shiel_pending cookie (HttpOnly, 5 min).
  POST /api/auth/2fa/verify   {pending?, code | recovery}  -> {"ok", "user", "next"} + session cookie
                              (400 missing/bad input, 401 wrong code, 410 pending expired, 429 too many)
  POST /api/auth/2fa/begin    {password?}  -> {"secret", "otpauth_uri"}   (409 already on; a recent step-up or password)
  POST /api/auth/2fa/confirm  {code}       -> {"ok", "recovery_codes": [10]}   (shown once)
  POST /api/auth/2fa/disable  {code | recovery} -> {"ok"}   (400 wrong code; 409 while policy requires it for this account)
  POST /api/auth/2fa/recovery/regenerate {code} -> {"recovery_codes": [10]}   (400 wrong code)
  GET  /api/auth/stepup       -> {"required", "fresh", "idle_left_s", "max_left_s", "methods", "enroll_required"}
  POST /api/auth/stepup       {code | recovery | password} -> {"ok", "expires_in"}   (400 wrong, 429 too many)
  GET  /api/auth/me           also {"two_factor": {"enabled", "recovery_left", "required"}}, and
                              "password_reset_at": when the password was last reset with a link, at a
                              sign-in after that one, until POST /api/auth/password-reset-seen
  Gated routes answer 403 {"error": "reauth_required" | "enroll_required", "message", "methods", "enroll"}.
"""
import argparse
import base64
import collections
import getpass
import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import hostos
from shiel import ROOT
from shiel.accounts import access, totp
from shiel.chat import tools

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 256
SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
SESSION_COOKIE_HTTPS = "__Host-shiel_session"
SESSION_COOKIE_HTTP = "shiel_session"
OAUTH_STATE_COOKIE = "shiel_oauth_state"
OAUTH_TTL_S = 600
TOUCH_INTERVAL_S = 60
SLIDE_INTERVAL_S = 86400
DEFAULT_SESSION_DAYS = 30
UA = "Shiel-Auth/1.0 (https://github.com/shiel-app/shiel-app)"

_SCRYPT_SEM = threading.BoundedSemaphore(4)

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    password_hash TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    can_code INTEGER NOT NULL DEFAULT 0,
    can_api INTEGER NOT NULL DEFAULT 0,
    can_unfiltered INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS identities (
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider_email TEXT,
    provider_username TEXT,
    linked_at REAL NOT NULL,
    PRIMARY KEY (provider, subject)
);
CREATE INDEX IF NOT EXISTS identities_user ON identities(user_id);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    method TEXT NOT NULL,
    created REAL NOT NULL,
    last_seen REAL NOT NULL,
    expires_at REAL NOT NULL,
    ip TEXT,
    country TEXT,
    ua TEXT,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id, revoked, expires_at);
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    purpose TEXT NOT NULL,
    email TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    can_code INTEGER NOT NULL DEFAULT 0,
    can_api INTEGER NOT NULL DEFAULT 0,
    can_unfiltered INTEGER NOT NULL DEFAULT 0,
    created_by TEXT,
    created REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    used_by TEXT
);
CREATE TABLE IF NOT EXISTS whitelist (
    email TEXT PRIMARY KEY,
    is_admin INTEGER NOT NULL DEFAULT 0,
    can_code INTEGER NOT NULL DEFAULT 0,
    can_api INTEGER NOT NULL DEFAULT 0,
    can_unfiltered INTEGER NOT NULL DEFAULT 0,
    added_by TEXT,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS totp (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    secret TEXT NOT NULL,
    confirmed_at REAL,
    last_step INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recovery_codes (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    used_at REAL,
    PRIMARY KEY (user_id, code_hash)
);
CREATE TABLE IF NOT EXISTS pending_2fa (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    method TEXT NOT NULL,
    next TEXT,
    created REAL NOT NULL,
    expires_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    ip TEXT
);
"""
# Columns added after the first release: (table, column, definition). Applied once, if missing.
MIGRATIONS = (
    ("sessions", "stepup_at", "REAL"),
    ("sessions", "stepup_seen", "REAL"),
    # "Unfiltered content": off for every account that already exists; admins have it through is_admin
    ("users", "can_unfiltered", "INTEGER NOT NULL DEFAULT 0"),
    ("invites", "can_unfiltered", "INTEGER NOT NULL DEFAULT 0"),
    ("whitelist", "can_unfiltered", "INTEGER NOT NULL DEFAULT 0"),
    # a password reset by link the member hasn't been told about: when (the first such), and the time
    # of the latest one, so that only a sign-in after it is told
    ("users", "reset_notice_at", "REAL"),
    ("users", "reset_notice_after", "REAL"),
)
PENDING_TTL_S = 300
PENDING_COOKIE = "shiel_pending"
PENDING_MAX_ATTEMPTS = 5


# ---------------------------------------------------------------- helpers
def auth_mode(cfg):
    """Effective authentication mode: 'local', 'cloudflare', or 'builtin'."""
    explicit = (cfg.get("auth_mode") or "").strip().lower()
    if explicit:
        if explicit not in ("local", "cloudflare", "builtin"):
            raise ValueError(f"Unknown auth_mode {explicit!r}; expected 'local', 'cloudflare', or 'builtin'.")
        return explicit
    if cfg.get("require_access") or (cfg.get("cf_team_domain") and cfg.get("cf_aud")):
        return "cloudflare"
    return "local"


def is_restricted(cfg):
    """True when requests require authentication (builtin or cloudflare)."""
    return auth_mode(cfg) != "local"


def normalize_email(raw):
    email = str(raw or "").strip().lower()
    if not email or len(email) > 254 or not EMAIL_RE.match(email):
        return None
    return email


def _token_hash(raw):
    return hashlib.sha256(str(raw).encode()).hexdigest()


def _b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password, *, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_LEN} characters.")
    salt = secrets.token_bytes(16)
    with _SCRYPT_SEM:
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)
    return f"scrypt${n}${r}${p}${_b64e(salt)}${_b64e(dk)}"


# Precomputed once so failed logins for unknown emails still pay scrypt cost.
_DUMMY_HASH = hash_password("dummy-password-for-timing-equalization")


def verify_password(password, encoded):
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_LEN:
        return False
    target = encoded if isinstance(encoded, str) and encoded.startswith("scrypt$") else _DUMMY_HASH
    try:
        scheme, ns, rs, ps, salt_s, dk_s = target.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(ns), int(rs), int(ps)
        salt, expected = _b64d(salt_s), _b64d(dk_s)
    except (ValueError, TypeError):
        return False
    with _SCRYPT_SEM:
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                                maxmem=max(SCRYPT_MAXMEM, 128 * n * r * 2), dklen=len(expected))
    ok = hmac.compare_digest(actual, expected)
    return ok and (target is encoded)


def safe_next(raw, fallback="/"):
    """Only accept local relative paths (never //evil.com or external URLs)."""
    s = str(raw or "").strip()
    if not s or not s.startswith("/") or s.startswith("//") or s.startswith("/\\"):
        return fallback
    if any(ord(c) < 32 for c in s):
        return fallback
    return s


def parse_cookies(header):
    """Parse a Cookie header tolerantly (a single odd cookie shouldn't break all others)."""
    out = {}
    if not header:
        return out
    try:
        jar = http.cookies.SimpleCookie()
        jar.load(header)
        for k, m in jar.items():
            out[k] = m.value
        return out
    except http.cookies.CookieError:
        for part in header.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out


def is_https(h, cfg):
    """True when this request arrived over https: a proxy/tunnel header says so, or webui.json
    "public_url" is https and the request is not a direct visit from this computer (a plain-http
    visit to 127.0.0.1 must get a cookie without Secure/__Host-, or WebKit drops it)."""
    pub = str(cfg.get("public_url") or "").strip().lower()
    if pub.startswith("https://") and not access.request_is_local(h, cfg):
        return True
    proto = (h.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    visitor = h.headers.get("Cf-Visitor") or ""
    if '"https"' in visitor.lower():
        return True
    return False


def origin_of(h, cfg):
    if cfg.get("public_url"):
        return str(cfg["public_url"]).rstrip("/")
    host = (h.headers.get("X-Forwarded-Host") or h.headers.get("Host") or "").split(",")[0].strip()
    if not host:
        host = f"{cfg.get('listen', '127.0.0.1')}:{cfg.get('port', 8090)}"
    scheme = "https" if is_https(h, cfg) else "http"
    return f"{scheme}://{host}"


def _is_loopback_url(url):
    name = urllib.parse.urlsplit(url).netloc
    return not name or access.host_is_loopback(name) or name.startswith(("0.0.0.0", "[::]"))


def _lan_ip():
    """This computer's address on its network, or "" (a UDP connect picks a route; nothing is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()
    return "" if ip.startswith(("127.", "0.")) else ip


def share_origin(h, cfg):
    """(origin, local_only) for a link someone else will open: an invite or password reset.
    In order: webui.json "public_url"; the address the signed-in admin's browser is on (its Origin
    header, never Host); the network address Shiel listens on. local_only: none of those, so the
    link only works on this computer. h may be None (the command line)."""
    pub = str(cfg.get("public_url") or "").strip().rstrip("/")
    if pub and not _is_loopback_url(pub):
        return pub, False
    if h is not None:
        origin = (h.headers.get("Origin") or "").strip()
        parts = urllib.parse.urlsplit(origin)
        same = h.headers.get("Sec-Fetch-Site") == "same-origin" or parts.netloc == (h.headers.get("Host") or "").strip()
        if (same and parts.scheme in ("http", "https") and not _is_loopback_url(origin)
                and re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", parts.netloc)):
            return f"{parts.scheme}://{parts.netloc}", False
    port = cfg.get("port", 8090)
    listen = str(cfg.get("listen") or "127.0.0.1").strip()
    host = _lan_ip() if listen in ("0.0.0.0", "::") else listen
    if host and not access.host_is_loopback(f"[{host}]" if ":" in host else host):
        return f"http://{f'[{host}]' if ':' in host else host}:{port}", False
    return f"http://127.0.0.1:{port}", True


def is_local_direct(h, cfg=None):
    """True only for a direct request from this computer: loopback peer, no proxy or tunnel header,
    loopback Host, and webui.json "behind_proxy" not set (shiel/accounts/access.py)."""
    return access.request_is_local(h, cfg)


def session_cookie_name(secure):
    return SESSION_COOKIE_HTTPS if secure else SESSION_COOKIE_HTTP


def make_cookie(name, value, *, max_age=None, secure=False, samesite="Lax", path="/"):
    parts = [f"{name}={value}", f"Path={path}", "HttpOnly", f"SameSite={samesite}"]
    if secure:
        parts.append("Secure")
    if max_age is not None:
        parts.append(f"Max-Age={int(max_age)}")
    return "; ".join(parts)


# ---------------------------------------------------------------- rate limiter
class RateLimiter:
    """In-memory sliding-window rate limiter keyed by IP / account."""

    def __init__(self):
        self._lock = threading.Lock()
        self._hits = collections.defaultdict(list)

    MAX_KEYS = 10000
    MAX_WINDOW_S = 900   # the longest window any caller uses; older hits can never count

    def check(self, key, limit, window_s, now=None):
        now = time.time() if now is None else now
        cutoff = now - window_s
        with self._lock:
            arr = [t for t in self._hits.get(key, []) if t > cutoff]
            if arr:
                self._hits[key] = arr
            else:
                self._hits.pop(key, None)
            if len(arr) >= limit:
                retry = max(1, int(arr[0] + window_s - now) + 1)
                return False, retry
            return True, 0

    def record(self, key, window_s, now=None):
        now = time.time() if now is None else now
        cutoff = now - window_s
        with self._lock:
            if len(self._hits) > self.MAX_KEYS:
                self._prune(now)
            arr = [t for t in self._hits.get(key, []) if t > cutoff]
            arr.append(now)
            self._hits[key] = arr

    def _prune(self, now):
        """Drops expired hits and empty keys; if still over the cap, evicts the keys whose newest hit
        is oldest. Never clears everything, so a flood of junk keys can't reset a live lockout."""
        cutoff = now - self.MAX_WINDOW_S
        for k in list(self._hits):
            arr = [t for t in self._hits[k] if t > cutoff]
            if arr:
                self._hits[k] = arr
            else:
                del self._hits[k]
        excess = len(self._hits) - self.MAX_KEYS
        if excess > 0:
            for k in sorted(self._hits, key=lambda k: self._hits[k][-1])[:excess]:
                del self._hits[k]

    def reset(self, key):
        with self._lock:
            self._hits.pop(key, None)


# ---------------------------------------------------------------- SSO providers
class SSOError(Exception):
    pass


class SSOProvider:
    id = ""
    name = ""

    def authorize_url(self, client_id, redirect_uri, state, code_challenge):
        raise NotImplementedError

    def exchange_and_profile(self, client_id, client_secret, code, redirect_uri, code_verifier, opener=None):
        raise NotImplementedError


def _http_json(url, *, data=None, headers=None, opener=None, timeout=15):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Accept": "application/json",
                                                          **(headers or {})},
                                 method="POST" if data is not None else "GET")
    op = opener or tools._OPENER
    try:
        with op.open(req, timeout=timeout) as r:
            return json.loads(r.read(1024 * 1024) or b"null")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read(4000) or b"null") or {}
        except ValueError:
            body = {}
        msg = body.get("error_description") or body.get("message") or body.get("error") or f"HTTP {e.code}"
        raise SSOError(f"Sign-in provider returned an error: {msg}")
    except (urllib.error.URLError, tools.ToolError, ValueError, OSError) as e:
        raise SSOError(f"Couldn't reach the sign-in provider ({type(e).__name__}).")


class GitHubProvider(SSOProvider):
    id = "github"
    name = "GitHub"

    def authorize_url(self, client_id, redirect_uri, state, code_challenge):
        q = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "read:user user:email",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return "https://github.com/login/oauth/authorize?" + urllib.parse.urlencode(q)

    def exchange_and_profile(self, client_id, client_secret, code, redirect_uri, code_verifier, opener=None):
        form = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }).encode("utf-8")
        tok = _http_json("https://github.com/login/oauth/access_token", data=form,
                         headers={"Content-Type": "application/x-www-form-urlencoded"}, opener=opener)
        if not isinstance(tok, dict) or not tok.get("access_token"):
            raise SSOError(str((tok or {}).get("error_description") or (tok or {}).get("error")
                               or "GitHub didn't return an access token."))
        hdr = {"Authorization": f"Bearer {tok['access_token']}", "X-GitHub-Api-Version": "2022-11-28"}
        user = _http_json("https://api.github.com/user", headers=hdr, opener=opener)
        if not isinstance(user, dict) or user.get("id") is None:
            raise SSOError("GitHub didn't return a user profile.")
        emails = _http_json("https://api.github.com/user/emails", headers=hdr, opener=opener)
        email, verified = None, False
        if isinstance(emails, list):
            primary = next((e for e in emails if isinstance(e, dict) and e.get("primary") and e.get("verified")), None)
            any_v = next((e for e in emails if isinstance(e, dict) and e.get("verified") and e.get("email")), None)
            chosen = primary or any_v
            if chosen and chosen.get("email"):
                email = normalize_email(chosen["email"])
                verified = True
        return {
            "subject": str(user["id"]),
            "email": email,
            "email_verified": verified,
            "name": str(user.get("name") or user.get("login") or "").strip()[:80],
            "username": str(user.get("login") or "").strip()[:80],
        }


class DiscordProvider(SSOProvider):
    id = "discord"
    name = "Discord"

    def authorize_url(self, client_id, redirect_uri, state, code_challenge):
        q = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "identify email",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode(q)

    def exchange_and_profile(self, client_id, client_secret, code, redirect_uri, code_verifier, opener=None):
        form = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }).encode("utf-8")
        tok = _http_json("https://discord.com/api/oauth2/token", data=form,
                         headers={"Content-Type": "application/x-www-form-urlencoded"}, opener=opener)
        if not isinstance(tok, dict) or not tok.get("access_token"):
            raise SSOError("Discord didn't return an access token.")
        user = _http_json("https://discord.com/api/v10/users/@me",
                          headers={"Authorization": f"Bearer {tok['access_token']}"}, opener=opener)
        if not isinstance(user, dict) or not user.get("id"):
            raise SSOError("Discord didn't return a user profile.")
        email = normalize_email(user.get("email"))
        return {
            "subject": str(user["id"]),
            "email": email,
            "email_verified": bool(user.get("verified")) and bool(email),
            "name": str(user.get("global_name") or user.get("username") or "").strip()[:80],
            "username": str(user.get("username") or "").strip()[:80],
        }


PROVIDERS = {
    "github": GitHubProvider(),
    "discord": DiscordProvider(),
}


# ---------------------------------------------------------------- store
class AuthStore:
    def __init__(self, data_dir, cfg=None):
        self.data_dir = data_dir
        self.cfg = cfg or {}
        os.makedirs(data_dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(data_dir, "auth.db")
        existed = os.path.exists(self.path)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()
        if not existed:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        for suffix in ("-wal", "-shm"):
            try:
                os.chmod(self.path + suffix, 0o600)
            except OSError:
                pass
        self._init_defaults()

    def _migrate(self):
        for table, col, ddl in MIGRATIONS:
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def _init_defaults(self):
        auth_cfg = self.cfg.get("auth") if isinstance(self.cfg.get("auth"), dict) else {}
        defaults = {
            "access_mode": auth_cfg.get("access_mode") if auth_cfg.get("access_mode") in ("whitelist", "open") else "whitelist",
            "password_enabled": "0" if auth_cfg.get("password_enabled") is False else "1",
            "session_days": str(max(1, min(365, int(auth_cfg.get("session_days") or DEFAULT_SESSION_DAYS)))),
        }
        with self.lock:
            for k, v in defaults.items():
                self.db.execute("INSERT OR IGNORE INTO auth_config(key, value) VALUES(?, ?)", (k, v))

    # -- config
    def get_config(self):
        with self.lock:
            rows = {r["key"]: r["value"] for r in self.db.execute("SELECT key, value FROM auth_config").fetchall()}
        cfg_sso = ((self.cfg.get("auth") or {}).get("sso") or {}) if isinstance(self.cfg.get("auth"), dict) else {}
        sso = {}
        for pid in PROVIDERS:
            raw = rows.get(f"sso_{pid}")
            db_doc = {}
            if raw:
                try:
                    db_doc = json.loads(raw)
                except ValueError:
                    db_doc = {}
            file_doc = cfg_sso.get(pid) if isinstance(cfg_sso.get(pid), dict) else {}
            client_id = str(db_doc.get("client_id") or file_doc.get("client_id") or "").strip()
            client_secret = str(db_doc.get("client_secret") or file_doc.get("client_secret") or "").strip()
            if "enabled" in db_doc:
                enabled = bool(db_doc["enabled"])
            elif "enabled" in file_doc:
                enabled = bool(file_doc["enabled"])
            else:
                enabled = bool(client_id and client_secret)
            sso[pid] = {
                "enabled": enabled and bool(client_id and client_secret),
                "configured_enabled": enabled,
                "client_id": client_id,
                "client_secret": client_secret,
            }
        try:
            days = max(1, min(365, int(rows.get("session_days") or DEFAULT_SESSION_DAYS)))
        except ValueError:
            days = DEFAULT_SESSION_DAYS
        return {
            "access_mode": rows.get("access_mode") if rows.get("access_mode") in ("whitelist", "open") else "whitelist",
            "password_enabled": rows.get("password_enabled", "1") != "0",
            "session_days": days,
            "sso": sso,
        }

    def update_config(self, patch):
        cur = self.get_config()
        with self.lock:
            self.db.execute("BEGIN")
            try:
                if "access_mode" in patch:
                    if patch["access_mode"] not in ("whitelist", "open"):
                        raise ValueError("Access mode must be 'whitelist' or 'open'.")
                    self.db.execute("INSERT OR REPLACE INTO auth_config(key, value) VALUES('access_mode', ?)",
                                    (patch["access_mode"],))
                if "password_enabled" in patch:
                    self.db.execute("INSERT OR REPLACE INTO auth_config(key, value) VALUES('password_enabled', ?)",
                                    ("1" if patch["password_enabled"] else "0",))
                if "session_days" in patch:
                    try:
                        days = max(1, min(365, int(patch["session_days"])))
                    except (TypeError, ValueError):
                        raise ValueError("Session duration must be between 1 and 365 days.")
                    self.db.execute("INSERT OR REPLACE INTO auth_config(key, value) VALUES('session_days', ?)", (str(days),))
                if isinstance(patch.get("sso"), dict):
                    for pid, pdoc in patch["sso"].items():
                        if pid not in PROVIDERS or not isinstance(pdoc, dict):
                            continue
                        prev = cur["sso"][pid]
                        cid = str(pdoc["client_id"]).strip() if "client_id" in pdoc else prev["client_id"]
                        if pdoc.get("clear_secret"):
                            csec = ""
                        elif isinstance(pdoc.get("client_secret"), str) and pdoc["client_secret"].strip():
                            csec = pdoc["client_secret"].strip()
                        else:
                            csec = prev["client_secret"]
                        enabled = bool(pdoc["enabled"]) if "enabled" in pdoc else prev["configured_enabled"]
                        val = json.dumps({"enabled": enabled, "client_id": cid, "client_secret": csec})
                        self.db.execute("INSERT OR REPLACE INTO auth_config(key, value) VALUES(?, ?)", (f"sso_{pid}", val))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        return self.get_config()

    def enabled_providers(self):
        cfg = self.get_config()["sso"]
        return [{"id": pid, "name": PROVIDERS[pid].name} for pid in PROVIDERS if cfg[pid]["enabled"]]

    # -- users
    def _user_dict(self, row):
        if not row:
            return None
        return {
            "id": row["id"],
            "email": row["email"],
            "name": row["name"] or "",
            "has_password": bool(row["password_hash"]),
            "is_admin": bool(row["is_admin"]),
            "can_code": bool(row["can_code"]),
            "can_api": bool(row["can_api"]),
            "can_unfiltered": bool(row["is_admin"] or row["can_unfiltered"]),
            "disabled": bool(row["disabled"]),
            "created": row["created"],
            "updated": row["updated"],
        }

    def user_count(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def active_admin_count(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM users WHERE is_admin=1 AND disabled=0").fetchone()[0]

    def get_user(self, uid):
        with self.lock:
            r = self.db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return self._user_dict(r)

    def get_user_by_email(self, email):
        e = normalize_email(email)
        if not e:
            return None
        with self.lock:
            r = self.db.execute("SELECT * FROM users WHERE email=?", (e,)).fetchone()
        return self._user_dict(r)

    def _raw_user_by_email(self, email):
        e = normalize_email(email)
        if not e:
            return None
        with self.lock:
            return self.db.execute("SELECT * FROM users WHERE email=?", (e,)).fetchone()

    def _raw_user_by_id(self, uid):
        with self.lock:
            return self.db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def _cfg_roles(self, email):
        e = normalize_email(email) or ""
        admins = {a.strip().lower() for a in self.cfg.get("admins") or [] if isinstance(a, str)}
        code = {a.strip().lower() for a in self.cfg.get("code_users") or [] if isinstance(a, str)}
        api_u = self.cfg.get("api_users")
        can_api = api_u == "*" or (isinstance(api_u, list) and e in {a.strip().lower() for a in api_u if isinstance(a, str)})
        return (e in admins, "*" in code or e in code, bool(can_api))

    def _cfg_unfiltered(self, email):
        """webui.json "unfiltered_users": "*" or a list of emails."""
        users = self.cfg.get("unfiltered_users")
        users = [users] if isinstance(users, str) else users or []
        return any(isinstance(u, str) and u.strip().lower() in ("*", email) for u in users)

    def create_user(self, email, *, name="", password=None, is_admin=False, can_code=False, can_api=False,
                    apply_cfg_roles=True, can_unfiltered=False):
        """Create an account. apply_cfg_roles=False skips the webui.json admins/code_users/api_users
        roles: used for password sign-up, which does not prove the email is the registrant's."""
        e = normalize_email(email)
        if not e:
            raise ValueError("Enter a valid email address.")
        pw_hash = hash_password(password) if password is not None else None
        ca, cc, ck = self._cfg_roles(e) if apply_cfg_roles else (False, False, False)
        uid = secrets.token_urlsafe(12)
        now = time.time()
        unfiltered = can_unfiltered or (apply_cfg_roles and self._cfg_unfiltered(e))
        clean_name = str(name or "").strip()[:80]
        with self.lock:
            try:
                self.db.execute(
                    "INSERT INTO users(id, email, name, password_hash, is_admin, can_code, can_api, can_unfiltered, "
                    "disabled, created, updated) VALUES(?,?,?,?,?,?,?,?,0,?,?)",
                    (uid, e, clean_name, pw_hash, int(bool(is_admin or ca)), int(bool(can_code or cc)),
                     int(bool(can_api or ck)), int(bool(unfiltered)), now, now))
            except sqlite3.IntegrityError:
                raise ValueError("An account with that email already exists.")
            self.db.execute("DELETE FROM whitelist WHERE email=?", (e,))
        return self.get_user(uid)

    def update_user(self, uid, patch, *, actor_id=None):
        with self.lock:
            cur = self.db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not cur:
                raise LookupError("Account not found.")
            is_admin = bool(patch["is_admin"]) if "is_admin" in patch else bool(cur["is_admin"])
            can_code = bool(patch["can_code"]) if "can_code" in patch else bool(cur["can_code"])
            can_api = bool(patch["can_api"]) if "can_api" in patch else bool(cur["can_api"])
            disabled = bool(patch["disabled"]) if "disabled" in patch else bool(cur["disabled"])
            unfiltered = bool(patch["can_unfiltered"]) if "can_unfiltered" in patch else bool(cur["can_unfiltered"])
            if cur["is_admin"]:   # an admin has it through the role; what was granted to them is left as it was
                unfiltered = bool(cur["can_unfiltered"])
            name = str(patch["name"]).strip()[:80] if "name" in patch else (cur["name"] or "")
            if actor_id and actor_id == uid:
                if disabled:
                    raise ValueError("You can't disable your own account.")
                if cur["is_admin"] and not is_admin:
                    raise ValueError("You can't remove your own admin access.")
            if cur["is_admin"] and not cur["disabled"] and (not is_admin or disabled):
                if self.active_admin_count() <= 1:
                    raise ValueError("Keep at least one active admin account.")
            now = time.time()
            self.db.execute(
                "UPDATE users SET name=?, is_admin=?, can_code=?, can_api=?, can_unfiltered=?, disabled=?, updated=? "
                "WHERE id=?",
                (name, int(is_admin), int(can_code), int(can_api), int(unfiltered), int(disabled), now, uid))
            if disabled:
                self.db.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (uid,))
        return self.get_user(uid)

    def delete_user(self, uid, *, actor_id=None):
        with self.lock:
            cur = self.db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not cur:
                raise LookupError("Account not found.")
            if actor_id and actor_id == uid:
                raise ValueError("You can't delete your own account.")
            if cur["is_admin"] and not cur["disabled"] and self.active_admin_count() <= 1:
                raise ValueError("Keep at least one active admin account.")
            email = cur["email"]
            self.db.execute("DELETE FROM users WHERE id=?", (uid,))
        return email

    def set_password(self, uid, new_password, *, revoke_other_session=None):
        pw_hash = hash_password(new_password)
        now = time.time()
        with self.lock:
            cur = self.db.execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone()
            if not cur:
                raise LookupError("Account not found.")
            self.db.execute("UPDATE users SET password_hash=?, updated=? WHERE id=?", (pw_hash, now, uid))
            if revoke_other_session is not None:
                self.db.execute("UPDATE sessions SET revoked=1 WHERE user_id=? AND id!=?", (uid, revoke_other_session))
            else:
                self.db.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (uid,))

    def mark_password_reset(self, uid):
        """Call after the reset link's own sign-in was made, so that session is never the one told."""
        now = time.time()
        with self.lock:
            self.db.execute("UPDATE users SET reset_notice_at=COALESCE(reset_notice_at, ?), reset_notice_after=? "
                            "WHERE id=?", (now, now, uid))

    def password_reset_notice(self, uid, session):
        """When this account's password was reset with a link, if this sign-in should be told; else None."""
        with self.lock:
            r = self.db.execute("SELECT reset_notice_at, reset_notice_after FROM users WHERE id=?", (uid,)).fetchone()
        if not r or not r["reset_notice_at"] or not session or (session.get("created") or 0) <= r["reset_notice_after"]:
            return None
        return r["reset_notice_at"]

    def clear_password_reset_notice(self, uid):
        with self.lock:
            self.db.execute("UPDATE users SET reset_notice_at=NULL, reset_notice_after=NULL WHERE id=?", (uid,))

    def check_password(self, email, password):
        row = self._raw_user_by_email(email)
        ok = verify_password(password, row["password_hash"] if row else None)
        if not ok or not row or row["disabled"]:
            return None
        return self._user_dict(row)

    def list_users(self):
        now = time.time()
        with self.lock:
            users = [self._user_dict(r) for r in self.db.execute("SELECT * FROM users ORDER BY created ASC").fetchall()]
            idents = collections.defaultdict(list)
            for r in self.db.execute("SELECT user_id, provider, provider_email, provider_username, linked_at FROM identities").fetchall():
                idents[r["user_id"]].append({
                    "provider": r["provider"], "name": PROVIDERS.get(r["provider"]).name if r["provider"] in PROVIDERS else r["provider"],
                    "email": r["provider_email"], "username": r["provider_username"], "linked_at": r["linked_at"],
                })
            sess = {}
            for r in self.db.execute(
                "SELECT user_id, COUNT(*) AS n, MAX(last_seen) AS last_seen FROM sessions "
                "WHERE revoked=0 AND expires_at>? GROUP BY user_id", (now,)).fetchall():
                sess[r["user_id"]] = (r["n"], r["last_seen"])
        for u in users:
            u["identities"] = idents.get(u["id"], [])
            u["active_sessions"], u["last_seen"] = sess.get(u["id"], (0, None))
        return users

    # -- roles
    def role_is_admin(self, email):
        e = normalize_email(email)
        if not e:
            return False
        u = self.get_user_by_email(e)
        if u is not None:
            return (not u["disabled"]) and bool(u["is_admin"])
        return e in {a.strip().lower() for a in self.cfg.get("admins") or [] if isinstance(a, str)}

    def role_can_code(self, email):
        e = normalize_email(email)
        if not e:
            return False
        users = {a.strip().lower() for a in self.cfg.get("code_users") or [] if isinstance(a, str)}
        u = self.get_user_by_email(e)
        if u is not None:
            return (not u["disabled"]) and (bool(u["can_code"]) or "*" in users)
        return "*" in users or e in users

    def role_can_api(self, email):
        e = normalize_email(email)
        if not e:
            return False
        api_u = self.cfg.get("api_users")
        u = self.get_user_by_email(e)
        if u is not None:
            return (not u["disabled"]) and (bool(u["can_api"]) or api_u == "*")
        if api_u == "*":
            return True
        return isinstance(api_u, list) and e in {a.strip().lower() for a in api_u if isinstance(a, str)}

    def role_can_unfiltered(self, email):
        """The "Unfiltered content" permission: admins, and accounts it was granted to."""
        e = normalize_email(email)
        if not e:
            return False
        u = self.get_user_by_email(e)
        if u is not None:
            return (not u["disabled"]) and (u["can_unfiltered"] or self._cfg_unfiltered("*"))
        return self.role_is_admin(e) or self._cfg_unfiltered(e)

    # -- identities (SSO)
    def user_identities(self, uid):
        with self.lock:
            rows = self.db.execute(
                "SELECT provider, subject, provider_email, provider_username, linked_at FROM identities WHERE user_id=? ORDER BY linked_at",
                (uid,)).fetchall()
        return [{"provider": r["provider"],
                 "name": PROVIDERS[r["provider"]].name if r["provider"] in PROVIDERS else r["provider"],
                 "email": r["provider_email"], "username": r["provider_username"], "linked_at": r["linked_at"]}
                for r in rows]

    def find_user_by_identity(self, provider, subject):
        with self.lock:
            r = self.db.execute(
                "SELECT u.* FROM identities i JOIN users u ON u.id=i.user_id WHERE i.provider=? AND i.subject=?",
                (provider, str(subject))).fetchone()
        return self._user_dict(r)

    def link_identity(self, uid, provider, subject, provider_email=None, provider_username=None):
        now = time.time()
        with self.lock:
            existing = self.db.execute(
                "SELECT user_id FROM identities WHERE provider=? AND subject=?", (provider, str(subject))).fetchone()
            if existing and existing["user_id"] != uid:
                raise ValueError(f"That {PROVIDERS.get(provider, SSOProvider).name} account is already linked to another user.")
            self.db.execute(
                "INSERT OR REPLACE INTO identities(provider, subject, user_id, provider_email, provider_username, linked_at) "
                "VALUES(?,?,?,?,?,?)", (provider, str(subject), uid, provider_email, provider_username, now))

    def unlink_identity(self, uid, provider):
        with self.lock:
            u = self.db.execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()
            if not u:
                raise LookupError("Account not found.")
            idents = self.db.execute("SELECT provider FROM identities WHERE user_id=?", (uid,)).fetchall()
            if not any(r["provider"] == provider for r in idents):
                raise LookupError("That sign-in method isn't linked.")
            if not u["password_hash"] and len(idents) <= 1:
                raise ValueError("Set a password or link another account before unlinking your only sign-in method.")
            self.db.execute("DELETE FROM identities WHERE user_id=? AND provider=?", (uid, provider))

    # -- sessions
    def create_session(self, uid, method, ip="", country="", ua="", strong=False):
        raw = secrets.token_urlsafe(32)
        sid = secrets.token_hex(8)
        now = time.time()
        ttl = self.get_config()["session_days"] * 86400
        with self.lock:
            self.db.execute(
                "INSERT INTO sessions(token_hash, id, user_id, method, created, last_seen, expires_at, ip, country, ua, revoked, "
                "stepup_at, stepup_seen) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
                (_token_hash(raw), sid, uid, method, now, now, now + ttl, ip, country, (ua or "")[:400],
                 now if strong else None, now if strong else None))
        return raw, {"id": sid, "user_id": uid, "method": method, "created": now, "last_seen": now,
                     "expires_at": now + ttl, "stepup_at": now if strong else None, "stepup_seen": now if strong else None}

    # -- two-step sign-in (TOTP), recovery codes, pending sign-ins, step-up
    def get_totp(self, uid):
        """{"secret", "confirmed", "last_step"} or None."""
        with self.lock:
            r = self.db.execute("SELECT * FROM totp WHERE user_id=?", (uid,)).fetchone()
        if not r:
            return None
        return {"secret": r["secret"], "confirmed": r["confirmed_at"] is not None, "last_step": r["last_step"]}

    def has_totp(self, uid):
        t = self.get_totp(uid)
        return bool(t and t["confirmed"])

    def begin_totp(self, uid):
        """A new unconfirmed secret (replaces an unconfirmed one). ValueError when already on."""
        with self.lock:
            if self.has_totp(uid):
                raise ValueError("Two-step sign-in is already on.")
            sec = totp.generate_secret()
            self.db.execute("INSERT OR REPLACE INTO totp(user_id, secret, confirmed_at, last_step, created) VALUES(?,?,NULL,0,?)",
                            (uid, sec, time.time()))
        return sec

    def consume_step(self, uid, step):
        """Atomically record a used step; False when it (or a newer one) was already used."""
        with self.lock:
            cur = self.db.execute("UPDATE totp SET last_step=? WHERE user_id=? AND last_step<?", (step, uid, step))
            return cur.rowcount == 1

    def confirm_totp(self, uid, code):
        """Verifies the first code of an unconfirmed secret; returns the 10 recovery codes (shown once) or None."""
        t = self.get_totp(uid)
        if not t or t["confirmed"]:
            return None
        step = totp.verify(t["secret"], code, 0)
        if step is None:
            return None
        with self.lock:
            self.db.execute("UPDATE totp SET confirmed_at=?, last_step=? WHERE user_id=? AND confirmed_at IS NULL",
                            (time.time(), step, uid))
        return self.new_recovery_codes(uid)

    def new_recovery_codes(self, uid):
        codes = totp.new_recovery_codes()
        with self.lock:
            self.db.execute("DELETE FROM recovery_codes WHERE user_id=?", (uid,))
            for c in codes:
                self.db.execute("INSERT INTO recovery_codes(user_id, code_hash) VALUES(?,?)", (uid, totp.hash_recovery(c)))
        return codes

    def recovery_left(self, uid):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM recovery_codes WHERE user_id=? AND used_at IS NULL", (uid,)).fetchone()[0]

    def use_recovery(self, uid, raw):
        h = totp.hash_recovery(raw)
        if not h:
            return False
        with self.lock:
            cur = self.db.execute("UPDATE recovery_codes SET used_at=? WHERE user_id=? AND code_hash=? AND used_at IS NULL",
                                  (time.time(), uid, h))
            return cur.rowcount == 1

    def check_second_factor(self, uid, code=None, recovery=None):
        """True (and the code is spent) when a TOTP code or an unused recovery code is right: "totp" | "recovery" | None."""
        t = self.get_totp(uid)
        if not t or not t["confirmed"]:
            return None
        if code:
            step = totp.verify(t["secret"], code, t["last_step"])
            if step is not None and self.consume_step(uid, step):
                return "totp"
            return None
        if recovery and self.use_recovery(uid, recovery):
            return "recovery"
        return None

    def disable_totp(self, uid):
        with self.lock:
            self.db.execute("DELETE FROM totp WHERE user_id=?", (uid,))
            self.db.execute("DELETE FROM recovery_codes WHERE user_id=?", (uid,))
            self.db.execute("DELETE FROM pending_2fa WHERE user_id=?", (uid,))

    def create_pending(self, uid, method, next_path, ip=""):
        raw = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self.db.execute("DELETE FROM pending_2fa WHERE expires_at<?", (now,))
            self.db.execute("INSERT INTO pending_2fa(token_hash, user_id, method, next, created, expires_at, attempts, ip) "
                            "VALUES(?,?,?,?,?,?,0,?)", (_token_hash(raw), uid, method, next_path, now, now + PENDING_TTL_S, ip))
        return raw

    def get_pending(self, raw):
        if not raw:
            return None
        with self.lock:
            r = self.db.execute("SELECT * FROM pending_2fa WHERE token_hash=?", (_token_hash(raw),)).fetchone()
        if not r or r["expires_at"] <= time.time():
            return None
        return dict(r)

    def pending_failed(self, raw):
        """Counts a wrong code; drops the pending sign-in at the limit. Returns True when it is gone."""
        th = _token_hash(raw)
        with self.lock:
            self.db.execute("UPDATE pending_2fa SET attempts=attempts+1 WHERE token_hash=?", (th,))
            r = self.db.execute("SELECT attempts FROM pending_2fa WHERE token_hash=?", (th,)).fetchone()
            if r and r["attempts"] >= PENDING_MAX_ATTEMPTS:
                self.db.execute("DELETE FROM pending_2fa WHERE token_hash=?", (th,))
                return True
        return False

    def drop_pending(self, raw):
        with self.lock:
            self.db.execute("DELETE FROM pending_2fa WHERE token_hash=?", (_token_hash(raw),))

    def set_stepup(self, sid, now=None):
        now = time.time() if now is None else now
        with self.lock:
            self.db.execute("UPDATE sessions SET stepup_at=?, stepup_seen=? WHERE id=?", (now, now, sid))

    def touch_stepup_seen(self, sid, now):
        with self.lock:
            self.db.execute("UPDATE sessions SET stepup_seen=? WHERE id=?", (now, sid))

    def authenticate_session(self, raw_token, ip="", country="", ua=""):
        if not raw_token:
            return None, None
        th = _token_hash(raw_token)
        now = time.time()
        with self.lock:
            row = self.db.execute(
                "SELECT s.id AS sid, s.method, s.created AS s_created, s.last_seen, s.expires_at, s.revoked, "
                "s.stepup_at, s.stepup_seen, u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", (th,)).fetchone()
            if not row or row["revoked"] or row["expires_at"] <= now or row["disabled"]:
                return None, None
            user = self._user_dict(row)
            sess = {"id": row["sid"], "method": row["method"], "created": row["s_created"],
                    "last_seen": row["last_seen"], "expires_at": row["expires_at"],
                    "stepup_at": row["stepup_at"], "stepup_seen": row["stepup_seen"]}
            if now - row["last_seen"] >= TOUCH_INTERVAL_S:
                ttl = self.get_config()["session_days"] * 86400
                new_exp = now + ttl if (now + ttl - row["expires_at"]) >= SLIDE_INTERVAL_S else row["expires_at"]
                self.db.execute(
                    "UPDATE sessions SET last_seen=?, expires_at=?, ip=COALESCE(NULLIF(?, ''), ip), "
                    "country=COALESCE(NULLIF(?, ''), country), ua=COALESCE(NULLIF(?, ''), ua) WHERE token_hash=?",
                    (now, new_exp, ip, country, (ua or "")[:400], th))
                sess["last_seen"] = now
                sess["expires_at"] = new_exp
        return user, sess

    def list_sessions(self, uid=None, active_only=True):
        now = time.time()
        where, args = [], []
        if uid:
            where.append("s.user_id=?")
            args.append(uid)
        if active_only:
            where.append("s.revoked=0 AND s.expires_at>?")
            args.append(now)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self.lock:
            rows = self.db.execute(
                f"SELECT s.id, s.user_id, u.email, s.method, s.created, s.last_seen, s.expires_at, s.ip, s.country, s.ua, s.revoked "
                f"FROM sessions s JOIN users u ON u.id=s.user_id {clause} ORDER BY s.last_seen DESC LIMIT 200", args).fetchall()
        return [dict(r) for r in rows]

    def session_email(self, sid):
        with self.lock:
            row = self.db.execute("SELECT u.email FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=?",
                                  (sid,)).fetchone()
        return row[0] if row else None

    def revoke_session(self, sid, *, user_id=None):
        with self.lock:
            if user_id:
                cur = self.db.execute("UPDATE sessions SET revoked=1 WHERE id=? AND user_id=?", (sid, user_id))
            else:
                cur = self.db.execute("UPDATE sessions SET revoked=1 WHERE id=?", (sid,))
            return cur.rowcount > 0

    def revoke_other_sessions(self, uid, keep_sid):
        with self.lock:
            cur = self.db.execute("UPDATE sessions SET revoked=1 WHERE user_id=? AND id!=? AND revoked=0", (uid, keep_sid))
            return cur.rowcount

    def revoke_all_sessions(self, uid):
        with self.lock:
            cur = self.db.execute("UPDATE sessions SET revoked=1 WHERE user_id=? AND revoked=0", (uid,))
            return cur.rowcount

    def prune_expired(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE expires_at < ? OR (revoked=1 AND last_seen < ?)",
                            (now - 86400, now - 7 * 86400))
            self.db.execute("DELETE FROM invites WHERE expires_at < ? AND used_at IS NULL", (now - 7 * 86400,))

    # -- whitelist
    def list_whitelist(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM whitelist ORDER BY created DESC").fetchall()
        return [{"email": r["email"], "is_admin": bool(r["is_admin"]), "can_code": bool(r["can_code"]),
                 "can_api": bool(r["can_api"]),
                 "can_unfiltered": bool(r["can_unfiltered"]), "added_by": r["added_by"], "created": r["created"]} for r in rows]

    def get_whitelist(self, email):
        e = normalize_email(email)
        if not e:
            return None
        with self.lock:
            r = self.db.execute("SELECT * FROM whitelist WHERE email=?", (e,)).fetchone()
        if not r:
            return None
        return {"email": r["email"], "is_admin": bool(r["is_admin"]), "can_code": bool(r["can_code"]),
                "can_api": bool(r["can_api"]),
                 "can_unfiltered": bool(r["can_unfiltered"]), "added_by": r["added_by"], "created": r["created"]}

    def add_whitelist(self, email, *, is_admin=False, can_code=False, can_api=False, can_unfiltered=False,
                      added_by=None):
        e = normalize_email(email)
        if not e:
            raise ValueError("Enter a valid email address.")
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO whitelist(email, is_admin, can_code, can_api, can_unfiltered, added_by, created) "
                "VALUES(?,?,?,?,?,?,?)",
                (e, int(bool(is_admin)), int(bool(can_code)), int(bool(can_api)), int(bool(can_unfiltered)),
                 added_by, now))
        return self.get_whitelist(e)

    def remove_whitelist(self, email):
        e = normalize_email(email)
        if not e:
            return False
        with self.lock:
            return self.db.execute("DELETE FROM whitelist WHERE email=?", (e,)).rowcount > 0

    # -- invites & password resets
    def create_invite(self, *, purpose="invite", email=None, is_admin=False, can_code=False, can_api=False,
                      created_by=None, expires_hours=168, can_unfiltered=False):
        if purpose not in ("invite", "reset"):
            raise ValueError("Invalid invite purpose.")
        locked = normalize_email(email) if email else None
        if email and not locked:
            raise ValueError("Enter a valid email address.")
        if purpose == "reset" and not locked:
            raise ValueError("Password reset requires an account email.")
        raw = secrets.token_urlsafe(24)
        iid = secrets.token_hex(6)
        now = time.time()
        exp = now + max(1, min(24 * 30, int(expires_hours))) * 3600
        with self.lock:
            self.db.execute(
                "INSERT INTO invites(token_hash, id, purpose, email, is_admin, can_code, can_api, can_unfiltered, "
                "created_by, created, expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (_token_hash(raw), iid, purpose, locked, int(bool(is_admin)), int(bool(can_code)), int(bool(can_api)),
                 int(bool(can_unfiltered)), created_by, now, exp))
        return raw, {"id": iid, "purpose": purpose, "email": locked, "is_admin": bool(is_admin),
                     "can_code": bool(can_code), "can_api": bool(can_api),
                     "can_unfiltered": bool(can_unfiltered), "created_by": created_by,
                     "created": now, "expires_at": exp}

    def lookup_invite(self, raw_token):
        if not raw_token:
            return None
        with self.lock:
            r = self.db.execute("SELECT * FROM invites WHERE token_hash=?", (_token_hash(raw_token),)).fetchone()
        if not r or r["used_at"] is not None or r["expires_at"] <= time.time():
            return None
        return {
            "id": r["id"], "purpose": r["purpose"], "email": r["email"],
            "is_admin": bool(r["is_admin"]), "can_code": bool(r["can_code"]), "can_api": bool(r["can_api"]),
            "can_unfiltered": bool(r["can_unfiltered"]),
            "created_by": r["created_by"], "created": r["created"], "expires_at": r["expires_at"],
        }

    def consume_invite(self, raw_token, used_by):
        now = time.time()
        with self.lock:
            cur = self.db.execute(
                "UPDATE invites SET used_at=?, used_by=? WHERE token_hash=? AND used_at IS NULL AND expires_at>?",
                (now, used_by, _token_hash(raw_token), now))
            return cur.rowcount > 0

    def unconsume_invite(self, raw_token):
        """Gives back a link claimed by consume_invite when the account it was for couldn't be made."""
        with self.lock:
            self.db.execute("UPDATE invites SET used_at=NULL, used_by=NULL WHERE token_hash=?", (_token_hash(raw_token),))

    def list_invites(self):
        now = time.time()
        with self.lock:
            rows = self.db.execute(
                "SELECT id, purpose, email, is_admin, can_code, can_api, can_unfiltered, created_by, created, expires_at "
                "FROM invites WHERE used_at IS NULL AND expires_at>? ORDER BY created DESC LIMIT 100", (now,)).fetchall()
        return [{"id": r["id"], "purpose": r["purpose"], "email": r["email"], "is_admin": bool(r["is_admin"]),
                 "can_code": bool(r["can_code"]), "can_api": bool(r["can_api"]),
                 "can_unfiltered": bool(r["can_unfiltered"]), "created_by": r["created_by"],
                 "created": r["created"], "expires_at": r["expires_at"]} for r in rows]

    def revoke_invite(self, iid):
        with self.lock:
            return self.db.execute("DELETE FROM invites WHERE id=? AND used_at IS NULL", (iid,)).rowcount > 0


# ---------------------------------------------------------------- HTTP controller
class AuthController:
    """Handles built-in auth HTTP routes, sessions, SSO callbacks, setup, and admin user management."""

    def __init__(self, data_dir, cfg, *, tele=None, app_store=None, on_disable=None, on_delete_data=None,
                 on_keep_data=None, on_signed_out=None, on_first_admin=None, opener=None, setup_token_path=None):
        self.cfg = cfg
        self.store = AuthStore(data_dir, cfg)
        self.tele = tele
        self.app_store = app_store
        self.on_disable = on_disable      # optional callback(email) when a user is disabled/deleted
        self.on_delete_data = on_delete_data  # optional callback(email): erase that account's chats, files, memories
                                              # (only when an admin deletes with ?purge_data=1); may return
                                              # the stores it couldn't erase
        self.on_keep_data = on_keep_data  # optional callback(email): set a removed account's kept data aside
        self.on_signed_out = on_signed_out  # optional callback(email, keep=sid, session=sid): sessions were
                                            # ended (all but keep, or only session), so end their pushes too
        self.on_first_admin = on_first_admin  # optional callback(email): the first account was just made
        self.opener = opener              # injectable urllib opener for tests
        self.limiter = RateLimiter()
        self._oauth_lock = threading.Lock()
        self._oauth_pending = {}          # state -> {provider, verifier, nonce, next, action, link_uid, invite, at}
        self._setup_token_path = setup_token_path or hostos.config_path("setup-token")
        self._setup_token = None
        if self.needs_setup():
            self._ensure_setup_token()

    def needs_setup(self):
        return self.store.user_count() == 0

    def _signed_out(self, email, *, keep=None, session=None):
        if self.on_signed_out:
            self.on_signed_out(email, keep=keep, session=session)

    def _ensure_setup_token(self):
        if self._setup_token:
            return self._setup_token
        tok = secrets.token_urlsafe(12)
        self._setup_token = tok
        try:
            parent = os.path.dirname(self._setup_token_path)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            fd = os.open(self._setup_token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(tok + "\n")
        except OSError:
            pass
        return tok

    def setup_token(self):
        return self._setup_token if self.needs_setup() else None

    def _clear_setup_token(self):
        self._setup_token = None
        try:
            if os.path.exists(self._setup_token_path):
                os.unlink(self._setup_token_path)
        except OSError:
            pass

    def existing_store_emails(self):
        """Emails already present in app.db (e.g. from prior Cloudflare Access use) to offer during setup."""
        if not self.app_store:
            return []
        try:
            with self.app_store.lock:
                rows = self.app_store.db.execute(
                    "SELECT DISTINCT owner FROM settings UNION SELECT DISTINCT owner FROM chats"
                ).fetchall()
            return sorted(e for (e,) in rows if normalize_email(e))
        except Exception:
            return []

    def _device_name(self, ua):
        if self.tele:
            from shiel.ops import telemetry as _t
            return _t.device_of(ua)
        return "Browser"

    # -- request authentication
    def authenticate_request(self, h):
        """Return (user_dict, session_dict) from the request's session cookie, or (None, None)."""
        cookies = parse_cookies(h.headers.get("Cookie") or "")
        secure = is_https(h, self.cfg)
        raw = cookies.get(session_cookie_name(secure)) or cookies.get(SESSION_COOKIE_HTTP) or cookies.get(SESSION_COOKIE_HTTPS)
        if not raw:
            return None, None
        ip, country, ua = h._client()
        return self.store.authenticate_session(raw, ip, country, ua)

    def _set_session_cookie(self, h, raw_token):
        secure = is_https(h, self.cfg)
        ttl = self.store.get_config()["session_days"] * 86400
        return make_cookie(session_cookie_name(secure), raw_token, max_age=ttl, secure=secure, samesite="Lax")

    def _clear_session_cookies(self, h):
        cookies = [make_cookie(SESSION_COOKIE_HTTP, "", max_age=0, secure=False, samesite="Lax")]
        if is_https(h, self.cfg):
            cookies.append(make_cookie(SESSION_COOKIE_HTTPS, "", max_age=0, secure=True, samesite="Lax"))
        return cookies

    def _send_json_cookies(self, h, status, obj, cookies=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        for k, v in {**h.SECURITY, "Cache-Control": "no-store"}.items():
            h.send_header(k, v)
        for c in cookies or []:
            h.send_header("Set-Cookie", c)
        h.end_headers()
        if h.command != "HEAD":
            h.wfile.write(body)

    def _redirect(self, h, location, cookies=None, status=302):
        h.send_response(status)
        h.send_header("Location", location)
        h.send_header("Content-Length", "0")
        for k, v in {**h.SECURITY, "Cache-Control": "no-store"}.items():
            h.send_header(k, v)
        for c in cookies or []:
            h.send_header("Set-Cookie", c)
        h.end_headers()

    def _needs_second_step(self, h, user):
        """True when this sign-in must also present a TOTP or recovery code: the account has two-step
        sign-in on and the request is not from this computer (code_reauth "always": even then)."""
        if not self.store.has_totp(user["id"]):
            return False
        pol = access.policy(self.cfg)
        return pol["reauth"] == "always" or not access.request_is_local(h, self.cfg)

    def _login_user(self, h, user, method, *, extra_json=None, redirect_to=None, extra_cookies=None, mfa=None):
        """Signs in, or (two-step on, request from outside) starts the pending second step with no session.
        mfa: "totp" | "recovery" when the second factor was already checked."""
        if not mfa and self._needs_second_step(h, user):
            ip, _, _ = h._client()
            nxt = redirect_to if redirect_to is not None else safe_next((extra_json or {}).get("next"))
            raw = self.store.create_pending(user["id"], method, nxt, ip)
            cookie = make_cookie(PENDING_COOKIE, raw, max_age=PENDING_TTL_S, secure=is_https(h, self.cfg), samesite="Lax")
            cookies = [cookie, *(extra_cookies or [])]
            if redirect_to is not None:
                return self._redirect(h, "/login?2fa=1", cookies=cookies)
            return self._send_json_cookies(h, 200, {"needs_2fa": True, "pending": raw, "next": nxt}, cookies=cookies)
        return self._finish_login(h, user, method, extra_json=extra_json, redirect_to=redirect_to,
                                  extra_cookies=extra_cookies, mfa=mfa)

    def _finish_login(self, h, user, method, *, extra_json=None, redirect_to=None, extra_cookies=None, mfa=None):
        ip, country, ua = h._client()
        raw, sess = self.store.create_session(user["id"], method, ip, country, ua, strong=bool(mfa))
        if self.tele:
            self.tele.touch(sess["id"], user["email"], ip, country, ua, None)
            self.tele.activity(user["email"], "auth.login", {"method": method, "ip": ip, **({"mfa": mfa} if mfa else {})}, sess["id"])
        cookies = [self._set_session_cookie(h, raw), *(extra_cookies or [])]
        if redirect_to is not None:
            return self._redirect(h, redirect_to, cookies=cookies)
        payload = {"ok": True, "user": user, **(extra_json or {})}
        return self._send_json_cookies(h, 200, payload, cookies=cookies)

    # -- the remote gate (shiel/accounts/access.py)
    def gate(self, h, user, sess, klass):
        """None when the request may use a Code or Admin route, else (403, body) to send."""
        pol = access.policy(self.cfg)
        if not access.gate_applies(pol, access.request_is_local(h, self.cfg)):
            return None
        uid = user["id"]
        has = self.store.has_totp(uid)
        required = access.required_for(pol, self._roles(user))
        sess = sess or {}
        now = time.time()
        code = access.check(klass, pol, has_totp=has, required=required or not (has or user.get("has_password")),
                            stepup_at=sess.get("stepup_at"), stepup_seen=sess.get("stepup_seen"), now=now)
        if code is None:
            if klass == "code" and sess.get("id") and now - (sess.get("stepup_seen") or 0) >= access.SEEN_WRITE_S:
                self.store.touch_stepup_seen(sess["id"], now)
            return None
        return 403, access.payload(code, access.methods_for(has, user.get("has_password")))

    def strong_check(self, h):
        """For actions that need a recent strong sign-in (turning the sandbox off): None or (403, body)."""
        user, sess = getattr(h, "_auth_user", None), getattr(h, "_auth_session", None)
        if not user:
            return None
        pol = access.policy(self.cfg)
        if not access.gate_applies(pol, access.request_is_local(h, self.cfg)):
            return None
        if self._recent_strong(sess):
            return None
        has = self.store.has_totp(user["id"])
        code = "enroll_required" if (access.required_for(pol, self._roles(user)) and not has) else "reauth_required"
        return 403, access.payload(code, access.methods_for(has, user.get("has_password")))

    def _roles(self, user):
        """The account with its effective roles (database flags, webui.json lists and "*" policies)."""
        e = user["email"]
        return {**user, "is_admin": self.store.role_is_admin(e), "can_code": self.store.role_can_code(e),
                "can_unfiltered": self.store.role_can_unfiltered(e)}

    @staticmethod
    def _recent_strong(sess, window=access.FRESH_S):
        at = (sess or {}).get("stepup_at")
        return bool(at) and time.time() - at <= window

    def _two_factor_info(self, user):
        pol = access.policy(self.cfg)
        on = self.store.has_totp(user["id"])
        return {"enabled": on, "recovery_left": self.store.recovery_left(user["id"]) if on else 0,
                "required": access.required_for(pol, self._roles(user))}

    # -- public routes (callable before session auth)
    def handle_public(self, h, method, path, q, user, sess):
        """Handle public auth pages, login/register/setup/invite APIs, and SSO redirects.
        Returns True if handled."""
        # Auth HTML pages
        if method == "GET" and path == "/login":
            if self.needs_setup():
                self._redirect(h, "/auth/setup")
                return True
            if user:
                self._redirect(h, safe_next((q.get("next") or ["/"])[0]))
                return True
            h._static("/login.html", urllib.parse.urlsplit("/login.html"), auth_page=True)
            return True
        if method == "GET" and path == "/auth/setup":
            if not self.needs_setup():
                self._redirect(h, "/" if user else "/login")
                return True
            h._static("/login.html", urllib.parse.urlsplit("/login.html"), auth_page=True)
            return True
        if method == "GET" and re.match(r"^/auth/invite/[A-Za-z0-9_-]{12,80}$", path):
            h._static("/login.html", urllib.parse.urlsplit("/login.html"), auth_page=True)
            return True

        # SSO start & callback
        m = re.match(r"^/auth/sso/([a-z0-9_-]+)$", path)
        if method == "GET" and m:
            self._sso_start(h, m.group(1), q, user)
            return True
        m = re.match(r"^/auth/sso/([a-z0-9_-]+)/callback$", path)
        if method == "GET" and m:
            self._sso_callback(h, m.group(1), q)
            return True

        # Public JSON auth APIs
        if method == "GET" and path == "/api/auth/status":
            self._api_status(h, user)
            return True
        m = re.match(r"^/api/auth/invite/([A-Za-z0-9_-]{12,80})$", path)
        if m:
            if method == "GET":
                self._api_invite_info(h, m.group(1))
                return True
            if method == "POST":
                if not h._same_origin():
                    h._json(403, {"error": "Cross-site request refused."})
                    return True
                self._api_invite_accept(h, m.group(1))
                return True
        if method == "POST" and path in ("/api/auth/setup", "/api/auth/login", "/api/auth/register", "/api/auth/2fa/verify"):
            if not h._same_origin():
                h._json(403, {"error": "Cross-site request refused."})
                return True
            if path == "/api/auth/setup":
                self._api_setup(h)
            elif path == "/api/auth/login":
                self._api_login(h)
            elif path == "/api/auth/2fa/verify":
                self._api_2fa_verify(h)
            else:
                self._api_register(h)
            return True
        return False

    # -- authenticated routes
    def handle_authenticated(self, h, method, path, q, user, sess):
        """Handle /api/auth/* for signed-in users and /api/auth/admin/* for admins.
        Returns True if handled."""
        if not path.startswith("/api/auth/"):
            return False
        if path.startswith("/api/auth/admin/"):
            return self._handle_admin(h, method, path, q, user, sess)
        if method == "POST" and path == "/api/auth/logout":
            if sess:
                self.store.revoke_session(sess["id"], user_id=user["id"])
                self._signed_out(user["email"], session=sess["id"])
                if self.tele:
                    self.tele.activity(user["email"], "auth.logout", None, sess["id"])
            self._send_json_cookies(h, 200, {"ok": True}, cookies=self._clear_session_cookies(h))
            return True
        if method == "GET" and path == "/api/auth/me":
            sessions = self.store.list_sessions(user["id"], active_only=True)
            for s in sessions:
                s["device"] = self._device_name(s.get("ua") or "")
                s["current"] = bool(sess and s["id"] == sess["id"])
            cfg = self.store.get_config()
            h._json(200, {
                "user": user,
                "identities": self.store.user_identities(user["id"]),
                "providers": self.store.enabled_providers(),
                "password_enabled": cfg["password_enabled"],
                "sessions": sessions,
                "two_factor": self._two_factor_info(user),
                "password_reset_at": self.store.password_reset_notice(user["id"], sess),
            })
            return True
        if method == "POST" and path == "/api/auth/password-reset-seen":
            if self.store.password_reset_notice(user["id"], sess):
                self.store.clear_password_reset_notice(user["id"])
            h._json(200, {"ok": True})
            return True
        if method == "POST" and path == "/api/auth/password":
            body = h._json_body(4096)
            if body is None or not isinstance(body, dict):
                return True
            cur_pw = str(body.get("current_password") or "")
            new_pw = str(body.get("new_password") or "")
            pol = access.policy(self.cfg)
            if (self.store.has_totp(user["id"]) and access.gate_applies(pol, access.request_is_local(h, self.cfg))
                    and not self._recent_strong(sess)):
                h._json(403, access.payload("reauth_required", access.methods_for(True, True),
                                            "Confirm it's you to change your password."))
                return True
            ok_pw, retry_pw = self.limiter.check(f"pwchange:{user['id']}", 8, 300)
            if not ok_pw:
                h._json(429, {"error": f"Too many attempts. Try again in {retry_pw} s."})
                return True
            raw_u = self.store._raw_user_by_id(user["id"])
            if raw_u and raw_u["password_hash"]:
                if not verify_password(cur_pw, raw_u["password_hash"]):
                    self.limiter.record(f"pwchange:{user['id']}", 300)
                    h._json(400, {"error": "Current password is incorrect."})
                    return True
            try:
                self.store.set_password(user["id"], new_pw, revoke_other_session=sess["id"] if sess else None)
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return True
            self._signed_out(user["email"], keep=sess["id"] if sess else None)
            if self.tele:
                self.tele.activity(user["email"], "auth.password_change", None, sess["id"] if sess else None)
            h._json(200, {"ok": True, "has_password": True})
            return True
        if path == "/api/auth/stepup" and method in ("GET", "POST"):
            self._api_stepup(h, method, user, sess)
            return True
        if path.startswith("/api/auth/2fa/") and method == "POST":
            self._api_2fa(h, path[len("/api/auth/2fa/"):], user, sess)
            return True
        m = re.match(r"^/api/auth/identities/([a-z0-9_-]+)$", path)
        if method == "DELETE" and m:
            try:
                self.store.unlink_identity(user["id"], m.group(1))
            except LookupError as e:
                h._json(404, {"error": str(e)})
                return True
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return True
            h._json(200, {"ok": True})
            return True
        m = re.match(r"^/api/auth/sessions/([a-f0-9]+)$", path)
        if method == "DELETE" and m:
            ok = self.store.revoke_session(m.group(1), user_id=user["id"])
            if not ok:
                h._json(404, {"error": "Session not found."})
                return True
            self._signed_out(user["email"], session=m.group(1))
            cookies = self._clear_session_cookies(h) if (sess and m.group(1) == sess["id"]) else None
            self._send_json_cookies(h, 200, {"ok": True, "self": bool(sess and m.group(1) == sess["id"])}, cookies=cookies)
            return True
        if method == "POST" and path == "/api/auth/sessions/revoke-others":
            n = self.store.revoke_other_sessions(user["id"], sess["id"] if sess else "")
            self._signed_out(user["email"], keep=sess["id"] if sess else None)
            h._json(200, {"ok": True, "revoked": n})
            return True
        h._json(404, {"error": "Not found."})
        return True

    # -- public API implementations
    def _api_status(self, h, user):
        """GET /api/auth/status. When setup_needs_token is true it also carries setup_port, the port Shiel listens on locally (null if unknown)."""
        needs = self.needs_setup()
        local = is_local_direct(h, self.cfg)
        cfg = self.store.get_config()
        out = {
            "mode": "builtin",
            "signed_in": bool(user),
            "needs_setup": needs,
            "setup_needs_token": needs and not local,
            "access_mode": cfg["access_mode"],
            "password_enabled": cfg["password_enabled"],
            "providers": self.store.enabled_providers(),
        }
        if needs and not local:
            # The page may be reached through a proxy or tunnel, so tell it the real local port for its hint.
            try:
                out["setup_port"] = int(self.cfg.get("port") or 0) or None
            except (TypeError, ValueError):
                out["setup_port"] = None
        if needs and local:
            out["existing_accounts"] = self.existing_store_emails()
        h._json(200, out)

    def _api_setup(self, h):
        if not self.needs_setup():
            h._json(409, {"error": "Initial setup has already been completed."})
            return
        ip, _, _ = h._client()
        ok, retry = self.limiter.check(f"setup:{ip}", 10, 900)
        if not ok:
            h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
            return
        body = h._json_body(16384)
        if body is None or not isinstance(body, dict):
            return
        if not is_local_direct(h, self.cfg):
            expected = self._ensure_setup_token()
            got = str(body.get("setup_token") or "").strip()
            if not got or not hmac.compare_digest(got, expected):
                self.limiter.record(f"setup:{ip}", 900)
                h._json(403, {"error": "Invalid setup token. Check server output or ~/.config/shiel/setup-token."})
                return
        email = normalize_email(body.get("email"))
        if not email:
            h._json(400, {"error": "Enter a valid email address."})
            return
        name = str(body.get("name") or "").strip()[:80]
        password = body.get("password")
        if not isinstance(password, str) or not password:
            h._json(400, {"error": "Enter a password."})
            return
        access_mode = body.get("access_mode") if body.get("access_mode") in ("whitelist", "open") else "whitelist"
        try:
            user = self.store.create_user(email, name=name, password=password, is_admin=True, can_code=True, can_api=True)
        except ValueError as e:
            h._json(400, {"error": str(e)})
            return
        self.store.update_config({"access_mode": access_mode})
        for w in body.get("whitelist") or []:
            we = normalize_email(w)
            if we and we != email:
                try:
                    self.store.add_whitelist(we, added_by=email)
                except ValueError:
                    pass
        self._clear_setup_token()
        if self.on_first_admin:
            try:
                self.on_first_admin(email)
            except Exception as e:  # noqa: BLE001  (the account exists; the move is retried at the next start)
                sys.stderr.write(f"auth: couldn't move the existing chats to {email}: {type(e).__name__}: {e}\n")
        self._login_user(h, user, "password", extra_json={"next": "/"})

    def _api_login(self, h):
        if self.needs_setup():
            h._json(409, {"error": "Complete initial setup first.", "needs_setup": True})
            return
        cfg = self.store.get_config()
        if not cfg["password_enabled"]:
            h._json(403, {"error": "Password sign-in is disabled on this server."})
            return
        ip, _, _ = h._client()
        ok, retry = self.limiter.check(f"login-ip:{ip}", 20, 300)
        if not ok:
            h._json(429, {"error": f"Too many sign-in attempts. Try again in {retry} s."})
            return
        body = h._json_body(4096)
        if body is None or not isinstance(body, dict):
            return
        email = normalize_email(body.get("email"))
        password = str(body.get("password") or "")
        if not email or not password:
            h._json(400, {"error": "Enter your email and password."})
            return
        # Lockout is per (email, address) so a stranger guessing the owner's password cannot lock the
        # owner out from elsewhere; a looser per-email cap (skipped for direct local requests) bounds
        # guessing spread over many addresses.
        acct_key = f"login-acct:{email}:{ip}"
        glob_key = f"login-acct-all:{email}"
        local = access.request_is_local(h, self.cfg)
        ok_acct, retry_acct = self.limiter.check(acct_key, 8, 300)
        if ok_acct and not local:
            ok_acct, retry_acct = self.limiter.check(glob_key, 40, 900)
        if not ok_acct:
            h._json(429, {"error": f"Too many failed attempts for this account. Try again in {retry_acct} s."})
            return
        user = self.store.check_password(email, password)
        if not user:
            self.limiter.record(f"login-ip:{ip}", 300)
            self.limiter.record(acct_key, 300)
            self.limiter.record(glob_key, 900)
            h._json(401, {"error": "Incorrect email or password."})
            return
        self.limiter.reset(acct_key)
        self._login_user(h, user, "password", extra_json={"next": safe_next(body.get("next"))})

    # -- two-step sign-in
    def _second_factor_limits(self, h, uid):
        """(ok, retry) for the shared second-factor attempt limits (per account and per address)."""
        ip, _, _ = h._client()
        for key, limit in ((f"2fa-acct:{uid}", 10), (f"2fa-ip:{ip}", 20)):
            ok, retry = self.limiter.check(key, limit, 900)
            if not ok:
                return False, retry
        return True, 0

    def _second_factor_failed(self, h, uid):
        ip, _, _ = h._client()
        self.limiter.record(f"2fa-acct:{uid}", 900)
        self.limiter.record(f"2fa-ip:{ip}", 900)

    def _api_2fa_verify(self, h):
        body = h._json_body(4096)
        if body is None or not isinstance(body, dict):
            return
        cookies = parse_cookies(h.headers.get("Cookie") or "")
        tok = str(body.get("pending") or cookies.get(PENDING_COOKIE) or "")
        pend = self.store.get_pending(tok)
        if not pend:
            h._json(410, {"error": "This sign-in expired. Sign in again.", "expired": True})
            return
        uid = pend["user_id"]
        ok, retry = self._second_factor_limits(h, uid)
        if not ok:
            h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
            return
        code, rec = str(body.get("code") or ""), str(body.get("recovery") or "")
        if not code and not rec:
            h._json(400, {"error": "Enter the 6-digit code from your authenticator app."})
            return
        kind = self.store.check_second_factor(uid, code or None, None if code else rec)
        if not kind:
            self._second_factor_failed(h, uid)
            if self.store.pending_failed(tok):
                h._json(410, {"error": "Too many wrong codes. Sign in again.", "expired": True})
            else:
                h._json(401, {"error": "That code didn't work. Check the time on your phone and try again."})
            return
        user = self.store.get_user(uid)
        self.store.drop_pending(tok)
        if not user or user["disabled"]:
            h._json(403, {"error": "This account has been disabled by an admin."})
            return
        if kind == "recovery" and self.tele:
            self.tele.activity(user["email"], "auth.recovery_used", None, None)
        clear = make_cookie(PENDING_COOKIE, "", max_age=0, secure=is_https(h, self.cfg), samesite="Lax")
        self._finish_login(h, user, pend["method"], extra_json={"next": safe_next(pend["next"])},
                           extra_cookies=[clear], mfa=kind)

    def _api_2fa(self, h, sub, user, sess):
        uid = user["id"]
        sid = sess["id"] if sess else None
        body = h._json_body(4096)
        if body is None or not isinstance(body, dict):
            return
        if sub == "begin":
            if self.store.has_totp(uid):
                h._json(409, {"error": "Two-step sign-in is already on."})
                return
            ok_pw = False
            pw = str(body.get("password") or "")
            raw_u = self.store._raw_user_by_id(uid)
            if pw and raw_u and raw_u["password_hash"]:
                lim, retry = self.limiter.check(f"pwchange:{uid}", 8, 300)
                if not lim:
                    h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
                    return
                ok_pw = verify_password(pw, raw_u["password_hash"])
                if not ok_pw:
                    self.limiter.record(f"pwchange:{uid}", 300)
                    h._json(400, {"error": "Password is incorrect."})
                    return
            fresh = ok_pw or self._recent_strong(sess) or access.request_is_local(h, self.cfg) \
                or (sess and time.time() - sess["created"] <= 600)
            if not fresh:
                h._json(403, access.payload("reauth_required", ["password"], "Enter your password to set up two-step sign-in."))
                return
            secret = self.store.begin_totp(uid)
            h._json(200, {"secret": secret, "otpauth_uri": totp.otpauth_uri(secret, user["email"])})
            return
        if sub == "confirm":
            ok, retry = self._second_factor_limits(h, uid)
            if not ok:
                h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
                return
            codes = self.store.confirm_totp(uid, body.get("code"))
            if codes is None:
                self._second_factor_failed(h, uid)
                h._json(400, {"error": "That code didn't match. Check the time on your phone and try again."})
                return
            if sid:
                self.store.set_stepup(sid)
                self.store.revoke_other_sessions(uid, sid)
            if self.tele:
                self.tele.activity(user["email"], "auth.2fa_enabled", None, sid)
            h._json(200, {"ok": True, "recovery_codes": codes})
            return
        if sub in ("disable", "recovery/regenerate"):
            if not self.store.has_totp(uid):
                h._json(409, {"error": "Two-step sign-in is off."})
                return
            if sub == "disable" and access.required_for(access.policy(self.cfg), self._roles(user)):
                h._json(409, {"error": "Your account needs two-step sign-in, so it can't be turned off."})
                return
            ok, retry = self._second_factor_limits(h, uid)
            if not ok:
                h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
                return
            code, rec = str(body.get("code") or ""), str(body.get("recovery") or "")
            if not self.store.check_second_factor(uid, code or None, None if code else rec):
                self._second_factor_failed(h, uid)
                # 400, not 401: the page treats any 401 as "signed out" (static/api.js)
                h._json(400, {"error": "That code didn't work."})
                return
            if sub == "disable":
                self.store.disable_totp(uid)
                if self.tele:
                    self.tele.activity(user["email"], "auth.2fa_disabled", None, sid)
                h._json(200, {"ok": True})
            else:
                h._json(200, {"recovery_codes": self.store.new_recovery_codes(uid)})
            return
        h._json(404, {"error": "Not found."})

    def _api_stepup(self, h, method, user, sess):
        uid = user["id"]
        pol = access.policy(self.cfg)
        has = self.store.has_totp(uid)
        applies = access.gate_applies(pol, access.request_is_local(h, self.cfg))
        methods = access.methods_for(has, user.get("has_password"))
        now = time.time()
        if method == "GET":
            sess = sess or {}
            required = access.required_for(pol, self._roles(user))
            code = None
            if applies:
                code = access.check("code", pol, has_totp=has, required=required or not (has or user.get("has_password")),
                                    stepup_at=sess.get("stepup_at"), stepup_seen=sess.get("stepup_seen"), now=now)
            at, seen = sess.get("stepup_at"), sess.get("stepup_seen") or sess.get("stepup_at")
            h._json(200, {
                "required": applies, "fresh": code is None, "methods": methods,
                "enroll_required": code == "enroll_required",
                "idle_left_s": max(0, int(pol["idle_s"] - (now - seen))) if (applies and seen) else 0,
                "max_left_s": max(0, int(pol["max_s"] - (now - at))) if (applies and at) else 0,
            })
            return
        body = h._json_body(4096)
        if body is None or not isinstance(body, dict):
            return
        sid = sess["id"] if sess else None
        ok, retry = self.limiter.check(f"stepup:{sid}", 5, 60)
        if ok:
            ok, retry = self._second_factor_limits(h, uid)
        if not ok:
            h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
            return
        code, rec, pw = str(body.get("code") or ""), str(body.get("recovery") or ""), str(body.get("password") or "")
        good = False
        if has:
            good = bool(self.store.check_second_factor(uid, code or None, None if code else rec))
        elif pw:
            raw_u = self.store._raw_user_by_id(uid)
            good = bool(raw_u and raw_u["password_hash"] and verify_password(pw, raw_u["password_hash"]))
        if not good:
            self.limiter.record(f"stepup:{sid}", 60)
            self._second_factor_failed(h, uid)
            if self.tele:
                self.tele.activity(user["email"], "auth.stepup_failed", None, sid)
            h._json(400, {"error": "That didn't work. Try again."})   # not 401: clients read 401 as signed out
            return
        if sid:
            self.store.set_stepup(sid, now)
        if self.tele:
            self.tele.activity(user["email"], "auth.stepup", None, sid)
        h._json(200, {"ok": True, "expires_in": int(pol["max_s"])})

    def _api_register(self, h):
        if self.needs_setup():
            h._json(409, {"error": "Complete initial setup first.", "needs_setup": True})
            return
        cfg = self.store.get_config()
        if not cfg["password_enabled"]:
            h._json(403, {"error": "Password sign-up is disabled on this server."})
            return
        ip, _, _ = h._client()
        ok, retry = self.limiter.check(f"reg-ip:{ip}", 10, 900)
        if not ok:
            h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
            return
        body = h._json_body(4096)
        if body is None or not isinstance(body, dict):
            return
        email = normalize_email(body.get("email"))
        if not email:
            h._json(400, {"error": "Enter a valid email address."})
            return
        password = body.get("password")
        if not isinstance(password, str) or not password:
            h._json(400, {"error": "Enter a password."})
            return
        # A password sign-up never proves the email is the registrant's, so it gets no pre-assigned
        # roles (whitelist row or webui.json lists); an invite link or a provider's verified email does.
        wl = self.store.get_whitelist(email)
        if cfg["access_mode"] == "whitelist" and not wl:
            self.limiter.record(f"reg-ip:{ip}", 900)
            h._json(403, {"error": "This server is invite-only. Ask an admin to whitelist your email or send an invite link."})
            return
        if self.store.get_user_by_email(email):
            self.limiter.record(f"reg-ip:{ip}", 900)
            h._json(409, {"error": "An account with that email already exists. Try signing in instead."})
            return
        try:
            user = self.store.create_user(
                email, name=body.get("name") or "", password=password, apply_cfg_roles=False)
        except ValueError as e:
            h._json(400, {"error": str(e)})
            return
        self._login_user(h, user, "password", extra_json={"next": safe_next(body.get("next"))})

    def _api_invite_info(self, h, token):
        inv = self.store.lookup_invite(token)
        if not inv:
            h._json(404, {"error": "This link has expired or was already used."})
            return
        cfg = self.store.get_config()
        h._json(200, {
            "purpose": inv["purpose"],
            "email": inv["email"],
            "expires_at": inv["expires_at"],
            "password_enabled": cfg["password_enabled"] or inv["purpose"] == "reset",
            "providers": [] if inv["purpose"] == "reset" else self.store.enabled_providers(),
        })

    def _api_invite_accept(self, h, token):
        ip, _, _ = h._client()
        ok, retry = self.limiter.check(f"inv-ip:{ip}", 15, 600)
        if not ok:
            h._json(429, {"error": f"Too many attempts. Try again in {retry} s."})
            return
        inv = self.store.lookup_invite(token)
        if not inv:
            self.limiter.record(f"inv-ip:{ip}", 600)
            h._json(404, {"error": "This link has expired or was already used."})
            return
        body = h._json_body(4096)
        if body is None or not isinstance(body, dict):
            return
        password = body.get("password")
        if not isinstance(password, str) or not password:
            h._json(400, {"error": "Enter a password."})
            return
        if inv["purpose"] == "reset":
            user = self.store.get_user_by_email(inv["email"])
            if not user or user["disabled"]:
                h._json(404, {"error": "Account not found or disabled."})
                return
            try:
                hash_password(password)   # validates length before the link is claimed
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return
            if not self.store.consume_invite(token, user["email"]):
                h._json(404, {"error": "This link has expired or was already used."})
                return
            try:
                self.store.set_password(user["id"], password)
            except ValueError as e:
                self.store.unconsume_invite(token)
                h._json(400, {"error": str(e)})
                return
            self._signed_out(user["email"])
            self._login_user(h, self.store.get_user(user["id"]), "password", extra_json={"next": "/"})
            self.store.mark_password_reset(user["id"])
            return

        # Standard invite acceptance with password
        email = inv["email"] or normalize_email(body.get("email"))
        if not email:
            h._json(400, {"error": "Enter a valid email address."})
            return
        if inv["email"] and body.get("email") and normalize_email(body.get("email")) != inv["email"]:
            h._json(400, {"error": f"This invite is for {inv['email']}."})
            return
        existing = self.store.get_user_by_email(email)
        if existing:
            h._json(409, {"error": "An account with that email already exists. Sign in instead."})
            return
        # Claim the link first (atomic) so two parallel submissions can't both create accounts.
        if not self.store.consume_invite(token, email):
            h._json(404, {"error": "This link has expired or was already used."})
            return
        try:
            user = self.store.create_user(
                email, name=body.get("name") or "", password=password,
                is_admin=inv["is_admin"], can_code=inv["can_code"], can_api=inv["can_api"],
                can_unfiltered=inv["can_unfiltered"])
        except ValueError as e:
            self.store.unconsume_invite(token)
            h._json(400, {"error": str(e)})
            return
        self._login_user(h, user, "password", extra_json={"next": "/"})

    # -- SSO flow
    def _sso_error(self, h, message, *, link=False):
        if link:
            dest = "/?" + urllib.parse.urlencode({"auth_error": message}) + "#settings"
        else:
            dest = "/login?" + urllib.parse.urlencode({"error": message})
        self._redirect(h, dest, cookies=[make_cookie(OAUTH_STATE_COOKIE, "", max_age=0, secure=is_https(h, self.cfg))])

    def _sso_start(self, h, pid, q, user):
        prov = PROVIDERS.get(pid)
        sso_cfg = self.store.get_config()["sso"].get(pid)
        if not prov or not sso_cfg or not sso_cfg["enabled"]:
            return self._sso_error(h, "That sign-in provider isn't enabled.")
        action = (q.get("action") or ["login"])[0]
        if action == "link":
            if not user:
                return self._sso_error(h, "Sign in first to link an account.")
            nxt = "/#settings"
        else:
            action = "login"
            nxt = safe_next((q.get("next") or ["/"])[0])
        invite = (q.get("invite") or [""])[0].strip() or None
        if invite and not self.store.lookup_invite(invite):
            return self._sso_error(h, "That invite link has expired or was already used.")
        ip, _, _ = h._client()
        ok, _retry = self.limiter.check(f"sso-start:{ip}", 30, 60)
        if not ok:
            return self._sso_error(h, "Too many sign-in attempts. Try again in a minute.")
        self.limiter.record(f"sso-start:{ip}", 60)
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(16)
        verifier = secrets.token_urlsafe(48)
        challenge = _b64e(hashlib.sha256(verifier.encode("ascii")).digest())
        redirect_uri = origin_of(h, self.cfg) + f"/auth/sso/{pid}/callback"
        now = time.time()
        with self._oauth_lock:
            for k in [k for k, v in list(self._oauth_pending.items()) if now - v["at"] > OAUTH_TTL_S]:
                self._oauth_pending.pop(k, None)
            if len(self._oauth_pending) >= 1000:
                # evict the oldest states, never everyone's in-flight sign-ins
                pend = self._oauth_pending
                for k in sorted(pend, key=lambda k: pend[k]["at"])[:len(pend) - 999]:
                    pend.pop(k, None)
            self._oauth_pending[state] = {
                "provider": pid, "verifier": verifier, "nonce": nonce, "redirect_uri": redirect_uri,
                "next": nxt, "action": action, "link_uid": user["id"] if action == "link" else None,
                "invite": invite, "at": now,
            }
        url = prov.authorize_url(sso_cfg["client_id"], redirect_uri, state, challenge)
        cookie = make_cookie(OAUTH_STATE_COOKIE, nonce, max_age=OAUTH_TTL_S, secure=is_https(h, self.cfg), samesite="Lax")
        self._redirect(h, url, cookies=[cookie])

    def _sso_callback(self, h, pid, q):
        prov = PROVIDERS.get(pid)
        sso_cfg = self.store.get_config()["sso"].get(pid)
        if not prov or not sso_cfg or not sso_cfg["enabled"]:
            return self._sso_error(h, "That sign-in provider isn't enabled.")
        err = (q.get("error_description") or q.get("error") or [""])[0]
        if err:
            return self._sso_error(h, f"{prov.name} sign-in was cancelled ({err}).")
        code = (q.get("code") or [""])[0]
        state = (q.get("state") or [""])[0]
        with self._oauth_lock:
            pending = self._oauth_pending.pop(state, None)
        cookies = parse_cookies(h.headers.get("Cookie") or "")
        cookie_nonce = cookies.get(OAUTH_STATE_COOKIE) or ""
        clear_state = make_cookie(OAUTH_STATE_COOKIE, "", max_age=0, secure=is_https(h, self.cfg), samesite="Lax")
        if (not code or not pending or pending["provider"] != pid or time.time() - pending["at"] > OAUTH_TTL_S
                or not hmac.compare_digest(cookie_nonce, pending["nonce"])):
            return self._sso_error(h, "Sign-in session expired or was invalid. Please try again.")
        try:
            prof = prov.exchange_and_profile(
                sso_cfg["client_id"], sso_cfg["client_secret"], code, pending["redirect_uri"],
                pending["verifier"], opener=self.opener)
        except SSOError as e:
            return self._sso_error(h, str(e), link=pending["action"] == "link")

        # Link flow for an already signed-in user
        if pending["action"] == "link" and pending["link_uid"]:
            cur_u, _ = self.authenticate_request(h)
            if not cur_u or cur_u["id"] != pending["link_uid"]:
                return self._sso_error(h, "Sign in again to link your account.")
            try:
                self.store.link_identity(cur_u["id"], pid, prof["subject"], prof.get("email"), prof.get("username"))
            except ValueError as e:
                return self._sso_error(h, str(e), link=True)
            return self._redirect(h, "/#settings", cookies=[clear_state])

        # Login / invite flow
        if self.needs_setup():
            return self._sso_error(h, "Finish initial admin setup first.")
        user = self.store.find_user_by_identity(pid, prof["subject"])
        if user:
            if user["disabled"]:
                return self._sso_error(h, "This account has been disabled by an admin.")
            return self._login_user(h, user, pid, redirect_to=pending["next"], extra_cookies=[clear_state])

        if not prof.get("email") or not prof.get("email_verified"):
            return self._sso_error(h, f"Your {prov.name} account needs a verified email address to sign in.")

        email = prof["email"]
        existing = self.store.get_user_by_email(email)
        if existing:
            if existing["disabled"]:
                return self._sso_error(h, "This account has been disabled by an admin.")
            if (not existing["is_admin"] and self.store._raw_user_by_id(existing["id"])["password_hash"]
                    and not self.store.user_identities(existing["id"])):
                # Never auto-link to a non-admin password account: whoever set that password (a self-service
                # sign-up) may not own the email. Admin accounts are set up by the owner and still link.
                return self._sso_error(
                    h, f"An account with {email} already exists. Sign in with your password, then link {prov.name} in Settings.")
            self.store.link_identity(existing["id"], pid, prof["subject"], email, prof.get("username"))
            return self._login_user(h, existing, pid, redirect_to=pending["next"], extra_cookies=[clear_state])

        # New user via invite, whitelist, or open access
        inv = self.store.lookup_invite(pending["invite"]) if pending["invite"] else None
        if inv and inv["purpose"] == "invite":
            if inv["email"] and inv["email"] != email:
                return self._sso_error(h, f"This invite is for {inv['email']}, but your {prov.name} email is {email}.")
            user = self.store.create_user(
                email, name=prof.get("name") or "", is_admin=inv["is_admin"],
                can_code=inv["can_code"], can_api=inv["can_api"], can_unfiltered=inv["can_unfiltered"])
            self.store.link_identity(user["id"], pid, prof["subject"], email, prof.get("username"))
            self.store.consume_invite(pending["invite"], email)
            return self._login_user(h, user, pid, redirect_to=pending["next"], extra_cookies=[clear_state])

        wl = self.store.get_whitelist(email)
        access_mode = self.store.get_config()["access_mode"]
        if wl or access_mode == "open":
            user = self.store.create_user(
                email, name=prof.get("name") or "",
                is_admin=bool(wl and wl["is_admin"]), can_code=bool(wl and wl["can_code"]),
                can_api=bool(wl and wl["can_api"]), can_unfiltered=bool(wl and wl["can_unfiltered"]))
            self.store.link_identity(user["id"], pid, prof["subject"], email, prof.get("username"))
            return self._login_user(h, user, pid, redirect_to=pending["next"], extra_cookies=[clear_state])

        return self._sso_error(h, f"No Shiel account exists for {email}. Ask an admin to whitelist you or send an invite.")

    # -- admin API (/api/auth/admin/*)
    def _handle_admin(self, h, method, path, q, user, sess):
        if not self.store.role_is_admin(user["email"]):
            h._json(404, {"error": "Not found."})
            return True
        if method == "GET" and h.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            h._json(403, {"error": "Cross-site request refused."})
            return True
        sub = path[len("/api/auth/admin/"):]

        if method == "GET" and sub == "overview":
            cfg = self.store.get_config()
            orig = origin_of(h, self.cfg)
            sso_pub = {}
            for pid, p in PROVIDERS.items():
                sc = cfg["sso"][pid]
                sso_pub[pid] = {
                    "name": p.name,
                    "enabled": sc["configured_enabled"],
                    "active": sc["enabled"],
                    "client_id": sc["client_id"],
                    "secret_set": bool(sc["client_secret"]),
                    "callback_url": f"{orig}/auth/sso/{pid}/callback",
                }
            h._json(200, {
                "config": {
                    "access_mode": cfg["access_mode"],
                    "password_enabled": cfg["password_enabled"],
                    "session_days": cfg["session_days"],
                    "sso": sso_pub,
                },
                "self_id": user["id"],
                "users": self.store.list_users(),
                "whitelist": self.store.list_whitelist(),
                "invites": self.store.list_invites(),
            })
            return True

        if method == "PUT" and sub == "config":
            body = h._json_body(16384)
            if body is None or not isinstance(body, dict):
                return True
            try:
                self.store.update_config(body)
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return True
            if self.tele:
                self.tele.activity(user["email"], "auth.config", {"keys": sorted(body.keys())}, sess["id"] if sess else None)
            h._json(200, {"ok": True})
            return True

        if method == "POST" and sub == "whitelist":
            body = h._json_body(4096)
            if body is None or not isinstance(body, dict):
                return True
            try:
                entry = self.store.add_whitelist(
                    body.get("email"), is_admin=bool(body.get("is_admin")),
                    can_code=bool(body.get("can_code")), can_api=bool(body.get("can_api")),
                    can_unfiltered=bool(body.get("can_unfiltered")),
                    added_by=user["email"])
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return True
            h._json(201, entry)
            return True

        m = re.match(r"^whitelist/(.+)$", sub)
        if method == "DELETE" and m:
            email = urllib.parse.unquote(m.group(1))
            if not self.store.remove_whitelist(email):
                h._json(404, {"error": "Email not on whitelist."})
                return True
            h._json(200, {"ok": True})
            return True

        if method == "POST" and sub == "invites":
            body = h._json_body(4096)
            if body is None or not isinstance(body, dict):
                return True
            try:
                days = max(1, min(30, int(body.get("expires_days") or 7)))
            except (TypeError, ValueError):
                days = 7
            try:
                raw, meta = self.store.create_invite(
                    purpose="invite", email=body.get("email") or None,
                    is_admin=bool(body.get("is_admin")), can_code=bool(body.get("can_code")),
                    can_api=bool(body.get("can_api")), can_unfiltered=bool(body.get("can_unfiltered")),
                    created_by=user["email"], expires_hours=days * 24)
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return True
            origin, local_only = share_origin(h, self.cfg)
            url = origin + f"/auth/invite/{raw}"
            if self.tele:
                self.tele.activity(user["email"], "auth.invite_create", {"email": meta["email"]}, sess["id"] if sess else None)
            h._json(201, {**meta, "url": url, "local_only": local_only})
            return True

        m = re.match(r"^invites/([a-f0-9]+)$", sub)
        if method == "DELETE" and m:
            if not self.store.revoke_invite(m.group(1)):
                h._json(404, {"error": "Invite not found."})
                return True
            h._json(200, {"ok": True})
            return True

        if method == "POST" and sub == "users":
            body = h._json_body(4096)
            if body is None or not isinstance(body, dict):
                return True
            email = normalize_email(body.get("email"))
            if not email:
                h._json(400, {"error": "Enter a valid email address."})
                return True
            if self.store.get_user_by_email(email):
                h._json(409, {"error": "An account with that email already exists."})
                return True
            raw_pw = body.get("password")
            pw = str(raw_pw) if isinstance(raw_pw, str) and raw_pw else None
            if pw is None and not self.store.enabled_providers():
                h._json(400, {"error": f"Enter a password (at least {MIN_PASSWORD_LEN} characters)."})
                return True
            try:
                created = self.store.create_user(
                    email, name=body.get("name") or "", password=pw,
                    is_admin=bool(body.get("is_admin")), can_code=bool(body.get("can_code")),
                    can_api=bool(body.get("can_api")), can_unfiltered=bool(body.get("can_unfiltered")))
            except ValueError as e:
                h._json(400, {"error": str(e)})
                return True
            if self.tele:
                self.tele.activity(user["email"], "auth.user_create", {"target": created["email"]}, sess["id"] if sess else None)
            h._json(201, created)
            return True

        m = re.match(r"^users/([A-Za-z0-9_-]+)$", sub)
        if m:
            uid = m.group(1)
            if method == "PUT":
                body = h._json_body(4096)
                if body is None or not isinstance(body, dict):
                    return True
                try:
                    updated = self.store.update_user(uid, body, actor_id=user["id"])
                except LookupError as e:
                    h._json(404, {"error": str(e)})
                    return True
                except ValueError as e:
                    h._json(400, {"error": str(e)})
                    return True
                if (updated["disabled"] or ("can_api" in body and not updated["can_api"])) and self.on_disable:
                    self.on_disable(updated["email"])
                if updated["disabled"]:
                    self._signed_out(updated["email"])
                if self.tele:
                    changes = {k: updated[k] for k in ("name", "is_admin", "can_code", "can_api", "can_unfiltered", "disabled")
                               if k in body}
                    self.tele.activity(user["email"], "auth.user_update",
                                       {"target": updated["email"], "changes": changes}, sess["id"] if sess else None)
                h._json(200, updated)
                return True
            if method == "DELETE":
                try:
                    gone_email = self.store.delete_user(uid, actor_id=user["id"])
                except LookupError as e:
                    h._json(404, {"error": str(e)})
                    return True
                except ValueError as e:
                    h._json(400, {"error": str(e)})
                    return True
                if self.on_disable:
                    self.on_disable(gone_email)
                self._signed_out(gone_email)
                purged, left = False, []
                if (q.get("purge_data") or [""])[0] in ("1", "true") and self.on_delete_data:
                    left = self.on_delete_data(gone_email) or []
                    purged = True
                elif self.on_keep_data:
                    self.on_keep_data(gone_email)
                if self.tele:
                    self.tele.activity(user["email"], "auth.user_delete",
                                       {"target": gone_email, "purged_data": purged}, sess["id"] if sess else None)
                h._json(200, {"ok": True, **({"not_erased": left} if left else {})})
                return True

        m = re.match(r"^users/([A-Za-z0-9_-]+)/revoke-sessions$", sub)
        if method == "POST" and m:
            target = self.store.get_user(m.group(1))
            if not target:
                h._json(404, {"error": "Account not found."})
                return True
            n = self.store.revoke_all_sessions(target["id"])
            self._signed_out(target["email"])
            h._json(200, {"ok": True, "revoked": n})
            return True

        m = re.match(r"^users/([A-Za-z0-9_-]+)/reset-link$", sub)
        if method == "POST" and m:
            target = self.store.get_user(m.group(1))
            if not target:
                h._json(404, {"error": "Account not found."})
                return True
            raw, meta = self.store.create_invite(purpose="reset", email=target["email"],
                                                 created_by=user["email"], expires_hours=24)
            origin, local_only = share_origin(h, self.cfg)
            h._json(201, {**meta, "url": origin + f"/auth/invite/{raw}", "local_only": local_only})
            return True

        m = re.match(r"^sessions/([a-f0-9]+)$", sub)
        if method == "DELETE" and m:
            owner = self.store.session_email(m.group(1))
            if owner:
                self._signed_out(owner, session=m.group(1))
            if not self.store.revoke_session(m.group(1)):
                h._json(404, {"error": "Session not found."})
                return True
            h._json(200, {"ok": True})
            return True

        h._json(404, {"error": "Not found."})
        return True


# ---------------------------------------------------------------- CLI
def _print_link(cfg, raw):
    origin, local_only = share_origin(None, cfg)
    print(f"{origin}/auth/invite/{raw}")
    if local_only:
        print("This link only works on this computer", file=sys.stderr)


def main(argv=None):
    data_dir = os.path.abspath(os.path.expanduser(hostos.env("DATA_DIR") or os.path.join(ROOT, "data")))
    cfg_path = hostos.env("WEBUI_CONFIG") or hostos.config_path("webui.json")
    cfg = {}
    if os.path.exists(cfg_path):
        with open(cfg_path) as f:
            cfg = json.load(f)
    st = AuthStore(data_dir, cfg)

    p = argparse.ArgumentParser(description="Manage Shiel built-in accounts.")
    sub = p.add_subparsers(dest="cmd", required=True)

    ca = sub.add_parser("create-admin", help="Create an admin account")
    ca.add_argument("email")
    ca.add_argument("--name", default="")
    ca.add_argument("--password", default=None)

    inv = sub.add_parser("invite", help="Create a one-time invite link")
    inv.add_argument("--email", default=None)
    inv.add_argument("--admin", action="store_true")
    inv.add_argument("--code", action="store_true")
    inv.add_argument("--api", action="store_true")
    inv.add_argument("--unfiltered", action="store_true")
    inv.add_argument("--days", type=int, default=7)

    rp = sub.add_parser("reset-password", help="Create a password reset link for an account")
    rp.add_argument("email")

    r2 = sub.add_parser("reset-2fa", help="Turn off an account's two-step sign-in (it can set it up again)")
    r2.add_argument("email")

    sub.add_parser("list-users", help="List accounts")

    args = p.parse_args(argv)
    if args.cmd == "create-admin":
        pw = args.password
        if pw is None:
            pw = getpass.getpass("Password (min 10 chars): ")
            pw2 = getpass.getpass("Confirm password: ")
            if pw != pw2:
                sys.exit("Passwords don't match.")
        first = st.user_count() == 0
        u = st.create_user(args.email, name=args.name, password=pw, is_admin=True, can_code=True, can_api=True)
        print(f"Created admin account: {u['email']} (id={u['id']})")
        if first:
            from shiel.accounts import account_data   # imports the app's stores, which this command otherwise needn't
            account_data.claim_later(data_dir, u["email"])
            print("Chats and files made with sign-in off move to this account when the server next starts.")
        return 0
    if args.cmd == "invite":
        raw, meta = st.create_invite(purpose="invite", email=args.email, is_admin=args.admin,
                                     can_code=args.code, can_api=args.api, can_unfiltered=args.unfiltered,
                                     created_by="cli", expires_hours=args.days * 24)
        _print_link(cfg, raw)
        return 0
    if args.cmd == "reset-password":
        u = st.get_user_by_email(args.email)
        if not u:
            sys.exit(f"No account for {args.email}")
        raw, _ = st.create_invite(purpose="reset", email=u["email"], created_by="cli", expires_hours=24)
        _print_link(cfg, raw)
        return 0
    if args.cmd == "reset-2fa":
        u = st.get_user_by_email(args.email)
        if not u:
            sys.exit(f"No account for {args.email}")
        st.disable_totp(u["id"])
        st.revoke_all_sessions(u["id"])
        print(f"Two-step sign-in is off for {u['email']}. Its sessions were signed out; it can set it up again after signing in.")
        return 0
    if args.cmd == "list-users":
        for u in st.list_users():
            roles = [r for r, on in (("admin", u["is_admin"]), ("code", u["can_code"]), ("api", u["can_api"]),
                                        ("unfiltered", u["can_unfiltered"])) if on]
            auths = (["password"] if u["has_password"] else []) + [i["provider"] for i in u["identities"]]
            status = "disabled" if u["disabled"] else "active"
            print(f"{u['email']}\t{status}\troles={','.join(roles) or '-'}\tauth={','.join(auths) or '-'}"
                  f"\t2fa={'on' if st.has_totp(u['id']) else 'off'}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
