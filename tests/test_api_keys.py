"""Tests for per-account model API keys: api_keys.py, the proxy swapping them for llama-server's key,
and the web UI handing them out to accounts in api_users.
Run:  venv/bin/python -m unittest discover tests"""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.accounts import api_keys  # noqa: E402
import api_proxy  # noqa: E402
import server  # noqa: E402
from shiel.ops import telemetry  # noqa: E402

server.TELE = telemetry.Telemetry(os.path.join(tempfile.mkdtemp(), "telemetry.db"))
MASTER = "master-key"


class KeyFileTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "conf", "api-keys.json")
        self.keys = api_keys.KeyFile(self.path)

    def test_issue_lookup_replace_revoke(self):
        a = self.keys.issue("Guest@Example.com")["key"]
        self.assertTrue(a.startswith("qk-"))
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")
        self.assertEqual(self.keys.lookup(a), "guest@example.com")
        self.assertEqual(self.keys.get_or_issue("guest@example.com")["key"], a)
        b = self.keys.issue("guest@example.com")["key"]
        self.assertNotEqual(a, b)
        self.assertIsNone(self.keys.lookup(a))   # the old key stops working at once
        self.assertEqual(self.keys.lookup(b), "guest@example.com")
        self.assertTrue(self.keys.revoke("guest@example.com"))
        self.assertIsNone(self.keys.lookup(b))

    def test_lookup_sees_changes_made_by_another_process(self):
        reader = api_keys.KeyFile(self.path)
        self.assertIsNone(reader.lookup("qk-nothing"))
        k = self.keys.issue("a@example.com")["key"]
        self.assertEqual(reader.lookup(k), "a@example.com")

    def test_lookup_ignores_other_keys_and_broken_files(self):
        self.assertIsNone(self.keys.lookup(MASTER))
        self.assertIsNone(self.keys.lookup(""))
        k = self.keys.issue("a@example.com")["key"]
        with open(self.path, "w") as f:
            f.write("{nope")
        self.assertIsNone(self.keys.lookup(k))

    def test_prune(self):
        self.keys.issue("stay@example.com")
        self.keys.issue("go@example.com")
        self.assertEqual(self.keys.prune(lambda e: e.startswith("stay")), ["go@example.com"])
        self.assertEqual(list(self.keys.accounts()), ["stay@example.com"])

    def test_allowed(self):
        self.assertTrue(api_keys.allowed("x@y.com", {"api_users": "*"}))
        self.assertTrue(api_keys.allowed(" X@Y.com", {"api_users": ["x@y.com"]}))
        self.assertFalse(api_keys.allowed("z@y.com", {"api_users": ["x@y.com"]}))
        self.assertFalse(api_keys.allowed("x@y.com", {}))
        self.assertFalse(api_keys.allowed(None, {"api_users": "*"}))

    def test_routes(self):
        self.assertTrue(api_keys.account_route("POST", "/v1/chat/completions"))
        self.assertTrue(api_keys.account_route("HEAD", "/v1/models"))
        self.assertFalse(api_keys.account_route("POST", "/lora-adapters"))
        self.assertFalse(api_keys.account_route("GET", "/slots"))
        self.assertFalse(api_keys.account_route("GET", "/metrics"))


