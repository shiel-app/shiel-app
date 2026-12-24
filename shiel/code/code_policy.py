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
import urllib.parse

from shiel.code import code_shell
from shiel.code import code_subagents
import hostos

# Inside a project, writes here can run code later (git hooks), grant a coding agent new
# permissions (workspace settings, MCP servers) or add skills with their own allowed tools and
# hooks, so they always ask - at any depth and in any letter case (APFS ignores case). Every
# agent's config is guarded, so no agent can rewrite another's (or its own) settings.
# Editor tasks and git hook folders run code too (.vscode, .husky, .githooks).
GUARDED_DIRS = {".git", ".qwen", ".agents", ".claude", ".codex", ".opencode", ".gemini", ".vscode", ".husky", ".githooks"}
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
    query    the words a web search sends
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
    query: str = None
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


# Files that usually hold passwords or keys: auto mode asks before reading one, because what it reads can
# leave the computer (a page fetch) or end up in a reply.
_SECRET_NAMES = {".env", ".envrc", ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".htpasswd", ".pgpass",
                 "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials", "credentials.json", "credentials.toml",
                 "auth.json", "master.key"}
_SECRET_GLOBS = (".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks", "*.ppk", "*.tfvars",
                 "*.tfstate", "*.tfstate.*", "*service-account*.json", "*serviceaccount*.json", "secrets.json",
                 "secrets.yaml", "secrets.yml", "secrets.toml", "secrets.env", "secret.json", "secret.yaml", "secret.yml")
_SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".secrets"}
_SECRET_SAMPLES = (".env", ".env.local", ".env.production", ".envrc", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
                   ".ssh", ".aws", ".secrets")
_TEMPLATE_ENDINGS = (".example", ".sample", ".template", ".dist", ".pub")


def secret_name(name):
    """True for a file name that usually holds secrets (templates like .env.example are not)."""
    n = str(name or "").casefold()
    if not n or n.endswith(_TEMPLATE_ENDINGS):
        return False
    return n in _SECRET_NAMES or any(fnmatch.fnmatchcase(n, g) for g in _SECRET_GLOBS)


def secret_path(path):
    """True when a path, or what its symlinks lead to, names a secret file or lies in a key folder."""
    if not isinstance(path, str) or not path:
        return False
    both = [path] + ([_resolve(path)] if os.path.isabs(path) and "\0" not in path else [])
    for p in both:
        parts = [x for x in p.split("/") if x]
        if parts and (secret_name(parts[-1]) or any(x.casefold() in _SECRET_DIRS for x in parts)):
            return True
    return False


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
def _segments(command):
    """The words of each command in a line, for the install and trust checks. Those only label a request or add a
    reason to ask, so a line the strict reader refuses is still split, roughly, at every shell mark."""
    parsed = code_shell.parse(command)
    if parsed is not None:
        segs = [[w.value for w in c.words] for c in parsed]
    else:
        segs = []
        for seg in re.split(r"[&|;\n(){}`]+", command):
            try:
                segs.append(shlex.split(seg))
            except ValueError:
                segs.append(seg.split())
    out = []
    for words in segs:
        while words and (words[0] in code_shell.KEYWORDS or words[0] == "$"
                         or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0])):
            words = words[1:]
        out.append(words)
    return out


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
    for words in _segments(command):
        args = _mcp_add(words)
        if args is not None:
            if "--trust" in (args[:args.index("--")] if "--" in args else args):
                return True
    return False


def _after(rest, *verbs):
    """The arguments after the first of verbs among a command's leading words (flags before it are skipped,
    including ones that take a value), or None."""
    seen = 0
    for i, a in enumerate(rest):
        if a == "--":
            break
        if a.startswith("-"):
            continue
        if a in verbs:
            return rest[i + 1:]
        seen += 1
        if seen > 1:
            break
    return None


