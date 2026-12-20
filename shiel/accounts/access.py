"""Who is "local", and when Code and Admin need a fresh second factor.

A request is local only when it plainly comes from someone at this computer: the TCP peer is
loopback, no proxy or tunnel header is present, and the Host is a loopback name. Everything else is
remote, including a same-machine cloudflared or Tailscale proxy (its peer is loopback, but it adds
headers). The answer is computed per request and never stored on a session, so a cookie made on
loopback and replayed from outside is judged remote.

The re-authentication gate (see docs/superpowers/specs/2026-12-10-security-threat-model-design.md):
for remote requests, routes that can run commands or write files (class "code": /api/code/*;
class "admin": /api/admin, /api/auth/admin, model engine edits, stdio connector changes) answer
403 {"error": "reauth_required" | "enroll_required", ...} until the session has a fresh step-up.
403 (not 401) because the web app and the desktop gateway treat every 401 as "signed out".

webui.json keys (all optional):
  "behind_proxy":         false  true: no request counts as local (set it when a same-host reverse proxy
                                 forwards to Shiel without X-Forwarded-For); setup then needs the token
  "code_reauth":          "remote" (default) | "always" (loopback too) | "off"
  "require_2fa":          "privileged" (default: admins and Code users) | "all" | "off"
  "code_reauth_idle_min": 15     Code routes: minutes since the last gated request
  "code_reauth_max_h":    12     hours since the last strong sign-in or step-up
  "cf_code_max_age_h":    0      cloudflare mode: Code/Admin need an Access sign-in newer than this (0 = off)

Standard library only.
"""
import ipaddress
import time

PROXY_HEADERS = (
    "Cf-Connecting-Ip", "Cf-Ray", "Cf-Visitor", "Cf-Ipcountry", "Cf-Access-Jwt-Assertion",
    "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Server", "Forwarded",
    "X-Real-Ip", "Via", "Tailscale-User-Login", "Tailscale-User-Name",
)
LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")
FRESH_S = 300            # "fresh" for sensitive actions (password change, turning 2FA off, sandbox off)
SEEN_WRITE_S = 30        # how often the idle timestamp is written


def peer_is_loopback(addr):
    a = str(addr or "").strip().strip("[]")
    if a.lower().startswith("::ffff:"):
        a = a[7:]
    try:
        return ipaddress.ip_address(a).is_loopback
    except ValueError:
        return False


def host_is_loopback(host):
    """True for localhost, 127.x, ::1 and *.localhost, with or without a port. A missing Host is not."""
    h = str(host or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):
        name = h[1:].split("]", 1)[0]
    elif h.count(":") == 1:
        name = h.rsplit(":", 1)[0]
    else:
        name = h
    if name in LOOPBACK_NAMES or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def headers_are_local(headers):
    return not any(headers.get(hd) for hd in PROXY_HEADERS)


def request_is_local(h, cfg=None):
    """True only for a direct request from this computer (rules above). h: the request handler.
    cfg: webui.json; "behind_proxy": true makes every request remote, for a same-host reverse proxy
    that rewrites Host and adds no forwarding header (a stock nginx proxy_pass to 127.0.0.1)."""
    if cfg and cfg.get("behind_proxy") is True:
        return False
    peer = (getattr(h, "client_address", None) or ("",))[0]
    return peer_is_loopback(peer) and headers_are_local(h.headers) and host_is_loopback(h.headers.get("Host"))


def _num(v, default, lo, hi):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def policy(cfg):
    cfg = cfg or {}
    reauth = str(cfg.get("code_reauth") or "remote").strip().lower()
    req = str(cfg.get("require_2fa") or "privileged").strip().lower()
    return {
        "reauth": reauth if reauth in ("remote", "always", "off") else "remote",
        "require_2fa": req if req in ("privileged", "all", "off") else "privileged",
        "idle_s": _num(cfg.get("code_reauth_idle_min"), 15, 1, 1440) * 60,
        "max_s": _num(cfg.get("code_reauth_max_h"), 12, 0.25, 168) * 3600,
        "cf_max_s": _num(cfg.get("cf_code_max_age_h"), 0, 0, 720) * 3600,
    }


def gate_applies(pol, local):
    return pol["reauth"] == "always" or (pol["reauth"] == "remote" and not local)


def required_for(pol, user):
    """True when this account must have two-step sign-in (as seen from outside this computer)."""
    if pol["require_2fa"] == "off" or not user:
        return False
    if pol["require_2fa"] == "all":
        return True
    return bool(user.get("is_admin") or user.get("can_code"))


def route_class(method, path, query=None):
    """"code", "admin" or None for the routes behind the gate (connector changes are decided by the caller)."""
    if path.startswith("/api/code/"):
        return "code"
    if method == "GET" and path == "/api/search" and ((query or {}).get("scope") or [""])[0] == "code":
        return "code"
    if path.startswith(("/api/admin/", "/api/auth/admin/")):
        return "admin"
    if method != "GET" and (path.startswith("/api/models") or path.startswith("/api/runtime/models")):
        return "admin"
    return None


def is_connector_change(method, path):
    """Adding, editing or reconnecting a connector server or plugin: for a stdio server that runs a command."""
    return method != "GET" and (path.startswith("/api/connectors/servers") or path.startswith("/api/connectors/plugins"))


def methods_for(has_totp, has_password):
    out = []
    if has_totp:
        out.append("totp")
    elif has_password:
        out.append("password")
    return out


def check(klass, pol, *, has_totp, required, stepup_at, stepup_seen, now=None):
    """None when allowed, else "enroll_required" or "reauth_required"."""
    now = time.time() if now is None else now
    if required and not has_totp:
        return "enroll_required"
    if stepup_at is None or now - stepup_at > pol["max_s"]:
        return "reauth_required"
    if klass == "code" and now - (stepup_seen or stepup_at) > pol["idle_s"]:
        return "reauth_required"
    return None


def check_cloudflare(pol, claims, now=None):
    """Optional: Access sign-in older than cf_code_max_age_h needs a new Access login."""
    if not pol["cf_max_s"]:
        return None
    now = time.time() if now is None else now
    try:
        iat = float((claims or {}).get("iat"))
    except (TypeError, ValueError):
        return "reauth_required"
    return "reauth_required" if now - iat > pol["cf_max_s"] else None


def payload(code, methods=(), message=None):
    msg = message or ("Set up two-step sign-in to use this from here." if code == "enroll_required"
                      else "Confirm it's you to use this from here.")
    return {"error": code, "message": msg, "methods": list(methods), "enroll": code == "enroll_required"}
