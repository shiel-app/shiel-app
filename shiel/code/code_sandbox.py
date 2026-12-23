"""Process sandbox for Code mode agents: enforcement under the policy.

code_policy decides what an agent may do (the intent gate). This module makes the operating system
hold the agent to the outline of that decision, so a policy bug, a misnormalized tool call or an
agent that acts without asking becomes a denial instead of a change on the computer. It wraps the
whole agent process (code_acp.AcpAdapter._launch): its shell, MCP servers and hooks run inside.

Backends (detected once, at first use)
  macOS   /usr/bin/sandbox-exec with a Seatbelt profile generated per launch. Paths never go into
          the profile text: each is a -D parameter, so a path with quotes, spaces or parentheses
          can't change the profile.
  Linux   bwrap (bubblewrap) when installed: a fresh mount, PID, IPC and UTS namespace with the home
          folder hidden, and its own network namespace unless the network tier is "all"; "model"
          reaches Shiel's model proxy through a relay (a unix socket bound into the sandbox). The
          in-sandbox end runs with every capability dropped, so it can't listen below port 1024: a
          model on a low port (http://127.0.0.1/v1, https on 443) is reached at sandbox_port() inside
          and the agent is given that URL (Box.model_url_inside). Nothing gains a capability.
  other   none: agents run unprotected, said so to admins and on the session, unless the admin
          requires a sandbox (then they don't start).

What the sandbox allows (Plan)
  write   the session's project, a per-session temp folder, the account's Shiel-owned agent folder
          (its config and the agent's HOME), extra writable paths from the admin
  read    everything outside the home folder except the shared temp folders and the user's own
          var/folders; inside it only the project, the agent folder, toolchains the agent needs
          (TOOLCHAINS, and the folders of the agent's own executable and PATH), extra read paths
  never   SENSITIVE folders (keys, cloud credentials, browser profiles, keychains, other agents'
          configs, Shiel's config), Shiel's data/ folder, every other Code project, other
          accounts' agent folders - even when an extra path or the project would include them
  network "model" (default): only the loopback port(s) of Shiel's model proxy; "all": anything;
          "off": nothing, not even the model (only for agents that don't need it)

What the agent is told (note) and how its temp files are steered (temp_env, install_shims)
  note(tmp, network) is a short plain-text description of this session's actual limits (network tier, hidden
  folders, the temp folder). Every adapter gives it to its agent through that agent's own mechanism
  (Claude Code: --append-system-prompt; ACP agents: the definition's "instructions_arg", else the
  first prompt of each launch); this module knows no agent. Sessions without a sandbox get none.
  temp_env(tmp) is the environment that keeps scratch files in the session's temp folder: TMPDIR for
  most tools, TMPPREFIX for zsh here-documents (default /tmp/zsh, which the sandbox refuses). macOS's
  /usr/bin/mktemp ignores TMPDIR (it asks for the account's own /var/folders temp folder, which the
  sandbox hides), so install_shims() writes a small mktemp in front of it on PATH that adds
  "-p $TMPDIR" when no template is given.

Admin settings (webui.json, see the Linux guide at docs.shiel.app and this docstring):
  "code_sandbox": {"mode": "on",            off | on (sandbox when this computer can) | required
                   "network": "model",      off | model | all, or {"tier": ..., "domains": [...],
                                            "proxy": "http://127.0.0.1:PORT"} (domains and proxy are
                                            reserved for an egress proxy that isn't built yet)
                   "read": [paths],         extra read-only paths
                   "write": [paths],        extra writable paths
                   "allow_user_disable": false,  true lets accounts that aren't admins turn the sandbox
                                            off for their own sessions (admins always may, unless
                                            mode is "required")
                   "daemon": false}         deploy/shiel-code.sh: run the shared qwen serve in a
                                            Seatbelt profile too (macOS, off by default)
"""
import dataclasses
import functools
import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unicodedata
import urllib.parse

MODES = ("off", "on", "required")
NETWORK = ("off", "model", "all")
DEFAULTS = {"mode": "on", "network": "model", "read": [], "write": [], "daemon": False,
            "allow_user_disable": False}
SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Never readable or writable inside the sandbox, relative to the home folder.
SENSITIVE = (".ssh", ".gnupg", ".aws", ".azure", ".config/gcloud", ".kube", ".docker", ".netrc",
             ".git-credentials", ".npmrc", ".pypirc", ".config/gh", ".config/hub", ".config/git/credentials",
             ".config/shiel", ".config/qwen4", ".config/qwen-code", ".qwen", ".claude", ".claude.json", ".codex", ".gemini",
             ".config/opencode", ".local/share/opencode",
             ".cargo/credentials", ".cargo/credentials.toml", ".bun/install/cache/.npmrc", ".deno/auth.json",
             ".config/composer/auth.json", ".gem/credentials", ".password-store", ".1password",
             "Library/Keychains", "Library/Cookies", "Library/Safari", "Library/Mail", "Library/Messages",
             "Library/Application Support/Google/Chrome", "Library/Application Support/Firefox",
             "Library/Application Support/BraveSoftware", "Library/Application Support/Microsoft Edge",
             "Library/Application Support/Arc", "Library/Application Support/com.apple.TCC",
             ".mozilla", ".config/google-chrome", ".config/chromium", ".config/BraveSoftware",
             ".local/share/keyrings")
SENSITIVE_ABS = ("/Library/Keychains", "/private/var/db/sudo", "/etc/sudoers.d")
# Toolchains under the home folder agents commonly run from (read-only, when present).
TOOLCHAINS = (".nvm", ".local/share/qwen-code", ".cargo", ".rustup", ".pyenv", ".rbenv", ".volta", ".bun",
              ".deno", ".local/share/mise", ".asdf", ".sdkman", ".local/share/pnpm", "Library/pnpm", "go/pkg/mod",
              ".local/share/uv", ".local/share/fnm")


def settings(cfg):
    """webui.json's code_sandbox, checked, with DEFAULTS for what's missing or wrong."""
    raw = (cfg or {}).get("code_sandbox")
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    if raw.get("mode") in MODES:
        out["mode"] = raw["mode"]
    net = raw.get("network")
    if isinstance(net, dict):
        out["domains"] = [d for d in net.get("domains") or [] if isinstance(d, str)]
        out["proxy"] = net.get("proxy") if isinstance(net.get("proxy"), str) else None
        net = net.get("tier")
    if net in NETWORK:
        out["network"] = net
    for k in ("read", "write"):
        v = raw.get(k)
        out[k] = [p for p in v if isinstance(p, str) and p.strip()] if isinstance(v, list) else []
    out["daemon"] = raw.get("daemon") is True
    out["allow_user_disable"] = raw.get("allow_user_disable") is True
    return out


