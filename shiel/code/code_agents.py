"""Coding agents behind Code mode, and the one interface Shiel drives them through.

code_bridge.Hub, codemode.py and static/code.js know nothing about any one agent: everything
agent-specific (transport, session routes, event envelopes, tool names and argument keys,
permission options, models and settings, plugins) lives in an adapter here.

Adapter interface
-----------------
    name, label        "qwen", "Qwen Code"
    description        one plain line for the agent picker
    capabilities       {"resume", "list", "delete", "models", "images": bool,
                        "options": {key: (values...)}}  - the page hides what an agent lacks
                        (no attach button without images, no thinking pill without options["effort"]);
                        resume False: a session can't be continued once its agent stopped
    service            how it is launched: a service name for hostos.restart_service, or None
    ping()             raises AgentDown when the agent can't be reached
    health()           (up, version); never raises

    open(project, prefs, owner=None[, cwd=]) -> (sid, cwd)    a new session working in project for owner
                                             (the account that creates it; Shiel passes it when known).
                                             cwd, only passed for a worktree session: the folder the agent
                                             works in, while the session stays filed under project
    load(sid, project) -> (history, cwd)     an existing session made live again; history is
                                             Shiel frames (permission frames already answered
                                             carry "settled": True, so they are shown, not voted on)
    list(project) -> [{"id", "title", "updatedAt", "busy", "live"[, "parent"]}]    parent: the session that started it,
                                             when the agent says so (Qwen Code's parentSessionId)
    delete(sid, project) -> bool             ends it and deletes its history (a session never
                                             saved counts as deleted)
    prompt(sid, blocks)                      blocks: [{"type": "text", "text"}] + refs from attach()
    attach(sid, data, ctype, name) -> ref    {"attachmentId", ...} for a later prompt
    cancel(sid) -> bool
    rewind_points(sid) -> [{"pid", "files", "insertions", "deletions"}]    capabilities["rewind"] only: where the
                                             session can be wound back to (a user message, by its "pid") and how many
                                             files that would change
    rewind(sid, pid, files=True) -> {"files": [path], "failed": [path]}   capabilities["rewind"]: drops the message
                                             pid and everything after it, and puts back the files they changed; the
                                             agent's stream then carries a {"type": "rewound"} frame and the history left
    fork(sid, project, at) -> new sid        capabilities["fork"]: a new session with the conversation up to the turn
                                             whose "branch" id is at (a copy; the original goes on unchanged)
    set_model(sid, model), set_option(sid, key, value)    key from capabilities["options"]
    answer(sid, rid, allow) -> bool          a one-time Allow or Reject; "always" options are never
                                             offered or chosen. An adapter whose intents carry questions
                                             also takes answers={question: text} with an Allow
    events(sid, stopped)                     iterator of Shiel frames, reconnecting as needed, until
                                             the session ends (session_end) or stopped() is true
    normalize(raw_tool) -> code_policy.Intent
  Optional project/plugin hooks: add_project(path) -> True | False (needs a restart) | None (down),
    remove_project(path), plugins(), remove_plugin(name), reload_plugins(project),
    changes_plugins(command) -> bool (an approved command changed the agent's plugins)
  Web search and page reading: every agent is given Shiel's built-in MCP server `shiel` (code_web.py, served by the
    model proxy) with no setup: Claude Code through its MCP config (code_claude), ACP agents through session/new
    (code_acp), and the shared Qwen Code daemon through its settings.json (install_web_server). Its tools are
    judged and titled like WebFetch / WebSearch: kind "fetch" (normalize_acp, normalize_claude, web_title).
  Errors: AgentDown when the agent can't be reached; RuntimeError(message) when it refuses.

Shiel frames (what events() and load() yield; the Hub numbers and keeps them, the page draws them)
------------
    {"type": "message_chunk", "text"}              the agent's reply, streamed
    {"type": "thought_chunk", "text"}
    {"type": "user_chunk", "text"[, "file": {"name", "image"}][, "pid"]}    the user's message (replays); pid names
                                                    the prompt for rewind_points/rewind
    {"type": "tool", "id", ...}   a tool call or an update to it; only known fields are present:
        kind (code_policy.KINDS or another ACP kind), title, name (the agent's tool name),
        status (pending|in_progress|completed|failed), command, path, description,
        content [{"type": "text", "text"} | {"type": "diff", "path", "oldText", "newText"}],
        locations [{"path", "line"}],
        a start_session launch (code_subsessions; Qwen Code's create_sub_session without sessionId or workspace and Claude
        Code's mcp__shiel_sessions__start_session are renamed to it): name "start_session", description (the title),
        session {"title", "context": fresh|fork[, "id" once it is started]}, detail (the prompt)
    {"type": "permission", "rid", "tool": {tool fields}, "intent": Intent[, "settled": True]}
    {"type": "resolved", "rid", "allowed": bool}   the agent took an answer (from anyone)
    {"type": "turn_start"}                          a queued prompt started
    {"type": "turn_end", "reason": complete|cancelled|error[, "stop_reason"][, "error"][, "pid", "branch"]}
                                                    branch: where fork() can copy the session from, after this turn
    {"type": "rewound"}                             the session was wound back: what follows is the history left
    {"type": "session_end"[, "error": text][, "resumable": False]}   the session stopped; "error" says
                                                    why when it wasn't asked to; resumable False: it can't
                                                    be continued (the agent can't pick a session up again)
    {"type": "sub_chunk", "parent", "text"}         a subagent's reply, streamed; parent is the id of the tool call
                                                    that started it (tool frames of its steps carry "parent" too,
                                                    and "agent": {"name", "depth"}; a launch carries "delegate":
                                                    {"type": role | "general-purpose" | "workflow", "isolation",
                                                    "background"}; Claude Code's Workflow tool is a launch with
                                                    type "workflow" and its name or description as "description")
    {"type": "notice", "text"}                      something Shiel did on the user's behalf, in plain words
    {"type": "bad_frame"}                           something the adapter couldn't read
    {"type": "usage", "prompt", "cached", "completion", "calls"}    tokens one or more model calls used (the
                                                    Hub adds them up for the session panel; never stored or shown)
    {"type": "context", "used", "size"}             tokens in the model's context now, and its size (likewise)
  The Hub adds its own: busy, prefs, auto_approved, answered, reset, history_trimmed, steer.
    {"type": "steer", "state": "waiting", "ref", "when": "steer"|"now", "text"}   a message sent while a turn runs is held
                                                    for the turn's end (code_bridge.Hub.hold); the Hub stops the turn through
                                                    cancel() ("steer": once no top-level tool runs) and sends it after turn_end
    {"type": "steer", "state": "sent", "ref"}       the agent took it (after its busy frame)
    {"type": "steer", "state": "dropped", "ref"[, "error"]}   it won't be sent (Stop, an error, the session ended)
    {"type": "auto_approved", "rid"[, "mode"]}      "mode" is the permission mode, or "session" when the user allowed
                                                    this kind of request for the session
    {"type": "answered", "rid", "allow", "by"[, "scope": "session"]}
  A pending "permission" frame the Hub forwards may carry "allow_session_label" ("Allow pytest for this session")
  when the user may allow requests like it for the rest of the session (code_policy.session_pattern); the
  answer route then accepts "scope": "session" (the Hub derives the pattern itself, never from the page).
"""
import json
import os
import re
import shlex
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from shiel.code import code_claude_ui
from shiel.code import code_policy
from shiel.code import code_subagents
from shiel.code import code_subsessions
from shiel.code import code_web

