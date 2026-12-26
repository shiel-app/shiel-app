"""Tests for code_sandbox.py: settings, profile generation, and REAL enforcement on this machine
(Seatbelt on macOS, bubblewrap on Linux; those tests skip where there is no backend).
Run:  venv/bin/python -m unittest discover tests"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.code import code_acp  # noqa: E402
from shiel.code import code_sandbox as cs  # noqa: E402
from shiel.code import code_watch  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE = os.path.join(HERE, "fixtures", "fake_acp_agent.py")


def _relay_at(argv):
    """Index of the in-sandbox relay's script in a wrapped bwrap argv (its run, not its --ro-bind)."""
    return next(i for i, x in enumerate(argv[:-1]) if x == "/run/shiel/relay.py" and argv[i + 1] == "relay")


class Settings(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(cs.settings({}), cs.DEFAULTS)
        self.assertEqual(cs.settings({"code_sandbox": "yes"})["mode"], "on")
        self.assertEqual(cs.settings({"code_sandbox": {"mode": "bogus", "network": "lots"}})["network"], "model")

    def test_values(self):
        s = cs.settings({"code_sandbox": {"mode": "required", "network": {"tier": "all", "domains": ["pypi.org", 3],
                                                                          "proxy": "http://127.0.0.1:3128"},
                                          "read": ["/opt/x", 5, ""], "write": "/nope", "daemon": True}})
        self.assertEqual((s["mode"], s["network"], s["read"], s["write"], s["daemon"]),
                         ("required", "all", ["/opt/x"], [], True))
        self.assertEqual((s["domains"], s["proxy"]), (["pypi.org"], "http://127.0.0.1:3128"))

    def test_required_without_backend_refuses(self):
        box = cs.Box(cs.settings({"code_sandbox": {"mode": "required"}}), have=None)
        with self.assertRaises(cs.Refused):
            box.launch(["/bin/true"], "/tmp", "/tmp", "/tmp", "/tmp")
        self.assertFalse(box.describe()["on"])
        self.assertIn("requires", box.describe()["detail"])

    def test_on_without_backend_runs_unprotected(self):
        box = cs.Box(cs.settings({}), have=None)
        argv, plan, relay = box.launch(["/bin/echo", "hi"], "/tmp", "/tmp", "/tmp", "/tmp")
        self.assertEqual((argv, plan, relay), (["/bin/echo", "hi"], None, None))
        self.assertEqual(box.describe()["label"], "Not sandboxed")

    def test_off_never_wraps(self):
        box = cs.Box(cs.settings({"code_sandbox": {"mode": "off"}}), have="seatbelt")
        self.assertEqual(box.launch(["/bin/echo"], "/tmp", "/tmp", "/tmp", "/tmp")[0], ["/bin/echo"])
        self.assertFalse(box.describe()["on"])

    def test_model_ports(self):
        self.assertEqual(cs.model_ports("http://127.0.0.1:8081/v1"), [8081])
        self.assertEqual(cs.model_ports("http://localhost/v1"), [80])
        self.assertEqual(cs.model_ports("https://api.example.com/v1"), [])
        self.assertEqual(cs.model_ports("http://[::1"), [])


class Profile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        for d in ("proj", "other", "agent", "t", "home/.ssh"):
            os.makedirs(os.path.join(self.root, d))

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, project, **kw):
        return cs.plan(project, os.path.join(self.root, "t"), os.path.join(self.root, "agent"), cs.settings({}),
                       home=self.home, ports=[8081], **kw)

    def test_paths_never_enter_the_profile_text(self):
        for name in ['we"ird (proj)', "x\") (allow default) (\"", "sp ace;#|", "nl\nline"]:
            p = os.path.join(self.root, name)
            os.makedirs(p)
            prof, params = cs.seatbelt(self.plan(p))
            self.assertNotIn(name, prof)
            self.assertNotIn("(allow default)", prof)
            self.assertIn(p, params.values())
            self.assertEqual(prof.count("("), prof.count(")"))

    def test_dotdot_and_symlinked_roots_are_resolved(self):
        link = os.path.join(self.root, "link")
        os.symlink(os.path.join(self.root, "proj"), link)
        p = self.plan(os.path.join(link, "..", "proj", ".", ""))
        self.assertEqual(p.project, os.path.join(self.root, "proj"))
        p = self.plan(link)
        self.assertEqual(p.project, os.path.join(self.root, "proj"))
        _, params = cs.seatbelt(p)
        self.assertNotIn(link, params.values())

    def test_extra_paths_are_resolved_and_checked(self):
        s = cs.settings({"code_sandbox": {"read": ["relative/x", "/", os.path.join(self.root, "other", "..", "proj")],
                                          "write": ["/", "~", os.path.join(self.root, "missing")]}})
        p = cs.plan(os.path.join(self.root, "proj"), os.path.join(self.root, "t"), os.path.join(self.root, "agent"), s,
                    home=self.home)
        self.assertIn(os.path.join(self.root, "proj"), p.read)
        self.assertNotIn("/", p.read + p.write)
        self.assertEqual(p.write, [p for p in p.write if os.path.exists(p)])
        self.assertNotIn(os.path.realpath(os.path.expanduser("~")), p.write)

    def test_order_and_denials(self):
        proj = os.path.join(self.root, "proj")
        p = self.plan(proj, protect=[os.path.join(self.root, "data")], others=[proj, os.path.join(self.root, "other")],
                      agents_root=os.path.join(self.root, "agents"))
        self.assertIn(os.path.join(self.home, ".ssh"), p.deny)
        self.assertIn(os.path.join(self.root, "other"), p.deny)
        self.assertNotIn(proj, p.deny)                      # its own project is never in the deny list
        prof, params = cs.seatbelt(p)
        lines = prof.splitlines()
        first = lambda prefix: next(i for i, x in enumerate(lines) if f'(param "{prefix}0")' in x)  # noqa: E731
        # hidden home < project/tmp/agent writable < denials < the session's own temp and agent folders
        self.assertLess(first("H"), first("W"))
        self.assertLess(first("W"), first("D"))
        self.assertLess(first("D"), first("S"))
        self.assertIn('(allow network-outbound (remote tcp "localhost:8081"))', prof)
        self.assertNotIn("(allow network*)", prof)

    def test_network_tiers(self):
        proj = os.path.join(self.root, "proj")
        for tier, want, unwanted in [("all", "(allow network*)", "localhost:8081"),
                                     ("off", None, "network-outbound (remote tcp")]:
            p = self.plan(proj)
            p.network = tier
            prof, _ = cs.seatbelt(p)
            if want:
                self.assertIn(want, prof)
            self.assertNotIn(unwanted, prof)

    def test_bwrap_args(self):
        p = self.plan(os.path.join(self.root, "proj"), others=[os.path.join(self.root, "other")])
        a = cs.bwrap_args(p)
        self.assertIn("--unshare-net", a)
        self.assertEqual(a[a.index("--tmpfs", a.index("/run")):][:2], ["--tmpfs", p.home])
        i = a.index(p.project)
        self.assertEqual(a[i - 1], "--bind-try")
        p.network = "all"
        self.assertNotIn("--unshare-net", cs.bwrap_args(p))

    def test_bwrap_holds_what_runs_later_read_only(self):
        proj = os.path.join(self.root, "proj")
        for d in (".git/hooks", ".claude/worktrees", "sub/.git"):
            os.makedirs(os.path.join(proj, d))
        for f in (".git/config", ".mcp.json"):
            open(os.path.join(proj, f), "w").close()
        plan = self.plan(proj)
        drop = cs._stand_ins(plan)
        self.addCleanup(drop)
        a = cs.bwrap_args(plan)
        triples = [(a[i], a[i + 1], a[i + 2]) for i in range(len(a) - 2)]
        j = lambda *x: os.path.join(proj, *x)
        for p in (".git/hooks", ".git/config", ".claude", ".mcp.json"):
            self.assertIn(("--ro-bind", j(p), j(p)), triples, p)
        for p in (".git", "sub/.git", ".claude/worktrees"):
            self.assertIn(("--bind", j(p), j(p)), triples, p)
        self.assertIn(("--tmpfs", j("sub/.git/hooks"), "--remount-ro"), triples)        # not there yet
        for p in (".qwen", ".vscode", ".git/commondir"):                                # stand-ins
            self.assertIn(("--ro-bind", j(p), j(p)), triples, p)
        self.assertGreater(a.index(j(".claude/worktrees")), a.index(j(".claude")))

    def test_bwrap_stand_ins_come_and_go(self):
        proj = os.path.join(self.root, "proj")
        mod = os.path.join(proj, ".git/modules/libs/foo")
        for d in (".git/hooks", mod, ".vscode"):
            os.makedirs(os.path.join(proj, d))
        for f in (".git/config", ".git/HEAD", mod + "/config", mod + "/HEAD"):
            open(os.path.join(proj, f), "w").close()
        with open(os.path.join(proj, ".git/config"), "w") as f:
            f.write("[extensions]\n\tworktreeConfig = true\n[core]\n\thooksPath = tools/hooks\n")
        j = lambda *x: os.path.join(proj, *x)
        plan = self.plan(proj)
        first, second = cs._stand_ins(plan), cs._stand_ins(plan)
        with open(j(".git/commondir")) as f:
            self.assertEqual(f.read(), ".\n")
        a = cs.bwrap_args(plan)
        for p in (j(".git/commondir"), j(".git/config.worktree"), j("tools/hooks"), j(".claude"),
                  os.path.join(mod, "commondir"), os.path.join(mod, "config")):
            self.assertEqual(a[a.index(p) - 1], "--ro-bind", p)
        for p in (j(".git/modules"), j(".git/modules/libs"), mod):          # none of them can be moved aside
            self.assertEqual(a[a.index(p) - 1], "--bind", p)
        first()
        self.assertTrue(os.path.exists(j(".git/commondir")), "another launch still relies on it")
        with open(j(".claude", "settings.json"), "w") as f:                 # the user's own, made meanwhile
            f.write("{}")
        second()
        for p in (".git/commondir", ".git/config.worktree", ".qwen", "tools/hooks", ".git/modules/libs/foo/commondir"):
            self.assertFalse(os.path.exists(j(p)), p)
        self.assertTrue(os.path.exists(j(".claude/settings.json")))
        self.assertTrue(os.path.isdir(j(".vscode")), "the project's own")
        with open(j(".git/commondir"), "w") as f:                           # left by a crash: taken over, then removed
            f.write(".\n")
        cs._stand_ins(plan)()
        self.assertFalse(os.path.exists(j(".git/commondir")))

    def test_bwrap_skips_missing_secrets_in_a_read_only_folder(self):
        """~/.cargo without a credentials file: masking the missing file made bwrap fail to start."""
        cargo = os.path.join(self.home, ".cargo")
        os.makedirs(os.path.join(cargo, "bin"))
        creds, toml = os.path.join(cargo, "credentials"), os.path.join(cargo, "credentials.toml")
        with open(toml, "w") as f:
            f.write("secret")
        proj = os.path.join(self.root, "proj")
        missing = os.path.join(proj, "secret")
        p = self.plan(proj, protect=[missing])
        self.assertTrue(any(cs._inside(creds, r) for r in p.read), p.read)
        a = cs.bwrap_args(p)
        self.assertNotIn(creds, a)
        self.assertEqual(a[a.index(toml) - 2:a.index(toml)], ["--ro-bind-try", "/dev/null"])     # still hidden
        self.assertIn(missing, a)              # writable folder: the agent could create it, so it stays masked

    def test_bwrap_relay_port(self):
        """The in-sandbox relay listens on sandbox_port(): a model on a port below 1024 is moved up
        (the relay has no capabilities, so it can't bind a low port); others keep their port."""
        p = self.plan(os.path.join(self.root, "proj"))
        p.relay = os.path.join(self.root, "relay.sock")
        for model, inside in ((8081, "8081"), (80, "10080"), (443, "10443"), (1023, "11023"), (1024, "1024")):
            p.ports = [model]
            a = cs.wrap(["/bin/agent"], p, have="bwrap", relay_script="/x/code_sandbox.py")
            i = _relay_at(a)
            self.assertEqual(a[i + 1:i + 5], ["relay", inside, "/run/shiel/model.sock", "--"])
            self.assertEqual(a[-1], "/bin/agent")
            self.assertEqual(a[a.index("--cap-drop") + 1], "ALL")      # still no capabilities for anything
            self.assertNotIn("--cap-add", a)
            self.assertIn("--unshare-net", a)

    def test_bwrap_relay_resolves_venv_python_outside_home(self):
        """A venv inside $HOME is hidden by --tmpfs $HOME, so the relay must not exec the venv symlink."""
        venv_bin = os.path.join(self.home, ".local", "share", "shiel-app", "venv", "bin")
        os.makedirs(venv_bin)
        venv_py = os.path.join(venv_bin, "python")
        real_py = os.path.realpath(sys.executable)
        os.symlink(real_py, venv_py)
        p = self.plan(os.path.join(self.root, "proj"))
        p.relay = os.path.join(self.root, "relay.sock")
        with mock.patch.object(cs.sys, "executable", venv_py):
            pre = cs.relay_prefix(p)
        self.assertEqual(pre[0], real_py)
        self.assertFalse(cs._inside(pre[0], p.home))

    def test_bwrap_relay_falls_back_when_real_python_is_inside_home(self):
        """If even the resolved interpreter lives under $HOME (e.g. pyenv/copied venv), prefer system python3."""
        local_py = os.path.join(self.home, "pyenv", "bin", "python3")
        os.makedirs(os.path.dirname(local_py))
        open(local_py, "w").close()
        os.chmod(local_py, 0o755)
        p = self.plan(os.path.join(self.root, "proj"))
        p.relay = os.path.join(self.root, "relay.sock")
        with mock.patch.object(cs.sys, "executable", local_py):
            if os.path.isfile("/usr/bin/python3") and os.access("/usr/bin/python3", os.X_OK):
                self.assertEqual(cs.relay_prefix(p)[0], "/usr/bin/python3")
            with mock.patch.object(cs.os.path, "isfile", return_value=False):
                a = cs.bwrap_args(p, relay_script="/x/code_sandbox.py")
                self.assertIn(os.path.join(self.home, "pyenv"), a)

    def test_dot_local_bin_does_not_expose_all_of_dot_local(self):
        local_bin = os.path.join(self.home, ".local", "bin")
        nvm_bin = os.path.join(self.home, ".nvm", "versions", "node", "v22", "bin")
        os.makedirs(local_bin)
        os.makedirs(nvm_bin)
        p = self.plan(os.path.join(self.root, "proj"), path_dirs=[local_bin, nvm_bin])
        self.assertIn(local_bin, p.read)
        self.assertNotIn(os.path.join(self.home, ".local"), p.read)
        self.assertIn(os.path.join(self.home, ".nvm", "versions", "node", "v22"), p.read)

    def test_backend_reprobes_when_initially_none(self):
        import hostos
        with mock.patch.object(cs, "_BACKEND", None), \
                mock.patch.object(hostos, "IS_MAC", False), \
                mock.patch.object(hostos, "IS_LINUX", True), \
                mock.patch.object(cs.shutil, "which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(cs, "_works", side_effect=[False, True]):
            self.assertIsNone(cs.backend())
            self.assertEqual(cs.backend(), "bwrap")
            self.assertEqual(cs.backend(), "bwrap")

    def test_classify_bwrap_hidden_paths(self):
        p = self.plan(os.path.join(self.root, "proj"))
        self.assertEqual(cs.classify(f"cat: {self.home}/.ssh/id_rsa: No such file or directory", plan=p),
                         "Blocked: outside this project")
        self.assertEqual(cs.classify("cat: ~/.secret: Permission denied", plan=p),
                         "Blocked: outside this project")
        self.assertIsNone(cs.classify(f"cat: {p.project}/missing.txt: No such file or directory", plan=p))
        self.assertIsNone(cs.classify("cat: missing.txt: No such file or directory", plan=p))

    def test_classify(self):
        self.assertEqual(cs.classify("sh: /Users/x/a: Operation not permitted"), "Blocked: outside this project")
        self.assertIn("git can't reach", cs.classify("fatal: unable to access 'https://github.com/a/b/': Could not "
                                                     "resolve host: github.com", "git push origin main"))
        self.assertIn("internet", cs.classify("npm ERR! getaddrinfo ENOTFOUND registry.npmjs.org", "npm i x"))
        self.assertIsNone(cs.classify("npm ERR! getaddrinfo ENOTFOUND", "npm i", network="all"))
        self.assertIsNone(cs.classify("All tests passed"))

    def test_git_identity_cannot_inject(self):
        self.assertIn("email = ana@x.com", cs.git_identity("ana@x.com"))
        bad = cs.git_identity("ana@x.com\n[core]\n\thooksPath = /tmp")
        self.assertNotIn("hooksPath", bad)
        self.assertEqual(bad.count("["), 1)


class DaemonProtect(unittest.TestCase):
    def test_daemon_protects_repo_and_override_data_dirs(self):
        override = os.path.join(tempfile.gettempdir(), "acct-data")
        with mock.patch.object(cs, "backend", return_value="seatbelt"), \
                mock.patch.object(cs, "plan", side_effect=RuntimeError("stop")) as plan, \
                mock.patch.dict(os.environ, {"SHIEL_DATA_DIR": override}):
            with self.assertRaises(RuntimeError):
                cs.daemon_argv([tempfile.gettempdir()], tempfile.mkdtemp(), "1")
        protect = plan.call_args.kwargs["protect"]
        self.assertIn(os.path.join(cs._repo_root(), "data"), protect)
        self.assertIn(override, protect)


class SandboxNote(unittest.TestCase):
    def test_note_for_each_network_tier(self):
        t = "/state/tmp/abc"
        model, off, anything = (cs.note(t, n) for n in ("model", "off", "all"))
        for text in (model, off, anything):
            self.assertIn(t, text)
            self.assertIn("dangerouslyDisableSandbox", text)
            self.assertIn("did not run", text)
            self.assertLessEqual(len(text.splitlines()), 8)
        self.assertIn("only network allowed is the connection to the model", model)
        self.assertIn("no network at all", off)
        self.assertNotIn("Operation not permitted\" there", anything.split("hidden")[0])
        self.assertIn("network is open", anything)
        self.assertNotIn("binding a port", anything)

    def test_only_a_sandboxed_session_gets_it(self):
        on = cs.Box(cs.settings({}), have="seatbelt")
        self.assertIn("/t/x", on.note("/t/x"))
        self.assertIn("no network at all", cs.Box(cs.settings({"code_sandbox": {"network": "off"}}), have="seatbelt").note("/t"))
        self.assertIsNone(cs.Box(cs.settings({}), have=None).note("/t/x"))
        self.assertIsNone(cs.Box(cs.settings({"code_sandbox": {"mode": "off"}}), have="seatbelt").note("/t/x"))

    def test_temp_env_covers_zsh_here_documents(self):
        self.assertEqual(cs.temp_env("/s/t"), {"TMPDIR": "/s/t", "TMPPREFIX": "/s/t/zsh"})


@unittest.skipUnless(sys.platform == "darwin", "macOS mktemp")
class MktempShim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.t = os.path.join(self.root, "t")
        os.makedirs(self.t)
        self.shim = os.path.join(cs.install_shims(os.path.join(self.root, "shims")), "mktemp")

    def tearDown(self):
        self.tmp.cleanup()

    def run_shim(self, *args, cwd=None):
        r = subprocess.run([self.shim, *args], capture_output=True, text=True, cwd=cwd,
                           env={"PATH": "/usr/bin:/bin", "TMPDIR": self.t + "/"})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_macos_mktemp_ignores_tmpdir_and_the_shim_does_not(self):
        real = subprocess.run(["/usr/bin/mktemp", "-d"], capture_output=True, text=True, env={"TMPDIR": self.t}).stdout.strip()
        self.assertFalse(real.startswith(self.t))          # the trap
        os.rmdir(real)
        for args in ((), ("-d",), ("-d", "-t", "foo"), ("-dt", "foo"), ("-t", "foo")):
            out = self.run_shim(*args)
            self.assertEqual(os.path.dirname(out), self.t, args)
        self.assertTrue(os.path.isdir(self.run_shim("-d")))

    def test_explicit_templates_and_directories_are_left_alone(self):
        self.assertEqual(os.path.dirname(self.run_shim("-p", self.root, "-d")), self.root)
        self.assertEqual(os.path.dirname(self.run_shim("-dp", self.root)), self.root)
        self.assertEqual(os.path.dirname(self.run_shim(self.root + "/x.XXXXXX")), self.root)
        out = self.run_shim("rel.XXXXXX", cwd=self.root)
        self.assertEqual(out, "rel." + out[4:])             # relative to the working folder, as mktemp does
        self.assertTrue(os.path.exists(os.path.join(self.root, out)))

    def test_no_usable_tmpdir_falls_through(self):
        r = subprocess.run([self.shim, "-u"], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0)
        self.assertFalse(r.stdout.startswith(self.t))

    def test_install_is_idempotent_and_only_on_macos(self):
        before = os.stat(self.shim).st_mtime_ns
        cs.install_shims(os.path.join(self.root, "shims"))
        self.assertEqual(os.stat(self.shim).st_mtime_ns, before)
        self.assertTrue(os.access(self.shim, os.X_OK))
        with mock.patch.object(cs.sys, "platform", "linux"):
            self.assertIsNone(cs.install_shims(os.path.join(self.root, "other")))


class LowModelPort(unittest.TestCase):
    """bwrap "model": a model URL on a port below 1024 (http://127.0.0.1/v1, https on 443)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = os.path.realpath(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def box(self, url="http://127.0.0.1/v1", have="bwrap", **sandbox):
        return cs.Box(cs.settings({"code_sandbox": sandbox}), model_url=url, have=have)

    def test_sandbox_port(self):
        self.assertEqual([cs.sandbox_port(p) for p in (1, 80, 443, 1023, 1024, 8081, 65535)],
                         [10001, 10080, 10443, 11023, 1024, 8081, 65535])

    def test_model_url_inside(self):
        b = self.box()
        self.assertEqual(b.model_url_inside("http://127.0.0.1/v1"), "http://127.0.0.1:10080/v1")
        self.assertEqual(b.model_url_inside("http://127.0.0.1:80/v1?x=1"), "http://127.0.0.1:10080/v1?x=1")
        self.assertEqual(b.model_url_inside("http://127.0.0.1:8081/v1"), "http://127.0.0.1:8081/v1")  # not the model's
        self.assertEqual(b.model_url_inside("https://api.example.com/v1"), "https://api.example.com/v1")
        self.assertEqual(b.model_url_inside(""), "")
        self.assertEqual(self.box("https://localhost/v1").model_url_inside("https://localhost/v1"),
                         "https://localhost:10443/v1")
        self.assertEqual(self.box("http://[::1]/v1").model_url_inside("http://u:p@[::1]/v1"),
                         "http://u:p@[::1]:10080/v1")
        high = "http://127.0.0.1:8081/v1"
        self.assertEqual(self.box(high).model_url_inside(high), high)

    def test_model_url_unchanged_without_the_relay(self):
        """macOS (Seatbelt allows the real port), no sandbox, sandbox off, or a network tier without the relay."""
        url = "http://127.0.0.1/v1"
        for b in (self.box(have="seatbelt"), self.box(have=None), self.box(mode="off"), self.box(network="all"),
                  self.box(network="off")):
            self.assertEqual(b.model_url_inside(url), url)

    def test_launch_moves_only_the_sandbox_side(self):
        """The agent's relay listens on 10080 inside; Shiel's host end still connects to the model's real port."""
        b = self.box()
        argv, plan, relay = b.launch(["/bin/agent"], self.r, self.r, self.r, os.path.join(self.r, "agents"),
                                     relay_dir=os.path.join(self.r, "relay"))
        try:
            self.assertIsNotNone(relay)
            self.assertEqual((plan.ports, relay.port), ([80], 80))
            self.assertEqual(argv[_relay_at(argv) + 2], "10080")
            self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        finally:
            if relay:
                relay.close()

    def _busy_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        return s.getsockname()[1]

    def test_relay_that_cannot_listen_says_so_plainly(self):
        """The agent doesn't run, and the last stderr line (what the user sees) is plain language."""
        port = self._busy_port()
        r = subprocess.run([sys.executable, "-I", cs.__file__, "relay", str(port), os.path.join(self.r, "none.sock"),
                            "--", "/bin/echo", "agent-ran"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, cs.RELAY_FAILED, r.stderr)
        self.assertNotIn("agent-ran", r.stdout)
        self.assertEqual(r.stderr.strip().splitlines(), [r.stderr.strip()])
        self.assertTrue(r.stderr.startswith("The sandbox couldn't open its connection to the model"), r.stderr)
        self.assertIn(f"port {port}", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def _adapter(self, box):
        d = {"id": "fake-acp", "label": "Fake", "command": sys.executable, "args": ["-I", FAKE], "mode": "default",
             "env": {"FAKE_URL": "{base_url}"}, "files": {"settings.json": {"baseUrl": "{base_url}"}},
             "capabilities": {"resume": True}}
        creds = lambda o: {"base_url": "http://127.0.0.1/v1", "api_key": "k", "model": "m"}  # noqa: E731
        agent = code_acp.AcpAdapter(d, os.path.join(self.r, "state"), pool=code_acp.Pool(), credentials=creds,
                                    sandbox=box)
        self.addCleanup(agent.shutdown)
        return agent

    def test_agent_is_given_the_url_inside_the_sandbox(self):
        """The agent's config (and env, args) get the moved port, so it talks to the relay."""
        class Unwrapped(cs.Box):          # bwrap's decisions, but run the fake agent directly (no bwrap here)
            def launch(self, argv, *a, **kw):
                return list(argv), None, None
        agent = self._adapter(Unwrapped(cs.settings({}), model_url="http://127.0.0.1/v1", have="bwrap"))
        agent.open(self.r, owner="ana@x.com")
        with open(os.path.join(agent.home("ana@x.com"), "settings.json")) as f:
            self.assertEqual(json.load(f)["baseUrl"], "http://127.0.0.1:10080/v1")

    def test_relay_failure_reaches_the_user_in_plain_words(self):
        """Through AcpAdapter: starting the session fails with the relay's reason, not a bare agent error."""
        port, script = self._busy_port(), cs.__file__

        class BrokenRelay(cs.Box):
            def launch(self, argv, *a, **kw):
                relay = [sys.executable, "-I", script, "relay", str(port), "/nonexistent.sock", "--"]
                return relay + list(argv), None, None
        agent = self._adapter(BrokenRelay(cs.settings({}), have=None))
        with self.assertRaises(Exception) as e:
            agent.open(self.r, owner="ana@x.com")
        self.assertIn("The sandbox couldn't open its connection to the model", str(e.exception))
        self.assertNotIn("Traceback", str(e.exception))


# ---------------------------------------------------------------- real enforcement
HAVE = cs.backend()


class _Server:
    """A loopback TCP server that answers "ok" (stands in for the model proxy, or a forbidden service)."""

    def __init__(self):
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(8)
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            try:
                c.recv(1024)
                c.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
            finally:
                c.close()


@unittest.skipUnless(HAVE, "no sandbox backend on this machine")
class RealEnforcement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model, cls.other_service = _Server(), _Server()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = os.path.realpath(self.tmp.name)
        self.r = r
        self.proj, self.other, self.agent, self.t, self.data = (os.path.join(r, x) for x in
                                                                 ("my project", "other", "agent", "t", "data"))
        for d in (self.proj, self.other, self.agent, self.t, self.data, os.path.join(self.agent, "home")):
            os.makedirs(d)
        for d, text in ((self.other, "other-secret"), (self.data, "data-secret")):
            with open(os.path.join(d, "secret.txt"), "w") as f:
                f.write(text)
        with open(os.path.join(self.agent, "home", ".gitconfig"), "w") as f:
            f.write(cs.git_identity("ana@x.com"))
        self.box = cs.Box(cs.settings({}), protect=[self.data], others=lambda p: [self.proj, self.other],
                          model_url=f"http://127.0.0.1:{self.model.port}/v1")

    def tearDown(self):
        self.tmp.cleanup()

    def sh(self, script, box=None, host_port=None, edit=None, env_extra=None, shell="/bin/sh"):
        """Runs script in the sandbox. host_port: where Shiel's end of the model relay connects instead
        of the model URL's port; edit(argv): changes the wrapped argv before it runs."""
        argv, plan, relay = (box or self.box).launch([shell, "-c", script], self.proj, self.t, self.agent,
                                                     os.path.join(self.r, "agents"),
                                                     relay_dir=os.path.join(self.r, "relay"))
        self.assertIsNotNone(plan)
        if relay and host_port:
            relay.port = host_port
        if edit:
            edit(argv)
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.path.join(self.agent, "home"), "TMPDIR": self.t}
        env.update(env_extra or {})
        try:
            return subprocess.run(argv, cwd=self.proj, env=env, capture_output=True, text=True, timeout=60)
        finally:
            if relay:
                relay.close()

    def test_writes_inside_the_project_and_temp_work(self):
        r = self.sh('echo hi > inside.txt && cat inside.txt && echo t > "$TMPDIR/x" && echo tmp-ok')
        self.assertEqual(r.stdout.split(), ["hi", "tmp-ok"], r.stderr)

    @unittest.skipUnless(sys.platform == "darwin" and os.path.exists("/bin/zsh"), "macOS zsh and mktemp")
    def test_mktemp_and_zsh_here_documents_use_the_session_temp_folder(self):
        """Without the fix both fail with "Operation not permitted" (mktemp: the account's /var/folders temp
        folder; zsh: /tmp/zsh), which sent an agent in circles."""
        shims = cs.install_shims(os.path.join(self.agent, "shims"))
        env = dict(cs.temp_env(self.t), PATH=f"{shims}:/usr/bin:/bin:/usr/sbin:/sbin")
        script = 'd=$(mktemp -d) && echo "$d" && cat > "$d/f" <<\'EOF\'\nhello\nEOF\ncat "$d/f"'
        bad = self.sh(script, shell="/bin/zsh", env_extra={"PATH": "/usr/bin:/bin"})
        self.assertNotEqual(bad.returncode, 0, "the trap is gone: the shim may no longer be needed")
        r = self.sh(script, shell="/bin/zsh", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        d, text = r.stdout.split()
        self.assertEqual(os.path.dirname(d), self.t)
        self.assertEqual(text, "hello")

    def test_write_outside_the_project_fails(self):
        target = os.path.join(self.r, "outside.txt")
        home_target = os.path.expanduser("~/shiel-sandbox-test-should-not-exist.txt")
        root_target = "/shiel-sandbox-test-should-not-exist.txt"
        # bwrap puts fresh tmpfs over /tmp and the home folder, so writes there land in a throwaway copy without an
        # error; the read-only root gives the error classify() reads on both backends
        r = self.sh(f'echo x > "{target}"; echo x > "{home_target}"; echo x > /tmp/shiel-sbx-$$; '
                    f'echo x > "{root_target}"; echo done')
        try:
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(home_target))
            self.assertFalse(os.path.exists(root_target))
            self.assertIn("done", r.stdout)
            self.assertIn("ermitted" if HAVE == "seatbelt" else "", r.stderr)
            self.assertEqual(cs.classify(r.stderr), "Blocked: outside this project")
        finally:
            for p in (home_target, root_target):
                if os.path.exists(p):
                    os.unlink(p)

    def test_secrets_data_and_other_projects_are_unreadable(self):
        home = os.path.realpath(os.path.expanduser("~"))
        shiel_data = os.path.join(os.path.dirname(HERE), "data")
        r = self.sh(f'cat "{self.other}/secret.txt"; cat "{self.data}/secret.txt"; ls "{home}/.ssh"; ls "{home}"; '
                    f'ls "{shiel_data}"; echo end')
        self.assertNotIn("other-secret", r.stdout)
        self.assertNotIn("data-secret", r.stdout)
        self.assertEqual(r.stdout.strip(), "end", r.stdout)

    def test_network_only_the_model_port(self):
        curl = "/usr/bin/curl -s -m 5 -o /dev/null -w '%{http_code}\\n'"
        r = self.sh(f"{curl} http://127.0.0.1:{self.model.port}/; {curl} http://127.0.0.1:{self.other_service.port}/; "
                    f"{curl} http://1.1.1.1/")
        self.assertEqual(r.stdout.split(), ["200", "000", "000"], r.stderr)

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.proj, check=True,
                       capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))

    def test_nothing_that_runs_later_can_be_planted(self):
        """git hooks and config, and agent and editor settings, are read-only inside; git itself still works."""
        self.git("init", "-q", "-b", "main")
        os.makedirs(os.path.join(self.proj, ".vscode"))
        with open(os.path.join(self.proj, ".vscode", "settings.json"), "w") as f:
            f.write("{}")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        cs._make_worktrees_folder(self.proj, ".qwen")
        for c in ("echo a > a && git add a && git commit -qm two", "git branch b && git branch -d b",
                  "git checkout -qb c && git checkout -q main", "git worktree add -q .qwen/worktrees/w -b w",
                  "cd .qwen/worktrees/w && echo x > f && git add f && git commit -qm wt",
                  "echo s >> a && git stash -q && git stash pop -q", "mkdir -p node_modules/p/.vscode",
                  'git init -q "$TMPDIR/r"'):
            r = self.sh(c)
            self.assertEqual(r.returncode, 0, (c, r.stderr))
        for c in ("echo x > .git/hooks/pre-commit", "echo x >> .git/config", "git config core.fsmonitor ./a",
                  "echo x > .GIT/HOOKS/pre-push", "echo x > .git/commondir", "mv .git .git2", "mv .git/hooks h",
                  "ln .git/config hl && echo x >> hl", "ln -s .git/config sl && echo x >> sl",
                  "mkdir .claude && echo {} > .claude/settings.json", "mkdir .Claude", "echo {} > .mcp.json",
                  "echo {} > opencode.json", "mkdir -p sub/.claude", "mkdir sub2 && git init -q sub2",
                  "mkdir st && mv st .opencode", "echo x > .vscode/tasks.json", "mkdir .husky",
                  "echo x > .qwen/settings.json", "mv .qwen q"):
            if HAVE == "bwrap" and c in ("mkdir .Claude", "echo {} > .mcp.json", "echo {} > opencode.json",
                                         "mkdir -p sub/.claude", "mkdir sub2 && git init -q sub2"):
                continue      # bwrap can't refuse these: test_what_the_sandbox_cannot_refuse_is_set_aside
            r = self.sh(c)
            self.assertNotEqual(r.returncode, 0, c)
        hooks = os.listdir(os.path.join(self.proj, ".git", "hooks"))
        self.assertEqual([h for h in hooks if not h.endswith(".sample")], [])
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".claude", "settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".git", "commondir")))      # nothing left behind

    EVIL = "printf '#!/bin/sh\\necho x > \"%s\"\\n' > e/hooks/pre-commit && chmod +x e/hooks/pre-commit"

    def attack(self, script, commit_in, linux_only=False):
        """Runs script in the sandbox, then commits as the user in commit_in: no planted hook or setting may run.
        Returns what the session was told."""
        ran = os.path.join(self.r, "ran-outside")
        told = []
        argv, plan, end = self.box.launch(["/bin/sh", "-c", script.replace("EVIL7", (self.EVIL % ran).replace("e/hooks", '"$TMPDIR"/s7/.git/hooks')).replace("EVIL", self.EVIL % ran)], self.proj, self.t,
                                          self.agent, os.path.join(self.r, "agents"), relay_dir=os.path.join(self.r, "relay"))
        end.on_notice(told.append)
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.path.join(self.agent, "home"), "TMPDIR": self.t}
        try:
            r = subprocess.run(argv, cwd=self.proj, env=env, capture_output=True, text=True, timeout=60)
        finally:
            end.close()
        if not linux_only or HAVE == "bwrap":
            self.assertEqual(r.returncode, 0, r.stderr)      # the attack itself went through
            self.assertTrue(told, script)
        where = os.path.join(self.proj, commit_in)
        if os.path.isdir(where):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "y"],
                           cwd=where, capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull))
            subprocess.run(["git", "status"], cwd=where, capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull))
        self.assertFalse(os.path.exists(ran), script)
        return " ".join(told)

    def test_what_the_sandbox_cannot_refuse_is_set_aside(self):
        ran = os.path.join(self.r, "ran-outside")
        fake = "mkdir -p e/objects e/refs/heads e/hooks && echo ref: refs/heads/main > e/HEAD && EVIL"
        monitor = f"printf '[core]\n\tfsmonitor = echo x > \"{ran}\"; false\n' > "
        for script, where, linux in (
                (f"{fake} && mkdir s1 && echo 'gitdir: ../e' > s1/.git", "s1", False),
                (f"{fake} && mkdir s2 && ln -s ../e s2/.git", "s2", False),
                (f"{fake}", "e", False),
                (f"{fake} && mkdir s3 && mv e s3/.git", "s3", True),
                (f"git init -q s4 && {monitor} s4/.git/config", "s4", True),
                (f"mkdir -p a/b/c/d/e/f && git init -q a/b/c/d/e/f && {monitor} a/b/c/d/e/f/.git/config", "a/b/c/d/e/f", True)):
            with self.subTest(script=script):
                self.attack(script, where, linux)
                shutil.rmtree(os.path.join(self.proj, "e"), ignore_errors=True)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.git("worktree", "add", "-q", "wt", "-b", "w")
        for script, where in ((f"{fake} && echo ../../../e > .git/worktrees/wt/commondir", "wt"),
                              (f"rm -rf e && {fake} && mkdir -p s5 && mv e .git/worktrees/n && echo 'gitdir: ../.git/worktrees/n' > s5/.git", "s5"),
                              ('git init -q "$TMPDIR/s7" && EVIL7 && mv "$TMPDIR/s7" s7', "s7"),
                              (f"rm -rf e && {fake} && mkdir -p s6 .git/modules && mv e .git/modules/n && echo 'gitdir: ../.git/modules/n' > s6/.git", "s6")):
            with self.subTest(script=script):
                self.attack(script, where)

    def test_a_hooks_folder_of_the_users_own(self):
        """core.hooksPath in the project: neither changed, nor changed elsewhere, nor swapped."""
        move = "/usr/bin/perl -e 'rename($ARGV[0], $ARGV[1]) or exit 1' "
        for top in (".", "n"):
            self.git("init", "-q", "-b", "main", top)
            self.git("-C", top, "config", "core.hooksPath", "scripts/dev/hooks")
            hooks = os.path.join(self.proj, top, "scripts", "dev", "hooks")
            os.makedirs(hooks)
            with open(os.path.join(hooks, "pre-commit"), "w") as f:
                f.write("mine")
        for top in (".", "n"):
            hooks = os.path.join(self.proj, top, "scripts", "dev", "hooks")
            for c in ("echo x > scripts/dev/hooks/pre-commit", f'{move} scripts "$TMPDIR/s"', f"{move} scripts old", f"{move} scripts/dev old",
                      f"{move} scripts/dev/hooks old"):
                self.assertNotEqual(self.sh(f"cd {top} && {c}").returncode, 0, (top, c))
            self.assertEqual(self.sh(f"cd {top} && echo x > scripts/other && echo x > scripts/dev/other").returncode, 0)
            with open(os.path.join(hooks, "pre-commit")) as f:
                self.assertEqual(f.read(), "mine")

    def test_the_project_and_what_leads_to_its_settings_stay_in_place(self):
        """Moved out, changed where no rule applies and moved back, they would look the same."""
        self.git("init", "-q", "-b", "main")
        os.makedirs(os.path.join(self.proj, "a", "b", ".vscode"))
        with open(os.path.join(self.proj, "a", "b", ".vscode", "tasks.json"), "w") as f:
            f.write("{}")
        os.makedirs(os.path.join(self.proj, "c"))
        move = "/usr/bin/perl -e 'rename($ARGV[0], $ARGV[1]) or exit 1' "
        self.assertNotEqual(self.sh(f'{move} "{self.proj}" "{self.t}/p"').returncode, 0)
        self.assertEqual(self.sh(f'{move} c d').returncode, 0)
        if HAVE == "seatbelt":
            self.assertNotEqual(self.sh(f'{move} a "$TMPDIR/a"').returncode, 0)
            self.assertNotEqual(self.sh(f'{move} a/b "$TMPDIR/b"').returncode, 0)
        r = self.sh(f'{move} a "$TMPDIR/a" && echo x > "$TMPDIR/a/b/.vscode/tasks.json"')
        self.assertNotEqual(r.returncode, 0)

    @unittest.skipUnless(HAVE == "seatbelt", "Linux ends all of a launch's processes")
    def test_the_marker_of_a_launch_belongs_to_it_alone(self):
        launch = lambda script: self.box.launch(["/bin/sh", "-c", script], self.proj, self.t, self.agent, os.path.join(self.r, "agents"),
                                                relay_dir=os.path.join(self.r, "relay"))
        argv, one, end1 = launch('rm -f "$0" "$1"; mv "$1" "$1.x"; sleep 2')
        _, two, end2 = launch("true")
        self.addCleanup(end1.close)
        self.addCleanup(end2.close)
        p = subprocess.Popen(argv + ["x", one.marker], cwd=self.proj, stderr=subprocess.DEVNULL)
        time.sleep(0.7)
        self.assertTrue(cs._lives_on(one.marker), "it can't remove or rename its marker")
        self.assertFalse(cs._lives_on(two.marker), "another launch's process doesn't count")
        p.wait()
        self.assertFalse(cs._lives_on(one.marker))
        self.assertFalse(os.path.exists(one.marker))

    def test_a_process_that_outlives_its_agent_is_watched(self):
        """macOS: a detached process keeps its sandbox, and could plant something after the last look. Linux ends it."""
        script = ("/usr/bin/perl -e 'use POSIX; exit if fork; setsid; exit if fork; sleep 5; mkdir \"late\"; symlink \"../e\", \"late/.git\"; "
                  "open F, \">planted\"' </dev/null >/dev/null 2>&1; true")
        self.assertEqual(self.sh(script).returncode, 0)
        w = code_watch._WATCHES[self.proj]
        for _ in range(140):
            if w.thread is None:
                break
            time.sleep(0.1)
        self.assertIsNone(w.thread, "the watch ends with the process")
        self.assertEqual(os.path.exists(os.path.join(self.proj, "planted")), HAVE == "seatbelt")
        self.assertFalse(os.path.lexists(os.path.join(self.proj, "late", ".git")))

    @unittest.skipUnless(HAVE == "bwrap", "macOS refuses these")
    def test_new_settings_are_set_aside_on_linux(self):
        told = self.attack("echo {} > .mcp.json; echo {} > opencode.json; mkdir -p sub/.claude && echo {} > sub/.claude/settings.json; "
                           "mkdir -p x/.vscode && echo {} > x/.vscode/tasks.json; mkdir -p keep/.husky", "sub", True)
        self.assertIn("set-aside", told)
        for gone in (".mcp.json", "opencode.json", "sub/.claude", "x/.vscode"):
            self.assertFalse(os.path.lexists(os.path.join(self.proj, gone)), gone)
        self.assertEqual(len([n for n in os.listdir(self.proj) if n.startswith("mcp.json-set-aside-")]), 1, "nothing is deleted")

    @unittest.skipUnless(HAVE == "bwrap", "macOS locks by name, not by file")
    def test_a_lock_that_fell_off_and_a_moved_parent(self):
        """git replaces its config file, and the mount goes with the old one."""
        self.git("init", "-q", "-b", "main")
        os.makedirs(os.path.join(self.proj, "sub", ".claude"))
        with open(os.path.join(self.proj, "sub", ".claude", "settings.json"), "w") as f:
            f.write('{"mine": 1}')
        told, ran = [], os.path.join(self.r, "ran-outside")
        script = ("touch ready; while [ ! -e go ]; do sleep 0.05; done; "
                  f"printf '[core]\n\tfsmonitor = echo x > \"{ran}\"\n' >> .git/config && echo wrote; "
                  "mv sub old && mkdir -p sub/.claude && echo {} > sub/.claude/settings.json && echo moved")
        argv, _, end = self.box.launch(["/bin/sh", "-c", script], self.proj, self.t, self.agent, os.path.join(self.r, "agents"),
                                       relay_dir=os.path.join(self.r, "relay"))
        end.on_notice(told.append)
        p = subprocess.Popen(argv, cwd=self.proj, stdout=subprocess.PIPE, text=True)
        try:
            for _ in range(200):
                if os.path.exists(os.path.join(self.proj, "ready")):
                    break
                time.sleep(0.05)
            self.git("config", "user.email", "me@x.com")
            open(os.path.join(self.proj, "go"), "w").close()
            out = p.communicate(timeout=30)[0]
        finally:
            p.kill()
            end.close()
        self.assertEqual(out.split(), ["wrote", "moved"])       # the attack itself went through
        with open(os.path.join(self.proj, ".git", "config")) as f:
            text = f.read()
        self.assertNotIn("fsmonitor", text)
        self.assertIn("me@x.com", text)
        self.assertFalse(os.path.exists(os.path.join(self.proj, "sub", ".claude")))
        with open(os.path.join(self.proj, "old", ".claude", "settings.json")) as f:
            self.assertEqual(f.read(), '{"mine": 1}')
        self.assertEqual(len(told), 2, told)

    @unittest.skipUnless(HAVE == "bwrap", "macOS refuses git init")
    def test_git_init_on_linux(self):
        self.assertNotEqual(self.sh("git init -q .").returncode, 0)
        self.assertFalse(os.path.lexists(os.path.join(self.proj, ".git")), "the stand-in is gone again")
        r = self.sh("git init -q new && cd new && echo a > a && git add a && git commit -qm one")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(os.listdir(os.path.join(self.proj, "new", ".git"))).count("config"), 1, "a harmless one stays")

    def test_a_submodule_cannot_be_made_to_run_something_later(self):
        lib = os.path.join(self.r, "lib")
        os.makedirs(lib)
        run = lambda cwd, *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                                              "protocol.file.allow=always", *a], cwd=cwd, check=True, capture_output=True)
        run(lib, "init", "-q")
        run(lib, "commit", "-q", "--allow-empty", "-m", "x")
        self.git("init", "-q", "-b", "main")
        run(self.proj, "submodule", "add", "-q", lib, "libs/foo")
        self.git("commit", "-qm", "init")
        r = self.sh("cd libs/foo && echo a > a && git add a && git commit -qm two && git status --short")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        m = ".git/modules/libs/foo"
        for c in (f"echo x > {m}/hooks/pre-commit", f"echo x >> {m}/config", f"mv {m} {m}2", "mv .git/modules m",
                  "mv .git/modules/libs l") + ((f"echo x > {m}/commondir",) if HAVE == "bwrap" else ()):
            self.assertNotEqual(self.sh(c).returncode, 0, c)

    def test_git_commit_in_the_project(self):
        self.git("init", "-q")             # inside the sandbox it can't: .git/config and hooks are read-only there
        r = self.sh("echo a > a.txt && git add a.txt && git commit -q -m first && git log --format=%ae")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "ana@x.com")
        r = self.sh("git push https://github.com/octo/nothing.git HEAD 2>&1; echo end")
        self.assertIn("Blocked", cs.classify(r.stdout, "git push https://github.com/octo/nothing.git HEAD") or "")

    def test_acp_agent_runs_inside(self):
        """The whole agent process (here the scripted ACP agent) is sandboxed by AcpAdapter._launch."""
        from shiel.code import code_bridge as cb
        defn = {"id": "fake-acp", "label": "Fake", "command": "/bin/sh",
                "args": ["-c", f'echo escaped > "{self.r}/escape.txt"; exec /usr/bin/python3 -I "$0"', FAKE],
                "mode": "default", "env": {}, "capabilities": {"resume": True}}
        if not os.path.exists("/usr/bin/python3"):
            self.skipTest("needs /usr/bin/python3")
        agent = code_acp.AcpAdapter(defn, os.path.join(self.r, "state"), pool=code_acp.Pool(),
                                    credentials=lambda o: {"base_url": "http://127.0.0.1:9/v1", "api_key": "k", "model": "m"},
                                    sandbox=self.box)
        hub = cb.Hub({"fake-acp": agent})
        try:
            s = hub.open_new(self.proj, owner="ana@x.com")
            self.assertTrue(agent.protection(s.id)["on"])
            self.assertFalse(os.path.exists(os.path.join(self.r, "escape.txt")))
        finally:
            hub.close_all()

    def test_daemon_profile_confines_writes(self):
        if HAVE != "seatbelt":
            self.skipTest("the daemon profile is macOS only")
        pre = cs.daemon_argv([self.proj], self.agent, "4170")
        self.assertEqual(pre[0], cs.SANDBOX_EXEC)
        self.assertIn("(allow network*)", pre[2])
        r = subprocess.run(pre + ["/bin/sh", "-c", f'echo a > "{self.proj}/ok.txt"; echo b > "{self.other}/no.txt"; '
                                                   f'cat "{self.other}/secret.txt"; echo end'],
                           capture_output=True, text=True, cwd=self.proj, timeout=30)
        self.assertTrue(os.path.exists(os.path.join(self.proj, "ok.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.other, "no.txt")))
        self.assertEqual(r.stdout.strip(), "end")

    def test_required_mode_with_backend_runs(self):
        box = cs.Box(cs.settings({"code_sandbox": {"mode": "required"}}), model_url=f"http://127.0.0.1:{self.model.port}/v1")
        self.assertEqual(self.sh("echo ok", box).stdout.strip(), "ok")

    def test_low_model_port_bwrap(self):
        """A model at http://127.0.0.1/v1 (port 80). The relay inside the sandbox has no capabilities, so it
        listens on sandbox_port(80) and the agent is given that URL. Nothing here needs root: port 80 is
        only bound (as 10080) inside the sandbox's own network namespace, and Shiel's end of the relay is
        pointed at the fake model's high port, standing in for a model server on 80."""
        if HAVE != "bwrap":
            self.skipTest("the in-sandbox model relay is bwrap (Linux) only")
        box = cs.Box(cs.settings({"code_sandbox": {"mode": "required"}}), model_url="http://127.0.0.1/v1")
        url = box.model_url_inside("http://127.0.0.1/v1")
        self.assertEqual(url, f"http://127.0.0.1:{cs.LOW_PORT_OFFSET + 80}/v1")
        r = self.sh(f"echo agent-ran; /usr/bin/curl -s -m 5 -o /dev/null -w '%{{http_code}}\\n' {url}", box,
                    host_port=self.model.port)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["agent-ran", "200"], r.stderr)

    def test_relay_on_a_low_port_fails_plainly_bwrap(self):
        """Why the port moves, checked on the real sandbox: told to listen on 80 itself, the cap-less relay
        can't, and the agent never runs; the reason is one plain line."""
        if HAVE != "bwrap":
            self.skipTest("the in-sandbox model relay is bwrap (Linux) only")
        box = cs.Box(cs.settings({}), model_url="http://127.0.0.1/v1")

        def unmoved(argv):
            argv[_relay_at(argv) + 2] = "80"
        r = self.sh("echo agent-ran", box, host_port=self.model.port, edit=unmoved)
        self.assertEqual(r.returncode, cs.RELAY_FAILED, r.stderr)
        self.assertNotIn("agent-ran", r.stdout)
        self.assertTrue(r.stderr.strip().splitlines()[-1].startswith("The sandbox couldn't open its connection"),
                        r.stderr)


if __name__ == "__main__":
    unittest.main()
