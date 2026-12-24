"""Tests for codemode.py (Code mode routes).  Run:  venv/bin/python -m unittest discover tests"""
import json
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.code import code_agents  # noqa: E402
from shiel.code import code_bridge  # noqa: E402
from shiel.code import codemode  # noqa: E402
from shiel.chat import store  # noqa: E402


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


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        self.code_home = os.path.join(self.root, "qwen-code")
        os.makedirs(os.path.join(self.home, "Qwen Code"))
        os.makedirs(os.path.join(self.home, "proj"))
        os.makedirs(self.code_home)
        with open(os.path.join(self.code_home, "projects.json"), "w") as f:   # no default project: seed one
            json.dump([os.path.join(self.home, "Qwen Code")], f)
        self.store = store.Store(os.path.join(self.root, "data"))
        codemode.configure({"code_users": ["Me@X.com"], "code_daemon": "http://127.0.0.1:9",
                            "code_home": self.code_home, "code_service": None, "require_access": True,
                            "code_containers": os.path.join(self.root, "containers")},
                           self.store, home=self.home)

    def tearDown(self):
        codemode.shutdown()
        self.tmp.cleanup()


class Access(Base):
    def test_allowed(self):
        cfg = {"code_users": ["Me@X.com"], "require_access": True}
        self.assertTrue(codemode.allowed("me@x.com", cfg))
        self.assertTrue(codemode.allowed("ME@x.com", cfg))
        self.assertFalse(codemode.allowed("other@x.com", cfg))
        self.assertFalse(codemode.allowed(None, cfg))
        self.assertTrue(codemode.allowed(None, {"code_users": [], "require_access": False}))
        self.assertFalse(codemode.allowed("me@x.com", {}))

    def test_other_users_get_403(self):
        handled, h = run("GET", "/api/code/status", email="other@x.com")
        self.assertTrue(handled)
        self.assertEqual(h.status, 403)

    def test_other_paths_not_handled(self):
        handled, _ = run("GET", "/api/chats")
        self.assertFalse(handled)


class DaemonDown(Base):
    def setUp(self):
        super().setUp()
        codemode.configure({"code_users": ["Me@X.com"], "code_daemon": "http://127.0.0.1:9",
                            "code_home": self.code_home, "code_service": None, "require_access": True,
                            "code_containers": os.path.join(self.root, "containers"),
                            "code_agents": {"enabled": ["qwen"]}},
                           self.store, home=self.home)

    def test_daemon_down_is_503(self):
        t = time.time()
        handled, h = run("GET", "/api/code/sessions", {"project": [os.path.join(self.home, "Qwen Code")]})
        self.assertTrue(handled)
        self.assertEqual(h.status, 503)
        self.assertIn("error", h.body)
        self.assertLess(time.time() - t, 5)

    def test_status_reports_down(self):
        handled, h = run("GET", "/api/code/status")
        self.assertEqual(h.status, 200)
        self.assertFalse(h.body["up"])
        self.assertEqual([p["path"] for p in h.body["projects"]], [os.path.join(self.home, "Qwen Code")])


class Streams(Base):
    def test_stream_marks_initial_history_boundary(self):
        s = code_bridge.Session("session123", self.root)
        s.add({"type": "user_chunk", "text": "Hello"})
        s.add({"type": "message_chunk", "text": "Hi"})
        def wait(n, timeout):
            s.closed = True
            return s.since(n)
        s.wait = wait

        class Handler:
            wfile = io.BytesIO()
            def send_response(self, status): pass
            def send_header(self, name, value): pass
            def end_headers(self): pass

        h = Handler()
        codemode._events(h, s, 0)
        events = h.wfile.getvalue().decode().split("\n\n")
        state = json.loads(events[1].split("data: ", 1)[1])
        frames = [json.loads(event.split("data: ", 1)[1]) for event in events[2:] if event.startswith("id: ")]
        self.assertEqual(state["replay_until"], 2)
        self.assertEqual([f["n"] for f in frames], [1, 2])

    def test_stream_start(self):
        class S:
            epoch, n = "e1", 10
        self.assertEqual(codemode.stream_start(S, 4, "e1"), (4, False))
        self.assertEqual(codemode.stream_start(S, 4, "old"), (0, True))
        self.assertEqual(codemode.stream_start(S, 40, "e1"), (0, True))
        self.assertEqual(codemode.stream_start(S, 0, None), (0, False))

    def test_owner_recorded_for_install_log(self):
        codemode._claim("abcdef123456", "me@x.com")
        run("POST", "/api/code/sessions/abcdef123456/answer", body={"requestId": "r", "allow": True})
        codemode._logged_install("abcdef123456", "npm install foo", "foo", "allowed")
        self.assertEqual([i["target"] for i in self.store.list_installs("me@x.com")], ["foo"])

    def test_reopen_live(self):
        opened = []

        class StubHub:
            def open(self, sid, project):
                opened.append((sid, project))
        lists = {"/p1": [{"id": "a", "live": True}, {"id": "b", "live": False}], "/p2": [{"id": "c", "live": True}]}
        codemode.reopen_live(StubHub(), ["/p1", "/p2"], lambda p: lists[p])
        self.assertEqual(opened, [("a", "/p1"), ("c", "/p2")])

    def test_non_object_body_is_400(self):
        handled, h = run("POST", "/api/code/sessions", body=["x"])
        self.assertEqual(h.status, 400)


