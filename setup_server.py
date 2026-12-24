#!/usr/bin/env python3
"""Localhost HTTP server for Shiel's interactive Setup Wizard.

Standard library only (runs immediately after bootstrap, even before optional packages).
Listens on 127.0.0.1 by default, guards every API route with a one-time session token
transferred into an HttpOnly cookie, serves `static/setup.html` + assets, and streams
live installation progress over Server-Sent Events (`/api/setup/events`).
"""
import argparse
import hmac
import http.cookies
import ipaddress
import json
import math
import mimetypes
import os
import queue
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import hwprobe  # noqa: E402
import filepicker  # noqa: E402
import setup_apply  # noqa: E402
import setup_plan  # noqa: E402



def default_install_dir():
    """Where install.sh / install.ps1 put Shiel by default (mirrors setup.rs::default_install_dir)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "Shiel", "app")
    return os.path.join(os.path.expanduser("~"), ".local", "share", "shiel-app")


def resolve_app_dir(override=None):
    """The real Shiel install dir. The wizard may run from Shiel Desktop's bundled copy (a read-only
    resources folder), so HERE is only the app dir when it is a full checkout."""
    for cand in (override, os.environ.get("SHIEL_APP_DIR")):
        if cand and cand.strip():
            return os.path.abspath(os.path.expanduser(cand.strip()))
    if os.path.isfile(os.path.join(HERE, "server.py")):
        return HERE
    return default_install_dir()


def resolve_static_dir(override=None):
    """static/ next to this file (repo checkout), else $SHIEL_SETUP_STATIC_DIR, else ../static
    (Shiel Desktop bundle layout: <resources>/wizard/setup_server.py + <resources>/static/)."""
    cands = [override, os.environ.get("SHIEL_SETUP_STATIC_DIR"), os.path.join(HERE, "static"),
             os.path.join(os.path.dirname(HERE), "static")]
    for cand in cands:
        if cand and os.path.isfile(os.path.join(cand, "setup.html")):
            return os.path.abspath(cand)
    return os.path.join(HERE, "static")


STATIC_DIR = resolve_static_dir()
COOKIE_NAME = "shiel_setup"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


class SetupState:
    """Holds live probe results, catalog, active InstallJob, and auth token for one setup session."""

    def __init__(self, paths=None, catalog=None, probe_fn=None, token=None, job_factory=None,
                 async_probe=False, bootstrap_script=None, disk_fn=None):
        self.paths = paths or setup_apply.default_paths(app_dir=resolve_app_dir())
        self.catalog = catalog or hwprobe.load_catalog()
        # measure free space where the downloads go, not in the home folder
        disk_path = self.paths.get("models_dir") or self.paths.get("app_dir")
        self.probe_fn = probe_fn or (lambda: hwprobe.probe_machine(self.catalog, disk_path=disk_path))
        # free space changes while the wizard is open (that is what "free up space" asks for), so it is re-read;
        # a test's fake probe keeps its own figure unless it passes disk_fn too
        self.disk_fn = disk_fn or (None if probe_fn else (lambda: hwprobe._disk_free(disk_path)[0]))
        self.token = token or secrets.token_urlsafe(24)
        self.bootstrap_script = bootstrap_script
        self.job_factory = job_factory or self._default_job
        self.lock = threading.Lock()
        self._probe = None
        self._probe_exc = None
        self._probe_ready = threading.Event()
        self.job = None
        self.installing = False  # set while POST /api/setup/install builds its job, so two requests cannot both start one
        if async_probe:
            # Report "ready" before the ~0.3–0.5 s hardware probe finishes; the first
            # /api/setup/state request waits for it.
            threading.Thread(target=self._probe_bg, daemon=True, name="shiel-probe").start()
        else:
            self.probe = self.probe_fn()

    def _probe_bg(self):
        try:
            self._probe = self.probe_fn()
        except Exception as e:  # surfaced to the first caller
            self._probe_exc = e
        self._probe_ready.set()

    @property
    def probe(self):
        self._probe_ready.wait()
        if self._probe_exc is not None:
            self._probe_exc = None
            self.probe = self.probe_fn()
        return self._probe

    @probe.setter
    def probe(self, value):
        self._probe = value
        self._probe_ready.set()

    def _default_job(self, plan, probe):
        app_dir = self.paths["app_dir"]
        runtime = None
        if not setup_apply.runtime_ready(app_dir):
            runtime = {"script": self.bootstrap_script or setup_apply.find_bootstrap_script(app_dir)}
        return setup_apply.InstallJob(plan, probe, self.catalog, paths=self.paths, runtime=runtime)

    def runtime_payload(self):
        app_dir = self.paths["app_dir"]
        return {
            "app_dir": app_dir,
            "ready": setup_apply.runtime_ready(app_dir),
            "bootstrapping": setup_apply.bootstrap_in_progress(app_dir),
            "status": setup_apply.read_bootstrap_status(app_dir),
        }

    def recheck(self):
        p = self.probe_fn()
        with self.lock:
            self.probe = p
        return p

    def refresh_disk(self):
        """The probe with the free disk space as it is now."""
        probe = self.probe
        disk_fn = getattr(self, "disk_fn", None)
        if disk_fn and probe:
            probe["disk"] = disk_fn()
            for row in probe.get("facts") or []:   # "412 GB on Macintosh HD": the hardware list shows it too
                if row[0] == "Free disk":
                    row[1] = f"{hwprobe._fmt_disk(probe['disk'])} on {str(row[1]).partition(' on ')[2]}"
        return probe

    def draft_path(self):
        return os.path.join(self.paths["config_dir"], "setup-draft.json")

    def load_draft(self):
        try:
            with open(self.draft_path(), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    # Fields that hold secrets: never written to the draft, so the user types them again when resuming.
    DRAFT_SECRET_KEYS = ("serverKey", "hfToken", "claudeApiKey", "braveKey")

    def save_draft(self, choices):
        """Save the wizard's answers for resuming, minus API keys and tokens, in an owner-only file."""
        cfg = self.paths["config_dir"]
        os.makedirs(cfg, exist_ok=True)
        if sys.platform != "win32":
            try:
                os.chmod(cfg, 0o700)
            except OSError:
                pass
        safe = {k: v for k, v in choices.items() if k not in self.DRAFT_SECRET_KEYS} if isinstance(choices, dict) else choices
        setup_apply._write_secret_file(self.draft_path(), json.dumps(safe, indent=2) + "\n")

    def discard_draft(self):
        try:
            os.remove(self.draft_path())
        except OSError:
            pass

    def state_payload(self):
        probe = self.refresh_disk()  # may wait for the background probe; never under self.lock
        with self.lock:
            job = self.job
        snap = job.snapshot() if job else None
        if snap and snap["done"] and not snap["running"] and not snap["failed"]:
            self.discard_draft()  # the install finished; the draft is no longer needed
        express = setup_plan.express_choices(probe, self.catalog, use_ollama=False)
        # Running setup again keeps who can use Shiel unless the user picks another option
        current = setup_apply.current_access(self.paths["config_dir"])
        kept = {"access": "keep"} if current else {}
        express = dict(express, **kept)
        express_plan = setup_plan.build_plan(probe, express, self.catalog)
        express_ollama = None
        if probe.get("ollamaTags"):
            eo = dict(setup_plan.express_choices(probe, self.catalog, use_ollama=True), **kept)
            express_ollama = {
                "choices": eo,
                "plan": setup_plan.build_plan(probe, eo, self.catalog),
            }
        express_tiers = []
        for t in setup_plan.express_tiers(probe, self.catalog):
            t = dict(t, choices=dict(t["choices"], **kept))
            tier_plan = express_plan if t["choices"] == express else setup_plan.build_plan(probe, t["choices"], self.catalog)
            express_tiers.append(dict(t, plan=tier_plan, gb=tier_plan["total_gb"]))
        return {
            "live": True,
            "probe": probe,
            "currentAccess": current,
            "catalog": self.catalog,
            "express": {"choices": express, "plan": express_plan},
            "expressTiers": express_tiers,
            "expressOllama": express_ollama,
            "draft": self.load_draft(),
            "install": snap,
            "runtime": self.runtime_payload(),
        }


