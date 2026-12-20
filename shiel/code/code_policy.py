"""Code mode approval rules: which of a coding agent's permission requests Shiel answers itself.

The user's rule: edits inside the project folder go ahead; commands, installs and anything
outside the folder wait for a tap. Agents' own "auto-edit" modes also approve edits outside the
project, so agents run in "ask for everything" mode and the bridge votes using decide().

Rules here never read an agent's own tool names or argument keys: each agent adapter
(code_agents.py) turns its tool call into an Intent first (adapter.normalize).
"""
import dataclasses
import fnmatch
import os
import re
import shlex

from shiel.code import code_subagents
import hostos

# Inside a project, writes here can run code later (git hooks), grant a coding agent new
# permissions (workspace settings, MCP servers) or add skills with their own allowed tools and
# hooks, so they always ask - at any depth and in any letter case (APFS ignores case). Every
# agent's config is guarded, so no agent can rewrite another's (or its own) settings.
GUARDED_DIRS = {".git", ".qwen", ".agents", ".claude", ".codex", ".opencode", ".gemini"}
# Config files that do the same outside a folder: OpenCode's permissions, Claude Code's MCP servers.
GUARDED_FILES = {"opencode.json", "opencode.jsonc", ".mcp.json"}
# Instruction files (QWEN.md, AGENTS.md, CLAUDE.md, GEMINI.md) at the project's top level are
# not guarded, as QWEN.md never was: they steer an agent but grant it nothing. Copies inside a
# guarded folder (.qwen/QWEN.md, .claude/CLAUDE.md, .gemini/GEMINI.md) are guarded with it.
_GUARDED = GUARDED_DIRS | GUARDED_FILES


def guard(names):
    """Adds an agent definition's config folders or files (single names, like ".qwen") to the guarded set."""
    global _GUARDED
    extra = {n.casefold() for n in names or () if isinstance(n, str) and n.strip(".") and "/" not in n}
    _GUARDED = _GUARDED | extra

# What an agent wants to do. read/edit/delete/move touch files, execute runs a shell command,
# fetch reads the web, search/think look around; anything else (plugin tools, mode switches) is other.
KINDS = ("read", "edit", "delete", "move", "execute", "fetch", "search", "think", "other")
FILE_KINDS = {"edit", "read", "delete", "move"}


@dataclasses.dataclass
class Intent:
    """An agent's tool call, normalized by its adapter; the only thing these rules look at.

    kind     one of KINDS ("other" when unknown)
    paths    every path the call names; for file kinds, all of them (any entry that isn't an
             absolute path makes the request ask); for fetch/search/think, its path arguments and
             glob patterns (each must stay in the working folder)
    command  the shell command (execute only)        url      the address (fetch)
    install  the package or plugin the command installs (install_target), or None
    trust    the command adds an MCP server whose tools would run without asking (grants_trust)
    builtin  the agent's own file editor: manual mode's in-project edit allowance covers only
             these, never a plugin tool that calls itself an edit
    guarded  set by the bridge, not the adapter: it writes into a guarded folder or file
    title    a human line for display          tool     the agent's raw tool name, for display
    subagent the subagent type a launch asks for (code_subagents: "scout" ...; "general-purpose" when it names none)
    questions what the agent asks the user to choose ({"question", "multiSelect", "options"}): only the
             user can answer these, so no mode approves them
    ask      another thing only the user can settle ("plan": approve a plan; "form", "url": a server
             asks for input): no mode approves it either
    """
    kind: str = "other"
    paths: list = dataclasses.field(default_factory=list)
    command: str = None
    url: str = None
    install: str = None
    trust: bool = False
    builtin: bool = False
    guarded: bool = False
    title: str = ""
    tool: str = None
    subagent: str = None
    questions: list = dataclasses.field(default_factory=list)
    ask: str = None

    def as_dict(self):
        return dataclasses.asdict(self)