class Repos(Base):
    def test_repo_info_github_remote(self):
        import subprocess
        d = os.path.join(self.home, "proj")
        subprocess.run(["git", "init", "-q", "-b", "feature/x", d], check=True)
        subprocess.run(["git", "-C", d, "remote", "add", "origin", "git@github.com:example-org/example-repo.git"], check=True)
        self.assertEqual(codemode.repo_info(d), {"repo": "example-org/example-repo", "branch": "feature/x"})
        subprocess.run(["git", "-C", d, "remote", "set-url", "origin", "https://github.com/a/b"], check=True)
        codemode._repo_cache.clear()   # repo_info is cached for a few seconds
        self.assertEqual(codemode.repo_info(d)["repo"], "a/b")

    def test_repo_info_plain_folder(self):
        self.assertEqual(codemode.repo_info(os.path.join(self.home, "Qwen Code")), {"repo": None, "branch": None})

    def test_list_all_tags_project(self):
        lists = {"/p1": [{"id": "a", "updatedAt": "2026-12-04T10:00:00Z"}],
                 "/p2": [{"id": "b", "updatedAt": "2026-12-04T11:00:00Z"}]}
        got = codemode.list_all(["/p1", "/p2"], lambda p: lists[p])
        self.assertEqual([(x["id"], x["project"]) for x in got], [("b", "/p2"), ("a", "/p1")])

    def test_list_all_skips_failing_project(self):
        def lf(p):
            if p == "/bad":
                raise RuntimeError("nope")
            return [{"id": "a", "updatedAt": "x"}]
        self.assertEqual([x["id"] for x in codemode.list_all(["/bad", "/ok"], lf)], ["a"])


class SelfProject(Base):
    """Admins can add the web UI's own folder as a project; other Code users never see it."""
    def setUp(self):
        super().setUp()
        self.me = os.path.join(self.home, ".local", "share", "shiel-app")
        os.makedirs(self.me)
        codemode.configure({"code_users": ["me@x.com", "dev@x.com"], "code_project_roots": [self.home], "admins": ["me@x.com"],
                            "code_daemon": "http://127.0.0.1:9", "code_home": self.code_home,
                            "code_service": None, "require_access": True, "code_self_dir": self.me,
                            "code_containers": os.path.join(self.root, "containers")}, self.store, home=self.home)

    def test_non_admin_refused(self):
        _, h = run("PUT", "/api/code/self", body={"on": True}, email="dev@x.com")
        self.assertEqual(h.status, 403)
        self.assertNotIn(self.me, codemode.projects())

    def test_admin_adds_and_removes(self):
        _, h = run("PUT", "/api/code/self", body={"on": True})
        self.assertEqual(h.status, 200)
        self.assertTrue(h.body["on"])
        self.assertIn(self.me, codemode.projects())
        _, h = run("GET", "/api/code/status")
        self.assertTrue(any(p["self"] and p["path"] == self.me for p in h.body["projects"]))
        _, h = run("GET", "/api/code/status", email="dev@x.com")
        self.assertFalse(any(p["path"] == self.me for p in h.body["projects"]))
        self.assertIsNone(h.body["self_dir"])
        _, h = run("POST", "/api/code/sessions", body={"project": self.me}, email="dev@x.com")
        self.assertEqual(h.status, 400)
        _, h = run("PUT", "/api/code/self", body={"on": False})
        self.assertFalse(h.body["on"])
        self.assertNotIn(self.me, codemode.projects())
        self.assertTrue(os.path.isdir(self.me))      # never deleted

    def test_saving_projects_keeps_it(self):
        run("PUT", "/api/code/self", body={"on": True})
        _, h = run("PUT", "/api/code/projects", body={"projects": [os.path.join(self.home, "proj")]}, email="dev@x.com")
        self.assertEqual(h.status, 403)      # "Qwen Code" is from before owners: only an admin removes it
        _, h = run("PUT", "/api/code/projects", body={"projects": [os.path.join(self.home, "Qwen Code"),
                                                                   os.path.join(self.home, "proj")]}, email="dev@x.com")
        self.assertEqual(h.status, 200)
        self.assertEqual(codemode.projects(), [os.path.join(self.home, "Qwen Code"), os.path.join(self.home, "proj"), self.me])


class Projects(Base):
    def test_projects_validation(self):
        handled, h = run("PUT", "/api/code/projects", body={"projects": [os.path.join(self.home, "proj"), "/etc"]})
        self.assertEqual(h.status, 400)
        self.assertIn("/etc", h.body["error"])
        self.assertEqual(codemode.projects(), [os.path.join(self.home, "Qwen Code")])      # unchanged

    def test_projects_saved(self):
        want = [os.path.join(self.home, "Qwen Code"), os.path.join(self.home, "proj")]
        handled, h = run("PUT", "/api/code/projects", body={"projects": want})
        self.assertEqual(h.status, 200)
        with open(os.path.join(self.code_home, "projects.json")) as f:
            self.assertEqual(json.load(f), want)
        self.assertEqual(codemode.projects(), want)

    def test_nested_projects_refused(self):
        os.makedirs(os.path.join(self.home, "proj", "inner"))
        handled, h = run("PUT", "/api/code/projects", body={"projects": [os.path.join(self.home, "proj"),
                                                                         os.path.join(self.home, "proj", "inner")]})
        self.assertEqual(h.status, 400)
        self.assertIn("inside", h.body["error"])
        self.assertEqual(codemode.projects(), [os.path.join(self.home, "Qwen Code")])      # unchanged

    def test_no_default_project(self):
        os.remove(os.path.join(self.code_home, "projects.json"))
        self.assertEqual(codemode.projects(), [])
        _, h = run("GET", "/api/code/status")
        self.assertEqual(h.body["projects"], [])

    def test_last_project_can_be_removed(self):
        handled, h = run("PUT", "/api/code/projects", body={"projects": []})
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(codemode.projects(), [])

    def test_saving_creates_a_missing_code_home(self):
        shutil.rmtree(self.code_home)      # the desktop's local Code service starts without one
        handled, h = run("PUT", "/api/code/projects", body={"projects": [os.path.join(self.home, "proj")]})
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(codemode.projects(), [os.path.join(self.home, "proj")])

    def test_unknown_project_refused(self):
        handled, h = run("POST", "/api/code/sessions", body={"project": os.path.join(self.home, "proj")})
        self.assertEqual(h.status, 400)