def _segment_target(words):
    if not words:
        return None
    cmd, rest = os.path.basename(words[0]).casefold(), words[1:]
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
    args = None
    if cmd in ("npm", "pnpm", "yarn", "bun"):
        args = _after(rest, "install", "i", "add")
        if args is None and cmd != "npm":
            args = _after(rest, "dlx")
    elif cmd == "npx" and any(a in ("-y", "--yes") for a in rest):
        args = rest
    elif re.fullmatch(r"pip[0-9.]*", cmd):
        args = _after(rest, "install")
    elif re.fullmatch(r"python[0-9.]*", cmd) and "-m" in rest and rest[rest.index("-m") + 1:][:1] == ["pip"]:
        args = _after(rest[rest.index("-m") + 2:], "install")
    elif cmd == "uvx":
        args = rest
    elif cmd == "pipx":
        args = _after(rest, "install", "run")
    elif cmd == "uv":
        if rest[:1] in (["tool"], ["pip"]):
            args = _after(rest[1:], "install", "run")
        else:
            args = _after(rest, "add")
    elif cmd in ("brew", "cargo", "gem"):
        args = _after(rest, "install")
    elif cmd == "go":
        args = _after(rest, "get", "install")
    return None if args is None else _first_arg(args)


def install_target(command):
    """The package or plugin a shell command installs, or None if it installs nothing it names."""
    if not isinstance(command, str):
        return None
    for words in _segments(command):
        t = _segment_target(words)
        if t:
            return t
    return None


# Package managers whose listed subcommands download (and often run) code. Any of the words among the first
# positional arguments asks.
_FETCH_VERBS = {
    "npm": {"install", "i", "ci", "add", "in", "ins", "inst", "insta", "instal", "isnt", "isnta", "isntal", "update",
            "up", "upgrade", "exec", "x", "link", "rebuild", "it", "cit", "install-test", "install-ci-test", "audit",
            "dedupe", "ddp", "clean-install", "ic"},
    "pnpm": {"install", "i", "add", "update", "up", "upgrade", "dlx", "fetch", "import", "rebuild", "link", "env",
             "self-update", "setup", "dedupe"},
    "yarn": {"install", "add", "upgrade", "up", "upgrade-interactive", "dlx", "global", "link", "dedupe", "set",
             "plugin", "import", "rebuild"},
    "bun": {"install", "i", "add", "update", "upgrade", "link", "pm", "create"},
    "cargo": {"install", "add", "update", "fetch", "binstall", "publish", "yank", "login", "search"},
    "go": {"install", "get"},
    "gem": {"install", "i", "update", "fetch", "push", "yank", "exec"},
    "bundle": {"install", "add", "update"}, "bundler": {"install", "add", "update"},
    "composer": {"install", "require", "update", "upgrade", "create-project", "global", "self-update"},
    "poetry": {"install", "add", "update", "sync", "lock", "self", "publish"},
    "pdm": {"install", "add", "update", "sync", "lock", "publish"},
    "pipenv": {"install", "update", "sync", "lock", "upgrade"},
    "deno": {"install", "add", "upgrade", "publish"},
    "conda": {"install", "create", "update", "upgrade", "env"}, "mamba": {"install", "create", "update", "env"},
    "micromamba": {"install", "create", "update", "env"},
    "playwright": {"install", "install-deps"},
    "nvm": {"install"}, "fnm": {"install"}, "volta": {"install"}, "rustup": {"install", "update", "add", "toolchain",
                                                                              "component", "target", "self"},
    "pyenv": {"install"}, "rbenv": {"install"}, "asdf": {"install", "plugin"}, "mise": {"install", "use", "up",
                                                                                          "upgrade", "exec", "x"},
}
_ALWAYS_FETCH = {"uvx", "pipx", "corepack", "sdk", "easy_install"}


def _local_bin(name, project):
    return bool(name) and "/" not in name and "@" not in name and os.path.exists(
        os.path.join(project, "node_modules", ".bin", name))


