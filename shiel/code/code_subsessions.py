"""Sub-sessions: a Code agent starts a real session of its own, listed under the one that started it
(docs/superpowers/specs/2026-12-20-code-subsessions-design.md). A subagent lives inside one turn and only reports
back; a sub-session is a session the user can open, steer, stop and keep.

One tool, `start_session` (TOOL_NAME), for every agent that can have it:
  title    short name for the sidebar (required; one line, at most TITLE_CHARS characters)
  prompt   the sub-session's first message (required; at most PROMPT_CHARS)
  context  "fresh" (default) | "fork": a copy of this conversation up to its last finished reply
  wait     false (default): return at once | true: return the sub-session's first reply when its turn ends
Shiel Code has it as a built-in tool (code_native), Claude Code through an in-process MCP server named SERVER_NAME on
its control channel (code_claude; mcp_handle answers the JSON-RPC), and Qwen Code's own `create_sub_session` is read as
the same thing (code_agents). An ACP agent does not have it.

The tool's result starts with the line "Started sub-session <id>" (session_id_from reads the id from that line only),
then either what it is doing or, with wait, its reply. A refusal comes back as an error whose text says why.

Rules (checked in start(), not by the agent's own code):
  - one level: a session that was started this way can't start another;
  - at most MAX_RUNNING sub-sessions of one parent working at once and MAX_TOTAL in all; the check and the
    reservation are one step per parent (parallel calls can't pass them), and a sub-session still being created counts;
  - plan mode refuses (the adapters refuse earlier, before any permission prompt);
  - the sub-session has the parent's owner, agent, folder and settings, each still capped by the owner's limits
    (Host.create); nothing in the arguments can change that;
  - a wait ends with the sub-session's first turn that ends after the prompt was sent (a fork's copied history has
    turn_end frames of its own, which don't count), after WAIT_SECONDS ("still running"), or when `stopped()` says the
    parent's turn was stopped (the sub-session itself keeps going);
  - if the first prompt can't be sent the new session is deleted again (Host.discard) and the tool says why.

Frames (every agent): the launch is a tool frame {"name": "start_session", "description": <title>,
"session": {"title", "context"}, "detail": <the prompt>}; the finished frame adds session.id. When the session exists
the parent's page gets {"type": "child", "id", "title", "context"} (live only).

Host: everything this module needs from Code mode (codemode builds one; tests may pass their own):
  parent_of(sid) -> id | None        children(sid) -> [ids]          session(sid) -> code_bridge.Session | None
  mode(sid) -> permission mode       create(parent, title, branch) -> child id (branch None: a fresh conversation;
  else the turn_end "branch" to fork at); raises Refused with a message for the person            discard(child)
  announce(parent, frame)            send(child, text)
Standard library only.
"""
import re
import threading
import time

SERVER_NAME = "shiel_sessions"
TOOL_NAME = "start_session"
INTENT = "session"            # Intent.subagent of a launch: code_policy asks the user, except in full access
MAX_RUNNING = 3
MAX_TOTAL = 20
WAIT_SECONDS = 30 * 60
TITLE_CHARS = 80
PROMPT_CHARS = 20000          # all of it is shown on the approval card, so nobody approves words they can't see
REPLY_CHARS = 24000
DETAIL_CHARS = PROMPT_CHARS
CONTEXTS = ("fresh", "fork")

DESCRIPTION = (
    "Start a separate session in this project that the user can open, steer and keep. It is a real session of its "
    "own, listed under this one, not a helper inside this turn. Use a subagent for work whose result you need now "
    "to carry on; use this for separate work the user will want to open and follow (a larger change in another "
    "area, a long investigation, a second approach to try). It works in the same folder at the same time, so give "
    "it its own files and don't start work that touches the files you are editing. It can't see this conversation "
    "unless context is \"fork\", and a fork holds the conversation only up to your last finished reply, not the "
    "turn that is running now: put anything it needs from this turn in `prompt`. A sub-session can't start "
    "another. Set `wait` to true only when you need its first reply before going on; otherwise it runs on its own "
    "and you carry on.")