class Plugins(Base):
    def setUp(self):
        super().setUp()
        codemode.configure({"code_users": ["Me@X.com"], "code_daemon": "http://127.0.0.1:9",
                            "code_home": self.code_home, "code_service": None, "require_access": True,
                            "code_containers": os.path.join(self.root, "containers"),
                            "code_agents": {"enabled": ["qwen"]}},
                           self.store, home=self.home)

    def test_plugins_list_and_remove(self):
        settings = {"model": {"name": "m"}, "mcpServers": {
            "fetch": {"command": "uvx", "args": ["mcp-server-fetch"]},
            "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"], "trust": True}}}
        with open(os.path.join(self.code_home, "settings.json"), "w") as f:
            json.dump(settings, f)
        self.store.add_install("me@x.com", "s1", "qwen mcp add fetch -- uvx mcp-server-fetch", "fetch", "allowed")
        handled, h = run("GET", "/api/code/plugins")
        self.assertEqual(h.status, 200)
        self.assertEqual(sorted(p["name"] for p in h.body["plugins"]), ["fetch", "github"])
        self.assertEqual({p["name"]: p["trust"] for p in h.body["plugins"]}, {"fetch": False, "github": True})
        self.assertEqual(h.body["installs"][0]["target"], "fetch")
        handled, h = run("DELETE", "/api/code/plugins/github")
        self.assertEqual(h.status, 200)
        with open(os.path.join(self.code_home, "settings.json")) as f:
            after = json.load(f)
        self.assertEqual(list(after["mcpServers"]), ["fetch"])
        self.assertEqual(after["model"], {"name": "m"})
        handled, h = run("DELETE", "/api/code/plugins/nope")
        self.assertEqual(h.status, 404)


class AgentPicker(Base):
    """Which agents are on (webui.json code_agents), who may pick which, and a session on an ACP agent."""

    def configure(self, **agents_cfg):
        from shiel.accounts import api_keys
        import sys as _sys
        self._keys, api_keys.PATH = api_keys.PATH, os.path.join(self.root, "api-keys.json")
        fake = {"id": "fake-acp", "label": "Fake", "description": "A test agent.", "verified": True,
                "command": _sys.executable, "args": ["-I", os.path.join(os.path.dirname(__file__), "fixtures", "fake_acp_agent.py")],
                "env": {"FAKE_KEY": "{api_key}"}}
        codemode.configure({"code_users": ["me@x.com", "dev@x.com"], "code_project_roots": [self.home], "admins": ["boss@x.com"],
                            "code_daemon": "http://127.0.0.1:9", "code_home": self.code_home, "code_service": None,
                            "require_access": True, "code_agents_dir": os.path.join(self.root, "agents"),
                            "code_agents": dict({"definitions": [fake]}, **agents_cfg)}, self.store, home=self.home)

    def tearDown(self):
        from shiel.accounts import api_keys
        if hasattr(self, "_keys"):
            api_keys.PATH = self._keys
        super().tearDown()

    def test_nothing_configured_defaults_to_native(self):
        self.assertEqual(codemode.enabled_agents()[1], ["native"])
        self.assertEqual(list(codemode.hub().agents), ["native"])

    def test_unverified_stays_off(self):
        self.configure(enabled=["qwen", "opencode"])
        self.assertEqual(codemode.enabled_agents()[1], ["qwen"])
        self.configure(enabled=["qwen", "opencode"], allow_unverified=True)
        self.assertEqual(codemode.enabled_agents()[1], ["qwen", "opencode"])

    def test_default_and_access(self):
        self.configure(enabled=["qwen", "fake-acp"], default="fake-acp",
                       access={"*": ["qwen"], "me@x.com": ["qwen", "fake-acp"]})
        self.assertEqual(codemode.agents_for("me@x.com", False), ["fake-acp", "qwen"])
        self.assertEqual(codemode.agents_for("dev@x.com", False), ["qwen"])
        self.assertEqual(codemode.agents_for("boss@x.com", True), ["fake-acp", "qwen"])
        p = os.path.join(self.home, "Qwen Code")
        _, h = run("POST", "/api/code/sessions", body={"project": p, "agent": "fake-acp"}, email="dev@x.com")
        self.assertEqual(h.status, 400)
        self.assertIn("isn't available for your account", h.body["error"])
        _, h = run("POST", "/api/code/sessions", body={"project": p}, email="me@x.com")    # the default
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(h.body["agent"], "fake-acp")
        self.assertEqual(self.store.code_session_agent(h.body["id"]), "fake-acp")
        self.assertEqual(self.store.code_session_owner(h.body["id"]), "me@x.com")
        _, h2 = run("GET", "/api/code/sessions/%s/state" % h.body["id"], email="me@x.com")
        self.assertEqual(h2.body["agent"], "fake-acp")


if __name__ == "__main__":
    unittest.main()