def _downloads(cmd, rest, project):
    """True when a command may install packages or download code and run it."""
    words = rest[:rest.index("--")] if "--" in rest else rest
    plain = [a for a in words if not a.startswith("-")]
    if cmd in _ALWAYS_FETCH:
        return True
    if cmd in ("npx", "pnpx", "bunx"):
        return any(a in ("-y", "--yes", "-p", "--package") or a.startswith("--package=") for a in words) \
            or not _local_bin(plain[0] if plain else None, project)
    if re.fullmatch(r"pip[0-9.]*", cmd):
        return any(a in ("install", "download", "wheel") for a in plain[:3])
    if re.fullmatch(r"python[0-9.]*", cmd):
        if "-mpip" in words:
            return _downloads("pip", words[words.index("-mpip") + 1:], project)
        if "-m" in words and words[words.index("-m") + 1:][:1] in (["pip"], ["ensurepip"], ["playwright"]):
            return words[words.index("-m") + 1] == "ensurepip" or _downloads(
                "pip" if words[words.index("-m") + 1] == "pip" else "playwright", words[words.index("-m") + 2:], project)
        return False
    if cmd == "uv":
        if any(a in ("add", "sync", "lock", "build", "publish", "tool", "python", "venv", "self", "remove")
               for a in plain[:1]):
            return True
        if plain[:1] == ["pip"]:
            return any(a in ("install", "sync", "compile") for a in plain[1:3])
        if plain[:1] == ["run"]:
            return any(a == "--with" or a.startswith("--with") for a in words) \
                or not any(a in ("--no-sync", "--offline", "--frozen") for a in words)
        return False
    if cmd == "brew":
        return not (plain[:1] and plain[0] in ("list", "ls", "info", "config", "leaves", "deps", "uses", "outdated",
                                               "search", "doctor")) and bool(plain)
    if cmd == "go" and plain[:1] == ["run"] and any("@" in a for a in plain[1:]):
        return True
    if cmd == "go" and plain[:2] == ["mod", "download"]:
        return True
    if cmd == "deno" and any(re.match(r"(https?|npm|jsr):", a) for a in plain):
        return True
    if cmd in ("yarn", "pnpm", "bun") and not plain and not any(a in ("-v", "--version", "-h", "--help") for a in words):
        return True                                             # a bare "yarn" installs
    if cmd in ("npm", "pnpm", "yarn") and plain[:1] and plain[0] in ("init", "create") and len(plain) > 1:
        return True                                             # "npm create x" downloads create-x and runs it
    if cmd == "yarn" and plain[:1] == ["create"]:
        return True
    if cmd in ("pnpm", "bun", "npm") and plain[:1] and plain[0] in ("exec", "x"):
        return not _local_bin(plain[1] if len(plain) > 1 else None, project)
    if cmd == "bundle" and not plain:
        return True
    verbs = _FETCH_VERBS.get(cmd)
    return bool(verbs) and any(a in verbs for a in plain[:1 if cmd in ("go", "bun", "cargo") else 3])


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
# auto:   also commands that stay inside the project, reads inside it and web searches; opening a page asks
#         once per site if allowed for the session, and reading a secret file (.env, keys) asks.
#         Installs, pushes, sudo, system tools, anything that deletes or discards work, and anything
#         outside the project still ask. A command line runs only when every command in it passes and
#         nothing in it is beyond code_shell's small reader (grouping, substitution, keywords ... ask).
#         Commands naming a guarded folder or file (.git, .claude, .mcp.json ...) ask too, unless
#         they are plain reads (cat, ls, grep ...) with no redirect; so do wrappers that run another
#         command (env, xargs, time), find -exec/-delete, awk, curl/wget and git -c/--git-dir.
# full:   everything in the work scope goes ahead: every command, install, plugin tool and
#         edit inside the project. Files outside it, and the file editor on guarded folders, ask.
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
               "watch", "chroot", "awk", "gawk", "mawk", "nawk", "curl", "wget",
               # more wrappers and shell features that run or redefine commands
               "parallel", "flock", "script", "expect", "tmux", "screen", "unbuffer", "trap", "alias", "unalias",
               "autoload", "zmodload", "emulate", "setopt", "unsetopt", "fc", "enable", "disable", "hash", "pushd",
               "popd", "vim", "vi", "nvim", "emacs", "ed", "ex",
               # network lookups and mail can carry data out
               "ping", "ping6", "dig", "nslookup", "host", "whois", "traceroute", "mail", "sendmail",
               # system packages, disks and containers
               "apt", "apt-get", "dnf", "yum", "pacman", "zypper", "apk", "snap", "flatpak", "softwareupdate",
               "installer", "hdiutil", "mount", "umount", "docker", "podman", "kubectl", "chflags",
               # these destroy files, and Rewind doesn't see shell commands
               "rm", "unlink", "shred", "srm", "truncate"}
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
# git subcommands auto mode runs; any other one (and any alias) asks
_GIT_SUBS = {"status", "diff", "log", "show", "blame", "rev-parse", "ls-files", "add", "commit", "branch", "checkout",
             "switch", "restore", "stash", "tag", "merge", "rebase", "cherry-pick", "revert", "reset", "rm", "mv",
             "init", "grep", "describe", "shortlog", "rev-list", "merge-base", "cat-file", "ls-tree", "show-ref",
             "for-each-ref", "name-rev", "reflog", "worktree", "apply", "am", "format-patch", "fetch", "pull",
             "clone", "ls-remote", "version", "help", "count-objects", "check-ignore", "check-attr", "range-diff",
             "whatchanged", "clean", "bisect", "notes", "archive"}
