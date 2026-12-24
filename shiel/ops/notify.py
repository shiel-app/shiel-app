"""Notifications: what each account has running, waiting or newly finished, and Web Push.

Activity
  Chat replies, Code sessions and Image mode report their state here (`update`). Pages read it
  with GET /api/activity?v=N, which waits up to 25 s for a change (long poll), and show marks on
  sidebar rows and mode tabs. A finished item stays "unseen" until a page shows it (`seen`),
  on any device, like a mail client's unread mark. Kept in data/activity.json.

Web Push (RFC 8030 / 8291 / 8292)
  Pages subscribe through their service worker (static/sw.js) and send the subscription here.
  When something needs the user's OK or finishes, every subscribed device of that account gets
  an encrypted push, unless one of the account's pages was in use in the last PRESENCE_S
  seconds (the user is looking already). iPhone and iPad deliver pushes only to web apps added
  to the Home Screen (iOS/iPadOS 16.4+); Android and desktop browsers deliver to any tab's
  service worker. Keys: ~/.config/shiel/vapid.json (made on first use).

Routes (signed-in, same-origin):
  GET  /api/activity?v=N              {"v", "items": [...]} (waits for a change past v)
  POST /api/activity/seen             {"key"}
  POST /api/activity/seen-all         marks every finished item seen; {"ok": count}
  POST /api/presence                  {"active": bool, "device"}   the page is in use (focused, recent input)
  GET  /api/push/key                  {"key": VAPID public key (base64url)}
  POST /api/push/subscribe            {"subscription", "device", "prefs": {"waiting", "chat", "code", "image"}}
                                      (each true/false; an older page's {"done"} stands for the last three)
  POST /api/push/unsubscribe          {"endpoint"}
  POST /api/push/test                 {"endpoint"}  sends a test notification to that device
"""
import base64
import hashlib
import hmac
import json
import os
import queue
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import hostos

HOME = os.path.expanduser("~")
VAPID_PATH = hostos.config_path("vapid.json")
PRESENCE_S = 45                # a page counts as in use this long after its last report
KEEP_DONE_S = 3 * 86400        # unseen finished items are kept this long
KEEP_SEEN_S = 3600             # ...seen ones this long (so other devices catch up)
MAX_SUBS = 12                  # per account
MAX_PRESENCE = 32              # device keys remembered per account
SEND_THREADS = 4               # pushes in flight at once, so one hung endpoint can't hold up the rest
SEND_TIMEOUT_S = 5
WAIT_S = 25
# Push services we post to; anything else would let a page make the server call any URL.
PUSH_HOSTS = (".push.apple.com", ".googleapis.com", ".mozilla.com", ".mozaws.net", ".notify.windows.com")
STATES = ("running", "waiting", "done", "error")


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s):
    s = str(s)
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def push_host_ok(endpoint):
    try:
        u = urllib.parse.urlsplit(endpoint)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host.endswith(h) or host == h[1:] for h in PUSH_HOSTS)


# ---------------------------------------------------------------- crypto (needs `cryptography`)
def _ec():
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec


def _public_raw(pub):
    from cryptography.hazmat.primitives import serialization
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def load_vapid(path=VAPID_PATH):
    """(private key, public key as base64url). Made and saved on first use (file missing). Any other
    read error (permissions, descriptor limits) raises, so a transient failure can't replace the key
    every subscription was made with; a file that exists but is unreadable as a key is kept as
    vapid.json.bad before a new key is made."""
    from cryptography.hazmat.primitives import serialization
    ec = _ec()
    try:
        with open(path) as f:
            d = json.load(f)
        key = serialization.load_pem_private_key(d["private_pem"].encode(), None)
    except FileNotFoundError:
        key = None
    except (ValueError, KeyError, TypeError, AttributeError):
        os.replace(path, path + ".bad")
        sys.stderr.write(f"notify: {path} was unreadable; kept as {path}.bad and made a new key\n")
        key = None
    if key is None:
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"private_pem": pem, "public": _b64(_public_raw(key.public_key()))}, f)
        os.replace(path + ".tmp", path)
    return key, _b64(_public_raw(key.public_key()))


