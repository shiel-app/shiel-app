"""Tests for multi-model awareness and zero-breakage session model switching across Code mode."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: scratch config dir, never ~/.config/shiel)
import hostos  # noqa: E402
from shiel.accounts import api_keys  # noqa: E402
from shiel.chat import store  # noqa: E402
from shiel.code import code_acp  # noqa: E402
from shiel.code import code_agents  # noqa: E402
from shiel.code import code_bridge as cb  # noqa: E402
from shiel.code import code_sandbox  # noqa: E402
from shiel.code import code_subagents as cs  # noqa: E402
from shiel.code import codemode  # noqa: E402

FAKE_ACP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "fake_acp_agent.py")


def wait_for(pred, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class FakeHandler:
    def __init__(self):
        self.status = None
        self.body = None

    def _json(self, status, obj):
        self.status, self.body = status, obj


def run(method, path, query=None, body=None, email="me@x.com"):
    h = FakeHandler()
    handled = codemode.handle(h, method, path, query or {}, email, store.owner_key(email), lambda: body)
    return handled, h


class SubagentProbeAndRolesTests(unittest.TestCase):
    def test_probe_slots_sends_bearer_token_from_api_key_file_and_explicit_key(self):
        seen_auth = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path != "/props":
                    self.send_response(404)
                    self.end_headers()
                    return
                auth = self.headers.get("Authorization")
                seen_auth.append(auth)
                if auth not in ("Bearer sk-test-not-a-real-key", "Bearer custom-key"):
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"total_slots": 3}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            # Reads first line of hostos.config_path("api-key") when api_key is None
            self.assertEqual(cs.probe_slots(url), 3)
            self.assertEqual(seen_auth[-1], "Bearer sk-test-not-a-real-key")

            # Explicit api_key overrides config file
            self.assertEqual(cs.probe_slots(url, api_key="custom-key"), 3)
            self.assertEqual(seen_auth[-1], "Bearer custom-key")

            # Wrong key gets 401 -> None
            self.assertIsNone(cs.probe_slots(url, api_key="wrong-key"))

            # max_parallel uses probe_slots when max_parallel/slots are omitted
            self.assertEqual(cs.max_parallel({}, upstream=url), 3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_role_file_and_claude_roles_omit_model_by_default_and_include_role_models(self):
        # Default (None / empty) is 100% byte-identical
        base_scout = cs.role_file("scout", 2)
        self.assertEqual(base_scout, cs.role_file("scout", 2, model=None))
        self.assertEqual(base_scout, cs.role_file("scout", 2, model=""))
        self.assertNotIn("\nmodel:", base_scout)

        # Explicit model included in frontmatter
        fast_scout = cs.role_file("scout", 2, model="shiel:fast")
        head = fast_scout.split("---")[1]
        self.assertIn("\nmodel: shiel:fast\n", head)

        # claude_roles omits "model" by default
        plain_claude = cs.claude_roles({})
        for r in cs.ROLE_NAMES:
            self.assertNotIn("model", plain_claude[r])

        # claude_roles includes "model" only for configured roles
        routed_cfg = {"code_subagents": {"role_models": {"scout": "shiel:fast"}}}
        routed_claude = cs.claude_roles(routed_cfg)
        self.assertEqual(routed_claude["scout"]["model"], "shiel:fast")
        self.assertNotIn("model", routed_claude["builder"])
        self.assertNotIn("model", routed_claude["checker"])

        # install() passes role_models to role_file()
        with tempfile.TemporaryDirectory() as home:
            cs.install(home, routed_cfg)
            with open(os.path.join(home, "agents", "scout.md")) as f:
                self.assertIn("\nmodel: shiel:fast\n", f.read().split("---")[1])
            with open(os.path.join(home, "agents", "builder.md")) as f:
                self.assertNotIn("\nmodel:", f.read().split("---")[1])


class AvailableModelsAndRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        self.code_home = os.path.join(self.root, "qwen-code")
        os.makedirs(os.path.join(self.home, "Qwen Code"))
        os.makedirs(self.code_home)
        with open(os.path.join(self.code_home, "projects.json"), "w") as f:   # no default project: seed one
            json.dump([os.path.join(self.home, "Qwen Code")], f)
        self.store = store.Store(os.path.join(self.root, "data"))
        self._orig_keys = api_keys.PATH
        api_keys.PATH = os.path.join(self.root, "api-keys.json")

    def tearDown(self):
        codemode.shutdown()
        api_keys.PATH = self._orig_keys
        self.tmp.cleanup()

    def test_available_models_merges_proxy_metadata_caches_and_falls_back_offline(self):
        calls = []
        payload = {
            "object": "list",
            "data": [
                {
                    "id": "qwen4-35b-a3b",
                    "object": "model",
                    "shiel": {"status": "loaded", "vision": False, "pinned": True},
                },
                {
                    "id": "qwen4-vl",
                    "object": "model",
                    "shiel": {"status": "unloaded", "vision": True, "pinned": False},
                },
            ],
        }

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                calls.append(self.headers.get("Authorization"))
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            proxy_url = f"http://127.0.0.1:{srv.server_address[1]}"
            cfg = {
                "code_users": ["me@x.com"],
                "code_home": self.code_home,
                "code_service": None,
                "require_access": True,
                "api_models_from": proxy_url,
                "model_id": "qwen4-35b-a3b",
            }
            codemode.configure(cfg, self.store, home=self.home)

            models = codemode.available_models(force=True)
            self.assertEqual(calls, ["Bearer sk-test-not-a-real-key"])
            by_id = {m["id"]: m for m in models}
            # Discovered model keeps its live shiel metadata (no duplicate from code_models)
            self.assertEqual(len([m for m in models if m["id"] == "qwen4-35b-a3b"]), 1)
            self.assertEqual(by_id["qwen4-35b-a3b"], {
                "id": "qwen4-35b-a3b", "name": "qwen4-35b-a3b",
                "state": "loaded", "vision": False, "pinned": True,
            })
            self.assertEqual(by_id["qwen4-vl"], {
                "id": "qwen4-vl", "name": "qwen4-vl",
                "state": "unloaded", "vision": True, "pinned": False,
            })
            # Configured unfiltered alias merged as fallback
            self.assertEqual(by_id["qwen4-35b-a3b-unfiltered"], {
                "id": "qwen4-35b-a3b-unfiltered", "name": "qwen4-35b-a3b-unfiltered",
                "state": "configured", "vision": False, "pinned": False,
            })

            # GET /api/code/models uses cache (does not re-hit proxy)
            handled, h = run("GET", "/api/code/models")
            self.assertTrue(handled)
            self.assertEqual(h.status, 200)
            self.assertEqual(h.body["default"], "qwen4-35b-a3b")
            self.assertEqual(h.body["aliases"], {
                "normal": "qwen4-35b-a3b",
                "unfiltered": "qwen4-35b-a3b-unfiltered",
            })
            self.assertEqual(len(calls), 1)

            # force=True bypasses cache
            codemode.available_models(force=True)
            self.assertEqual(len(calls), 2)
        finally:
            srv.shutdown()
            srv.server_close()

        # Offline fallback returns configured normal and unfiltered models
        offline = codemode.available_models({"api_models_from": "http://127.0.0.1:9", "model_id": "m-off"}, force=True)
        self.assertEqual([m["id"] for m in offline], ["m-off", "m-off-unfiltered"])
        self.assertTrue(all(m["state"] == "configured" for m in offline))

    def test_session_model_switching_route_preserves_unfiltered_and_live_sessions(self):
        fake_acp = {
            "id": "fake-acp",
            "label": "Fake",
            "description": "Test ACP agent",
            "verified": True,
            "command": sys.executable,
            "args": ["-I", FAKE_ACP],
            "env": {"FAKE_KEY": "{api_key}", "FAKE_ACP_RESUME": "1"},
            "files": {"settings.json": {"model": "{model}"}},
        }
        codemode.configure({
            "code_users": ["me@x.com"],
            "code_daemon": "http://127.0.0.1:9",
            "code_home": self.code_home,
            "code_service": None,
            "require_access": True,
            "code_agents_dir": os.path.join(self.root, "agents"),
            "code_agents": {"enabled": ["fake-acp"], "default": "fake-acp", "definitions": [fake_acp]},
            "model_id": "qwen4-35b-a3b",
        }, self.store, home=self.home)

        proj = os.path.join(self.home, "Qwen Code")
        _, h = run("POST", "/api/code/sessions", body={"project": proj})
        self.assertEqual(h.status, 200, h.body)
        sid = h.body["id"]

        adapter = codemode.hub().adapter("fake-acp")
        sess = adapter._sess(sid)
        orig_proc = sess.rpc.proc

        # Invalid model id rejected with 400
        _, h_bad = run("POST", f"/api/code/sessions/{sid}/settings", body={"model": "../bad model!"})
        self.assertEqual(h_bad.status, 400)

        # Explicit model switch via /settings updates prefs & adapter without killing process
        _, h_sw = run("POST", f"/api/code/sessions/{sid}/settings", body={"model": "shiel:fast"})
        self.assertEqual(h_sw.status, 200)
        self.assertEqual(h_sw.body["prefs"]["model"], "shiel:fast")
        self.assertFalse(h_sw.body["prefs"]["unfiltered"])
        self.assertEqual(sess.model, "shiel:fast")
        self.assertIs(sess.rpc.proc, orig_proc)
        self.assertIsNone(orig_proc.poll())

        # Normal / unfiltered toggling via /prefs still works identically
        _, h_unf = run("POST", f"/api/code/sessions/{sid}/prefs", body={"unfiltered": True})
        self.assertEqual(h_unf.status, 200)
        self.assertTrue(h_unf.body["prefs"]["unfiltered"])
        self.assertNotIn("model", h_unf.body["prefs"])
        self.assertEqual(sess.model, "qwen4-35b-a3b-unfiltered")

        _, h_norm = run("POST", f"/api/code/sessions/{sid}/settings", body={"unfiltered": False})
        self.assertEqual(h_norm.status, 200)
        self.assertFalse(h_norm.body["prefs"]["unfiltered"])
        self.assertEqual(sess.model, "qwen4-35b-a3b")
        self.assertIsNone(orig_proc.poll())


class AcpMultiModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = os.path.realpath(self.tmp.name)
        self.proj = os.path.join(self.root, "proj")
        os.makedirs(self.proj)
        self.state = os.path.join(self.root, "state")
        self.log = os.path.join(self.root, "agent.log")

    def tearDown(self):
        self.tmp.cleanup()

    def _defn(self, **extra):
        d = {
            "id": "fake-acp",
            "label": "Fake",
            "description": "Test ACP",
            "verified": True,
            "command": sys.executable,
            "args": ["-I", FAKE_ACP],
            "mode": "default",
            "env": {"FAKE_KEY": "{api_key}", "FAKE_ACP_LOG": self.log, "FAKE_ACP_RESUME": "1"},
            "files": {"settings.json": {"model": "{model}", "key": "{api_key}"}},
            "capabilities": {"images": True, "resume": True},
        }
        d.update(extra)
        return d

    def _methods(self):
        with open(self.log) as f:
            return [json.loads(x) for x in f]

    def test_capabilities_default_true_and_overridable_to_false(self):
        box = code_sandbox.Box(code_sandbox.settings({}), have=None)
        a_default = code_acp.AcpAdapter(self._defn(), self.state, sandbox=box)
        self.assertTrue(a_default.capabilities["models"])

        a_disabled = code_acp.AcpAdapter(
            self._defn(capabilities={"images": True, "resume": True, "models": False}),
            self.state, sandbox=box,
        )
        self.assertFalse(a_disabled.capabilities["models"])

    def test_set_model_survives_method_not_found_and_persists_across_resume(self):
        box = code_sandbox.Box(code_sandbox.settings({}), have=None)
        creds = lambda owner: {"base_url": "http://127.0.0.1:9/v1", "api_key": "qk-test", "model": "m-init"}  # noqa: E731
        adapter = code_acp.AcpAdapter(self._defn(), self.state, credentials=creds, sandbox=box)
        try:
            sid, _ = adapter.open(self.proj, owner="u1")
            s = adapter._sess(sid)
            self.assertEqual(s.model, "m-init")

            # Validation rejects empty/non-string
            with self.assertRaises(ValueError):
                adapter.set_model(sid, "")
            with self.assertRaises(ValueError):
                adapter.set_model(sid, None)

            # Collect emitted events
            collected = []
            stop = threading.Event()
            t = threading.Thread(
                target=lambda: collected.extend(adapter.events(sid, stop.is_set)),
                daemon=True,
            )
            t.start()

            # fake_acp_agent.py returns JSON-RPC -32601 Method not found for session/set_model
            adapter.set_model(sid, "shiel:fast")
            self.assertEqual(s.model, "shiel:fast")
            self.assertEqual(adapter.journal.meta(sid)["model"], "shiel:fast")
            self.assertTrue(s.rpc.alive)
            self.assertTrue(wait_for(lambda: any(m["method"] == "session/set_model" for m in self._methods())))
            sm = [m for m in self._methods() if m["method"] == "session/set_model"][0]
            self.assertEqual(sm["params"], {"sessionId": s.agent_sid, "modelId": "shiel:fast"})

            # Live conversation still works after -32601!
            adapter.prompt(sid, [{"type": "text", "text": "hello"}])
            self.assertTrue(wait_for(lambda: any(f.get("type") == "turn_end" for f in collected)))
            stop.set()
            t.join(2)

            # Stop idle process and resume: {model} template must receive the switched model
            self.assertTrue(wait_for(lambda: not s.prompting))   # turn_end is sent just before the turn is over
            adapter.reap(0)
            self.assertTrue(wait_for(lambda: s.rpc is None))
            adapter.prompt(sid, [{"type": "text", "text": "hello"}])
            with open(os.path.join(adapter.home("u1"), "settings.json")) as f:
                self.assertEqual(json.load(f), {"model": "shiel:fast", "key": ""})
            self.assertTrue(wait_for(lambda: not s.prompting))
        finally:
            adapter.shutdown()

        # New adapter instance restores chosen model from disk journal meta
        adapter2 = code_acp.AcpAdapter(self._defn(), self.state, credentials=creds, sandbox=box)
        try:
            s2 = adapter2._sess(sid)
            self.assertEqual(s2.model, "shiel:fast")
        finally:
            adapter2.shutdown()

    def test_set_model_succeeds_when_agent_implements_session_set_model(self):
        script = os.path.join(self.root, "acp_with_set_model.py")
        with open(script, "w") as f:
            f.write("""import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    m, p, rid = msg.get("method"), msg.get("params") or {}, msg.get("id")
    if os.environ.get("ACP_LOG"):
        with open(os.environ["ACP_LOG"], "a") as lf:
            lf.write(json.dumps({"method": m, "params": p}) + "\\n")
    if m == "initialize":
        res = {"protocolVersion": 1, "agentCapabilities": {}}
    elif m == "session/new":
        res = {"sessionId": "rem-1"}
    elif m == "session/set_model":
        res = {"modelId": p.get("modelId")}
    else:
        res = {}
    if rid is not None:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\\n")
        sys.stdout.flush()
""")
        box = code_sandbox.Box(code_sandbox.settings({}), have=None)
        creds = lambda owner: {"base_url": "http://127.0.0.1:9/v1", "api_key": "qk-test", "model": "m-init"}  # noqa: E731
        defn = self._defn(args=["-I", script], env={"ACP_LOG": self.log})
        adapter = code_acp.AcpAdapter(defn, self.state, credentials=creds, sandbox=box)
        try:
            sid, _ = adapter.open(self.proj, prefs={"model": "m-pref"}, owner="u1")
            s = adapter._sess(sid)
            self.assertEqual(s.model, "m-pref")
            with open(os.path.join(adapter.home("u1"), "settings.json")) as f:
                self.assertEqual(json.load(f)["model"], "m-pref")

            adapter.set_model(sid, "m-next")
            self.assertEqual(s.model, "m-next")
            sm = [m for m in self._methods() if m["method"] == "session/set_model"]
            self.assertEqual(len(sm), 1)
            self.assertEqual(sm[0]["params"], {"sessionId": "rem-1", "modelId": "m-next"})
        finally:
            adapter.shutdown()


if __name__ == "__main__":
    unittest.main()