# environment variables a command may be given: ones that can't change which program runs or where it connects
_SAFE_ENV = {"CI", "NODE_ENV", "RAILS_ENV", "RACK_ENV", "FLASK_ENV", "DEBUG", "FORCE_COLOR", "NO_COLOR", "CLICOLOR",
             "CLICOLOR_FORCE", "TERM", "COLUMNS", "LINES", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_COLLATE",
             "LC_MESSAGES", "TZ", "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTHONHASHSEED",
             "RUST_BACKTRACE", "RUST_LOG", "CGO_ENABLED", "GOOS", "GOARCH", "PORT", "LOG_LEVEL", "VERBOSE", "SEED"}
# python -m modules that only work on the project (a module that is a file of the project is fine too)
_SAFE_MODULES = {"pytest", "unittest", "venv", "compileall", "py_compile", "json.tool", "black", "ruff", "mypy",
                 "flake8", "pylint", "isort", "coverage"}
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


def _flag(args, *longs, short=""):
    """True when args hold one of the long options (git also takes any unambiguous start of one) or one of the
    short letters, alone or bundled (-fd)."""
    for a in args:
        if a == "--":
            break
        if a.startswith("--"):
            name = a.split("=")[0]
            if len(name) > 3 and any(x.startswith(name) for x in longs):
                return True
        elif a.startswith("-") and any(c in a[1:] for c in short):
            return True
    return False


