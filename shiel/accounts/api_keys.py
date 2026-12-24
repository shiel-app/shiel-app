#!/usr/bin/env python3
"""Per-account keys for the model API (e.g. api.example.com), for accounts that aren't admins.

Admins (api_key_viewers in webui.json) see llama-server's own key. Every other account
allowed by api_users gets a key of its own from Settings. api_proxy.py swaps that key for
llama-server's before passing the request on, lets it reach only the model endpoints
(ACCOUNT_ROUTES), and records its token usage under the account. A new key replaces the
old one at once, and revoking an account's key cuts it off.

Keys live in ~/.config/shiel/api-keys.json (SHIEL_API_KEYS overrides), readable only by
this Mac user: {"accounts": {"email": {"key": "qk-...", "created": unix time}}}.
server.py writes it, api_proxy.py rereads it when it changes.

Code mode also keeps "internal" keys in the same file, {"internal": {"email": {"key", "created"}}},
for accounts that may not have an API key of their own (no can_api / api_users). They are never
listed, shown, pruned or issued from Settings, and api_proxy.py accepts them only from a direct
loopback client (never through the Cloudflare tunnel), so an agent that leaks one gains nothing outside this machine.
"internal_web" holds a second kind of internal key, the only account key that opens /mcp (the web tools). It goes
to agents whose commands may use the internet anyway: a sandboxed command must not turn a model key it can read
into web access.

From a terminal:
  venv/bin/python -m shiel.accounts.api_keys list             accounts with a key
  venv/bin/python -m shiel.accounts.api_keys revoke EMAIL     delete an account's key (it can make a new one
                                               in Settings while api_users still allows it)
"""
import hashlib
import json
import os
import secrets
import sys
import threading
import time

import hostos

PATH = hostos.env("API_KEYS") or hostos.config_path("api-keys.json")
PREFIX = "qk-"

# What an account key may do on llama-server: generate replies and list models. Everything
# else (slots, props, LoRA scales, metrics) stays behind llama-server's own key.
ACCOUNT_ROUTES = {
    ("GET", "/v1/models"), ("GET", "/models"), ("GET", "/health"), ("GET", "/v1/health"),
    ("POST", "/v1/chat/completions"), ("POST", "/chat/completions"),
    ("POST", "/v1/completions"), ("POST", "/completions"),
    ("POST", "/v1/responses"),
    ("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens"),
    ("POST", "/v1/embeddings"),
}


def account_route(method, path):
    method = "GET" if method == "HEAD" else method
    return (method, path) in ACCOUNT_ROUTES or (method == "GET" and path.startswith("/v1/models/"))


def _norm(email):
    return (email or "").strip().lower()


def _digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


_allowed_check = None


def set_allowed_check(fn):
    """Optional role resolver(email) -> bool used in built-in auth mode."""
    global _allowed_check
    _allowed_check = fn


def allowed(email, cfg):
    """Whether a signed-in account may have a key of its own: api_users is "*" (every signed-in
    account) or a list of emails, or granted via built-in auth. Admins with the shared key need none."""
    email = _norm(email)
    if not email:
        return False
    if _allowed_check is not None:
        return bool(_allowed_check(email))
    users = cfg.get("api_users")
    if users == "*":
        return True
    return isinstance(users, list) and email in {_norm(u) for u in users if isinstance(u, str)}


def may_hold(email, cfg):
    """Whether an account's key may be kept: it is allowed() a key of its own, or it is an admin who sees the
    shared key (api_key_viewers) and whose Code mode agents still use a key of their own (codemode._agent_model_key).
    Startup and the admin policy prune keys only of accounts this says no to."""
    if allowed(email, cfg):
        return True
    viewers = cfg.get("api_key_viewers")
    return isinstance(viewers, list) and _norm(email) in {_norm(v) for v in viewers if isinstance(v, str)}