READ_TIMEOUT = 45          # qwen serve sends a heartbeat every 15 s


class AgentDown(Exception):
    pass


def _err(r, st):
    return (r or {}).get("error") if isinstance(r, dict) else f"daemon answered {st}"


def _dict(v):
    return v if isinstance(v, dict) else {}


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def usage_frame(u):
    """A usage frame from an agent's token usage ({"inputTokens", "outputTokens", "cachedReadTokens"}, as Qwen
    Code's per-call updates and ACP's prompt results report it), or None when it names no tokens."""
    u = _dict(u)
    if not any(k in u for k in ("inputTokens", "outputTokens", "totalTokens")):
        return None
    return {"type": "usage", "prompt": _count(u.get("inputTokens")), "cached": _count(u.get("cachedReadTokens")),
            "completion": _count(u.get("outputTokens")), "calls": 1}


def anthropic_usage_frame(u, cost_usd=None, calls=1):
    """A usage frame from Anthropic/Claude Code stream-json token usage. Anthropic counts the cached tokens apart;
    Shiel's "prompt" includes them, as Qwen Code's does."""
    u = _dict(u)
    if not any(k in u for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")):
        return None
    cached = _count(u.get("cache_read_input_tokens"))
    prompt = _count(u.get("input_tokens")) + _count(u.get("cache_creation_input_tokens")) + cached
    out = {"type": "usage", "prompt": prompt, "cached": cached,
           "completion": _count(u.get("output_tokens")), "calls": calls}
    if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) and cost_usd >= 0:
        out["cost_usd"] = float(cost_usd)
    return out


def context_frame(used, size):
    """A context frame from ACP's usage_update (tokens used, context size), or None when they aren't numbers."""
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (used, size)) or used < 0 or size <= 0:
        return None
    return {"type": "context", "used": used, "size": size}


# ---------------------------------------------------------------- Qwen Code (`qwen serve`)
class QwenHTTP:
    """HTTP to `qwen serve`: JSON calls, raw uploads and the SSE stream, with its bearer token."""

    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def headers(self, extra=None):
        h = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        h.update(extra or {})
        return h

    def _send(self, req, timeout):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, status = r.read(), r.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        except (urllib.error.URLError, OSError) as e:
            raise AgentDown(str(e)) from e
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, None

    def call(self, method, path, body=None, timeout=15, headers=None):
        """Returns (status, parsed JSON or None). Raises AgentDown if the daemon can't be reached."""
        data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
        return self._send(urllib.request.Request(self.base + path, data=data, method=method,
                                                 headers=self.headers(headers)), timeout)

    def upload(self, path, data, ctype, timeout=60, headers=None):
        """POSTs raw bytes. Returns (status, parsed JSON or None)."""
        return self._send(urllib.request.Request(self.base + path, data=data, method="POST",
                                                 headers=self.headers(dict(headers or {}, **{"Content-Type": ctype}))),
                          timeout)

    def stream(self, path, last_id=None):
        h = self.headers({"Accept": "text/event-stream"})
        if last_id:
            h["Last-Event-ID"] = str(last_id)
        req = urllib.request.Request(self.base + path, headers=h)
        try:
            return urllib.request.urlopen(req, timeout=READ_TIMEOUT)
        except urllib.error.HTTPError as e:
            return e  # has .status; 404 means the daemon no longer has this session
        except (urllib.error.URLError, OSError) as e:
            raise AgentDown(str(e)) from e


QWEN_EDIT_TOOLS = {"write_file", "edit", "notebook_edit"}   # Qwen Code's own file editors
_FILE_KEYS = ("file_path", "path", "notebook_path")         # where its file tools name a file
_LOOK_KEYS = ("path", "dir_path", "file_path")              # where its search/fetch tools name a place

# How to read one agent's ACP tool calls: where it names its tool, which of its tools are its own
# file editors, and the rawInput keys of paths, commands and addresses. Agent definitions
# (code_agents.json, "normalize") override any of these; an unknown agent gets ACP's own fields.
QWEN_SPEC = {"tool_name": ["_meta.toolName"], "edit_tools": sorted(QWEN_EDIT_TOOLS), "file_keys": list(_FILE_KEYS),
             "look_keys": list(_LOOK_KEYS), "command_keys": ["command"], "url_keys": ["url"],
             "description_keys": ["description"], "path_keys": ["file_path", "path"],
             "glob_tools": ["glob"]}
ACP_SPEC = {"tool_name": ["name", "_meta.toolName"], "edit_tools": [], "file_keys": list(_FILE_KEYS),
            "look_keys": list(_LOOK_KEYS), "command_keys": ["command", "cmd"], "url_keys": ["url"],
            "description_keys": ["description"], "path_keys": ["file_path", "path"],
            "glob_tools": ["glob", "Glob"]}


def make_spec(overrides=None, base=ACP_SPEC):
    """A normalize spec: base with an agent definition's overrides (lists of strings only)."""
    spec = {k: list(v) for k, v in base.items()}
    for k, v in (overrides or {}).items():
        if k in spec and isinstance(v, list) and all(isinstance(x, str) for x in v):
            spec[k] = list(v)
    return spec


def web_server_env_key(doc):
    """The environment variable Qwen Code's model providers read the model key from (the daemon's
    own environment names it: SHIEL_MODEL_KEY, or QWEN4_API_KEY in older settings), else SHIEL_MODEL_KEY."""
    providers = doc.get("modelProviders") if isinstance(doc, dict) else None
    for items in (providers.values() if isinstance(providers, dict) else []):
        for item in items if isinstance(items, list) else []:
            key = item.get("envKey") if isinstance(item, dict) else None
            if isinstance(key, str) and re.fullmatch(r"[A-Za-z_]\w*", key):
                return key
    return "SHIEL_MODEL_KEY"