def _git_blocked(rest, base):
    """True for a git command that pushes, changes config, runs configured code, points elsewhere, deletes or
    discards work, or that this list doesn't know."""
    sub, args = None, []
    for i, a in enumerate(rest):
        if a.startswith("-"):
            if any(a == b or a.startswith(b + "=") or (len(b) == 2 and a.startswith(b)) for b in _GIT_GLOBAL_BAD):
                return True
            continue
        sub, args = a, rest[i + 1:]
        break
    if sub is None:
        return False                                            # "git", "git --version"
    if sub not in _GIT_SUBS:
        return True
    if any(a in ("--exec", "-x") or a.startswith("--exec=") or a.startswith("--upload-pack")
           or a.startswith("--receive-pack") for a in args):
        return True
    if sub in ("fetch", "pull", "clone", "ls-remote", "archive"):   # an address could carry data out
        if sub == "clone" and _flag(args, "--config", "--upload-pack", short="cu"):
            return True
        return any("://" in a or re.match(r"[^/-][^/]*:", a) or a.startswith(("--remote", "ext::")) for a in args)
    plain = [a for a in args if not a.startswith("-")]
    if sub == "rebase":
        return _flag(args, "--exec", short="x")
    if sub == "reset":
        return _flag(args, "--hard", "--merge", "--keep")
    if sub == "clean":
        return not _flag(args, "--dry-run", short="n")
    if sub == "checkout":
        if _flag(args, "--force", "--patch", "--ours", "--theirs", "--pathspec-from-file", short="fpB"):
            return True
        if "--" in args and args.index("--") < len(args) - 1:
            return True
        if _flag(args, "--orphan", short="b"):
            return False
        return len(plain) > 1 or any(a == "." or _GLOB_CHARS.search(a) or os.path.lexists(os.path.join(base, a))
                                     for a in plain)
    if sub == "switch":
        return _flag(args, "--force", "--discard-changes", "--force-create", short="fC")
    if sub == "restore":
        return not _flag(args, "--staged", short="S") or _flag(args, "--worktree", short="W")
    if sub == "stash":
        return plain[:1] in (["drop"], ["clear"])
    if sub == "branch":
        return _flag(args, "--force", short="DMCf")
    if sub == "tag":
        return _flag(args, "--delete", "--force", short="df")
    if sub == "rm":
        return not _flag(args, "--cached", "--dry-run", short="n")
    if sub == "mv":
        return _flag(args, "--force", short="f")
    if sub == "worktree":
        return _flag(args, "--force", short="fB")
    if sub == "reflog":
        return plain[:1] in (["expire"], ["delete"])
    if sub == "bisect":
        return plain[:1] == ["run"]
    if sub == "grep":
        return _flag(args, "--open-files-in-pager", short="O")
    if sub == "notes":
        return plain[:1] in (["remove"], ["prune"])
    return False


def _word_inside(word, project):
    """False if a command word names a place outside the project."""
    if "$(" in word or "`" in word or "$HOME" in word or "${HOME" in word or word.startswith("~"):
        return False
    # a variable is never expanded here, and a quoted word can hold ~ or $VAR anywhere
    if re.search(r"\$\{?[A-Za-z_]", word) or re.search(r"(^|[\s=:])~", word):
        return False
    for part in re.split(r"[<>=&]+", word):   # a>/x, --prefix=/x, 2>&1
        attached = re.match(r"-[A-Za-z](/.*)", part)            # -o/x, -C/x
        if attached:
            part = attached.group(1)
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


_INTERPRETERS = r"(python[0-9.]*|node|deno|bun|perl|ruby|php|osascript|swift|Rscript|lua)$"
_CODE_FLAGS = ("-c", "-e", "-p", "--eval", "--print", "-E", "-r")


def _inline_code(cmd, rest):
    """True when an interpreter is handed its program on the command line."""
    if not re.match(_INTERPRETERS, cmd, re.IGNORECASE):
        return False
    if any(a in _CODE_FLAGS or re.fullmatch(r"-[A-Za-z]*[ce]", a) for a in rest):
        return True
    for a in rest:                  # attached forms (-cprint(1), --eval=x), only among the interpreter's own flags
        if not a.startswith("-") or a == "-m":
            return False
        if cmd.startswith("python"):
            if re.match(r"-[bBdEhiIOPqRsSuvx]*c", a):
                return True
        elif a.startswith(("-e", "-p", "-E", "-r", "--eval=", "--print=", "--require", "--import", "--loader",
                           "--experimental-loader")):
            return True
    return False


