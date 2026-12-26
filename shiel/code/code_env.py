"""Code mode environments: where a session's agent works, and what it changed there.

Two things live here, both plain `git` run without a shell:

  * the session panel's report (environment, branch, ahead/behind, changed files with line counts), and
  * "Worktree" sessions: a session may work on its own branch in its own folder, a `git worktree` of the
    project, so the project's folder stays untouched.

Safety rules for everything below
  - git is always run as an argument list: `git -C <path> <safety flags> <command>`, with short timeouts.
  - Only two kinds of folder are ever inspected: a registered project (the caller checked) and a worktree
    Shiel made itself (its path is generated here, recorded in a server-side file, and checked to sit directly
    inside the worktrees folder before it is used).
  - A project's own git config and hooks are not trusted: reading flags turn off hooks and the file-system
    monitor (`core.hooksPath` is an empty folder Shiel owns, `core.fsmonitor=false`), external diff and text conversion drivers are
    never used, and `GIT_OPTIONAL_LOCKS=0` keeps `git status` from touching the index.
  - Every call also carries command-line overrides that no config file can beat (blank ssh/credential/gpg/
    editor/pager programs, `GIT_CONFIG_NOSYSTEM=1`) and `--attr-source=<empty tree>` on git 2.40+ (older git:
    blank filter/merge/diff drivers for each name in .gitattributes and the config), so a config or
    .gitattributes planted after the scan below cannot start a program. A repo that needs git-lfs filters
    sees raw files in status and commit while this is on.
  - The agent can write the repo's own config, so git() refuses to run at all while that config (or a linked
    worktree's) defines anything that would start a program: clean/smudge filters, merge drivers, diff
    commands, includes, ssh/editor/askpass commands, credential helpers, remote helpers, "!" aliases.
  - Every path given to git is a literal path (`GIT_LITERAL_PATHSPECS=1`), so revert and commit of a file named
    `[id].tsx` or `*.js` never touch other files that the name would match as a glob.
  - Only files inside the folder being reported on are ever read (to count the lines of new files): not
    symlinks, not files over MAX_FILE bytes, and never more than MAX_UNTRACKED of them.

Worktrees are created under `<cache>/Qwen Code/worktrees/<project>-<id>` (code_home() itself is hidden from
agents by the sandbox, and projects inside it are refused by check_project). They are never deleted by
Shiel when their session is deleted: they may hold the user's only copy of the work and the branch they
made. Only a worktree that has just been created, whose session then failed to start, is rolled back.
"""
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

import hostos
from shiel.code import code_watch

# Command-line `-c` settings beat every config file, so these hold even if the agent rewrites the repo's
# config after unsafe_config() looked at it: no hooks (core.hooksPath is added by _neutral()), no file-system
# monitor, no external helpers, no editors, no credential helpers, no signing program.
SAFE = ("-c", "core.fsmonitor=false", "-c", "core.pager=cat", "-c", "protocol.ext.allow=never",
        "-c", "core.sshCommand=", "-c", "diff.external=", "-c", "credential.helper=", "-c", "gpg.program=",
        "-c", "core.editor=true", "-c", "sequence.editor=true", "-c", "core.askPass=",
        "-c", "core.gitProxy=", "-c", "core.alternateRefsCommand=", "-c", "core.attributesFile=/dev/null",
        "-c", "commit.gpgsign=false")
TIMEOUT = 5                  # seconds for a reading command
CREATE_TIMEOUT = 120         # a checkout of a large repo
MAX_FILES = 200              # files listed in the report (the totals cover every file)
MAX_OUT = 8 * 1024 * 1024    # bytes of git output read
MAX_FILE = 1024 * 1024       # an untracked file bigger than this isn't read to count its lines
MAX_UNTRACKED = 400          # untracked files read per report
MAX_UNTRACKED_BYTES = 16 * 1024 * 1024
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_REMOTE = re.compile(r"(?:github\.com[:/])([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_UNMERGED = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
_LETTER = {"M": "M", "T": "M", "A": "A", "D": "D", "R": "R", "C": "A"}


class EnvError(Exception):
    """A problem with an environment, worded for the person using Shiel."""


# ---------------------------------------------------------------- running git
def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PATH=hostos.tool_path(), GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_PAGER="cat",
               GIT_CONFIG_NOSYSTEM="1", LC_ALL="C",
               GIT_LITERAL_PATHSPECS="1")   # a file named "[id].tsx" or "*.js" is that file, not a glob
    return env


_SECTION = re.compile(r'^\s*\[\s*([A-Za-z0-9.-]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]\s*(.*)$')
_KEYLINE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)\s*(?:=\s*(.*))?$")
_RISKY_SECTIONS = {"filter", "include", "includeif", "credential", "uploadpack", "sequence", "difftool",
                   "mergetool", "web", "browser", "man", "sendemail", "receive", "trailer", "interactive"}
_RISKY_KEYS = {"core": {"sshcommand", "editor", "askpass", "gitproxy", "attributesfile", "worktree"},
               "merge": {"driver"}, "diff": {"command", "textconv", "external"},
               "remote": {"vcs", "uploadpack", "receivepack", "proxy"}, "gpg": {"program"},
               "ssh": {"variant", "program"}, "http": {"sslcommand", "proxy"}}