class FakeLlama(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def _go(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeLlama.seen.append((self.command, self.path, self.headers.get("Authorization"), self.headers.get("x-api-key")))
        ok = self.headers.get("Authorization") == f"Bearer {MASTER}" or self.headers.get("x-api-key") == MASTER
        st, out = (200, {"usage": {"prompt_tokens": 7, "completion_tokens": 3}, "echo": json.loads(body or b"null")}) \
            if ok else (401, {"error": {"message": "Invalid API Key"}})
        data = json.dumps(out).encode()
        self.send_response(st)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _go


class ProxyWithAccountKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "api-key"), "w") as f:
            f.write(MASTER + "\n")
        cls.keys = api_keys.KeyFile(os.path.join(d, "api-keys.json"))
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), FakeLlama)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.proxy = api_proxy.make_server("127.0.0.1", 0, {
            "upstream": "http://%s:%d" % cls.up.server_address, "api_key_path": os.path.join(d, "api-key")})
        cls.proxy.keys = api_keys.KeyFile(cls.keys.path)
        cls.proxy.tele = telemetry.Telemetry(os.path.join(d, "telemetry.db"))
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.proxy, cls.up):
            s.shutdown()
            s.server_close()

    def setUp(self):
        FakeLlama.seen.clear()
        self.key = self.keys.issue("guest@example.com")["key"]

    def call(self, method, path, headers, body=None):
        c = http.client.HTTPConnection(*self.proxy.server_address, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        try:
            c.request(method, path, body=data, headers={**headers, **({"Content-Type": "application/json"} if data else {})})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        finally:
            c.close()

    def test_account_key_is_swapped_for_llama_servers(self):
        st, _ = self.call("POST", "/v1/chat/completions", {"Authorization": f"Bearer {self.key}"}, {"model": "m"})
        self.assertEqual(st, 200)
        self.assertEqual(FakeLlama.seen[-1], ("POST", "/v1/chat/completions", f"Bearer {MASTER}", None))

    def test_anthropic_x_api_key_works_too(self):
        st, _ = self.call("POST", "/v1/messages", {"x-api-key": self.key}, {"model": "m", "max_tokens": 1, "messages": []})
        self.assertEqual(st, 200)
        self.assertEqual(FakeLlama.seen[-1][2:], (f"Bearer {MASTER}", None))

    def test_usage_is_recorded_under_the_account(self):
        self.call("POST", "/v1/chat/completions", {"Authorization": f"Bearer {self.key}"}, {"model": "m"})
        self.proxy.tele.flush(1)
        owners = {r["key"] for r in self.proxy.tele.usage_by("owner", 0)}
        self.assertIn("guest@example.com", owners)

    def test_account_key_cannot_reach_admin_endpoints(self):
        for method, path in (("POST", "/lora-adapters"), ("GET", "/slots"), ("GET", "/props"), ("GET", "/metrics")):
            st, _ = self.call(method, path, {"Authorization": f"Bearer {self.key}"}, {} if method == "POST" else None)
            self.assertEqual(st, 403, path)
        self.assertEqual(FakeLlama.seen, [])

    def test_replaced_key_is_refused_without_reaching_llama_server(self):
        old = self.key
        self.keys.issue("guest@example.com")
        st, body = self.call("POST", "/v1/messages", {"x-api-key": old}, {"model": "m"})
        self.assertEqual(st, 401)
        self.assertEqual(body["error"]["type"], "authentication_error")
        self.assertEqual(FakeLlama.seen, [])

    def test_master_key_and_wrong_keys_pass_through_unchanged(self):
        self.assertEqual(self.call("GET", "/slots", {"Authorization": f"Bearer {MASTER}"})[0], 200)
        self.assertEqual(FakeLlama.seen[-1][2], f"Bearer {MASTER}")
        self.assertEqual(self.call("GET", "/v1/models", {"Authorization": "Bearer guess"})[0], 401)


class WebUiHandsOutKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        cfg = {**server.CFG, "api_public_url": "https://api.example.com",
               "api_key_viewers": ["owner@example.com"], "api_users": ["guest@example.com", "owner@example.com"]}
        self.keys = api_keys.KeyFile(os.path.join(tempfile.mkdtemp(), "api-keys.json"))
        for p in (mock.patch.object(server, "CFG", cfg), mock.patch.object(server, "API_KEYS", self.keys),
                  mock.patch.object(server, "read_api_key", return_value=MASTER),
                  mock.patch.object(server, "list_api_models", return_value=["qwen4-35b-a3b"])):
            p.start()
            self.addCleanup(p.stop)

    def req(self, method, email, path="/api/api-key"):
        with mock.patch.object(server.Handler, "_authorize", lambda self: (True, email)):
            c = http.client.HTTPConnection(*self.httpd.server_address)
            body = b"{}" if method == "POST" else None
            c.request(method, path, body=body, headers={"Content-Type": "application/json"} if body else {})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")

    def test_guest_gets_own_key_that_stays_until_replaced(self):
        st, a = self.req("GET", "guest@example.com")
        self.assertEqual(st, 200)
        self.assertTrue(a["own"])
        self.assertTrue(a["key"].startswith("qk-"))
        self.assertNotIn(MASTER, json.dumps(a))
        self.assertEqual(self.req("GET", "guest@example.com")[1]["key"], a["key"])
        st, b = self.req("POST", "guest@example.com")
        self.assertEqual(st, 200)
        self.assertNotEqual(b["key"], a["key"])
        self.assertEqual(self.keys.lookup(b["key"]), "guest@example.com")
        self.assertIsNone(self.keys.lookup(a["key"]))

    def test_config_says_guest_has_api_access(self):
        self.assertTrue(self.req("GET", "guest@example.com", "/api/config")[1]["api_access"])
        self.assertFalse(self.req("GET", "nobody@example.com", "/api/config")[1]["api_access"])

    def test_admin_still_sees_shared_key_and_cannot_rotate_it_here(self):
        st, body = self.req("GET", "owner@example.com")
        self.assertEqual((st, body["key"], body["own"]), (200, MASTER, False))
        self.assertEqual(self.req("POST", "owner@example.com")[0], 404)
        self.assertEqual(self.keys.accounts(), {})

    def test_others_get_404(self):
        self.assertEqual(self.req("GET", "nobody@example.com")[0], 404)
        self.assertEqual(self.req("POST", "nobody@example.com")[0], 404)
        self.assertEqual(self.req("GET", None)[0], 404)

    def test_star_lets_every_signed_in_account_in(self):
        with mock.patch.dict(server.CFG, {"api_users": "*"}):
            self.assertEqual(self.req("GET", "anyone@example.com")[0], 200)

    def test_prune_at_start_drops_accounts_taken_out(self):
        self.keys.issue("guest@example.com")
        self.keys.issue("former@example.com")
        with mock.patch.dict(server.CFG, {"api_key_viewers": ["owner@example.com"]}):
            self.assertEqual(self.keys.prune(lambda e: api_keys.may_hold(e, server.CFG)), ["former@example.com"])

    def test_an_admin_with_the_shared_key_keeps_the_key_code_mode_uses(self):
        # it was deleted at every start and remade by Code mode seconds later, logging a revocation each time
        self.keys.issue("owner@example.com")
        with mock.patch.dict(server.CFG, {"api_users": [], "api_key_viewers": ["Owner@Example.com"]}):
            self.assertEqual(self.keys.prune(lambda e: api_keys.may_hold(e, server.CFG)), [])
            self.assertFalse(api_keys.may_hold("nobody@example.com", server.CFG))
        self.assertIn("owner@example.com", self.keys.accounts())


if __name__ == "__main__":
    unittest.main()
