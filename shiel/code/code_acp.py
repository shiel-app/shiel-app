"""ACP agents for Code mode: any coding agent that speaks the Agent Client Protocol
(https://agentclientprotocol.com, protocolVersion 1: JSON-RPC 2.0, one JSON message per line on
stdio), one agent process per session, behind the adapter interface in code_agents.py.

Agents are data, not code: code_agents.json (plus "code_agents": {"definitions": [...]} in
webui.json) says how to launch each one, the settings that make it ask before every tool, how to
point it at the local model through Shiel's API proxy with the session owner's own key, and how
to read its tool calls (load_definitions documents the fields).

Shiel's policy is the only gate
-------------------------------
- initialize declares no fs and no terminal capability, so the agent uses its own tools, and
  those ask through session/request_permission. It advertises elicitation.form so ACP apps can
  ask for structured user input; fs/* and terminal/* calls get an error.
- A definition's launch flags and settings put the agent in its ask-for-everything mode ("mode");
  when the agent reports another mode (session/new's modes, current_mode_update) Shiel sets it
  back, and ends the session if it can't.
- Every permission request becomes a permission frame with a code_policy.Intent (the definition's
  "normalize" spec; tool calls are merged with what the agent already said about them), and the
  Hub decides. Permission answers are a one-time allow or reject; a request that offers no one-time
  allow is turned down at once (reject_once, else "cancelled") with a notice. "Always" is never chosen.

Web search
----------
session/new and session/load give the agent Shiel's built-in MCP server `shiel` (code_web.py, served by the model proxy)
beside the Connectors' servers, as an http server with the owner's model key (credentials "web_origin" / "web_key",
addressed as the sandboxed agent sees the proxy). Agents that don't advertise mcpCapabilities.http don't get it. Its
tools are judged like WebFetch / WebSearch (code_agents.normalize_acp). It is left out
while the sandbox limits the network (tier "model" or "off"): the sandboxed commands could read its key and use it.

Lifecycle
---------
- A session's process starts with the session. Stopped (idle, or Shiel restarted), it starts again
  at the next prompt for agents that can pick a session up (session/resume, else session/load);
  for agents that can't, the session ends (session_end, resumable False) and its history stays.
- Idle processes (no prompt running, nothing waiting for an answer) stop after idle_minutes.
- Limits: per_user and total live processes; past either, starting one raises AgentBusy.
- A process that exits by itself: turn_end error if a prompt was running, then session_end with why.
- Each process gets its own process group; stop() closes stdin, then SIGTERM, then SIGKILL, and
  reaps it. shutdown() stops them all (Hub.close_all, and at interpreter exit).
- stdout lines over MAX_LINE end the process; stderr keeps only its last STDERR_KEEP bytes.

Journal
-------
Every frame yielded is kept per session in <state>/<agent>/journal/<sid>.jsonl (+ <sid>.json meta),
bounded at JOURNAL_FRAMES (text chunks merged, oldest dropped with a history_trimmed marker), so
reopening a session replays its history for any agent and list() needs no agent. Session ids are
Shiel's own; the agent's session id is in the meta.
"""
import atexit
import base64
import collections
import glob
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import weakref

from shiel.chat import compaction
from shiel.code import code_agents
from shiel.code import code_claude_ui
from shiel.code import code_policy
from shiel.code import code_sandbox
from shiel.code import code_web
import hostos
from shiel.code.code_agents import AgentDown