def _config_files(path):
    """The repo config files an agent in `path` could have written: config, config.worktree, common config."""
    d = os.path.abspath(path)
    while True:
        dot = os.path.join(d, ".git")
        if code_watch.has_repository(d):
            break
        up = os.path.dirname(d)
        if up == d:
            return []
        d = up
    gitdir = dot
    try:
        if os.path.isfile(dot):
            with open(dot, "r", errors="replace") as f:
                line = f.readline().strip()
            if not line.startswith("gitdir:"):
                return [dot]
            gitdir = os.path.normpath(os.path.join(d, line[7:].strip()))
    except OSError:
        return [dot]
    files = [os.path.join(gitdir, "config"), os.path.join(gitdir, "config.worktree")]
    try:
        with open(os.path.join(gitdir, "commondir"), "r", errors="replace") as f:
            common = os.path.normpath(os.path.join(gitdir, f.read().strip()))
        files += [os.path.join(common, "config"), os.path.join(common, "config.worktree")]
    except OSError:
        pass
    return files


def unsafe_config(path):
    """Why git must not run in `path`: the first repo config setting that would run a program, else None."""
    for cfg in _config_files(path):
        name = os.path.basename(cfg)
        try:
            if os.path.getsize(cfg) > 1024 * 1024:
                return f"{name} is too large"
            with open(cfg, "r", errors="replace") as f:
                lines = f.read().replace("\\\n", "").splitlines()
        except FileNotFoundError:
            continue
        except OSError:
            return f"{name} can't be read"
        section = ""
        for raw in lines:
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            rest = line
            m = _SECTION.match(line)
            if m:
                section, sub, rest = m.group(1).lower(), m.group(2), m.group(3).strip()
                section = section.split(".", 1)[0]  # old syntax: [filter.x] is section filter, subsection x
                if section in _RISKY_SECTIONS:
                    return f"[{section}] in {name}"
                if not rest or rest[0] in "#;":
                    continue
            k = _KEYLINE.match(rest)
            if not k:
                continue
            key, val = k.group(1).lower(), (k.group(2) or "").strip()
            if key in _RISKY_KEYS.get(section, ()) or (section == "alias" and val.startswith("!")) \
                    or (section == "remote" and key == "url" and "::" in val):
                return f"{section}.{key} in {name}"
    return None


_neutral_state = {"hooks": None, "attr": None}
_NAME_ATTR = re.compile(r"(?:^|\s)(filter|merge|diff)=([^\s=]+)")
_NAME_CFG = re.compile(r'^\s*\[\s*(filter|merge|diff)(?:\s+"((?:[^"\\]|\\.)*)"|\.([^\s\]]+))\s*\]', re.I)


def _hooks_dir():
    """An empty folder Shiel owns, used as core.hooksPath so no repo hook can run."""
    d = _neutral_state["hooks"]
    if not d or not os.path.isdir(d):
        d = _neutral_state["hooks"] = tempfile.mkdtemp(prefix="shiel-nohooks-")
    return d


def _git_has_attr_source():
    """True when the installed git has --attr-source (2.40+); asked once."""
    if _neutral_state["attr"] is None:
        ok = False
        try:
            r = subprocess.run(["git", "--version"], capture_output=True, timeout=5, env=_env(), stdin=subprocess.DEVNULL)
            m = re.search(r"(\d+)\.(\d+)", r.stdout.decode("utf-8", "replace"))
            ok = bool(m) and (int(m.group(1)), int(m.group(2))) >= (2, 40)
        except (OSError, subprocess.TimeoutExpired):
            pass
        _neutral_state["attr"] = ok
    return _neutral_state["attr"]