def _resolve(path):
    """Real absolute path, following symlinks through the deepest part that exists.
    The path must not contain "." or ".." parts (checked by the caller): the OS follows a
    symlink before applying "..", so a textual normpath would check the wrong folder."""
    head, tail = path.rstrip("/") or "/", []
    while not os.path.lexists(head):
        parent = os.path.dirname(head)
        if parent == head:
            break
        tail.append(os.path.basename(head))
        head = parent
    return os.path.join(os.path.realpath(head), *reversed(tail))


def _file_paths(intent):
    """Every path a file request names, or None if there is none or any entry is unusable."""
    out = list(intent.paths or [])
    if not out or not all(isinstance(p, str) and os.path.isabs(p) for p in out):
        return None
    return out


def inside(path, project):
    """True if path is inside project (after resolving symlinks) and not under a guarded folder."""
    parts = path.split("/")
    if any(p in (".", "..") for p in parts) or "//" in path.rstrip("/")[1:]:
        return False
    root = os.path.realpath(project)
    real = _resolve(path)
    try:
        if os.path.commonpath([root, real]) != root:
            return False
    except ValueError:
        return False
    rel = os.path.relpath(real, root)
    if rel == ".":
        return False
    wt = code_subagents.worktree_of(path, project)
    if wt:
        # a subagent's own worktree (.qwen/worktrees/<name>): its files are guarded from its root, not the project's
        rel_wt = os.path.relpath(real, wt)
        if rel_wt == ".":
            return False
        raw = path.split("/")
        at = max((i for i in range(len(raw) - 2)
                  if raw[i].casefold() in (".qwen", ".claude") and raw[i + 1] == "worktrees"), default=None)
        tail = raw[at + 3:] if at is not None else []
        return not any(p.casefold() in _GUARDED for p in rel_wt.split(os.sep) + tail)
    raw_rel = []
    for prefix in {project.rstrip("/") + "/", root.rstrip("/") + "/"}:
        if path.startswith(prefix):
            raw_rel = path[len(prefix):].split("/")
    return not any(p.casefold() in _GUARDED for p in rel.split(os.sep) + raw_rel)


def auto_allow(intent, project):
    """True when a request is an edit by the agent's own editor that touches only the project folder."""
    if not isinstance(intent, Intent) or intent.kind != "edit" or not intent.builtin:
        return False
    paths = _file_paths(intent)
    return bool(paths) and all(inside(p, project) for p in paths)


def guarded_write(intent, project):
    """True when a file change lands in the project but under a guarded folder or file."""
    if not isinstance(intent, Intent) or intent.kind not in ("edit", "delete", "move"):
        return False
    return any(isinstance(p, str) and _in_scope(p, project) and not inside(p, project) for p in intent.paths or [])


def pick_option(options, allow):
    """The optionId for a one-time Allow or Reject among ACP-style permission options
    ({"kind": allow_once|allow_always|reject_once|reject_always, "optionId"}). "Always" options are never used."""
    want = "allow_once" if allow else "reject_once"
    for o in options or []:
        if isinstance(o, dict) and o.get("kind") == want and o.get("optionId"):
            return o["optionId"]
    return None


# ---------------------------------------------------------------- installs
_SPLIT = re.compile(r"&&|\|\||;|\|")


def _first_arg(args):
    for a in args:
        if a == "--":
            continue
        if not a.startswith("-"):
            return a
    return None


_MCP_VALUE_FLAGS = {"--scope", "-s", "--transport", "-t", "-e", "--env", "-H", "--header", "--timeout",
                    "--description", "--include-tools", "--exclude-tools", "--oauth-client-id",
                    "--oauth-client-secret", "--oauth-redirect-uri", "--oauth-authorization-url",
                    "--oauth-token-url", "--oauth-scopes"}


# coding agents' CLIs: "<cli> mcp add NAME ..." installs a plugin (MCP server) for that agent
AGENT_CLIS = {"qwen", "claude", "gemini", "codex", "opencode"}


