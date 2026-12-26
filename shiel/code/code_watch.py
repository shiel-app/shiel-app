"""Watches a project while a sandboxed agent runs, for what the sandbox itself can't refuse.

code_sandbox keeps an agent from changing what runs later outside the sandbox (git hooks and config, agent and
editor settings). Some of it can't be refused up front:
  Linux   bwrap locks what exists at the launch. An agent can still make a new repository or settings folder deeper
          down, or move the parent of a locked one aside; and a lock falls off when the file is replaced from
          outside (git config, git push -u), because the mount belongs to the old file
  macOS   Seatbelt refuses by name, so a folder moved in as a whole can bring any of it
  both    a .git file or link that sends git to a folder of the agent's own, a worktree's commondir that does, and a
          folder laid out like a git folder under another name

So this looks for them while an agent runs (every POLL seconds) and once more when it has ended. What would run
something later is renamed where it is (hooks -> hooks-set-aside-1a2b) and the session is told. Nothing is deleted, and
a new repository with nothing in it that runs stays as it is. What was there before the launch is the baseline: it is
the user's.

Limits: between two looks a planted hook is there for about POLL seconds. In node_modules and in an agent's or
editor's own folder only git's part is looked for (git status goes into any folder a commit names). What the user makes meanwhile can't be told from the agent's work, so it can be set aside too (the notice says how to undo it).
The agent may still be running and changing folders into links, so every rename walks down from the project without
following any (_Dir). It may also take away the right to read or change a folder: Shiel gives itself that back
(_open_up). On macOS a process can outlive its agent, still in its sandbox: the watch goes on until it ends."""
import ctypes
import logging
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections import Counter, deque

logger = logging.getLogger("shiel.code.watch")

POLL = 2.0
LINGER = 1.0             # one more look after the last agent ended: its processes die a moment later
MAX_DIRS = 150_000
FIRST_SCAN_SECONDS = 5.0
MAX_NOTICES = 20
MAX_GITS, MAX_SETTINGS = 150, 400     # bwrap takes at most 9000 arguments. More git folders are only watched, and of more
                                      # settings only whether they are new, not what is in them
_MAX_CONFIG = 1024 * 1024
_LINK, _UNREADABLE = object(), object()      # states of a piece that is a link, or can't be looked at
_FRESH = 0.05            # a folder changed this recently could change again within the same clock tick

# ---------------------------------------------------------------- git config: what can't run anything
_ANY_NAME = {"remote", "branch", "submodule", "lfs"}
_PLACES = {("remote", "url"), ("remote", "pushurl"), ("branch", "remote"), ("branch", "pushremote"), ("submodule", "url")}
_SAFE_KEYS = {
    "core": {"repositoryformatversion", "filemode", "bare", "logallrefupdates", "ignorecase", "precomposeunicode",
             "symlinks", "sparsecheckout", "sparsecheckoutcone", "autocrlf", "eol",
             "safecrlf", "abbrev", "quotepath", "longpaths", "sharedrepository"},
    "remote": {"url", "pushurl", "fetch", "push", "tagopt", "prune", "mirror", "promisor", "partialclonefilter",
               "skipfetchall", "gh-resolved"},
    "branch": {"remote", "merge", "rebase", "pushremote", "description", "vscode-merge-base", "gh-merge-base",
               "github-pr-owner-number", "github-pr-base-branch"},
    "submodule": {"url", "active", "branch", "path", "ignore", "fetchrecursesubmodules", "shallow"},
    "user": {"name", "email", "useconfigonly"},
    "extensions": {"objectformat", "worktreeconfig", "partialclone", "refstorage", "relativeworktrees",
                   "preciousobjects", "noop"},
    "init": {"defaultbranch"}, "pull": {"rebase", "ff"}, "push": {"default", "autosetupremote"},
    "fetch": {"prune"}, "merge": {"conflictstyle", "ff"}, "rebase": {"autostash"}, "gc": {"auto"},
    "commit": {"gpgsign"}, "lfs": {"repositoryformatversion", "access", "locksverify"}, "index": {"sparse"},
}
_SECTION = re.compile(r'\s*\[([A-Za-z0-9-]+)(?:[ \t]+"((?:[^"\\\x00-\x1f]|\\["\\])*)")?\]\s*')
_ENTRY = re.compile(r"\s*([A-Za-z][A-Za-z0-9-]*)[ \t]*(?:=(.*))?")
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def _value(raw):
    """What git reads from the text after "=", or None when it isn't one plain line (a value that goes on in the next)."""
    out, quoted, i = "", False, 0
    raw = raw.strip(" \t")
    keep = 0                                           # spaces in quotes stay, others at the end go
    while i < len(raw):
        c = raw[i]
        if c == "\\":
            i += 1
            if i >= len(raw) or raw[i] not in 'nt"\\':
                return None
            out += {"n": "\n", "t": "\t"}.get(raw[i], raw[i])
            keep = len(out)
        elif c == '"':
            quoted = not quoted
            keep = len(out)
        elif c in "#;" and not quoted:
            break
        else:
            out += c
            if quoted or c not in " \t":
                keep = len(out)
        i += 1
    return None if quoted else out[:keep]