def _driver_names(path):
    """Filter, merge and diff driver names the repo's attributes or config mention right now."""
    names = {"filter": set(), "merge": set(), "diff": set()}
    cfgs = _config_files(path)
    files = list(cfgs)
    files += [os.path.join(os.path.dirname(c), "info", "attributes") for c in cfgs if os.path.basename(c) == "config"]
    top = os.path.abspath(path)
    while not code_watch.has_repository(top) and os.path.dirname(top) != top:
        top = os.path.dirname(top)
    files.append(os.path.join(top, ".gitattributes"))
    for f in files:
        try:
            if os.path.getsize(f) > 1024 * 1024:
                continue
            with open(f, "r", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        for line in text.splitlines():
            m = _NAME_CFG.match(line)
            if m:
                names[m.group(1).lower()].add(m.group(2) or m.group(3))
            elif not line.lstrip().startswith("["):
                for kind, name in _NAME_ATTR.findall(line):
                    names[kind].add(name)
    return names


def _neutral(path):
    """Extra git arguments that stop the repo's own files from running a program, whatever they hold when git
    starts: an owned empty hooks folder, and either an empty attribute source (git 2.40+, so the work tree's
    .gitattributes selects nothing) or blank drivers for every name found in the attributes and config."""
    args = ["-c", "core.hooksPath=" + _hooks_dir(), "--no-pager"]
    if _git_has_attr_source():
        args.insert(0, "--attr-source=" + EMPTY_TREE)
    else:
        n = _driver_names(path)
        for name in sorted(n["filter"]):
            for k in ("clean", "smudge", "process"):
                args += ["-c", f"filter.{name}.{k}="]
        for name in sorted(n["merge"]):
            args += ["-c", f"merge.{name}.driver="]
        for name in sorted(n["diff"]):
            args += ["-c", f"diff.{name}.textconv=", "-c", f"diff.{name}.command="]
    return args


def git(path, *args, timeout=TIMEOUT, safe=True):
    """(returncode, stdout bytes, stderr text) of `git -C path ...`; returncode None when git can't run.
    Also None, without running anything, when the repo's own config would make git start a program
    (see unsafe_config): the agent can write that file."""
    why = unsafe_config(path)
    if why:
        return None, b"", f"git was not run: the repository config sets {why}"
    argv = ["git", "-C", path] + _neutral(path) + (list(SAFE) if safe else []) + list(args)
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout, env=_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None, b"", ""
    # The agent can rewrite the config while git starts (a window no scan closes); report it if it did.
    why = unsafe_config(path)
    if why:
        return None, b"", f"git was not run: the repository config sets {why}"
    return r.returncode, r.stdout[:MAX_OUT], r.stderr.decode("utf-8", "replace").strip()


def _out(path, *args, timeout=TIMEOUT):
    """git's one-line answer as text, or None when it fails or says nothing."""
    rc, out, _ = git(path, *args, timeout=timeout)
    text = out.decode("utf-8", "replace").strip() if rc == 0 else ""
    return text or None


def is_git_root(path):
    """True when path is the top folder of a Git work tree (a `.git` folder, or a worktree's `.git` file).
    Cheap: no process is started."""
    try:
        return code_watch.has_repository(path)
    except OSError:
        return False


def is_git(path):
    return _out(path, "rev-parse", "--is-inside-work-tree") == "true"


def repo_slug(path):
    """"owner/name" of origin when it is a GitHub remote (else the remote's last part), else None."""
    url = _out(path, "config", "--get", "remote.origin.url")
    if not url:
        return None
    m = _REMOTE.search(url)
    if m:
        return m.group(1)
    return re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1]) or None


def branch_info(path):
    """{"branch", "head", "upstream", "ahead", "behind"} of the repo at path (None/0 when unknown)."""
    out = {"branch": None, "head": None, "upstream": None, "ahead": 0, "behind": 0}
    out["branch"] = _out(path, "symbolic-ref", "--short", "-q", "HEAD")
    head = _out(path, "rev-parse", "--short=7", "--verify", "-q", "HEAD")
    out["head"] = head[:7] if head else None
    if out["branch"]:
        up = _out(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        if up:
            out["upstream"] = up
            counts = (_out(path, "rev-list", "--left-right", "--count", "HEAD...@{upstream}") or "").split()
            if len(counts) == 2 and all(c.isdigit() for c in counts):
                out["ahead"], out["behind"] = int(counts[0]), int(counts[1])
    return out


# ---------------------------------------------------------------- changes
def _numstat(path, base):
    """{path: (added, removed)} for tracked changes against base (binary files: 0, 0)."""
    rc, out, _ = git(path, "diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv", "--find-renames", base, "--")
    stats = {}
    if rc != 0:
        return stats
    parts = out.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(parts):
        head = parts[i]
        i += 1
        bits = head.split("\t", 2)
        if len(bits) < 3:
            continue
        a, r, name = bits
        if name == "" and i + 1 < len(parts):      # a rename: "a\tr\t", then the old and the new name
            name = parts[i + 1]
            i += 2
        stats[name] = (int(a) if a.isdigit() else 0, int(r) if r.isdigit() else 0)
    return stats


def _read_small(root, rel):
    """The bytes of a regular file inside root that is small enough to read, else None. Never follows a symlink
    and never leaves root."""
    try:
        full = os.path.join(root, rel)
        st = os.lstat(full)
        if not os.path.isfile(full) or os.path.islink(full) or st.st_size > MAX_FILE:
            return None
        real_root = os.path.realpath(root)
        if os.path.commonpath([real_root, os.path.realpath(full)]) != real_root:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(full, flags), "rb") as f:
            data = f.read(MAX_FILE + 1)
    except (OSError, ValueError):
        return None
    return None if len(data) > MAX_FILE else data


def _lines(data):
    """Line count of text; 0 for nothing, or for binary data (a NUL in its first 8 KB)."""
    if not data or b"\0" in data[:8192]:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def count_lines(root, rel):
    """(added, 0) for a new file: its line count, or (0, 0) for a binary, oversized or unusual file."""
    return _lines(_read_small(root, rel)), 0


def _parse_status(raw):
    """[(XY, path)] from `git status --porcelain=v1 -z` (a rename's old name is dropped)."""
    parts = raw.decode("utf-8", "replace").split("\0")
    out, i = [], 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4 or e[2] != " ":
            continue
        xy, name = e[:2], e[3:]
        if xy[0] in "RC" or xy[1] in "RC":
            i += 1
        out.append((xy, name))
    return out


def _letter(xy):
    if xy == "??":
        return "?", False
    if xy in _UNMERGED:
        return "U", False
    x, y = xy
    staged = x not in " ?"
    if y == "D":
        return "D", staged
    return _LETTER.get(x) or _LETTER.get(y) or "M", staged