PARAMETERS = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short name for the session list (a few words)."},
        "prompt": {"type": "string", "description": "The session's first message: the whole task, what to avoid touching, how to check the result."},
        "context": {"type": "string", "enum": list(CONTEXTS),
                    "description": "fresh (default): an empty conversation. fork: a copy of this conversation up to your last finished reply."},
        "wait": {"type": "boolean", "description": "false (default): return at once. true: return its first reply when it finishes."},
    },
    "required": ["title", "prompt"],
}

TOOL = {"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": PARAMETERS}

ONE_LEVEL = "A sub-session can't start another sub-session. Do the work in this session, or tell the user what to start."
PLAN_MODE = "Starting a session isn't allowed in plan mode. Finish the plan, then start it once the plan is approved."
NO_FORK_POINT = ("There is no finished reply to fork from yet, so context \"fork\" can't be used. Use context "
                 "\"fresh\" and put what it needs in `prompt`.")
STOPPED = "Stopped waiting: this turn was stopped. The sub-session keeps running; the user can open it."


class Refused(Exception):
    """A reason for the person (and the agent), not a failure of the code."""


# ---------------------------------------------------------------- arguments and frames
def _line(v, limit):
    return " ".join(str(v or "").split())[:limit]


def validate(args):
    """(clean, None) for good arguments, else (None, why): clean is {"title", "prompt", "context", "wait"}."""
    if not isinstance(args, dict):
        return None, "start_session needs arguments: title and prompt."
    title = _line(args.get("title"), TITLE_CHARS) if isinstance(args.get("title"), str) else ""
    if not title:
        return None, "start_session needs a non-empty `title`: a short name for the session list."
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None, "start_session needs a non-empty `prompt`: the new session's first message."
    if len(prompt) > PROMPT_CHARS:
        return None, f"`prompt` is longer than {PROMPT_CHARS} characters. Write the task shorter, or point at a file."
    context = args.get("context")
    if context is None:
        context = "fresh"
    if context not in CONTEXTS:
        return None, "`context` must be \"fresh\" or \"fork\"."
    wait = args.get("wait")
    if wait is None:
        wait = False
    if not isinstance(wait, bool):
        return None, "`wait` must be true or false."
    return {"title": title, "prompt": prompt, "context": context, "wait": wait}, None


def is_session_tool(name):
    """True for start_session however an agent prefixes it (mcp__shiel_sessions__start_session, ...)."""
    n = str(name or "")
    return n == TOOL_NAME or n in (f"mcp__{SERVER_NAME}__{TOOL_NAME}", f"{SERVER_NAME}__{TOOL_NAME}",
                                   f"{SERVER_NAME}/{TOOL_NAME}", f"{SERVER_NAME}.{TOOL_NAME}")


def frame_fields(args):
    """What a launch's tool frame carries beyond the usual (lenient: the call may still be streaming in)."""
    args = args if isinstance(args, dict) else {}
    title = _line(args.get("title"), TITLE_CHARS)
    out = {"session": {"title": title, "context": "fork" if args.get("context") == "fork" else "fresh"}}
    if title:
        out["description"] = title
    prompt = args.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        text = prompt.strip()
        cut = len(text) - DETAIL_CHARS      # only Qwen Code's own tool takes more: say so, never cut silently
        out["detail"] = text if cut <= 0 else f"{text[:DETAIL_CHARS]}\n\n[{cut} more characters not shown]"
    return out


def intent_title(args):
    title = _line((args or {}).get("title"), TITLE_CHARS)
    return f"Start a session: {title}" if title else "Start a session"


_FIRST_LINE = re.compile(r"Started sub-session ([A-Za-z0-9_-]{8,80})(?=\s|$)")


