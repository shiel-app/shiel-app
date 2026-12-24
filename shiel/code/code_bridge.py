"""Bridge between the web UI and a coding agent for Code mode. Agent-agnostic: every agent is
an adapter (code_agents.py, which documents the interface and the Shiel frames it yields).

For every open Code session a background thread follows the agent's event stream, so
approvals are handled even with no browser open:
- requests the session's permission mode allows are approved here (code_policy.decide);
- every other permission request waits in `pending` until the user answers on the page.
Frames are kept in memory, numbered `n`, and served to pages from any `n` onwards.

Steer / interrupt ("send now"): a message sent while a turn runs can be held here (Hub.hold) instead of failing:
the Hub stops the turn through the adapter's cancel() at the right moment and sends the message when turn_end
arrives, whatever the agent. "now" stops at once; "steer" waits until no top-level tool call is running (a tool
waiting for an approval isn't). One message is held per session. Frames the Hub adds for it:
    {"type": "steer", "state": "waiting", "ref", "when": "steer"|"now", "text"}   held (again when promoted to "now")
    {"type": "steer", "state": "sent", "ref"}                                      the agent took it (after its busy frame)
    {"type": "steer", "state": "dropped", "ref"[, "error"]}                        it won't be sent (Stop drops it silently)
"""
import difflib
import secrets
import threading

from shiel.accounts import content_access
from shiel.chat import compaction
from shiel.code import code_rewind
from shiel.code import code_agents
from shiel.code import code_policy

EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")   # Shiel's thinking levels (adapters map them)
DEFAULT_PREFS = {"mode": "manual", "effort": "xhigh", "unfiltered": False}
CAP = 5000                 # stored frames per session
CHUNKS = ("message_chunk", "thought_chunk", "user_chunk", "sub_chunk")
DaemonDown = code_agents.AgentDown


class HoldRefused(RuntimeError):
    """A message can't be held now (the route answers 409 with this text)."""


def _diff(tool):
    """A unified diff of an edit request's changes (only the changed lines and a little context)."""
    out = []
    for c in tool.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "diff":
            old = str(c.get("oldText") or "").splitlines()
            new = str(c.get("newText") or "").splitlines()
            path = str(c.get("path") or "")
            out.extend(difflib.unified_diff(old, new, path, path, n=2, lineterm=""))
    text = "\n".join(out)
    return text[:60000] if text else None


def _ask_text(req):
    """What a permission request asks, in a line: an install, a command, or the tool's title."""
    questions = getattr(req.get("intent"), "questions", None)
    if questions:
        return f"Question: {questions[0]['question']}"[:200]
    if getattr(req.get("intent"), "ask", None):
        return str(req["intent"].title)[:200]
    if req.get("install"):
        return f"Wants to install {req['install']}"
    if req.get("command"):
        return f"Wants to run: {str(req['command'])[:200]}"
    intent = req.get("intent")
    return str(getattr(intent, "title", "") or "Wants your OK to continue")[:200]