def changes(path):
    """The working copy's changes against HEAD: {"files", "added", "removed", "count", "truncated"}."""
    empty = {"files": [], "added": 0, "removed": 0, "count": 0, "truncated": False}
    rc, raw, _ = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all")
    if rc != 0:
        return empty
    entries = _parse_status(raw)
    has_head = git(path, "rev-parse", "--verify", "-q", "HEAD")[0] == 0
    stats = _numstat(path, "HEAD" if has_head else EMPTY_TREE)
    files, added, removed, reads, read_bytes = [], 0, 0, 0, 0
    for xy, name in sorted(entries, key=lambda e: e[1]):
        letter, staged = _letter(xy)
        if letter == "?":
            a = r = 0
            if reads < MAX_UNTRACKED and read_bytes < MAX_UNTRACKED_BYTES:
                reads += 1
                data = _read_small(path, name)
                read_bytes += len(data or b"")
                a = _lines(data)
        else:
            a, r = stats.get(name, (0, 0))
        added += a
        removed += r
        if len(files) < MAX_FILES:
            files.append({"path": name, "status": letter, "added": a, "removed": r, "staged": staged})
    return {"files": files, "added": added, "removed": removed, "count": len(entries),
            "truncated": len(entries) > len(files)}


# ---------------------------------------------------------------- worktrees
def check_branch(project, name):
    """Why name can't be a new branch of the repo at project (plain words), else None."""
    if not isinstance(name, str) or not _BRANCH.fullmatch(name) or ".." in name or "//" in name \
            or name.endswith(("/", ".", ".lock")) or "/." in name:
        return ("Use a branch name with letters, numbers and . _ - /, like shiel/fix-login.")
    rc, out, _ = git(project, "check-ref-format", "--branch", name)
    if rc != 0 or out.decode("utf-8", "replace").strip() != name:
        return "Git doesn't accept that as a branch name. Try letters, numbers and dashes, like fix-login."
    if git(project, "rev-parse", "--verify", "-q", f"refs/heads/{name}")[0] == 0:
        return f"A branch called {name} already exists. Pick another name."
    return None


def list_branches(project, limit=300):
    """{"current": name or None, "branches": [{"name", "remote"}]} for the repo at project: its local branches
    (newest commit first), then branches that exist only on origin. A remote-only branch is listed by its short
    name (origin/fix -> fix) and flagged, so the same name reads the same everywhere."""
    out = {"current": _out(project, "symbolic-ref", "--short", "-q", "HEAD"), "branches": []}
    seen = set()
    for ns, remote in (("refs/heads", False), ("refs/remotes/origin", True)):
        rc, raw, _ = git(project, "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", ns)
        if rc != 0:
            continue
        for name in raw.decode("utf-8", "replace").splitlines():
            if remote:
                if not name.startswith("origin/"):      # origin/HEAD, which git shortens to "origin"
                    continue
                name = name[len("origin/"):]
            if name in seen or name == "HEAD" or not _BRANCH.fullmatch(name):
                continue
            seen.add(name)
            out["branches"].append({"name": name, "remote": remote})
    cur = out["current"]
    if cur and cur in seen:       # the checked-out branch leads the list
        out["branches"].sort(key=lambda b: b["name"] != cur)
    del out["branches"][limit:]
    return out


def _resolve_branch(project, name):
    """(ref, remote) for an existing branch of project: refs/heads/name, else origin's. EnvError when there is none."""
    if not isinstance(name, str) or not _BRANCH.fullmatch(name) or ".." in name:
        raise EnvError("That isn't a branch name Git accepts.")
    for ref, remote in ((f"refs/heads/{name}", False), (f"refs/remotes/origin/{name}", True)):
        if git(project, "rev-parse", "--verify", "-q", ref + "^{commit}")[0] == 0:
            return ref, remote
    raise EnvError(f"There's no branch called {name} in this repository.")


def switch_branch(project, name):
    """Checks out branch name in the project's own folder, for a Local session that picked another branch.
    Only when nothing there would be lost: a folder with uncommitted changes is refused. Does nothing when
    name is already checked out. Raises EnvError (plain words)."""
    ref, remote = _resolve_branch(project, name)
    if _out(project, "symbolic-ref", "--short", "-q", "HEAD") == name:
        return
    rc, out, _ = git(project, "status", "--porcelain", "--untracked-files=no")
    if rc != 0:
        raise EnvError("Couldn't read this repository's status, so it wasn't switched to another branch.")
    if out.strip():
        raise EnvError(f"This folder has uncommitted changes, so Shiel can't switch it to {name}. Commit or stash "
                       "them first, or start the session in a Worktree.")
    args = ("switch", "--track", "-c", name, f"origin/{name}") if remote else ("switch", name)
    rc, _, err = git(project, *args, timeout=CREATE_TIMEOUT)
    if rc != 0:
        last = (err.splitlines() or ["git couldn't switch branches."])[-1]
        raise EnvError(f"Git couldn't switch to {name}: {last[:200]}")