class KeyFile:
    def __init__(self, path=PATH):
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._by_digest = {}
        self._internal = set()
        self._web = set()

    # -- file
    def _read(self):
        try:
            with open(self.path) as f:
                doc = json.load(f)
        except FileNotFoundError:
            return {"accounts": {}}
        except ValueError:
            raise RuntimeError(f"{self.path} isn't valid JSON; fix or delete it.")
        if not isinstance(doc.get("accounts"), dict):
            doc["accounts"] = {}
        return doc

    def _write(self, doc):
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)
        self._stamp = None

    # -- for server.py
    def get(self, email):
        with self._lock:
            entry = self._read()["accounts"].get(_norm(email))
        return dict(entry) if isinstance(entry, dict) and isinstance(entry.get("key"), str) else None

    def issue(self, email):
        """A new key for the account, replacing any it had."""
        email = _norm(email)
        if not email:
            raise ValueError("No account.")
        entry = {"key": PREFIX + secrets.token_urlsafe(32), "created": int(time.time())}
        with self._lock:
            doc = self._read()
            doc["accounts"][email] = entry
            self._write(doc)
        return dict(entry)

    def get_or_issue(self, email):
        return self.get(email) or self.issue(email)

    def get_or_issue_internal(self, email, web=False):
        """The account's loopback-only key for Code mode agents (made on first use), apart from its Settings key.
        web: the separate one for the proxy's /mcp web tools."""
        part = "internal_web" if web else "internal"
        email = _norm(email)
        if not email:
            raise ValueError("No account.")
        with self._lock:
            doc = self._read()
            inner = doc.get(part)
            if not isinstance(inner, dict):
                inner = doc[part] = {}
            entry = inner.get(email)
            if not (isinstance(entry, dict) and isinstance(entry.get("key"), str)):
                entry = inner[email] = {"key": PREFIX + secrets.token_urlsafe(32), "created": int(time.time())}
                self._write(doc)
            return dict(entry)

    def is_internal(self, key):
        """Whether a key (already checked with lookup) is an internal, loopback-only one."""
        with self._lock:
            return bool(key) and _digest(key) in self._internal

    def may_use_web(self, key):
        """Whether a key (already checked with lookup) may use /mcp: only an "internal_web" one."""
        with self._lock:
            return bool(key) and _digest(key) in self._web

    def revoke(self, email):
        with self._lock:
            doc = self._read()
            gone = doc["accounts"].pop(_norm(email), None) is not None
            for part in ("internal", "internal_web"):
                if isinstance(doc.get(part), dict) and doc[part].pop(_norm(email), None) is not None:
                    gone = True
            if gone:
                self._write(doc)
        return gone

    def rename(self, old, new):
        """Gives old's keys to new, unless new has its own."""
        old, new = _norm(old), _norm(new)
        with self._lock:
            doc = self._read()
            moved = False
            for part in (doc["accounts"], doc.get("internal"), doc.get("internal_web")):
                if isinstance(part, dict) and old in part and new not in part:
                    part[new] = part.pop(old)
                    moved = True
            if moved:
                self._write(doc)
        return moved

    def prune(self, keep):
        """Deletes the keys of accounts keep(email) says no to. Returns the emails removed."""
        with self._lock:
            doc = self._read()
            gone = [e for e in doc["accounts"] if not keep(e)]
            for e in gone:
                del doc["accounts"][e]
            if gone:
                self._write(doc)
        return gone

    def accounts(self):
        with self._lock:
            return {e: v.get("created") for e, v in self._read()["accounts"].items() if isinstance(v, dict)}

    # -- for api_proxy.py
    def lookup(self, key):
        """The account a key belongs to, or None. Rereads the file when it has changed."""
        if not key or not key.startswith(PREFIX):
            return None
        with self._lock:
            try:
                st = os.stat(self.path)
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            except FileNotFoundError:
                stamp = None
            if stamp != self._stamp:
                try:
                    doc = self._read() if stamp else {"accounts": {}}
                except RuntimeError:
                    doc = {"accounts": {}}   # a broken file lets no account key in
                accounts = doc["accounts"]
                self._by_digest = {_digest(v["key"]): e for e, v in accounts.items()
                                   if isinstance(v, dict) and isinstance(v.get("key"), str)}
                self._internal, self._web = set(), set()
                for part in ("internal", "internal_web"):
                    inner = doc.get(part) if isinstance(doc.get(part), dict) else {}
                    for e, v in inner.items():
                        if isinstance(v, dict) and isinstance(v.get("key"), str):
                            self._by_digest[_digest(v["key"])] = e
                            self._internal.add(_digest(v["key"]))
                            if part == "internal_web":
                                self._web.add(_digest(v["key"]))
                self._stamp = stamp
            return self._by_digest.get(_digest(key))


def main(argv):
    keys = KeyFile()
    if argv[:1] == ["list"]:
        for email, created in sorted(keys.accounts().items()):
            print(f"{email}\t{time.strftime('%Y-%m-%d %H:%M', time.localtime(created or 0))}")
        return 0
    if len(argv) == 2 and argv[0] == "revoke":
        print("Revoked." if keys.revoke(argv[1]) else "That account has no key.")
        return 0
    print(__doc__.split("From a terminal:")[1].rstrip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