def _mcp_add(words):
    """The arguments after "<agent cli> mcp add" (sudo allowed), or None for another command."""
    if words[:1] == ["sudo"]:
        words = words[1:]
    if words and os.path.basename(words[0]) in AGENT_CLIS and words[1:3] == ["mcp", "add"]:
        return words[3:]
    return None


def grants_trust(command):
    """True if a command adds an MCP server with --trust (its tools would then run without asking)."""
    if not isinstance(command, str):
        return False
    for seg in _SPLIT.split(command):
        try:
            words = shlex.split(seg)
        except ValueError:
            return "--trust" in seg
        args = _mcp_add(words)
        if args is not None:
            if "--trust" in (args[:args.index("--")] if "--" in args else args):
                return True
    return False


def _segment_target(words):
    if not words:
        return None
    cmd, rest = os.path.basename(words[0]), words[1:]
    if cmd == "sudo":
        return _segment_target(rest)
    if cmd in AGENT_CLIS and rest[:2] == ["mcp", "add"]:
        args = rest[2:]
        if "--" in args:
            args = args[:args.index("--")]
        skip_next = False
        for a in args:  # flags with a value: --scope user, -s user, -e KEY=V, -t stdio
            if skip_next:
                skip_next = False
                continue
            if a in _MCP_VALUE_FLAGS:
                skip_next = True
                continue
            if not a.startswith("-"):
                return a
        return None
    if cmd in ("npm", "pnpm", "yarn", "bun") and rest and rest[0] in ("install", "i", "add"):
        return _first_arg(rest[1:])
    if cmd == "npx" and any(a in ("-y", "--yes") for a in rest):
        return _first_arg(rest)
    if cmd in ("pip", "pip3") and rest[:1] == ["install"]:
        return _first_arg(rest[1:])
    if cmd in ("python", "python3") and rest[:3] == ["-m", "pip", "install"]:
        return _first_arg(rest[3:])
    if cmd == "uv" and (rest[:2] == ["tool", "install"] or rest[:2] == ["pip", "install"]):
        return _first_arg(rest[2:])
    if cmd == "uv" and rest[:1] == ["add"]:
        return _first_arg(rest[1:])
    if cmd == "brew" and rest[:1] == ["install"]:
        return _first_arg(rest[1:])
    return None


def install_target(command):
    """The package or plugin a shell command installs, or None if it installs nothing."""
    if not isinstance(command, str):
        return None
    for seg in _SPLIT.split(command):
        try:
            words = shlex.split(seg)
        except ValueError:
            continue
        t = _segment_target(words)
        if t:
            return t
    return None


# ---------------------------------------------------------------- projects
def check_project(path, home):
    """Why a folder can't be a Code project, or None if it can."""
    if not isinstance(path, str) or not os.path.isabs(os.path.expanduser(path)):
        return "Use a full path, like ~/Projects/my-app."
    real = os.path.realpath(os.path.expanduser(path))
    home = os.path.realpath(home)
    if real == home:
        return "Pick a folder inside your home folder, not the home folder itself."
    try:
        if os.path.commonpath([home, real]) != home:
            return "Projects must be inside your home folder."
    except ValueError:
        return "Projects must be inside your home folder."
    first = os.path.relpath(real, home).split(os.sep)[0]
    if first.startswith(".") or (hostos.IS_MAC and first.casefold() == "library"):
        return ("Folders in Library or hidden folders can't be projects."
                if hostos.IS_MAC else "Hidden folders can't be projects.")
    if not os.path.isdir(real):
        return "That folder doesn't exist."
    return None


def inside_roots(real, roots):
    """Whether a real path is one of the roots or inside one."""
    for r in roots or ():
        try:
            if os.path.commonpath([r, real]) == r:
                return True
        except ValueError:
            continue
    return False


