"""code_watch: what an agent leaves in a project that would run later, outside the sandbox. Real folders and git, no
sandbox: the test plays the agent. tests/test_code_sandbox.py runs the same through the real sandboxes.
Run:  venv/bin/python -m unittest discover tests"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.code import code_sandbox as cs  # noqa: E402
from shiel.code import code_watch as cw  # noqa: E402

SETTINGS = (cs.GUARDED_DIRS, cs.GUARDED_FILES)


class Config(unittest.TestCase):
    def bad(self, text):
        return [x for _, x, _ in cw.unsafe_lines(text)]

    def test_what_git_writes_itself_is_safe(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d, check=True,
                                            capture_output=True, env=env)
            git("init", "-q", "a")
            git("-C", "a", "commit", "-q", "--allow-empty", "-m", "x")
            git("clone", "-q", "a", "b")
            git("-C", "b", "config", "user.email", "me@x.com")
            for n in "ab":
                with open(os.path.join(d, n, ".git", "config")) as f:
                    self.assertEqual(self.bad(f.read()), [])

    def test_what_can_run_something_is_not(self):
        for text in ("[core]\n\tfsmonitor = ./x", "[core]\n\thooksPath = x", "[CORE]\n\tHooksPath=x", "[core]\n\tsshCommand = x",
                     "[include]\n\tpath = ../x", '[includeIf "gitdir:x"]\n\tpath = y', '[filter "x"]\n\tclean = y',
                     '[alias]\n\tst = !x', '[remote "o"]\n\turl = ext::sh -c x', '[remote "o"]\n\turl = -x',
                     '[remote "o"]\n\tuploadpack = x', '[branch "m"]\n\tmergeoptions = -s x', '[submodule "s"]\n\tupdate = !x',
                     "[core]\n\tworktree = /", "[core]\n\tfilemode = \\q", '[submodule "s"]\n\tupdate = x', '[core]\n\tfilemode = "a',
                     '[lfs "x"]\n\tstandalonetransferagent = x', "[core] fsmonitor = x", "[core]\n\tfilemode = \\\n true",
                     "[core]\n\tfilemode = true\r\n", "[core.x]\n\tfilemode = true", "\ufeff[core]\n\tfilemode = true",
                     '[core]\n\tfilemode = "a\n[core]\n\tbare = false', "filemode = true", "# x\r[core]"):
            self.assertTrue(self.bad(text), text)

    def test_the_worktree_must_be_in_the_project(self):
        self.assertEqual(cw.unsafe_lines("[core]\n\tworktree = ../x", lambda v: True), [])
        seen = []
        cw.unsafe_lines("[core]\n\tworktree = /tmp #/../x\n\tworktree = \" a#b\" ; c\n", lambda v: seen.append(v))
        self.assertEqual(seen, ["/tmp", " a#b"])


class Project(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(os.path.realpath(tmp.name), "p")
        os.makedirs(self.root)
        self.told = []

    def j(self, *a):
        return os.path.join(self.root, *a)

    def put(self, path, text="{}", mode=0o644):
        os.makedirs(os.path.dirname(self.j(path)), exist_ok=True)
        with open(self.j(path), "w") as f:
            f.write(text)
        os.chmod(self.j(path), mode)

    def git(self, *a, cwd="."):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always", *a],
                       cwd=self.j(cwd), check=True, capture_output=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))

    def start(self, mac=False, locks=(), watch=None):
        self.w = watch or cw.Watch(self.root, SETTINGS, mac)
        run = self.w.start()
        run.locks = {self.j(p): cw._ident(os.lstat(self.j(p))) for p in locks}
        run.on_notice(self.told.append)
        self.addCleanup(run.close)
        return run

    def names(self, sub="."):
        return sorted(os.listdir(self.j(sub)))

    def test_the_users_own_is_left_alone(self):
        self.git("init", "-q")
        self.git("config", "core.hooksPath", "tools")
        self.put(".git/hooks/pre-commit", "x", 0o755)
        self.put("sub/.claude/settings.json")
        self.put("sub/.mcp.json")
        self.git("init", "-q", "a/b/c/d/e/f")
        self.put("a/b/c/d/e/f/.git/hooks/pre-push", "x", 0o755)
        before = sorted(x for x, _, _ in os.walk(self.root))
        run = self.start()
        self.put("src/new.py")
        self.git("init", "-q", "made")                      # harmless
        run.close()
        self.assertEqual(self.told, [])
        self.assertTrue(set(before) <= {x for x, _, _ in os.walk(self.root)})

    def test_a_hook_in_a_deep_repository_that_was_harmless(self):
        """Two launches: the first makes a harmless repository, the second plants in it."""
        self.git("init", "-q", "x")
        run = self.start()
        os.makedirs(self.j("a/b/c/d/e/f"))
        self.git("init", "-q", "a/b/c/d/e/f")
        run.close()
        self.w.lingering = False
        run = self.start(watch=self.w)
        self.put("a/b/c/d/e/f/.git/hooks/pre-commit", "x", 0o755)
        run.close()
        self.assertFalse(os.path.exists(self.j("a/b/c/d/e/f/.git/hooks")))
        self.assertEqual(len(self.told), 1, self.told)

    def test_an_empty_settings_folder_filled_by_a_later_launch(self):
        run = self.start()
        os.makedirs(self.j("sub/.claude"))
        run.close()
        self.w.lingering = False
        run = self.start(watch=self.w)
        self.put("sub/.claude/settings.json")
        run.close()
        self.assertNotIn(".claude", self.names("sub"))

    def test_a_project_folder_made_into_a_repository_without_a_git_folder(self):
        run = self.start()
        for d in ("objects", "refs", "hooks"):
            os.makedirs(self.j(d))
        self.put("HEAD", "ref: refs/heads/main\n")
        self.put("config", "[core]\n\tfsmonitor = x\n")
        run.close()
        self.assertNotIn("config", self.names())

    def test_only_an_agents_own_checkouts_may_bring_settings(self):
        os.makedirs(self.j(".claude/worktrees"))
        run = self.start()
        self.put(".claude/worktrees/a/.vscode/tasks.json")
        self.put("worktrees/a/.vscode/tasks.json")
        run.close()
        self.assertIn(".vscode", self.names(".claude/worktrees/a"))
        self.assertNotIn(".vscode", self.names("worktrees/a"))

    def test_worktrees_and_submodules_git_makes_are_fine(self):
        lib = os.path.join(os.path.dirname(self.root), "lib")
        os.makedirs(lib)
        self.git("init", "-q", cwd=lib)
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=lib)
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        for mac in (False, True):
            n = "m" if mac else "l"
            run = self.start(mac)
            self.git("worktree", "add", "-q", f"wt-{n}", "-b", f"w{n}")
            self.git("submodule", "add", "-q", lib, f"libs/{n}")
            self.git("worktree", "add", "-q", self.j(f"deep-{n}"), "-b", f"d{n}", cwd=f"libs/{n}")
            self.git("worktree", "add", "-q", self.j(f"far-{n}"), "-b", f"far{n}", cwd=lib)   # the user's other repository
            run.close()
            self.assertEqual(self.told, [])
            self.git("status", cwd=f"far-{n}")

    def test_a_locked_file_is_the_users_even_when_it_changes(self):
        self.git("init", "-q")
        self.put(".mcp.json")
        run = self.start(locks=[".git/config", ".git/hooks", ".mcp.json"])
        with open(self.j(".git/config"), "a") as f:
            f.write("[core]\n\thooksPath = tools\n")
        self.put(".git/hooks/pre-commit", "x", 0o755)
        self.w.look()
        self.git("config", "user.name", "me")              # replaces the file: the lock is gone, the setting was theirs
        run.close()
        self.assertEqual(self.told, [])

    def test_a_replaced_settings_file_is_only_pointed_out(self):
        self.put(".mcp.json")
        run = self.start(locks=[".mcp.json"])
        self.put("new.json", '{"a": 1}')
        os.replace(self.j("new.json"), self.j(".mcp.json"))
        run.close()
        self.assertIn(".mcp.json", self.names())
        self.assertIn("Check what is in it", self.told[0])

    def test_a_link_swapped_in_is_not_followed(self):
        """The agent swaps a folder for a link between the look and the rename: nothing outside may be renamed."""
        out = os.path.join(os.path.dirname(self.root), "outside")
        os.makedirs(os.path.join(out, ".claude"))
        self.start()
        os.symlink(out, self.j("sub"))
        self.w._set_aside(self.j("sub", ".claude"), "x")
        self.assertEqual(os.listdir(out), [".claude"])
        with self.assertRaises(OSError):
            cw._Dir(self.root, os.path.dirname(self.root))

    def test_macos_trusts_what_its_sandbox_refuses_at_the_top(self):
        self.git("init", "-q")
        run = self.start(True)
        self.put(".vscode/settings.json")                   # an agent couldn't have: the user's
        self.put(".git/hooks/pre-commit", "x", 0o755)
        self.git("config", "core.hooksPath", "x")
        run.close()
        self.assertEqual(self.told, [])

    def test_it_looks_while_the_agent_runs_and_once_after(self):
        old, cw.POLL = cw.POLL, 0.1
        self.addCleanup(setattr, cw, "POLL", old)
        run = self.start()
        self.put("sub/.mcp.json")
        for _ in range(60):
            if self.told:
                break
            time.sleep(0.05)
        self.assertIn("sub/.mcp.json", self.told[0])
        run.close()
        self.put("late/.mcp.json")                          # by a process that outlived the agent for a moment
        for _ in range(60):
            if len(self.told) > 1:
                break
            time.sleep(0.05)
        self.assertIn("late/.mcp.json", self.told[1])

    def plant(self, git="s/.git"):
        self.put(f"{git}/hooks/pre-commit", "x", 0o755)

    def live(self, git="s/.git"):
        return os.path.exists(self.j(git, "hooks", "pre-commit"))

    def test_a_folder_made_unreadable_or_read_only(self):
        for mac, git in ((False, "s/.git"), (True, "s/bare")):      # macOS refuses a new .git, not the other
            for path, mode in (("s", 0o311), (f"{git}/hooks", 0o311), (git, 0o555), (git, 0o111), ("s", 0o111)):
                with self.subTest(path=path, mode=oct(mode)):
                    self.told.clear()
                    run = self.start(mac)
                    self.git("init", "-q", "--bare", git)
                    self.plant(git)
                    os.chmod(self.j(path), mode)
                    run.close()
                    subprocess.run(["chmod", "-R", "u+rwx", self.j("s")], check=True)
                    self.assertEqual(len(self.told), 1, self.told)
                    self.assertFalse(self.live(git))
                    shutil.rmtree(self.j("s"))

    def test_the_project_folder_itself_made_unreadable(self):
        run = self.start()
        self.git("init", "-q", "s")
        self.plant()
        os.chmod(self.root, 0o311)
        run.close()
        self.assertFalse(self.live())

    def test_a_folder_the_user_closed_stays_closed(self):
        os.makedirs(self.j("private"))
        os.chmod(self.j("private"), 0o311)
        self.addCleanup(os.chmod, self.j("private"), 0o755)
        run = self.start()
        run.close()
        self.assertEqual(os.stat(self.j("private")).st_mode & 0o777, 0o311)
        self.assertEqual(len(self.told), 1)
        self.assertIn("private", self.told[0])

    @unittest.skipUnless(sys.platform == "darwin", "macOS access lists")
    def test_an_access_list_on_macos(self):
        me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        for i, (where, deny) in enumerate((("", "list"), ("/.git", "delete_child"), ("/.git/hooks", "delete"),
                                           ("", "list,search,delete,writesecurity"), ("/.git", "list,delete_child"))):
            with self.subTest(where=where, deny=deny):
                self.told.clear()
                run = self.start()
                self.git("init", "-q", f"s{i}")
                self.plant(f"s{i}/.git")
                subprocess.run(["chmod", "+a", f"{me} deny {deny}", self.j(f"s{i}{where}")], check=True)
                run.close()
                self.assertEqual(len(self.told), 1, self.told)
                if "search" in deny:                         # nobody gets in, git neither, and Shiel can't undo it: it says so
                    self.assertIn("couldn't rename", self.told[0])
                subprocess.run(["chmod", "-RN", self.root], capture_output=True)
                self.assertEqual(self.live(f"s{i}/.git"), "search" in deny)

    def test_what_was_there_is_never_set_aside_for_being_unreadable(self):
        self.git("init", "-q")
        os.makedirs(self.j(".git/worktrees/x"))
        self.put(".git/hooks/pre-commit", "x", 0o755)
        os.symlink("/private/var/root" if sys.platform == "darwin" else "/root", self.j(".git/modules"))
        for closed in (".git/worktrees", ".git/hooks", ".git/worktrees/x"):
            for mac in (False, True):
                with self.subTest(closed=closed, mac=mac):
                    os.chmod(self.j(closed), 0)
                    try:
                        self.start(mac).close()
                        self.assertEqual(os.stat(self.j(closed)).st_mode & 0o777, 0)
                    finally:
                        os.chmod(self.j(closed), 0o755)
                    self.assertEqual(self.told, [])
                    self.assertEqual(self.names(), [".git"])

    def test_repositories_in_folders_that_are_otherwise_left_alone(self):
        """A commit can name any folder as a submodule, and git status at the top then goes into it."""
        for mac in (False, True):
            for place in (".claude/worktrees/a/r", "node_modules/a/r", "q/.vscode/r", "q/.claude/r", "b.git/objects/r"):
                with self.subTest(place=place, mac=mac):
                    run = self.start(mac)
                    self.git("init", "-q", place)
                    self.plant(place + "/.git")
                    run.close()
                    self.assertEqual([x for x, _, f in os.walk(self.root) if x.endswith("/.git/hooks") and "pre-commit" in f], [])
                    for n in self.names():
                        shutil.rmtree(self.j(n))

    def test_macos_a_nested_repository_changed_elsewhere(self):
        self.git("init", "-q", "n")
        out = os.path.join(os.path.dirname(self.root), "n")
        run = self.start(True)
        os.rename(self.j("n"), out)
        with open(os.path.join(out, ".git", "hooks", "pre-commit"), "w") as f:
            f.write("x")
        os.chmod(os.path.join(out, ".git", "hooks", "pre-commit"), 0o755)
        os.makedirs(os.path.join(out, ".vscode"))
        open(os.path.join(out, ".vscode", "tasks.json"), "w").close()
        os.rename(out, self.j("n"))
        run.close()
        self.assertFalse(self.live("n/.git"))
        self.assertNotIn(".vscode", self.names("n"))

    def test_macos_a_submodules_folder_moved_away_and_back(self):
        self.git("init", "-q", "n")
        self.git("init", "-q", "--bare", "n/.git/modules/sub")
        run = self.start(True)
        os.rename(self.j("n/.git/modules"), self.j("n/.git/m"))
        with open(self.j("n/.git/m/sub/config"), "a") as f:
            f.write("[core]\n\tfsmonitor = x\n")
        os.rename(self.j("n/.git/m"), self.j("n/.git/modules"))
        run.close()
        with open(self.j("n/.git/modules/sub/config")) as f:
            self.assertNotIn("fsmonitor", f.read())

    def test_macos_a_repository_moved_in_from_elsewhere(self):
        """Seatbelt refuses by name, and a parent folder's name says nothing."""
        out = os.path.join(os.path.dirname(self.root), "tmp")
        self.git("init", "-q", "n")
        self.git("init", "-q", "--bare", "n/.git/modules/sub")
        for d in ("a", "b"):
            self.git("init", "-q", os.path.join(out, d))
            with open(os.path.join(out, d, ".git", "config"), "a") as f:
                f.write("[core]\n\tfsmonitor = x\n")
        run = self.start(True)
        os.rename(os.path.join(out, "a"), self.j("s"))
        os.rename(self.j("n/.git/modules/sub"), os.path.join(out, "old"))
        os.rename(os.path.join(out, "b", ".git"), self.j("n/.git/modules/sub"))
        run.close()
        self.assertEqual(len(self.told), 2, self.told)
        self.assertNotIn("config", self.names("s/.git"))

    def test_other_ways_to_say_where_to_push(self):
        out = os.path.join(os.path.dirname(self.root), "tmp")
        self.git("init", "-q", "--bare", out)
        self.git("init", "-q", "mine")
        for i, (key, value) in enumerate((("remote.o.url", "ln"), ("branch.main.remote", "ln"),
                                          ("remote.o.url", "file://" + out), ("remote.o.url", "nowhere"), ("remote.o.url", "../ln"), ("remote.o.url", "two"))):
            with self.subTest(key=key, value=value):
                self.told.clear()
                run = cw.Watch(self.root, SETTINGS).start([out])
                run.locks = {}
                run.on_notice(self.told.append)
                self.git("init", "-q", f"s{i}")
                os.symlink(out, self.j(f"s{i}/ln"))
                if not i:
                    os.symlink(out, self.j("ln"))
                os.makedirs(self.j(f"s{i}/two"))                         # git tries it before two.git
                self.git("init", "-q", "--bare", f"s{i}/two.git")
                self.git("config", key, value, cwd=f"s{i}")
                run.close()
                self.assertTrue(self.told)
        self.told.clear()
        run = self.start(True)
        self.put("mine/.git/remotes/origin", "URL: ../../tmp\n")
        run.close()
        self.assertEqual(len(self.told), 1, self.told)

    @unittest.skipUnless(sys.platform == "darwin", "macOS flags")
    def test_a_locked_flag_on_macos(self):
        run = self.start()
        self.git("init", "-q", "s")
        self.plant()
        subprocess.run(["chflags", "uchg", self.j("s/.git/hooks"), self.j("s/.git")], check=True)
        run.close()
        self.assertFalse(self.live())

    def test_one_odd_file_does_not_hide_the_rest(self):
        fds = "/dev/fd"
        for odd in ("config.worktree", "commondir", "config"):
            for make in ("folder", "nul", "fifo"):
                with self.subTest(odd=odd, make=make):
                    run = self.start()
                    self.git("init", "-q", "s")
                    self.plant()
                    path = self.j("s/.git", odd)
                    if os.path.exists(path):
                        os.unlink(path)
                    if make == "folder":
                        os.mkdir(path)
                    elif make == "nul":
                        self.put(f"s/.git/{odd}", "a\0b")
                    else:
                        os.mkfifo(path)
                    self.w.look()
                    before = len(os.listdir(fds))
                    for _ in range(5):
                        self.w.look()
                    self.assertEqual(len(os.listdir(fds)), before)
                    run.close()
                    self.assertFalse(self.live())
                    self.start().close()
                    shutil.rmtree(self.j("s"))

    def test_pointers_are_read_as_git_reads_them(self):
        """git keeps a space at the end of commondir: ". " is another folder than "."."""
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.git("worktree", "add", "-q", "wt", "-b", "w")
        run = self.start(True)
        self.put(".git/worktrees/wt/commondir", "../../. \n")
        run.close()
        self.assertNotIn("commondir", self.names(".git/worktrees/wt"))
        run = self.start(True)
        self.git("init", "-q", "real")
        self.put("s/.git", "gitdir: ../real/.git \n")
        run.close()
        self.assertNotIn(".git", self.names("s"))

    def test_a_submodule_of_a_worktree(self):
        lib = os.path.join(os.path.dirname(self.root), "lib")
        os.makedirs(lib)
        self.git("init", "-q", cwd=lib)
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=lib)
        self.git("init", "-q")
        self.git("submodule", "add", "-q", lib, "sub")
        self.git("config", "-f", ".gitmodules", "submodule.sub.update", "rebase")
        self.git("commit", "-qa", "-m", "x")
        self.git("worktree", "add", "-q", "wt", "-b", "w")
        run = self.start()
        self.git("submodule", "init")
        run.close()
        self.assertEqual(self.told, [])
        self.git("submodule", "update", "-q", "--init", cwd="wt")
        cfg = ".git/worktrees/wt/modules/sub/config"
        run = self.start()
        with open(self.j(cfg), "a") as f:
            f.write("[core]\n\tfsmonitor = x\n")
        run.close()
        with open(self.j(cfg)) as f:
            text = f.read()
        self.assertNotIn("fsmonitor", text)
        self.assertIn("url", text)
        self.git("status", cwd="wt/sub")

    def test_pushing_to_a_repository_nobody_looks_at(self):
        run = self.start()
        self.git("init", "-q", "s")
        out = os.path.join(os.path.dirname(self.root), "tmp")
        run.writable = (out,)
        self.git("init", "-q", "--bare", os.path.join(out, "e.git"))
        self.git("remote", "add", "origin", "../../tmp/e.git", cwd="s")
        self.git("init", "-q", "t")
        self.git("remote", "add", "origin", "git@github.com:a/b.git", cwd="t")
        self.git("remote", "add", "seen", "../s", cwd="t")
        run.close()
        self.assertEqual(len(self.told), 1, self.told)
        self.assertNotIn("config", self.names("s/.git"))
        self.assertIn("config", self.names("t/.git"))

    def test_ordinary_git_work_on_the_users_repository(self):
        """Nothing is locked here, as when git has replaced its config from outside."""
        up = os.path.join(os.path.dirname(self.root), "up.git")
        self.git("init", "-q", "--bare", up)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", up)
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        run = self.start()
        for a in (("push", "-qu", "origin", "main"), ("checkout", "-qb", "fix-#12"), ("push", "-qu", "origin", "fix-#12"),
                  ("config", "lfs.https://x.com/a.git/info/lfs.access", "basic"), ("config", "branch.main.github-pr-owner-number", "a#b#1"),
                  ("sparse-checkout", "init", "--cone"), ("stash", "list"), ("rebase", "-q", "main"), ("gc", "-q")):
            self.git(*a)
        run.close()
        self.assertEqual(self.told, [])

    def test_a_scan_out_of_time_says_so_and_goes_on_next_time(self):
        old, cw.FIRST_SCAN_SECONDS = cw.FIRST_SCAN_SECONDS, -1
        self.addCleanup(setattr, cw, "FIRST_SCAN_SECONDS", old)
        run = self.start()
        run.close()
        self.assertIn("large", self.told[0])
        self.w.lingering, cw.FIRST_SCAN_SECONDS = False, old
        run = self.start(watch=self.w)
        self.git("init", "-q", "s")
        self.plant()
        run.close()
        self.assertFalse(self.live())

    def test_in_a_project_over_the_cap_the_users_own_is_only_pointed_out(self):
        old, cw.MAX_DIRS = cw.MAX_DIRS, 30
        self.addCleanup(setattr, cw, "MAX_DIRS", old)
        for i in range(40):
            os.makedirs(self.j(f"z/{i}"))
            self.put(f"a{i:02}/.vscode/tasks.json")
        self.git("init", "-q", "a05")
        self.plant("a05/.git")
        time.sleep(0.1)
        run = self.start()
        shutil.rmtree(self.j("z"))
        self.w.look()
        for i in range(40):
            self.put(f"a{i:02}/x")
        cw.MAX_DIRS = 500
        self.put("new/.mcp.json")
        run.close()
        self.assertEqual(len([1 for i in range(40) if os.path.exists(self.j(f"a{i:02}/.vscode/tasks.json"))]), 40)
        self.assertTrue(self.live("a05/.git"))
        self.assertNotIn(".mcp.json", self.names("new"))

    def test_a_restored_time_does_not_hide_a_change(self):
        os.makedirs(self.j("sub"))
        time.sleep(0.1)
        run = self.start()
        self.w.look()
        st = os.stat(self.j("sub"))
        self.put("sub/.mcp.json")
        os.utime(self.j("sub"), ns=(st.st_atime_ns, st.st_mtime_ns))
        run.close()
        self.assertEqual(len(self.told), 1)

    def test_a_large_project_is_quick(self):
        for i in range(3000):
            os.makedirs(self.j(f"d{i // 100}/e{i}"))
        run = self.start()
        time.sleep(0.1)
        self.w.look()
        t = time.monotonic()
        self.w.look()
        self.assertLess(time.monotonic() - t, 0.5)
        run.close()

    def test_an_empty_git_folder_is_no_repository(self):
        os.makedirs(self.j(".git"))
        self.assertFalse(cw.has_repository(self.root))
        self.git("init", "-q")
        self.assertTrue(cw.has_repository(self.root))


if __name__ == "__main__":
    unittest.main()