def session_id_from(text):
    """The sub-session id in a start_session result: read from its FIRST line only, which must begin
    "Started sub-session <id>" (the rest of the text is the sub-session's own words and may say anything)."""
    first = str(text or "").split("\n", 1)[0]
    m = _FIRST_LINE.match(first)
    return m.group(1) if m else None


_QWEN_RESULT = re.compile(r"Sub-session \[[^\]]*\]\(qwen-session://([A-Za-z0-9_-]{8,80})[)\s/?#]")


def qwen_session_id(text):
    """The id in Qwen Code's create_sub_session result, "Sub-session [abcd1234](qwen-session://<full id>...)": read
    from the start of the text only."""
    m = _QWEN_RESULT.match(str(text or ""))
    return m.group(1) if m else None


def last_branch(s):
    """The turn_end "branch" of the newest finished reply in a live bridge session, or None."""
    if s is None:
        return None
    with s.cond:
        frames = list(s.frames)
    for f in reversed(frames):
        if f.get("type") == "turn_end" and isinstance(f.get("branch"), str) and f["branch"]:
            return f["branch"]
    return None


# ---------------------------------------------------------------- limits
_lock = threading.Lock()
_gates = {}        # parent id -> Lock: its limit check and reservation are one step
_starting = {}     # parent id -> {token: child id or None}: sub-sessions being created or getting their first prompt


def reset():
    """Forgets every reservation (tests, and when Code mode is configured again)."""
    with _lock:
        _gates.clear()
        _starting.clear()


def _gate(parent):
    with _lock:
        return _gates.setdefault(parent, threading.Lock())


def _reserve(parent, host):
    """(token, None) after counting this one in, else (None, why not)."""
    with _gate(parent):
        kids = set(host.children(parent))
        with _lock:
            held = _starting.setdefault(parent, {})
            mine = {c for c in held.values() if c}
            unborn = sum(1 for c in held.values() if not c)
            everyone = kids | mine
            total = len(everyone) + unborn
            running = unborn + sum(1 for c in everyone if c in mine or host.busy(c))
            if total >= MAX_TOTAL:
                return None, (f"This session has already started {MAX_TOTAL} sub-sessions, the most it can. "
                              "Reuse one of them, or ask the user to start another.")
            if running >= MAX_RUNNING:
                return None, (f"{MAX_RUNNING} sub-sessions of this session are still running, the most at once. "
                              "Let one finish first, or carry on in this session.")
            token = object()
            held[token] = None
            return token, None


def _bind(parent, token, child):
    with _lock:
        held = _starting.get(parent)
        if held is not None and token in held:
            held[token] = child


def _release(parent, token):
    with _lock:
        held = _starting.get(parent)
        if held is not None:
            held.pop(token, None)
            if not held:
                _starting.pop(parent, None)


# ---------------------------------------------------------------- start
def _why(e):
    return str(e).strip() or e.__class__.__name__


def start(parent, args, stopped, host):
    """Starts a sub-session of `parent` (a session id). stopped() -> True once the parent's turn was stopped.
    Returns (ok, text): text is the tool's result."""
    clean, bad = validate(args)
    if bad:
        return False, bad
    if host.parent_of(parent):
        return False, ONE_LEVEL
    if host.mode(parent) == "plan":
        return False, PLAN_MODE
    branch = None
    if clean["context"] == "fork":
        branch = last_branch(host.session(parent))
        if not branch:
            return False, NO_FORK_POINT
    token, why = _reserve(parent, host)
    if why:
        return False, why
    child = None
    try:
        if stopped():
            return False, "Cancelled."
        try:
            child = host.create(parent, clean["title"], branch)
        except Refused as e:
            return False, str(e)
        except Exception as e:  # noqa: BLE001  (the process limit, a fork that can't be cut, a worktree that is gone)
            return False, f"Couldn't start the sub-session: {_why(e)}"
        _bind(parent, token, child)
        try:
            cs = host.session(child)
            if cs is None:
                raise RuntimeError("it didn't open")
            if stopped():
                raise Refused("Cancelled.")
            host.announce(parent, {"type": "child", "id": child, "title": clean["title"], "context": clean["context"]})
            with cs.cond:
                mark = cs.n          # a fork's copied history is numbered before this; only later frames count
            host.send(child, clean["prompt"])
        except Exception as e:  # noqa: BLE001
            host.discard(child)
            return False, str(e) if isinstance(e, Refused) else f"Couldn't start the sub-session: {_why(e)}"
    finally:
        _release(parent, token)
    head = f"Started sub-session {child}"
    if not clean["wait"]:
        return True, (f"{head}\nIt is running on its own under this session, titled \"{clean['title']}\". "
                      "The user can open it from the session list.")
    return True, head + "\n" + _await(host, child, mark, stopped)