class GitHubRepos(Base):
    def test_concurrent_clones_are_private_to_each_account(self):
        release = threading.Event()
        started = []
        def fake(cmd, **kwargs):
            if "clone" in cmd:
                started.append(cmd[-1])
                if not release.wait(5):
                    raise RuntimeError("clone test timed out")
                os.makedirs(os.path.join(cmd[-1], ".git"))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        try:
            a = codemode.add_repo("octo/private", run=fake, register=lambda p: None, owner="a@example.com")
            b = codemode.add_repo("Octo/Private", run=fake, register=lambda p: None, owner="b@example.com")
            same = codemode.add_repo("OCTO/PRIVATE", run=fake, register=lambda p: None, owner="a@example.com")
            self.assertIs(a, same)
            self.assertIsNot(a, b)
            self.assertNotEqual(a["path"], b["path"])
            self.assertNotEqual(os.path.dirname(a["path"]), os.path.dirname(b["path"]))
            self.assertTrue(wait(lambda: len(started) == 2))
        finally:
            release.set()
        self.assertTrue(wait(lambda: a["path"] in codemode.projects() and b["path"] in codemode.projects()))
        self.assertTrue(codemode.can_see(a["path"], "a@example.com", False))
        self.assertFalse(codemode.can_see(a["path"], "b@example.com", False))
        self.assertTrue(codemode.can_see(b["path"], "b@example.com", False))
        self.assertFalse(codemode.can_see(b["path"], "a@example.com", False))

    def test_other_accounts_existing_private_clone_does_not_block_mine(self):
        fake, _ = self.fake_git()
        ready = []
        first = codemode.add_repo("octo/private", run=fake, register=ready.append, owner="a@example.com")
        self.assertTrue(wait(lambda: first["path"] in codemode.projects()))
        with mock.patch.object(codemode, "repo_info", return_value={"repo": "octo/private"}):
            with self.assertRaises(ValueError):
                codemode.add_repo("octo/private", run=fake, register=ready.append, owner="a@example.com")
            second = codemode.add_repo("octo/private", run=fake, register=ready.append, owner="b@example.com")
            self.assertTrue(wait(lambda: second["path"] in codemode.projects()))
        self.assertNotEqual(first["path"], second["path"])

    def fake_git(self, fail=False):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["git", "clone", cmd[2]] or cmd[1:3] == ["repo", "clone"]:
                if fail:
                    return type("R", (), {"returncode": 1, "stdout": "", "stderr": "fatal: repository not found"})()
                dest = cmd[-1]
                os.makedirs(os.path.join(dest, ".git"))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return run, calls

    def test_bad_repo_is_400(self):
        _, h = run("POST", "/api/code/repos", body={"repo": "not a repo"})
        self.assertEqual(h.status, 400)

    def test_clone_goes_into_a_container_and_becomes_a_project(self):
        fake, calls = self.fake_git()
        registered = []
        job = codemode.add_repo("octo/hello", run=fake, register=registered.append)
        self.assertTrue(wait(lambda: registered))
        dest = job["path"]
        self.assertTrue(dest.startswith(codemode.containers_root() + os.sep))
        self.assertNotIn(self.home, dest)
        self.assertIn(dest, codemode.projects())
        self.assertTrue(codemode.is_container(dest))
        self.assertEqual(registered, [dest])
        self.assertTrue(wait(lambda: (None, "octo/hello") not in codemode._clones))

    def test_clone_with_the_connected_token_keeps_it_out_of_argv_and_config(self):
        envs, cmds = [], []
        def run(cmd, **kw):
            cmds.append(cmd); envs.append(kw.get("env") or {})
            if cmd[:2] == ["git", "clone"]:
                os.makedirs(os.path.join(cmd[-1], ".git"))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        registered = []
        with mock.patch.object(codemode, "_tool", return_value="/fake/gh"):
            job = codemode.add_repo("octo/private", run=run, register=registered.append, token="ghp_secret")
            self.assertTrue(wait(lambda: registered))
        self.assertEqual(cmds[0][:2], ["git", "clone"])
        self.assertNotIn("ghp_secret", " ".join(cmds[0]))
        self.assertEqual(envs[0]["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertIn("Authorization: Basic ", envs[0]["GIT_CONFIG_VALUE_0"])
        self.assertEqual(len(cmds), 1)  # never install the host's gh identity for this account
        self.assertNotIn("token", {k for j in [job] for k in j})

    def test_failed_clone_reports_and_cleans_up(self):
        fake, _ = self.fake_git(fail=True)
        job = codemode.add_repo("octo/missing", run=fake, register=lambda p: None)
        self.assertTrue(wait(lambda: job["state"] == "error"))
        self.assertIn("not found", job["error"])
        self.assertFalse(os.path.exists(job["path"]))
        self.assertNotIn(job["path"], codemode.projects())
        codemode._clones.clear()

    def test_remove_deletes_container_only(self):
        fake, _ = self.fake_git()
        registered = []
        job = codemode.add_repo("octo/hello", run=fake, register=registered.append)
        self.assertTrue(wait(lambda: registered))
        _, h = run("DELETE", "/api/code/repos", query={"path": [os.path.join(self.home, "proj")]})
        self.assertEqual(h.status, 404)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "proj")))
        self.assertTrue(codemode.remove_repo(job["path"]))
        self.assertFalse(os.path.exists(job["path"]))
        self.assertNotIn(job["path"], codemode.projects())

    def test_saving_folders_keeps_containers(self):
        fake, _ = self.fake_git()
        registered = []
        job = codemode.add_repo("octo/hello", run=fake, register=registered.append)
        self.assertTrue(wait(lambda: registered))
        _, h = run("PUT", "/api/code/projects", body={"projects": [os.path.join(self.home, "proj")]})
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(codemode.projects(), [os.path.join(self.home, "proj"), job["path"]])