def _answers(questions, raw):
    """One non-empty answer for each question asked, or ValueError (anything else sent is dropped)."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for q in questions:
        a = raw.get(q["question"])
        if not isinstance(a, str) or not a.strip():
            raise ValueError("Answer every question, or skip them.")
        out[q["question"]] = a.strip()[:4000]
    return out


class Session:
    def __init__(self, sid, project, agent="qwen", cap=CAP, cwd=None):
        self.id = sid
        self.epoch = secrets.token_hex(6)   # a new copy of the session starts a new numbering
        self.project = project        # the project the session is filed under (and who may see it)
        self.cwd = cwd                # where the agent works when that isn't the project (a worktree)
        self.agent = agent            # the adapter's name
        self.cap = cap
        self.frames = []
        self.n = 0
        self.pending = {}             # requestId -> {"intent", "install", "command"}
        self.answers = {}             # requestId -> who answered from the page
        self.session_allows = set()   # patterns the user allowed for this live session (code_policy.session_pattern)
        self.cond = threading.Condition()
        self.alive = True
        self.closed = False
        self.busy = False
        self.reported = ()            # the last state told to on_activity (() = nothing yet)
        self.seeding = False          # replaying history: no activity reports
        self.prefs = dict(DEFAULT_PREFS)
        self.applied = {}             # what the agent was last told (effort, model)
        self.attachments = {}         # attachmentId -> reference from the agent
        self.usage = {"prompt": 0, "cached": 0, "completion": 0, "calls": 0}   # tokens the agent reported
        self.usage_seen = False
        self.context = None           # {"used", "size"}: the model's context as the agent last reported it
        self.suggestion = None        # predicted next user prompt (when the agent emits one)
        self.compact_capture = None   # {"chunks": [...], "on_new": fn} while summarizing for compaction
        self.tools_running = set()    # ids of the top-level tool calls in progress (a steer waits for them)
        self.held = None              # the message held for the end of the turn: {"ref", "when", "text", "deliver", ...}

    @property
    def root(self):
        """The folder the agent works in, and the one its approvals are judged against."""
        return self.cwd or self.project

    # -- buffer
    def add(self, env):
        with self.cond:
            self.n += 1
            f = dict(env)
            f["n"] = self.n
            self.frames.append(f)
            if len(self.frames) > self.cap:
                self._compact()
            self.cond.notify_all()
            return f

    def _compact(self):
        """Merges runs of text chunks in the older half (sub_chunk frames only with the same parent); if still too
        long, drops the oldest frames.

        Parallel subagents interleave their sub_chunk frames, so a sub_chunk also merges with the nearest earlier
        sub_chunk of its parent when only other parents' sub_chunks lie between them. The earlier frame's text is
        moved into the later frame, which keeps its place and its number: frame numbers must stay ascending along the
        list, because the page keeps only the highest number it has seen (lastN) and drops anything at or below it
        (static/code.js), and a reader resumes with "numbers above N". Folding the later chunk into the earlier frame
        instead would give that frame the later number while the frames between keep theirs, and a page that had
        reached the earlier number would then skip them. As with adjacent chunks, a page that had received only the
        earlier chunk gets its words once more with the later one."""
        half = len(self.frames) // 2
        old, out = self.frames[:half], []
        for f in old:
            k = f.get("type")
            prev = out[-1] if out else None
            if k == "sub_chunk" and "file" not in f:
                j = len(out) - 1
                while j >= 0 and out[j].get("type") == "sub_chunk" and "file" not in out[j] \
                        and out[j].get("parent") != f.get("parent"):
                    j -= 1       # other parents' words in between
                if j >= 0 and j < len(out) - 1 and out[j].get("type") == "sub_chunk" and "file" not in out[j] \
                        and out[j].get("parent") == f.get("parent"):
                    merged = dict(f, text=str(out[j].get("text") or "") + str(f.get("text") or ""))
                    del out[j]
                    out.append(merged)
                    continue
            if (k in CHUNKS and prev is not None and prev.get("type") == k and "file" not in f and "file" not in prev
                    and f.get("parent") == prev.get("parent")):   # a subagent's words merge only with its own
                merged = dict(prev, text=str(prev.get("text") or "") + str(f.get("text") or ""))
                if f.get("pid") and not merged.get("pid"):
                    merged["pid"] = f["pid"]
                merged["n"] = f["n"]   # a reader that had reached f has everything in merged
                out[-1] = merged
            else:
                out.append(f)
        self.frames = out + self.frames[half:]
        if len(self.frames) > self.cap:
            keep = self.frames[len(self.frames) - (self.cap * 3 // 4):]
            marker = {"type": "history_trimmed", "n": keep[0]["n"] - 1}
            self.frames = [marker] + keep

    def last_reply(self, limit=400):
        """The text of the agent's messages since the last user message, for a notification."""
        with self.cond:
            frames = list(self.frames)
        out = []
        for f in reversed(frames):
            k = f.get("type")
            if k in ("user_chunk", "busy"):
                break
            if k == "message_chunk":
                out.append(f.get("text") or "")
        text = "".join(reversed(out)).strip()
        return text[-limit:] if len(text) > limit else text

    def since(self, n):
        """Frames with number > n (a merged frame counts as its last chunk's number)."""
        with self.cond:
            return [f for f in self.frames if f["n"] > n]

    def wait(self, n, timeout):
        with self.cond:
            if not self.frames or self.frames[-1]["n"] <= n:
                self.cond.wait(timeout)
        return self.since(n)


def _edited_since(s, pid):
    """The files the session's own file tools named from the user message pid on."""
    with s.cond:
        frames = list(s.frames)
    start = next((i for i, f in enumerate(frames) if f.get("type") == "user_chunk" and f.get("pid") == pid), None)
    out = []
    for f in frames[start:] if start is not None else []:
        t = f if f.get("type") == "tool" else f.get("tool") if f.get("type") == "permission" else None
        if not isinstance(t, dict):
            continue
        diffs = [c.get("path") for c in t.get("content") or [] if isinstance(c, dict) and c.get("type") == "diff"]
        if t.get("kind") in ("edit", "delete", "move") or diffs:
            places = [x.get("path") for x in t.get("locations") or [] if isinstance(x, dict)]
            out += [p for p in [t.get("path"), *places, *diffs] if isinstance(p, str) and p]
    return out


def clean_prefs(raw, base=None, ceiling=None, sandbox_off=True):
    """Valid session settings from a page's request, on top of base, the mode no higher than ceiling.

    sandbox_off False: the owner may not turn the sandbox off, so `sandbox: false` (asked now or already
    in base) comes out as True."""
    out = _renamed(dict(base or DEFAULT_PREFS))
    if isinstance(raw, dict):
        raw = _renamed(dict(raw))
        if raw.get("mode") in code_policy.SESSION_MODES:
            out["mode"] = raw["mode"]
        if raw.get("effort") in EFFORTS:
            out["effort"] = raw["effort"]
        if isinstance(raw.get("unfiltered"), bool):
            out["unfiltered"] = raw["unfiltered"]
        if isinstance(raw.get("restricted"), bool):
            out["restricted"] = raw["restricted"]
        if isinstance(raw.get("sandbox"), bool):
            out["sandbox"] = raw["sandbox"]
        if isinstance(raw.get("model"), str):
            m = raw["model"].strip()[:100]
            if m:
                out["model"] = m
            else:
                out.pop("model", None)
    if ceiling:
        out["mode"] = code_policy.clamp_mode(out.get("mode"), ceiling)
    if not sandbox_off and out.get("sandbox") is False:
        out["sandbox"] = True
    return out


def _renamed(prefs):
    """Prefs saved before the rename called the unfiltered switch "uncensored"."""
    if "uncensored" in prefs:
        prefs.setdefault("unfiltered", prefs.pop("uncensored"))
    return prefs


class MemoryPrefs:
    def __init__(self):
        self.d = {}

    def get(self, sid):
        return self.d.get(sid)

    def put(self, sid, prefs):
        self.d[sid] = dict(prefs)


class MemorySummaries:
    def __init__(self):
        self.d = {}

    def get(self, sid):
        return self.d.get(sid)

    def put(self, sid, summary):
        if summary is None:
            self.d.pop(sid, None)
        else:
            self.d[sid] = str(summary)