def install_web_server(path, origin):
    """Adds Shiel's built-in web server (code_web) to a Qwen Code settings.json as mcpServers.shiel:
    {"httpUrl", "headers": {"Authorization": "Bearer ${ENV}"}, "trust": false}. Qwen Code expands $VAR /
    ${VAR} in its settings from the daemon's environment, so the model key (web_server_env_key) is never
    written to disk. Other servers and settings are kept; the built-in entry replaces one of the same name.
    A settings file that doesn't parse is left alone. Returns True when the file changed."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except OSError:
        doc = {}
    except ValueError:
        return False
    if not isinstance(doc, dict):
        return False
    want = {"httpUrl": code_web.url(origin), "headers": {"Authorization": "Bearer ${%s}" % web_server_env_key(doc)},
            "trust": False}
    servers = doc.get("mcpServers") if isinstance(doc.get("mcpServers"), dict) else {}
    if servers.get(code_web.SERVER_NAME) == want:
        return False
    doc["mcpServers"] = dict(servers, **{code_web.SERVER_NAME: want})
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return True


def _tool_name(tc, spec):
    for key in spec["tool_name"]:
        v = tc
        for part in key.split("."):
            v = v.get(part) if isinstance(v, dict) else None
        if isinstance(v, str) and v:
            return v
    return None


def _command(raw, spec):
    """The shell command in rawInput: a string, or an argv list (joined as the shell would read it)."""
    for k in spec["command_keys"]:
        v = raw.get(k)
        if isinstance(v, str):
            return v
        if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
            return shlex.join(v)
    return None


def normalize_acp(tc, spec=QWEN_SPEC):
    """An ACP ToolCall (with the agent's own tool name and rawInput keys, per spec) as an Intent."""
    tc = _dict(tc)
    kind = tc.get("kind") if tc.get("kind") in code_policy.KINDS else "other"
    raw = _dict(tc.get("rawInput"))
    tool = _tool_name(tc, spec)
    if code_web.is_web_tool(tool):
        kind = "fetch"          # Shiel's own web tools are judged like the built-in ones
    paths = []
    if kind in code_policy.FILE_KINDS:
        locs = tc.get("locations") or []
        for loc in locs if isinstance(locs, list) else [None]:
            paths.append(loc.get("path") if isinstance(loc, dict) else None)
        paths += [raw[k] for k in spec["file_keys"] if k in raw]
        content = tc.get("content") or []
        for c in content if isinstance(content, list) else [{"path": None}]:
            if isinstance(c, dict) and "path" in c:
                paths.append(c["path"])
    elif kind in ("fetch", "think", "search"):
        paths = [raw[k] for k in spec["look_keys"] if k in raw]
        if tool in spec["glob_tools"] and isinstance(raw.get("pattern"), str) and raw["pattern"]:
            paths.append(raw["pattern"])        # a glob pattern names places too (Grep's pattern is a regex: not here)
    command = _command(raw, spec) if kind == "execute" else None
    url = next((raw[k] for k in spec["url_keys"] if isinstance(raw.get(k), str)), None)
    return code_policy.Intent(kind=kind, paths=paths, command=command, url=url,
                              install=code_policy.install_target(command) if command else None,
                              trust=bool(command) and code_policy.grants_trust(command),
                              builtin=kind == "edit" and tool in spec["edit_tools"],
                              title=web_title(tool, raw) or str(tc.get("title") or ""), tool=tool,
                              query=raw["query"] if kind == "fetch" and isinstance(raw.get("query"), str) else None)


def normalize_qwen(tc):
    """A Qwen Code toolCall (ACP ToolCall + Qwen's _meta.toolName and rawInput keys) as an Intent."""
    intent = normalize_acp(tc, QWEN_SPEC)
    raw = _dict(_dict(tc).get("rawInput"))
    if intent.tool == "agent":
        # starting a subagent: code_policy approves Shiel's own roles and asks about any other
        kind = str(raw.get("subagent_type") or "general-purpose")
        intent.subagent = kind
        what = str(raw.get("description") or "").strip()[:120]
        if kind in code_subagents.ROLE_NAMES:
            intent.title = f"Start a {kind} subagent: {what}" if what else f"Start a {kind} subagent"
        else:
            intent.title = f"Start a {kind} subagent (it edits without asking you each time): {what}"
    if intent.tool == "ask_user_question":
        intent.questions = _claude_questions(raw)
        intent.title = "Answer a question from Qwen Code"
    if is_qwen_session(intent.tool, raw):
        # Qwen Code's own create_sub_session is a start_session: the same card, and the same rule (ask, except in full)
        intent.subagent = code_subsessions.INTENT
        intent.title = code_subsessions.intent_title(qwen_session_args(raw))
    return intent


def is_qwen_session(tool, raw):
    """A create_sub_session call that starts a plain new session in the same workspace (no sessionId to continue,
    no other workspace): the one kind code_subsessions covers. Any other call is left as the daemon makes it."""
    raw = _dict(raw)
    return (tool == "create_sub_session" and isinstance(raw.get("prompt"), str)
            and not raw.get("sessionId") and not raw.get("workspace"))


def qwen_session_args(raw):
    """create_sub_session's {prompt, name, ...} as start_session's arguments (context is always fresh)."""
    raw = _dict(raw)
    prompt = raw.get("prompt") if isinstance(raw.get("prompt"), str) else ""
    title = raw.get("name") if isinstance(raw.get("name"), str) and raw["name"].strip() else prompt
    return {"title": title, "prompt": prompt, "context": "fresh"}


CLAUDE_EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
CLAUDE_READ_TOOLS = {"Read", "LS"}
CLAUDE_SEARCH_TOOLS = {"Glob", "Grep"}
CLAUDE_FETCH_TOOLS = {"WebFetch", "WebSearch"}
CLAUDE_AGENT_TOOLS = {"Agent", "Task"}
# Workflow runs a script that can start many agents: one subagent card (delegate.type "workflow")
CLAUDE_WORKFLOW_TOOLS = {"Workflow"}
# tools that steer or stop agents, or move the session's working folder; judged as a subagent request that is
# not one of Shiel's roles, so only "full" mode answers for them (code_policy.decide) and "allow for this
# session" is never offered
CLAUDE_COORD_TOOLS = {"SendMessage", "TaskStop", "EnterWorktree", "ExitWorktree", "TeamCreate", "TeamDelete"}
WORKFLOW = "workflow"
COORDINATION = "coordination"
# Monitor runs a shell command too: judged and shown as one
CLAUDE_SHELL_TOOLS = {"Bash", "PowerShell", "Monitor"}


def _claude_kind(name, raw=None):
    if name == "Monitor" and raw is not None and not isinstance(raw.get("command"), str):
        return "fetch"          # a WebSocket monitor runs nothing
    if name in CLAUDE_EDIT_TOOLS:
        return "edit"
    if name in CLAUDE_READ_TOOLS:
        return "read"
    if name in CLAUDE_SEARCH_TOOLS:
        return "search"
    if name in CLAUDE_FETCH_TOOLS or code_web.is_web_tool(name):
        return "fetch"
    if name in CLAUDE_SHELL_TOOLS:
        return "execute"
    return "other"


def web_title(name, raw):
    """"Search the web: <query>" / "Fetch a web page: <url>" for Shiel's built-in web tools (code_web), else None."""
    raw = _dict(raw)
    tool = code_web.tool_name(name)
    if tool == "web_search":
        return ("Search the web: " + str(raw["query"]) if raw.get("query") else "Search the web")[:200]
    if tool == "fetch_url":
        # the whole address: the approval card must show what would be sent
        return ("Fetch a web page: " + str(raw["url"]) if raw.get("url") else "Fetch a web page")[:2000]
    return None


def _claude_title(name, raw):
    if code_web.is_web_tool(name):
        return web_title(name, raw)
    if name in CLAUDE_SHELL_TOOLS:
        return str(raw.get("description") or raw.get("command") or name)[:200]
    for k in ("file_path", "path", "notebook_path", "url", "pattern", "query", "description"):
        if isinstance(raw.get(k), str) and raw[k]:
            return f"{name}: {raw[k]}"[:200]
    return str(name or "Tool")


def _claude_questions(raw):
    """AskUserQuestion's questions, as the page draws them. The text is kept whole: answers are keyed by it."""
    out = []
    for q in raw.get("questions") if isinstance(raw.get("questions"), list) else []:
        q = _dict(q)
        if not isinstance(q.get("question"), str) or not q["question"]:
            continue
        options = [{"label": o["label"], "description": str(o.get("description") or "")}
                   for o in (q.get("options") if isinstance(q.get("options"), list) else [])
                   if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"]]
        out.append({"question": q["question"], "header": str(q.get("header") or "")[:80],
                    "multiSelect": q.get("multiSelect") is True, "options": options})
    return out


def normalize_claude(tc):
    """A Claude Code tool_use / can_use_tool payload as a code_policy.Intent."""
    tc = _dict(tc)
    name = str(tc.get("tool_name") or tc.get("name") or "")
    raw = _dict(tc.get("input") if "input" in tc else tc.get("rawInput"))
    kind = _claude_kind(name, raw)
    paths = []
    if kind in code_policy.FILE_KINDS:
        for k in _FILE_KEYS:
            if isinstance(raw.get(k), str):
                paths.append(raw[k])
    elif kind in ("fetch", "think", "search"):
        paths = [raw[k] for k in _LOOK_KEYS if isinstance(raw.get(k), str)]
        if name == "Glob" and isinstance(raw.get("pattern"), str) and raw["pattern"]:
            paths.append(raw["pattern"])
    command = raw.get("command") if kind == "execute" and isinstance(raw.get("command"), str) else None
    url = raw.get("url") if isinstance(raw.get("url"), str) else None
    if name == "Monitor" and kind == "fetch":
        url = _dict(raw.get("ws")).get("url") if isinstance(_dict(raw.get("ws")).get("url"), str) else None
    tool_label = "agent" if name in CLAUDE_AGENT_TOOLS | CLAUDE_WORKFLOW_TOOLS else name
    intent = code_policy.Intent(
        kind=kind, paths=paths, command=command, url=url,
        install=code_policy.install_target(command) if command else None,
        trust=bool(command) and code_policy.grants_trust(command),
        builtin=kind == "edit" and name in CLAUDE_EDIT_TOOLS,
        title=_claude_title(name, raw),
        tool=tool_label,
        query=raw["query"] if kind == "fetch" and isinstance(raw.get("query"), str) else None,
    )
    if name == "AskUserQuestion":
        intent.questions = _claude_questions(raw)
    if name in CLAUDE_AGENT_TOOLS:
        sub = str(raw.get("subagent_type") or "general-purpose")
        intent.subagent = sub
        what = str(raw.get("description") or "").strip()[:120]
        if sub in code_subagents.ROLE_NAMES:
            intent.title = f"Start a {sub} subagent: {what}" if what else f"Start a {sub} subagent"
        else:
            intent.title = f"Start a {sub} subagent (it edits without asking you each time): {what}"
    elif name in CLAUDE_WORKFLOW_TOOLS:
        intent.subagent = WORKFLOW
        what = _workflow_what(raw)[:120]
        intent.title = f"Start a workflow that runs several agents: {what}" if what else "Start a workflow that runs several agents"
    elif name in CLAUDE_COORD_TOOLS:
        intent.subagent = COORDINATION
    elif code_subsessions.is_session_tool(name):
        intent.subagent = code_subsessions.INTENT
        intent.title = code_subsessions.intent_title(raw)
        intent.tool = code_subsessions.TOOL_NAME
    return intent


def _workflow_what(raw):
    """What a Workflow call is called: its description, else its name."""
    return next((str(raw[k]).strip() for k in ("description", "name") if isinstance(raw.get(k), str) and raw[k].strip()), "")


def _claude_diffs(name, raw):
    path = next((raw[k] for k in _FILE_KEYS if isinstance(raw.get(k), str)), "")
    if not path:
        return []
    if name == "NotebookEdit" and isinstance(raw.get("new_source"), str):
        return [{"type": "diff", "path": path, "oldText": "", "newText": raw["new_source"]}]
    if name == "Write" and isinstance(raw.get("content"), str):
        return [{"type": "diff", "path": path, "oldText": "", "newText": raw["content"]}]
    if name == "Edit" and isinstance(raw.get("new_string"), str):
        return [{"type": "diff", "path": path, "oldText": str(raw.get("old_string") or ""), "newText": raw["new_string"]}]
    if name == "MultiEdit" and isinstance(raw.get("edits"), list):
        return [{"type": "diff", "path": path, "oldText": str(e.get("old_string") or ""),
                 "newText": str(e.get("new_string") or "")}
                for e in raw["edits"] if isinstance(e, dict) and isinstance(e.get("new_string"), str)]
    return []


def claude_tool(tc, tid):
    """A Shiel tool frame from a Claude Code tool_use / can_use_tool / tool_result payload."""
    tc = _dict(tc)
    name = str(tc.get("tool_name") or tc.get("name") or "")
    raw = _dict(tc.get("input") if "input" in tc else tc.get("rawInput"))
    kind = _claude_kind(name, raw)
    f = {"type": "tool", "id": tid, "kind": kind}
    if name:
        f["name"] = "agent" if name in CLAUDE_AGENT_TOOLS | CLAUDE_WORKFLOW_TOOLS else name
    f["title"] = str(tc.get("title") or _claude_title(name, raw))
    if tc.get("status") in ("pending", "in_progress", "completed", "failed"):
        f["status"] = tc["status"]
    if kind == "execute" and isinstance(raw.get("command"), str):
        f["command"] = raw["command"]
    for k, keys in (("path", ("file_path", "path", "notebook_path")), ("description", ("description",))):
        v = next((raw[x] for x in keys if isinstance(raw.get(x), str) and raw[x]), None)
        if v:
            f[k] = v
    if f.get("path"):
        f["locations"] = [{"path": f["path"], "line": None}]
    diffs = _claude_diffs(name, raw)
    if diffs:
        f["content"] = diffs
    if isinstance(tc.get("content"), list) and tc["content"]:
        f["content"] = list(f.get("content") or []) + tc["content"]
    if isinstance(tc.get("parent"), str) and tc["parent"]:
        f["parent"] = tc["parent"]
    if isinstance(tc.get("agent"), dict):
        f["agent"] = tc["agent"]
    if name in CLAUDE_AGENT_TOOLS and raw:
        f["delegate"] = {
            "type": str(raw.get("subagent_type") or "general-purpose")[:64],
            "isolation": raw.get("isolation") == "worktree",
            "background": raw.get("run_in_background") is True,
        }
    elif name in CLAUDE_WORKFLOW_TOOLS:
        f["delegate"] = {"type": WORKFLOW, "isolation": raw.get("isolation") == "worktree",
                         "background": raw.get("run_in_background") is True}
        what = _workflow_what(raw)
        if what:
            f["description"] = what[:300]
    f = code_claude_ui.decorate(f, name, raw)
    if code_subsessions.is_session_tool(name):
        f["name"] = code_subsessions.TOOL_NAME
        f["title"] = code_subsessions.intent_title(raw)
        f["ask"] = "Start a session"
        f.update(code_subsessions.frame_fields(raw))
    return f


_TASK_KINDS = {"shell": "shell", "local_bash": "shell", "agent": "agent", "local_agent": "agent",
               "monitor": "monitor", "workflow": "workflow", "local_workflow": "workflow"}


def task_entry(tid, kind, label, command=None, seconds=0):
    """One process still running for a session, as the side panel lists it."""
    command = command[:500] if isinstance(command, str) and command else None
    return {"id": str(tid), "kind": _TASK_KINDS.get(kind, "other"), "label": str(label or command or "Task")[:200],
            "command": command, "seconds": max(0, int(seconds))}


def qwen_tasks(reply):
    """The running tasks in Qwen Code's task status ({"tasks": [{"kind", "id", "status", "runtimeMs", ...}]})."""
    out = []
    for t in _dict(reply).get("tasks") or []:
        if isinstance(t, dict) and t.get("id") and t.get("status") == "running":
            out.append(task_entry(t["id"], t.get("kind"), t.get("label") or t.get("description"), t.get("command"),
                                  _count(t.get("runtimeMs")) / 1000))
    return out


def _content(items):
    out = []
    for c in items:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "content" and _dict(c.get("content")).get("type") == "text":
            out.append({"type": "text", "text": str(c["content"].get("text") or "")})
        elif c.get("type") == "diff":
            out.append({"type": "diff", "path": str(c.get("path") or ""), "oldText": c.get("oldText"),
                        "newText": c.get("newText")})
    return out


def qwen_tool(tc, tid, sessions=None):
    """A Shiel tool frame from a Qwen tool_call / tool_call_update / permission toolCall. sessions: the ids of the
    create_sub_session calls already seen to start a plain new session, so that a later update (which may not repeat
    the arguments) keeps the start_session name; it grows with each such call."""
    f = acp_tool(tc, tid, QWEN_SPEC)
    raw = _dict(_dict(tc).get("rawInput"))
    seen = sessions if sessions is not None else set()
    if is_qwen_session(f.get("name"), raw):
        seen.add(tid)
    if f.get("name") == "create_sub_session" and tid in seen:
        f["name"] = code_subsessions.TOOL_NAME
        if raw:
            args = qwen_session_args(raw)
            f["title"] = code_subsessions.intent_title(args)
            f.update(code_subsessions.frame_fields(args))
        if f.get("status") == "completed":
            for c in f.get("content") or []:
                sid = code_subsessions.qwen_session_id(c.get("text")) if isinstance(c, dict) else None
                if sid:
                    f["session"] = dict(f.get("session") or {}, id=sid)
                    break
    return f


def acp_tool(tc, tid, spec):
    """A Shiel tool frame from an ACP tool_call / tool_call_update / permission toolCall."""
    tc = _dict(tc)
    f = {"type": "tool", "id": tid}
    for k in ("title", "kind", "status"):
        if tc.get(k) and isinstance(tc[k], str):
            f[k] = tc[k]
    name = _tool_name(tc, spec)
    if name:
        f["name"] = name
    raw = _dict(tc.get("rawInput"))
    cmd = _command(raw, spec)
    if cmd:
        f["command"] = cmd
    for k, keys in (("path", spec["path_keys"]), ("description", spec["description_keys"])):
        v = next((raw[x] for x in keys if raw.get(x)), None)
        if isinstance(v, str):
            f[k] = v
    meta = _dict(tc.get("_meta"))
    if isinstance(tc.get("content"), list) and tc["content"]:
        f["content"] = _content(tc["content"])
    if isinstance(tc.get("locations"), list) and tc["locations"]:
        f["locations"] = [{"path": loc.get("path"), "line": loc.get("line")} for loc in tc["locations"] if isinstance(loc, dict)]
    # a subagent's own steps name the tool call that started it; a launch says which role and where it works
    if isinstance(meta.get("parentToolCallId"), str) and meta["parentToolCallId"]:
        f["parent"] = meta["parentToolCallId"]
    who = _agent_identity(meta)
    if who:
        f["agent"] = who
    if name == "agent" and raw:
        f["delegate"] = {"type": str(raw.get("subagent_type") or "general-purpose")[:64],
                         "isolation": raw.get("isolation") == "worktree",
                         "background": raw.get("run_in_background") is True}
    life = _dict(meta.get("toolLifecycle"))
    if life.get("phase") == "ended":
        f["status"] = "completed" if "success" in (life.get("executionStatus"), life.get("outcome")) else "failed"
    return f


def _agent_identity(meta):
    """{"name", "depth"} of the subagent that made an update (Qwen Code's _meta.agent), or None for the main agent."""
    a = _dict(meta.get("agent"))
    if a.get("kind") not in ("subagent", "teammate") or not isinstance(a.get("agentName"), str):
        return None
    return {"name": a["agentName"].rsplit("/", 1)[-1][:64], "depth": _count(a.get("depth"))}


_SUMMARY_PREFIX_RE = re.compile(r"^\s*<conversation_summary>[\s\S]*?</conversation_summary>\s*")
_SLASH_SUFFIX_RE = re.compile(r"\n\n<!-- shiel:slash -->[\s\S]*$")


def strip_prompt_wrappers(text):
    """Removes Shiel's server-added context summary or slash expansion before showing a user message."""
    if not isinstance(text, str) or not text:
        return text
    text = _SUMMARY_PREFIX_RE.sub("", text)
    return _SLASH_SUFFIX_RE.sub("", text)


def _user_file(c):
    uri = c.get("uri") or _dict(c.get("resource")).get("uri") or ""
    name = c.get("name") or c.get("attachmentId") or os.path.basename(str(uri).rstrip("/")) \
        or ("Image" if c.get("type") == "image" else "File")
    return {"name": str(name), "image": c.get("type") == "image" or str(c.get("mimeType") or "").startswith("image/")}


_TURN_END = {"turn_complete": "complete", "turn_cancelled": "cancelled", "turn_error": "error"}


class _Live:
    """What the adapter keeps for one live copy of a session."""

    def __init__(self, client_id):
        self.client_id = client_id
        self.last_id = 0          # daemon event id, for Last-Event-ID
        self.options = {}         # requestId -> the request's permission options
        self.requests = {}        # requestId -> toolCall, for answer_user_question updates
        self.asked = None         # prompt id of a user message still being answered
        self.sessions = set()     # ids of create_sub_session calls that start a plain new session (see qwen_tool)


class QwenAdapter:
    """Qwen Code's daemon (`qwen serve`, HTTP + SSE), one per Shiel; see deploy/shiel-code.sh."""
    name = "qwen"
    label = "Qwen Code"
    description = "The standard helper, always on and shared by everyone here."
    reports_usage = True        # its updates carry each model call's tokens and the context size
    capabilities = {"resume": True, "list": True, "delete": True, "models": True, "images": True,
                    "rewind": True, "fork": True, "options": {"effort": ("none", "low", "medium", "xhigh")}}
    _OPTION_IDS = {"effort": "reasoning_effort"}
    _PLUGIN_CMD = re.compile(r"\bqwen\s+mcp\s+(add|remove)\b")

    def __init__(self, base=None, token="", home=None, service=None, http=None, retry=(1.0, 10.0)):
        self.http = http or QwenHTTP(base, token)
        self.home = home            # QWEN_HOME: settings.json (plugins) lives here
        self.service = service
        self.retry = retry
        self.live = {}
        self.lock = threading.Lock()

    normalize = staticmethod(normalize_qwen)

    # -- helpers
    def _st(self, sid):
        with self.lock:
            return self.live.get(sid)

    def _hdr(self, sid):
        live = self._st(sid)
        return {"X-Qwen-Client-Id": live.client_id} if live and live.client_id else None

    def _begin(self, sid, client_id):
        live = _Live(client_id)
        with self.lock:
            self.live[sid] = live
        return live

    # -- health
    def ping(self):
        self.http.call("GET", "/health", timeout=3)

    def health(self):
        try:
            st, _ = self.http.call("GET", "/health", timeout=3)
            if st != 200:
                return False, None
            _, caps = self.http.call("GET", "/capabilities", timeout=3)
            return True, caps.get("version") if isinstance(caps, dict) else None
        except AgentDown:
            return False, None

    # -- sessions
    def open(self, project, prefs=None, owner=None, cwd=None):
        project = cwd or project       # a worktree session: the daemon files it under the worktree's folder
        st, r = self.http.call("POST", "/session", {"cwd": project, "sessionScope": "thread"})
        if st != 200 or not isinstance(r, dict) or not r.get("sessionId"):
            raise RuntimeError(_err(r, st))
        self._begin(r["sessionId"], r.get("clientId"))
        return r["sessionId"], r.get("workspaceCwd") or project

    def load(self, sid, project):
        st, r = self.http.call("POST", f"/session/{sid}/load", {"cwd": project}, timeout=60)
        if st not in (200, 201) or not isinstance(r, dict):
            raise RuntimeError(_err(r, st))
        live = self._begin(sid, r.get("clientId"))
        envs = [e for e in (r.get("compactedReplay") or []) + (r.get("liveJournal") or []) if isinstance(e, dict)]
        settled = {_dict(e.get("data")).get("requestId") for e in envs if e.get("type") == "permission_resolved"}
        history = []
        for env in envs:
            try:
                history.extend(self._convert(live, env, settled, dedupe=False))
            except Exception:  # noqa: BLE001  (one odd entry must not lose the rest)
                history.append({"type": "bad_frame"})
        live.last_id = r.get("lastEventId") if isinstance(r.get("lastEventId"), int) else 0
        return history, r.get("workspaceCwd") or project

    def list(self, project):
        st, r = self.http.call("GET", "/workspace/" + urllib.parse.quote(project, safe="") + "/sessions?limit=50")
        if st != 200:
            raise RuntimeError(_err(r, st))
        if isinstance(r, dict):
            items = r.get("sessions") or r.get("items") or r.get("data") or []
        else:
            items = r if isinstance(r, list) else []
        out = []
        for it in items:
            sid = isinstance(it, dict) and (it.get("sessionId") or it.get("id"))
            if sid:
                parent = it.get("parentSessionId")
                out.append({"id": sid, "title": it.get("displayName") or it.get("title") or "New session",
                            "updatedAt": it.get("updatedAt") or it.get("createdAt"),
                            "busy": bool(it.get("hasActivePrompt")), "live": bool(it.get("live") or it.get("clientCount")),
                            "parent": parent if isinstance(parent, str) and parent else None})
        return out

    def delete(self, sid, project):
        with self.lock:
            self.live.pop(sid, None)
        self.http.call("DELETE", f"/session/{sid}", timeout=15)
        ws = urllib.parse.quote(project, safe="")
        st, r = self.http.call("POST", f"/workspaces/{ws}/sessions/delete", {"sessionIds": [sid]}, timeout=30)
        r = _dict(r)
        return st == 200 and (sid in (r.get("removed") or []) or sid in (r.get("notFound") or []))

    def prompt(self, sid, blocks):
        clean = [{k: v for k, v in b.items() if k != "display_text"} if isinstance(b, dict) else b for b in blocks]
        st, r = self.http.call("POST", f"/session/{sid}/prompt", {"prompt": clean}, headers=self._hdr(sid))
        if st not in (200, 202):
            raise RuntimeError(_err(r, st))
        return r or {}

    def attach(self, sid, data, ctype, name):
        q = urllib.parse.urlencode({"name": name})
        st, r = self.http.upload(f"/session/{sid}/attachments?{q}", data, ctype, headers=self._hdr(sid))
        if st not in (200, 201) or not isinstance(r, dict) or not r.get("attachmentId"):
            raise RuntimeError(_err(r, st))
        return {k: r[k] for k in ("type", "attachmentId", "mimeType", "size") if k in r}

    def cancel(self, sid):
        st, _ = self.http.call("POST", f"/session/{sid}/cancel", {})
        return st in (200, 202, 204)

    def cancel_agent(self, sid, tool_id):
        """Stops the one subagent that tool call started, leaving the main agent and the others running."""
        st, r = self.http.call("GET", f"/session/{sid}/agents", headers=self._hdr(sid))
        for t in (_dict(r).get("tasks") or []) if st == 200 else []:
            if isinstance(t, dict) and t.get("toolUseId") == tool_id and t.get("status") == "running" and t.get("id"):
                ref = urllib.parse.quote(str(t["id"]), safe="")
                st, _ = self.http.call("POST", f"/session/{sid}/subagents/{ref}/cancel", {}, headers=self._hdr(sid))
                return st in (200, 202, 204)
        return False

    def tasks(self, sid):
        """Background commands, monitors and subagents still running (empty on a daemon without the route)."""
        st, r = self.http.call("GET", f"/session/{sid}/tasks", timeout=5, headers=self._hdr(sid))
        return qwen_tasks(r) if st == 200 else []

    def set_model(self, sid, model):
        st, r = self.http.call("POST", f"/session/{sid}/model", {"modelId": model}, headers=self._hdr(sid))
        if st != 200:
            raise RuntimeError(_err(r, st))

    def set_option(self, sid, key, value):
        st, r = self.http.call("POST", f"/session/{sid}/config-option",
                               {"configId": self._OPTION_IDS.get(key, key), "value": value}, headers=self._hdr(sid))
        if st != 200:
            raise RuntimeError(_err(r, st))

    def answer(self, sid, rid, allow, answers=None):
        live = self._st(sid)
        opt = code_policy.pick_option(live.options.get(rid) if live else None, allow)
        if not opt:
            return False
        body = {"outcome": {"outcome": "selected", "optionId": opt}}
        if allow and isinstance(answers, dict) and answers:
            # Qwen's ask_user_question tool expects answers by question index; the shared UI
            # keeps them keyed by the question text so it can also serve Claude Code.
            raw = (live.requests.get(rid) if live else None) or {}
            questions = _dict(_dict(raw).get("toolCall")).get("rawInput")
            questions = _dict(questions).get("questions") if isinstance(questions, dict) else None
            if not isinstance(questions, list):
                return False
            keyed = {}
            for i, q in enumerate(questions):
                q = _dict(q)
                question = q.get("question")
                if not isinstance(question, str):
                    return False
                answer = answers.get(question)
                if not isinstance(answer, str) or not answer.strip():
                    return False
                keyed[str(i)] = answer.strip()[:4000]
            body["updatedInput"] = dict(_dict(_dict(raw).get("toolCall")).get("rawInput") or {}, answers=keyed)
        st, _ = self.http.call("POST", f"/session/{sid}/permission/{rid}",
                               body, headers=self._hdr(sid))
        return st == 200

    # -- events
    def events(self, sid, stopped):
        live = self._st(sid) or self._begin(sid, None)
        delay = self.retry[0]
        while not stopped():
            try:
                resp = self.http.stream(f"/session/{sid}/events", live.last_id)
            except AgentDown:
                resp = None
            if resp is not None:
                if resp.status in (401, 403, 404):
                    yield {"type": "session_end"}
                    return
                delay = self.retry[0]
                try:
                    yield from self._read(live, resp, stopped)
                except (OSError, ValueError):
                    pass
                finally:
                    resp.close()
            if stopped():
                return
            time.sleep(delay)
            delay = min(delay * 2, self.retry[1])

    def _read(self, live, resp, stopped):
        data = []
        for raw in resp:
            if stopped():
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif line == "" and data:
                try:
                    env = json.loads("\n".join(data))
                except ValueError:
                    env = None
                data = []
                if isinstance(env, dict):
                    try:
                        frames = self._convert(live, env)
                    except Exception:  # noqa: BLE001  (an odd frame must not stop approvals for the session)
                        frames = [{"type": "bad_frame"}]
                    yield from frames

    def _convert(self, live, env, settled=(), dedupe=True):
        """Shiel frames for one Qwen envelope ({"id", "type", "data"})."""
        if dedupe and isinstance(env.get("id"), int):
            if env["id"] <= live.last_id:
                return []   # already have it (replay after reconnect)
            live.last_id = env["id"]
        t, d = env.get("type"), env.get("data")
        d = d if isinstance(d, dict) else {}
        if t == "session_update":
            u = d.get("update") if isinstance(d.get("update"), dict) else d
            su, c = u.get("sessionUpdate"), _dict(u.get("content"))
            text = str(c.get("text") or "") if c.get("type") == "text" else ""
            meta = _dict(u.get("_meta"))
            parent = meta.get("parentToolCallId") if isinstance(meta.get("parentToolCallId"), str) else None
            if su == "agent_message_chunk":
                # every model call also reports its tokens here (_meta.usage), with an empty text
                used = usage_frame(meta.get("usage"))
                if parent:      # a subagent's words: kept with its card, never mixed into the main reply
                    return ([{"type": "sub_chunk", "parent": parent, "text": text}] if text else []) + ([used] if used else [])
                if meta.get("source") == "background_task_completed":
                    return [{"type": "notice", "text": text}] if text else []
                return [{"type": "message_chunk", "text": text}] + ([used] if used else [])
            if su == "agent_thought_chunk":
                return [] if parent else [{"type": "thought_chunk", "text": text}]
            if su == "user_message_chunk":
                f = {"type": "user_chunk", "text": strip_prompt_wrappers(text)}
                if isinstance(env.get("promptId"), str):
                    f["pid"] = env["promptId"]
                    if "########" not in env["promptId"]:     # the daemon's own turns are named that way
                        live.asked = env["promptId"]
                if c.get("type") and c.get("type") != "text":
                    f["file"] = _user_file(c)
                return [f]
            if su in ("tool_call", "tool_call_update"):
                return [qwen_tool(u, u.get("toolCallId"), live.sessions)]
            if su == "usage_update":
                f = context_frame(u.get("used"), u.get("size"))
                return [f] if f else []
            return []
        if t == "permission_request":
            rid, tc = d.get("requestId"), _dict(d.get("toolCall"))
            live.options[rid] = d.get("options") if isinstance(d.get("options"), list) else []
            live.requests[rid] = {"toolCall": tc}
            f = {"type": "permission", "rid": rid, "tool": qwen_tool(tc, tc.get("toolCallId") or rid, live.sessions),
                 "intent": normalize_qwen(tc)}
            if rid in settled:
                f["settled"] = True
            return [f]
        if t == "permission_resolved":
            rid = d.get("requestId")
            opt = _dict(d.get("outcome")).get("optionId")
            opts = live.options.pop(rid, None)
            live.requests.pop(rid, None)
            if opts is not None:
                kinds = {o.get("optionId"): str(o.get("kind") or "") for o in opts if isinstance(o, dict)}
                allowed = kinds.get(opt, "").startswith("allow")
            else:
                allowed = str(opt or "").startswith("proceed")
            return [{"type": "resolved", "rid": rid, "allowed": allowed}]
        if t in ("session_died", "session_closed"):
            return [{"type": "session_end"}]
        if t in _TURN_END:
            # A turn the daemon started itself (a background task finished) is cancelled by a new message,
            # and says so after that message: it must not end the reply to it.
            if not d.get("backgroundTurn"):
                live.asked = None
            elif live.asked:
                return []
            f = {"type": "turn_end", "reason": _TURN_END[t]}
            if isinstance(env.get("promptId"), str):
                f["pid"] = env["promptId"]
            if isinstance(_dict(d.get("branchPoint")).get("checkpointUuid"), str):
                f["branch"] = d["branchPoint"]["checkpointUuid"]
            if isinstance(d.get("stopReason"), str):
                f["stop_reason"] = d["stopReason"]
            if t == "turn_error":
                err = d.get("error") or d.get("message")
                err = err.get("message") if isinstance(err, dict) else err
                f["error"] = str(err) if err else None
            return [f]
        if t == "pending_prompt_started":
            return [{"type": "turn_start"}]
        if t == "session_rewound":
            # the daemon sends the whole transcript that is left; nothing in it is waiting for an answer
            replay = [e for e in (d.get("replay") or []) if isinstance(e, dict)]
            asked = {_dict(e.get("data")).get("requestId") for e in replay if e.get("type") == "permission_request"}
            out = [{"type": "rewound"}]
            for e in replay:
                try:
                    out.extend(self._convert(live, e, asked, dedupe=False))
                except Exception:  # noqa: BLE001  (one odd entry must not lose the rest)
                    out.append({"type": "bad_frame"})
            return out
        return []

    # -- rewind and fork
    def _points(self, sid):
        st, r = self.http.call("GET", f"/session/{sid}/rewind/snapshots", timeout=30)
        if st != 200 or not isinstance(r, dict):
            raise RuntimeError(_err(r, st))
        return [s for s in r.get("snapshots") or [] if isinstance(s, dict) and isinstance(s.get("promptId"), str)]

    def rewind_points(self, sid):
        out = []
        for s in self._points(sid):
            stats = _dict(s.get("diffStats"))
            out.append({"pid": s.get("daemonPromptId"), "files": _count(stats.get("filesChanged")),
                        "insertions": _count(stats.get("insertions")), "deletions": _count(stats.get("deletions"))})
        return out

    def rewind_paths(self, sid, pid):
        """The files the daemon says its snapshots from pid on changed (when it names them)."""
        points = self._points(sid)
        at = next((i for i, s in enumerate(points) if s.get("daemonPromptId") == pid), len(points))
        out = []
        for s in points[at:]:
            names = _dict(s.get("diffStats")).get("filesChanged")
            out += [p for p in names if isinstance(p, str)] if isinstance(names, list) else []
        return out

    def rewind(self, sid, pid, files=True):
        points = self._points(sid)
        at = next((i for i, s in enumerate(points) if s.get("daemonPromptId") == pid), -1)
        if at < 0:
            raise RuntimeError("That message can't be rewound to any more. Reload the session and try again.")
        # A rewind puts back only the files the turn it names changed, so to undo every later turn too each one is
        # rewound in turn, newest first; the last, the one asked for, is where the conversation ends up.
        steps = points[at:][::-1] if files else points[at:at + 1]
        changed, failed = [], []
        for s in steps:
            st, r = self.http.call("POST", f"/session/{sid}/rewind", {"promptId": s["promptId"], "rewindFiles": bool(files)},
                                   timeout=120, headers=self._hdr(sid))
            if st != 200 or not isinstance(r, dict):
                raise RuntimeError(_err(r, st))
            changed += [p for p in r.get("filesChanged") or [] if isinstance(p, str) and p not in changed]
            failed += [p for p in r.get("filesFailed") or [] if isinstance(p, str)]
        return {"files": changed, "failed": failed}

    def fork(self, sid, project, at):
        st, r = self.http.call("POST", f"/session/{sid}/branch", {"atRecordId": at}, timeout=120, headers=self._hdr(sid))
        if st not in (200, 201) or not isinstance(r, dict) or not r.get("sessionId"):
            raise RuntimeError(_err(r, st))
        return r["sessionId"]

    # -- projects and plugins
    def add_project(self, path):
        try:
            st, _ = self.http.call("POST", "/workspaces", {"cwd": path}, timeout=30)
        except AgentDown:
            return None     # it reads projects.json when it starts
        return st in (200, 201)

    def remove_project(self, path):
        try:
            # A project the daemon started with can't be dropped while it runs (409); it is left out at its next start.
            self.http.call("DELETE", "/workspaces/" + urllib.parse.quote(path, safe=""), timeout=30)
        except AgentDown:
            pass

    def _settings_path(self):
        return os.path.join(self.home or os.path.expanduser("~/.config/qwen-code"), "settings.json")

    def _read_settings(self):
        try:
            with open(self._settings_path()) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def plugins(self):
        out = []
        for name, c in (self._read_settings().get("mcpServers") or {}).items():
            if isinstance(c, dict) and name != code_web.SERVER_NAME:     # Shiel's own: not the user's to list
                out.append({"name": name, "command": c.get("command") or c.get("url") or c.get("httpUrl") or "",
                            "args": c.get("args") or [], "trust": c.get("trust") is True})
        return out

    def remove_plugin(self, name):
        if name == code_web.SERVER_NAME:
            return False        # Shiel's built-in web server stays
        s = self._read_settings()
        servers = s.get("mcpServers") or {}
        if name not in servers:
            return False
        del servers[name]
        s["mcpServers"] = servers
        tmp = self._settings_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._settings_path())
        return True

    def reload_plugins(self, project=None):
        try:
            self.http.call("POST", "/workspace/mcp/reload", {"cwd": project} if project else {}, timeout=30)
        except AgentDown:
            pass

    def changes_plugins(self, command):
        return bool(command) and bool(self._PLUGIN_CMD.search(command))