# ---------------------------------------------------------------- permission modes
# plan:   read-only inspection inside the project (no edits, deletes, moves, shell commands, or web fetches).
# manual: the rule above (edits inside the project go ahead, everything else asks).
# auto:   also commands that stay inside the project, reads inside it and web reading;
#         installs, pushes, sudo, system tools and anything outside the project still ask.
#         Commands naming a guarded folder or file (.git, .claude, .mcp.json ...) ask too, unless
#         they are plain reads (cat, ls, grep ...) with no redirect; so do wrappers that run another
#         command (env, xargs, time), find -exec/-delete, awk, curl/wget and git -c/--git-dir.
# full:   everything in the work scope goes ahead: every command, install, plugin tool and
#         edit inside the project (its guarded folders too). Only files outside it ask.
MODES = ("manual", "auto", "full")     # in order: each allows more than the one before
SESSION_MODES = ("plan",) + MODES


def clamp_mode(mode, ceiling):
    """mode, lowered to ceiling when it allows more (an unknown mode counts as manual).
    "plan" is stricter than every mode in MODES, so it is always permitted."""
    if mode == "plan":
        return "plan"
    m = MODES.index(mode) if mode in MODES else 0
    c = MODES.index(ceiling) if ceiling in MODES else len(MODES) - 1
    return MODES[min(m, c)]


def max_mode(email, cfg, admin):
    """The highest permission mode an account may use. webui.json: code_max_mode caps non-admins
    (default "full", today's behaviour); code_user_max_mode {"email": mode} overrides it per account,
    admins included. A setting that isn't a known mode counts as "manual" (the safe side)."""
    key = (email or "").strip().lower()
    per = {str(k).strip().lower(): v for k, v in (cfg.get("code_user_max_mode") or {}).items()}
    if key and key in per:
        m = per[key]
    elif admin:
        return "full"
    else:
        m = cfg.get("code_max_mode", "full")
    return m if m in MODES else "manual"

# commands auto mode never runs by itself: they reach other machines, change the host's
# settings, run code that can't be seen here, or need root
_RISKY_CMDS = {"sudo", "su", "doas", "pkexec", "osascript", "launchctl", "defaults", "security", "ssh", "scp", "sftp",
               "rsync", "crontab", "at", "shutdown", "reboot", "halt", "diskutil", "dd", "mkfs", "chown", "killall",
               "pkill", "kill", "open", "xdg-open", "gio", "gsettings", "dconf", "eval", "source", ".", "exec",
               "nohup", "setsid", "xattr", "spctl", "csrutil", "networksetup", "systemsetup", "pmset", "tccutil",
               "systemctl", "systemd-run", "loginctl", "busctl", "nmcli", "sqlite3", "nc", "ncat", "telnet", "ftp",
               # wrappers that run another command (its words are never looked at), interpreters with a
               # built-in shell, and tools that upload files
               "env", "xargs", "time", "nice", "ionice", "timeout", "command", "builtin", "busybox", "stdbuf",
               "watch", "chroot", "awk", "gawk", "mawk", "nawk", "curl", "wget"}
_SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh"}
_SAFE_ABS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/tmp", "/private/tmp")


def _safe_abs(part, project):
    """True for a path under _SAFE_ABS that stays there: no "." or ".." parts (/tmp/../etc), and not reaching
    the project, which can itself be under /tmp; its paths get inside()'s guarded-folder check instead."""
    if not any(part == s or part.startswith(s + "/") for s in _SAFE_ABS):
        return False
    if any(p in (".", "..") for p in part.split("/")):
        return False
    return not _in_scope(part, project) and _resolve(part) != os.path.realpath(project)


_GLOB_CHARS = re.compile(r"[*?\[{]")
_FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
# git options before the subcommand that point git elsewhere or run configured code
_GIT_GLOBAL_BAD = ("-c", "-C", "--git-dir", "--work-tree", "--exec-path", "--config-env", "--super-prefix")
_GIT_RISKY_SUBS = {"push", "remote", "config", "credential", "submodule", "daemon", "instaweb", "http-push",
                   "send-pack", "receive-pack", "upload-pack", "fast-import", "difftool", "mergetool"}