def unsafe_lines(text, worktree_ok=lambda value: False, place_ok=lambda value, name: True):
    """[(section, line, line number)] of a git config that could make git run something or work elsewhere. Only what is
    known to be harmless passes, and only in git's plainest spelling: anything else counts as unsafe.
    worktree_ok, place_ok: judge a core.worktree, and where a remote is (name: it may be a remote's name too)."""
    out, section = [], None
    for i, line in enumerate(text.split("\n")):
        bare = line.strip(" \t")
        if not bare or (bare[0] in "#;" and not _CONTROL.search(bare)):
            continue
        plain = not _CONTROL.search(line)
        m = plain and _SECTION.fullmatch(line)
        if m:
            name = m.group(1).lower()
            # an unknown section is fine by itself: git reads nothing from an empty one
            section = name if name in _SAFE_KEYS and (m.group(2) is None or name in _ANY_NAME) else "?" + bare.lower()
            continue
        m = plain and _ENTRY.fullmatch(line)
        value = _value(m.group(2) or "") if m else None
        if value is not None and section and not section.startswith("?"):
            key = m.group(1).lower()
            if key in _SAFE_KEYS[section] and "::" not in value and not value.startswith("-") \
                    and ((section, key) not in _PLACES or place_ok(value, section == "branch")):
                continue
            if section == "submodule" and key == "update" and value.lower() in ("checkout", "rebase", "merge", "none"):
                continue
            if section == "core" and key == "worktree" and value and worktree_ok(value):
                continue
        elif value is None:
            section = "?"                              # what follows an unreadable line can't be trusted either
        out.append((section or "", bare, i))
    return out


# ---------------------------------------------------------------- files, without following links
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRFLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


class _Dir:
    """An open folder below root, reached without following a link, so that what is renamed in it is really there."""

    def __init__(self, root, path):
        rel = os.path.relpath(path, root)
        parts = [] if rel == "." else rel.split(os.sep)
        if ".." in parts:
            raise OSError("outside the project")
        self.fd = os.open(root, _DIRFLAGS)
        try:
            for part in parts:
                try:
                    nxt = os.open(part, _DIRFLAGS, dir_fd=self.fd)
                except PermissionError:
                    _open_up(self.fd, part)
                    nxt = os.open(part, _DIRFLAGS, dir_fd=self.fd)
                os.close(self.fd)
                self.fd = nxt
        except BaseException:
            os.close(self.fd)
            raise

    def __enter__(self):
        return self.fd

    def __exit__(self, *_exc):
        os.close(self.fd)


def _lstat(path):
    try:
        return os.lstat(path)
    except OSError:
        return None


def _ident(st):
    return (st.st_dev, st.st_ino)


def _text(path, limit=_MAX_CONFIG):
    """A plain file's text; None when there is none; False when it is there but isn't a plain, readable, small file."""
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return False
        data = b""
        while len(data) <= limit:
            more = os.read(fd, 1 << 16)
            if not more:
                break
            data += more
        return False if b"\0" in data else data.decode("utf-8", "surrogateescape")
    except OSError:
        return False
    finally:
        os.close(fd)


def _open_up(fd, name=None):
    """Gives the user back the right to read and change the folder name in fd (or fd itself), and on macOS takes off
    the lock flag. Never through a link."""
    if name is None:
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        _unflag(fd)
        os.fchmod(fd, mode | 0o700)
        return
    mode = stat.S_IMODE(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode) | 0o700
    if hasattr(os, "O_PATH"):
        f = os.open(name, os.O_PATH | _DIRFLAGS, dir_fd=fd)
        try:
            os.chmod(f"/proc/self/fd/{f}", mode)
        finally:
            os.close(f)
    else:
        _unflag_in(fd, name)
        os.chmod(name, mode, dir_fd=fd, follow_symlinks=False)


def _open_up_root(path):
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        if sys.platform == "darwin":
            _unflag_in(None, path)
        os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)