# ---------------------------------------------------------------- backends
def _works(argv):
    try:
        return subprocess.run(argv, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


_BACKEND = None


def backend():
    """"seatbelt", "bwrap" or None: what this computer can sandbox agents with (checked by running it).
    A working backend is cached; None is re-probed so installing bwrap or its AppArmor profile works live."""
    global _BACKEND
    if _BACKEND:
        return _BACKEND
    try:
        import hostos
        is_mac, is_linux = hostos.IS_MAC, hostos.IS_LINUX
    except ImportError:
        is_mac, is_linux = sys.platform == "darwin", sys.platform.startswith("linux")
    if is_mac:
        if os.access(SANDBOX_EXEC, os.X_OK) and _works([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"]):
            _BACKEND = "seatbelt"
    elif is_linux:
        bw = shutil.which("bwrap")
        if bw and _works([bw, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-all",
                          "--die-with-parent", "true"]):
            _BACKEND = "bwrap"
    return _BACKEND


def describe(cfg_settings, have=False):
    """What admins and the session see: {"on", "backend", "mode", "network", "label", "detail"}
    (have: the backend, None for none; left out, detected)."""
    have = backend() if have is False else have
    s = cfg_settings
    on = s["mode"] != "off" and bool(have)
    if on:
        net = {"off": "It can't use the network.", "model": "It can reach only the model, not the internet.",
               "all": "It can use the internet."}[s["network"]]
        detail = f"The agent can only change files in this project and can't read your other files. {net}"
    elif s["mode"] == "off":
        detail = "An admin turned the sandbox off: the agent runs with this computer's full access, restricted only by approvals."
    elif s["mode"] == "required":
        detail = "An admin requires a sandbox and this computer has none, so this agent can't start."
    else:
        detail = ("This computer has no sandbox (macOS sandbox-exec, or bubblewrap on Linux), so the agent "
                  "runs with full access, restricted only by approvals.")
    return {"on": on, "backend": have, "mode": s["mode"], "network": s["network"],
            "label": "Protected: can only change files in this project" if on else "Not protected",
            "detail": detail}


class Refused(RuntimeError):
    """The admin requires a sandbox and there is none; the message is for the user."""


# ---------------------------------------------------------------- the plan
def _real(p):
    return os.path.realpath(os.path.expanduser(str(p)))


def _clean(paths):
    """Resolved absolute paths (symlinks, "..", "~"), no duplicates, none that can't be paths."""
    out = []
    for p in paths or ():
        if not isinstance(p, str) or not p.strip() or "\0" in p or "\n" in p:
            continue
        if not os.path.isabs(os.path.expanduser(p)):
            continue
        r = _real(p)
        if r != "/" and r not in out:
            out.append(r)
    return out


def _fold(p):
    """The spelling the file system compares by: case-folded (and NFC on macOS) on macOS and Windows,
    whose volumes are case-insensitive; unchanged on Linux and everywhere else."""
    if sys.platform == "darwin":
        return unicodedata.normalize("NFC", p).casefold()
    if os.name == "nt":
        return p.casefold()
    return p


def _inside(path, root):
    """Use where True ADDS protection (deny, flag, drop a write folder): folds case on macOS/Windows."""
    a, b = _fold(path), _fold(root)
    return a == b or a.startswith(b.rstrip("/") + "/")


def _inside_exact(path, root):
    """Use where True GRANTS access or REMOVES a protection (keep open, drop a deny): never folds."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def model_ports(url):
    """Loopback port of an http(s) URL on this computer, as a list ([] for other hosts)."""
    try:
        u = urllib.parse.urlsplit(str(url or ""))
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return []
    return [port] if (u.hostname or "") in ("127.0.0.1", "localhost", "::1") else []


UNPRIVILEGED_PORT = 1024           # a new network namespace's net.ipv4.ip_unprivileged_port_start
LOW_PORT_OFFSET = 10000            # where a low model port is moved to inside the sandbox (80 -> 10080)


def sandbox_port(port):
    """The port bwrap's in-sandbox model relay listens on for the model's port: the same one, or
    LOW_PORT_OFFSET + it below UNPRIVILEGED_PORT (the relay has no CAP_NET_BIND_SERVICE). The
    sandbox has its own empty network namespace, so the moved port is always free."""
    port = int(port)
    return port if port >= UNPRIVILEGED_PORT else LOW_PORT_OFFSET + port


def _with_port(url, port):
    """url with its port set to port (scheme, credentials, host, path and query kept)."""
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    userinfo = u.netloc.rpartition("@")[0]
    netloc = (userinfo + "@" if "@" in u.netloc else "") + f"{host}:{int(port)}"
    return urllib.parse.urlunsplit(u._replace(netloc=netloc))


def user_temp_root():
    """macOS: the account's own /private/var/folders/xx/yyy (TMPDIR's parent), else None."""
    t = os.path.realpath(tempfile.gettempdir())
    m = re.match(r"^(/private/var/folders/[^/]+/[^/]+)/T$", t)
    return m.group(1) if m else None


@dataclasses.dataclass
class Plan:
    project: str
    tmp: str
    agent_dir: str                 # the account's Shiel-owned agent folder (config + HOME), writable
    home: str                      # the real home folder (hidden)
    write: list = dataclasses.field(default_factory=list)
    read: list = dataclasses.field(default_factory=list)
    deny: list = dataclasses.field(default_factory=list)
    network: str = "model"
    ports: list = dataclasses.field(default_factory=list)
    relay: str = None              # bwrap "model": the unix socket the in-sandbox relay talks to
    stat_all: bool = False         # file metadata readable everywhere (the daemon: its log files are inherited)


def plan(project, tmp, agent_dir, s, *, home=None, exe=None, path_dirs=(), protect=(), others=(), agents_root=None,
         ports=()):
    """The Plan for one launch. protect: Shiel's own folders (data/, config); others: every other
    Code project; agents_root: the agent's state folder (other accounts' folders are hidden)."""
    home = _real(home or os.path.expanduser("~"))
    project, tmp, agent_dir = _real(project), _real(tmp), _real(agent_dir)
    reads = [os.path.join(home, t) for t in TOOLCHAINS if os.path.exists(os.path.join(home, t))]
    if exe:
        r = _real(exe)
        reads.append(r.split("/node_modules/")[0] if "/node_modules/" in r else os.path.dirname(os.path.dirname(r)))
    for d in path_dirs or ():
        if d and _inside_exact(_real(d), home):
            r = _real(d)
            parent = os.path.dirname(r)
            if os.path.basename(r) == "bin" and parent not in (home, os.path.join(home, ".local")):
                reads.append(parent)
            else:
                reads.append(r)
    reads += [p for p in _clean(s.get("read")) if os.path.exists(p)]
    writes = [p for p in _clean(s.get("write")) if os.path.exists(p)]
    deny = [os.path.join(home, x) for x in SENSITIVE] + list(SENSITIVE_ABS) + _clean(protect)
    deny += [p for p in _clean(others) if p != project and not _inside_exact(project, p)]
    if agents_root:
        root = _real(agents_root)
        deny.append(root)          # agent_dir is opened again after the denials
    reads = [p for p in dict.fromkeys(_clean(reads)) if p != home]
    real_home = _real("~")
    writes = [p for p in dict.fromkeys(writes) if not _inside(home, p) and not _inside(real_home, p)]
    deny = list(dict.fromkeys(_clean(deny)))
    return Plan(project=project, tmp=tmp, agent_dir=agent_dir, home=home, write=writes, read=reads, deny=deny,
                network=s.get("network", "model"), ports=[int(p) for p in ports if 0 < int(p) < 65536])


# ---------------------------------------------------------------- macOS: Seatbelt
_BASE = """(version 1)
(deny default)
(import "system.sb")
(allow process-exec process-fork)
(allow signal (target same-sandbox))
(allow process-info* (target same-sandbox))
(allow sysctl-read)
(allow user-preference-read)
(allow ipc-posix-sem ipc-posix-shm)
(allow pseudo-tty)
(allow file-read* file-write* file-ioctl (literal "/dev/ptmx") (literal "/dev/tty") (regex #"^/dev/ttys[0-9]+$"))
(allow file-read* (literal "/dev/stdin") (literal "/dev/stdout") (literal "/dev/stderr"))
(allow file-write-data (literal "/dev/stdout") (literal "/dev/stderr"))
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo") (global-name "com.apple.sysmond")
                   (global-name "com.apple.PowerManagement.control"))
"""
_NET_ALL = """(allow network*)
(allow system-socket)
(allow mach-lookup (global-name "com.apple.dnssd.service") (global-name "com.apple.SystemConfiguration.configd")
                   (global-name "com.apple.SystemConfiguration.DNSConfiguration") (global-name "com.apple.networkd")
                   (global-name "com.apple.trustd") (global-name "com.apple.trustd.agent") (global-name "com.apple.ocspd")
                   (global-name "com.apple.SecurityServer") (global-name "com.apple.nsurlsessiond"))
"""


def _ancestors(paths):
    out = []
    for p in paths:
        d = os.path.dirname(p)
        while d and d != "/":
            if d not in out:
                out.append(d)
            d = os.path.dirname(d)
    return out


def seatbelt(p):
    """(profile text, {param: path}). Rule order matters: the last matching rule wins."""
    params, lines = {}, [_BASE]

    def ref(prefix, path):
        k = f"{prefix}{len([x for x in params if x.startswith(prefix)])}"
        params[k] = path
        return f'(param "{k}")'

    def rule(action, ops, prefix, paths, kind="subpath"):
        paths = list(paths)
        if paths:
            lines.append(f"({action} {ops} " + " ".join(f"({kind} {ref(prefix, x)})" for x in paths) + ")")

    hidden = [p.home, "/Users", "/Volumes", "/private/tmp", "/private/var/tmp"] + [x for x in [user_temp_root()] if x]
    mine = [p.project, p.tmp, p.agent_dir]
    lines.append("(allow file-read*)")
    rule("deny", "file-read*", "H", hidden)
    # /usr/bin/git, python3, make...: Apple's tool shims keep a lookup cache in the account's temp folder
    lines.append('(allow file-read* file-write* (regex #"^/private/var/folders/[^/]+/[^/]+/T/xcrun_db[^/]*$"))')
    lines.append('(allow file-read-metadata (regex #"^/private/var/folders/[^/]+/[^/]+(/T)?/?$"))')
    # path lookups walk through the hidden folders: their names, never their listings
    rule("allow", "file-read-metadata", "M", _ancestors(mine + p.read + p.write), kind="literal")
    if p.stat_all:
        lines.append("(allow file-read-metadata)")
    rule("allow", "file-read*", "R", p.read)
    rule("allow", "file-read* file-write*", "W", p.write + [p.project, p.tmp, p.agent_dir])
    rule("deny", "file-read* file-write*", "D", p.deny)
    rule("allow", "file-read* file-write*", "S", [p.tmp, p.agent_dir])
    if p.network == "all":
        lines.append(_NET_ALL)
    elif p.network == "model":
        for port in p.ports:
            lines.append(f'(allow network-outbound (remote tcp "localhost:{int(port)}"))')
    return "\n".join(lines) + "\n", params


# ---------------------------------------------------------------- Linux: bubblewrap
def bwrap_args(p, relay_script=None):
    """bwrap's arguments before the agent's argv (Linux; not verified on a Linux machine here)."""
    a = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
         "--unshare-cgroup-try", "--cap-drop", "ALL", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
         "--tmpfs", "/tmp", "--tmpfs", "/var/tmp", "--tmpfs", "/run", "--tmpfs", p.home]
    if os.path.isdir("/home") and not _inside(p.home, "/home"):
        a += ["--tmpfs", "/home"]
    if p.network != "all":
        a.append("--unshare-net")
    else:
        for d in ("/run/systemd/resolve", "/run/NetworkManager"):
            if os.path.isdir(d):
                a += ["--ro-bind", d, d]
    for d in p.read:
        a += ["--ro-bind-try", d, d]
    for d in p.write + [p.project, p.tmp, p.agent_dir]:
        a += ["--bind-try", d, d]
    for d in p.deny:
        if any(_inside(d, x) for x in p.read + p.write + [p.project]) and not any(
                _inside(x, d) for x in (p.tmp, p.agent_dir)):
            if not os.path.exists(d) and not any(_inside(d, x) for x in p.write + [p.project]):
                # nothing to hide, and the agent can't create it: its folder is read-only here. bwrap
                # would have to create the mount point there, fail, and not start at all.
                continue
            a += ["--tmpfs", d] if os.path.isdir(d) else ["--ro-bind-try", "/dev/null", d]
    if p.network == "model" and p.relay and relay_script:
        py = _relay_python(p.home)
        if _inside(py, p.home):
            # rare: no system python3 and the interpreter itself lives inside $HOME
            root = os.path.dirname(os.path.dirname(py))
            if root != p.home:
                a += ["--ro-bind-try", root, root]
        a += ["--ro-bind", relay_script, "/run/shiel/relay.py", "--bind", p.relay, "/run/shiel/model.sock"]
    a += ["--chdir", p.project]
    return a


def _relay_python(home):
    """A python executable visible inside bwrap (the relay runs -I, stdlib only).
    Shiel usually runs from a venv inside $HOME, which bwrap hides behind --tmpfs $HOME, so resolve
    the venv symlink to the real interpreter and fall back to a system python3 if that also lives
    under $HOME."""
    exe = os.path.realpath(sys.executable)
    if not _inside(exe, home):
        return exe
    for d in ("/usr/bin", "/usr/local/bin", "/bin"):
        cand = os.path.join(d, "python3")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return exe


def relay_prefix(p):
    """Inside bwrap ("model"): a relay from 127.0.0.1:<sandbox_port(model port)> to the bound unix
    socket, then the agent."""
    if p.network != "model" or not p.relay or not p.ports:
        return []
    return [_relay_python(p.home), "-I", "/run/shiel/relay.py", "relay", str(sandbox_port(p.ports[0])),
            "/run/shiel/model.sock", "--"]


class HostRelay:
    """Shiel's side of the bwrap "model" relay: a unix socket forwarded to the model's loopback port."""

    def __init__(self, path, port):
        self.path, self.port = path, port
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        os.chmod(path, 0o600)
        self.sock.listen(16)
        threading.Thread(target=self._accept, daemon=True, name="sandbox-relay").start()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            try:
                up = socket.create_connection(("127.0.0.1", self.port), timeout=10)
                up.settimeout(None)
            except OSError:
                c.close()
                continue
            _pipe(c, up)

    def close(self):
        try:
            self.sock.close()
            os.unlink(self.path)
        except OSError:
            pass


def _pipe(a, b):
    def one(x, y):
        try:
            while True:
                d = x.recv(65536)
                if not d:
                    break
                y.sendall(d)
        except OSError:
            pass
        for s in (x, y):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    threading.Thread(target=one, args=(a, b), daemon=True).start()
    threading.Thread(target=one, args=(b, a), daemon=True).start()


RELAY_FAILED = 75                  # the in-sandbox relay's exit code when it can't listen (the agent never ran)


def relay_failed_message(port, why):
    """One line (the agent's start error shows the last line of its stderr)."""
    return (f"The sandbox couldn't open its connection to the model (port {port} inside the sandbox: {why}), "
            "so the agent didn't start. Ask an admin to check the model address and the sandbox settings.")


def _relay_main(port, path, argv):
    """In the sandbox: listen on 127.0.0.1:port, forward each connection to the unix socket, run argv."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", int(port)))
        srv.listen(16)
    except (OSError, ValueError, OverflowError) as e:
        sys.stderr.write(relay_failed_message(port, getattr(e, "strerror", None) or e) + "\n")
        sys.stderr.flush()
        sys.exit(RELAY_FAILED)

    def serve():
        while True:
            c, _ = srv.accept()
            u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                u.connect(path)
            except OSError:
                c.close()
                continue
            _pipe(c, u)
    threading.Thread(target=serve, daemon=True).start()
    proc = subprocess.Popen(argv)
    sys.exit(proc.wait())


# ---------------------------------------------------------------- wrapping a launch
def wrap(argv, p, have=None, relay_script=None):
    """The argv that runs argv inside the plan's sandbox (unchanged when there is no backend)."""
    have = backend() if have is None else have
    if have == "seatbelt":
        prof, params = seatbelt(p)
        out = [SANDBOX_EXEC, "-p", prof]
        for k, v in params.items():
            out += ["-D", f"{k}={v}"]
        return out + list(argv)
    if have == "bwrap":
        return bwrap_args(p, relay_script) + ["--"] + relay_prefix(p) + list(argv)
    return list(argv)


class Box:
    """One adapter's sandbox: the admin settings plus what Shiel knows about the machine.

    protect: Shiel's own folders no agent may see (data/, config); others(project): every other
    Code project; model_url: Shiel's model proxy (its loopback port is what "model" allows);
    have: the backend (tests pass one; None = detect)."""

    def __init__(self, cfg_settings, protect=(), others=None, model_url=None, have=False):
        self.settings = cfg_settings
        self.protect = list(protect)
        self.others = others or (lambda project: [])
        self.ports = model_ports(model_url)
        self._have = have

    @property
    def have(self):
        return backend() if self._have is False else self._have

    @property
    def active(self):
        return self.settings["mode"] != "off" and bool(self.have)

    def describe(self):
        return describe(self.settings, self.have)

    def model_url_inside(self, url):
        """url as the agent must use it inside the sandbox: under bwrap with network "model", the
        model's URL on a port below 1024 moves to sandbox_port() (where the relay listens); any
        other URL, and everything on macOS, is unchanged."""
        url = str(url or "")
        if not (self.active and self.have == "bwrap" and self.settings["network"] == "model" and self.ports):
            return url
        ports = model_ports(url)
        if ports != self.ports[:1] or sandbox_port(ports[0]) == ports[0]:
            return url
        try:
            return _with_port(url, sandbox_port(ports[0]))
        except ValueError:
            return url

    def note(self, tmp):
        """The sandbox note for a session launched with temp folder tmp, or None when it runs unsandboxed."""
        return note(tmp, self.settings["network"]) if self.active else None

    def check(self):
        """Raises Refused when the admin requires a sandbox and this computer has none."""
        if self.settings["mode"] == "required" and not self.have:
            raise Refused("An admin requires coding agents to run in a sandbox, and this computer doesn't have one "
                          "(macOS sandbox-exec, or bubblewrap on Linux), so the agent didn't start.")

    def launch(self, argv, project, tmp, agent_dir, agents_root, exe=None, path_dirs=(), relay_dir=None):
        """(argv to run, Plan or None, HostRelay or None). Files the agent's own arguments name (a
        script it runs) are readable."""
        self.check()
        if not self.active:
            return list(argv), None, None
        s = dict(self.settings, read=list(self.settings["read"]) + [a for a in argv[1:] if isinstance(a, str)
                                                                     and os.path.isabs(a) and os.path.isfile(a)])
        p = plan(project, tmp, agent_dir, s, exe=exe, path_dirs=path_dirs, protect=self.protect,
                 others=self.others(project), agents_root=agents_root, ports=self.ports)
        relay = None
        if self.have == "bwrap" and p.network == "model" and p.ports and relay_dir:
            os.makedirs(relay_dir, mode=0o700, exist_ok=True)
            p.relay = os.path.join(relay_dir, hashlib.sha256(tmp.encode()).hexdigest()[:12] + ".sock")
            try:
                os.unlink(p.relay)
            except OSError:
                pass
            relay = HostRelay(p.relay, p.ports[0])
        return wrap(argv, p, self.have, relay_script=os.path.abspath(__file__)), p, relay


def push_access(owner, project):
    """Hook for a later scoped-token feature: what a session needs to `git push` from inside the
    sandbox - {"env": {...}, "hosts": [...]} (e.g. GIT_ASKPASS with a token limited to this repo, and
    github.com through the egress proxy). Today nothing: pushes need the network and credentials
    the default tier doesn't give, and fail with a plain reason (classify)."""
    return {"env": {}, "hosts": []}


# ---------------------------------------------------------------- reading failures
_FS = re.compile(r"operation not permitted|\bEPERM\b|read-only file system|\bEROFS\b|sandbox", re.I)
_FS_HIDDEN = re.compile(r"no such file or directory|\bENOENT\b|permission denied|\bEACCES\b", re.I)
_PATH_TOKEN = re.compile(r"(?:^|[\s:'\"(=])((?:/|~/)[^\s:'\",;)}\]]+)")
_NET = re.compile(r"could not resolve host|getaddrinfo|ENOTFOUND|EAI_AGAIN|name or service not known|"
                  r"nodename nor servname|temporary failure in name resolution|network is unreachable|"
                  r"connect EPERM|connection refused.*(?:443|80)\b|unable to access 'https?://", re.I)
_PUSH = re.compile(r"\bgit\b[^\n|;&]*\b(?:push|fetch|pull|clone|ls-remote)\b")


def _mentions_outside_plan(text, command, p):
    """True when text or command names a path that bwrap's tmpfs/denials hide from the session."""
    allowed = [p.project, p.tmp, p.agent_dir] + list(p.write) + list(p.read)
    for src in (text, command):
        for m in _PATH_TOKEN.finditer(str(src or "")):
            raw = m.group(1)
            cand = os.path.normpath(os.path.join(p.home, raw[2:])) if raw.startswith("~/") else os.path.normpath(raw)
            if any(_inside(cand, d) for d in p.deny):
                return True
            if _inside(cand, p.home) and not any(_inside_exact(cand, a) for a in allowed):
                return True
    return False


def classify(text, command=None, network="model", plan=None):
    """A plain reason when a tool's output looks like the sandbox stopped it, else None."""
    text = str(text or "")
    if network != "all" and (_NET.search(text) or (command and _PUSH.search(command) and _FS.search(text))):
        if command and _PUSH.search(str(command)):
            return ("Blocked: this session has no internet, so git can't reach the remote. "
                    "Commit here, then push from your own computer, or ask an admin about network access.")
        return "Blocked: this session can't reach the internet (only the model)."
    if _FS.search(text):
        return "Blocked: outside this project"
    if plan is not None and _FS_HIDDEN.search(text) and _mentions_outside_plan(text, command, plan):
        return "Blocked: outside this project"
    return None


def git_identity(owner):
    """A ~/.gitconfig for the agent's own HOME: commits made by the agent carry the account's email."""
    email = str(owner or "")
    if not re.fullmatch(r"[^@\s\"\\\[\]]+@[^@\s\"\\\[\]]+", email):
        email = "shiel@localhost"
    name = re.sub(r"[^\w .-]", "", email.split("@")[0]) or "Shiel"
    return f"[user]\n\tname = {name}\n\temail = {email}\n"


def temp_env(tmp):
    """Environment that sends scratch files to the session's temp folder (TMPPREFIX: zsh here-documents)."""
    return {"TMPDIR": tmp, "TMPPREFIX": os.path.join(tmp, "zsh")}


_MKTEMP_SHIM = """#!/bin/sh
# Shiel: macOS mktemp ignores TMPDIR and writes to the account's own temp folder, which the sandbox
# hides. When no template is given (mktemp, mktemp -d, mktemp -t name) it uses TMPDIR instead.
real=/usr/bin/mktemp
case "$TMPDIR" in /*) [ -d "$TMPDIR" ] || exec "$real" "$@" ;; *) exec "$real" "$@" ;; esac
tmpl=0 skip=0
for a in "$@"; do
  if [ "$skip" = 1 ]; then skip=0; continue; fi
  case "$a" in
    -p*|-[dqu]*p*) exec "$real" "$@" ;;
    -t|-[dqu]*t) skip=1 ;;
    -*) ;;
    *) tmpl=1 ;;
  esac
done
[ "$tmpl" = 1 ] && exec "$real" "$@"
exec "$real" -p "${TMPDIR%/}" "$@"
"""


def install_shims(folder):
    """macOS: writes the mktemp shim into folder and returns it (put it first on PATH); elsewhere
    (GNU mktemp honors TMPDIR) None."""
    if sys.platform != "darwin":
        return None
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, "mktemp")
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == _MKTEMP_SHIM:
                return folder
    except OSError:
        pass
    with open(path + ".new", "w", encoding="utf-8") as f:
        f.write(_MKTEMP_SHIM)
    os.chmod(path + ".new", 0o755)
    os.replace(path + ".new", path)
    return folder


def note(tmp, network="model"):
    """The sandbox note for an agent whose session runs sandboxed with temp folder tmp and network tier
    network (plain text, six short lines)."""
    net = {"off": "There is no network at all, not even the model's.",
           "model": "The only network allowed is the connection to the model. Opening a socket, binding a port, "
                    "starting a server or reaching any other host fails with \"Operation not permitted\".",
           "all": "The network is open."}.get(network, "")
    lines = [
        "You are running inside Shiel's sandbox, which the operating system enforces.",
        f"You can write to the project, your own home and your temp folder {tmp}. Shell commands that make "
        "scratch files use that folder (TMPDIR points to it); /tmp and the system temp folders are not "
        "writable. Editor tools ask the user before writing outside the project.",
        "The real home folder, other projects, and Shiel's own data and config folders are hidden: "
        "\"Operation not permitted\" there is the sandbox, not a fault to fix.",
        net,
        "Your own options to bypass a sandbox (such as a dangerouslyDisableSandbox setting or an unsandboxed "
        "retry) do not lift this one. Don't retry with them and don't look for ways around it.",
        "Tests and tools that need sockets or a server will fail here: skip them, and say in your answer "
        "that you did not run them.",
    ]
    return "\n".join(x for x in lines if x)


def tmp_dir(root, sid):
    """A per-session temp folder (made 0700)."""
    d = os.path.join(root, hashlib.sha256(str(sid).encode()).hexdigest()[:16])
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


# ---------------------------------------------------------------- the shared daemon (deploy/shiel-code.sh)
def _repo_root():
    """The checkout (shiel/code/code_sandbox.py is three levels down). This file also runs as a plain
    script (the daemon prefix, and the relay inside bubblewrap), so it imports nothing from shiel."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _data_dirs():
    """Shiel's data folders no agent may see: the checkout's data/ and the SHIEL_DATA_DIR override
    (Shiel Desktop gives each account's local Code service its own). Reads the environment directly:
    this file imports nothing from shiel."""
    dirs = [os.path.join(_repo_root(), "data")]
    extra = os.environ.get("SHIEL_DATA_DIR") or os.environ.get("QWEN4_DATA_DIR")
    if extra:
        dirs.append(os.path.abspath(os.path.expanduser(extra)))
    return dirs


def daemon_argv(projects, qwen_home, port, home=None):
    """Prefix for `qwen serve` when code_sandbox.daemon is on (macOS): writes only to the projects,
    QWEN_HOME and a temp folder; the home folder hidden except those, toolchains and SENSITIVE denied
    (Shiel's data/ and any SHIEL_DATA_DIR folder included).
    Network stays open (the daemon serves its port and its plugins may need the internet)."""
    if backend() != "seatbelt":
        return []
    tmp = os.path.join(_real(qwen_home), "tmp")
    os.makedirs(tmp, mode=0o700, exist_ok=True)
    s = dict(DEFAULTS, network="all")
    p = plan(projects[0], tmp, qwen_home, s, home=home, exe=None,
             path_dirs=[d for d in os.environ.get("PATH", "").split(":") if d],
             protect=_data_dirs())
    p.write = [x for x in _clean(projects) if x not in p.write]
    p.stat_all = True    # node stats its stdout/stderr at start: launchd's log files live in hidden folders
    p.deny = [d for d in p.deny if not any(_inside_exact(x, d) for x in [_real(qwen_home)] + p.write)]
    return wrap([], p)


def _main(args):
    if args[:1] == ["relay"] and "--" in args:
        i = args.index("--")
        _relay_main(args[1], args[2], args[i + 1:])
    elif args[:1] == ["daemon"]:
        # daemon <qwen_home> <port> <project>... : prints the prefix, NUL-separated
        for a in daemon_argv(args[3:], args[1], args[2]):
            sys.stdout.write(a + "\0")
    elif args[:1] == ["status"]:
        print(backend() or "none")
    else:
        sys.exit("usage: code_sandbox.py relay PORT SOCKET -- argv... | daemon QWEN_HOME PORT PROJECT... | status")


if __name__ == "__main__":
    _main(sys.argv[1:])