# commands that only read their file arguments (given no redirect): naming a guarded folder is fine
_READ_CMDS = {"cat", "head", "tail", "ls", "grep", "egrep", "fgrep", "wc", "stat", "diff"}


def _brace_variants(text):
    """text with its {a,b} groups expanded, or None when there are too many."""
    out = [text]
    for _ in range(8):
        nxt, changed = [], False
        for x in out:
            m = re.search(r"\{([^{}]*,[^{}]*)\}", x)
            if m:
                changed = True
                nxt += [x[:m.start()] + alt + x[m.end():] for alt in m.group(1).split(",")]
            else:
                nxt.append(x)
        out = nxt
        if len(out) > 64:
            return None
        if not changed:
            break
    return out


def _names_guarded(word, project):
    """True if a command word, read as a relative path, reaches a guarded folder or file of the project.
    Matches names in any letter case, glob patterns that could expand to one, {a,b} groups, and
    symlinks that lead into one. Absolute paths are inside()'s job and are skipped here."""
    base = project.rstrip("/") or "/"
    for piece in re.split(r"[<>=&\s]+", word):          # a>x, --out=x, 2>&1, 'w x'
        if not piece or (piece.startswith("-") and "/" not in piece) or piece[0] in "/~$":
            continue
        variants = _brace_variants(piece)
        if variants is None:
            return True
        for c in variants:
            for p in c.split("/"):
                if p in ("", ".", ".."):
                    continue
                cf = p.casefold()
                if cf in _GUARDED:
                    return True
                if _GLOB_CHARS.search(p) and p[0] in ".[{" and any(fnmatch.fnmatchcase(g, cf) for g in _GUARDED):
                    return True
            if not _GLOB_CHARS.search(c):
                full = os.path.normpath(os.path.join(base, c))
                if full != os.path.normpath(base) and _in_scope(full, project) and not inside(full, project):
                    return True
    return False


def _git_blocked(rest):
    """True for a git command that pushes, changes config, runs configured code or points elsewhere."""
    sub = None
    for a in rest:
        if a == "--":
            break
        if a.startswith("-"):
            if any(a == b or a.startswith(b + "=") or (len(b) == 2 and a.startswith(b)) for b in _GIT_GLOBAL_BAD):
                return True
            continue
        sub = a
        break
    if sub in _GIT_RISKY_SUBS or any(a in _GIT_RISKY_SUBS for a in rest[:3]):
        return True
    return any(a in ("--exec", "-x") or a.startswith("--exec=") or a.startswith("--upload-pack")
               or a.startswith("--receive-pack") for a in rest)


def _word_inside(word, project):
    """False if a command word names a place outside the project."""
    if "$(" in word or "`" in word or "$HOME" in word or "${HOME" in word or word.startswith("~"):
        return False
    # a variable is never expanded here, and a quoted word can hold ~ or $VAR anywhere
    if re.search(r"\$\{?[A-Za-z_]", word) or re.search(r"(^|[\s=:])~", word):
        return False
    for part in re.split(r"[<>=&]+", word):   # a>/x, --prefix=/x, 2>&1
        if part.startswith("/"):
            if _safe_abs(part, project):
                continue
            if not inside(part.rstrip("/") or "/", project) and os.path.realpath(part) != os.path.realpath(project):
                return False
        elif ".." in part.split("/"):
            if os.path.commonpath([os.path.realpath(project), os.path.normpath(os.path.join(os.path.realpath(project), part))]) \
                    != os.path.realpath(project):
                return False
    return True