def _slug(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")[:40] or "project"


def confined(path, root):
    """True when path is a folder made directly inside root (a worktree of ours): real path, no symlink tricks."""
    if not isinstance(path, str) or not os.path.isabs(path) or not isinstance(root, str) \
            or any(p in (".", "..") for p in path.split("/")):
        return False
    real_root = os.path.realpath(root)
    real = os.path.realpath(path)
    return os.path.dirname(real) == real_root and real == os.path.normpath(path) and os.path.isdir(real)


def create_worktree(project, root, branch=None, base=None):
    """Makes a new branch and a worktree for it, from the commit of branch base (default: the project's current
    commit).
    Returns {"path", "branch", "base_branch", "head"}; raises EnvError (plain words) when it can't."""
    if not is_git(project):
        raise EnvError("Worktrees need a Git project. This folder isn't a Git repository, so start the session "
                       "with Local, or run git init in it first.")
    top = _out(project, "rev-parse", "--show-toplevel")
    if not top or os.path.realpath(top) != os.path.realpath(project):
        raise EnvError("Worktrees need the project to be the top folder of its Git repository.")
    if git(project, "rev-parse", "--verify", "-q", "HEAD")[0] != 0:
        raise EnvError("This repository has no commits yet, so there is nothing to branch from. Make a first "
                       "commit, or start the session with Local.")
    short = secrets.token_hex(4)
    name = branch if branch not in (None, "") else f"shiel/{short}"
    why = check_branch(project, name)
    if why:
        raise EnvError(why)
    if base:
        start, _ = _resolve_branch(project, base)
    else:
        start, base = "HEAD", _out(project, "symbolic-ref", "--short", "-q", "HEAD")
    os.makedirs(root, mode=0o700, exist_ok=True)
    dest = os.path.join(os.path.realpath(root), f"{_slug(os.path.basename(project.rstrip('/')))}-{short}")
    if os.path.lexists(dest):
        raise EnvError("Couldn't make a folder for the worktree. Try again.")
    rc, _, err = git(project, "worktree", "add", "-b", name, "--", dest, start, timeout=CREATE_TIMEOUT)
    if rc != 0 or not os.path.isdir(dest):
        if os.path.isdir(dest) and confined(dest, root):
            shutil.rmtree(dest, ignore_errors=True)       # git cleans up after itself; this is only a leftover
        last = (err.splitlines() or ["git couldn't make the worktree."])[-1]
        raise EnvError(f"Git couldn't make the worktree: {last[:200]}")
    head = _out(dest, "rev-parse", "--short=7", "HEAD")
    return {"path": dest, "branch": name, "base_branch": base, "head": head[:7] if head else None}


def remove_fresh_worktree(project, rec, root):
    """Rolls back a worktree that was made a moment ago for a session that then failed to start: removes
    the folder and its new branch. Does nothing for any folder that isn't one of ours inside root."""
    path = rec.get("path")
    if not confined(path, root):
        return
    git(project, "worktree", "remove", "--force", "--", path, timeout=30)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    git(project, "worktree", "prune")
    branch = rec.get("branch")
    if isinstance(branch, str) and _BRANCH.fullmatch(branch):
        git(project, "branch", "-D", "--", branch)


def links_to(project, path):
    """True when the worktree folder at path really belongs to the repo at project: its own `.git` file points
    at project's `.git` folder. A session's agent can edit that file, so every use of a recorded worktree
    checks it first (otherwise a session could aim its report, or its sandbox, at another repo)."""
    common = _out(path, "rev-parse", "--git-common-dir")
    if not common:
        return False
    common = common if os.path.isabs(common) else os.path.join(path, common)
    return os.path.realpath(common) == os.path.realpath(os.path.join(project, ".git"))


def sandbox_grants(project, path):
    """What a sandboxed agent working in the worktree at path needs from the project's own .git folder,
    which holds the worktree's index and branch: {"read": [...], "write": [...]}. Everything but hooks and
    config stays read-only, so the agent can commit but can never plant a hook or a setting that runs outside
    its sandbox. Nothing is granted unless the worktree really belongs to project."""
    none = {"read": [], "write": []}
    if not links_to(project, path):
        return none
    admin = _out(path, "rev-parse", "--absolute-git-dir")
    common = os.path.realpath(os.path.join(project, ".git"))
    if not admin:
        return none
    admin = os.path.realpath(admin)
    if os.path.dirname(os.path.dirname(admin)) != common or os.path.basename(os.path.dirname(admin)) != "worktrees":
        return none
    return {"read": [common], "write": [os.path.join(common, d) for d in ("objects", "refs", "logs")] + [admin]}


# ---------------------------------------------------------------- what is recorded about a session
class EnvStore:
    """{session id: {"kind", "project", "path", "branch", "base_branch"}} for sessions that don't run in
    their project folder itself, kept across restarts (a small JSON file like the sessions' preferences)."""
    LIMIT = 5000

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def _read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, sid):
        with self.lock:
            v = self._read().get(sid)
        return v if isinstance(v, dict) else None

    def put(self, sid, rec):
        with self.lock:
            d = self._read()
            d.pop(sid, None)
            d[sid] = {k: rec.get(k) for k in ("kind", "project", "path", "branch", "base_branch")}
            while len(d) > self.LIMIT:
                d.pop(next(iter(d)))
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(d, f)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except OSError:
                pass

    def forget(self, sid):
        with self.lock:
            d = self._read()
            if d.pop(sid, None) is None:
                return
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(d, f)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except OSError:
                pass

    def find_path(self, path):
        """The worktree record whose folder is path, or None."""
        real = os.path.realpath(path)
        with self.lock:
            d = self._read()
        for v in d.values():
            if isinstance(v, dict) and v.get("kind") == "worktree" and isinstance(v.get("path"), str) \
                    and os.path.realpath(v["path"]) == real:
                return v
        return None

    def count_path(self, path):
        """How many sessions record the worktree folder path."""
        real = os.path.realpath(path)
        with self.lock:
            d = self._read()
        return sum(1 for v in d.values() if isinstance(v, dict) and v.get("kind") == "worktree"
                   and isinstance(v.get("path"), str) and os.path.realpath(v["path"]) == real)

    def paths_for(self, project):
        """Worktree folders recorded for sessions of project."""
        real = os.path.realpath(project)
        with self.lock:
            d = self._read()
        return sorted({v["path"] for v in d.values() if isinstance(v, dict) and v.get("kind") == "worktree"
                       and isinstance(v.get("path"), str) and isinstance(v.get("project"), str)
                       and os.path.realpath(v["project"]) == real})