def _await(host, child, mark, stopped):
    deadline = time.monotonic() + WAIT_SECONDS
    cs = host.session(child)
    n = mark
    while True:
        if stopped():
            return STOPPED
        if time.monotonic() >= deadline:
            return ("Still running after 30 minutes. It keeps going on its own; the user can open it from the "
                    "session list.")
        cur = host.session(child)
        if cur is None:
            return "The sub-session was deleted before it finished."
        if cur is not cs:
            # reopened (a new copy numbers on from the old one and replays history): what came before is not ours
            cs = cur
            with cs.cond:
                n = cs.n
            if not cs.busy:
                return _outcome(cs, {"reason": "complete"}, None)
            continue
        for f in cs.wait(n, 0.5):
            n = max(n, f["n"])
            if f.get("type") == "turn_end":
                return _outcome(cs, f, mark)
        if not cs.alive:
            return "The sub-session ended before it replied."


def _outcome(cs, end, mark):
    """The text of a finished turn: its words (the end, if they are long), and how it ended."""
    if mark is None:
        text = cs.last_reply(REPLY_CHARS)
    else:
        with cs.cond:
            frames = [f for f in cs.frames if f["n"] > mark and f["n"] <= end.get("n", f["n"])]
        text = "".join(f.get("text") or "" for f in frames if f.get("type") == "message_chunk").strip()
    if len(text) > REPLY_CHARS:
        text = "[earlier words cut]\n" + text[-REPLY_CHARS:]
    reason = end.get("reason")
    if reason == "error":
        why = end.get("error")
        head = f"It stopped with an error: {why}" if why else "It stopped with an error."
    elif reason == "cancelled":
        head = "It was stopped before it finished."
    else:
        head = "Its first reply:" if text else "It finished without a reply."
    return head + ("\n\n" + text if text else "")


# ---------------------------------------------------------------- MCP (the agent's side, JSON-RPC)
PROTOCOL = "2025-06-18"
_NOTE = {"jsonrpc": "2.0", "result": {}, "id": 0}


def mcp_handle(message, call):
    """Answers one JSON-RPC message from an agent's MCP client; returns the reply (a dict). call(args) -> (ok, text)
    runs the tool and may block (a wait): the caller runs this on a thread of its own for a tools/call.
    A notification (no id) is answered with an empty success, which is what Claude Code's control channel expects."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    method, mid = message.get("method"), message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if "id" not in message:
        return dict(_NOTE)

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        ver = params.get("protocolVersion")
        return ok({"protocolVersion": ver if isinstance(ver, str) and ver else PROTOCOL,
                   "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER_NAME, "version": "1"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [TOOL]})
    if method == "tools/call":
        if params.get("name") != TOOL_NAME:
            return err(-32602, f"Unknown tool: {params.get('name')}")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            good, text = call(args)
        except Exception as e:  # noqa: BLE001  (the agent sees the reason)
            good, text = False, f"Couldn't start the sub-session: {_why(e)}"
        return ok({"content": [{"type": "text", "text": str(text)}], "isError": not good})
    return err(-32601, f"Method not found: {method}")
