"""OAuth for remote MCP servers, as the MCP authorization spec describes it.

discover(server_url, www_authenticate)  -> resource + authorization-server metadata
register(meta, redirect_uri)           -> a client (dynamic client registration, RFC 7591)
start(...)                             -> the authorize URL (PKCE S256, state, resource indicator)
exchange(...) / refresh(...)           -> tokens {"access_token", "refresh_token", "expires_at", ...}

Every address comes from the server or its metadata, so all requests go through fetch_url's opener,
which only connects to public addresses (admins may allow private ones).
"""
import base64
import hashlib
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from shiel.chat import tools

UA = "shiel-mcp/1.0"
CLIENT_NAME = "Shiel"
_PLAIN = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class OAuthError(Exception):
    pass


class OAuthTransient(OAuthError):
    """The sign-in server couldn't be reached or answered 5xx/429: the login itself is still good, so retry later."""


def _opener(allow_private):
    return _PLAIN if allow_private else tools._OPENER


def _get_json(url, allow_private=False):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA,
                                               "MCP-Protocol-Version": "2025-06-18"})
    try:
        with _opener(allow_private).open(req, timeout=15) as r:
            return json.loads(r.read(1024 * 1024) or b"null")
    except (urllib.error.URLError, tools.ToolError, ValueError, OSError):
        return None


def _post_form(url, form, auth=None, allow_private=False):
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "User-Agent": UA}
    if auth:
        headers["Authorization"] = "Basic " + base64.b64encode(
            f"{urllib.parse.quote(auth[0])}:{urllib.parse.quote(auth[1])}".encode()).decode()
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), headers=headers, method="POST")
    try:
        with _opener(allow_private).open(req, timeout=20) as r:
            return json.loads(r.read(1024 * 1024) or b"null")
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read(4000) or b"null") or {}
        except ValueError:
            d = {}
        msg = str(d.get("error_description") or d.get("error") or f"the sign-in server answered {e.code}")
        raise (OAuthTransient if e.code >= 500 or e.code == 429 else OAuthError)(msg)
    except (urllib.error.URLError, OSError) as e:
        raise OAuthTransient(f"couldn't reach the sign-in server ({type(e).__name__})")
    except (tools.ToolError, ValueError) as e:
        raise OAuthError(f"couldn't reach the sign-in server ({type(e).__name__})")


def _www_param(www, name):
    m = re.search(name + r'="([^"]*)"', www or "") or re.search(name + r"=([^\s,]+)", www or "")
    return m.group(1) if m else None


def _well_known(base, suffix, path):
    """RFC 8414 / 9728 style: the well-known name goes between host and path."""
    p = urllib.parse.urlsplit(base)
    path = path.rstrip("/") if path and path != "/" else ""
    return f"{p.scheme}://{p.netloc}/.well-known/{suffix}{path}"


def discover(server_url, www="", allow_private=False):
    p = urllib.parse.urlsplit(server_url)
    resource_meta = None
    rm_url = _www_param(www, "resource_metadata")
    candidates = ([rm_url] if rm_url else []) + [_well_known(server_url, "oauth-protected-resource", p.path),
                                                  _well_known(server_url, "oauth-protected-resource", "")]
    for u in candidates:
        if not u or urllib.parse.urlsplit(u).scheme != "https" and not allow_private:
            continue
        d = _get_json(u, allow_private)
        if isinstance(d, dict) and d.get("authorization_servers"):
            resource_meta = d
            break
    if resource_meta:
        issuer = str(resource_meta["authorization_servers"][0])
        resource = str(resource_meta.get("resource") or server_url)
    else:   # servers from before protected-resource metadata: the server's origin is the issuer
        issuer = f"{p.scheme}://{p.netloc}"
        resource = server_url
    ip = urllib.parse.urlsplit(issuer)
    meta = None
    for u in (_well_known(issuer, "oauth-authorization-server", ip.path),
              _well_known(issuer, "openid-configuration", ip.path),
              issuer.rstrip("/") + "/.well-known/openid-configuration"):
        d = _get_json(u, allow_private)
        if isinstance(d, dict) and d.get("authorization_endpoint") and d.get("token_endpoint"):
            meta = d
            break
    if not meta:
        if resource_meta:
            raise OAuthError("the server's sign-in service doesn't publish its settings")
        base = issuer.rstrip("/")
        meta = {"authorization_endpoint": base + "/authorize", "token_endpoint": base + "/token",
                "registration_endpoint": base + "/register"}
    scope = _www_param(www, "scope")
    if not scope and resource_meta and resource_meta.get("scopes_supported"):
        scope = " ".join(str(s) for s in resource_meta["scopes_supported"])
    for k in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        v = meta.get(k)
        if v and urllib.parse.urlsplit(str(v)).scheme not in (("https", "http") if allow_private else ("https",)):
            raise OAuthError("the sign-in service uses an address that isn't https")
    return {"issuer": issuer, "resource": resource, "scope": scope,
            "authorization_endpoint": meta["authorization_endpoint"], "token_endpoint": meta["token_endpoint"],
            "registration_endpoint": meta.get("registration_endpoint"),
            "auth_methods": meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]}