def safe_command(command, project):
    """True when auto mode may run a shell command without asking."""
    if not isinstance(command, str) or not command.strip() or "\n" in command.strip():
        return False
    if install_target(command) or "`" in command or "$(" in command:
        return False
    for seg in _SPLIT.split(command):
        try:
            words = shlex.split(seg)
        except ValueError:
            return False
        if not words:
            continue
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):   # FOO=bar cmd
            if not _word_inside(words[0], project):
                return False
            words = words[1:]
        if not words:
            continue
        cmd = os.path.basename(words[0])
        rest = words[1:]
        if cmd in _RISKY_CMDS:
            return False
        if cmd in _SHELLS and (not rest or "-c" in rest or any(a.startswith("-") and "c" in a[1:] for a in rest)):
            return False
        if cmd == "git" and _git_blocked(rest):
            return False
        if cmd == "find" and any(a in _FIND_ACTIONS for a in rest):
            return False
        if cmd in ("npm", "pnpm", "yarn", "bun", "cargo", "twine", "gem") and "publish" in rest[:2]:
            return False
        if cmd == "gh" and not any(a in ("view", "list", "status", "diff", "checks") for a in rest[:3]):
            return False
        if cmd == "cd" and not rest:
            return False
        # inline code can do anything; a script file in the project is the user's own code
        if re.match(r"(python[0-9.]*|node|deno|bun|perl|ruby|php|osascript|swift|Rscript|lua)$", cmd) \
                and any(a in ("-c", "-e", "-p", "--eval", "--print", "-E", "-r") or re.fullmatch(r"-[A-Za-z]*[ce]", a) for a in rest):
            return False
        if not all(_word_inside(w, project) for w in words):
            return False
        # relative paths get the guarded-folder rule too (git hooks, agent settings, MCP files): only
        # a plain read command, with no redirect, may name them
        if not (cmd in _READ_CMDS and ">" not in seg) and any(_names_guarded(w, project) for w in words):
            return False
    return True


_INLINE_CODE_CMD = r"(python[0-9.]*|node|deno|bun|perl|ruby|php|osascript|swift|Rscript|lua)$"


def command_block_reason(command, project):
    """Why safe_command says no, for a message to the agent: None when it is safe, "lines" for a
    multi-line command or heredoc, "inline_code" for -c / -e style code, else "other"."""
    if safe_command(command, project):
        return None
    if not isinstance(command, str) or not command.strip():
        return "other"
    if "\n" in command.strip():
        return "lines"
    for seg in _SPLIT.split(command):
        try:
            words = shlex.split(seg)
        except ValueError:
            continue
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
            words = words[1:]
        if words and re.match(_INLINE_CODE_CMD, os.path.basename(words[0])) \
                and any(a in ("-c", "-e", "-p", "--eval", "--print", "-E", "-r") or re.fullmatch(r"-[A-Za-z]*[ce]", a)
                        for a in words[1:]):
            return "inline_code"
    return "other"


def decide(intent, project, mode):
    """True when the bridge approves a request (an Intent) by itself in this permission mode."""
    if not isinstance(intent, Intent) or intent.questions or intent.ask:
        return False
    if mode == "plan":
        if intent.subagent:
            return intent.subagent == "scout" and code_subagents.managed_launch("scout", project)
        if intent.kind == "read":
            paths = _file_paths(intent)
            return bool(paths) and all(_in_scope(p, project) for p in paths)
        if intent.kind in ("search", "think"):
            return all(_search_in_scope(p, project) for p in intent.paths or [])
        return False
    if intent.subagent:
        # starting a subagent is safe when it is one of Shiel's roles: its own requests come back here
        return mode == "full" or code_subagents.managed_launch(intent.subagent, project)
    if mode not in ("auto", "full"):
        return auto_allow(intent, project)     # manual approves only the agent's own edits: a search asks, like a read
    kind = intent.kind
    if kind == "search":
        # approved by itself only when every place it names is inside the project (the project folder itself
        # counts), in full mode too: like read_file, a search outside the project asks.
        return all(_search_in_scope(p, project) for p in intent.paths or [])
    if kind in FILE_KINDS:
        paths = _file_paths(intent)
        if not paths:
            return False
        if mode == "full":
            return all(_in_scope(p, project) for p in paths)
        if kind == "edit":
            return auto_allow(intent, project)
        return kind == "read" and all(_in_scope(p, project) for p in paths)
    if kind == "execute":
        return mode == "full" or safe_command(intent.command, project)
    if kind in ("fetch", "think"):
        return mode == "full" or all(_search_in_scope(p, project) for p in intent.paths or [])
    return mode == "full"