def _unflag(fd):
    """macOS: takes the lock flags and access lists off an open file or folder."""
    if sys.platform != "darwin":
        return
    lib = ctypes.CDLL(None, use_errno=True)
    if os.fstat(fd).st_flags & (stat.UF_IMMUTABLE | stat.UF_APPEND):
        lib.fchflags(fd, 0)
    lib.acl_init.restype, lib.acl_init.argtypes = ctypes.c_void_p, [ctypes.c_int]
    lib.acl_get_fd_np.restype, lib.acl_get_fd_np.argtypes = ctypes.c_void_p, [ctypes.c_int, ctypes.c_int]
    lib.acl_set_fd_np.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.acl_free.argtypes = [ctypes.c_void_p]
    extended = 0x100                                   # ACL_TYPE_EXTENDED
    old = lib.acl_get_fd_np(fd, extended)
    if old:
        none = lib.acl_init(0)
        lib.acl_set_fd_np(fd, none, extended)
        lib.acl_free(none)
        lib.acl_free(old)


def _unflag_in(fd, name):
    if sys.platform != "darwin":
        return
    search = 0x40000000                                # O_EXEC: opens a folder that may be entered but not listed
    for flags in (os.O_RDONLY | os.O_SYMLINK, search | os.O_DIRECTORY | _NOFOLLOW, os.O_EVTONLY | os.O_SYMLINK):
        try:
            f = os.open(name, flags | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        except OSError:
            continue
        try:
            _unflag(f)
        finally:
            os.close(f)
        return


def _names(path):
    try:
        return sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):
        return []


def has_repository(folder):
    """True when folder has a .git that is a repository or points to one. The empty .git code_sandbox puts in a project
    that has none is not (git looks past it too)."""
    dot = os.path.join(folder, ".git")
    st = _lstat(dot)
    if st is None:
        return False
    try:
        return not stat.S_ISDIR(st.st_mode) or bool(_names(dot))
    except OSError:
        return True


class _Item:
    __slots__ = ("path", "kind", "ident")

    def __init__(self, path, kind, ident):
        self.path, self.kind, self.ident = path, kind, ident     # kind: "git" (a folder), "link" (.git file), "settings"