# ---------------------------------------------------------------- the report
def _base_ahead(path, base):
    n = _out(path, "rev-list", "--count", f"{base}..HEAD") if _BRANCH.fullmatch(base or "") else None
    return int(n) if n and n.isdigit() else 0


def report(path, project, rec=None, name=None):
    """The "environment" and "changes" parts of the session panel for the folder the agent runs in.
    path: that folder (a project, or a recorded worktree); project: the base project; rec: the worktree record."""
    kind = "worktree" if rec and rec.get("kind") == "worktree" else "local"
    repo = is_git(path) and (kind == "local" or links_to(project, path))
    info = branch_info(path) if repo else {"branch": None, "head": None, "upstream": None, "ahead": 0, "behind": 0}
    ch = changes(path) if repo else {"files": [], "added": 0, "removed": 0, "count": 0, "truncated": False}
    env = {"kind": kind, "path": path, "project": project, "name": name or os.path.basename(project.rstrip("/")) or project,
           "branch": info["branch"],
           "base_branch": (rec or {}).get("base_branch") if kind == "worktree" else None,
           "head": info["head"], "upstream": info["upstream"], "ahead": info["ahead"], "behind": info["behind"],
           "repo": repo_slug(project if kind == "worktree" else path) if repo else None,
           "is_git": repo, "dirty": ch["count"] > 0}
    if kind == "worktree" and repo and env["base_branch"]:
        env["base_ahead"] = _base_ahead(path, env["base_branch"])    # commits the worktree has that its base doesn't
    return env, ch


# ---------------------------------------------------------------- where the context went
# Estimated from the session's transcript (the frames the Hub keeps, replayed from the agent's history when a
# session is opened): user and assistant text, and what the tools were given and returned. Nothing here is
# exact; the page labels it an estimate. The agent's own context figure (context.used) calibrates it.
CHARS_PER_TOKEN = 3.6
MAX_FRAMES = 20000                 # newest frames read
MAX_CHARS = 5 * 1024 * 1024        # newest characters of text read
MAX_SECONDS = 1.0                  # time spent reading
MAX_TOOLS = 30
_CACHE_SIZE = 64
_cache = {}
_cache_lock = threading.Lock()
_AGENT_TOOLS = {"agent", "task", "create_sub_session", "send_message", "list_agents", "task_stop"}


def _tok(chars):
    return int(math.ceil(chars / CHARS_PER_TOKEN)) if chars > 0 else 0


def _str(v):
    return v if isinstance(v, str) else ""