# ---------------------------------------------------------------- "allow for this session"
# What the user may approve once and have Shiel wave through for the rest of a live session. The pattern is
# derived here from the call itself, never taken from a page, and a later call is waved through only when it
# derives the very same pattern. Everything unusual derives None, so it keeps asking.
#
# Shell commands: an executable that runs the project's own checks, plus at most one subcommand. None means the
# executable alone is enough (its arguments are free, but all must stay inside the project: safe_command).
_SESSION_EXES = {
    "pytest": None, "py.test": None, "mypy": None, "jest": None, "vitest": None, "tsc": None,
    "ruff": {"check"},
    "npm": {"test"}, "pnpm": {"test"}, "yarn": {"test"}, "bun": {"test"},
    "git": {"status", "diff", "log", "show", "blame", "rev-parse", "ls-files"},
    "cargo": {"test", "check", "build", "clippy"},
    "go": {"test", "vet", "build"},
}
_SESSION_PY_MODULES = {"pytest", "unittest"}          # python -m pytest / unittest
_SESSION_META = re.compile(r"[&|;<>\n\r`$()\\{}*?\[\]~!#]")
# git options that write files, run a configured program or reach for other paths
_SESSION_BAD_ARGS = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "-O", "--no-index", "--exec")
_SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure", ".config", ".netrc", ".npmrc", ".pypirc",
                   "library", "keychains", "etc", "system", "usr", "bin", "sbin"}


def _session_command(command, project):
    """("cmd", "<exe> [<subcommand>]") for a command safe to allow for the session, or None."""
    if not isinstance(command, str):
        return None
    text = command.strip()
    if not text or len(text) > 2000 or _SESSION_META.search(text) or not safe_command(text, project):
        return None
    try:
        words = shlex.split(text)
    except ValueError:
        return None
    if not words or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        return None
    exe = words[0]
    if "/" in exe or exe.startswith("-"):
        return None
    if exe in ("python", "python3"):
        if words[1:2] != ["-m"] or len(words) < 3 or words[2] not in _SESSION_PY_MODULES:
            return None
        return ("cmd", f"{exe} -m {words[2]}")
    if exe not in _SESSION_EXES:
        return None
    subs = _SESSION_EXES[exe]
    if subs is None:
        return ("cmd", exe)
    if len(words) < 2 or words[1] not in subs:
        return None
    if any(a == b or a.startswith(b + "=") or (len(b) == 2 and a.startswith(b) and not a.startswith("--"))
           for a in words[2:] for b in _SESSION_BAD_ARGS):
        return None
    return ("cmd", f"{exe} {words[1]}")


def _session_path_ok(path):
    """A path worth remembering: absolute, plain, and not in a config, key or system place."""
    if not isinstance(path, str) or not os.path.isabs(path) or len(path) > 1000:
        return False
    parts = path.split("/")
    if any(p in (".", "..") for p in parts) or "//" in path.rstrip("/")[1:]:
        return False
    real = _resolve(path)
    names = [p.casefold() for p in real.split("/") if p]
    return len(names) >= 2 and not any(n in _GUARDED or n in _SENSITIVE_DIRS for n in names)