def run_connectivity_test(kind, body, catalog):
    """Run one of the setup wizard's real Check / Test buttons."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    if kind == "server":
        url = str(body.get("url") or "").strip().rstrip("/")
        key = str(body.get("key") or "").strip()
        if not url.startswith(("http://", "https://")):
            return {"ok": False, "message": "Address must start with http:// or https://."}
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            req = urllib.request.Request(url + "/v1/models", headers=headers)
            with opener.open(req, timeout=5) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            models = [m["id"] for m in (data.get("data") or []) if isinstance(m, dict) and isinstance(m.get("id"), str)]
            if models:
                shown = ", ".join(models[:3]) + ("…" if len(models) > 3 else "")
                return {"ok": True, "models": models, "message": f"Answered with {len(models)} model{'s' if len(models) != 1 else ''}: {shown}"}
            return {"ok": True, "models": [], "message": "Server answered on /v1/models."}
        except Exception as e:
            return {"ok": False, "message": f"Could not connect: {e}"}

    if kind == "cloudflare":
        domain = str(body.get("domain") or "").strip().removeprefix("https://").removeprefix("http://").strip("/")
        aud = str(body.get("aud") or "").strip()
        if not domain or "." not in domain:
            return {"ok": False, "message": "Enter your Cloudflare team domain (e.g. yourteam.cloudflareaccess.com)."}
        if len(aud) < 16:
            return {"ok": False, "message": "AUD tag looks too short."}
        try:
            req = urllib.request.Request(f"https://{domain}/cdn-cgi/access/certs", headers={"User-Agent": "Shiel-Setup/1.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            if isinstance(data.get("keys"), list) and data["keys"]:
                return {"ok": True, "message": "Cloudflare Access keys verified for this team domain."}
            return {"ok": False, "message": "Cloudflare answered, but no signing keys were returned."}
        except Exception as e:
            return {"ok": False, "message": f"Could not reach Cloudflare Access: {e}"}

    if kind == "comfy_url":
        url = str(body.get("url") or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            return {"ok": False, "message": "Address must start with http:// or https://."}
        try:
            with opener.open(url + "/system_stats", timeout=4) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            ver = (data.get("system") or {}).get("comfyui_version") or ""
            devs = data.get("devices") or []
            gpu = devs[0].get("name", "") if devs and isinstance(devs[0], dict) else ""
            parts = [p for p in (f"ComfyUI {ver}".strip(), gpu) if p]
            return {"ok": True, "message": ", ".join(parts) or "ComfyUI answered."}
        except Exception as e:
            return {"ok": False, "message": f"Could not reach ComfyUI: {e}"}

    if kind == "comfy_dir":
        raw = str(body.get("dir") or "").strip()
        path = os.path.expanduser(raw)
        if not os.path.isfile(os.path.join(path, "main.py")) or not os.path.isdir(os.path.join(path, "comfy")):
            return {"ok": False, "message": "Folder does not look like ComfyUI (missing main.py or comfy/)."}
        ckpts = []
        cdir = os.path.join(path, "models", "checkpoints")
        if os.path.isdir(cdir):
            ckpts = [f for f in os.listdir(cdir) if f.endswith((".safetensors", ".ckpt"))]
        has_venv = any(os.path.isfile(os.path.join(path, r)) for r in ("venv/bin/python", ".venv/bin/python", "venv/Scripts/python.exe"))
        bits = ["ComfyUI folder found"]
        if has_venv:
            bits.append("with its Python venv")
        bits.append(f"{len(ckpts)} checkpoint{'s' if len(ckpts) != 1 else ''}")
        return {"ok": True, "message": ", ".join(bits)}

    if kind == "dt_path":
        raw = str(body.get("path") or "").strip()
        path = os.path.expanduser(raw)
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            return {"ok": False, "message": "File not found or not executable."}
        try:
            p = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=4)
            ver = hwprobe.parse_drawthings_version(p.stdout + p.stderr)
            return {"ok": True, "version": ver, "message": f"draw-things-cli {ver or 'ready'}"}
        except (OSError, subprocess.SubprocessError) as e:
            return {"ok": False, "message": f"Could not run draw-things-cli: {e}"}

    if kind == "hf_repo":
        repo = str(body.get("repo") or "").strip()
        token = str(body.get("token") or "").strip()
        if "/" not in repo:
            return {"ok": False, "message": "Enter a Hugging Face repo like owner/model-gguf."}
        try:
            info = setup_apply.list_hf_repo_quants(repo, catalog, token=token)
            if not info["quants"]:
                return {"ok": False, "message": "No GGUF files found in that repository."}
            return {"ok": True, **info, "message": f"Found {len(info['quants'])} quantization(s) in {info['repo']}"}
        except Exception as e:
            return {"ok": False, "message": f"Could not inspect repository: {e}"}

    return {"ok": False, "message": f"Unknown test kind: {kind}"}


def make_handler(state):
    class SetupHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass  # keep terminal clean for beginners

        def _send(self, status, body=b"", ctype="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status, obj, extra=None):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send(status, data, "application/json", {"Cache-Control": "no-store", **(extra or {})})

        def _read_json(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > 2 * 1024 * 1024:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {}

        def _browse_ready(self):
            peer = self.client_address[0] if getattr(self, "client_address", None) else ""
            try:
                local = ipaddress.ip_address(peer.split("%")[0]).is_loopback
            except ValueError:
                local = False
            proxied = any(self.headers.get(h) for h in ("Cf-Connecting-Ip", "X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "X-Real-Ip"))
            return local and not proxied and filepicker.available()

        def _authed(self):
            hdr = self.headers.get("X-Setup-Token", "")
            if hdr and hmac.compare_digest(hdr, state.token):
                return True
            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                c = http.cookies.SimpleCookie()
                try:
                    c.load(raw_cookie)
                except http.cookies.CookieError:
                    return False
                if COOKIE_NAME in c and hmac.compare_digest(c[COOKIE_NAME].value, state.token):
                    return True
            return False

        def _serve_static(self, rel):
            rel = rel.lstrip("/")
            full = os.path.realpath(os.path.join(STATIC_DIR, rel))
            root = os.path.realpath(STATIC_DIR)
            if not (full == root or full.startswith(root + os.sep)) or not os.path.isfile(full):
                self._send(404, b"Not found\n", "text/plain")
                return
            ctype, _ = mimetypes.guess_type(full)
            if full.endswith(".svg"):
                ctype = "image/svg+xml"
            elif full.endswith(".js"):
                ctype = "application/javascript; charset=utf-8"
            elif full.endswith(".css"):
                ctype = "text/css; charset=utf-8"
            elif full.endswith(".html"):
                ctype = "text/html; charset=utf-8"
            elif full.endswith(".woff2"):
                ctype = "font/woff2"
            with open(full, "rb") as f:
                data = f.read()
            self._send(200, data, ctype or "application/octet-stream", {"Cache-Control": "no-cache"})

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            qs = urllib.parse.parse_qs(u.query)

            # One-time token handoff into HttpOnly cookie
            if path in ("/", "/setup", "/setup.html"):
                tok = (qs.get("t") or [""])[0]
                if tok and hmac.compare_digest(tok, state.token):
                    self.send_response(302)
                    self.send_header("Location", "/setup")
                    self.send_header("Set-Cookie", f"{COOKIE_NAME}={state.token}; HttpOnly; SameSite=Lax; Path=/")
                    self.send_header("Content-Length", "0")
                    for k, v in SECURITY_HEADERS.items():
                        self.send_header(k, v)
                    self.end_headers()
                    return
                if not self._authed():
                    self._send(403, b"Open the Shiel setup link shown in your terminal (it includes a one-time token).\n", "text/plain")
                    return
                self._serve_static("setup.html")
                return

            if path == "/api/setup/browse":
                if not self._authed():
                    self._json(403, {"error": "Missing setup session token."})
                    return
                self._json(200, {"available": self._browse_ready()})
                return

            if path == "/api/setup/state":
                if not self._authed():
                    self._json(403, {"error": "Missing setup session token."})
                    return
                self._json(200, state.state_payload())
                return

            if path == "/api/setup/events":
                if not self._authed():
                    self._json(403, {"error": "Missing setup session token."})
                    return
                self._sse_events()
                return

            # Static assets needed by setup.html
            self._serve_static(path)

        def do_POST(self):
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            if not self._authed():
                self._json(403, {"error": "Missing setup session token."})
                return
            body = self._read_json()

            if path == "/api/setup/browse":
                # The chooser opens on this computer, so only a browser on it may ask for it.
                if not self._browse_ready():
                    self._json(403, {"error": "The file chooser is only available from this computer. Type the path instead."})
                    return
                try:
                    picked = filepicker.pick(body.get("kind") or "folder", body.get("title"), body.get("start"))
                except filepicker.PickerBusy as exc:
                    self._json(409, {"error": str(exc)})
                    return
                except filepicker.PickerError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, {"path": picked})
                return

            if path == "/api/setup/recheck":
                state.recheck()
                self._json(200, state.state_payload())
                return

            if path == "/api/setup/test":
                res = run_connectivity_test(str(body.get("kind") or ""), body, state.catalog)
                self._json(200, res)
                return

            if path == "/api/setup/plan":
                choices = body.get("choices") if isinstance(body.get("choices"), dict) else body
                probe = state.probe
                err = setup_plan.validate_choices(probe, choices, state.catalog)
                plan = setup_plan.build_plan(probe, choices, state.catalog)
                self._json(200, {"plan": plan, "error": err})
                return

            if path == "/api/setup/draft":
                choices = body.get("choices") if isinstance(body.get("choices"), dict) else body
                state.save_draft(choices)
                self._json(200, {"ok": True})
                return

            if path == "/api/setup/install":
                choices = body.get("choices") if isinstance(body.get("choices"), dict) else body
                probe = state.probe
                with state.lock:
                    if state.installing or (state.job and state.job.snapshot()["running"]):
                        self._json(409, {"error": "An install is already running.",
                                         "snapshot": state.job.snapshot() if state.job else None})
                        return
                    state.installing = True  # reserve the slot until the job is stored or setup fails
                try:
                    err = setup_plan.validate_choices(probe, choices, state.catalog)
                    if err:
                        self._json(400, {"error": err})
                        return
                    plan = setup_plan.build_plan(probe, choices, state.catalog)
                    if not plan["disk_ok"]:   # read the free space again: the user may just have made room
                        probe = state.refresh_disk()
                        plan = setup_plan.build_plan(probe, choices, state.catalog)
                    if not plan["disk_ok"]:
                        # build_plan keeps 5 GB spare, so the free space needed is the download plus that
                        need_gb = math.ceil(float(plan.get("total_gb") or 0.0) + 5.0)
                        free_gb = float(plan.get("disk_gb") or 0.0)
                        short = max(1, math.ceil(need_gb - free_gb))
                        self._json(400, {
                            "error": (f"Shiel needs about {need_gb} GB of free space and this computer has "
                                      f"{free_gb:.0f} GB. Free up about {short} GB, then try again."),
                            "code": "disk", "needGb": need_gb, "freeGb": round(free_gb, 1),
                        })
                        return
                    state.save_draft(choices)
                    job = state.job_factory(plan, probe)
                    with state.lock:
                        state.job = job
                    job.start()
                    self._json(200, {"ok": True, "snapshot": job.snapshot()})
                    return
                finally:
                    with state.lock:
                        state.installing = False

            if path == "/api/setup/retry":
                try:
                    idx = int(body.get("index", 0))
                except (TypeError, ValueError):
                    self._json(400, {"error": "The step number is not valid."})
                    return
                with state.lock:
                    job = state.job
                if not job:
                    self._json(404, {"error": "No install job to retry."})
                    return
                if not job.retry(idx):
                    self._json(409, {"error": "Could not retry right now.", "snapshot": job.snapshot()})
                    return
                self._json(200, {"ok": True, "snapshot": job.snapshot()})
                return

            if path == "/api/setup/shutdown":
                self._json(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            self._json(404, {"error": "Unknown route."})

        def _sse_events(self):
            with state.lock:
                job = state.job
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-transform")
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()

            if not job:
                self.wfile.write(b"data: {\"type\":\"idle\"}\n\n")
                self.wfile.flush()
                self.close_connection = True
                return

            q = job.subscribe()
            try:
                snap = job.snapshot()
                self.wfile.write(f"data: {json.dumps({'type': 'snapshot', 'snapshot': snap})}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        if ev.get("type") == "snapshot" and not ev["snapshot"].get("running"):
                            break
                    except queue.Empty:
                        if not job.snapshot().get("running"):
                            break
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            finally:
                job.unsubscribe(q)
                self.close_connection = True

    return SetupHandler


class SetupServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn() (reverse DNS) only to fill in
        # server_name, which we never use. On Macs with slow/broken DNS (and GitHub's macOS
        # runners) that lookup blocked startup for 30 s+.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def start_server(listen="127.0.0.1", port=8099, state=None):
    st = state or SetupState()
    handler = make_handler(st)
    try:
        srv = SetupServer((listen, port), handler)
    except OSError:
        srv = SetupServer((listen, 0), handler)
    return srv, st


def main(argv=None):
    ap = argparse.ArgumentParser(description="Shiel interactive setup wizard")
    ap.add_argument("--listen", default="127.0.0.1", help="Bind address (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8099, help="Port (default 8099, auto-fallback if busy)")
    ap.add_argument("--open", action="store_true", help="Open the setup wizard in your default browser")
    ap.add_argument("--json-ready", action="store_true", help="Print a single JSON ready line to stdout (for Tauri)")
    ap.add_argument("--exit-with-parent", action="store_true",
                    help="Exit when stdin reaches EOF (the launching app closed its pipe or died)")
    ap.add_argument("--config-dir", default=None, help="Override config directory")
    ap.add_argument("--app-dir", default=None,
                    help="Shiel install dir (default: $SHIEL_APP_DIR, this checkout, or the standard per-user dir)")
    ap.add_argument("--static-dir", default=None, help="Directory holding setup.html (default: auto-detect)")
    ap.add_argument("--bootstrap-script", default=None, help="install.sh / install.ps1 used by 'Prepare Shiel runtime'")
    args = ap.parse_args(argv)

    global STATIC_DIR
    STATIC_DIR = resolve_static_dir(args.static_dir)
    paths = setup_apply.default_paths(app_dir=resolve_app_dir(args.app_dir), config_dir=args.config_dir)
    state = SetupState(paths=paths, async_probe=True, bootstrap_script=args.bootstrap_script)
    srv, state = start_server(args.listen, args.port, state=state)
    actual_port = srv.server_address[1]
    host_display = "127.0.0.1" if args.listen in ("127.0.0.1", "0.0.0.0", "") else args.listen
    url = f"http://{host_display}:{actual_port}/setup?t={state.token}"

    if args.exit_with_parent:
        def _watch_parent():
            try:
                while sys.stdin.buffer.read(4096):
                    pass
            except (OSError, ValueError):
                pass
            os._exit(0)
        threading.Thread(target=_watch_parent, name="parent-watch", daemon=True).start()

    if args.json_ready:
        print(json.dumps({"ready": True, "url": url, "port": actual_port, "token": state.token,
                          "app_dir": state.paths["app_dir"]}), flush=True)
    else:
        print("", flush=True)
        print("  Shiel Setup Wizard is ready.", flush=True)
        print(f"  Open: {url}", flush=True)
        if args.listen == "0.0.0.0":
            print(f"  (From another machine on your network: http://{state.probe.get('ip', 'THIS-IP')}:{actual_port}/setup?t={state.token})", flush=True)
        print("  Press Ctrl+C here when you're finished.", flush=True)
        print("", flush=True)

    if args.open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nSetup wizard closed.", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
