"""Finding Shiel releases on GitHub and comparing versions (`shiel update`, Settings → Data).

Releases are GitHub releases on shiel-app/shiel-app tagged v<VERSION>; tags with a -alpha/-beta/-rc
suffix are pre-releases. Nothing here runs on its own: GitHub is contacted only when the user runs
`shiel update` or presses "Check for updates" in Settings.

Standard library only.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

REPO_OWNER = os.environ.get("SHIEL_REPO_OWNER") or "shiel-app"
REPO_NAME = os.environ.get("SHIEL_REPO_NAME") or "shiel-app"
API = "https://api.github.com"
USER_AGENT = "Shiel-Updater/1.0"

_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def parse_version(v):
    """A sort key for a semantic version ("0.1.0-beta.2", "v1.2.3"), or None when it isn't one.

    Follows semver precedence: a pre-release sorts before its release; pre-release identifiers
    compare left to right, numbers numerically and below words, and a shorter list sorts first
    when it is a prefix of a longer one (1.0.0-alpha < 1.0.0-alpha.1). Build metadata is ignored.
    """
    m = _SEMVER.match(str(v or "").strip())
    if not m:
        return None
    major, minor, patch, pre = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    if not pre:
        return (major, minor, patch, 1, ())
    ids = []
    for part in pre.split("."):
        if not part:
            return None
        ids.append((0, int(part), "") if part.isdigit() else (1, 0, part))
    return (major, minor, patch, 0, tuple(ids))


def is_prerelease(v):
    k = parse_version(v)
    return bool(k) and k[3] == 0


def compare(a, b):
    """-1, 0 or 1 as version a sorts before, with or after b (unparseable versions sort first)."""
    ka, kb = parse_version(a), parse_version(b)
    if ka == kb:
        return 0
    if ka is None:
        return -1
    if kb is None:
        return 1
    return -1 if ka < kb else 1


def tag_for(version):
    v = str(version or "").strip()
    return v if v.startswith("v") else "v" + v


def releases_url(owner=REPO_OWNER, name=REPO_NAME):
    return f"{API}/repos/{owner}/{name}/releases?per_page=20"


def fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_releases(timeout=10, fetch=fetch_json):
    data = fetch(releases_url(), timeout=timeout)
    if not isinstance(data, list):
        raise ValueError("GitHub returned an unexpected answer for the releases list.")
    return data


def candidates(releases, current=None, beta=False):
    """Published releases worth offering, newest first. Pre-releases count only with beta=True or
    when the installed version is itself a pre-release."""
    want_pre = beta or is_prerelease(current)
    out = []
    for r in releases or []:
        if not isinstance(r, dict) or r.get("draft"):
            continue
        tag = r.get("tag_name") or ""
        key = parse_version(tag)
        if key is None:
            continue
        if (r.get("prerelease") or key[3] == 0) and not want_pre:
            continue
        out.append(r)
    out.sort(key=lambda r: parse_version(r["tag_name"]), reverse=True)
    return out


def select_release(releases, current=None, beta=False, version=None):
    """The release to install: the one tagged `version` (any kind, drafts excepted), else the newest
    candidate. None when there is no match."""
    if version:
        want = parse_version(version)
        if want is None:
            raise ValueError(f"{version!r} is not a version like v0.1.0 or v0.1.0-beta.3")
        for r in releases or []:
            if isinstance(r, dict) and not r.get("draft") and parse_version(r.get("tag_name")) == want:
                return r
        return None
    c = candidates(releases, current, beta)
    return c[0] if c else None


def asset_url(release, name):
    for a in (release or {}).get("assets") or []:
        if a.get("name") == name and a.get("browser_download_url"):
            return a["browser_download_url"]
    return None


def installer_url(release, windows=False):
    """The release's own installer (pinned to its tag), else the script from the tagged source."""
    name = "install.ps1" if windows else "install.sh"
    return asset_url(release, name) or \
        f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/{release['tag_name']}/{name}"


def parse_sha256sums(text):
    """{file name: lowercase hex digest} from a `sha256sum` listing ("<hex>  name" or "<hex> *name")."""
    out = {}
    for line in str(text or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and len(parts[0]) == 64:
            out[parts[1].lstrip("*").strip()] = parts[0].lower()
    return out


def verify_sha256(path, sums_text, name):
    """Raise ValueError unless the file at `path` has the digest `sums_text` lists for `name`."""
    import hashlib  # noqa: PLC0415
    want = parse_sha256sums(sums_text).get(name)
    if not want:
        raise ValueError(f"SHA256SUMS.txt has no entry for {name}")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != want:
        raise ValueError(f"{name} does not match the checksum the release publishes")


def version_of(release):
    return str(release.get("tag_name") or "").lstrip("v")


def check(current, beta=False, timeout=5, fetch=fetch_json):
    """{current, latest, url, update_available} for the newest release a user of `current` would get."""
    rel = select_release(fetch_releases(timeout=timeout, fetch=fetch), current, beta)
    if not rel:
        return {"current": current, "latest": None, "url": None, "update_available": False}
    latest = version_of(rel)
    return {"current": current, "latest": latest, "url": rel.get("html_url") or "",
            "update_available": compare(latest, current) > 0}


# Settings → Data's "Check for updates": asked for by the user, at most once an hour per answer.
_CACHE = {"at": 0.0, "for": None, "result": None}
_CACHE_LOCK = threading.Lock()
CACHE_SECONDS = 3600


def check_cached(current, now=None, fetch=fetch_json, timeout=5):
    now = time.time() if now is None else now
    with _CACHE_LOCK:
        if _CACHE["result"] is not None and _CACHE["for"] == current and now - _CACHE["at"] < CACHE_SECONDS:
            return dict(_CACHE["result"])
    try:
        res = check(current, timeout=timeout, fetch=fetch)
    except (OSError, ValueError, urllib.error.URLError) as e:
        return {"current": current, "latest": None, "url": None, "update_available": False,
                "error": f"Couldn't reach GitHub: {getattr(e, 'reason', None) or e}"}
    with _CACHE_LOCK:
        _CACHE.update({"at": now, "for": current, "result": res})
    return dict(res)