def register(meta, redirect_uri, allow_private=False):
    ep = meta.get("registration_endpoint")
    if not ep:
        raise OAuthError("this server doesn't let apps register themselves; add an access token instead")
    body = {"client_name": CLIENT_NAME, "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none"}
    if meta.get("scope"):
        body["scope"] = meta["scope"]
    req = urllib.request.Request(ep, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": UA})
    try:
        with _opener(allow_private).open(req, timeout=20) as r:
            d = json.loads(r.read(1024 * 1024) or b"null")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read(4000) or b"null") or {}
        except ValueError:
            err = {}
        raise OAuthError("registration was refused: " + str(err.get("error_description") or err.get("error") or e.code))
    except (urllib.error.URLError, tools.ToolError, ValueError, OSError) as e:
        raise OAuthError(f"couldn't register with the sign-in server ({type(e).__name__})")
    if not isinstance(d, dict) or not d.get("client_id"):
        raise OAuthError("the sign-in server didn't return a client id")
    return {"client_id": d["client_id"], "client_secret": d.get("client_secret"),
            "auth_method": d.get("token_endpoint_auth_method") or ("client_secret_basic" if d.get("client_secret") else "none"),
            "redirect_uri": redirect_uri}


def start(meta, client, state):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": client["redirect_uri"],
         "code_challenge": challenge, "code_challenge_method": "S256", "state": state, "resource": meta["resource"]}
    if meta.get("scope"):
        q["scope"] = meta["scope"]
    ep = meta["authorization_endpoint"]
    return ep + ("&" if "?" in ep else "?") + urllib.parse.urlencode(q), verifier


def _token(meta, client, form, allow_private):
    form = {**form, "client_id": client["client_id"], "resource": meta["resource"]}
    auth = None
    if client.get("client_secret"):
        if client.get("auth_method") == "client_secret_post":
            form["client_secret"] = client["client_secret"]
        else:
            auth = (client["client_id"], client["client_secret"])
    d = _post_form(meta["token_endpoint"], form, auth, allow_private)
    if not isinstance(d, dict) or not d.get("access_token"):
        raise OAuthError("the sign-in server didn't return a token")
    out = {"access_token": d["access_token"], "token_type": d.get("token_type") or "Bearer",
           "refresh_token": d.get("refresh_token") or form.get("refresh_token"), "scope": d.get("scope")}
    try:
        out["expires_at"] = time.time() + float(d["expires_in"]) - 30 if d.get("expires_in") else None
    except (TypeError, ValueError):
        out["expires_at"] = None
    return out


def exchange(meta, client, code, verifier, allow_private=False):
    return _token(meta, client, {"grant_type": "authorization_code", "code": code,
                                 "redirect_uri": client["redirect_uri"], "code_verifier": verifier}, allow_private)


def refresh(meta, client, tokens, allow_private=False):
    if not tokens.get("refresh_token"):
        raise OAuthError("sign in again")
    return _token(meta, client, {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
                  allow_private)