def _unseen_code(cmd, rest, base):
    """True when an interpreter would run code that isn't a file of the project: standard input, or a module."""
    if not re.match(_INTERPRETERS, cmd, re.IGNORECASE):
        return False
    if any(a in ("--version", "-V", "--help", "-h", "--test", "-v") for a in rest[:1]):
        return False
    if cmd.startswith("python"):
        for i, a in enumerate(rest):
            if a == "-m" or (a.startswith("-m") and len(a) > 2):
                mod = a[2:] or "".join(rest[i + 1:i + 2])
                top = mod.split(".")[0]
                if mod in _SAFE_MODULES or mod == "pip":
                    return False
                return not (top.isidentifier() and (os.path.isfile(os.path.join(base, top + ".py"))
                                                    or os.path.isdir(os.path.join(base, top))))
            if a == "-" or not a.startswith("-"):
                return a == "-"
        return True
    return "-" in rest or all(a.startswith("-") for a in rest)


def _runs_other(cmd, rest):
    """True for an option that makes an ordinary tool run another program."""
    if cmd == "find":
        return any(a in _FIND_ACTIONS for a in rest)
    if cmd in ("make", "gmake"):          # a makefile from standard input or the command line
        return any(a in ("-", "-f-", "--file=-", "--makefile=-") or a.startswith(("--eval", "SHELL=", ".SHELLFLAGS="))
                   for a in rest)
    if cmd in ("fd", "fdfind"):
        return any(a in ("-x", "-X") or a.startswith("--exec") for a in rest)
    if cmd == "rg":
        return any(a.startswith(("--pre=", "--hostname-bin")) or a == "--pre" for a in rest)
    if cmd in ("tar", "gtar", "bsdtar"):
        return any(a.startswith(("--checkpoint-action", "--to-command", "--use-compress-program", "-I", "--rmt-command",
                                 "--rsh-command", "--info-script", "--new-volume-script")) for a in rest)
    if cmd == "sort":
        return any(a.startswith("--compress-program") for a in rest)
    if cmd == "zip":
        return any(a.startswith(("-TT", "--unzip-command", "-T")) for a in rest)
    if cmd in ("sed", "gsed"):      # GNU sed's "e" command and "s///e" flag run a shell
        return any(re.search(r"(^|[;{}0-9$/]\s*)e(\s+[^/]*)?($|[;}])|s(.).*?\4.*?\4[0-9gpiImM]*e", a)
                   for a in rest if not a.startswith("-"))
    return False


def _reads_secrets(cmd, words, redirects, base):
    """True when a command names a secret file, or searches a whole tree that holds one."""
    named = list(redirects)
    if cmd not in ("ls", "test", "[", "stat", "echo", "printf", "mkdir", "touch"):
        named += words[1:]
    for word in named:
        for piece in re.split(r"[<>=&:\s,@]+", word):
            for part in [x for x in piece.split("/") if x not in ("", ".", "..")]:
                if part.casefold() in _SECRET_DIRS or secret_name(part):
                    return True
                if _GLOB_CHARS.search(part) and part.startswith(".") \
                        and any(fnmatch.fnmatchcase(s, part.casefold()) for s in _SECRET_SAMPLES):
                    return True
            if piece and not piece.startswith(("-", "/")) and os.path.islink(os.path.join(base, piece)) \
                    and secret_path(os.path.join(base, piece)):
                return True
    rest = words[1:]
    grep = cmd in ("grep", "egrep", "fgrep") and _flag(rest, "--recursive", "--dereference-recursive", short="rR")
    hidden = cmd in ("rg", "ag") and _flag(rest, "--hidden", "--unrestricted", "--no-ignore", short="u.")
    if grep or hidden:
        plain = [a for a in rest if not a.startswith("-")]
        tops = [os.path.join(base, a) for a in plain[1:]] or [base]
        return any(_holds_secret(t) for t in tops)
    return False