# ---------------------------------------------------------------- one project
class Watch:
    """What is in one project folder. settings: (folder names, file names) to look for besides git's own. by_name: the
    sandbox refuses all of these by name (macOS). Launches in the same project share it (see start)."""

    def __init__(self, root, settings, by_name=False):
        self.root = root
        dirs, files = settings
        self.by_name = by_name
        self._names_d = {d.casefold() for d in dirs}
        self._names_f = {f.casefold() for f in files}
        self.lock = threading.RLock()
        self.dirs = {}             # folder -> (identity, ctime or None when it must be read again, its items)
        self.skipped = set()       # folders the first scan had no time for: not looked at
        self.partial, self.since = False, 0.0          # whether the scan at the launch saw everything, and when it was
        self.first = False         # during the scan at a launch
        self.unreadable = set()    # folders the user closed to themselves, by identity
        self.closed = set()        # and by path, to say so
        self.full = False
        self.runs = []             # _Run of every launch being watched
        self.lingering = False
        self.ended = []            # launches over, but with a process that lives on
        self.known = {"all": set()} # what is the user's: see _accept
        self.recent = []           # the last launch that ended, to tell it what the look after it found
        self._linger_until = 0.0
        self.outbox = deque()      # (launches, texts) still to tell
        self.told = set()
        self.notices = 0
        self.thread = None

    # -------- finding things
    def _refresh(self, deadline=None):
        """Reads the folders that changed since the last time. A folder's ctime moves whenever something in it is
        made, removed or renamed, and unlike its mtime a program can't set it back."""
        todo, seen = [self.root], set()
        if deadline:                                   # what an earlier launch had no time for
            todo += self.skipped
            self.skipped = set()
        for path in list(self.dirs):
            st = _lstat(path)
            ident, ctime, _ = self.dirs[path]
            there = st is not None and stat.S_ISDIR(st.st_mode)
            if not there or _ident(st) != ident:
                del self.dirs[path]
            if there and (path not in self.dirs or st.st_ctime_ns != ctime):
                todo.append(path)
        while todo:
            path = todo.pop()
            if path in seen or path in self.skipped:
                continue
            seen.add(path)
            now = time.time()
            st = _lstat(path)
            if st is None or not stat.S_ISDIR(st.st_mode):
                continue
            if path not in self.dirs and len(self.dirs) >= MAX_DIRS:
                self.full = True
                continue
            if deadline and time.monotonic() > deadline:
                self.skipped.add(path)
                continue
            items, subs = self._read_dir(path, _ident(st))
            self.dirs[path] = (_ident(st), None if st.st_ctime > now - _FRESH else st.st_ctime_ns, items)
            todo += [x for x in subs if x not in self.dirs]

    def _read_dir(self, path, me, again=False):
        """(items in this folder, folders to look into next)"""
        items, subs, names = [], [], set()
        above = {x.casefold() for x in path[len(self.root):].split(os.sep) if x}
        looks = "node_modules" not in above and not above & self._names_d
        try:
            with os.scandir(path) as it:
                for e in it:
                    low = e.name.casefold()
                    try:
                        is_dir = e.is_dir(follow_symlinks=False)
                        ident = _ident(e.stat(follow_symlinks=False))
                    except OSError:
                        continue
                    names.add(low)
                    if low == ".git":
                        items.append(_Item(e.path, "git" if is_dir else "link", ident))
                    elif low in self._names_d or (low in self._names_f and not is_dir):
                        if looks:
                            items.append(_Item(e.path, "settings", ident))
                        if is_dir:
                            subs.append(e.path)
                    elif is_dir:
                        subs.append(e.path)
        except PermissionError:
            if self.first or me in self.unreadable:    # the user's own doing: left as it is
                self.unreadable.add(me)
                self.closed.add(path)
                return items, subs
            if not again:
                try:
                    if path == self.root:
                        _open_up_root(path)
                    else:
                        with _Dir(self.root, os.path.dirname(path)) as fd:
                            _open_up(fd, os.path.basename(path))
                except OSError as e:
                    logger.info("couldn't open %s: %s", path, e)
                return self._read_dir(path, me, True)
            return [_Item(path, "closed", me)], []
        except OSError:
            return items, subs
        if "head" in names and ("commondir" in names or {"objects", "refs"} <= names):
            # git takes a folder laid out like this for a repository, whatever it is called
            items.append(_Item(path, "git", me))
        return items, subs

    def found(self):
        """(git folders, settings), nearest first, for bwrap to lock."""
        with self.lock:
            near = sorted(self.items(), key=lambda i: (i.path.count(os.sep), i.path))
            return ([i.path for i in near if i.kind == "git" and os.path.basename(i.path).casefold() == ".git"][:MAX_GITS],
                    [i.path for i in near if i.kind == "settings"][:MAX_SETTINGS])

    def items(self):
        return [i for _, _, items in list(self.dirs.values()) for i in items]

    # -------- judging them
    def _unsafe(self, folder, text):
        return Counter((x, y) for x, y, _ in unsafe_lines(text, self._worktree_ok(folder), self._place_ok(folder)))

    def _place_ok(self, git):
        """Pushing to a repository on this computer runs that repository's hooks. One in the agent's reach must be one
        that is looked at here."""
        def ok(value, name):
            if value.startswith("file:") or value.startswith("~"):
                return False
            colon, slash = value.find(":"), value.find("/")
            if value in ("", ".") or (colon >= 0 and (slash < 0 or colon < slash)):
                return True                            # host:path or scheme://
            base = os.path.dirname(git) if os.path.basename(git).casefold() == ".git" else git
            path = os.path.normpath(os.path.join(base, value))
            if name and slash < 0 and not any(os.path.lexists(path + x) for x in ("", ".git")):
                return True
            full = os.path.realpath(path)
            if not self._reach(path) and not self._reach(full):
                return True
            # not through a link: it could lead somewhere else tomorrow
            gits = {i.path for i in self.items() if i.kind == "git"}
            first = next((x for x in (full + "/.git", full, full + ".git/.git", full + ".git") if os.path.lexists(x)), None)
            return full == path and first in gits      # in the order git tries them
        return ok

    def _reach(self, path):
        """True when an agent running here could write there."""
        roots = {self.root, *(w for r in [*self.runs, *self.recent, *self.ended] for w in r.writable)}
        return any(path == w or path.startswith(w + os.sep) for w in roots)

    def _worktree_ok(self, git):
        def ok(value):
            path = os.path.normpath(os.path.join(git, value))
            return os.path.realpath(path) == path and (path == self.root or path.startswith(self.root + os.sep))
        return ok

    def _ls(self, path):
        """The names in a folder. One an agent made unreadable (git still works in it) is opened up first."""
        try:
            return _names(path)
        except PermissionError:
            st = _lstat(path)
            if self.first and st:
                self.unreadable.add(_ident(st))        # the user's own doing: left as it is
            if st is None or _ident(st) in self.unreadable:
                raise
            with _Dir(self.root, os.path.dirname(path)) as fd:
                _open_up(fd, os.path.basename(path))
            return _names(path)

    def _hooks(self, git):
        """The hooks git would run, as _files."""
        folder = os.path.join(git, "hooks")
        out = self._files(folder)
        if out is _UNREADABLE or "" in out:
            return out
        keep = {}
        for n, v in out.items():
            st = _lstat(os.path.join(folder, n))
            if st and not n.endswith(".sample") and (stat.S_ISLNK(st.st_mode) or st.st_mode & 0o111):
                keep[n] = v
        return keep

    def _files(self, folder):
        """{name: what tells one version of it from another} of a folder's files."""
        st = _lstat(folder)
        if st is None:
            return {}
        if not stat.S_ISDIR(st.st_mode):
            return {"": _ident(st)}
        try:
            found = {n: _lstat(os.path.join(folder, n)) for n in self._ls(folder)}
        except OSError:
            return _UNREADABLE
        return {n: (*_ident(x), x.st_ctime_ns, x.st_size) for n, x in found.items() if x}

    def _git_folders(self, git, closed=None):
        """git, and the git folders of its submodules (a worktree has its own, in its own folder). closed: a list for the
        folders that can't be looked into."""
        def ls(path):
            try:
                return [] if os.path.islink(path) else self._ls(path)
            except OSError:
                if closed is not None:
                    closed.append(path)
                return []

        def modules(g):
            trees = os.path.join(g, "worktrees")
            return [os.path.join(g, "modules"), *(os.path.join(trees, n, "modules") for n in ls(trees))]
        out, stack = [git], modules(git)
        while stack and len(out) < 500:
            top = stack.pop()
            st = _lstat(top)
            if not st or not stat.S_ISDIR(st.st_mode):
                continue
            for n in ls(top):
                path = os.path.join(top, n)
                st = _lstat(path)
                if not st or not stat.S_ISDIR(st.st_mode):
                    continue
                if _lstat(os.path.join(path, "HEAD")) or _lstat(os.path.join(path, "config")):
                    out.append(path)
                    stack += modules(path)
                else:
                    stack.append(path)
        return out

    def _pieces(self, git):
        """[(folder, name, state, in a worktree's folder)] of all that decides what git runs in this git folder. git
        reads a worktree's folder without a commondir as a repository of its own, so its config and hooks count."""
        closed = []
        out = []
        for g in self._git_folders(git, closed):
            out += [(g, n, _text(os.path.join(g, n)), False) for n in ("config", "config.worktree", "commondir")]
            out.append((g, "hooks", self._hooks(g), False))
            # where git kept remotes before its config did, and still looks
            out += [(g, n, self._files(os.path.join(g, n)), False) for n in ("remotes", "branches")]
            out += [(g, n, _LINK, False) for n in ("modules", "worktrees") if os.path.islink(os.path.join(g, n))]
            trees = os.path.join(g, "worktrees")
            if os.path.islink(trees) or trees in closed:
                continue
            for n in self._ls(trees):
                tree = os.path.join(trees, n)
                st = _lstat(tree)
                if st and stat.S_ISLNK(st.st_mode):
                    out.append((trees, n, _LINK, True))
                elif st and stat.S_ISDIR(st.st_mode):
                    if os.path.islink(os.path.join(tree, "modules")):
                        out.append((tree, "modules", _LINK, True))
                    out += [(tree, x, _text(os.path.join(tree, x)), True) for x in ("config", "config.worktree", "commondir")]
                    out.append((tree, "hooks", self._hooks(tree), True))
        return out + [(*os.path.split(x), _UNREADABLE, True) for x in dict.fromkeys(closed)]

    def _bad_piece(self, folder, name, state, tree, before):
        """Why this piece must go, or None. before: its state at the launch, None when it wasn't there."""
        if state is None or state == before:
            return None
        if state is _UNREADABLE:
            return "something Shiel can't read"
        if state is _LINK:
            return "a link to another git folder"
        if name in ("hooks", "remotes", "branches") and isinstance(state, dict):
            return ("git hooks" if name == "hooks" else "places git would push to") if any((before if isinstance(before, dict) else {}).get(n) != v for n, v in state.items()) \
                else None
        if state is False:
            return "a git setting that isn't a plain file"
        if name == "commondir":
            home = os.path.dirname(os.path.dirname(folder)) if tree else folder
            target = os.path.realpath(os.path.join(folder, state.rstrip("\r\n")))
            return None if target == os.path.realpath(home) else "a pointer to another git folder"
        new = self._unsafe(folder, state)
        if isinstance(before, str):
            new -= self._unsafe(folder, before)
        return "git settings that can run a program" if new else None

    def _link_ok(self, item):
        """A .git file git itself would write: to the folder of a worktree or submodule of a repository in this project
        (those are looked at too), or of a repository out of the agent's reach that knows of this very checkout."""
        text = _text(item.path, 4096)
        if text is False:
            return False
        if text is None or not text.startswith("gitdir: "):
            return True                                # gone, or git refuses it
        target = os.path.realpath(os.path.join(os.path.dirname(item.path), text[8:].rstrip("\r\n")))
        if not self._reach(target):
            back = _text(os.path.join(target, "gitdir"), 4096)
            return bool(back) and os.path.realpath(os.path.join(target, back.strip())) == os.path.realpath(item.path)
        for i in self.items():
            if i.kind == "git" and target.startswith(i.path + os.sep):
                folders = self._git_folders(i.path)
                if target in folders[1:] or (os.path.basename(os.path.dirname(target)) == "worktrees"
                                             and os.path.dirname(os.path.dirname(target)) in folders):
                    return True
        return False

    def _link_state(self, item):
        try:
            return "-> " + os.readlink(item.path)
        except OSError:
            return _text(item.path, 4096)

    def _accept(self):
        """Everything here now is the user's: only what comes or changes after this is looked at."""
        self.known = {"settings": {}, "link": {}, "git": {}, "folders": {}, "idents": set(), "all": {i.ident for i in self.items()}}
        for i in self.items():
            self._know(i)

    def _know(self, i):
        """Takes this item as it is now for the user's own."""
        if i.kind == "settings":
            if not self._empty(i.path):                # nobody's yet: what an agent puts in it is new
                parent = _lstat(os.path.dirname(i.path))
                self.known["settings"][i.path] = (i.ident, parent and _ident(parent))
                self.known["idents"].add(i.ident)
        elif i.kind == "link":
            self.known["link"][i.path] = self._link_state(i)
        elif i.kind == "git":
            try:
                self.known["git"][i.ident] = {(os.path.relpath(f, i.path), n): x for f, n, x, _ in self._pieces(i.path)}
                for f in self._git_folders(i.path):
                    st = _lstat(f)
                    if st:
                        self.known["folders"][(i.ident, os.path.relpath(f, i.path))] = _ident(st)
            except Exception as e:
                logger.warning("couldn't read %s: %s", i.path, e)

    @staticmethod
    def _empty(path):
        st = _lstat(path)
        return st is None or (stat.S_ISDIR(st.st_mode) and not _names(path))

    def _locked(self, path):
        """True when every agent running now has this very file locked (a mount falls off a file that is replaced)."""
        if not self.runs:
            return False
        while path != self.root and len(path) > len(self.root):
            st = _lstat(path)
            if st and all(r.locks is None or r.locks.get(path) == _ident(st) for r in self.runs):
                return True
            path = os.path.dirname(path)
        return False

    # -------- acting on them
    def look(self):
        """One look: sets aside what is new and would run later. Returns what to tell the session, in plain words."""
        out = []
        with self.lock:
            for _ in range(5):                         # what was set aside may hold something itself
                n = len(out)
                self._refresh()
                out += self._round()
                if len(out) == n:
                    break
            if self.full and "full" not in self.told:
                self.told.add("full")
                out.append("This project has too many folders to check them all for settings that run outside the "
                           "sandbox. Look for new .git, .claude or .vscode folders before you use git in it.")
        return out

    def _older(self, item):
        """In a project too large to look through at the launch, True for what was there before it all the same."""
        st = _lstat(item.path)
        return self.partial and st is not None and item.ident not in self.known["all"] and st.st_ctime < self.since

    def _round(self):
        out = []
        for i in self.items():
            try:
                if self._older(i):
                    self.known["all"].add(i.ident)
                    self._know(i)
                    out += self._once(i.path, f"Shiel had not looked at {self._rel(i.path)} before this agent started, because "
                                              "the project is large. Check it before you use git, an editor or another agent there.")
                    continue
                out += self._judge(i)
            except Exception as e:                     # one odd item must not hide the others
                logger.warning("couldn't check %s: %s", i.path, e)
                if i.path == self.root or i.ident in self.known["all"]:
                    out += self._once(i.path, f"Shiel couldn't check {self._rel(i.path)}. Look at it before you use git there.")
                elif _lstat(i.path):
                    out += self._set_aside(i.path, "something Shiel can't read")
        return out

    def _judge(self, i):
        if i.kind == "closed":
            if i.path == self.root:
                return self._once(i.path, "An agent made this project's folder unreadable. Check it before you use git in it.")
            return self._set_aside(i.path, "a folder Shiel can't look into")
        if i.kind == "settings":
            parent = _lstat(os.path.dirname(i.path))
            was = self.known["settings"].get(i.path)
            if self._locked(i.path) or (self.by_name and os.path.dirname(i.path) == self.root):
                if not self._empty(i.path):
                    self.known["idents"].add(i.ident)   # no agent could touch it: the user's own
                return []
            if i.ident in self.known["idents"] or self._empty(i.path):
                return []
            if was and parent and was[1] == _ident(parent):
                # the user's own, replaced from outside: an agent can't, but it can write to the new one
                return self._once(i.path, f"{self._rel(i.path)} was replaced while an agent was running, so the sandbox "
                                          "no longer protects it. Check what is in it.")
            return self._set_aside(i.path, "settings for an agent or editor")
        if i.kind == "link":
            state = self._link_state(i)
            if self._locked(i.path):
                self.known["link"][i.path] = state
            elif state is not None and self.known["link"].get(i.path) != state \
                    and (state is False or state.startswith("-> ") or not self._link_ok(i)):
                return self._set_aside(i.path, "a link to another git folder")
            return []
        out, before = [], self.known["git"].setdefault(i.ident, {})
        named = os.path.basename(i.path).casefold() == ".git"
        for folder, name, state, tree in self._pieces(i.path):
            key, path = (os.path.relpath(folder, i.path), name), os.path.join(folder, name)
            old = before.get(key)
            why = self._bad_piece(folder, name, state, tree, old)
            if not why:
                continue
            if (named and not tree and self._sealed(i, folder, name)) or self._locked(path):
                before[key] = state                     # no agent could touch it: the user's own
            elif name in ("config", "config.worktree") and isinstance(state, str) and isinstance(old, str):
                out += self._clean_config(folder, name, state, old)
            else:
                out += self._set_aside(path, why)
        return out

    def _sealed(self, item, folder, name):
        """True for what the macOS sandbox refuses by name in the project's own .git and its submodules, where it also
        pins the folders on the way (_seatbelt_guards in code_sandbox). Any other repository can be moved out of the
        project, changed there and moved back. Only in the very folders that were there at the launch."""
        if not self.by_name or name not in ("config", "config.worktree", "hooks", "commondir") \
                or item.path != os.path.join(self.root, ".git"):
            return False
        st = _lstat(folder)
        return st is not None and self.known["folders"].get((item.ident, os.path.relpath(folder, item.path))) == _ident(st)

    def _rel(self, path):
        return os.path.relpath(path, self.root)

    def _once(self, key, text):
        if key in self.told:
            return []
        self.told.add(key)
        return [text]

    @staticmethod
    def _aside_name(name):
        return f"{name.lstrip('.')}-set-aside-{secrets.token_hex(3)}"

    def _rename(self, folder, *steps):
        """Renames in one folder, [(old name, new name)]. An agent may have taken the right to: Shiel takes it back."""
        with _Dir(self.root, folder) as fd:
            for old, new in steps:
                try:
                    os.rename(old, new, src_dir_fd=fd, dst_dir_fd=fd)
                except PermissionError:
                    _open_up(fd)
                    _unflag_in(fd, old)
                    os.rename(old, new, src_dir_fd=fd, dst_dir_fd=fd)

    def _set_aside(self, path, why):
        folder, name = os.path.split(path)
        new = self._aside_name(name)
        try:
            self._rename(folder, (name, new))
        except FileNotFoundError:
            return []
        except OSError as e:
            logger.warning("couldn't set aside %s: %s", path, e)
            return self._once(path, f"{self._rel(path)} appeared while an agent was running and could run something "
                                    "outside the sandbox. Shiel couldn't rename it: check it before you use git, an "
                                    "editor or another agent there.")
        return [f"Shiel renamed {self._rel(path)} to {new}: it holds {why}, which could run outside the sandbox. If you "
                "made it yourself, rename it back when the agent has stopped."]

    def _clean_config(self, folder, name, text, old):
        """The user's own config with new lines that run something: those go, the rest stays, a copy is kept."""
        allowed, drop = self._unsafe(folder, old), set()
        for x, y, n in unsafe_lines(text, self._worktree_ok(folder), self._place_ok(folder)):
            if allowed[(x, y)] > 0:
                allowed[(x, y)] -= 1
            else:
                drop.add(n)
        kept = "\n".join(x for n, x in enumerate(text.split("\n")) if n not in drop)
        if self._unsafe(folder, kept) - self._unsafe(folder, old):
            kept = old
        new, tmp = self._aside_name(name), f".{name}-{secrets.token_hex(6)}"
        path = os.path.join(folder, name)
        try:
            with _Dir(self.root, folder) as fd:
                _open_up(fd)
                mode = stat.S_IMODE(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode) & 0o666
                out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode, dir_fd=fd)
                with os.fdopen(out, "wb") as f:
                    f.write(kept.encode("utf-8", "surrogateescape"))
            self._rename(folder, (name, new), (tmp, name))
        except OSError as e:
            logger.warning("couldn't clean %s: %s", path, e)
            return self._once(path, f"{self._rel(path)} got settings that can run a program while an agent was running, "
                                    "and Shiel couldn't take them out. Check it before you use git there.")
        return [f"Shiel took new settings that can run a program out of {self._rel(path)}, because they would run outside "
                f"the sandbox. The file as it was is next to it, as {new}."]

    # -------- launches
    def _tell(self, texts):
        if not texts:
            return
        if len(texts) > 3:
            texts = texts[:3] + [f"Shiel set aside {len(texts) - 3} more. Look for names with “set-aside” in them."]
        for t in texts:
            logger.warning("%s: %s", self.root, t)
        self.notices += 1
        if self.notices > MAX_NOTICES:
            return
        self.outbox.append((list(self.runs) or list(self.ended) or list(self.recent), texts))

    def _deliver(self):
        """Tells the sessions, without the lock: what they do then may need a lock of theirs, held by a launch."""
        while self.outbox:
            try:
                runs, texts = self.outbox.popleft()
            except IndexError:
                return
            for r in runs:
                r.tell(texts)

    def start(self, writable=()):
        """Begins watching for one launch: a _Run. writable: the folders outside the project its agent can write to.
        The launch then sets _Run.locks, {path: identity} of what its sandbox has locked."""
        with self.lock:
            late = []
            if self.runs or self.lingering:
                self._tell(self.look())
            else:
                self.told.clear()
                self.recent = []
                self.notices = 0
                self.first, self.closed, self.since, self.full = True, set(), time.time(), False
                try:
                    self._refresh(time.monotonic() + FIRST_SCAN_SECONDS)
                    self._accept()
                    self.partial = self.full or bool(self.skipped)
                finally:
                    self.first = False
                for x in sorted(self.closed)[:3]:
                    late += self._once(x, f"Shiel can't look into {self._rel(x)}, because it isn't readable. Check it before you "
                                          "use git there.")
                if self.skipped:
                    late += self._once("skipped", "This project is large: Shiel couldn't look through all of it for settings "
                                                 "that run outside the sandbox. It goes on with the next launch.")
            run = _Run(self, writable)
            self.runs.append(run)
            if self.thread is None:
                self.thread = threading.Thread(target=self._loop, daemon=True, name="shiel-code-watch")
                self.thread.start()
        self._deliver()
        if late:
            run.tell(late)
        return run

    def _loop(self):
        wait = POLL
        while True:
            time.sleep(wait)
            with self.lock:
                # asked before the look: what ends during one may have written behind its back
                self.ended = [r for r in self.ended if r.alive()]
                last = not self.runs and not self.ended and time.monotonic() >= self._linger_until
                looked = False
                t = time.monotonic()
                try:
                    self._tell(self.look())
                    looked = True
                except Exception:       # the watcher must outlive one odd folder
                    logger.exception("couldn't look through %s", self.root)
                over = False
                wait = max(POLL, 20 * (time.monotonic() - t))
                if last and (looked or not os.path.isdir(self.root)):
                    self.lingering, self.thread, over = False, None, True
            self._deliver()
            if over:
                return

    def _end(self, run):
        with self.lock:
            if run not in self.runs:
                return
            try:
                self._tell(self.look())
            finally:
                self.runs.remove(run)
                self.recent = [run]
                self.ended.append(run)
                self._linger_until = time.monotonic() + LINGER
                self.lingering = self.lingering or not self.runs


