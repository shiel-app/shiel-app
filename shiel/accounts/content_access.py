"""The "Unfiltered content" permission: who may use the Unfiltered profile and adapter, turn the image
content filter or SafeSearch off, and see or download Civitai LoRAs marked NSFW.

Admins always have it. Everyone else needs it granted: users.can_unfiltered in data/auth.db (built-in
sign-in) or "unfiltered_users" in webui.json ("*" or a list of emails; built-in and Cloudflare sign-in).
With sign-in off there is one person and nothing is restricted. Every check is enforced on the server;
saved profiles and settings never override it.

server.py calls configure(); api_proxy.py, which runs apart from it, uses allowed_from_disk().
"""
import json
import os
import sqlite3
from pathlib import Path

import hostos

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HIDDEN_ID, HIDDEN_NAME = "unfiltered", "unfiltered"   # the built-in profile, while it keeps its name

_cfg = None
_check = None


def configure(cfg, check=None):
    """cfg: the live webui.json dict. check(email) -> bool: the role database (built-in sign-in)."""
    global _cfg, _check
    _cfg, _check = cfg, check


def _restricted_mode(cfg):
    mode = str(cfg.get("auth_mode") or "").strip().lower()
    if mode:
        return mode != "local"
    return bool(cfg.get("require_access") or (cfg.get("cf_team_domain") and cfg.get("cf_aud")))


def _listed(value, email):
    if isinstance(value, str):
        return value.strip() == "*"
    if not isinstance(value, list):
        return False
    return any(isinstance(x, str) and x.strip().lower() in ("*", email) for x in value)


def _from_config(email, cfg):
    admins = [a for a in cfg.get("admins") or [] if isinstance(a, str) and a.strip() != "*"]
    return _listed(admins, email) or _listed(cfg.get("unfiltered_users"), email)


def allowed(who):
    """Whether an account (its email or owner key) has the permission. Not configured, or sign-in off: yes."""
    cfg = _cfg
    if cfg is None or not _restricted_mode(cfg):
        return True
    email = str(who or "").strip().lower()
    if not email or email == "local" or email.startswith("kept:"):
        return False
    if _check is not None:
        return bool(_check(email))
    return _from_config(email, cfg)


def allowed_from_disk(email, webui_path=None, data_dir=None):
    """allowed() for a process without the server's state: reads webui.json and the role database.
    Anything unreadable means no."""
    path = webui_path or hostos.env("WEBUI_CONFIG") or hostos.config_path("webui.json")
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            return False
    except FileNotFoundError:
        return True     # no config: the server runs with sign-in off
    except (OSError, ValueError):
        return False
    if not _restricted_mode(cfg):
        return True
    email = str(email or "").strip().lower()
    if not email or email == "local":
        return False
    if str(cfg.get("auth_mode") or "").strip().lower() != "builtin":
        return _from_config(email, cfg)
    data = data_dir or hostos.env("DATA_DIR") or os.path.join(ROOT, "data")
    db_path = Path(os.path.abspath(os.path.expanduser(data)), "auth.db")
    try:
        db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = db.execute("SELECT is_admin, can_unfiltered, disabled FROM users WHERE email=?",
                             (email,)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:   # also a database from before the column: the server adds it when it starts
        return False
    if row is None:
        return _from_config(email, cfg)
    return not row[2] and bool(row[0] or row[1] or _listed(cfg.get("unfiltered_users"), "*"))


# ---------------------------------------------------------------- what a model request may ask for
def unfiltered_name(model):
    """Whether a model name asks for the adapter ("<model>-unfiltered", or "<model>:unfiltered")."""
    m = str(model or "").strip().lower()
    return m.endswith(("-unfiltered", ":unfiltered"))


def base_name(model):
    m = str(model or "")
    return m[:-len("-unfiltered")] if unfiltered_name(m) else m


def adapter_on(lora):
    """Whether a request's "lora" list turns any adapter on. Anything unexpected counts as on."""
    if lora is None:
        return False
    if not isinstance(lora, list):
        return True
    for a in lora:
        try:
            if float(a.get("scale", 1.0)) != 0.0:
                return True
        except (AttributeError, TypeError, ValueError):
            return True
    return False


ADAPTER_OFF = ({"id": 0, "scale": 0.0},)   # llama-server sets every adapter a request doesn't list to 0


def adapter_off():
    return [dict(a) for a in ADAPTER_OFF]


# ---------------------------------------------------------------- saved settings
def _hidden(p):
    return isinstance(p, dict) and p.get("id") == HIDDEN_ID and str(p.get("name") or "").strip().lower() == HIDDEN_NAME


def mask_settings(settings):
    """Settings as an account without the permission sees and uses them: no Unfiltered profile, every
    adapter off, the image filter on. A copy; what is stored stays, so granting brings it back."""
    out = dict(settings or {})
    profiles = out.get("profiles")
    if isinstance(profiles, list):
        kept = [dict(p, lora=0.0) for p in profiles if isinstance(p, dict) and not _hidden(p)]
        if not kept:    # it was the only one: it stays, as a plain profile
            kept = [dict(p, lora=0.0, name="Normal") for p in profiles if isinstance(p, dict)][:1]
        out["profiles"] = kept
    defaults = out.get("defaults")
    if isinstance(defaults, dict):
        defaults = dict(defaults)
        defaults.pop("lora", None)
        ids = [p["id"] for p in out.get("profiles") or [] if isinstance(p, dict) and p.get("id")]
        if ids and defaults.get("profile") not in ids:
            defaults["profile"] = ids[0]
        out["defaults"] = defaults
    if isinstance(out.get("image"), dict):
        out["image"] = dict(out["image"], sfw=True)
    return out


def mask_patch(patch, stored):
    """A settings change from an account without the permission: adapters stay off, the filter stays on,
    and the hidden profile is put back as it was stored."""
    out = dict(patch)
    if isinstance(out.get("profiles"), list):
        sent = [dict(p, lora=0.0) for p in out["profiles"] if isinstance(p, dict) and not _hidden(p)]
        keep = [p for p in (stored or {}).get("profiles") or [] if _hidden(p)
                and all(s.get("id") != HIDDEN_ID for s in sent)]
        out["profiles"] = sent + keep
    if isinstance(out.get("defaults"), dict):
        out["defaults"] = {k: v for k, v in out["defaults"].items() if k != "lora"}
    if isinstance(out.get("image"), dict):
        out["image"] = dict(out["image"], sfw=True)
    return out