class Hub:
    """Live Code sessions of every agent: frames, approvals, settings and activity reports.

    agents: {name: adapter} (or one adapter); the first is the default for new sessions.
    agent_of: session id -> the agent recorded for it (None: the default).
    sandbox_off: session id -> whether its owner may turn the sandbox off (None: anyone may). Where it says
    no, a `sandbox: false` preference is stored and applied as true (open_new's own sandbox_off=False does
    the same for a session not yet on record).
    on_launch: (session, frame), called for every live start_session tool frame (code_subsessions), never for history."""

    def __init__(self, agents, on_install=None, prefs=None, models=None, on_activity=None, ceiling=None,
                 agent_of=None, cwd_of=None, prepare_cwd=None, summaries=None, unfiltered_of=None,
                 sandbox_off=None, on_launch=None, may_unfilter=None, rewind_copies=None):
        self.rewind_copies = rewind_copies   # () -> where Rewind saves copies first (None: code_rewind's default)
        self.may_unfilter = may_unfilter   # (session id, owner or None) -> may it use an adapter (None: anyone may)
        self.agents = dict(agents) if isinstance(agents, dict) else {agents.name: agents}
        self.default = next(iter(self.agents))
        self.agent_of = agent_of
        self.cwd_of = cwd_of             # session id -> the worktree folder it runs in (None: its project)
        self.prepare_cwd = prepare_cwd   # (adapter, folder): tells the agent about a worktree before it is used
        self.on_install = on_install
        self.on_activity = on_activity   # (session, state, detail): "running" | "waiting" | "done" | "error" | None
        self.ceiling = ceiling           # session id -> highest permission mode its owner may use (None: no cap)
        self.sandbox_off = sandbox_off   # session id -> may its owner turn the sandbox off (None: anyone may)
        self.on_launch = on_launch       # (session, tool frame): a live start_session launch (code_subsessions), never history
        self.prefs = prefs or MemoryPrefs()
        self.summaries = summaries or MemorySummaries()
        self.unfiltered_of = unfiltered_of   # model -> its "-unfiltered" name, or None when it has no adapters
        self.models = dict({"normal": "qwen4-35b-a3b", "unfiltered": "qwen4-35b-a3b-unfiltered"}, **(models or {}))
        self.sessions = {}
        self.lock = threading.Lock()
        self.opening = {}             # session id -> lock, so one open/load runs at a time

    def _content_prefs(self, sid, prefs, owner=None):
        """prefs as the session's owner may use them: without the permission, the switch off and no adapter name."""
        if prefs is None or self.may_unfilter is None or self.may_unfilter(sid, owner):
            return prefs
        out = dict(prefs, unfiltered=False)
        if content_access.unfiltered_name(out.get("model")):
            out["model"] = content_access.base_name(out["model"])
        return out

    # -- agents
    def adapter(self, name=None):
        a = self.agents.get(name or self.default)
        if a is None:
            raise RuntimeError(f"The agent {name!r} isn't set up here.")
        return a

    def adapter_for(self, sid):
        """The adapter a session runs on: its live copy's, else the one on record."""
        s = self.get(sid)
        return self.adapter(s.agent if s else (self.agent_of(sid) if self.agent_of else None))

    # -- sessions
    def _cap(self, sid):
        return self.ceiling(sid) if self.ceiling else None

    def _sandbox_ok(self, sid):
        return True if self.sandbox_off is None else bool(self.sandbox_off(sid))

    def open_new(self, project, prefs=None, ceiling=None, agent=None, owner=None, cwd=None, sandbox_off=None):
        """A new session; ceiling is its creator's highest permission mode (it has no owner on record yet),
        owner its creator's account (agents that run per user need it). cwd: the folder the agent works in
        when that isn't the project (a worktree); the session stays filed under project."""
        a = self.adapter(agent)
        if prefs and self.may_unfilter is not None and not self.may_unfilter(None, owner):
            prefs = self._content_prefs(None, prefs, owner)
        if cwd:
            if self.prepare_cwd:
                self.prepare_cwd(a, cwd)
            sid, _ = a.open(project, prefs, owner=owner, cwd=cwd) if owner is not None else a.open(project, prefs, cwd=cwd)
            got = project
        else:
            sid, got = a.open(project, prefs, owner=owner) if owner is not None else a.open(project, prefs)
        self.prefs.put(sid, clean_prefs(prefs, ceiling=ceiling,
                                        sandbox_off=self._sandbox_ok(sid) if sandbox_off is None else sandbox_off))
        return self._start(a, sid, got, ceiling=ceiling, cwd=cwd, owner=owner)

    def open(self, sid, project):
        """The bridge's Session for sid, loading it in its agent if it isn't live."""
        with self.lock:
            gate = self.opening.setdefault(sid, threading.Lock())
        with gate:
            with self.lock:
                s = self.sessions.get(sid)
            if s and s.alive and not s.closed:
                return s
            return self._load(sid, project)

    def _load(self, sid, project):
        a = self.adapter_for(sid)
        cwd = self.cwd_of(sid) if self.cwd_of else None
        if cwd:
            if self.prepare_cwd:
                self.prepare_cwd(a, cwd)
            history, _ = a.load(sid, cwd)
            return self._start(a, sid, project, history, cwd=cwd)
        history, cwd = a.load(sid, project)
        return self._start(a, sid, cwd, history)

    def _start(self, a, sid, project, history=(), ceiling=None, cwd=None, owner=None):
        s = Session(sid, project, a.name, cwd=cwd)
        # a mode saved before its owner's cap was lowered doesn't outlive the cap
        s.prefs = clean_prefs(self.prefs.get(sid), ceiling=ceiling or self._cap(sid),
                            sandbox_off=self._sandbox_ok(sid))
        s.prefs = self._content_prefs(sid, s.prefs, owner)
        with self.lock:
            old = self.sessions.get(sid)
        if old:
            old.closed = True        # its follower stops before this copy votes on anything
            with old.cond:
                old.cond.notify_all()
            # pages following the old copy keep their place: numbering continues, and
            # "reset" tells them to redraw from the history that follows
            s.n = old.n
            s.add({"type": "reset"})
        self._seed(s, history)
        with self.lock:
            self.sessions[sid] = s
        threading.Thread(target=self._follow, args=(s,), daemon=True, name=f"code-{sid[:8]}").start()
        try:
            self._apply(s)
        except (DaemonDown, RuntimeError):
            pass   # tried again before the next prompt
        return s

    def get(self, sid):
        with self.lock:
            return self.sessions.get(sid)

    def close_all(self):
        with self.lock:
            for s in self.sessions.values():
                s.closed = True
        for a in self.agents.values():
            if getattr(a, "shutdown", None):
                a.shutdown()       # agents with a process per session stop them all

    # -- settings
    def _apply(self, s):
        """Tells the agent the session's model, reasoning effort, and mode/restricted flags when they changed."""
        a = self.agents[s.agent]
        caps = a.capabilities
        s.prefs = self._content_prefs(s.id, s.prefs)   # the permission may have been taken away since
        if caps.get("models"):
            if caps.get("unfiltered", True) and s.prefs.get("unfiltered"):
                picked = s.prefs.get("model")
                model = (self.unfiltered_of(picked) or picked) if (picked and self.unfiltered_of) \
                    else self.models["unfiltered"]
            elif s.prefs.get("model"):
                model = s.prefs["model"]
            else:
                model = self.models["normal"]
            if s.applied.get("model") != model:
                a.set_model(s.id, model)
                s.applied["model"] = model
                s.applied.pop("effort", None)    # a model switch can reset the effort
        effort = s.prefs.get("effort")
        eff_opts = (caps.get("options") or {}).get("effort")
        if effort and eff_opts:
            if effort not in eff_opts:
                effort = "low" if effort == "none" and "low" in eff_opts else (
                    "xhigh" if effort == "max" and "xhigh" in eff_opts else eff_opts[-1])
            if s.applied.get("effort") != effort:
                a.set_option(s.id, "effort", effort)
                s.applied["effort"] = effort
        if caps.get("plan") and s.applied.get("mode") != s.prefs.get("mode"):
            a.set_option(s.id, "mode", s.prefs.get("mode"))
            s.applied["mode"] = s.prefs.get("mode")
        if caps.get("restricted") and s.applied.get("restricted") != bool(s.prefs.get("restricted")):
            a.set_option(s.id, "restricted", bool(s.prefs.get("restricted")))
            s.applied["restricted"] = bool(s.prefs.get("restricted"))

        if caps.get("sandbox") and s.applied.get("sandbox") != s.prefs.get("sandbox", True):
            a.set_option(s.id, "sandbox", s.prefs.get("sandbox", True))
            s.applied["sandbox"] = s.prefs.get("sandbox", True)

    def set_prefs(self, sid, raw):
        """Changes a session's permission mode, effort or unfiltered switch. Requests already
        waiting that the new mode allows go ahead now."""
        s = self.get(sid)
        prefs = clean_prefs(raw, (s.prefs if s else self.prefs.get(sid)) or DEFAULT_PREFS, self._cap(sid),
                            self._sandbox_ok(sid))
        prefs = self._content_prefs(sid, prefs)
        self.prefs.put(sid, prefs)
        if not s:
            return prefs
        s.prefs = prefs
        s.add({"type": "prefs", "prefs": prefs})
        with s.cond:
            waiting = list(s.pending.items())
        for rid, req in waiting:
            by_mode = code_policy.decide(req.get("intent"), s.root, prefs["mode"])
            if not by_mode and not self._session_ok(s, req.get("intent"), prefs["mode"]):
                continue
            with s.cond:
                if s.pending.pop(rid, None) is None:
                    continue          # answered meanwhile
            if not self._vote(s, rid, True):
                with s.cond:
                    s.pending[rid] = req
                continue
            s.add({"type": "auto_approved", "rid": rid, "mode": prefs["mode"] if by_mode else "session"})
            if req.get("install"):
                self._log_install(s, req.get("command"), req["install"], "allowed")
        if waiting:
            self._settled(s)
        self._apply(s)
        return prefs

    def attach(self, sid, data, ctype, name):
        """Stores a file with the agent for the session's next prompt. Returns its reference."""
        s = self.get(sid)
        if not s:
            raise RuntimeError("This session isn't open.")
        ref = self.agents[s.agent].attach(sid, data, ctype, name)
        with s.cond:
            s.attachments[ref["attachmentId"]] = ref
        return dict(ref, name=name)

    # -- actions
    def prompt(self, sid, text, attachments=(), display_text=None):
        s = self.get(sid)
        if s:
            self._apply(s)
        a = self.adapter_for(sid)
        pending_summary = self.summaries.get(sid)
        if pending_summary:
            self.summaries.put(sid, None)
            preface = compaction.PREFACE.format(summary=pending_summary)
            if text:
                if display_text is None:
                    display_text = text
                text = preface + "\n\n" + text
            else:
                text = preface
        blocks = []
        if text:
            blk = {"type": "text", "text": text}
            if display_text is not None and display_text != text and a.name != "qwen":
                blk["display_text"] = display_text
            blocks.append(blk)
        for aid in attachments or ():
            ref = s.attachments.get(aid) if s else None
            if not ref:
                raise RuntimeError("An attachment wasn't uploaded. Attach it again.")
            blocks.append(ref)
        if not blocks:
            raise RuntimeError("Write a message first.")
        r = a.prompt(sid, blocks)
        if s:
            s.busy = True
            s.add({"type": "busy", "busy": True})
            self._report(s, "running")
        return r or {}

    def compact(self, sid, focus="", display_text="/compact", on_new=None):
        """Compacts a Code session: uses the adapter's native compact() if it has one, else summarizes
        and opens a fresh continuation session seeded with the summary."""
        s = self.get(sid)
        if s and (s.busy or s.pending or s.held):
            raise RuntimeError("Wait for the reply to finish, or stop it, then try again.")
        a = self.adapter_for(sid)
        if callable(getattr(a, "compact", None)):
            if s:
                self._apply(s)
            r = a.compact(sid, focus, display_text=display_text) or {}
            if s and not r.get("empty"):
                s.busy = True
                s.add({"type": "busy", "busy": True})
                self._report(s, "running")
            return r
        has_history = any(f.get("type") in ("message_chunk", "tool") for f in s.frames) if s else True
        if not has_history:
            if display_text:
                s.add({"type": "user_chunk", "text": display_text})
            s.add({"type": "notice", "text": "Nothing to compact yet."})
            s.add({"type": "turn_end", "reason": "complete"})
            return {"empty": True}
        if s:
            self._apply(s)
            if display_text:
                s.add({"type": "user_chunk", "text": display_text})
            s.compact_capture = {"chunks": [], "on_new": on_new}
        r = a.prompt(sid, [{"type": "text", "text": compaction.code_prompt(focus)}])
        if s:
            s.busy = True
            s.add({"type": "busy", "busy": True})
            self._report(s, "running")
        return r or {}

    def _finish_compact_handoff(self, s, summary, turn_end, on_new):
        try:
            new_s = on_new(s, summary) if on_new else self.open_new(s.project, dict(s.prefs, sandbox=True), cwd=s.cwd)
            self.summaries.put(new_s.id, summary)
            new_s.add({"type": "notice", "text": "Continued from compacted session."})
            s.busy = False
            s.add({"type": "notice", "text": "Compacted earlier conversation into a new session."})
            s.add({"type": "compacted", "sid": new_s.id})
            s.add(turn_end)
            self._report(s, "done", {"text": "Compacted into a new session."})
        except Exception as e:  # noqa: BLE001
            s.busy = False
            s.add({"type": "notice", "text": f"Couldn't start compacted session: {e}"})
            s.add(turn_end)
            self._report(s, "error", {"text": str(e)})

    # -- rewind and fork
    def _can(self, sid, what):
        a = self.adapter_for(sid)
        if not a.capabilities.get(what):
            raise RuntimeError(f"{getattr(a, 'label', 'This agent')} can't {what} a session.")
        return a

    def _idle(self, sid):
        s = self.get(sid)
        if s and (s.busy or s.pending or s.held):
            raise RuntimeError("Wait for the reply to finish, or stop it, then try again.")

    def rewind_points(self, sid):
        """Where a session can be wound back to: [{"pid", "files", "insertions", "deletions"}], oldest first."""
        return self._can(sid, "rewind").rewind_points(sid)

    def rewind(self, sid, pid, files=True):
        """Drops the user message pid and everything after it, and (files) puts back what the work after it
        changed. The page then gets a reset and the history that is left, from the agent's own stream."""
        a = self._can(sid, "rewind")
        self._idle(sid)
        copies = None
        if files:
            # copied before anything is touched; code_rewind raises (and nothing changes) when it can't
            s = self.get(sid)
            paths = list(a.rewind_paths(sid, pid)) if hasattr(a, "rewind_paths") else []
            if s:
                paths += _edited_since(s, pid)
                root = self.rewind_copies() if self.rewind_copies else code_rewind.root_dir()
                copies = code_rewind.save(root, sid, s.root, paths)
        result = a.rewind(sid, pid, bool(files))
        if copies:
            folder, n = copies.finish()
            if folder:
                result = dict(result, copies=code_rewind.shown(folder), copied=n)
        return result

    def fork(self, sid, project, at):
        """A new session holding the conversation up to the turn named at (a turn_end frame's "branch"), with
        the same settings. Returns its id; the caller records who owns it, then opens it."""
        a = self._can(sid, "fork")
        s = self.get(sid)
        new = a.fork(sid, project, at)
        # the same settings, except the sandbox: every new session starts with it on
        self.prefs.put(new, dict((s.prefs if s else self.prefs.get(sid)) or DEFAULT_PREFS, sandbox=True))
        return new

    def delete(self, sid, project):
        """Ends the session if it is live, then deletes its history in its project. A session
        that was never saved (no message yet) has nothing to delete and counts as deleted."""
        a = self.adapter_for(sid)
        with self.lock:
            s = self.sessions.pop(sid, None)
        if s:
            s.closed = True
            with s.cond:
                s.held = None         # discarded with the session
                s.cond.notify_all()
        cwd = (s.cwd if s else None) or (self.cwd_of(sid) if self.cwd_of else None)
        return a.delete(sid, cwd or project)

    def cancel(self, sid):
        """The user's Stop: drops a held message (silently), then stops the turn."""
        s = self.get(sid)
        dropped = None
        if s:
            with s.cond:
                h = s.held
                if h and h["delivering"]:
                    h["stop"] = True     # already on its way: stopped once it has started
                elif h:
                    s.held, dropped = None, h
            if dropped:
                s.add({"type": "steer", "state": "dropped", "ref": dropped["ref"]})
        return self.adapter_for(sid).cancel(sid)

    # -- steer / interrupt: a message held for the end of the turn
    def hold(self, sid, deliver, when, ref, text=""):
        """Sends a message at the turn's end. deliver() does the sending (and returns its response); it is called now
        when the session is idle, else on a daemon thread once turn_end arrives. when: "now" stops the turn at once,
        "steer" once no top-level tool call is running. Returns deliver()'s result, or {"held": when}.
        Raises HoldRefused when another message waits or a compaction is summarizing."""
        s = self.get(sid)
        if s is None:
            return deliver()
        frame = None
        with s.cond:
            h = s.held
            if s.compact_capture is not None:
                raise HoldRefused("Wait for compacting to finish.")
            if h is not None:
                if h["ref"] != ref:
                    raise HoldRefused("Another message is already waiting to be sent.")
                if when == "now" and h["when"] != "now" and not h["delivering"]:
                    h["when"] = "now"
                    frame = {"type": "steer", "state": "waiting", "ref": ref, "when": "now", "text": h["text"]}
                else:
                    return {"held": h["when"]}
            elif not s.busy:
                h = None
            else:
                h = s.held = {"ref": ref, "when": when, "text": str(text or "")[:300], "deliver": deliver,
                              "cancelling": False, "delivering": False, "stop": False}
                frame = {"type": "steer", "state": "waiting", "ref": ref, "when": when, "text": h["text"]}
            if frame:
                s.add(frame)         # under the lock (reentrant), so a turn ending now can't put "sent" ahead of it
        if h is None:
            return deliver()
        self._steer_check(s)
        return {"held": h["when"]}

    @staticmethod
    def _running(s):
        """Top-level tool calls running now: in progress and not waiting for an approval. Call with s.cond held."""
        waiting = {v.get("tool") for v in s.pending.values()}
        return s.tools_running - waiting

    def _steer_check(self, s):
        """Stops the turn for a held message once it may be stopped: at once for "now", else when no tool runs.
        The adapter's cancel() runs outside any lock, once per held message."""
        with s.cond:
            h = s.held
            if not h or h["delivering"] or h["cancelling"] or not s.busy:
                return
            if h["when"] != "now" and self._running(s):
                return
            h["cancelling"] = True
        try:
            self.agents[s.agent].cancel(s.id)
        except Exception as e:  # noqa: BLE001
            self._drop_held(s, h, str(e) or "Couldn't stop the reply.")

    def _drop_held(self, s, h, error=None):
        with s.cond:
            if s.held is h:
                s.held = None
        s.add(dict({"type": "steer", "state": "dropped", "ref": h["ref"]}, **({"error": error} if error else {})))

    def _deliver_held(self, s, h, end):
        """Sends the held message (a daemon thread, started by the turn_end that freed it)."""
        error = None
        try:
            with s.cond:
                stopped = h["stop"]
            if stopped:
                self._drop_held(s, h)
                self._report_end(s, end)
                return
            h["deliver"]()
        except Exception as e:  # noqa: BLE001
            error = str(e) or "Couldn't send the message."
        if error is not None:
            self._drop_held(s, h, error)
            self._report_end(s, end)
            return
        with s.cond:
            if s.held is h:
                s.held = None
            stop = h["stop"]
        s.add({"type": "steer", "state": "sent", "ref": h["ref"]})
        if stop:                       # Stop was pressed while it was being sent
            try:
                self.agents[s.agent].cancel(s.id)
            except Exception:  # noqa: BLE001
                pass

    def _report_end(self, s, f):
        if f.get("reason") == "complete":
            self._report(s, "done", {"text": s.last_reply()})
        elif f.get("reason") == "error":
            err = f.get("error")
            self._report(s, "error", {"text": f"Stopped with an error: {err}" if err else "Stopped with an error."})
        else:
            self._report(s, None)

    def cancel_agent(self, sid, tool_id):
        """Stops one subagent (the tool call that started it), if its agent can."""
        stop = getattr(self.adapter_for(sid), "cancel_agent", None)
        return bool(stop and stop(sid, tool_id))

    def schedules(self, sid):
        """Prompts the agent scheduled for itself, if it can say."""
        try:
            f = getattr(self.adapter_for(sid), "schedules", None)
            return f(sid) if f else []
        except Exception:  # noqa: BLE001  (a busy or older agent must not break the side panel)
            return []

    def stop_task(self, sid, task_id):
        """Stops one background task, if its agent can."""
        stop = getattr(self.adapter_for(sid), "stop_task", None)
        return bool(stop and stop(sid, task_id))

    def tasks(self, sid):
        """Processes still running for a session, if its agent can say. Never fails the caller."""
        try:
            f = getattr(self.adapter_for(sid), "tasks", None)
            return f(sid) if f else []
        except Exception:  # noqa: BLE001  (a busy or older agent must not break the side panel)
            return []

    def _session_ok(self, s, intent, mode):
        """True when the user allowed a request like this one for the rest of the session."""
        if not s.session_allows or not isinstance(intent, code_policy.Intent):
            return False
        intent.guarded = code_policy.guarded_write(intent, s.root)
        with s.cond:
            allowed = set(s.session_allows)
        return code_policy.session_allows(intent, s.root, mode, allowed)

    def _approve_waiting(self, s):
        """Requests already waiting that a newly allowed session pattern covers go ahead now."""
        with s.cond:
            waiting = [(k, v) for k, v in s.pending.items() if k not in s.answers]   # answered ones await "resolved"
        for rid, req in waiting:
            if req.get("install") or not self._session_ok(s, req.get("intent"), s.prefs.get("mode")):
                continue
            with s.cond:
                if s.pending.pop(rid, None) is None:
                    continue          # answered meanwhile
            if not self._vote(s, rid, True):
                with s.cond:
                    s.pending[rid] = req
                continue
            s.add({"type": "auto_approved", "rid": rid, "mode": "session"})
        if waiting:
            self._settled(s)

    def answer(self, sid, rid, allow, who, answers=None, reply=None, scope=None):
        """Allow or reject a waiting request. A question is allowed only with its answers; reply is what
        else the user said (a plan's next mode or what to change, a form's fields). scope "session" with an
        allow also remembers the request's server-derived pattern (code_policy.session_pattern) so matching
        later requests in this live session go ahead; a request that has none raises ValueError."""
        s = self.get(sid)
        if not s:
            return False
        with s.cond:
            req = s.pending.get(rid)
        if not req:
            return False
        pattern = None
        if scope == "session" and allow:
            req["intent"].guarded = code_policy.guarded_write(req["intent"], s.root)
            pattern = code_policy.session_pattern(req["intent"], s.root)
            if pattern is None:
                raise ValueError("This request can't be allowed for the whole session. Allow it once instead.")
        questions = req["intent"].questions
        answers = _answers(questions, answers) if allow and questions else None
        reply = dict(reply) if isinstance(reply, dict) and req["intent"].ask else None
        next_mode = None
        if req["intent"].ask == "plan" and allow:
            # the page picks how to carry the plan out; never above the account's highest mode
            wanted = (reply or {}).get("mode")
            next_mode = code_policy.clamp_mode(wanted if wanted in ("manual", "auto") else "manual", self._cap(sid) or "full")
            reply = {"mode": next_mode}
        if not self._vote(s, rid, allow, answers, reply):
            return False
        if next_mode:
            self.set_prefs(sid, {"mode": next_mode})
        with s.cond:
            s.answers[rid] = who
            if pattern:
                s.session_allows.add(pattern)
        s.add(dict({"type": "answered", "rid": rid, "allow": bool(allow), "by": who}, **({"scope": "session"} if pattern else {})))
        if pattern:
            self._approve_waiting(s)
        self._settled(s, rid)
        return True

    def _vote(self, s, rid, allow, answers=None, reply=None):
        extra = {}                   # only adapters whose agent asks for more than a yes or no take these
        if answers:
            extra["answers"] = answers
        if reply:
            extra["reply"] = reply
        return self.agents[s.agent].answer(s.id, rid, bool(allow), **extra)

    def _log_install(self, s, command, target, outcome):
        if self.on_install:
            try:
                self.on_install(s.id, command, target, outcome)
            except Exception:  # noqa: BLE001  (a logging failure must not stop approvals)
                pass

    def _settled(self, s, rid=None):
        """A request was answered (rid, if it may still be listed as pending): once nothing else
        waits, the session is working again."""
        with s.cond:
            left = any(k != rid for k in s.pending)
        if not left:
            self._report(s, "running" if s.busy else None)

    def _report(self, s, state, detail=None):
        if state in ("running", None) and s.reported == state:
            return        # nothing new (an answer and its confirmation both say "working again")
        if self.on_activity and not s.seeding:
            s.reported = state
            try:
                self.on_activity(s, state, detail)
            except Exception:  # noqa: BLE001  (notifications must never stop approvals)
                pass

    def _seed(self, s, history):
        """Replays a loaded session's history. Requests already answered are shown, not voted on."""
        s.seeding = True
        try:
            for f in history:
                self._take(s, f)
        finally:
            s.seeding = False
        with s.cond:
            waiting = list(s.pending.values())
        if waiting:       # still waiting for an answer after a restart, so its turn is running
            s.busy = True
            self._report(s, "waiting", {"text": _ask_text(waiting[-1])})

    # -- event stream
    def _follow(self, s):
        events = self.agents[s.agent].events(s.id, lambda: s.closed)
        try:
            for f in events:
                if s.closed:
                    return
                try:
                    self._take(s, f)
                except Exception:  # noqa: BLE001  (an odd frame must not stop approvals for the session)
                    s.add({"type": "bad_frame"})
                if not s.alive:
                    return
        finally:
            events.close()

    def _permission_frame(self, s, f, intent):
        intent.guarded = code_policy.guarded_write(intent, s.root)
        extra = {"questions": intent.questions} if intent.questions else {}
        return dict(f, intent=intent.as_dict(), **extra)

    @staticmethod
    def _take_usage(s, f):
        def n(k):
            v = f.get(k)
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
        with s.cond:
            if f.get("type") == "usage":
                for k in ("prompt", "cached", "completion", "calls"):
                    s.usage[k] += n(k)
                cost = f.get("cost_usd")
                if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                    s.usage["cost_usd"] = round(float(cost), 6)
                s.usage_seen = True
            elif n("size") > 0:
                s.context = {"used": n("used"), "size": n("size")}

    def _take(self, s, f):
        """One Shiel frame from the session's agent: approvals, state and activity, then stored."""
        t = f.get("type")
        if t in ("usage", "context"):
            self._take_usage(s, f)      # numbers for the session panel: not a frame, never stored or shown
            return
        if s.compact_capture is not None and not s.seeding:
            if t in ("user_chunk", "thought_chunk"):
                return
            if t == "message_chunk":
                s.compact_capture["chunks"].append(f.get("text") or "")
                return
            if t == "turn_end":
                cap = s.compact_capture
                s.compact_capture = None
                reason = f.get("reason")
                if reason in ("cancelled", "error"):
                    s.busy = False
                    msg = "Compaction cancelled." if reason == "cancelled" else (f.get("error") or "Couldn't compact earlier conversation.")
                    s.add({"type": "notice", "text": msg})
                    s.add(f)
                    self._report(s, "error" if reason == "error" else None, {"text": msg} if reason == "error" else None)
                    return
                summary = compaction.extract("".join(cap["chunks"]))
                if not summary:
                    s.busy = False
                    s.add({"type": "notice", "text": "Couldn't compact earlier conversation; continuing with full history."})
                    s.add(f)
                    self._report(s, "done", {"text": "Couldn't compact earlier conversation."})
                    return
                threading.Thread(target=self._finish_compact_handoff,
                                 args=(s, summary, f, cap["on_new"]),
                                 daemon=True, name=f"code-compact-{s.id[:8]}").start()
                return
        if t == "tool" and not f.get("parent") and not s.seeding:
            tid, status = f.get("id"), f.get("status")
            if tid and isinstance(status, str) and status and status != "pending":
                with s.cond:
                    (s.tools_running.add if status == "in_progress" else s.tools_running.discard)(tid)
        if t == "mode":                # the agent entered or left plan mode by itself
            prefs = clean_prefs({"mode": f.get("mode")}, s.prefs, self._cap(s.id), self._sandbox_ok(s.id))
            if prefs != s.prefs:
                s.prefs = prefs
                self.prefs.put(s.id, prefs)
                s.add({"type": "prefs", "prefs": prefs})
            s.applied["mode"] = prefs["mode"]
            return
        if t == "suggestion":
            s.suggestion = f.get("text") or None
            s.add(f)
            return
        if t == "permission":
            rid = f.get("rid")
            intent = f.get("intent") if isinstance(f.get("intent"), code_policy.Intent) else code_policy.Intent()
            mode = s.prefs.get("mode")
            if f.get("settled"):          # history: answered already, so shown, never voted on
                s.add(self._permission_frame(s, f, intent))
                if code_policy.decide(intent, s.root, mode):
                    s.add({"type": "auto_approved", "rid": rid})
                return
            by_mode = code_policy.decide(intent, s.root, mode)
            if rid and (by_mode or self._session_ok(s, intent, mode)) and self._vote(s, rid, True):
                s.add(self._permission_frame(s, f, intent))
                s.add({"type": "auto_approved", "rid": rid, "mode": mode if by_mode else "session"})
                if intent.install:        # full access installs still go in the install log
                    self._log_install(s, intent.command, intent.install, "allowed")
                return
            frame = self._permission_frame(s, f, intent)
            if intent.install:
                frame["install"] = intent.install
            if intent.trust:
                frame["trust"] = True
            diff = _diff(f.get("tool") or {})
            if diff:
                frame["diff"] = diff
            label = code_policy.session_label(code_policy.session_pattern(intent, s.root))
            if label:
                frame["allow_session_label"] = label
            with s.cond:
                s.pending[rid] = {"intent": intent, "install": intent.install, "command": intent.command,
                                  "tool": (f.get("tool") or {}).get("id") if isinstance(f.get("tool"), dict) else None}
            s.busy = True     # requests only come in a turn (and a session picked up mid-turn didn't see it start)
            s.add(frame)
            self._report(s, "waiting", {"text": _ask_text(s.pending[rid])})
            self._steer_check(s)      # a tool waiting for an answer isn't running any more
            return
        if t == "rewound":
            # the session was wound back: pages redraw from the history that follows
            with s.cond:
                s.frames = []
                s.pending.clear()
                s.session_allows.clear()
                s.tools_running.clear()
            s.add({"type": "reset"})
            return
        if t == "resolved":
            with s.cond:
                req = s.pending.pop(f.get("rid"), None)
            # also when it was taken off the list already (a mode change approved it)
            self._settled(s)
            if req and req.get("install"):
                self._log_install(s, req.get("command"), req["install"], "allowed" if f.get("allowed") else "rejected")
        elif t == "session_end":
            s.alive = False
            with s.cond:
                s.session_allows.clear()
                s.tools_running.clear()
                h = s.held
                if h and h["delivering"]:
                    h = None
                elif h:
                    s.held = None
            if h:
                s.add({"type": "steer", "state": "dropped", "ref": h["ref"],
                       "error": "The session ended before your message could be sent."})
            self._report(s, None)
        elif t == "turn_end":
            s.busy = False
            with s.cond:
                s.tools_running.clear()
                h = s.held
                if h and not h["delivering"]:
                    h["delivering"] = True
                else:
                    h = None
            s.add(f)
            if h:       # the message goes on a thread of its own, never the follower's; no "finished" report between
                threading.Thread(target=self._deliver_held, args=(s, h, f), daemon=True,
                                 name=f"code-steer-{s.id[:8]}").start()
            else:
                self._report_end(s, f)
            return
        elif t == "turn_start":
            s.busy = True
            with s.cond:
                s.tools_running.clear()
            s.suggestion = None
            self._report(s, "running")
        elif t == "tool" and f.get("name") == "start_session" and self.on_launch and not s.seeding:
            try:
                self.on_launch(s, f)
            except Exception:  # noqa: BLE001  (following a launch must never stop the session's frames)
                pass
        s.add(f)
        if t in ("tool", "resolved"):
            self._steer_check(s)
