"""Tests for Admin Dashboard user management in Cloudflare Access (config-backed) and local modes.
Run:  venv/bin/python -m unittest tests/test_admin_users.py"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401
from shiel.accounts import api_keys  # noqa: E402
from shiel.chat import store  # noqa: E402
from shiel.code import codemode  # noqa: E402
from shiel.ops import telemetry  # noqa: E402
import server  # noqa: E402


class CloudflareAdminUserMgmtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg_path = os.path.join(self.tmp, "webui.json")
        self.cfg = {
            **server.CFG,
            "auth_mode": "",
            "require_access": True,
            "cf_team_domain": "team.cloudflareaccess.com",
            "cf_aud": "aud-123",
            "admins": ["boss@example.com"],
            "code_users": ["boss@example.com"],
            "api_users": "*",
            "api_key_viewers": ["boss@example.com"],
            "custom_preserved_key": "keep-me",
        }
        with open(self.cfg_path, "w") as f:
            json.dump({
                "require_access": True,
                "cf_team_domain": "team.cloudflareaccess.com",
                "cf_aud": "aud-123",
                "admins": ["boss@example.com"],
                "code_users": ["boss@example.com"],
                "api_users": "*",
                "api_key_viewers": ["boss@example.com"],
                "custom_preserved_key": "keep-me",
            }, f)

        self.tele = telemetry.Telemetry(os.path.join(self.tmp, "telemetry.db"))
        self.app_store = store.Store(self.tmp)
        self.keys = api_keys.KeyFile(os.path.join(self.tmp, "api-keys.json"))

        # Seed a user in app.db and telemetry and api-keys
        self.app_store.put_settings("alice@example.com", {})
        self.tele.touch("sess-alice", "alice@example.com", "198.51.100.2", "US", "Chrome/140", "Chat")
        self.tele.flush()
        self.keys.issue("alice@example.com")

        self.verifier = mock.Mock()
        self.verifier.verify.side_effect = self._verify_jwt

        self.prev_codemode_cfg = dict(codemode._cfg)
        codemode._cfg = dict(self.cfg)
        self.addCleanup(lambda: setattr(codemode, "_cfg", self.prev_codemode_cfg))

        patches = [
            mock.patch.object(server, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(server, "CFG", self.cfg),
            mock.patch.object(server, "AUTH_MODE", "cloudflare"),
            mock.patch.object(server, "AUTH", None),
            mock.patch.object(server, "VERIFIER", self.verifier),
            mock.patch.object(server, "TELE", self.tele),
            mock.patch.object(server, "STORE", self.app_store),
            mock.patch.object(server, "API_KEYS", self.keys),
            mock.patch.object(telemetry, "_admin_check", None),
            mock.patch.object(codemode, "_allowed_check", None),
            mock.patch.object(api_keys, "_allowed_check", None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _verify_jwt(token):
        if token and "@" in token:
            return {"email": token, "sub": token, "iat": int(time.time())}
        return None

    def req(self, method, path, body=None, as_email="boss@example.com", headers=None):
        hdrs = {"Sec-Fetch-Site": "same-origin", **(headers or {})}
        if as_email is not None:
            hdrs["Cf-Access-Jwt-Assertion"] = as_email
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        c = http.client.HTTPConnection(*self.httpd.server_address, timeout=10)
        try:
            c.request(method, path, body=payload, headers=hdrs)
            r = c.getresponse()
            raw = r.read()
            ctype = r.getheader("Content-Type") or ""
            data = json.loads(raw) if "json" in ctype and raw else raw
            return r.status, data
        finally:
            c.close()

    def _read_saved_cfg(self):
        with open(self.cfg_path) as f:
            return json.load(f)

    def test_non_admin_gets_404_on_all_user_mgmt_routes(self):
        for method, path, body in [
            ("GET", "/api/admin/accounts", None),
            ("POST", "/api/admin/accounts", {"email": "new@example.com", "is_admin": True}),
            ("PUT", "/api/admin/accounts/alice%40example.com", {"is_admin": True}),
            ("DELETE", "/api/admin/accounts/alice%40example.com", None),
            ("POST", "/api/admin/accounts/alice%40example.com/revoke-api-key", {}),
            ("PUT", "/api/admin/policy", {"code_all": True}),
        ]:
            st, _ = self.req(method, path, body, as_email="alice@example.com")
            self.assertEqual(st, 404, f"{method} {path}")

    def test_list_accounts_and_assign_and_revoke_admin_role(self):
        st, data = self.req("GET", "/api/admin/accounts")
        self.assertEqual(st, 200, data)
        self.assertEqual(data["auth_mode"], "cloudflare")
        self.assertEqual(data["self_email"], "boss@example.com")
        self.assertEqual(data["policy"], {"code_all": False, "api_all": True, "unfiltered_all": False})
        by_email = {u["email"]: u for u in data["users"]}
        self.assertIn("boss@example.com", by_email)
        self.assertIn("alice@example.com", by_email)
        self.assertTrue(by_email["boss@example.com"]["is_admin"])
        self.assertTrue(by_email["boss@example.com"]["shared_api_key"])
        self.assertFalse(by_email["alice@example.com"]["is_admin"])
        self.assertTrue(by_email["alice@example.com"]["has_api_key"])
        self.assertTrue(by_email["alice@example.com"]["can_api"])

        # Promote Alice to admin
        st, updated = self.req("PUT", "/api/admin/accounts/alice%40example.com", {"is_admin": True, "can_code": True})
        self.assertEqual(st, 200, updated)
        self.assertTrue(updated["is_admin"])
        self.assertTrue(updated["can_code"])

        # Persisted to webui.json without clobbering other keys
        saved = self._read_saved_cfg()
        self.assertEqual(saved["custom_preserved_key"], "keep-me")
        self.assertIn("alice@example.com", saved["admins"])
        self.assertIn("alice@example.com", saved["code_users"])
        self.assertIn("alice@example.com", codemode._cfg["admins"])
        self.assertIn("alice@example.com", codemode._cfg["code_users"])

        # Alice immediately has admin access on /api/config and /api/admin/accounts
        st, cfg = self.req("GET", "/api/config", as_email="alice@example.com")
        self.assertEqual(st, 200)
        self.assertTrue(cfg["admin"])
        self.assertTrue(cfg["code"])
        st, _ = self.req("GET", "/api/admin/accounts", as_email="alice@example.com")
        self.assertEqual(st, 200)

        # Self-demotion blocked
        st, err = self.req("PUT", "/api/admin/accounts/boss%40example.com", {"is_admin": False})
        self.assertEqual(st, 400)
        self.assertIn("own admin", err["error"].lower())

        # Demote Alice -> immediately loses admin access
        st, updated = self.req("PUT", "/api/admin/accounts/alice%40example.com", {"is_admin": False})
        self.assertEqual(st, 200)
        self.assertFalse(updated["is_admin"])
        st, _ = self.req("GET", "/api/admin/accounts", as_email="alice@example.com")
        self.assertEqual(st, 404)

        # Activity log recorded role changes
        self.tele.flush()
        acts = [a for a in self.tele.activity_list() if a["kind"] == "admin.user_update"]
        self.assertGreaterEqual(len(acts), 2)

    def test_preassign_new_user_policy_and_api_key_revocation(self):
        # Adding unknown email with no roles fails
        st, _ = self.req("POST", "/api/admin/accounts", {"email": "carol@example.com", "is_admin": False, "can_code": False})
        self.assertEqual(st, 400)

        # Pre-assign Admin + Code to Carol before she ever signs in
        st, rec = self.req("POST", "/api/admin/accounts", {"email": "Carol@Example.com", "is_admin": True, "can_code": True})
        self.assertEqual(st, 201, rec)
        self.assertEqual(rec["email"], "carol@example.com")
        self.assertTrue(rec["is_admin"])
        self.assertTrue(rec["can_code"])
        self.assertIsNone(rec["last_seen"])

        # Cannot toggle per-user API while api_all wildcard is active
        st, err = self.req("PUT", "/api/admin/accounts/alice%40example.com", {"can_api": False})
        self.assertEqual(st, 400)
        self.assertIn("everyone", err["error"].lower())

        # Turn off api_all -> restricts api_users to admins and revokes Alice's personal key
        st, pol = self.req("PUT", "/api/admin/policy", {"api_all": False, "code_all": True})
        self.assertEqual(st, 200, pol)
        self.assertFalse(pol["policy"]["api_all"])
        self.assertTrue(pol["policy"]["code_all"])
        self.assertEqual(pol["revoked_keys"], 1)
        self.assertIsNone(self.keys.get("alice@example.com"))

        # Grant API back to Alice, issue key, then revoke via revoke-api-key endpoint
        st, _ = self.req("PUT", "/api/admin/accounts/alice%40example.com", {"can_api": True})
        self.assertEqual(st, 200)
        self.keys.issue("alice@example.com")
        st, rev = self.req("POST", "/api/admin/accounts/alice%40example.com/revoke-api-key", {})
        self.assertEqual(st, 200)
        self.assertTrue(rev["revoked"])
        self.assertIsNone(self.keys.get("alice@example.com"))

        # Issue key again, then disable can_api -> automatically revokes key
        self.keys.issue("alice@example.com")
        st, _ = self.req("PUT", "/api/admin/accounts/alice%40example.com", {"can_api": False})
        self.assertEqual(st, 200)
        self.assertIsNone(self.keys.get("alice@example.com"))

        # Clear Carol's roles via DELETE
        st, _ = self.req("DELETE", "/api/admin/accounts/carol%40example.com")
        self.assertEqual(st, 200)
        self.assertNotIn("carol@example.com", self._read_saved_cfg()["admins"])

        # Cannot clear own admin role via DELETE
        st, _ = self.req("DELETE", "/api/admin/accounts/boss%40example.com")
        self.assertEqual(st, 400)

    def test_cross_site_refused(self):
        st, _ = self.req("PUT", "/api/admin/accounts/alice%40example.com", {"is_admin": True},
                         headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)

    def test_local_mode_returns_empty_and_refuses_writes(self):
        local_cfg = {**self.cfg, "auth_mode": "local", "require_access": False}
        with mock.patch.object(server, "CFG", local_cfg), \
             mock.patch.object(server, "AUTH_MODE", "local"), \
             mock.patch.object(server, "VERIFIER", None):
            st, data = self.req("GET", "/api/admin/accounts", as_email=None, headers={"Host": "127.0.0.1:8090"})
            self.assertEqual(st, 200, data)
            self.assertEqual(data["auth_mode"], "local")
            self.assertEqual(data["users"], [])
            st, _ = self.req("POST", "/api/admin/accounts", {"email": "a@b.com", "is_admin": True},
                             as_email=None, headers={"Host": "127.0.0.1:8090"})
            self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