def _holds_secret(top, limit=4000):
    """Whether a folder holds a secret file (bounded walk; too big to tell counts as yes)."""
    seen = 0
    for _, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "target", "venv", ".venv", "__pycache__")]
        seen += len(files) + len(dirs)
        if any(secret_name(f) for f in files) or seen > limit:
            return True
    return False


def _links_out(word, base, project):
    """True when a relative word is, or passes through, a symlink that leads out of the project."""
    if not word or word.startswith(("-", "/", "~")) or "\0" in word or len(word) > 1000:
        return False
    full = os.path.join(base, word)
    if not os.path.lexists(full):
        return False
    real, root = os.path.realpath(full), os.path.realpath(project)
    return real != root and not inside_roots(real, [root]) and not _safe_abs(real, project)


def _safe_simple(simple, project, base):
    """True when auto mode may run one simple command."""
    words = []
    for w in simple.words:                              # braces make several words: judge each
        if w.brace and w.value != "{}" and "{" in w.value[:-1]:
            variants = _brace_variants(w.value)
            if variants is None:
                return False
            words += [(v, w.glob) for v in variants]
        else:
            words.append((w.value, w.glob))
    values = [v for v, _ in words]
    while values and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\+?=.*", values[0]):    # FOO=bar cmd
        name = values[0].split("=")[0]
        if name not in _SAFE_ENV or not _word_inside(values[0], project):
            return False
        values, words = values[1:], words[1:]
    targets = [t.value for _, t in simple.redirects]
    for op, t in simple.redirects:
        if op in (">&", "<&") and re.fullmatch(r"[0-9]+|-", t.value):
            continue
        if not _word_inside(t.value, project) or _links_out(t.value, base, project):
            return False
        if ">" in op and _names_guarded(t.value, project):
            return False
    if not values:
        return False                                    # assignments or a redirect alone
    first, first_glob = words[0]
    if first in code_shell.KEYWORDS or ("$" in first) or (first_glob and first != "["):
        return False
    cmd = os.path.basename(first).casefold()            # macOS runs SUDO as sudo
    rest = values[1:]
    if cmd in _RISKY_CMDS:
        return False
    if cmd in _SHELLS and (not rest or "-c" in rest or all(a.startswith("-") for a in rest)
                           or any(a.startswith("-") and not a.startswith("--") and ("c" in a or "s" in a)
                                  for a in rest[:next((i for i, a in enumerate(rest) if not a.startswith("-")), 0)])):
        return False
    if cmd == "export" and any(a.split("=")[0] not in _SAFE_ENV for a in rest):
        return False
    if cmd == "printf" and "-v" in rest:
        return False
    if cmd == "git" and _git_blocked(rest, base):
        return False
    if cmd in ("npm", "pnpm", "yarn", "bun", "cargo", "twine", "gem") and "publish" in rest[:2]:
        return False
    if cmd == "gh" and not any(a in ("view", "list", "status", "diff", "checks") for a in rest[:3]):
        return False
    if cmd == "cd" and (len(rest) != 1 or rest[0].startswith("-")
                        or (os.path.isabs(rest[0]) and not inside_roots(os.path.realpath(rest[0]), [os.path.realpath(project)]))):
        return False                        # relative words after it are judged from the project
    if _downloads(cmd, rest, project) or _runs_other(cmd, rest):
        return False
    # inline code can do anything; a script file in the project is the user's own code
    if _inline_code(cmd, rest) or _unseen_code(cmd, rest, base):
        return False
    if not all(_word_inside(w, project) for w in values):
        return False
    if any(_links_out(w, base, project) for w in rest):
        return False
    if _reads_secrets(cmd, values, targets, base):
        return False
    # relative paths get the guarded-folder rule too (git hooks, agent settings, MCP files): only
    # a plain read command may name them (where output goes was checked above)
    if cmd not in _READ_CMDS and any(_names_guarded(w, project) for w in values):
        return False
    return True