def _tool_chars(f):
    """(input characters, output characters) of a tool frame's text."""
    inp = sum(len(_str(f.get(k))) for k in ("command", "path", "description"))
    out = 0
    for c in f.get("content") if isinstance(f.get("content"), list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "diff":
            inp += len(_str(c.get("oldText"))) + len(_str(c.get("newText"))) + len(_str(c.get("path")))
        else:
            out += len(_str(c.get("text")))
    return inp, out


def _frame_size(f):
    k = f.get("type")
    if k in ("message_chunk", "user_chunk"):
        return len(_str(f.get("text")))
    if k == "tool":
        return sum(_tool_chars(f)) + len(_str(f.get("title")))
    return 0


def split_tool_name(name):
    """(connector, tool) for an MCP tool named mcp__<server>__<tool>; (None, name) for any other."""
    if isinstance(name, str) and name.startswith("mcp__"):
        server, sep, tool = name[5:].partition("__")
        if server and sep and tool:
            return server, tool
        if server and not sep:
            return server, server
    return None, name


def _pretty(name):
    words = re.sub(r"[_\-]+", " ", str(name)).strip()
    return (words[:1].upper() + words[1:]) if words else "Tool"


# context categories for tool calls: (key, label, tool-name hints, ACP kinds)
TOOL_GROUPS = (
    ("tools_shell", "Shell commands", ("shell", "bash", "exec", "terminal", "command"), ("execute",)),
    ("tools_read", "File reads", ("read", "list_dir", "ls", "view"), ("read",)),
    ("tools_edit", "File edits", ("edit", "write", "patch", "replace", "delete", "move", "rename", "notebook"),
     ("edit", "delete", "move")),
    ("tools_search", "Search", ("grep", "glob", "search_file", "find", "search"), ("search",)),
    ("tools_web", "Web", ("web", "fetch", "http", "browse"), ("fetch",)),
    ("tools_agents", "Subagents", (), ()),
    ("tools_mcp", "Connector tools", (), ()),
    ("tools_other", "Other tools", (), ()),
)
_GROUP_LABELS = {k: label for k, label, _, _ in TOOL_GROUPS}


def tool_group(name, c):
    """Key of the TOOL_GROUPS category of a tool call (name, then the agent's own kind)."""
    server, tool = split_tool_name(name)
    if server:
        return "tools_mcp"
    if name in _AGENT_TOOLS or c.get("delegate"):
        return "tools_agents"
    low = str(tool or "").lower()
    if "web" in low or "fetch" in low:           # web_search is a web call, not a file search
        return "tools_web"
    for key, _, hints, kinds in TOOL_GROUPS:
        if any(h in low for h in hints):
            return key
    for key, _, _, kinds in TOOL_GROUPS:
        if c.get("kind") in kinds:
            return key
    return "tools_other"


def _tool_entry(name, f):
    server, tool = split_tool_name(name)
    if server:
        kind = "mcp"
    elif name in _AGENT_TOOLS or "delegate" in f:
        kind = "agent"
    else:
        kind = "builtin"
    return {"name": name, "label": _pretty(tool), "connector": server, "kind": kind,
            "calls": 0, "errors": 0, "chars": 0}


def transcript(frames):
    """Reads Shiel frames (newest MAX_FRAMES, newest MAX_CHARS of text, MAX_SECONDS) into
    {"messages", "tool_results", "tools", "connectors", "truncated"}: token estimates of the user's and
    assistant's text and of tool calls (inputs and outputs), and the tools and connectors used.
    Steps a subagent took (frames with a "parent") count in tools and connectors but not in the main context."""
    frames = [f for f in frames if isinstance(f, dict)]
    truncated = len(frames) > MAX_FRAMES
    frames = frames[-MAX_FRAMES:]
    budget, first = MAX_CHARS, 0
    for i in range(len(frames) - 1, -1, -1):          # newest first, until the character budget is spent
        budget -= _frame_size(frames[i])
        if budget < 0:
            first, truncated = i + 1, True
            break
    deadline = time.monotonic() + MAX_SECONDS
    msg_chars = res_chars = 0
    group_chars = {}
    calls = {}                                         # tool id -> merged fields, in order of first sight
    for i, f in enumerate(frames[first:]):
        if i % 512 == 511 and time.monotonic() > deadline:
            truncated = True
            break
        k = f.get("type")
        if k == "history_trimmed":
            truncated = True
        elif k in ("message_chunk", "user_chunk"):
            msg_chars += len(_str(f.get("text")))
        elif k == "tool":
            tid = f.get("id")
            c = calls.setdefault(tid if isinstance(tid, str) and tid else f"#{i}", {})
            for key in ("name", "kind", "title", "command", "path", "description", "content", "status",
                        "parent", "delegate"):
                if f.get(key):
                    c[key] = f[key]
    tools = {}
    for c in calls.values():
        name = _str(c.get("name")) or _str(c.get("kind")) or _str(c.get("title")).split(" ")[0][:40] or "tool"
        t = tools.get(name)
        if t is None:
            t = tools[name] = _tool_entry(name, c)
        inp, out = _tool_chars(c)
        if not (inp or out):
            inp = len(_str(c.get("title")))
        t["calls"] += 1
        t["errors"] += c.get("status") == "failed"
        t["chars"] += inp + out
        if not c.get("parent"):
            res_chars += inp + out
            g = tool_group(name, c)
            group_chars[g] = group_chars.get(g, 0) + inp + out
    listed = sorted(tools.values(), key=lambda t: (-t["chars"], -t["calls"], t["name"]))
    out_tools = [{"name": t["name"], "label": t["label"], "connector": t["connector"], "kind": t["kind"],
                  "calls": t["calls"], "errors": t["errors"], "tokens": _tok(t["chars"])} for t in listed[:MAX_TOOLS]]
    conns = {}
    for t in tools.values():
        if t["connector"]:
            c = conns.setdefault(t["connector"], {"name": t["connector"], "kind": "mcp", "calls": 0, "tools": 0})
            c["calls"] += t["calls"]
            c["tools"] += 1
    connectors = sorted((c for c in conns.values() if c["calls"] > 0), key=lambda c: (-c["calls"], c["name"]))
    return {"messages": _tok(msg_chars), "tool_results": _tok(res_chars), "tools": out_tools,
            "groups": {k: _tok(v) for k, v in group_chars.items() if v > 0},
            "connectors": connectors, "truncated": truncated}


def _split_results(groups, total):
    """Tool calls and results as one category per kind of tool, scaled to `total` tokens."""
    raw = [(k, groups[k]) for k, _, _, _ in TOOL_GROUPS if groups.get(k)]
    have = sum(n for _, n in raw)
    if total <= 0:
        return []
    if not raw or have <= 0:
        return [("tool_results", "Tool calls and results", total)]
    out, left = [], total
    for i, (k, n) in enumerate(raw):
        t = left if i == len(raw) - 1 else min(left, int(round(n * total / have)))
        left -= t
        out.append((k, _GROUP_LABELS[k], t))
    return out


# ---------------------------------------------------------------- what the agent loads at the start
MEMORY_FILES = ("QWEN.md", "AGENTS.md", "CLAUDE.md",
                os.path.join(".qwen", "QWEN.md"), os.path.join(".claude", "CLAUDE.md"))
MAX_LOADED = 256 * 1024      # bytes read from any one file


def _read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read(MAX_LOADED)
    except OSError:
        return ""


def _front(text, *keys):
    """The values of `keys` in a markdown file's front matter (one line each, quotes kept)."""
    m = re.match(r"---\s*\n(.*?)\n---", text, re.S)
    out = {}
    for line in (m.group(1) if m else "").splitlines():
        k, sep, v = line.partition(":")
        if sep and k.strip() in keys:
            out[k.strip()] = v.strip()
    return out


def loaded_parts(home, project):
    """Tokens the agent reads before the conversation begins, as {"memory", "agents", "skills"}: instruction
    files (whole), and the name and description of each custom agent and skill (what the model is shown)."""
    roots = [r for r in (home, os.path.join(project, ".qwen") if project else None,
                         os.path.join(project, ".claude") if project else None) if r]
    memory = sum(len(_read(os.path.join(home, n))) for n in ("QWEN.md", "CLAUDE.md")) if home else 0
    if project:
        memory += sum(len(_read(os.path.join(project, n))) for n in MEMORY_FILES)
    agents = skills = 0
    for r in roots:
        try:
            for n in sorted(os.listdir(os.path.join(r, "agents")))[:100]:
                if n.endswith(".md"):
                    v = _front(_read(os.path.join(r, "agents", n)), "name", "description")
                    agents += sum(len(x) for x in v.values())
        except OSError:
            pass
        try:
            for n in sorted(os.listdir(os.path.join(r, "skills")))[:200]:
                v = _front(_read(os.path.join(r, "skills", n, "SKILL.md")), "name", "description")
                skills += sum(len(x) for x in v.values())
        except OSError:
            pass
    return {"memory": _tok(memory), "agents": _tok(agents), "skills": _tok(skills)}


LOADED_LABELS = (("skills", "Skills"), ("memory", "Memory files"), ("agents", "Custom agents"))


def breakdown(stats, used=None, size=None, loaded=None):
    """The "breakdown" object: categories of the context in tokens, calibrated to the agent's own count when
    it is known (what the transcript can't account for is the system prompt and built-in tool definitions)."""
    msg, res = stats["messages"], stats["tool_results"]
    calibrated = isinstance(used, int) and not isinstance(used, bool) and used >= 0
    if calibrated:
        seen = msg + res
        if seen > used:
            k = used / seen if seen else 0
            msg = int(msg * k)
            res = used - msg
        system = used - msg - res
    else:
        used, system = msg + res, 0
    # instruction files, skills and custom agents are part of the system remainder, so they come out of it
    parts = [(k, label, int((loaded or {}).get(k) or 0)) for k, label in LOADED_LABELS]
    parts = [x for x in parts if x[2] > 0 and (calibrated or msg + res)]
    have = sum(n for _, _, n in parts)
    if calibrated and have > system:
        k = system / have if have else 0
        parts = [(a, b, int(n * k)) for a, b, n in parts]
        have = sum(n for _, _, n in parts)
    if not calibrated:
        used += have
    else:
        system -= have
    cats = [("messages", "Messages", msg)] + _split_results(stats.get("groups") or {}, res)
    cats += [("system", "System prompt and tools", system)] + parts
    return {"estimated": True, "size": size if isinstance(size, int) and size > 0 else None, "used": used,
            "calibrated": calibrated, "truncated": stats["truncated"],
            "categories": [{"key": key, "label": label, "tokens": n} for key, label, n in cats if n > 0]}


def insights(sid, epoch, n, get_frames, used=None, size=None, loaded=None):
    """(breakdown, tools, connectors) for a session. The transcript is read once per (session, epoch, frame
    count); get_frames() is only called on a miss and returns the session's frames."""
    key = (sid, epoch, n)
    with _cache_lock:
        stats = _cache.get(key)
        if stats is not None:
            _cache[key] = _cache.pop(key)
    if stats is None:
        try:
            stats = transcript(get_frames())
        except Exception:  # noqa: BLE001  (an odd frame must not break the panel)
            stats = {"messages": 0, "tool_results": 0, "tools": [], "groups": {}, "connectors": [], "truncated": False}
        with _cache_lock:
            _cache[key] = stats
            while len(_cache) > _CACHE_SIZE:
                _cache.pop(next(iter(_cache)))
    return breakdown(stats, used, size, loaded), stats["tools"], stats["connectors"]