PROTOCOL_VERSION = 1
MAX_LINE = 8 * 1024 * 1024
STDERR_KEEP = 16 * 1024
JOURNAL_FRAMES = 4000
DEFAULT_LIMITS = {"per_user": 2, "total": 6, "idle_minutes": 15}
DEFS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "code_agents.json")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_SID = re.compile(r"[0-9a-f]{16,64}")
_PASS_ENV = ("USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "SHELL")   # HOME and TMPDIR are the agent's own
_LIVE = weakref.WeakSet()       # adapters, stopped at interpreter exit


class AgentBusy(RuntimeError):
    """Too many agent processes running (per user or overall); the message is for the user."""


# ---------------------------------------------------------------- definitions
def load_definitions(path=DEFS_PATH, extra=None):
    """{id: definition} from the shipped file, with webui.json's definitions on top (merged by id).

    A definition: id, label, description (one plain line for the picker), verified (bool: driven
    end to end on a real install), protocol "acp", command (a name on PATH) and find (paths tried
    first), args, path (extra PATH globs, e.g. for node), version_args, env {NAME: template},
    files {relative path: JSON object or text} written into the agent's Shiel-owned home before
    each launch, mode (the ask-for-everything session mode id Shiel holds it to), capabilities
    {"images", "resume"}, normalize (code_agents spec overrides), guarded (config folder or file
    names to guard in projects), tasks_method (optional extension method that lists the session's
    running background tasks, answering in Qwen Code's task-status shape), cancel_method (optional
    extension method that stops one such task: params {sessionId, taskId, taskKind}; with it the
    Stop on a subagent card works), subagents (true for Qwen Code: a session/update carrying
    _meta.parentToolCallId came from a subagent, so its words become {"type": "sub_chunk",
    "parent": <launch tool id>, "text"} frames kept with that subagent's card and its thoughts are
    dropped; and Shiel's subagent roles and parallel budget (code_subagents) are written into the
    agent's home at each launch, user-written agent files left alone; other agents are untouched),
    instructions_arg (the
    flag that appends text to the agent's system prompt, e.g. "--append-system-prompt"; Shiel passes
    the sandbox note (code_sandbox.note) there, and without it puts the note in front of the first
    prompt after each launch), notes. Templates: {home} the agent's home for the session's owner,
    {base_url} {api_key} {model} from Shiel's API proxy, {project} the session's folder.
    """
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        doc = {}
    out = {}
    for d in list(doc.get("agents") or []) + list(extra or []):
        if isinstance(d, dict) and isinstance(d.get("id"), str) and _ID.fullmatch(d["id"]) \
                and d.get("protocol", "acp") == "acp" and d["id"] != "qwen":
            out[d["id"]] = dict(out.get(d["id"], {}), **d)
    return out


def _fill(v, ctx):
    if isinstance(v, str):
        for k, x in ctx.items():
            v = v.replace("{" + k + "}", x)
        return v
    if isinstance(v, list):
        return [_fill(x, ctx) for x in v]
    if isinstance(v, dict):
        return {_fill(k, ctx): _fill(x, ctx) for k, x in v.items()}
    return v


def resolve_command(defn):
    """The agent's executable: the first of find that exists, else command on the tool PATH."""
    for p in defn.get("find") or []:
        p = os.path.expanduser(str(p))
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    name = defn.get("command")
    if not isinstance(name, str) or not name:
        return None
    if os.path.isabs(os.path.expanduser(name)):
        p = os.path.expanduser(name)
        return p if os.access(p, os.X_OK) else None
    return shutil.which(name, path=os.pathsep.join(dict.fromkeys(hostos.node_dirs() + hostos.tool_dirs()
                                                                 + [os.path.expanduser("~/.local/bin")])))


def _path_for(defn, cmd):
    dirs = [os.path.dirname(cmd)]
    for pat in defn.get("path") or []:
        dirs += sorted(glob.glob(os.path.expanduser(str(pat))), reverse=True)
    return os.pathsep.join(dict.fromkeys(dirs + hostos.node_dirs() + hostos.tool_path().split(os.pathsep)))


# ---------------------------------------------------------------- limits
class Pool:
    """Live agent processes of every ACP adapter: per-user and total caps, and the idle reaper."""

    def __init__(self, limits=None):
        self.limits = dict(DEFAULT_LIMITS, **{k: v for k, v in (limits or {}).items()
                                              if k in DEFAULT_LIMITS and isinstance(v, (int, float)) and v > 0})
        self.lock = threading.Lock()
        self.procs = {}            # (adapter, sid) -> owner
        self.adapters = weakref.WeakSet()
        self.reaper = None

    def reserve(self, key, owner):
        with self.lock:
            if key in self.procs:
                return
            mine = sum(1 for o in self.procs.values() if o == owner)
            if mine >= self.limits["per_user"]:
                raise AgentBusy(f"You already have {mine} coding sessions working. Stop one, or wait a few "
                                "minutes until one goes quiet, then try again.")
            if len(self.procs) >= self.limits["total"]:
                raise AgentBusy("Shiel is running as many coding sessions as it can right now. "
                                "Try again in a few minutes.")
            self.procs[key] = owner

    def release(self, key):
        with self.lock:
            self.procs.pop(key, None)

    def count(self, owner=None):
        with self.lock:
            return sum(1 for o in self.procs.values() if owner is None or o == owner)

    def watch(self, adapter):
        self.adapters.add(adapter)
        with self.lock:
            if self.reaper is None:
                self.reaper = threading.Thread(target=self._reap, daemon=True, name="acp-reaper")
                self.reaper.start()

    def _reap(self):
        while True:
            time.sleep(10)
            for a in list(self.adapters):
                try:
                    a.reap(self.limits["idle_minutes"] * 60)
                except Exception:  # noqa: BLE001  (the reaper must keep going)
                    pass


# ---------------------------------------------------------------- JSON-RPC over stdio
class Rpc:
    """One agent process: requests out, responses, notifications and requests in (on a reader thread)."""

    def __init__(self, argv, env, cwd, on_notify, on_request, on_exit):
        self.argv, self.env, self.cwd = argv, env, cwd
        self.on_notify, self.on_request, self.on_exit = on_notify, on_request, on_exit
        self.lock, self.wlock = threading.Lock(), threading.Lock()
        self.next_id = 0
        self.waiting = {}          # id -> callback(result, error)
        self.err = collections.deque()
        self.err_n = 0
        self.why = None            # set when Shiel stops it: "idle" | "delete" | "shutdown" | "mode"
        self.dead = False
        self.proc = None
        self.err_reader = None

    def start(self):
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=self.env, cwd=self.cwd, start_new_session=True, bufsize=0)
        self.err_reader = threading.Thread(target=self._read_err, daemon=True, name="acp-err")
        threading.Thread(target=self._read, daemon=True, name="acp-out").start()
        self.err_reader.start()

    @property
    def alive(self):
        return not self.dead and self.proc is not None and self.proc.poll() is None

    def stderr_tail(self, n=300):
        text = b"".join(self.err).decode("utf-8", "replace").strip()
        lines = [x for x in text.splitlines() if x.strip()]
        return lines[-1][:n] if lines else ""

    # -- out
    def _write(self, msg):
        line = (json.dumps(msg) + "\n").encode()
        with self.wlock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def call(self, method, params, callback):
        """Sends a request; callback(result, error) runs on the reader thread (error: an exception)."""
        with self.lock:
            if self.dead:
                callback(None, AgentDown(self.stderr_tail() or "The agent isn't running."))
                return
            self.next_id += 1
            rid = self.next_id
            self.waiting[rid] = callback
        try:
            self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except (OSError, ValueError) as e:
            with self.lock:
                cb = self.waiting.pop(rid, None)
            if cb:
                cb(None, AgentDown(str(e)))

    def request(self, method, params, timeout=60):
        """Sends a request and waits for its result. Raises AgentDown, or RuntimeError(the agent's message)."""
        done, box = threading.Event(), {}

        def cb(result, error):
            box["r"], box["e"] = result, error
            done.set()
        self.call(method, params, cb)
        if not done.wait(timeout):
            raise RuntimeError(f"The agent didn't answer {method} in time.")
        if box["e"] is not None:
            raise box["e"]
        return box["r"]

    def notify(self, method, params):
        try:
            self._write({"jsonrpc": "2.0", "method": method, "params": params})
        except (OSError, ValueError):
            pass

    def respond(self, rid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": rid}
        msg.update({"error": error} if error else {"result": result if result is not None else {}})
        try:
            self._write(msg)
            return True
        except (OSError, ValueError):
            return False

    # -- in
    def _read(self):
        out = self.proc.stdout
        try:
            while True:
                line = out.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE and not line.endswith(b"\n"):
                    self.err.append(b"\nShiel: the agent sent a message too large to read.\n")
                    self._kill()
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue      # agents may print a stray line; it isn't JSON-RPC
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except (OSError, ValueError):
            pass
        finally:
            self._ended()

    def _dispatch(self, msg):
        if "method" in msg:
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            try:
                if "id" in msg:
                    self.on_request(msg["method"], msg["id"], params)
                else:
                    self.on_notify(msg["method"], params)
            except Exception:  # noqa: BLE001  (one odd message must not stop the session)
                if "id" in msg:
                    self.respond(msg["id"], error={"code": -32603, "message": "Shiel couldn't handle this."})
            return
        with self.lock:
            cb = self.waiting.pop(msg.get("id"), None)
        if cb:
            err = msg.get("error")
            if err is not None:
                text = err.get("message") if isinstance(err, dict) else str(err)
                cb(None, RuntimeError(str(text or "The agent refused.")))
            else:
                cb(msg.get("result") if isinstance(msg.get("result"), dict) else {}, None)

    def _read_err(self):
        try:
            for chunk in iter(lambda: self.proc.stderr.read1(4096) if hasattr(self.proc.stderr, "read1")
                              else self.proc.stderr.read(4096), b""):
                self.err.append(chunk)
                self.err_n += len(chunk)
                while self.err_n > STDERR_KEEP and len(self.err) > 1:
                    self.err_n -= len(self.err.popleft())
        except (OSError, ValueError):
            pass
        finally:
            self._close(self.proc.stderr)

    @staticmethod
    def _close(f):
        try:
            f.close()
        except (OSError, ValueError):
            pass

    def _ended(self):
        with self.lock:
            self.dead = True
            waiting, self.waiting = self.waiting, {}
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._kill()
        if self.err_reader:
            # its last words (e.g. the sandbox's plain reason it couldn't start) before they're reported
            self.err_reader.join(1)
        code = self.proc.poll()
        self._close(self.proc.stdout)
        self._close(self.proc.stdin)
        for cb in waiting.values():
            cb(None, AgentDown(self.stderr_tail() or "The agent stopped."))
        self.on_exit(code)

    # -- stop
    def _signal(self, sig):
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _kill(self):
        self._signal(signal.SIGKILL)

    def stop(self, why, grace=2.0):
        """Ends the process and its group, politely first. Waits until it is reaped."""
        self.why = self.why or why
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        for sig, wait in ((None, grace), (signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
            if sig:
                self._signal(sig)
            try:
                self.proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        self._signal(signal.SIGKILL)    # children left in its group


# ---------------------------------------------------------------- journal
def _jsonable(o):
    return o.as_dict() if isinstance(o, code_policy.Intent) else str(o)


def purge_agent_files(agent_home, sids):
    """Deletes what an agent keeps for its own sessions under `agent_home` (its HOME): any file or folder named
    for a session id, or the id plus an extension (Claude Code's projects/*/<id>.jsonl, file-history/<id>, ...).
    Never follows links or leaves the folder. Returns the paths removed."""
    ids = {s for s in (str(x or "") for x in sids) if len(s) >= 8 and re.fullmatch(r"[A-Za-z0-9_-]+", s)}
    root = os.path.realpath(agent_home)
    removed = []
    if not ids or not os.path.isdir(root):
        return removed
    for cur, dirs, files in os.walk(root, followlinks=False):
        depth = os.path.relpath(cur, root).count(os.sep) + (0 if cur == root else 1)
        keep = []
        for name in dirs + files:
            base = name.split(".", 1)[0]
            path = os.path.join(cur, name)
            if base in ids and (name == base or name.startswith(base + ".")):
                try:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.unlink(path)
                    removed.append(path)
                except OSError:
                    pass
            elif name in dirs and name not in ("node_modules", ".git") and depth < 6:
                keep.append(name)
        dirs[:] = keep
    return removed


class Journal:
    """Frames of each session, on disk, bounded; and each session's meta (owner, project, title)."""
    CHUNKS = ("message_chunk", "thought_chunk", "user_chunk")

    def __init__(self, root, limit=JOURNAL_FRAMES):
        self.root, self.limit = root, limit
        self.lock = threading.RLock()
        self.open_chunk = {}       # sid -> chunk frame not written yet (merging)
        self.counts = {}

    def _p(self, sid, ext):
        if not isinstance(sid, str) or not _SID.fullmatch(sid):
            raise ValueError("bad session id")
        return os.path.join(self.root, sid + ext)

    def create(self, sid, meta):
        with self.lock:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            self._put_meta(sid, meta)
            with open(self._p(sid, ".jsonl"), "a"):
                pass
            os.chmod(self._p(sid, ".jsonl"), 0o600)

    def _put_meta(self, sid, meta):
        p = self._p(sid, ".json")
        with open(p + ".tmp", "w") as f:
            json.dump(meta, f)
        os.chmod(p + ".tmp", 0o600)
        os.replace(p + ".tmp", p)

    def meta(self, sid):
        try:
            with open(self._p(sid, ".json")) as f:
                m = json.load(f)
            return m if isinstance(m, dict) else None
        except (OSError, ValueError):
            return None

    def update(self, sid, **kw):
        with self.lock:
            m = self.meta(sid)
            if m is not None:
                m.update(kw)
                self._put_meta(sid, m)

    def append(self, sid, frame):
        with self.lock:
            k, prev = frame.get("type"), self.open_chunk.get(sid)
            if k in self.CHUNKS and "file" not in frame:
                if prev and prev.get("type") == k and len(prev.get("text") or "") < 65536:
                    prev["text"] = (prev.get("text") or "") + str(frame.get("text") or "")
                    if frame.get("pid") and not prev.get("pid"):
                        prev["pid"] = frame["pid"]
                    return
                self.flush(sid)
                self.open_chunk[sid] = dict(frame)
                return
            self.flush(sid)
            self._write(sid, frame)

    def flush(self, sid):
        with self.lock:
            prev = self.open_chunk.pop(sid, None)
            if prev:
                self._write(sid, prev)

    def _write(self, sid, frame):
        try:
            with open(self._p(sid, ".jsonl"), "a") as f:
                f.write(json.dumps(frame, default=_jsonable) + "\n")
        except (OSError, ValueError):
            return
        n = self.counts.get(sid)
        n = self._count(sid) if n is None else n + 1     # a first count includes this line
        self.counts[sid] = n
        if n > self.limit:
            self._compact(sid)

    def _count(self, sid):
        try:
            with open(self._p(sid, ".jsonl"), "rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def _compact(self, sid):
        frames = self._lines(sid)
        keep = frames[len(frames) - self.limit * 3 // 4:]
        p = self._p(sid, ".jsonl")
        with open(p + ".tmp", "w") as f:
            for fr in [{"type": "history_trimmed"}] + [x for x in keep if x.get("type") != "history_trimmed"]:
                f.write(json.dumps(fr, default=_jsonable) + "\n")
        os.chmod(p + ".tmp", 0o600)
        os.replace(p + ".tmp", p)
        self.counts[sid] = len(keep) + 1

    def _lines(self, sid):
        out = []
        try:
            with open(self._p(sid, ".jsonl")) as f:
                for line in f:
                    try:
                        fr = json.loads(line)
                    except ValueError:
                        fr = {"type": "bad_frame"}
                    out.append(fr if isinstance(fr, dict) else {"type": "bad_frame"})
        except OSError:
            pass
        return out

    def frames(self, sid):
        with self.lock:
            self.flush(sid)
            return self._lines(sid)

    def close_interrupted(self):
        """At server start, before any session is loaded: ends each turn the last run was stopped in (it has a
        turn_start or a prompt after its last turn_end), so the session doesn't stay on "Working". Its unanswered
        requests are settled as not allowed and its unfinished tool calls as failed."""
        for m in self.sessions():
            sid = str(m.get("id"))
            try:
                with self.lock:
                    with open(self._p(sid, ".jsonl"), "rb") as f:
                        data = f.read()
                    ended = data.rfind(b'"type": "turn_end"')
                    if max(data.rfind(b'"type": "turn_start"'), data.rfind(b'"type": "user_chunk"')) <= ended:
                        continue
                    tools, asked = {}, set()
                    for fr in self._lines(sid):
                        kind = fr.get("type")
                        if kind == "turn_end":
                            tools, asked = {}, set()
                        elif kind == "tool":
                            tools[fr.get("id")] = fr
                        elif kind == "permission":
                            asked.add(fr.get("rid"))
                        elif kind == "resolved":
                            asked.discard(fr.get("rid"))
                    for rid in asked:
                        self.append(sid, {"type": "resolved", "rid": rid, "allowed": False})
                    for fr in tools.values():
                        if fr.get("status") in ("pending", "in_progress"):
                            self.append(sid, dict(fr, status="failed", content=[
                                {"type": "text", "text": "Stopped when Shiel restarted."}]))
                    self.append(sid, {"type": "turn_end", "reason": "error",
                                      "error": "Shiel restarted during this reply. Send your message again."})
            except (OSError, ValueError, TypeError):
                continue

    def sessions(self, project=None):
        out = []
        try:
            names = os.listdir(self.root)
        except OSError:
            return out
        for n in names:
            if n.endswith(".json") and _SID.fullmatch(n[:-5]):
                m = self.meta(n[:-5])
                if m and (project is None or m.get("project") == project):
                    out.append(m)
        return out

    def delete(self, sid):
        with self.lock:
            self.open_chunk.pop(sid, None)
            self.counts.pop(sid, None)
            for ext in (".jsonl", ".json"):
                try:
                    os.remove(self._p(sid, ext))
                except OSError:
                    pass


# ---------------------------------------------------------------- the adapter
class _Sess:
    def __init__(self, sid, meta):
        self.sid, self.meta = sid, meta
        self.agent_sid = meta.get("agent_sid")
        self.model = meta.get("model")
        self.q = collections.deque()
        self.cond = threading.Condition()
        self.gen = 0               # bumped when the session is loaded again: older event readers stop
        self.rpc = None
        self.prompting = False
        self.loading = False       # session/load replays history; Shiel has it already
        self.ended = False         # can't be continued
        self.perms = {}            # rid -> (JSON-RPC id, options)
        self.tools = {}            # toolCallId -> what the agent said about it so far
        self.files = {}            # attachmentId -> image block
        self.last = time.time()
        self.start_lock = threading.Lock()
        self.tmp = None            # the per-session temp folder of the running process
        self.pending_note = None   # sandbox note still to go in front of the next prompt (agents with no instructions_arg)
        self.relay = None          # code_sandbox.HostRelay (bwrap, network "model")
        self.plan = None           # code_sandbox.Plan of the running process (None: not sandboxed)
        self.call_usage = False    # this turn already reported its tokens call by call
        self.compact_buf = None    # list of chunks captured while compacting, else None


def _meta_usage(u):
    meta = u.get("_meta") if isinstance(u.get("_meta"), dict) else {}
    return meta.get("usage")


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t or 0))


class AcpAdapter:
    """An ACP agent from its definition: one process per session (see the module docstring)."""

    def __init__(self, defn, state_dir, credentials=None, pool=None, sandbox=None, connectors_fn=None,
                 subagents_fn=None):
        self.defn = defn
        self.subagents_fn = subagents_fn    # home -> writes Shiel's subagent roles and budget there (definition "subagents")
        self.name = defn["id"]
        self.label = str(defn.get("label") or self.name)
        self.description = str(defn.get("description") or "")
        self.verified = defn.get("verified") is True
        caps = defn.get("capabilities") if isinstance(defn.get("capabilities"), dict) else {}
        self.capabilities = {"resume": caps.get("resume") is True, "list": True, "delete": True,
                             "models": bool(caps.get("models", True)),
                             "images": caps.get("images") is True, "options": {}}
        self.service = None
        self.spec = code_agents.make_spec(defn.get("normalize"))
        self.state_dir = os.path.join(state_dir, self.name)
        self.journal = Journal(os.path.join(self.state_dir, "journal"))
        self.credentials = credentials      # owner -> {"base_url", "api_key", "model"}
        self.connectors_fn = connectors_fn  # owner -> {"mcp_servers": {...}, "skills": [...]}
        self.pool = pool or Pool()
        # code_sandbox.Box: every launch runs inside it (None: a Box with the defaults and no
        # knowledge of Shiel's folders - tests and callers that don't configure one)
        self.sandbox = sandbox or code_sandbox.Box(code_sandbox.settings({}))
        self.sessions = {}
        self.lock = threading.Lock()
        self.agent_caps = None              # agentCapabilities from the last initialize
        self._version = None
        code_policy.guard(defn.get("guarded") or [])
        self.pool.watch(self)
        _LIVE.add(self)

    def normalize(self, tc):
        return code_agents.normalize_acp(tc, self.spec)

    # -- health
    def ping(self):
        if not resolve_command(self.defn):
            raise AgentDown(f"{self.label} isn't installed on this computer.")

    def health(self):
        cmd = resolve_command(self.defn)
        if not cmd:
            return False, None
        if self._version is None:
            try:
                r = subprocess.run([cmd] + list(self.defn.get("version_args") or ["--version"]), capture_output=True,
                                   text=True, timeout=15, env={"PATH": _path_for(self.defn, cmd), "HOME": os.path.expanduser("~")})
                self._version = (r.stdout or "").strip().splitlines()[0][:40] if r.stdout.strip() else ""
            except (OSError, subprocess.TimeoutExpired):
                self._version = ""
        return True, self._version or None

    # -- helpers
    def _resumable(self):
        if not self.capabilities["resume"]:
            return False
        ac = self.agent_caps
        if ac is None:
            return True
        sc = ac.get("sessionCapabilities") if isinstance(ac.get("sessionCapabilities"), dict) else {}
        return "resume" in sc or ac.get("loadSession") is True

    def _sess(self, sid):
        with self.lock:
            s = self.sessions.get(sid)
            if s:
                return s
        try:
            meta = self.journal.meta(sid)
        except ValueError:
            meta = None
        if not meta:
            return None
        with self.lock:
            return self.sessions.setdefault(sid, _Sess(sid, meta))

    def _live(self, sid):
        s = self._sess(sid)
        if not s:
            raise RuntimeError("This session isn't here any more.")
        return s

    def _emit(self, s, frame, journal=True, queue=True):
        if journal:
            self.journal.append(s.sid, frame)
        if queue:
            with s.cond:
                s.q.append(frame)
                s.cond.notify_all()

    def home(self, owner):
        """The agent's Shiel-owned config folder for an account (never the user's own ~/.<agent>)."""
        h = hashlib.sha256(str(owner).encode()).hexdigest()[:16]
        d = os.path.join(self.state_dir, "users", h)
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    def _sync_skills(self, owner, home):
        """Copies enabled Connectors skills into <home>/skills so ACP agents (e.g. qwen-acp) discover them."""
        if not self.connectors_fn:
            return
        conn = self.connectors_fn(owner) or {}
        skills = [sk for sk in (conn.get("skills") or []) if isinstance(sk, dict) and sk.get("kind") != "command"
                  and os.path.isdir(str(sk.get("dir") or ""))]
        root_s = os.path.join(home, "skills")
        if os.path.isdir(root_s):
            for entry in os.listdir(root_s):
                p = os.path.join(root_s, entry)
                if os.path.isdir(p) and os.path.exists(os.path.join(p, ".shiel-managed")):
                    shutil.rmtree(p, ignore_errors=True)
        if not skills:
            return
        os.makedirs(root_s, mode=0o700, exist_ok=True)
        for sk in skills:
            src = str(sk["dir"])
            kid = re.sub(r"[^a-z0-9_-]+", "-", str(sk.get("id") or sk.get("name") or "skill").lower()).strip("-") or "skill"
            dst = os.path.join(root_s, kid)
            if os.path.exists(dst):
                continue
            os.makedirs(dst, mode=0o700, exist_ok=True)
            for root_d, dirs, fnames in os.walk(src):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                rel_d = os.path.relpath(root_d, src)
                dst_d = dst if rel_d == "." else os.path.join(dst, rel_d)
                os.makedirs(dst_d, mode=0o700, exist_ok=True)
                for fn in fnames:
                    if not fn.startswith("."):
                        shutil.copy2(os.path.join(root_d, fn), os.path.join(dst_d, fn))
            with open(os.path.join(dst, ".shiel-managed"), "w", encoding="utf-8") as f:
                f.write("1")

    def _web_server(self, owner):
        creds = (self.credentials(owner) if self.credentials else None) or {}
        origin, key = creds.get("web_origin"), creds.get("web_key")
        box = self.sandbox
        if not (origin and key) or (box.active and box.settings["network"] != "all"):
            # commands in the sandbox can read the agent's keys: one that opens /mcp would take them to the web
            return None
        e = code_web.entry(self.sandbox.model_url_inside(str(origin)), key)
        return {"type": "http", "name": code_web.SERVER_NAME, "url": e["url"],
                "headers": [{"name": k, "value": v} for k, v in e["headers"].items()]}

    def _mcp_servers(self, owner):
        """ACP mcpServers list for session/new and session/load, respecting agent capabilities. Shiel's
        built-in web server (code_web) comes first, when the agent speaks http MCP, and replaces a connector
        of the same name; it is addressed as the sandboxed agent sees the model proxy."""
        caps = (self.agent_caps or {}).get("mcpCapabilities") if isinstance(self.agent_caps, dict) else {}
        caps = caps if isinstance(caps, dict) else {}
        out = []
        web = self._web_server(owner) if caps.get("http") else None
        if web:
            out.append(web)
        conn = (self.connectors_fn(owner) or {}) if self.connectors_fn else {}
        servers = conn.get("mcp_servers") or {}
        if not isinstance(servers, dict):
            return out
        for sid, spec in servers.items():
            if not isinstance(spec, dict) or sid == code_web.SERVER_NAME:
                continue
            t = spec.get("transport") or spec.get("type")
            if t == "stdio" and spec.get("command"):
                out.append({
                    "name": sid,
                    "command": spec["command"],
                    "args": list(spec.get("args") or []),
                    "env": [{"name": str(k), "value": str(v)} for k, v in (spec.get("env") or {}).items()],
                })
            elif t in ("http", "sse") and spec.get("url") and caps.get(t):
                out.append({
                    "type": t,
                    "name": sid,
                    "url": spec["url"],
                    "headers": [{"name": str(k), "value": str(v)} for k, v in (spec.get("headers") or {}).items()],
                })
        return out

    def _launch(self, s, owner, project):
        """Starts the session's process and initializes it. Raises AgentDown, AgentBusy or RuntimeError."""
        cmd = resolve_command(self.defn)
        if not cmd:
            raise AgentDown(f"{self.label} isn't installed on this computer.")
        creds = self.credentials(owner) if self.credentials else {}
        if not creds.get("api_key"):
            raise RuntimeError("Shiel couldn't get a model key for your account. Ask an admin to check Settings, Coding agents.")
        self.sandbox.check()
        key = (self.name, s.sid)
        self.pool.reserve(key, owner)
        try:
            home = self.home(owner)
            self._sync_skills(owner, home)
            # the model's URL as seen from inside the sandbox (bwrap moves a port below 1024)
            inside_url = self.sandbox.model_url_inside(str(creds.get("base_url") or ""))
            api_origin = inside_url[:-3] if inside_url.endswith("/v1") else inside_url
            model = str(s.model or creds.get("model") or "")
            if model and not s.model:
                s.model = model
                s.meta["model"] = model
            ctx = {"home": home, "project": project,
                   "base_url": inside_url, "api_origin": api_origin, "anthropic_url": api_origin,
                   "model": model, "api_key": str(creds["api_key"])}
            files_ctx = dict(ctx, api_key="")       # the key goes in the environment, never on disk
            for rel, content in (self.defn.get("files") or {}).items():
                path = os.path.normpath(os.path.join(home, rel))
                if not path.startswith(home + os.sep):
                    continue
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                body = _fill(content, files_ctx)
                with open(path + ".tmp", "w") as f:
                    f.write(body if isinstance(body, str) else json.dumps(body, indent=1))
                os.chmod(path + ".tmp", 0o600)
                os.replace(path + ".tmp", path)
            if self.defn.get("subagents") is True and self.subagents_fn:
                try:
                    self.subagents_fn(home)     # after files: the budget edits the settings.json written above
                except (OSError, ValueError):
                    pass
            # the agent's own HOME (never the real one: no ~/.ssh, ~/.gitconfig or ~/.<agent> to find)
            # with a git identity for the account, and a temp folder for this session only
            own = os.path.join(home, "home")
            os.makedirs(own, mode=0o700, exist_ok=True)
            with open(os.path.join(own, ".gitconfig"), "w") as f:
                f.write(code_sandbox.git_identity(owner))
            s.tmp = code_sandbox.tmp_dir(os.path.join(self.state_dir, "tmp"), s.sid)
            path = _path_for(self.defn, cmd)
            env = {k: os.environ[k] for k in _PASS_ENV if k in os.environ}
            shims = code_sandbox.install_shims(os.path.join(home, "shims")) if self.sandbox.active else None
            env.update(PATH=os.pathsep.join([shims, path]) if shims else path, PWD=project, HOME=own,
                       GIT_TERMINAL_PROMPT="0", **code_sandbox.temp_env(s.tmp))
            env.update({str(k): str(v) for k, v in _fill(self.defn.get("env") or {}, ctx).items()})
            env.update(code_sandbox.push_access(owner, project)["env"])
            argv = [cmd] + [str(a) for a in _fill(self.defn.get("args") or [], ctx)]
            note = self.sandbox.note(s.tmp)
            arg = self.defn.get("instructions_arg")
            s.pending_note = None
            if note and isinstance(arg, str) and arg:
                argv += [arg, note]
            else:
                s.pending_note = note
            argv, s.plan, s.relay = self.sandbox.launch(argv, project, s.tmp, home, os.path.join(self.state_dir, "users"),
                                                         exe=cmd, path_dirs=path.split(os.pathsep),
                                                         relay_dir=os.path.join(self.state_dir, "relay"),
                                                         worktrees=".qwen" if str(self.name).startswith("qwen") else None)
            if s.relay:
                s.relay.on_notice(lambda text: self._emit(s, {"type": "notice", "text": text}))
            rpc = Rpc(argv, env, project, on_notify=lambda m, p: self._notify(s, rpc, m, p),
                      on_request=lambda m, i, p: self._request(s, rpc, m, i, p),
                      on_exit=lambda code: self._exited(s, rpc, key, code))
            s.rpc = rpc
            rpc.start()
            init = rpc.request("initialize", {"protocolVersion": PROTOCOL_VERSION,
                                              "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                                     "terminal": False,
                                                                     "elicitation": {"form": {}}},
                                              "clientInfo": {"name": "shiel", "title": "Shiel", "version": "1"}}, timeout=60)
            if init.get("protocolVersion") != PROTOCOL_VERSION:
                raise RuntimeError(f"{self.label} speaks a different version of the agent protocol.")
            self.agent_caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
            s.last = time.time()
            return rpc
        except BaseException:
            if s.rpc:
                s.rpc.stop("failed")
            s.rpc = None
            self._cleanup(s)
            self.pool.release(key)
            raise

    def _cleanup(self, s):
        if s.relay:
            s.relay.close()
        s.relay = None
        if s.tmp:
            shutil.rmtree(s.tmp, ignore_errors=True)
        s.tmp = None

    def protection(self, sid=None):
        """What the session page says: protected by the sandbox or not, in plain words."""
        s = self._sess(sid) if sid else None
        d = self.sandbox.describe()
        if s and s.rpc and s.rpc.alive and s.plan is None:
            d = dict(d, on=False, label="Not sandboxed", detail="This session's agent started without the sandbox.")
        return d

    def _hold_mode(self, s, rpc, modes):
        """Keeps the agent in its ask-for-everything mode; ends the session when it can't."""
        want = self.defn.get("mode")
        cur = modes.get("currentModeId") if isinstance(modes, dict) else modes
        if not want or not isinstance(cur, str) or cur == want:
            return
        try:
            rpc.request("session/set_mode", {"sessionId": s.agent_sid, "modeId": want}, timeout=30)
        except (AgentDown, RuntimeError):
            rpc.stop("mode")
            raise RuntimeError(f"{self.label} wouldn't agree to ask before acting, so Shiel stopped it.")

    # -- sessions
    def open(self, project, prefs=None, owner=None, cwd=None):
        """A new session filed under project. cwd (a worktree session) is where the agent runs instead."""
        owner = owner or "local"
        sid = secrets.token_hex(16)
        now = time.time()
        meta = {"id": sid, "agent": self.name, "project": project, "owner": owner, "title": "",
                "created": now, "updated": now}
        if isinstance(prefs, dict) and isinstance(prefs.get("model"), str) and prefs["model"].strip():
            meta["model"] = prefs["model"].strip()
        if cwd:
            meta["cwd"] = cwd
        s = _Sess(sid, meta)
        with self.lock:
            self.sessions[sid] = s
        try:
            rpc = self._launch(s, owner, cwd or project)
            r = rpc.request("session/new", {"cwd": cwd or project, "mcpServers": self._mcp_servers(owner)}, timeout=120)
            if not isinstance(r.get("sessionId"), str) or not r["sessionId"]:
                raise RuntimeError(f"{self.label} didn't start a session.")
            s.agent_sid = s.meta["agent_sid"] = r["sessionId"]
            self._hold_mode(s, rpc, r.get("modes"))
            self.journal.create(sid, s.meta)
        except BaseException:
            with self.lock:
                self.sessions.pop(sid, None)
            if s.rpc:
                s.rpc.stop("failed")
            raise
        return sid, project

    def load(self, sid, project):
        s = self._live(sid)
        with s.cond:
            s.gen += 1
            s.q.clear()            # the history below has all of it
        live = s.rpc is not None and s.rpc.alive
        history = []
        for f in self.journal.frames(sid):
            if f.get("type") == "permission":
                f["intent"] = code_policy.Intent(**{k: v for k, v in (f.get("intent") or {}).items()
                                                    if k in code_policy.Intent.__dataclass_fields__})
                if not (live and f.get("rid") in s.perms):
                    f["settled"] = True     # its process is gone: it can't be answered now
            history.append(f)
        if not live and (s.ended or not self._resumable()):
            s.ended = True
            self._emit(s, {"type": "session_end", "resumable": False}, journal=False)
        return history, s.meta.get("project") or project

    def list(self, project):
        out = []
        for m in self.journal.sessions(project):
            with self.lock:
                s = self.sessions.get(m.get("id"))
            out.append({"id": m["id"], "title": m.get("title") or "New session", "updatedAt": _iso(m.get("updated")),
                        "busy": bool(s and s.prompting), "live": False})
        return out

    def delete(self, sid, project):
        with self.lock:
            s = self.sessions.pop(sid, None)
        if s and s.rpc:
            s.rpc.stop("delete")
        self._purge(sid)
        try:
            self.journal.delete(sid)
        except ValueError:
            return False
        return True

    def _purge(self, sid):
        """Removes the agent's own copy of a deleted session (its transcript and state under the account's agent HOME)."""
        try:
            m = self.journal.meta(sid) or {}
            sids = [m.get("agent_sid"), *(m.get("old_agent_sids") or [])]
            purge_agent_files(os.path.join(self.home(m.get("owner") or "local"), "home"), sids)
        except (OSError, ValueError):
            pass

    def _restart(self, s):
        """Starts a stopped session's process again and picks the session up (resume, else load)."""
        owner, project = s.meta.get("owner") or "local", s.meta.get("cwd") or s.meta.get("project")
        rpc = self._launch(s, owner, project)
        ac = self.agent_caps or {}
        sc = ac.get("sessionCapabilities") if isinstance(ac.get("sessionCapabilities"), dict) else {}
        params = {"sessionId": s.agent_sid, "cwd": project, "mcpServers": self._mcp_servers(owner)}
        try:
            if "resume" in sc:
                r = rpc.request("session/resume", params, timeout=120)
            elif ac.get("loadSession") is True:
                s.loading = True
                try:
                    r = rpc.request("session/load", params, timeout=180)
                finally:
                    s.loading = False
            else:
                raise RuntimeError(f"{self.label} can't pick up an earlier session. Start a new session to keep going.")
            self._hold_mode(s, rpc, r.get("modes"))
        except (AgentDown, RuntimeError) as e:
            rpc.stop("failed")
            if not self._resumable():
                s.ended = True
                self._emit(s, {"type": "session_end", "resumable": False}, journal=False)
            raise RuntimeError(f"Couldn't pick this session up again: {e}") from e

    def prompt(self, sid, blocks):
        s = self._live(sid)
        if s.ended:
            raise RuntimeError("This session has ended. Start a new session to keep going.")
        with s.start_lock:
            if s.prompting:
                raise RuntimeError("Shiel is still working on the last message. Wait for it, or press Stop.")
            if not (s.rpc and s.rpc.alive):
                self._restart(s)
            out = []
            disp_texts = []
            for b in blocks:
                ref = s.files.pop(b.get("attachmentId"), None) if isinstance(b, dict) and b.get("attachmentId") else None
                if ref:
                    out.append({"type": "image", "mimeType": ref["mimeType"], "data": ref["data"]})
                    self._emit(s, {"type": "user_chunk", "text": "", "file": {"name": ref["name"], "image": True}})
                elif isinstance(b, dict) and b.get("type") == "text":
                    txt = str(b.get("text") or "")
                    disp = str(b.get("display_text") if b.get("display_text") is not None else txt)
                    out.append({"type": "text", "text": txt})
                    disp_texts.append(disp)
                    self._emit(s, {"type": "user_chunk", "text": disp})
            if s.pending_note:
                first = next((b for b in out if b.get("type") == "text"), None)
                if first:
                    first["text"] = s.pending_note + "\n\n" + first["text"]
                else:
                    out.insert(0, {"type": "text", "text": s.pending_note})
                s.pending_note = None
            summary = s.meta.pop("compact_summary", None)
            if summary:
                preface = compaction.PREFACE.format(summary=summary)
                first_txt = next((b for b in out if b.get("type") == "text"), None)
                if first_txt:
                    first_txt["text"] = preface + "\n\n" + first_txt["text"]
                else:
                    out.insert(0, {"type": "text", "text": preface})
            text = next((t for t in disp_texts if t.strip()), "")
            if text and not s.meta.get("title"):
                s.meta["title"] = text.strip().splitlines()[0][:80]
            s.meta["updated"] = time.time()
            self.journal.update(sid, title=s.meta.get("title", ""), updated=s.meta["updated"],
                                **({"compact_summary": None} if summary else {}))
            s.prompting, s.last = True, time.time()
            rpc = s.rpc
        rpc.call("session/prompt", {"sessionId": s.agent_sid, "prompt": out},
                 lambda r, e: self._turn_done(s, rpc, r, e))
        return {}

    def compact(self, sid, focus="", display_text=None):
        """Summarizes the current ACP session and rotates to a fresh agent_sid seeded with the summary."""
        s = self._live(sid)
        if s.ended:
            raise RuntimeError("This session has ended. Start a new session to keep going.")
        has_history = any(f.get("type") in ("message_chunk", "tool") for f in self.journal.frames(sid))
        if not has_history:
            if display_text:
                self._emit(s, {"type": "user_chunk", "text": display_text})
            self._emit(s, {"type": "notice", "text": "Nothing to compact yet."})
            self._emit(s, {"type": "turn_end", "reason": "complete"})
            return {"empty": True}
        with s.start_lock:
            if s.prompting:
                raise RuntimeError("Shiel is still working on the last message. Wait for it, or press Stop.")
            if not (s.rpc and s.rpc.alive):
                self._restart(s)
            if display_text:
                self._emit(s, {"type": "user_chunk", "text": display_text})
            self._emit(s, {"type": "turn_start"})
            s.compact_buf = []
            s.prompting, s.last = True, time.time()
            rpc = s.rpc
        rpc.call("session/prompt", {"sessionId": s.agent_sid, "prompt": [{"type": "text", "text": compaction.code_prompt(focus)}]},
                 lambda r, e: self._compact_done(s, rpc, r, e))
        return {}

    def _compact_done(self, s, rpc, result, error):
        threading.Thread(target=self._finish_compact, args=(s, rpc, result, error),
                         daemon=True, name=f"acp-compact-{s.sid[:8]}").start()

    def _finish_compact(self, s, rpc, result, error):
        raw = "".join(s.compact_buf or [])
        s.compact_buf = None
        s.prompting, s.last = False, time.time()
        s.tools.clear()
        s.call_usage = False
        stop = (result or {}).get("stopReason") if error is None else None
        if error is not None or stop == "cancelled":
            reason = "cancelled" if stop == "cancelled" else "error"
            msg = "Compaction cancelled." if reason == "cancelled" else (
                str(error) if not isinstance(error, AgentDown) else f"{self.label} stopped unexpectedly.")
            self._emit(s, {"type": "notice", "text": msg})
            self._emit(s, {"type": "turn_end", "reason": reason, **({"error": msg} if reason == "error" else {})})
            self.journal.flush(s.sid)
            return
        summary = compaction.extract(raw)
        if not summary:
            self._emit(s, {"type": "notice", "text": "Couldn't compact earlier conversation; continuing with full history."})
            self._emit(s, {"type": "turn_end", "reason": "complete"})
            self.journal.flush(s.sid)
            return
        owner = s.meta.get("owner") or "local"
        project = s.meta.get("cwd") or s.meta.get("project")
        try:
            r = rpc.request("session/new", {"cwd": project, "mcpServers": self._mcp_servers(owner)}, timeout=120)
            new_sid = r.get("sessionId")
            if not isinstance(new_sid, str) or not new_sid:
                raise RuntimeError(f"{self.label} didn't start a new session.")
            s.agent_sid = s.meta["agent_sid"] = new_sid
            self._hold_mode(s, rpc, r.get("modes"))
            if s.model:
                try:
                    rpc.request("session/set_model", {"sessionId": new_sid, "modelId": s.model}, timeout=15)
                except (AgentDown, RuntimeError):
                    pass
            s.meta["compact_summary"] = summary
            self.journal.update(s.sid, agent_sid=new_sid, compact_summary=summary)
            self._emit(s, {"type": "notice", "text": f"{self.label} compacted earlier conversation context."})
        except (AgentDown, RuntimeError) as e:
            self._emit(s, {"type": "notice", "text": f"Couldn't finish compacting ({e}); continuing with full history."})
        self._emit(s, {"type": "turn_end", "reason": "complete"})
        self.journal.flush(s.sid)

    def _turn_done(self, s, rpc, result, error):
        s.prompting, s.last = False, time.time()
        s.tools.clear()
        if error is None and not s.call_usage:      # the turn's total, from agents that report no per-call usage
            used = code_agents.usage_frame((result or {}).get("usage"))
            if used:
                self._emit(s, dict(used, calls=1), journal=False)
        s.call_usage = False
        if error is None:
            stop = (result or {}).get("stopReason")
            f = {"type": "turn_end", "reason": "cancelled" if stop == "cancelled" else "complete"}
            if isinstance(stop, str):
                f["stop_reason"] = stop
        else:
            msg = str(error) if not isinstance(error, AgentDown) else f"{self.label} stopped unexpectedly."
            f = {"type": "turn_end", "reason": "error", "error": msg}
        self._emit(s, f)
        self.journal.flush(s.sid)

    def attach(self, sid, data, ctype, name):
        s = self._live(sid)
        if not self.capabilities["images"] or not str(ctype).startswith("image/"):
            raise RuntimeError(f"{self.label} can take pictures only.")
        aid = secrets.token_hex(8)
        if len(s.files) >= 8:
            s.files.pop(next(iter(s.files)))
        s.files[aid] = {"mimeType": ctype, "data": base64.b64encode(data).decode(), "name": name}
        return {"type": "image", "attachmentId": aid, "mimeType": ctype, "size": len(data)}

    def cancel(self, sid):
        s = self._sess(sid)
        rpc = s and s.rpc
        if not rpc:
            return True
        rpc.notify("session/cancel", {"sessionId": s.agent_sid})
        for rid in list(s.perms):          # ACP: the client answers what was waiting with "cancelled"
            entry = s.perms.pop(rid, None)
            if entry:
                if isinstance(entry, dict) and entry.get("type") == "elicitation":
                    rpc.respond(entry["jid"], {"action": "cancel"})
                else:
                    rpc.respond(entry[0], {"outcome": {"outcome": "cancelled"}})
                self._emit(s, {"type": "resolved", "rid": rid, "allowed": False})
        return True

    def tasks(self, sid):
        """The agent's running background processes, for agents whose definition says how to ask."""
        method = self.defn.get("tasks_method")
        s = self._sess(sid) if method else None
        rpc = s and s.rpc
        if not (rpc and rpc.alive):
            return []
        return code_agents.qwen_tasks(rpc.request(method, {"sessionId": s.agent_sid}, timeout=5))

    def cancel_agent(self, sid, tool_id):
        """Stops the one subagent a tool call started, leaving the main agent and the others running.
        Needs the definition's tasks_method (to find the task whose toolUseId is the launch) and
        cancel_method; without them, or when the agent has no such running task, returns False."""
        list_m, stop_m = self.defn.get("tasks_method"), self.defn.get("cancel_method")
        s = self._sess(sid) if (list_m and stop_m) else None
        rpc = s and s.rpc
        if not (rpc and rpc.alive):
            return False
        try:
            reply = rpc.request(list_m, {"sessionId": s.agent_sid}, timeout=5)
            for t in (reply.get("tasks") or []) if isinstance(reply, dict) else []:
                if isinstance(t, dict) and t.get("toolUseId") == tool_id and t.get("status") == "running" and t.get("id"):
                    r = rpc.request(stop_m, {"sessionId": s.agent_sid, "taskId": str(t["id"]), "taskKind": "agent"},
                                    timeout=5)
                    return not isinstance(r, dict) or r.get("cancelled") is not False
        except (RuntimeError, AgentDown, OSError):   # a slow, older or exited agent: the card just isn't stopped
            return False
        return False

    def set_model(self, sid, model):
        """Switches the session's active model, persisting it for future restarts and best-effort
        notifying any live ACP process via session/set_model."""
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Model must be a non-empty string.")
        model = model.strip()
        s = self._live(sid)
        if s.model == model:
            return
        s.model = model
        s.meta["model"] = model
        try:
            self.journal.update(sid, model=model)
        except ValueError:
            pass
        remote_sid = s.agent_sid or getattr(s, "remote_id", None)
        if s.rpc and s.rpc.alive and remote_sid:
            try:
                s.rpc.request("session/set_model", {"sessionId": remote_sid, "modelId": model}, timeout=15)
            except (AgentDown, RuntimeError):
                pass

    def set_option(self, sid, key, value):
        pass

    def answer(self, sid, rid, allow, reply=None):
        s = self._sess(sid)
        if not s or not s.rpc:
            return False
        entry = s.perms.pop(rid, None)
        if not entry:
            return False
        if isinstance(entry, dict) and entry.get("type") == "elicitation":
            if allow:
                if entry["ui"]["kind"] == "url":
                    response = {"action": "accept"}
                else:
                    try:
                        content = code_claude_ui.form_content(entry["ui"].get("fields") or [],
                                                              (reply or {}).get("content"))
                    except (TypeError, ValueError):
                        s.perms[rid] = entry
                        raise
                    response = {"action": "accept", "content": content}
            else:
                response = {"action": "decline"}
            if not s.rpc.respond(entry["jid"], response):
                s.perms[rid] = entry
                return False
            s.last = time.time()
            self._emit(s, {"type": "resolved", "rid": rid, "allowed": bool(allow)})
            return True
        jid, options = entry
        opt = code_policy.pick_option(options, allow)
        if allow and not opt:
            s.perms[rid] = entry
            return False
        outcome = {"outcome": "selected", "optionId": opt} if opt else {"outcome": "cancelled"}
        if not s.rpc.respond(jid, {"outcome": outcome}):
            return False
        s.last = time.time()
        self._emit(s, {"type": "resolved", "rid": rid, "allowed": bool(allow)})
        return True

    def events(self, sid, stopped):
        s = self._sess(sid)
        if not s:
            yield {"type": "session_end", "resumable": False}
            return
        gen = s.gen
        while not stopped():
            with s.cond:
                if s.gen != gen:
                    return
                if not s.q:
                    s.cond.wait(0.5)
                    continue
                f = s.q.popleft()
            yield f
            if f.get("type") == "session_end":
                return

    # -- from the agent
    def _notify(self, s, rpc, method, p):
        if method != "session/update" or s.rpc is not rpc or s.loading or p.get("sessionId") != s.agent_sid:
            return
        u = p.get("update") if isinstance(p.get("update"), dict) else {}
        su, c = u.get("sessionUpdate"), u.get("content") if isinstance(u.get("content"), dict) else {}
        s.last = time.time()
        text = str(c.get("text") or "") if c.get("type") == "text" else ""
        meta = u.get("_meta") if isinstance(u.get("_meta"), dict) else {}
        parent = meta.get("parentToolCallId") if self.defn.get("subagents") is True else None
        if isinstance(parent, str) and parent and su in ("agent_message_chunk", "agent_thought_chunk"):
            # a subagent's words stay with its card; its thoughts and a compaction's capture are not for the user
            if su == "agent_message_chunk" and text and s.compact_buf is None:
                self._emit(s, {"type": "sub_chunk", "parent": parent, "text": text})
            used = code_agents.usage_frame(_meta_usage(u)) if su == "agent_message_chunk" else None
            if used:
                s.call_usage = True
                self._emit(s, used, journal=False)
            return
        if su == "agent_message_chunk":
            if s.compact_buf is not None:
                s.compact_buf.append(text)
            else:
                self._emit(s, {"type": "message_chunk", "text": text})
            used = code_agents.usage_frame(_meta_usage(u))     # Qwen Code reports each model call's tokens here
            if used:
                s.call_usage = True
                self._emit(s, used, journal=False)
        elif su == "usage_update":
            f = code_agents.context_frame(u.get("used"), u.get("size"))
            if f:
                self._emit(s, f, journal=False)
        elif su == "agent_thought_chunk":
            if s.compact_buf is None:
                self._emit(s, {"type": "thought_chunk", "text": text})
        elif su in ("tool_call", "tool_call_update"):
            tid = u.get("toolCallId")
            if not isinstance(tid, str):
                return
            known = s.tools.get(tid) or {}
            known.update({k: v for k, v in u.items() if v is not None})
            if len(s.tools) < 500 or tid in s.tools:
                s.tools[tid] = known
            self._emit(s, self._tool_frame(s, u, known, tid))
        elif su == "current_mode_update":
            want, cur = self.defn.get("mode"), u.get("currentModeId")
            if want and isinstance(cur, str) and cur != want:
                rpc.call("session/set_mode", {"sessionId": s.agent_sid, "modeId": want},
                         lambda r, e: e and threading.Thread(target=self._mode_lost, args=(s, rpc), daemon=True).start())

    def _tool_frame(self, s, u, known, tid):
        """A tool frame from an update; when the sandbox stopped the step (judged on everything the
        agent said about it), a plain reason next to the raw EPERM."""
        f = code_agents.acp_tool(u, tid, self.spec)
        whole = code_agents.acp_tool(known, tid, self.spec)
        if s.plan is not None and whole.get("content") and whole.get("status") in ("completed", "failed"):
            text = "\n".join(str(c.get("text") or "") for c in whole["content"] if isinstance(c, dict))
            why = code_sandbox.classify(text, whole.get("command"), s.plan.network, plan=s.plan)
            if why:
                f["blocked"] = why
        return f

    def _mode_lost(self, s, rpc):
        self._emit(s, {"type": "notice", "text": f"{self.label} switched itself to a mode that doesn't ask first, "
                                                 "so Shiel stopped it."})
        rpc.stop("mode")

    def _request(self, s, rpc, method, jid, p):
        if method == "elicitation/create":
            if s.rpc is not rpc or p.get("sessionId") != s.agent_sid:
                rpc.respond(jid, {"action": "cancel"})
                return
            mode = p.get("mode")
            server = str(p.get("mcp_server_name") or "OpenCode")[:100]
            message = str(p.get("message") or "")[:2000]
            if mode == "form":
                ui = {"kind": "form", "server": server, "message": message,
                      "fields": code_claude_ui.form_fields(p.get("requestedSchema"), p.get("propertyOrder"))}
            elif mode == "url":
                url = code_claude_ui.safe_url(p.get("url"))
                if not url:
                    rpc.respond(jid, {"action": "decline"})
                    return
                ui = {"kind": "url", "server": server, "message": message, "url": url}
            else:
                rpc.respond(jid, {"action": "decline"})
                return
            rid = f"e{jid}"
            s.perms[rid] = {"type": "elicitation", "jid": jid, "ui": ui}
            intent = code_policy.Intent(ask=ui["kind"], title=f"Input needed by {server}", tool="elicitation")
            self._emit(s, {"type": "permission", "rid": rid, "intent": intent, "ui": ui,
                           "tool": {"type": "tool", "id": rid, "kind": "other", "name": "elicitation",
                                    "title": intent.title, "status": "pending"}})
            return
        if method != "session/request_permission":
            what = "file or terminal access" if method.startswith(("fs/", "terminal/")) else method
            rpc.respond(jid, error={"code": -32601, "message": f"Shiel doesn't offer {what}; use your own tools."})
            return
        options = p.get("options") if isinstance(p.get("options"), list) else []
        tc = p.get("toolCall") if isinstance(p.get("toolCall"), dict) else {}
        if s.rpc is not rpc or p.get("sessionId") != s.agent_sid:
            rpc.respond(jid, {"outcome": {"outcome": "cancelled"}})
            return
        tid = tc.get("toolCallId") if isinstance(tc.get("toolCallId"), str) else None
        merged = dict(s.tools.get(tid) or {}) if tid else {}
        merged.update({k: v for k, v in tc.items() if v is not None})
        s.last = time.time()
        if not code_policy.pick_option(options, True):
            # only "always" (or nothing) to allow it with: Shiel never gives standing permission
            no = code_policy.pick_option(options, False)
            rpc.respond(jid, {"outcome": {"outcome": "selected", "optionId": no} if no else {"outcome": "cancelled"}})
            title = str(merged.get("title") or "do something")[:120]
            self._emit(s, {"type": "notice", "text": f"Denied “{title}”: {self.label} only offered permanent approval, "
                                                     "and Shiel only grants one-time approval."})
            return
        rid = f"p{jid}"
        s.perms[rid] = (jid, options)
        self._emit(s, {"type": "permission", "rid": rid, "tool": code_agents.acp_tool(merged, tid or rid, self.spec),
                       "intent": self.normalize(merged)})

    def _exited(self, s, rpc, key, code):
        self.journal.flush(s.sid)
        if s.rpc is not rpc:
            # A newer process owns the pool slot now; releasing here would uncount it.
            return
        self.pool.release(key)
        s.rpc = None
        self._cleanup(s)
        why = rpc.why
        lost = list(s.perms)
        s.perms.clear()
        if why in ("delete", "shutdown", "failed"):
            return
        for rid in lost:
            self._emit(s, {"type": "resolved", "rid": rid, "allowed": False})
        if why == "idle":
            if not self._resumable():
                s.ended = True
                self._emit(s, {"type": "notice", "text": "This session was idle, so its agent stopped. "
                                                         "Start a new session to keep going."})
                self._emit(s, {"type": "session_end", "resumable": False}, journal=False)
            return
        if why == "mode":
            s.ended = True
            self._emit(s, {"type": "session_end", "resumable": False}, journal=False)
            return
        tail = rpc.stderr_tail()
        msg = f"{self.label} stopped unexpectedly" + (f" (exit code {code})" if code else "") + (f": {tail}" if tail else ".")
        self._emit(s, {"type": "notice", "text": msg}, queue=False)
        f = {"type": "session_end", "error": msg}
        if not self._resumable():
            s.ended = True
            f["resumable"] = False
        self._emit(s, f, journal=False)

    # -- lifecycle
    def reap(self, idle_s):
        now = time.time()
        with self.lock:
            sessions = list(self.sessions.values())
        for s in sessions:
            rpc = s.rpc
            if rpc and not s.prompting and not s.perms and now - s.last > idle_s:
                rpc.stop("idle")

    def shutdown(self):
        with self.lock:
            sessions = list(self.sessions.values())
        threads = [threading.Thread(target=s.rpc.stop, args=("shutdown",), daemon=True) for s in sessions if s.rpc]
        for t in threads:
            t.start()
        for t in threads:
            t.join(8)


@atexit.register
def _stop_all():
    for a in list(_LIVE):
        try:
            a.shutdown()
        except Exception:  # noqa: BLE001
            pass