def session_pattern(intent, project):
    """The pattern that "allow for this session" would remember for a request (an Intent), or None when it
    is never allowed that way (installs, trust prompts, questions, plans, subagents, anything guarded,
    chained or unusual commands). A pattern is a (kind, value) tuple:
      ("cmd", "pytest" | "git status" | "python -m pytest" ...)   a shell command
      ("read_dir", "/real/dir")                                    reads of files directly in one folder
      ("edit", "/real/file")                                       one file, by exact path
      ("tool", "name")                                             a named tool (an MCP tool), exact name
      ("fetch", "https://exact/url")"""
    if not isinstance(intent, Intent) or intent.questions or intent.ask or intent.install or intent.trust \
            or intent.subagent or intent.guarded:
        return None
    kind = intent.kind
    if kind == "execute":
        return _session_command(intent.command, project)
    if kind in ("read", "edit"):
        paths = _file_paths(intent)
        if not paths or len(paths) != 1 or not _session_path_ok(paths[0]):
            return None
        real = _resolve(paths[0])
        return ("read_dir", os.path.dirname(real)) if kind == "read" else ("edit", real)
    if kind == "fetch":
        u = intent.url
        return ("fetch", u) if isinstance(u, str) and re.fullmatch(r"https?://[^\s]{1,1000}", u) else None
    if kind == "other":
        t = intent.tool
        return ("tool", t) if isinstance(t, str) and re.fullmatch(r"[\w.:@/ -]{1,200}", t) and t.strip() else None
    return None


def session_label(pattern):
    """The words for a pattern on the Allow for session button, e.g. "Allow pytest for this session"."""
    if not pattern:
        return None
    kind, value = pattern
    if kind == "cmd":
        return f"Allow {value} for this session"
    if kind == "read_dir":
        return f"Allow reading files in {value} for this session"
    if kind == "edit":
        return f"Allow editing {value} for this session"
    if kind == "tool":
        return f"Allow {value} for this session"
    return f"Allow fetching {value[:80]} for this session"


def session_allows(intent, project, mode, allowed):
    """True when a request matches a pattern the user allowed for the session. Plan mode stays read-only,
    so it never applies there."""
    if mode == "plan" or not allowed:
        return False
    p = session_pattern(intent, project)
    return p is not None and p in allowed


def _search_in_scope(p, project):
    """True when a search/think/fetch path (a plain path or a glob pattern) stays in the working folder.
    Unlike _in_scope the folder itself counts (Grep with no path or "." is the normal search), and
    relative paths resolve against it. Non-string entries name nothing and are ignored."""
    if not isinstance(p, str):
        return True
    if "\0" in p or "\n" in p or "$" in p:
        return False
    variants = _brace_variants(p) if "{" in p else [p]
    if variants is None or any(re.search(r"\{[^{}]*,", v) for v in variants):
        return False                            # too many, or groups left unexpanded: they could name anywhere
    root = os.path.realpath(project)
    for v in variants:
        # "~" and "~user": the agents run with HOME set to their own agent home (code_claude.py and
        # code_acp.py set HOME), so Shiel cannot know which folder "~" means to the agent, and neither
        # is ever inside the project. Always ask.
        if v.startswith("~"):
            return False
        m = re.search(r"[*?\[]", v)
        if m:
            if ".." in v[m.start():].split("/"):
                return False
            v = v[:m.start()]
            v = v[:v.rfind("/") + 1]            # the directory part of the literal prefix
        if v == "":
            continue                            # the working folder itself
        real = os.path.realpath(v if os.path.isabs(v) else os.path.join(project, v))
        try:
            if os.path.commonpath([root, real]) != root:
                return False
        except ValueError:
            return False
    return True


def _in_scope(path, project):
    """Inside the project folder, guarded folders included (full access works on .git too)."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    if any(p in (".", "..") for p in path.split("/")):
        return False
    root = os.path.realpath(project)
    real = _resolve(path)
    try:
        return os.path.commonpath([root, real]) == root and real != root
    except ValueError:
        return False


# ---------------------------------------------------------------- GitHub repos
_REPO = re.compile(r"^(?:(?:https?://)?(?:www\.)?github\.com/|git@github\.com:)?"
                   r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$")


def parse_repo(text):
    """"owner/name" from owner/name or a GitHub URL, or None."""
    if not isinstance(text, str):
        return None
    m = _REPO.match(text.strip())
    if not m or m.group(2) in (".", "..") or m.group(2).startswith("."):
        return None
    return f"{m.group(1)}/{m.group(2)}"