class AgentColumn(unittest.TestCase):
    def test_old_code_sessions_table_gets_agent_qwen(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(os.path.join(d, "app.db"))
            db.execute("CREATE TABLE code_sessions (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT, "
                       "created REAL NOT NULL)")
            db.execute("INSERT INTO code_sessions VALUES ('old-session', 'a@x.com', '/p', 1.0)")
            db.commit()
            db.close()
            st = store.Store(d)
            self.assertEqual(st.code_session_agent("old-session"), "qwen")
            self.assertEqual(st.code_session_owner("old-session"), "a@x.com")
            st.claim_code_session("new-session", "a@x.com", "/p", "gemini")
            self.assertEqual(st.code_session_agent("new-session"), "gemini")
            self.assertIsNone(st.code_session_agent("missing"))
            self.assertEqual(store.Store(d).code_session_agent("new-session"), "gemini")    # migrated once, kept


class Prefs(Base):
    def test_unfiltered_follows_the_models_config_not_what_is_loaded(self):
        with mock.patch.object(codemode, "unfiltered_ids", return_value=["gemma", "qwen4-35b-a3b"]):
            self.assertEqual(codemode.unfiltered_name("gemma"), "gemma-unfiltered")
            self.assertEqual(codemode.unfiltered_name("gemma-unfiltered"), "gemma-unfiltered")
            self.assertIsNone(codemode.unfiltered_name("openai/gpt"))
            # picking a model with adapters leaves the switch alone; one without turns it off
            self.assertNotIn("unfiltered", codemode._validate_prefs_patch({"model": "gemma"})[0])
            self.assertIs(codemode._validate_prefs_patch({"model": "openai/gpt"})[0]["unfiltered"], False)
            self.assertIs(codemode._validate_prefs_patch({"model": "gemma-unfiltered"})[0]["unfiltered"], True)
            patch = codemode._validate_prefs_patch({"model": "gemma", "unfiltered": True})[0]
            self.assertEqual((patch["model"], patch["unfiltered"]), ("gemma", True))
            self.assertEqual(codemode._model_for({"model": "gemma", "unfiltered": True}), "gemma-unfiltered")
            self.assertEqual(codemode._model_for({"model": "openai/gpt", "unfiltered": True}), "openai/gpt")
            self.assertEqual(codemode._model_for({"unfiltered": True}), codemode.code_models(codemode._cfg)["unfiltered"])
            with mock.patch.object(codemode, "_agent_model_ids", return_value={"models": ["gemma", "openai/gpt"]}):
                self.assertEqual(codemode._agent_models("native", True),
                                 {"models": ["gemma", "openai/gpt"], "unfiltered_models": ["gemma"]})


    def test_file_prefs_roundtrip(self):
        fp = codemode.FilePrefs(os.path.join(self.code_home, "p.json"))
        self.assertIsNone(fp.get("a"))
        fp.put("a", {"mode": "full"})
        self.assertEqual(codemode.FilePrefs(fp.path).get("a"), {"mode": "full"})


def wait(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class FakeDaemon:
    """An in-process `qwen serve`: makes sessions, records prompts and votes; no event stream."""

    def __init__(self):
        self.made, self.prompts, self.votes, self.deleted = [], [], [], []
        self.cwd = {}

    def call(self, method, path, body=None, timeout=15, headers=None):
        if path == "/session":
            sid = f"sess-{len(self.made) + 1:08d}"
            self.made.append(sid)
            self.cwd[sid] = body["cwd"]
            return 200, {"sessionId": sid, "clientId": "c", "workspaceCwd": body["cwd"]}
        if path.startswith("/workspace/") and "/sessions?" in path:
            ws = urllib.parse.unquote(path[len("/workspace/"):].split("/sessions?")[0])
            return 200, {"sessions": [{"sessionId": i, "updatedAt": str(n)} for n, i in enumerate(self.made)
                                      if self.cwd[i] == ws]}
        if path.endswith("/prompt"):
            self.prompts.append((path.split("/")[2], body))
            return 202, {}
        if "/permission/" in path:
            self.votes.append(path.rsplit("/", 1)[1])
            return 200, {}
        if path.endswith("/load"):
            return 200, {"sessionId": path.split("/")[2]}
        if path.endswith("/sessions/delete"):
            self.deleted.extend(body["sessionIds"])
            return 200, {"removed": body["sessionIds"]}
        return 200, {}

    def stream(self, path, last_id=None):
        raise code_bridge.DaemonDown("no stream here")


OPTS = [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]
A, B, BOSS = "a@x.com", "b@x.com", "boss@x.com"


class Ownership(Base):
    """A Code session belongs to the account that created it."""

    def setUp(self, **cfg):
        super().setUp()
        self.proj = os.path.join(self.home, "Qwen Code")
        codemode.configure(dict({"code_users": [A, B, BOSS], "code_project_roots": [self.home], "admins": [BOSS], "code_daemon": "http://127.0.0.1:9",
                                 "code_home": self.code_home, "code_service": None, "require_access": True,
                                 "code_containers": os.path.join(self.root, "containers")}, **cfg),
                           self.store, home=self.home)
        self.fake = FakeDaemon()
        codemode._hub = code_bridge.Hub(code_agents.QwenAdapter(http=self.fake), ceiling=codemode._session_ceiling,
                                        agent_of=codemode._agent_of)

    def new(self, email, prefs=None):
        _, h = run("POST", "/api/code/sessions", body={"project": self.proj, "prefs": prefs}, email=email)
        self.assertEqual(h.status, 200, h.body)
        return h.body

    def ids(self, email, project="all"):
        _, h = run("GET", "/api/code/sessions", {"project": [project]}, email=email)
        self.assertEqual(h.status, 200, h.body)
        return [s["id"] for s in h.body["sessions"]]

    def test_list_shows_only_own_sessions(self):
        a, b = self.new(A)["id"], self.new(B)["id"]
        self.assertEqual(self.ids(A), [a])
        self.assertEqual(self.ids(B), [b])
        self.assertEqual(self.ids(B, self.proj), [b])
        _, h = run("GET", "/api/code/sessions", {"project": ["all"]}, email=BOSS)
        self.assertEqual({s["id"]: s["owner"] for s in h.body["sessions"]}, {a: A, b: B})

    def test_other_user_cannot_open_prompt_answer_or_change(self):
        sid = self.new(A)["id"]
        codemode.hub().adapter()._st(sid).options["r1"] = OPTS
        codemode.hub().get(sid).pending["r1"] = {"intent": code_agents.normalize_qwen({})}
        base = f"/api/code/sessions/{sid}"
        for method, path, body in [("GET", base + "/events", None), ("GET", base + "/state", None),
                                   ("POST", base + "/prompt", {"text": "hi", "project": self.proj}),
                                   ("POST", base + "/answer", {"requestId": "r1", "allow": True}),
                                   ("POST", base + "/settings", {"mode": "full"}),
                                   ("POST", base + "/cancel", {}), ("POST", base + "/attachments", None),
                                   ("DELETE", base, None)]:
            _, h = run(method, path, {"project": [self.proj]}, body=body, email=B)
            self.assertEqual(h.status, 403, (method, path, h.body))
            self.assertIn("belongs to someone else", h.body["error"])
        self.assertEqual((self.fake.prompts, self.fake.votes, self.fake.deleted), ([], [], []))
        self.assertIn("r1", codemode.hub().get(sid).pending)
        self.assertEqual(codemode.hub().get(sid).prefs["mode"], "manual")
        # the owner still can
        _, h = run("POST", base + "/answer", body={"requestId": "r1", "allow": True}, email=A)
        self.assertEqual(h.status, 200, h.body)
        _, h = run("POST", base + "/prompt", body={"text": "hi", "project": self.proj}, email=A)
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual([p[0] for p in self.fake.prompts], [sid])

    def test_claim_never_steals(self):
        sid = self.new(A)["id"]
        run("POST", f"/api/code/sessions/{sid}/prompt", body={"text": "hi", "project": self.proj}, email=B)
        self.assertEqual(codemode._claim(sid, B), A)
        self.assertEqual(codemode._owner_of(sid), A)
        self.assertEqual(store.Store(os.path.join(self.root, "data")).code_session_owner(sid), A)   # kept on disk

    def test_admin_may_watch_but_not_work_in_someone_elses_session(self):
        sid = self.new(A)["id"]
        _, h = run("GET", f"/api/code/sessions/{sid}/state", email=BOSS)
        self.assertEqual(h.status, 200)
        _, h = run("POST", f"/api/code/sessions/{sid}/prompt", body={"text": "hi", "project": self.proj}, email=BOSS)
        self.assertEqual(h.status, 403)
        _, h = run("POST", f"/api/code/sessions/{sid}/owner", body={"owner": B}, email=BOSS)
        self.assertEqual(h.status, 409)
        self.assertEqual(codemode._owner_of(sid), A)

    def test_sessions_with_no_owner(self):
        old = codemode.hub().open_new(self.proj)        # from before owners were kept
        self.assertNotIn(old.id, self.ids(A))
        _, h = run("GET", f"/api/code/sessions/{old.id}/state", email=A)
        self.assertEqual(h.status, 403)
        self.assertIn("admin", h.body["error"])
        _, h = run("POST", f"/api/code/sessions/{old.id}/owner", body={"owner": A}, email=B)
        self.assertEqual(h.status, 403)
        _, h = run("GET", "/api/code/sessions", {"project": ["all"]}, email=BOSS)
        self.assertEqual([(s["id"], s["owner"]) for s in h.body["sessions"]], [(old.id, None)])
        _, h = run("POST", f"/api/code/sessions/{old.id}/owner", body={"owner": "stranger@x.com"}, email=BOSS)
        self.assertEqual(h.status, 400)
        _, h = run("POST", f"/api/code/sessions/{old.id}/owner", body={"owner": A}, email=BOSS)
        self.assertEqual(h.status, 200)
        self.assertEqual(self.ids(A), [old.id])
        # an admin who works in one with no owner adopts it
        other = codemode.hub().open_new(self.proj)
        _, h = run("POST", f"/api/code/sessions/{other.id}/prompt", body={"text": "hi", "project": self.proj},
                   email=BOSS)
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(codemode._owner_of(other.id), BOSS)

    def test_owners_recorded_by_notifications_are_carried_over(self):
        class N:
            code_owners = {"legacy-session-1": A, "legacy-session-2": B}
        self.store.claim_code_session("legacy-session-2", A)
        codemode.configure({"code_users": [A, B], "code_home": self.code_home, "require_access": True},
                           self.store, home=self.home, notifier=N())
        self.assertEqual(codemode._owner_of("legacy-session-1"), A)
        self.assertEqual(codemode._owner_of("legacy-session-2"), A)

    def test_session_records_its_agent(self):
        got = self.new(A)
        self.assertEqual(got["agent"], "qwen")
        self.assertEqual(self.store.code_session_agent(got["id"]), "qwen")
        self.assertEqual(codemode.hub().adapter_for(got["id"]).name, "qwen")
        _, h = run("POST", "/api/code/sessions", body={"project": self.proj, "agent": "nope"}, email=A)
        self.assertEqual(h.status, 400)
        _, h = run("POST", "/api/code/sessions", body={"project": self.proj, "agent": ["qwen"]}, email=A)
        self.assertEqual(h.status, 400)
        _, h = run("GET", "/api/code/status", email=A)
        self.assertEqual(h.body["agent"], "qwen")
        self.assertEqual([(a["name"], a["capabilities"]["images"]) for a in h.body["agents"]], [("qwen", True)])

    def test_delete_forgets_owner(self):
        sid = self.new(A)["id"]
        _, h = run("DELETE", f"/api/code/sessions/{sid}", {"project": [self.proj]}, email=A)
        self.assertEqual(h.status, 200, h.body)
        self.assertIsNone(codemode._owner_of(sid))


class ModeCeiling(Ownership):
    """code_max_mode caps non-admins; the server holds to it whatever the page sends."""

    def setUp(self):
        super().setUp(code_max_mode="auto", code_user_max_mode={"A@x.com": "manual"})

    def test_status_reports_the_ceiling(self):
        for email, want in [(A, "manual"), (B, "auto"), (BOSS, "full")]:
            _, h = run("GET", "/api/code/status", email=email)
            self.assertEqual(h.body["max_mode"], want, email)

    def test_new_session_settings_and_prompt_are_clamped(self):
        got = self.new(B, {"mode": "full"})
        self.assertEqual(got["prefs"]["mode"], "auto")
        sid = got["id"]
        _, h = run("POST", f"/api/code/sessions/{sid}/settings", body={"mode": "full"}, email=B)
        self.assertEqual(h.body["prefs"]["mode"], "auto")
        run("POST", f"/api/code/sessions/{sid}/prompt", body={"text": "x", "prefs": {"mode": "full"}}, email=B)
        self.assertEqual(codemode.hub().get(sid).prefs["mode"], "auto")
        self.assertEqual(self.new(A, {"mode": "full"})["prefs"]["mode"], "manual")
        self.assertEqual(self.new(BOSS, {"mode": "full"})["prefs"]["mode"], "full")

    def test_saved_full_mode_is_lowered_when_reopened(self):
        sid = self.new(B)["id"]
        codemode.hub().prefs.put(sid, {"mode": "full", "effort": "low", "unfiltered": False})
        codemode.hub().get(sid).alive = False
        s = codemode.hub().open(sid, self.proj)
        self.assertEqual(s.prefs["mode"], "auto")


class ProjectSharing(Ownership):
    """Projects are private to the account that added them until shared; enforced on every route.
    (Ownership's own tests run here again, with a second project present.)"""

    def setUp(self):
        super().setUp()
        self.mine = os.path.join(self.home, "proj")
        _, h = run("PUT", "/api/code/projects", body={"projects": [self.proj, self.mine]}, email=A)
        self.assertEqual(h.status, 200, h.body)

    def paths(self, email):
        _, h = run("GET", "/api/code/status", email=email)
        return {p["path"]: p for p in h.body["projects"]}

    def share(self, email, shared, path=None, **kw):
        _, h = run("PUT", "/api/code/projects/access", body=dict({"path": path or self.mine, "shared": shared}, **kw),
                   email=email)
        return h

    def test_new_project_is_private_to_its_creator(self):
        self.assertEqual(self.paths(A)[self.mine]["who"], "Only you")
        self.assertTrue(self.paths(A)[self.mine]["manage"])
        self.assertNotIn(self.mine, self.paths(B))
        self.assertIn(self.mine, self.paths(BOSS))                 # admins see every project
        for method, path, query, body in [("POST", "/api/code/sessions", None, {"project": self.mine}),
                                          ("GET", "/api/code/sessions", {"project": [self.mine]}, None)]:
            _, h = run(method, path, query, body=body, email=B)
            self.assertEqual(h.status, 400, (method, path))
        self.assertEqual(self.share(B, "everyone").status, 404)   # can't even see it to share it

    def test_share_with_a_person_then_take_it_back(self):
        h = self.share(A, [B])
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(h.body["who"], "You and b@x.com")
        self.assertIn(self.mine, self.paths(B))
        self.assertFalse(self.paths(B)[self.mine]["manage"])
        self.assertEqual(self.share(B, "everyone").status, 403)   # only owner or admin shares
        _, h = run("POST", "/api/code/sessions", body={"project": self.mine}, email=B)
        self.assertEqual(h.status, 200, h.body)
        sid = h.body["id"]
        self.assertEqual(self.share(A, "private").status, 200)
        self.assertNotIn(sid, self.ids(B))
        for method, path, body in [("GET", f"/api/code/sessions/{sid}/state", None),
                                   ("POST", f"/api/code/sessions/{sid}/prompt", {"text": "hi", "project": self.mine}),
                                   ("DELETE", f"/api/code/sessions/{sid}", None)]:
            _, h = run(method, path, {"project": [self.mine]}, body=body, email=B)
            self.assertIn(h.status, (400, 403), (method, path, h.body))
        self.assertEqual(self.fake.prompts, [])

    def test_shared_user_cannot_remove_it_and_unknown_people_refused(self):
        self.share(A, [B])
        _, h = run("PUT", "/api/code/projects", body={"projects": [self.proj]}, email=B)
        self.assertEqual(h.status, 403)
        self.assertIn(self.mine, codemode.projects())
        self.assertEqual(self.share(A, ["stranger@x.com"]).status, 400)
        self.assertEqual(self.share(A, "everyone", owner=B).status, 403)   # giving it away is for admins
        # projects B can't see are kept when B saves its own list
        self.share(A, "private")
        _, h = run("PUT", "/api/code/projects", body={"projects": [self.proj]}, email=B)
        self.assertEqual(h.status, 200, h.body)
        self.assertIn(self.mine, codemode.projects())

    def test_legacy_projects_are_everyones_until_an_admin_assigns_them(self):
        legacy = self.paths(B)[self.proj]
        self.assertEqual((legacy["owner"], legacy["shared"], legacy["legacy"], legacy["who"]), (None, ["*"], True, "Everyone"))
        self.assertFalse(legacy["manage"])
        _, h = run("PUT", "/api/code/projects", body={"projects": [self.mine]}, email=A)
        self.assertEqual(h.status, 403)                           # nobody owns it yet: an admin decides
        self.assertEqual(self.share(BOSS, [B], path=self.proj, owner=A).status, 200)
        self.assertIn(self.proj, self.paths(B))
        self.assertTrue(self.paths(A)[self.proj]["manage"])
        self.assertEqual(self.store.code_projects()[self.proj], {"owner": A, "shared": [B]})

    def test_cloned_repo_is_private_to_who_asked(self):
        def fake(cmd, **kw):
            if "clone" in cmd:
                os.makedirs(os.path.join(cmd[-1], ".git"))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        job = codemode.add_repo("octo/hi", run=fake, register=lambda p: None, owner=A)
        self.assertTrue(wait(lambda: job["path"] in codemode.projects()))
        self.assertIn(job["path"], self.paths(A))
        self.assertNotIn(job["path"], self.paths(B))
        _, h = run("DELETE", "/api/code/repos", {"path": [job["path"]]}, email=B)
        self.assertEqual(h.status, 404)
        self.assertTrue(os.path.isdir(job["path"]))

    def rename(self, email, name, path=None):
        _, h = run("PUT", "/api/code/projects/name", body={"path": path or self.mine, "name": name}, email=email)
        return h

    def test_rename_sets_a_display_name_and_blank_restores_it(self):
        self.assertIsNone(self.paths(A)[self.mine]["label"])
        h = self.rename(A, "  My   app ")
        self.assertEqual((h.status, h.body["label"]), (200, "My app"), h.body)
        self.assertEqual(self.paths(A)[self.mine]["label"], "My app")
        self.assertEqual(self.paths(A)[self.mine]["path"], self.mine)    # the folder is untouched
        self.assertTrue(os.path.isdir(self.mine))
        self.assertEqual(self.rename(A, "x" * 81).status, 400)
        self.assertEqual(self.rename(A, 5).status, 400)
        self.assertEqual(self.rename(A, "").status, 200)
        self.assertIsNone(self.paths(A)[self.mine]["label"])

    def test_only_owner_or_admin_renames_and_removal_forgets_the_name(self):
        self.assertEqual(self.rename(B, "Nope").status, 404)
        self.share(A, [B])
        self.assertEqual(self.rename(B, "Nope").status, 403)
        self.assertEqual(self.rename(BOSS, "Boss pick").status, 200)
        self.assertEqual(self.paths(B)[self.mine]["label"], "Boss pick")
        _, h = run("PUT", "/api/code/projects", body={"projects": [self.proj]}, email=A)
        self.assertEqual(h.status, 200, h.body)
        _, h = run("PUT", "/api/code/projects", body={"projects": [self.proj, self.mine]}, email=A)
        self.assertEqual(h.status, 200, h.body)
        self.assertIsNone(self.paths(A)[self.mine]["label"])

    def test_renaming_a_legacy_project_keeps_it_everyones(self):
        self.assertEqual(self.rename(BOSS, "Shared", path=self.proj).status, 200)
        got = self.paths(B)[self.proj]
        self.assertEqual((got["label"], got["legacy"], got["who"]), ("Shared", True, "Everyone"))

    def test_sandbox_hides_every_other_project(self):
        box = codemode.sandbox_box()
        others = box.others(self.mine)
        self.assertIn(self.proj, others)
        from shiel.code import code_sandbox
        plan = code_sandbox.plan(self.mine, self.root, self.root, box.settings, home=self.home, others=others,
                                 protect=box.protect)
        self.assertIn(os.path.realpath(self.proj), plan.deny)
        self.assertNotIn(os.path.realpath(self.mine), plan.deny)
        self.assertIn(os.path.realpath(self.store.root), plan.deny)

    def test_session_state_says_shared_daemon_is_not_protected(self):
        sid = self.new(A)["id"]
        _, h = run("GET", f"/api/code/sessions/{sid}/state", email=A)
        self.assertEqual(h.body["protection"]["label"], "Not sandboxed")
        _, h = run("GET", "/api/code/status", email=BOSS)
        self.assertIn("mode", h.body["sandbox"])
        _, h = run("GET", "/api/code/status", email=A)
        # non-admins see whether Code is sandboxed (L0.7), but not the admin details
        self.assertEqual(set(h.body["sandbox"]), {"on", "label", "detail"})

    def test_session_history_snapshot(self):
        sid = self.new(A)["id"]
        s = codemode.hub().get(sid)
        s.add({"type": "user_chunk", "text": "hello offline"})
        s.add({"type": "message_chunk", "text": "world"})
        _, h = run("GET", f"/api/code/sessions/{sid}/history", query={"project": [self.proj]}, email=A)
        self.assertEqual(h.status, 200, h.body)
        self.assertEqual(h.body["state"]["id"], sid)
        texts = [f.get("text") for f in h.body["frames"] if f.get("type") in ("user_chunk", "message_chunk")]
        self.assertEqual(texts, ["hello offline", "world"])
        last_n = h.body["frames"][-1]["n"]
        _, h2 = run("GET", f"/api/code/sessions/{sid}/history",
                    query={"project": [self.proj], "from": [str(last_n)], "epoch": [h.body["state"]["epoch"]]}, email=A)
        self.assertEqual(h2.status, 200)
        self.assertEqual(h2.body["frames"], [])
        self.assertFalse(h2.body["reset"])
        _, denied = run("GET", f"/api/code/sessions/{sid}/history", query={"project": [self.proj]}, email=B)
        self.assertEqual(denied.status, 403)