def vapid_jwt(key, endpoint, subject, now=None):
    """RFC 8292: an ES256 token for the push service at endpoint's origin."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    u = urllib.parse.urlsplit(endpoint)
    claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": subject}
    head = _b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    der = key.sign(f"{head}.{body}".encode(), _ec().ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return f"{head}.{body}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def encrypt(payload, p256dh, auth, salt=None, server_key=None):
    """RFC 8291 aes128gcm: the body of a push message for one subscription."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ec = _ec()
    ua_raw = _unb64(p256dh)
    auth_secret = _unb64(auth)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_raw)
    as_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_raw = _public_raw(as_key.public_key())
    secret = as_key.exchange(ec.ECDH(), ua_pub)
    hm = lambda k, m: hmac.new(k, m, hashlib.sha256).digest()  # noqa: E731
    ikm = hm(hm(auth_secret, secret), b"WebPush: info\x00" + ua_raw + as_raw + b"\x01")
    salt = salt or os.urandom(16)
    prk = hm(salt, ikm)
    cek = hm(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = hm(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    ct = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack(">IB", 4096, len(as_raw)) + as_raw + ct


# ---------------------------------------------------------------- state
PUSH_KINDS = ("waiting", "chat", "code", "image", "reminder")
ON_BY_DEFAULT = ("waiting", "reminder")   # not covered by an older page's "done" switch


def push_prefs(prefs):
    """A device's choices: which events reach it as system notifications. Missing ones are on; a page
    from before the split sends {"waiting", "done"}, where "done" covers chats, Code and images.
    Reminders are on unless switched off: a reminder is the point of setting one."""
    prefs = prefs if isinstance(prefs, dict) else {}
    done = prefs.get("done", True) is not False
    return {k: prefs.get(k, True if k in ON_BY_DEFAULT else done) is not False for k in PUSH_KINDS}


def wants(prefs, kind, tag=None):
    """Whether a device with these prefs wants this push. kind "waiting" or "done"; for "done" the
    item's key (tag, "chat:…", "code:…", "image") says which kind of work finished."""
    if kind == "waiting":
        return prefs.get("waiting", True)
    what = str(tag or "").split(":", 1)[0]
    if what == "reminder":
        return prefs.get("reminder", True)
    if what in PUSH_KINDS[1:]:
        return prefs.get(what, prefs.get("done", True))
    return prefs.get("done", True) and any(prefs.get(k, True) for k in PUSH_KINDS[1:])


class Notifier:
    def __init__(self, data_dir, vapid_path=VAPID_PATH, sender=None):
        self.path = os.path.join(data_dir, "activity.json")
        self.subs_path = os.path.join(data_dir, "push-subs.json")
        self.vapid_path = vapid_path
        self.cond = threading.Condition()
        self.v = 0
        self.items = {}           # owner -> key -> item
        self.subs = {}            # owner -> [subscription records]
        self.presence = {}        # owner -> device -> last active time
        self.code_owners = {}     # Code session id -> owner
        self._vapid = None
        self._save_t = None
        self.sender = sender or self._post
        self.q = queue.Queue()
        self._load()
        self.pool = ThreadPoolExecutor(max_workers=SEND_THREADS, thread_name_prefix="push-send")
        threading.Thread(target=self._worker, daemon=True, name="push").start()

    # -- persistence
    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            # running/waiting states belong to the process that set them; finished ones carry over
            self.items = {o: {k: it for k, it in items.items() if it.get("state") in ("done", "error")}
                          for o, items in (d.get("items") or {}).items()}
            self.code_owners = dict(d.get("code_owners") or {})
        except (OSError, ValueError, AttributeError):
            pass
        try:
            with open(self.subs_path) as f:
                self.subs = json.load(f)
        except (OSError, ValueError):
            pass

    def _write(self, path, obj):
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)

    def _save_soon(self):
        if self._save_t:
            return
        def go():
            self._save_t = None
            with self.cond:
                snap = {"items": json.loads(json.dumps(self.items)), "code_owners": dict(self.code_owners)}
            try:
                self._write(self.path, snap)
            except OSError as e:
                sys.stderr.write(f"notify: could not save activity: {e}\n")
        self._save_t = threading.Timer(1.0, go)
        self._save_t.daemon = True
        self._save_t.start()

    def _save_subs(self):
        try:
            self._write(self.subs_path, self.subs)
        except OSError as e:
            sys.stderr.write(f"notify: could not save subscriptions: {e}\n")

    def vapid(self):
        if self._vapid is None:
            self._vapid = load_vapid(self.vapid_path)
        return self._vapid

    # -- activity
    def _bump(self):
        self.v += 1
        self.cond.notify_all()

    def update(self, owner, key, state, title=None, url=None, body=None, push=None):
        """Sets an item's state. state None removes it. push: "waiting" or "done" sends a notification
        (if the account has devices that want it and isn't using the app right now)."""
        if not owner or not key:
            return
        now = time.time()
        with self.cond:
            items = self.items.setdefault(owner, {})
            if state is None:
                if items.pop(key, None) is not None:
                    self._bump()
                    self._save_soon()
                return
            it = items.get(key) or {"key": key, "kind": key.split(":", 1)[0]}
            changed = it.get("state") != state or (title and it.get("title") != title)
            it.update(state=state, at=int(now * 1000), seen=False if state in ("done", "error", "waiting") else it.get("seen", False))
            if title:
                it["title"] = str(title)[:120]
            if url:
                it["url"] = url
            if body is not None:
                it["body"] = str(body)[:240]
            items[key] = it
            if changed or state in ("done", "error", "waiting"):
                self._bump()
                self._save_soon()
            title_now, url_now = it.get("title") or "Shiel", it.get("url") or "/"
        if push:
            self.push(owner, push, title_now, body or "", url_now, tag=key)

    def clear(self, owner, prefix):
        """Removes every item whose key starts with prefix ("chat:" for all chats): what they were about is gone."""
        with self.cond:
            items = self.items.get(owner) or {}
            gone = [k for k in items if k.startswith(prefix)]
            for k in gone:
                del items[k]
            if gone:
                self._bump()
                self._save_soon()

    def retitle(self, owner, key, title):
        """Renames an item already listed (a session named after its work began). Notifies nobody."""
        with self.cond:
            it = (self.items.get(owner) or {}).get(key)
            if not it or not title or it.get("title") == str(title)[:120]:
                return
            it["title"] = str(title)[:120]
            self._bump()
            self._save_soon()

    def get(self, owner, key):
        with self.cond:
            it = (self.items.get(owner) or {}).get(key)
            return dict(it) if it else None

    def seen(self, owner, key):
        with self.cond:
            it = (self.items.get(owner) or {}).get(key)
            if not it or it.get("seen"):
                return False
            if it.get("state") == "waiting":
                return False      # stays until answered
            it["seen"] = True
            it["seen_at"] = int(time.time() * 1000)
            self._bump()
            self._save_soon()
        return True

    def seen_all(self, owner):
        """Marks every finished item seen at once ("mark all as read"). Waiting items stay
        until answered, as with seen(). Returns how many items were marked."""
        now = int(time.time() * 1000)
        n = 0
        with self.cond:
            for it in (self.items.get(owner) or {}).values():
                if it.get("state") in ("done", "error") and not it.get("seen"):
                    it["seen"] = True
                    it["seen_at"] = now
                    n += 1
            if n:
                self._bump()
                self._save_soon()
        return n

    def snapshot(self, owner):
        now = time.time() * 1000
        with self.cond:
            items = self.items.get(owner) or {}
            for k in [k for k, it in items.items() if it.get("state") in ("done", "error") and
                      now - (it.get("seen_at") if it.get("seen") else it.get("at", 0)) >
                      1000 * (KEEP_SEEN_S if it.get("seen") else KEEP_DONE_S)]:
                del items[k]
            return self.v, [dict(it) for it in items.values()]

    def wait(self, owner, since, timeout=WAIT_S):
        with self.cond:
            if since == self.v:
                self.cond.wait(timeout)
        return self.snapshot(owner)

    def badge(self, owner):
        with self.cond:
            return sum(1 for it in (self.items.get(owner) or {}).values()
                       if it.get("state") == "waiting" or (it.get("state") in ("done", "error") and not it.get("seen")))

    # -- presence
    def present(self, owner, device, active):
        with self.cond:
            d = self.presence.setdefault(owner, {})
            now = time.time()
            if active:
                for k in [k for k, t in d.items() if now - t >= PRESENCE_S]:
                    del d[k]
                d[str(device)[:64]] = now
                while len(d) > MAX_PRESENCE:
                    del d[min(d, key=d.get)]
            else:
                d.pop(str(device)[:64], None)
                if not d:
                    self.presence.pop(owner, None)

    def in_use(self, owner):
        now = time.time()
        with self.cond:
            return any(now - t < PRESENCE_S for t in (self.presence.get(owner) or {}).values())

    # -- accounts
    def move_owner(self, old, new):
        """Gives old's notifications, devices and Code sessions to new (keeping what new has)."""
        with self.cond:
            items = self.items.pop(old, None)
            if items:
                self.items[new] = {**items, **self.items.get(new, {})}
            subs = self.subs.pop(old, None)
            if subs:
                mine = self.subs.get(new, [])
                have = {s["endpoint"] for s in mine}
                self.subs[new] = ([s for s in subs if s["endpoint"] not in have] + mine)[-MAX_SUBS:]
            for sid, who in list(self.code_owners.items()):
                if who == old:
                    self.code_owners[sid] = new
            self.presence.pop(old, None)
            self._save_subs()
        self._save_soon()

    def forget_owner(self, owner):
        with self.cond:
            self.items.pop(owner, None)
            self.subs.pop(owner, None)
            self.presence.pop(owner, None)
            for sid in [s for s, who in self.code_owners.items() if who == owner]:
                del self.code_owners[sid]
            self._save_subs()
        self._save_soon()

    def drop_subscriptions(self, owner, *, keep_session=None, session=None):
        """Stops pushes to devices that were signed out: all of the account's but keep_session's, or
        only session's."""
        with self.cond:
            subs = self.subs.get(owner, [])
            left = [s for s in subs if (s.get("session") != session if session else
                                        bool(keep_session) and s.get("session") == keep_session)]
            if len(left) != len(subs):
                self.subs[owner] = left
                self._save_subs()

    # -- subscriptions
    def subscribe(self, owner, sub, device, prefs, origin, session=None):
        if not isinstance(sub, dict):
            raise ValueError("No subscription.")
        endpoint = sub.get("endpoint")
        keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
        if not isinstance(endpoint, str) or len(endpoint) > 2000 or not push_host_ok(endpoint):
            raise ValueError("This browser's push service isn't supported.")
        try:
            if len(_unb64(keys.get("p256dh", ""))) != 65 or len(_unb64(keys.get("auth", ""))) != 16:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("The subscription's keys are not valid.") from None
        prefs = prefs if isinstance(prefs, dict) else {}
        rec = {"endpoint": endpoint, "p256dh": keys["p256dh"], "auth": keys["auth"],
               "device": str(device or "")[:80], "origin": origin,
               "prefs": push_prefs(prefs),
               "created": int(time.time())}
        if session:
            rec["session"] = session      # the sign-in it came from, so signing that out ends the pushes
        with self.cond:
            subs = [s for s in self.subs.get(owner, []) if s["endpoint"] != endpoint]
            subs.append(rec)
            self.subs[owner] = subs[-MAX_SUBS:]
            # the same endpoint under another account (a shared device that signed in as someone else)
            for o, lst in self.subs.items():
                if o != owner:
                    self.subs[o] = [s for s in lst if s["endpoint"] != endpoint]
            self._save_subs()
        return {"device": rec["device"], "prefs": rec["prefs"]}

    def unsubscribe(self, owner, endpoint):
        with self.cond:
            before = len(self.subs.get(owner, []))
            self.subs[owner] = [s for s in self.subs.get(owner, []) if s["endpoint"] != endpoint]
            if len(self.subs[owner]) != before:
                self._save_subs()
                return True
        return False

    def subscription(self, owner, endpoint):
        with self.cond:
            return next((dict(s) for s in self.subs.get(owner, []) if s["endpoint"] == endpoint), None)

    def devices(self, owner):
        with self.cond:
            return len(self.subs.get(owner, []))

    # -- sending
    def push(self, owner, kind, title, body, url, tag=None, endpoint=None, force=False, presence=True):
        """Queues a notification for the account's devices that want this kind. presence False sends it
        even while the app is in use (a reminder can't wait for the person to look away); force also
        ignores the devices' choices (a test notification)."""
        if not force and presence and self.in_use(owner):
            return 0
        with self.cond:
            targets = [dict(s) for s in self.subs.get(owner, [])
                       if (endpoint is None or s["endpoint"] == endpoint) and (force or wants(s["prefs"], kind, tag))]
        if not targets:
            return 0
        msg = {"title": title, "body": body, "url": url, "tag": tag or kind, "kind": kind, "badge": self.badge(owner)}
        for s in targets:
            self.q.put((owner, s, msg))
        return len(targets)

    def _worker(self):
        while True:
            item = self.q.get()
            self.pool.submit(self._send_one, *item)

    def _send_one(self, owner, s, msg):
        try:
            status = self.sender(s, msg)
        except Exception as e:  # noqa: BLE001  (one device must not stop the others)
            sys.stderr.write(f"notify: push failed: {type(e).__name__}: {e}\n")
            return
        # 404/410: the device unsubscribed or the subscription expired. 401/403: it was made with
        # another VAPID key; the page subscribes again with the current one.
        if status in (401, 403, 404, 410):
            self.unsubscribe(owner, s["endpoint"])
        elif status and status >= 400:
            sys.stderr.write(f"notify: push service answered {status} for {urllib.parse.urlsplit(s['endpoint']).hostname}\n")

    def _post(self, s, msg):
        key, pub = self.vapid()
        body = encrypt(json.dumps(msg, ensure_ascii=False).encode(), s["p256dh"], s["auth"])
        subject = s.get("origin") if str(s.get("origin", "")).startswith("https://") else "mailto:shiel@invalid.example"
        req = urllib.request.Request(s["endpoint"], data=body, method="POST", headers={
            "TTL": "86400", "Urgency": "high", "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "Authorization": f"vapid t={vapid_jwt(key, s['endpoint'], subject)}, k={pub}"})
        try:
            with urllib.request.urlopen(req, timeout=SEND_TIMEOUT_S) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    # -- Code sessions belong to the account that opened them
    def own_code(self, sid, owner):
        if sid and owner and self.code_owners.get(sid) != owner:
            with self.cond:
                self.code_owners[sid] = owner
                if len(self.code_owners) > 2000:
                    for k in list(self.code_owners)[:500]:
                        del self.code_owners[k]
            self._save_soon()

    def code_owner(self, sid):
        return self.code_owners.get(sid)


# ---------------------------------------------------------------- routes
def handle(h, method, path, query, owner, n, read_json):
    """Routes /api/activity*, /api/presence and /api/push/*. Returns True if handled."""
    if not (path.startswith("/api/activity") or path == "/api/presence" or path.startswith("/api/push/")):
        return False

    def body():
        b = read_json()
        if b is not None and not isinstance(b, dict):
            h._json(400, {"error": "Request body must be a JSON object."})
            return None
        return b

    if method == "GET" and path == "/api/activity":
        try:
            since = int((query.get("v") or ["-1"])[0])
        except ValueError:
            since = -1
        v, items = n.wait(owner, since) if since >= 0 else n.snapshot(owner)
        return h._json(200, {"v": v, "items": items, "badge": n.badge(owner)}) or True
    if method == "POST" and path == "/api/activity/seen":
        b = body()
        if b is None:
            return True
        return h._json(200, {"ok": n.seen(owner, str(b.get("key") or ""))}) or True
    if method == "POST" and path == "/api/activity/seen-all":
        return h._json(200, {"ok": n.seen_all(owner)}) or True
    if method == "POST" and path == "/api/presence":
        b = body()
        if b is None:
            return True
        n.present(owner, b.get("device") or "page", bool(b.get("active")))
        return h._json(200, {"ok": True}) or True
    if method == "GET" and path == "/api/push/key":
        try:
            return h._json(200, {"key": n.vapid()[1]}) or True
        except ImportError:
            return h._json(503, {"error": "Notifications need the cryptography package on the server (pip install cryptography)."}) or True
        except OSError:
            return h._json(503, {"error": "The notification key could not be read. Try again."}) or True
    if method == "POST" and path == "/api/push/subscribe":
        b = body()
        if b is None:
            return True
        host = h.headers.get("Host") or ""
        origin = f"https://{host}" if host and not host.startswith(("127.", "localhost")) else None
        try:
            return h._json(200, n.subscribe(owner, b.get("subscription"), b.get("device"), b.get("prefs"), origin,
                                            (getattr(h, "_auth_session", None) or {}).get("id"))) or True
        except ValueError as e:
            return h._json(400, {"error": str(e)}) or True
    if method == "POST" and path == "/api/push/unsubscribe":
        b = body()
        if b is None:
            return True
        return h._json(200, {"ok": n.unsubscribe(owner, str(b.get("endpoint") or ""))}) or True
    if method == "POST" and path == "/api/push/test":
        b = body()
        if b is None:
            return True
        ep = str(b.get("endpoint") or "")
        if not n.subscription(owner, ep):
            return h._json(404, {"error": "This device isn't subscribed. Turn notifications on first."}) or True
        n.push(owner, "test", "Notifications are on", "You'll be notified here when Shiel needs approval or finishes a task.",
               "/#settings", tag="test", endpoint=ep, force=True)
        return h._json(200, {"ok": True}) or True
    return h._json(404, {"error": "Not found."}) or True