class _Run:
    """One launch being watched. on_notice(fn) says who hears of what was set aside."""

    def __init__(self, watch, writable):
        self.watch, self.writable = watch, tuple(writable)
        self.locks = None          # None until the launch has set them: its agent isn't running yet
        self.lives = lambda: False # True while a process of this launch still runs (its agent may be gone)
        self.fn, self.waiting = None, []

    def alive(self):
        try:
            return bool(self.lives())
        except Exception:
            return False

    def on_notice(self, fn):
        self.fn = fn
        waiting, self.waiting = self.waiting, []
        if waiting:
            self.tell(waiting)

    def tell(self, texts):
        if self.fn is None:
            self.waiting += texts
            return
        for t in texts:
            try:
                self.fn(t)
            except Exception:
                logger.exception("couldn't tell a session about %s", self.watch.root)

    def close(self):
        try:
            self.watch._end(self)
        finally:
            self.watch._deliver()


_WATCHES = {}
_LOCK = threading.Lock()
_KEEP = 4                # projects remembered between launches: Shiel Code launches a sandbox per command


def watch(root, settings, by_name=False):
    """The shared Watch for a project folder."""
    with _LOCK:
        w = _WATCHES.pop(root, None)
        if w is None or w.by_name != by_name:
            w = Watch(root, settings, by_name)
        _WATCHES[root] = w
        for old in [r for r, x in _WATCHES.items() if not x.runs and not x.lingering][:max(0, len(_WATCHES) - _KEEP)]:
            if old != root:
                del _WATCHES[old]
        return w