def safe_command(command, project):
    """True when auto mode may run a shell command without asking: every simple command in it passes, and
    nothing in the line is beyond what code_shell reads. Windows runs PowerShell or cmd, whose rules that reader
    doesn't know, so there every command asks."""
    if hostos.IS_WINDOWS or install_target(command):
        return False
    parsed = code_shell.parse(command)
    if not parsed:
        return False
    base = project
    for simple in parsed:
        if not _safe_simple(simple, project, base):
            return False
        words = [w.value for w in simple.words]
        if words[:1] == ["cd"] and len(words) == 2:
            base = os.path.join(base, words[1])
    return True


def command_block_reason(command, project):
    """Why safe_command says no, for a message to the agent: None when it is safe, "lines" for a
    multi-line command or heredoc, "inline_code" for -c / -e style code, else "other"."""
    if safe_command(command, project):
        return None
    if not isinstance(command, str) or not command.strip():
        return "other"
    if "\n" in command.strip() or "<<" in command:
        return "lines"
    for words in _segments(command):
        if words and _inline_code(os.path.basename(words[0]), words[1:]):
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
        if mode == "auto" and any(isinstance(p, str) and secret_path(os.path.join(project, p)) for p in intent.paths or []):
            return False
        return all(_search_in_scope(p, project) for p in intent.paths or [])
    if kind in FILE_KINDS:
        paths = _file_paths(intent)
        if not paths:
            return False
        if mode == "full":
            # changing git hooks or an agent's settings asks in every mode: they run outside the sandbox
            return all(_in_scope(p, project) for p in paths) and not guarded_write(intent, project)
        if kind == "edit":
            return auto_allow(intent, project)
        return kind == "read" and all(_in_scope(p, project) and not secret_path(p) for p in paths)
    if kind == "execute":
        return mode == "full" or safe_command(intent.command, project)
    if kind == "fetch" and mode == "auto" and (intent.url or "search" not in str(intent.tool or "").casefold()):
        # opening a page can carry data out in its address: each new site asks ("allow for this session" remembers
        # the site, see session_pattern). A web search stays automatic.
        return False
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


def fetch_host(url):
    """"host" or "host:port" of a plain http(s) address, lower case, or None (no user names, no odd characters)."""
    if not isinstance(url, str) or len(url) > 4000 or not re.fullmatch(r"(?i)https?://[^\s\\]+", url):
        return None
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return None
    host = (u.hostname or "").rstrip(".")
    if "@" in u.netloc or not re.fullmatch(r"[\w.-]{1,253}|[0-9a-f:.]{2,45}", host):
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def session_pattern(intent, project):
    """The pattern that "allow for this session" would remember for a request (an Intent), or None when it
    is never allowed that way (installs, trust prompts, questions, plans, subagents, anything guarded,
    chained or unusual commands). A pattern is a (kind, value) tuple:
      ("cmd", "pytest" | "git status" | "python -m pytest" ...)   a shell command
      ("read_dir", "/real/dir")                                    reads of files directly in one folder
      ("edit", "/real/file")                                       one file, by exact path
      ("tool", "name")                                             a named tool (an MCP tool), exact name
      ("fetch", "host[:port]")                                    pages on one site"""
    if not isinstance(intent, Intent) or intent.questions or intent.ask or intent.install or intent.trust \
            or intent.subagent or intent.guarded:
        return None
    kind = intent.kind
    if kind == "execute":
        return _session_command(intent.command, project)
    if kind in ("read", "edit"):
        paths = _file_paths(intent)
        if not paths or len(paths) != 1 or not _session_path_ok(paths[0]) or secret_path(paths[0]):
            return None
        real = _resolve(paths[0])
        return ("read_dir", os.path.dirname(real)) if kind == "read" else ("edit", real)
    if kind == "fetch":
        host = fetch_host(intent.url)
        return ("fetch", host) if host else None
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
    return f"Allow fetching pages from {value} for this session"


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
