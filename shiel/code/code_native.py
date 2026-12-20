"""Shiel's local, native coding harness adapter (code_agents.py interface).

Built specifically for small local models and designed to work with Shiel's Context Guard
(shiel/guard/ in api_proxy.py), code_policy approvals, code_sandbox OS sandboxing, and
code_web internet tools:

- Zero external CLI or Node.js dependencies: runs in-process and speaks OpenAI-compatible
  streaming /chat/completions directly to Shiel's API proxy (User-Agent: shiel-native/1 so
  Context Guard applies "full" protection from turn 1, plus X-Shiel-Context-Dir for freehand).
- Slim, cache-stable toolset: 4 core tools (run_command, read_file, edit_file, write_file),
  structured ask_user, and session-fixed optional web tools (web_search, fetch_url). No
  separate directory/glob/grep/todo schemas so prompt overhead stays minimal.
- The system prompt never changes after the first model call: it holds cwd, AGENTS.md and a sandbox note
  decided once (saved as "sandbox_note" in messages.json), and states the shell and plan rules for every mode.
  A change of permission mode or sandbox reaches the model as a "[Shiel: permission mode is now X.]" line
  ahead of the next user message ("announced" in messages.json tracks what it was told; user_chunk display
  text never carries it). exit_plan_mode (plan mode only) shows the plan as a permission frame with
  ui {"kind": "plan", "plan"} and intent.ask "plan"; the reply's "mode" (approve) or "feedback" (reject) goes back.
- Image attachments are stored in messages.json as {"type": "shiel_image", path, mime, name} references and
  turned into data: URIs only in the request payload (cached per path; a missing file becomes a text note).
- Byte-stable static system prompt with one-time cached AGENTS.md loading and an optional
  model-owned `.shiel/plan.md` working-plan convention for multi-step attention recitation
  (no <system-reminder> injections or dynamic timestamps).
- Every tool call emits a normalized code_policy.Intent permission frame and waits for Hub's
  decision (auto-approved or user-answered), so plan / manual / auto / full modes work
  identically to Claude Code and Qwen Code.
- Shell commands run inside code_sandbox.Box (macOS Seatbelt / Linux bwrap) with per-session
  temp dirs, mktemp shims, git identity, and sandbox-denial classification.
- Sessions persist frames in code_acp.Journal and message history alongside it so sessions
  list, resume, and sync offline across server restarts.
- read_file / edit_file / write_file run in the server process, so they enforce the same denials as the
  shell sandbox themselves (_protected_reason: SENSITIVE home paths, Shiel's data/config, other projects,
  other accounts' agent homes), read only bounded text (no binaries, 2 MB per call), and write atomically.
  _validate_tool_args rejects malformed calls with a failed tool frame before any permission prompt is sent.

Turn end: every turn closes with {"type": "turn_end", "reason": "complete"|"cancelled"|"error"}.
After MAX_TOOL_ROUNDS tool rounds the turn still ends with reason "complete" but adds
"stop_reason": "step_limit" (after a notice frame and one last tool-free-by-instruction model call that
asks for a final answer; its tool calls are dropped). WRAP_UP_ROUNDS rounds earlier the model gets a
status note appended to the last tool result. Before ending normally, a turn that changed files over at
least REVIEW_MIN_ROUNDS tool rounds gets one hidden user-role review note (REVIEW_BEFORE_FINISH) that
quotes the request and asks for checks of each requirement and its edge cases; then files this turn
created that look like scratch files (SCRATCH_PATTERNS) trigger one hidden user-role reminder; nothing is
deleted. Both notes are single "[Shiel: ...]" lines, which Context Guard treats as harness notes.

Runtime: a model request that fails to open (HTTP 429/502/503/504, connection reset, timeout, unreachable)
is retried up to MAX_API_RETRIES times with API_RETRY_DELAYS (or a Retry-After, capped), emitting an
unrecorded "notice" frame each time; a reply that has begun streaming is never retried. The proxy's
X-Shiel-Context-Size response header feeds the "context" frame after each model call. Shell commands start
through hostos (shell_argv, popen_group_kwargs, terminate_process_tree) so they work on Windows too. Idle
sessions are evicted by reap(idle_s) (the code_acp.Pool reaper); load() resumes them from the journal and
messages. A session whose sandbox is "required" never runs without one (open/load refuse, set_option keeps it on).

MCP and skills: a new session freezes the account's enabled MCP servers' tools (as mcp__<server>__<tool>
function schemas, via code_native_mcp and connectors_fn) and a skills index (st.skills_index) once; both
persist in messages.json and a resumed session reuses them verbatim. MCP calls ask like any "other" tool
(auto-approved only in full mode).

Rewind and fork (capabilities "rewind" and "fork", same adapter methods and frames as ClaudeAdapter):
every user turn gets pid = token_hex(8), carried on its user_chunk frame and (as "pid" and "branch") on its
turn_end frame, and recorded in messages.json as "turns": [{"pid", "idx"}] (idx = len(messages) before that turn's
user message). Before a tool edit (edit_file / write_file, via _atomic_write) first changes a real path in a turn,
the file is saved under <native_dir>/checkpoints/<sid>/<pid>/: manifest.json, a list of {"path": real path,
"existed": bool, "backup": "<n>.bak" blob name or null, "mode": int, "skipped": true when the file was over
MAX_CHECKPOINT_BYTES and not backed up}. Only tool edits are checkpointed, like Claude Code: files that run_command
(or anything else) changes are not put back. rewind_points(sid) -> [{"pid", "files", "insertions", "deletions"}]
(oldest first; changes since that turn, diffed against the earliest backup, capped). rewind(sid, pid, files=True)
refuses while a turn runs, restores the checkpoints of that turn and every later one (newest first; files that did
not exist are deleted; a skipped file is reported in "failed"), truncates messages, turns and the journal to before
that turn, drops the discarded checkpoints, then emits {"type": "rewound"} followed by the kept frames (permissions
settled) and returns {"files": [...], "failed": [...]}. fork(sid, project, at) copies messages, journal frames
(through the turn_end whose "branch" == at) and those turns' checkpoints into a new session; its sandbox note names
its own temp folder, the rest of the system prompt and the tool schemas are byte-identical to the parent's.

Standard library only.
"""
import base64
import difflib
import filecmp
import fnmatch
import hashlib
import http.client
import json
import os
import queue
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request

import hostos
from shiel.code import code_acp
from shiel.code import code_agents
from shiel.code import code_native_mcp
from shiel.code import code_policy
from shiel.code import code_sandbox
from shiel.code import code_web

USER_AGENT = "shiel-native/1"
MAX_TOOL_ROUNDS = 120
WRAP_UP_ROUNDS = 3  # tool rounds left when the model is told to start wrapping up
# Basenames (case-insensitive globs) that look like throwaway files; the harness only reminds the
# model about them once per turn and never deletes anything.
REVIEW_BEFORE_FINISH = True  # one hidden "check your work" note before a turn that changed files ends
REVIEW_MIN_ROUNDS = 3  # fewest tool rounds a turn needs before the review note applies
REVIEW_REQUEST_CHARS = 1500  # longest request quoted in the review note
SCRATCH_PATTERNS = ("check_*", "debug*", "scratch*", "tmp_*", "temp_*")
MAX_SCRATCH_LISTED = 10
STEP_LIMIT_FALLBACK = ("Stopped after {n} tool steps before finishing. The work above may be incomplete; "
                       "send a follow-up to continue.")
MAX_READ_LINES = 400
MAX_LINE_CHARS = 2000
MAX_OUTPUT_CHARS = 48000
DEFAULT_CMD_TIMEOUT = 120
MAX_CMD_TIMEOUT = 1800
MAX_AGENTS_MD_CHARS = 4000
# Environment names a command may inherit from the server. Everything else (API keys, tokens, SHIEL_*) stays out;
# the session's HOME, temp folder and PATH shims are added on top.
_CMD_ENV_PASS = frozenset({
    "PATH", "USER", "LOGNAME", "LANG", "LANGUAGE", "SHELL", "TERM", "TZ",
    "SystemRoot", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR",
})
MAX_READ_BYTES = 2 * 1024 * 1024       # most text one read_file call returns
MAX_COUNT_LINES = 200000               # read_file stops counting a file's lines here ("of 200000+")
MAX_COUNT_BYTES = 50 * 1024 * 1024     # ... or after scanning this much text
MAX_EDIT_BYTES = 10 * 1024 * 1024      # largest file edit_file (and its diff preview) will load
BINARY_PROBE_BYTES = 8192
MAX_CHECKPOINT_BYTES = 10 * 1024 * 1024   # larger files are not backed up for Rewind (reported as not restorable)
DIFF_MAX_BYTES = 1024 * 1024               # rewind_points diffs files up to this size ...
DIFF_MAX_LINES = 5000                      # ... and this many lines; beyond it the +/- counts are a rough estimate
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MODE_NOTE = re.compile(r"\[Shiel: permission mode is now (\w+)\.\]")
_SANDBOX_NOTE = re.compile(r"\[Shiel: sandbox is (off for this session|on again)\.\]")
MAX_API_RETRIES = 3  # retries of a model request that failed to open (never after the reply began)
API_RETRY_DELAYS = (1.0, 3.0, 8.0)  # seconds before retry 1, 2, 3
API_RETRY_AFTER_CAP = 15.0  # longest Retry-After the harness waits for
RETRY_STATUSES = (429, 502, 503, 504)

# Slim OpenAI tool schemas tuned for small local models.
CORE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command in the project directory (search, git, tests, builds, scripts).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                    "timeout_s": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_CMD_TIMEOUT,
                        "description": f"Timeout in seconds (default {DEFAULT_CMD_TIMEOUT}, max {MAX_CMD_TIMEOUT}).",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file with 1-indexed line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (relative to project root or absolute)."},
                    "offset": {"type": "integer", "minimum": 1, "description": "First line to read (1-indexed, default 1)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Max lines to read (default 400)."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact string in an existing file. Read the file first so old_string matches verbatim.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path."},
                    "old_string": {"type": "string", "description": "Exact existing text to replace."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false; requires unique match when false)."},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a new file or overwrite an existing file with the given content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path."},
                    "content": {"type": "string", "description": "Complete file contents."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "Ask the user one or more clarifying questions when requirements are ambiguous.",
            "parameters": {
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "question": {"type": "string"},
                                "header": {"type": "string"},
                                "options": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "label": {"type": "string"},
                                            "description": {"type": "string"},
                                        },
                                        "required": ["label"],
                                    },
                                },
                                "multiSelect": {"type": "boolean"},
                            },
                            "required": ["question"],
                        },
                    },
                },
                "required": ["questions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "exit_plan_mode",
            "description": "In plan mode, present your finished plan for the user to approve. Don't use outside plan mode.",
            "parameters": {
                "type": "object",
                "properties": {
                    "plan": {"type": "string", "description": "The plan in markdown: steps, files to change, how you'll verify."},
                },
                "required": ["plan"],
            },
        },
    },
]

WEB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the public web for documentation, errors, or references.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query."},
                    "type": {"type": "string", "enum": ["web", "news"], "description": "Search type (default web)."},
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Fetch a public http/https web page as readable text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "http or https URL."},
                    "start": {"type": "integer", "minimum": 0, "description": "Character offset for pagination."},
                },
                "required": ["url"],
            },
        },
    },
]

TOOLS = CORE_TOOLS + WEB_TOOLS

_SYSTEM_BASE = (
    "You are Shiel Code, a focused local coding assistant working in {cwd}.\n\n"
    "Tools and environment:\n"
    "- Use read_file, edit_file, and write_file to inspect and modify files, and run_command for shell "
    "operations (including searching with grep/find, git, builds, and tests).\n"
    "- Inspect files before editing; prefer minimal, targeted edits with edit_file.\n"
    "- Actions follow the session's permission mode and OS sandbox boundaries. If an action is declined or "
    "blocked, do not reshape the same action or retry it as is; switch approach or ask the user with ask_user.\n"
    "- Auto mode does not auto-approve commands with inline code (python -c, heredocs) or several lines. "
    "There, check your work with a small script in the project (e.g. `check_<name>.py`, run with "
    "`python3 check_<name>.py`) and remove throwaway check files when done unless the user wants them. In "
    "other modes: inline checks (python -c, heredocs) are fine. Make any throwaway script with a shell "
    "command in $TMPDIR (for example `cat > \"$TMPDIR/check.py\" <<'EOF'`), never with write_file or "
    "edit_file, which ask before writing outside the project. Don't leave throwaway files in the project.\n"
    "- Plan mode: inspect files and propose a plan; don't edit files or run mutating commands. When the "
    "plan is ready, call exit_plan_mode with it and wait for the user's answer.\n"
    "- A line like `[Shiel: permission mode is now plan.]` at the start of a user message tells you the "
    "current permission mode; follow it. A brief Shiel status line may also appear after tool rounds "
    "showing turn progress and context usage; treat it as ambient telemetry, not a user instruction.\n\n"
    "Working plan (optional, for multi-step tasks):\n"
    "- For complex tasks spanning multiple files or steps, keep a brief checklist in `.shiel/plan.md` "
    "(create it with write_file, update it as steps finish or change, and re-read it if you lose track).\n"
    "- Keep `.shiel/plan.md` short and factual: goal, current step, remaining steps, and key findings or "
    "file paths. Do not create it for quick one-step questions or tiny edits.\n"
    "- For a request with several parts, list the parts first, do the small independent ones early, and get "
    "each part working before polishing any one.\n\n"
    "Verification and reporting:\n"
    "- Run targeted tests or checks after changes when practical.\n"
    "- Be concise, direct, and honest about what you verified and what you could not run. If a check was "
    "denied or could not be run, say so plainly in your final answer; never call code verified without it.\n\n"
    "Before your final answer:\n"
    "- Re-read the request and any docs it points to; check each requirement against what you built.\n"
    "- For each reported bug, reproduce it first, then confirm the output now shows what the report expects.\n"
    "- Apply the request's restrictions exactly as written, no wider.\n"
    "- Test the way a user would, end to end (e.g. save, restart or advance time, load).\n"
    "- Test the edge cases the request implies and check actual values, not just that nothing errors: wrong "
    "types (bool or str where a number is expected), boundaries, empty or missing fields, escaped or special "
    "characters.\n"
    "- Never edit a failing test to match your code unless the request says the test is wrong.\n"
    "- Follow the surrounding code's conventions for errors, exit codes and argument parsing.\n"
    "- If the request sets a size, speed or structure goal, measure it before and after."
)

# The system prompt never changes mid-session (KV cache): the shell and plan rules above cover every mode.
# What the model learns about the current mode and sandbox comes as a "[Shiel: ...]" line on a user message.


def _owner_hash(owner):
    return hashlib.sha256(str(owner or "local").encode("utf-8")).hexdigest()[:16]


def _append_to_last_tool(st, note):
    """Adds a status note to the newest tool result (no new message: roles and prompt cache stay valid)."""
    if st.messages and st.messages[-1].get("role") == "tool":
        st.messages[-1]["content"] = str(st.messages[-1].get("content") or "") + note


def _top_level_files(cwd):
    try:
        return {n for n in os.listdir(cwd) if os.path.isfile(os.path.join(cwd, n))}
    except OSError:
        return set()


def _is_scratch_name(name):
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pat) for pat in SCRATCH_PATTERNS)


def _note_created(st, tc, created):
    """Records a write_file target that does not exist yet (called before the write runs)."""
    try:
        args = json.loads(tc["arguments"]) if tc["arguments"] else {}
        path = _resolve_path(st.cwd, args.get("path"))
    except Exception:  # noqa: BLE001
        return
    if not os.path.exists(path):
        created.add(os.path.realpath(path))


def _review_note(user_msg):
    """One-line hidden note asking the model to check its work against this turn's request (text only)."""
    content = user_msg.get("content")
    if isinstance(content, list):
        content = " ".join(str(p.get("text") or "") for p in content
                           if isinstance(p, dict) and p.get("type") == "text")
    request = " ".join(str(content or "").split())
    if len(request) > REVIEW_REQUEST_CHARS:
        request = request[:REVIEW_REQUEST_CHARS] + "…"
    return (
        f'[Shiel: before you finish, check your work against the request. The request was: "{request}". '
        "Re-read any docs it names. For each requirement, name the check that shows it works. For each reported bug, "
        "re-run its reproduction and check the output is what the report expects. For anything "
        "not checked yet, and for the edge cases it implies (wrong input types, boundaries, empty or "
        "missing values, special or escaped characters, a save-and-load round trip), run a check now and "
        "fix what fails. Then give your final answer.]")


def _scratch_names(st, created, start_files):
    """Sorted project-relative names of surviving scratch-looking files this turn created."""
    cwd = os.path.realpath(st.cwd)
    tmp = os.path.realpath(st.tmp) if st.tmp else None
    cands = set(created)
    for n in _top_level_files(cwd) - start_files:
        cands.add(os.path.join(cwd, n))
    out = []
    for p in cands:
        real = os.path.realpath(p)
        if tmp and (real == tmp or real.startswith(tmp + os.sep)):
            continue
        if not real.startswith(cwd + os.sep) or not os.path.isfile(real):
            continue
        rel = os.path.relpath(real, cwd)
        if rel == os.path.join(".shiel", "plan.md") or not _is_scratch_name(os.path.basename(rel)):
            continue
        out.append(rel)
    return sorted(out)[:MAX_SCRATCH_LISTED]


def _resolve_path(cwd, raw):
    if not isinstance(raw, str) or not raw.strip():
        return os.path.realpath(cwd)
    p = os.path.expanduser(raw.strip())
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.normpath(p)


def _short_path(cwd, path):
    try:
        rel = os.path.relpath(path, cwd)
        if not rel.startswith(".."):
            return rel
    except ValueError:
        pass
    return path


def _clip(text, limit=MAX_OUTPUT_CHARS):
    text = str(text or "")
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return f"{text[:half]}\n\n... [{omitted} characters omitted] ...\n\n{text[-half:]}"


def _load_agents_md(cwd):
    """Read repo AGENTS.md once at session creation (capped for KV-cache stability)."""
    path = os.path.join(cwd, "AGENTS.md")
    # The server reads this outside the sandbox, so a symlink (made by the agent or shipped in a cloned repo)
    # must never lead it to a file the project cannot reach. Refuse links, and refuse non-regular files.
    try:
        if os.path.islink(path):
            return ""
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
            fd = None
            text = f.read(MAX_AGENTS_MD_CHARS + 1)
    except (OSError, ValueError):
        return ""
    finally:
        if fd is not None:
            os.close(fd)
    text = text.strip()
    if not text:
        return ""
    if len(text) > MAX_AGENTS_MD_CHARS:
        return text[:MAX_AGENTS_MD_CHARS].rstrip() + "\n... [AGENTS.md truncated]"
    return text


def _close_dangling_tool_calls(st):
    """Answers every tool call in the last assistant message that has no tool message after it (a Stop or an
    error mid-round), so the history never holds unanswered ids; strict upstreams reject those with a 400.
    Idempotent. Returns True when it added messages."""
    msgs = st.messages
    last = None
    for i in range(len(msgs) - 1, -1, -1):
        if isinstance(msgs[i], dict) and msgs[i].get("role") == "assistant":
            last = i
            break
    if last is None or not msgs[last].get("tool_calls"):
        return False
    answered = {m.get("tool_call_id") for m in msgs[last + 1:] if isinstance(m, dict) and m.get("role") == "tool"}
    added = False
    for tc in msgs[last]["tool_calls"]:
        tid = tc.get("id") if isinstance(tc, dict) else None
        if not tid or tid in answered:
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        msgs.append({"role": "tool", "tool_call_id": tid, "name": str(fn.get("name") or ""),
                     "content": "Cancelled by user."})
        added = True
    return added


def _format_questions(raw_qs):
    out = []
    for q in raw_qs if isinstance(raw_qs, list) else []:
        if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q["question"].strip():
            continue
        opts = []
        for o in q.get("options") if isinstance(q.get("options"), list) else []:
            if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"].strip():
                opts.append({"label": o["label"].strip(), "description": str(o.get("description") or "").strip()})
            elif isinstance(o, str) and o.strip():
                opts.append({"label": o.strip(), "description": ""})
        out.append({
            "question": q["question"].strip(),
            "header": str(q.get("header") or "").strip()[:40],
            "options": opts,
            "multiSelect": bool(q.get("multiSelect")),
        })
    return out


def _denial_note(intent, cwd):
    """Text for a declined tool call: says why when the command is one auto mode never approves."""
    why = code_policy.command_block_reason(intent.command, cwd) if intent.kind == "execute" else None
    if why == "lines":
        return ("Not approved. Commands with several lines or heredocs are not auto-approved; put the code in a "
                "script file in the project and run that.")
    if why == "inline_code":
        return ("Not approved. Commands with inline code (-c, -e) are not auto-approved; put the code in a "
                "script file in the project and run that.")
    note = "Denied."
    if intent.kind == "edit" and intent.builtin and intent.paths and not all(
            code_sandbox._inside(os.path.realpath(p), os.path.realpath(cwd)) for p in intent.paths):
        note += (" Editor tools can't write outside the project without approval; make scratch files with a "
                 "shell command in $TMPDIR instead.")
    return note


class _NativeSession:
    def __init__(self, sid, project, cwd, owner, tmp, home_dir, model="", effort="xhigh", mode="manual",
                 sandbox=True, web_enabled=True, agents_md=""):
        self.id = sid
        self.project = project
        self.cwd = cwd
        self.owner = owner or "local"
        self.tmp = tmp
        self.home_dir = home_dir
        self.model = model
        self.effort = effort
        self.mode = mode
        self.sandbox = sandbox
        self.web_enabled = bool(web_enabled)
        self.agents_md = str(agents_md or "")
        self.messages = []           # OpenAI chat messages (excluding system prompt)
        self.events = queue.Queue()
        self.lock = threading.Lock()
        self.busy = False
        self.closed = False
        self.cancel_ev = threading.Event()
        self.pending = {}            # rid -> {"ev": Event, "allow": bool, "answers": dict|None, "reply": dict|None}
        self.active_proc = None      # subprocess.Popen while run_command is executing
        self.active_resp = None      # http response while streaming
        self.attachments = {}        # attachmentId -> {"path", "ctype", "name"}
        self.created_at = time.time()
        self.last_active = self.created_at  # reap() evicts a quiet session after the idle limit
        self.ctx_size = 0            # model context window from X-Shiel-Context-Size (0 = unknown)
        self.mcp_tools = []          # frozen OpenAI schemas of the MCP tools (code_native_mcp), fixed for the session
        self.mcp_map = {}            # schema name -> [server key, real tool name]
        self.mcp_clients = {}        # server key -> live client (closed on delete / shutdown / reap)
        self.skills_index = ""       # frozen skills index text for the system prompt
        self.mcp_notices = []        # discovery problems, emitted once after the session exists
        self.announced = {"mode": None, "sandbox": None}  # what the model was last told (saved with messages)
        self.sandbox_note = None     # None = not decided yet; else the sandbox prompt text ("" = none), fixed once
        self.image_cache = {}        # attachment path -> data URI, so each image is read and encoded once
        self.tool_progress = None    # callable(text) while a tool runs: streams live output to the UI
        self.turns = []              # [{"pid", "idx"}]: one per user turn; idx = len(messages) before its user message
        self.cur_pid = None          # pid of the running turn (file checkpoints go under it)
        self.ckpt_seen = set()       # real paths already checkpointed in the running turn


class NativeAdapter:
    """Shiel's local, native coding harness implementing the code_agents.py adapter interface."""

    name = "native"
    label = "Shiel Code"
    description = "Shiel's local native coding harness, tuned for local models with Context Guard and OS sandboxing."
    service = None
    reports_usage = True
    capabilities = {
        "resume": True,
        "list": True,
        "delete": True,
        "models": True,
        "images": True,
        "plan": True,
        "rewind": True,
        "fork": True,
        "sandbox": True,
        "options": {"effort": ["none", "low", "high", "xhigh"]},
    }

    def __init__(self, state_dir, credentials=None, sandbox=None, http_stream=None, web_call=None, web_enabled=True,
                 pool=None, connectors_fn=None, mcp_factory=None):
        """
        connectors_fn: callable(owner) -> {"mcp_servers": {...}, "skills": [...]} (code_native_mcp); new sessions
                     freeze the enabled servers' tools and a skills index from it.
        mcp_factory: optional test hook(server key, config) -> client with list_tools/call_tool/close.
        state_dir:   root directory for native harness state (usually ~/.config/shiel/code-agents).
        credentials: callable(owner) -> {"base_url", "api_key", "model", ...}.
        sandbox:     code_sandbox.Box (or None for unsandboxed in tests).
        http_stream: optional test hook(url, headers, payload, cancel_ev) -> iterator of parsed SSE dicts.
        web_call:    optional test hook(name, args) -> MCP tool result dict (defaults to code_web.call_tool).
        web_enabled: whether new sessions expose web_search and fetch_url (fixed per session for KV cache).
        pool:        optional code_acp.Pool; its reaper calls reap(idle_s) on this adapter.
        A test http_stream may yield {"_shiel_ctx_size": N} to stand in for the X-Shiel-Context-Size header.
        """
        self.root = os.path.realpath(os.path.expanduser(state_dir))
        self.native_dir = os.path.join(self.root, "native")
        self.journal = code_acp.Journal(os.path.join(self.native_dir, "journal"))
        self.tmp_root = os.path.join(self.native_dir, "tmp")
        self.homes_root = os.path.join(self.native_dir, "homes")
        self.shims_dir = os.path.join(self.native_dir, "shims")
        self.relays_dir = os.path.join(self.native_dir, "relays")
        os.makedirs(self.tmp_root, mode=0o700, exist_ok=True)
        os.makedirs(self.homes_root, mode=0o700, exist_ok=True)
        self._credentials = credentials or (lambda owner: {"base_url": "http://127.0.0.1:8081/v1", "api_key": None, "model": "qwen4-35b-a3b"})
        self.sandbox = sandbox
        self._http_stream = http_stream
        self._web_call = web_call or code_web.call_tool
        self._web_enabled = bool(web_enabled)
        self._connectors_fn = connectors_fn
        self._mcp_factory = mcp_factory or code_native_mcp.default_factory
        self._sessions = {}
        self._lock = threading.Lock()
        if pool is not None:
            pool.watch(self)

    # -- health & metadata
    def ping(self):
        return True

    def health(self):
        return True, "native"

    def home(self, owner):
        d = os.path.join(self.homes_root, _owner_hash(owner))
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    def protection(self, sid=None):
        if self.sandbox is None:
            return {"on": False, "backend": None, "label": "Not protected",
                    "detail": "Sandbox is not configured for this session."}
        with self._lock:
            st = self._sessions.get(sid) if sid else None
        if st is not None and not st.sandbox:
            return {"on": False, "backend": self.sandbox.have, "label": "Not protected",
                    "detail": "Sandbox was turned off for this session; only approvals restrict it."}
        return self.sandbox.describe()

    # -- message persistence
    def _msg_path(self, sid):
        safe = re.sub(r"[^A-Za-z0-9_-]", "", str(sid))[:80] or "session"
        return os.path.join(self.journal.root, f"{safe}.messages.json")

    def _save_messages(self, st):
        if st.closed:  # a deleted session must not be written back by its still-running turn
            return
        path = self._msg_path(st.id)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        data = {
            "project": st.project,
            "cwd": st.cwd,
            "owner": st.owner,
            "model": st.model,
            "effort": st.effort,
            "web_enabled": st.web_enabled,
            "agents_md": st.agents_md,
            "mcp_tools": st.mcp_tools,
            "mcp_map": st.mcp_map,
            "skills_index": st.skills_index,
            "announced": st.announced,
            "sandbox_note": st.sandbox_note,
            "turns": st.turns,
            "messages": st.messages,
        }
        self._write_messages(path, data)

    @staticmethod
    def _write_messages(path, data):
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            pass

    def _load_messages(self, sid):
        try:
            with open(self._msg_path(sid), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    # -- session lifecycle
    def _make_session(self, sid, project, cwd, owner, prefs=None, agents_md=None, saved=None):
        prefs = prefs if isinstance(prefs, dict) else {}
        creds = self._credentials(owner)
        tmp = code_sandbox.tmp_dir(self.tmp_root, sid)
        hdir = self.home(owner)
        # Ensure git identity exists in agent home
        gc = os.path.join(hdir, ".gitconfig")
        if not os.path.exists(gc):
            try:
                with open(gc, "w", encoding="utf-8") as f:
                    f.write(code_sandbox.git_identity(owner))
            except OSError:
                pass
        model = prefs.get("model") or creds.get("model") or "qwen4-35b-a3b"
        effort = prefs.get("effort") or "xhigh"
        mode = prefs.get("mode") or "manual"
        sbx = prefs.get("sandbox", True) if isinstance(prefs.get("sandbox"), bool) else True
        if self.sandbox is not None and self.sandbox.settings["mode"] == "required":
            sbx = True  # an admin requires the sandbox: a session can't opt out
        web_on = prefs.get("web_enabled") if isinstance(prefs.get("web_enabled"), bool) else self._web_enabled
        amd = _load_agents_md(cwd) if agents_md is None else str(agents_md)
        st = _NativeSession(
            sid, project, cwd, owner, tmp, hdir,
            model=model, effort=effort, mode=mode, sandbox=sbx,
            web_enabled=web_on, agents_md=amd,
        )
        self._attach_connectors(st, saved)
        return st

    def _attach_connectors(self, st, saved=None):
        """Freezes the session's MCP tools and skills index: from `saved` (a resumed session's messages.json,
        reused verbatim) or, for a new session, from connectors_fn(owner) (discovery; problems go to
        st.mcp_notices, which open() emits once the session exists)."""
        if isinstance(saved, dict) and isinstance(saved.get("mcp_tools"), list):
            st.mcp_tools = saved["mcp_tools"]
            st.mcp_map = saved.get("mcp_map") if isinstance(saved.get("mcp_map"), dict) else {}
            st.skills_index = saved.get("skills_index") if isinstance(saved.get("skills_index"), str) else ""
            return
        if saved is not None or not self._connectors_fn:
            return
        try:
            conn = self._connectors_fn(st.owner) or {}
        except Exception:  # noqa: BLE001
            return
        if not isinstance(conn, dict):
            return
        servers = conn.get("mcp_servers") if isinstance(conn.get("mcp_servers"), dict) else {}
        if servers:
            try:
                st.mcp_tools, st.mcp_map, st.mcp_notices = code_native_mcp.discover(
                    servers, self._mcp_factory, st.mcp_clients)
            except Exception as e:  # noqa: BLE001
                st.mcp_notices = [f"MCP servers couldn't be set up: {e}"]
        try:
            st.skills_index = code_native_mcp.sync_skills(conn.get("skills"), st.home_dir)
        except Exception:  # noqa: BLE001
            st.skills_index = ""

    def open(self, project, prefs=None, owner=None, cwd=None):
        if self.sandbox is not None:
            self.sandbox.check()  # code_sandbox.Refused when a sandbox is required and missing
        sid = secrets.token_hex(16)
        work_cwd = os.path.realpath(cwd or project)
        real_proj = os.path.realpath(project)
        st = self._make_session(sid, real_proj, work_cwd, owner or "local", prefs)
        with self._lock:
            self._sessions[sid] = st
        now = time.time()
        self.journal.create(sid, {
            "id": sid,
            "agent": self.name,
            "project": real_proj,
            "owner": st.owner,
            "title": "New session",
            "created": now,
            "updated": now,
        })
        self._save_messages(st)
        for text in st.mcp_notices:
            self._emit(st, {"type": "notice", "text": text})
        st.mcp_notices = []
        return sid, real_proj

    def load(self, sid, project):
        real_proj = os.path.realpath(project)
        with self._lock:
            existing = self._sessions.get(sid)
        if existing and not existing.closed:
            existing.last_active = time.time()
            return self.journal.frames(sid), existing.project
        if self.sandbox is not None:
            self.sandbox.check()
        saved = self._load_messages(sid)
        owner = saved.get("owner") or "local"
        work_cwd = saved.get("cwd") if (isinstance(saved.get("cwd"), str) and os.path.isdir(saved["cwd"])) else real_proj
        proj = saved.get("project") if (isinstance(saved.get("project"), str) and os.path.isdir(saved["project"])) else real_proj
        load_prefs = {"model": saved.get("model"), "effort": saved.get("effort")}
        if isinstance(saved.get("web_enabled"), bool):
            load_prefs["web_enabled"] = saved["web_enabled"]
        saved_amd = saved.get("agents_md") if isinstance(saved.get("agents_md"), str) else None
        st = self._make_session(sid, proj, work_cwd, owner, load_prefs, agents_md=saved_amd, saved=saved)
        if isinstance(saved.get("messages"), list):
            st.messages = saved["messages"]
        st.turns = self._clean_turns(saved.get("turns"), len(st.messages))
        if isinstance(saved.get("announced"), dict):
            st.announced = {"mode": saved["announced"].get("mode"), "sandbox": saved["announced"].get("sandbox")}
        if isinstance(saved.get("sandbox_note"), str):
            st.sandbox_note = saved["sandbox_note"]   # byte-identical system prompt after a resume
        with self._lock:
            self._sessions[sid] = st
        raw_frames = self.journal.frames(sid)
        history = []
        for f in raw_frames:
            d = dict(f)
            if d.get("type") == "permission":
                if isinstance(d.get("intent"), dict):
                    d["intent"] = code_policy.Intent(**{k: v for k, v in d["intent"].items()
                                                        if k in code_policy.Intent.__dataclass_fields__})
                d["settled"] = True
            history.append(d)
        return history, proj

    def list(self, project):
        real_proj = os.path.realpath(project)
        items = self.journal.sessions(real_proj)
        with self._lock:
            sessions = dict(self._sessions)
        out = []
        for m in items:
            sid = m["id"]
            st = sessions.get(sid)
            is_live = bool(st and not st.closed)
            out.append({
                "id": sid,
                "title": m.get("title") or "New session",
                "updatedAt": code_acp._iso(m.get("updated")),
                "busy": bool(is_live and st.busy),
                "live": is_live,
            })
        return out

    def delete(self, sid, project):
        with self._lock:
            st = self._sessions.pop(sid, None)
        if st:
            st.closed = True
            st.cancel_ev.set()
            self._abort_active(st)
            st.events.put({"type": "session_end"})
            code_native_mcp.close_all(st)
        self._remove_tmp(st.tmp if st else self._tmp_path(sid))
        self.journal.delete(sid)
        try:
            os.remove(self._msg_path(sid))
        except OSError:
            pass
        shutil.rmtree(self._ckpt_dir(sid), ignore_errors=True)
        return True

    def _tmp_path(self, sid):
        """Where code_sandbox.tmp_dir(self.tmp_root, sid) puts a session's temp folder, without creating it."""
        return os.path.join(self.tmp_root, hashlib.sha256(str(sid).encode()).hexdigest()[:16])

    def _remove_tmp(self, path):
        """Deletes a session's temp folder; never anything outside self.tmp_root."""
        if not path:
            return
        root = os.path.realpath(self.tmp_root)
        real = os.path.realpath(path)
        if real == root or not real.startswith(root + os.sep):
            return
        shutil.rmtree(real, ignore_errors=True)

    def reap(self, idle_s):
        """Evicts sessions that are idle past idle_s (not busy, nothing awaiting an answer). Journal and
        messages stay, so load() resumes them. The Pool's reaper thread calls this."""
        now = time.time()
        with self._lock:
            sessions = list(self._sessions.values())
        for st in sessions:
            with st.lock:
                if st.busy or st.pending or st.closed or now - st.last_active <= idle_s:
                    continue
                st.closed = True
            with self._lock:
                if self._sessions.get(st.id) is st:
                    del self._sessions[st.id]
            st.cancel_ev.set()
            self._abort_active(st)
            st.events.put({"type": "session_end"})
            code_native_mcp.close_all(st)

    def shutdown(self):
        with self._lock:
            all_s = list(self._sessions.values())
            self._sessions.clear()
        for st in all_s:
            st.closed = True
            st.cancel_ev.set()
            self._abort_active(st)
            st.events.put({"type": "session_end"})
            code_native_mcp.close_all(st)

    # -- settings
    def _get(self, sid):
        with self._lock:
            st = self._sessions.get(sid)
        if not st or st.closed:
            raise RuntimeError("This session isn't open.")
        return st

    def set_model(self, sid, model):
        st = self._get(sid)
        if isinstance(model, str) and model.strip():
            st.model = model.strip()

    def set_option(self, sid, key, value):
        st = self._get(sid)
        if key == "effort" and value in ("none", "low", "high", "xhigh"):
            st.effort = value
        elif key == "mode" and value in code_policy.SESSION_MODES:
            st.mode = value
        elif key == "sandbox" and isinstance(value, bool):
            if value is False and self.sandbox is not None and self.sandbox.settings["mode"] == "required":
                return  # an admin requires the sandbox; like Claude Code, the option is ignored
            st.sandbox = value

    # -- attachments
    def attach(self, sid, data, ctype, name):
        st = self._get(sid)
        aid = "att-" + secrets.token_hex(6)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "file"))[:100] or "file"
        dest = os.path.join(st.tmp, f"{aid}-{safe_name}")
        with open(dest, "wb") as f:
            f.write(data)
        st.attachments[aid] = {"path": dest, "ctype": ctype or "application/octet-stream", "name": name or safe_name}
        return {"attachmentId": aid, "type": "attachment", "mimeType": ctype, "name": name or safe_name}

    # -- event stream
    def events(self, sid, stopped):
        st = self._get(sid)
        while not stopped() and not st.closed:
            try:
                f = st.events.get(timeout=0.5)
            except queue.Empty:
                continue
            yield f
            if f.get("type") == "session_end":
                return

    def _emit(self, st, frame, record=True):
        if record and frame.get("type") not in ("usage", "context", "session_end"):
            to_save = dict(frame)
            if isinstance(to_save.get("intent"), code_policy.Intent):
                to_save["intent"] = to_save["intent"].as_dict()
            if not st.closed:
                self.journal.append(st.id, to_save)
        st.last_active = time.time()
        st.events.put(frame)

    # -- approvals & cancellation
    def answer(self, sid, rid, allow, answers=None, reply=None):
        st = self._get(sid)
        with st.lock:
            req = st.pending.get(rid)
        if not req:
            return False
        st.last_active = time.time()
        req["allow"] = bool(allow)
        req["answers"] = answers
        req["reply"] = reply
        req["ev"].set()
        return True

    def cancel(self, sid):
        with self._lock:
            st = self._sessions.get(sid)
        if not st:
            return False
        st.cancel_ev.set()
        self._abort_active(st)
        with st.lock:
            for req in st.pending.values():
                req["allow"] = False
                req["ev"].set()
        return True

    def _abort_active(self, st):
        proc = st.active_proc
        if proc is not None and proc.poll() is None:
            hostos.terminate_process_tree(proc)
        resp = st.active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    # -- prompting
    def prompt(self, sid, blocks):
        st = self._get(sid)
        with st.lock:
            if st.busy:
                raise RuntimeError("Wait for the current reply to finish, or stop it first.")
            st.busy = True
            st.last_active = time.time()
            st.cancel_ev.clear()
        threading.Thread(target=self._run_turn, args=(st, list(blocks)), daemon=True,
                         name=f"native-{sid[:8]}").start()
        return {}

    def _build_user_message(self, st, blocks):
        texts = []
        display_parts = []
        image_parts = []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                t = str(b.get("text") or "")
                texts.append(t)
                display_parts.append(str(b.get("display_text") if b.get("display_text") is not None else t))
            elif b.get("attachmentId") and b["attachmentId"] in st.attachments:
                att = st.attachments[b["attachmentId"]]
                ctype = att["ctype"]
                if ctype.startswith("image/"):
                    # a reference, not the bytes: messages.json is rewritten after every tool call
                    if os.path.isfile(att["path"]):
                        image_parts.append({"type": "shiel_image", "path": att["path"], "mime": ctype,
                                            "name": att["name"]})
                else:
                    texts.append(f"[Attached file: {att['name']} at {att['path']}]")
                display_parts.append(f"[{att['name']}]")
        prompt_text = "\n\n".join(x for x in texts if x).strip()
        display_text = "\n\n".join(x for x in display_parts if x).strip()
        if image_parts:
            content = ([{"type": "text", "text": prompt_text}] if prompt_text else []) + image_parts
        else:
            content = prompt_text
        return {"role": "user", "content": content}, display_text

    def _system_prompt(self, st):
        """Depends only on what is fixed for the session (cwd, AGENTS.md, whether the sandbox note applies),
        never on the mode, so toggling mode or sandbox keeps the KV cache. The sandbox note is decided on the
        first call and saved with the messages."""
        if st.sandbox_note is None:
            s_note = ""
            if self.sandbox and self.sandbox.active and st.sandbox:
                s_note = self.sandbox.note(st.tmp) or ""
            st.sandbox_note = s_note
        parts = [_SYSTEM_BASE.format(cwd=st.cwd)]
        if st.sandbox_note:
            parts.append(st.sandbox_note)
        if st.agents_md:
            parts.append(f"Project instructions (AGENTS.md):\n{st.agents_md}")
        if st.skills_index:  # frozen at session creation and saved, like agents_md
            parts.append("Skills (read a skill's SKILL.md before a task it matches):\n" + st.skills_index)
        return "\n\n".join(parts)

    @staticmethod
    def _state_notes(st):
        """Harness lines for what changed since the model was last told (mode, sandbox); records them as
        announced. The first turn announces the starting mode and a sandbox that is off."""
        notes = []
        if st.announced.get("mode") != st.mode:
            notes.append(f"[Shiel: permission mode is now {st.mode}.]")
            st.announced["mode"] = st.mode
        cur = bool(st.sandbox)
        was = st.announced.get("sandbox")
        if was != cur:
            if was is not None or not cur:
                notes.append("[Shiel: sandbox is on again.]" if cur else "[Shiel: sandbox is off for this session.]")
            st.announced["sandbox"] = cur
        return "\n".join(notes)

    @staticmethod
    def _with_note(msg, note):
        """Copy of a user message with the harness note ahead of its text (text or part-list content)."""
        if not note:
            return msg
        content = msg.get("content")
        if isinstance(content, list):
            parts = list(content)
            if parts and isinstance(parts[0], dict) and parts[0].get("type") == "text":
                parts[0] = dict(parts[0], text=note + "\n\n" + str(parts[0].get("text") or ""))
            else:
                parts.insert(0, {"type": "text", "text": note})
            return dict(msg, content=parts)
        return dict(msg, content=note + ("\n\n" + content if content else ""))

    def _tools_for(self, st):
        base = TOOLS if st.web_enabled else CORE_TOOLS
        return base + st.mcp_tools if st.mcp_tools else base

    def _run_turn(self, st, blocks):
        reason = "complete"
        stop_reason = None
        err_msg = None
        pid = None
        try:
            user_msg, display_text = self._build_user_message(st, blocks)
            self._emit(st, {"type": "turn_start"})
            if display_text:
                pid = secrets.token_hex(8)
                st.turns.append({"pid": pid, "idx": len(st.messages)})
                st.cur_pid, st.ckpt_seen = pid, set()
                self._emit(st, {"type": "user_chunk", "text": display_text, "pid": pid})
                if not st.messages:
                    title = " ".join(display_text.split())[:80]
                    self.journal.update(st.id, title=title or "New session", updated=time.time())
            self._system_prompt(st)  # fixes the sandbox note before the first save
            _close_dangling_tool_calls(st)  # heals sessions saved before an abort left calls unanswered
            st.messages.append(self._with_note(user_msg, self._state_notes(st)))
            self._save_messages(st)

            start_files = _top_level_files(st.cwd)
            created = set()
            nudged = False
            reviewed = False
            changed = False
            for rnd in range(MAX_TOOL_ROUNDS):
                if st.cancel_ev.is_set() or st.closed:
                    reason = "cancelled"
                    break
                assistant_msg, tool_calls = self._call_model(st)
                if st.cancel_ev.is_set() or st.closed:
                    reason = "cancelled"
                    break
                st.messages.append(assistant_msg)
                self._save_messages(st)
                if not tool_calls:
                    if (REVIEW_BEFORE_FINISH and changed and not reviewed and rnd >= REVIEW_MIN_ROUNDS
                            and rnd < MAX_TOOL_ROUNDS - WRAP_UP_ROUNDS - 1):
                        reviewed = True
                        st.messages.append({"role": "user", "content": _review_note(user_msg)})
                        self._save_messages(st)
                        continue
                    names = [] if (nudged or rnd >= MAX_TOOL_ROUNDS - 1) else \
                        _scratch_names(st, created, start_files)
                    if names:
                        nudged = True
                        st.messages.append({"role": "user", "content": (
                            "[Shiel: these files you created this turn look like scratch files and "
                            f"still exist: {', '.join(names)}. Delete the ones the user did not ask for, "
                            "or say in your final answer why they stay.]")})
                        self._save_messages(st)
                        continue
                    break
                for tc in tool_calls:
                    if st.cancel_ev.is_set() or st.closed:
                        reason = "cancelled"
                        break
                    if tc["name"] == "write_file":
                        _note_created(st, tc, created)
                    result_text = self._execute_tool_call(st, tc)
                    if tc.get("ok") and tc["name"] in ("write_file", "edit_file"):
                        changed = True
                    st.messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": tc["name"],
                        "content": result_text,
                    })
                    self._save_messages(st)
                if reason == "cancelled":
                    break
                if rnd == MAX_TOOL_ROUNDS - WRAP_UP_ROUNDS - 1:
                    _append_to_last_tool(st, (
                        f"\n\n[Shiel: {WRAP_UP_ROUNDS} tool steps left in this turn. Finish the "
                        "current step, then stop calling tools and give your final answer: what you "
                        "changed, what you verified, and what is left.]"))
            else:
                self._emit(st, {"type": "notice", "text": f"Stopped after {MAX_TOOL_ROUNDS} tool steps."})
                stop_reason = "step_limit"
                self._final_answer_after_limit(st)
        except _Cancelled:
            reason = "cancelled"
        except Exception as e:  # noqa: BLE001
            reason = "error"
            err_msg = str(e) or e.__class__.__name__
        finally:
            if reason in ("cancelled", "error"):
                try:
                    if _close_dangling_tool_calls(st):
                        self._save_messages(st)
                except Exception:  # noqa: BLE001
                    pass
            with st.lock:
                st.busy = False
                st.last_active = time.time()
                st.active_proc = None
                st.active_resp = None
                st.cur_pid = None
            end_frame = {"type": "turn_end", "reason": reason}
            if pid:
                end_frame["pid"] = end_frame["branch"] = pid
            if stop_reason and reason == "complete":
                end_frame["stop_reason"] = stop_reason
            if err_msg:
                end_frame["error"] = err_msg
            if not st.closed:
                self.journal.append(st.id, dict(end_frame))
                self.journal.update(st.id, updated=time.time())
                self.journal.flush(st.id)
            st.events.put(end_frame)

    def _final_answer_after_limit(self, st):
        """One extra model call after the step cap: ask for a final answer, never run its tool calls."""
        _append_to_last_tool(st, (
            "\n\n[Shiel: step limit reached. Do not call tools. Write your final answer now: "
            "what you changed, what you verified, and what is left undone.]"))
        if st.cancel_ev.is_set() or st.closed:
            raise _Cancelled()
        fallback = STEP_LIMIT_FALLBACK.format(n=MAX_TOOL_ROUNDS)
        try:
            assistant_msg, _ = self._call_model(st)
        except _Cancelled:
            raise
        except Exception:  # noqa: BLE001
            if st.cancel_ev.is_set() or st.closed:
                raise _Cancelled() from None
            assistant_msg = {"role": "assistant", "content": None}
        if st.cancel_ev.is_set() or st.closed:
            raise _Cancelled()
        assistant_msg.pop("tool_calls", None)  # history never holds tool calls without results
        if not (assistant_msg.get("content") or "").strip():
            assistant_msg["content"] = fallback
            self._emit(st, {"type": "message_chunk", "text": fallback})
        st.messages.append(assistant_msg)
        self._save_messages(st)

    # -- OpenAI streaming client
    def _call_model(self, st):
        creds = self._credentials(st.owner) or {}
        base_url = str(creds.get("base_url") or "http://127.0.0.1:8081/v1").rstrip("/")
        url = base_url + "/chat/completions"
        api_key = creds.get("api_key")
        model = st.model or creds.get("model") or "qwen4-35b-a3b"
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": USER_AGENT,
            "X-Shiel-Context-Dir": st.tmp,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        messages = [{"role": "system", "content": self._system_prompt(st)}] + self._hydrate(st, st.messages)
        payload = {
            "model": model,
            "messages": messages,
            "tools": self._tools_for(st),
            "tool_choice": "auto",
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if st.effort in ("none", "low", "high", "xhigh"):
            payload["reasoning_effort"] = st.effort

        content_parts = []
        reasoning_parts = []
        tc_acc = {}  # index -> {"id", "name", "arguments": [str]}
        usage = None

        stream_iter = self._http_stream(url, headers, payload, st.cancel_ev) if self._http_stream \
            else self._stream_sse(st, url, headers, payload)

        for chunk in stream_iter:
            if st.cancel_ev.is_set() or st.closed:
                raise _Cancelled()
            if not isinstance(chunk, dict):
                continue
            if "_shiel_ctx_size" in chunk:  # test hook standing in for the response header
                st.ctx_size = _parse_ctx_size(chunk["_shiel_ctx_size"]) or st.ctx_size
                continue
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                continue
            delta = choices[0].get("delta") or {}
            if not isinstance(delta, dict):
                continue
            rc = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(rc, str) and rc:
                reasoning_parts.append(rc)
                self._emit(st, {"type": "thought_chunk", "text": rc})
            txt = delta.get("content")
            if isinstance(txt, str) and txt:
                content_parts.append(txt)
                self._emit(st, {"type": "message_chunk", "text": txt})
            for tcd in delta.get("tool_calls") or []:
                if not isinstance(tcd, dict):
                    continue
                idx = tcd.get("index", 0)
                cur = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": []})
                if tcd.get("id"):
                    cur["id"] = str(tcd["id"])
                fn = tcd.get("function") or {}
                if fn.get("name"):
                    cur["name"] += str(fn["name"])
                if fn.get("arguments"):
                    cur["arguments"].append(str(fn["arguments"]))

        if usage:
            prompt_t = int(usage.get("prompt_tokens") or 0)
            comp_t = int(usage.get("completion_tokens") or 0)
            details = usage.get("prompt_tokens_details") or {}
            cached_t = int(details.get("cached_tokens") or usage.get("cached_tokens") or 0)
            self._emit(st, {"type": "usage", "prompt": prompt_t, "cached": cached_t,
                            "completion": comp_t, "calls": 1}, record=False)
            ctx = code_agents.context_frame(prompt_t + comp_t, st.ctx_size)
            if ctx is not None:
                self._emit(st, ctx, record=False)

        tool_calls = []
        oai_tool_calls = []
        # Tool frames are merged by id in the UI, so an id the session already used (some servers send
        # "call_0" every time) is replaced; the assistant message and its tool results use the new id.
        used = {tc.get("id") for m in st.messages if m.get("role") == "assistant"
                for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)}
        for idx in sorted(tc_acc):
            item = tc_acc[idx]
            tid = item["id"]
            if not tid or tid in used:
                tid = f"call_{secrets.token_hex(6)}"
            used.add(tid)
            raw_args = "".join(item["arguments"])
            tool_calls.append({"id": tid, "name": item["name"], "arguments": raw_args})
            oai_tool_calls.append({
                "id": tid,
                "type": "function",
                "function": {"name": item["name"], "arguments": raw_args},
            })

        assistant_msg = {"role": "assistant", "content": "".join(content_parts) or None}
        if oai_tool_calls:
            assistant_msg["tool_calls"] = oai_tool_calls
        return assistant_msg, tool_calls

    @staticmethod
    def _hydrate(st, messages):
        """Messages as sent to the model: "shiel_image" references become data: URIs (cached per path), or a
        text note when the file is gone. Returns copies; st.messages is never touched."""
        out = []
        for m in messages:
            content = m.get("content") if isinstance(m, dict) else None
            if not (isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "shiel_image"
                                                      for p in content)):
                out.append(m)
                continue
            parts = []
            for p in content:
                if not (isinstance(p, dict) and p.get("type") == "shiel_image"):
                    parts.append(p)
                    continue
                path = str(p.get("path") or "")
                uri = st.image_cache.get(path)
                if uri is None:
                    try:
                        with open(path, "rb") as f:
                            b64 = base64.b64encode(f.read()).decode("ascii")
                        uri = f"data:{p.get('mime') or 'image/png'};base64,{b64}"
                        st.image_cache[path] = uri
                    except OSError:
                        uri = ""
                if uri:
                    parts.append({"type": "image_url", "image_url": {"url": uri}})
                else:
                    parts.append({"type": "text", "text": f"[image {p.get('name') or 'attachment'} is no longer available]"})
            out.append(dict(m, content=parts))
        return out

    def _open(self, req, timeout):
        """Opens the model request (no proxies). Tests patch this."""
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)

    def _stream_sse(self, st, url, headers, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        attempt = 0
        while True:
            if st.cancel_ev.is_set() or st.closed:
                raise _Cancelled()
            retry_after = None
            try:
                resp = self._open(req, 300)
                break
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:400]
                except Exception:  # noqa: BLE001
                    pass
                if e.code not in RETRY_STATUSES or attempt >= MAX_API_RETRIES:
                    raise RuntimeError(f"Model API returned HTTP {e.code}: {detail or e.reason}") from None
                reason = f"HTTP {e.code}"
                retry_after = _retry_after(e.headers.get("Retry-After") if e.headers else None)
            except (urllib.error.URLError, ConnectionResetError, TimeoutError, http.client.RemoteDisconnected) as e:
                why = getattr(e, "reason", None) or str(e) or e.__class__.__name__
                if attempt >= MAX_API_RETRIES:
                    raise code_agents.AgentDown(f"Can't reach model API at {url}: {why}") from None
                reason = str(why)
            delay = retry_after if retry_after is not None else API_RETRY_DELAYS[min(attempt, len(API_RETRY_DELAYS) - 1)]
            attempt += 1
            self._emit(st, {"type": "notice", "text": f"Model unavailable ({reason}). Retrying ({attempt}/{MAX_API_RETRIES})…"},
                       record=False)
            if st.cancel_ev.wait(delay) or st.closed:
                raise _Cancelled()

        try:
            hdrs = getattr(resp, "headers", None)
            size = _parse_ctx_size(hdrs.get("X-Shiel-Context-Size") if hdrs is not None else None)
            if size:
                st.ctx_size = size
        except Exception:  # noqa: BLE001
            pass
        st.active_resp = resp
        try:
            for raw_line in resp:
                if st.cancel_ev.is_set() or st.closed:
                    raise _Cancelled()
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    yield json.loads(data)
                except ValueError:
                    continue
        finally:
            st.active_resp = None
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    # -- rewind & fork
    def _ckpt_dir(self, sid, pid=None):
        """<native_dir>/checkpoints/<sid>[/<pid>]; ids are sanitized, so a caller's pid can't leave the folder."""
        safe = re.sub(r"[^A-Za-z0-9_-]", "", str(sid))[:80] or "session"
        d = os.path.join(self.native_dir, "checkpoints", safe)
        if pid is None:
            return d
        if not isinstance(pid, str) or not _SAFE_ID.fullmatch(pid):
            raise ValueError("bad turn id")
        return os.path.join(d, pid)

    @staticmethod
    def _read_manifest(d):
        try:
            with open(os.path.join(d, "manifest.json"), encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            return []
        return [e for e in m if isinstance(e, dict) and isinstance(e.get("path"), str)] if isinstance(m, list) else []

    @staticmethod
    def _clean_turns(raw, nmsgs):
        """Turns from messages.json: well-formed, idx within the history and not going backwards."""
        out, last = [], 0
        for t in raw if isinstance(raw, list) else []:
            if not (isinstance(t, dict) and isinstance(t.get("pid"), str) and _SAFE_ID.fullmatch(t["pid"])):
                continue
            idx = t.get("idx")
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < last or idx > nmsgs:
                continue
            out.append({"pid": t["pid"], "idx": idx})
            last = idx
        return out

    def _checkpoint(self, st, real):
        """Saves real's current content before the running turn's first tool edit of it (see the module docstring
        for the format). Best effort: a failure here never stops the edit."""
        pid = getattr(st, "cur_pid", None)
        if not pid or real in st.ckpt_seen or st.closed:
            return
        st.ckpt_seen.add(real)
        try:
            d = self._ckpt_dir(st.id, pid)
            os.makedirs(d, mode=0o700, exist_ok=True)
            man = self._read_manifest(d)
            entry = {"path": real, "existed": False, "backup": None}
            try:
                info = os.stat(real)
            except OSError:
                info = None
            if info is not None and stat.S_ISREG(info.st_mode):
                entry["existed"] = True
                entry["mode"] = stat.S_IMODE(info.st_mode)
                if info.st_size > MAX_CHECKPOINT_BYTES:
                    entry["skipped"] = True
                else:
                    name = f"{len(man)}.bak"
                    shutil.copyfile(real, os.path.join(d, name))
                    os.chmod(os.path.join(d, name), 0o600)
                    entry["backup"] = name
            man.append(entry)
            mp = os.path.join(d, "manifest.json")
            with open(mp + ".tmp", "w", encoding="utf-8") as f:
                json.dump(man, f)
            os.chmod(mp + ".tmp", 0o600)
            os.replace(mp + ".tmp", mp)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _count_lines(path):
        try:
            if os.path.getsize(path) > DIFF_MAX_BYTES:
                return None
            with open(path, "rb") as f:
                return f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return None

    def _file_delta(self, path, d, e):
        """(changed, insertions, deletions) of a file now versus its checkpoint entry e in folder d."""
        here = os.path.isfile(path)
        if not e.get("existed"):
            if not here:
                return False, 0, 0
            lines = self._count_lines(path)
            return True, (len(lines) if lines is not None else 0), 0
        if e.get("skipped") or not e.get("backup"):
            return False, 0, 0              # not backed up: nothing to compare or put back
        blob = os.path.join(d, os.path.basename(e["backup"]))
        if not os.path.isfile(blob):
            return False, 0, 0
        old = self._count_lines(blob)
        if not here:
            return True, 0, (len(old) if old is not None else 0)
        try:
            if filecmp.cmp(blob, path, shallow=False):
                return False, 0, 0
        except OSError:
            return False, 0, 0
        new = self._count_lines(path)
        if old is None or new is None or len(old) > DIFF_MAX_LINES or len(new) > DIFF_MAX_LINES:
            a, b = len(old or []), len(new or [])
            return True, max(0, b - a), max(0, a - b)
        ins = dele = 0
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag in ("replace", "delete"):
                dele += i2 - i1
            if tag in ("replace", "insert"):
                ins += j2 - j1
        return True, ins, dele

    def rewind_points(self, sid):
        """[{"pid", "files", "insertions", "deletions"}] per user turn, oldest first: what Rewind to that turn
        would put back (files changed by tool edits from that turn on, diffed against their earliest backup)."""
        st = self._get(sid)
        turns = list(st.turns)
        out = [None] * len(turns)
        agg, cache = {}, {}
        for k in range(len(turns) - 1, -1, -1):
            d = self._ckpt_dir(sid, turns[k]["pid"])
            for e in self._read_manifest(d):
                agg[e["path"]] = (d, e)       # an earlier turn's backup wins
            files = ins = dele = 0
            for path, (pd, e) in agg.items():
                key = (pd, e.get("backup"), path)
                if key not in cache:
                    cache[key] = self._file_delta(path, pd, e)
                ch, a, b = cache[key]
                if ch:
                    files, ins, dele = files + 1, ins + a, dele + b
            out[k] = {"pid": turns[k]["pid"], "files": files, "insertions": ins, "deletions": dele}
        return out

    @staticmethod
    def _restore_entry(d, e):
        """Puts one checkpointed file back. True when it changed on disk, False when it already matched."""
        path = e["path"]
        if not e.get("existed"):
            if os.path.lexists(path):
                os.remove(path)
                return True
            return False
        if e.get("skipped") or not e.get("backup"):
            raise OSError("too large to back up")
        blob = os.path.join(d, os.path.basename(e["backup"]))
        if os.path.isfile(path) and filecmp.cmp(blob, path, shallow=False):
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = os.path.join(os.path.dirname(path), ".shiel-tmp-" + secrets.token_hex(6))
        try:
            shutil.copyfile(blob, tmp)
            if isinstance(e.get("mode"), int):
                os.chmod(tmp, e["mode"])
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True

    @staticmethod
    def _announced_from(messages):
        """What the model was told about mode and sandbox, read back from the "[Shiel: ...]" lines in messages."""
        out = {"mode": None, "sandbox": None}
        for m in messages:
            if not (isinstance(m, dict) and m.get("role") == "user"):
                continue
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(str(p.get("text") or "") for p in c if isinstance(p, dict))
            for hit in _MODE_NOTE.findall(str(c or "")):
                out["mode"] = hit
            for hit in _SANDBOX_NOTE.findall(str(c or "")):
                out["sandbox"] = hit == "on again"
        return out

    def rewind(self, sid, pid, files=True):
        """Drops user turn pid and everything after it. With files, tool edits made from that turn on are undone.
        Returns {"files": [paths put back], "failed": [paths that couldn't be]}."""
        st = self._get(sid)
        with st.lock:
            if st.busy or st.pending:
                raise RuntimeError("Wait for the reply to finish, or stop it, then try again.")
            st.busy = True                    # nothing can start a turn while this runs
        try:
            gone = RuntimeError("That message can't be rewound to any more. Reload the session and try again.")
            i = next((k for k, t in enumerate(st.turns) if t["pid"] == pid), -1)
            if i < 0:
                raise gone
            frames = self.journal.frames(sid)
            j = next((n for n, f in enumerate(frames) if f.get("type") == "user_chunk" and f.get("pid") == pid), -1)
            if j < 0:
                raise gone
            kept = frames[:j]
            if kept and kept[-1].get("type") == "turn_start":
                kept.pop()
            result = {}
            if files:
                for t in reversed(st.turns[i:]):       # newest first, so the oldest backup is put back last
                    d = self._ckpt_dir(sid, t["pid"])
                    for e in self._read_manifest(d):
                        try:
                            res = self._restore_entry(d, e)
                        except (OSError, ValueError) as err:
                            res = str(err) or "failed"
                        if res is False and result.get(e["path"]) is True:
                            continue
                        result[e["path"]] = res
            idx = st.turns[i]["idx"]
            dropped = [t["pid"] for t in st.turns[i:]]
            del st.messages[idx:]
            st.turns = st.turns[:i]
            st.announced = self._announced_from(st.messages)
            self._save_messages(st)
            self._rewrite_journal(sid, kept)
            for p in dropped:
                shutil.rmtree(self._ckpt_dir(sid, p), ignore_errors=True)
            self._emit(st, {"type": "rewound"}, record=False)
            for fr in kept:
                if fr.get("type") == "permission":
                    fr = dict(fr, settled=True)
                self._emit(st, fr, record=False)
            return {"files": [p for p, v in result.items() if v is True],
                    "failed": [p for p, v in result.items() if isinstance(v, str)]}
        finally:
            with st.lock:
                st.busy = False
                st.last_active = time.time()

    def _rewrite_journal(self, sid, frames):
        """Replaces a session's journal (.jsonl, one JSON frame per line) with frames."""
        p = self.journal._p(sid, ".jsonl")
        with self.journal.lock:
            self.journal.open_chunk.pop(sid, None)
            with open(p + ".tmp", "w", encoding="utf-8") as fp:
                for fr in frames:
                    fp.write(json.dumps(fr, default=code_acp._jsonable) + "\n")
            os.chmod(p + ".tmp", 0o600)
            os.replace(p + ".tmp", p)
            self.journal.counts[sid] = len(frames)
        self.journal.update(sid, updated=time.time())

    def fork(self, sid, project, at):
        """A new session holding the conversation through the turn whose turn_end has "branch" == at (its
        messages, journal frames and file checkpoints), with the same frozen prompt inputs. Returns its id."""
        saved = self._load_messages(sid)
        msgs = saved.get("messages") if isinstance(saved.get("messages"), list) else []
        turns = self._clean_turns(saved.get("turns"), len(msgs))
        k = next((n for n, t in enumerate(turns) if t["pid"] == at), -1)
        if k < 0:
            raise RuntimeError("That reply can't be forked from any more. Reload the session and try again.")
        kept = []
        for f in self.journal.frames(sid):
            kept.append(dict(f, settled=True) if f.get("type") == "permission" else f)
            if f.get("type") == "turn_end" and f.get("branch") == at:
                break
        else:
            raise RuntimeError("That reply can't be forked from any more. Reload the session and try again.")
        end = turns[k + 1]["idx"] if k + 1 < len(turns) else len(msgs)
        new_sid = secrets.token_hex(16)
        old_tmp, new_tmp = self._tmp_path(sid), code_sandbox.tmp_dir(self.tmp_root, new_sid)
        messages = json.loads(json.dumps(msgs[:end]))
        for m in messages:                       # images live in the parent's temp folder: copy them over
            for part in m.get("content") if isinstance(m.get("content"), list) else []:
                src = part.get("path") if isinstance(part, dict) and part.get("type") == "shiel_image" else None
                if isinstance(src, str) and code_sandbox._inside_exact(os.path.realpath(src), os.path.realpath(old_tmp)):
                    dest = os.path.join(new_tmp, os.path.basename(src))
                    try:
                        shutil.copyfile(src, dest)
                        part["path"] = dest
                    except OSError:
                        pass
        note = saved.get("sandbox_note")
        data = {key: saved.get(key) for key in ("project", "cwd", "owner", "model", "effort", "web_enabled",
                                                "agents_md", "mcp_tools", "mcp_map", "skills_index")}
        data.update({
            "announced": self._announced_from(messages),
            "sandbox_note": note.replace(old_tmp, new_tmp) if isinstance(note, str) else note,
            "turns": turns[:k + 1],
            "messages": messages,
        })
        src_meta = self.journal.meta(sid) or {}
        now = time.time()
        meta = dict(src_meta, id=new_sid, agent=self.name, created=now, updated=now, fork_from=[sid, at],
                    title=((src_meta.get("title") or "Session") + " (fork)")[:80])
        meta.setdefault("project", os.path.realpath(project))
        meta.setdefault("owner", saved.get("owner") or "local")
        os.makedirs(os.path.dirname(self._msg_path(new_sid)), mode=0o700, exist_ok=True)
        self._write_messages(self._msg_path(new_sid), data)
        for t in turns[:k + 1]:
            src_dir = self._ckpt_dir(sid, t["pid"])
            if os.path.isdir(src_dir):
                shutil.copytree(src_dir, self._ckpt_dir(new_sid, t["pid"]), dirs_exist_ok=True)
        self.journal.create(new_sid, meta)
        for f in kept:
            self.journal.append(new_sid, f)
        self.journal.flush(new_sid)
        return new_sid

    # -- tool normalization & execution
    def normalize(self, raw_tool):
        """Normalize a native tool call dict {"name", "arguments", "cwd"} into code_policy.Intent."""
        name = str(raw_tool.get("name") or "")
        args = raw_tool.get("arguments") if isinstance(raw_tool.get("arguments"), dict) else {}
        cwd = raw_tool.get("cwd") or "."

        if code_native_mcp.is_mcp_name(name):
            from shiel.code import code_env
            server, tool = code_env.split_tool_name(name)
            return code_policy.Intent(kind="other", title=f"{server}: {tool}", tool=name)

        if name == "read_file":
            p = _resolve_path(cwd, args.get("path"))
            return code_policy.Intent(kind="read", paths=[p], title=f"Read {_short_path(cwd, p)}", tool=name)
        if name in ("edit_file", "write_file"):
            p = _resolve_path(cwd, args.get("path"))
            verb = "Edit" if name == "edit_file" else "Write"
            return code_policy.Intent(kind="edit", paths=[p], builtin=True,
                                      title=f"{verb} {_short_path(cwd, p)}", tool=name)
        if name == "run_command":
            cmd = str(args.get("command") or "")
            install = code_policy.install_target(cmd)
            trust = code_policy.grants_trust(cmd)
            return code_policy.Intent(kind="execute", command=cmd, install=install, trust=trust,
                                      title=f"Run: {cmd[:80]}", tool=name)
        if name == "web_search":
            q = str(args.get("query") or "")
            return code_policy.Intent(kind="fetch", title=f"Web search: {q[:80]}", tool=name)
        if name == "fetch_url":
            u = str(args.get("url") or "")
            return code_policy.Intent(kind="fetch", url=u, title=f"Fetch {u[:80]}", tool=name)
        if name == "ask_user":
            qs = _format_questions(args.get("questions"))
            title = qs[0]["question"] if qs else "Question"
            return code_policy.Intent(kind="other", title=title, tool=name, questions=qs or None)
        if name == "exit_plan_mode":
            return code_policy.Intent(kind="other", ask="plan", title="Plan ready for review", tool=name)
        return code_policy.Intent(kind="other", title=name or "tool", tool=name)

    # -- file tool guards
    _PROTECTED_TAIL = "is protected by the sandbox and can't be read or changed here."

    def _protected_reason(self, st, path):
        """None, or a short reason when the sandbox would hide path from run_command, so the in-process
        file tools must not touch it either. Applies only while the shell sandbox is on for the session.
        The deny list is the one code_sandbox.plan() hands the OS sandbox (SENSITIVE home paths, Shiel's
        data/config, other Code projects, other accounts' agent homes) plus the native state folder; the
        session's own agent home and temp folder stay open. Symlinks are resolved like code_policy does."""
        box = self.sandbox
        if box is None or not box.active or not st.sandbox:
            return None
        real = code_policy._resolve(path)
        keep = [os.path.realpath(x) for x in (st.home_dir, st.tmp) if x]
        if any(code_sandbox._inside_exact(real, k) for k in keep):
            return None
        p = code_sandbox.plan(st.project, st.tmp, st.home_dir, box.settings, protect=box.protect,
                              others=box.others(st.project), agents_root=self.homes_root, ports=box.ports)
        for d in list(p.deny) + [os.path.realpath(self.native_dir)]:
            if code_sandbox._inside(real, d):
                return "protected path"
        return None

    def _protected_msg(self, st, path):
        return f"{_short_path(st.cwd, path)} {self._PROTECTED_TAIL}"

    def _protected_result(self, st, path):
        """The tool result tuple for a protected path, or None when the path is fine."""
        if self._protected_reason(st, path) is None:
            return None
        return False, "Error: " + self._protected_msg(st, path), None, "Blocked: protected path"

    @staticmethod
    def _read_text(path):
        """Whole file as text, byte-faithful (CRLF kept, undecodable bytes survive a write back)."""
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
            return f.read()

    @staticmethod
    def _display(text):
        """Text for a frame or prompt: valid UTF-8, LF line ends."""
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace").replace("\r\n", "\n")

    @staticmethod
    def _edit_strings(text, old_s, new_s):
        """old_s/new_s adjusted to the file's line ends (models write LF; a CRLF file keeps CRLF)."""
        if "\r\n" in text and "\n" in old_s and "\r\n" not in old_s:
            old_s = old_s.replace("\n", "\r\n")
            new_s = new_s.replace("\r\n", "\n").replace("\n", "\r\n")
        return old_s, new_s

    def _atomic_write(self, st, path, text):
        """Writes text to path via a sibling temp file + os.replace (mode kept; a symlink is written
        through). Returns a blocked tool-result tuple when the target turns out to be protected, else None."""
        real = os.path.realpath(path)
        blocked = self._protected_result(st, real)
        if blocked:
            return blocked
        self._checkpoint(st, real)
        data = text.encode("utf-8", "surrogateescape")
        d = os.path.dirname(real)
        os.makedirs(d, exist_ok=True)
        try:
            mode = os.stat(real).st_mode & 0o7777
        except OSError:
            mode = None
        tmp = os.path.join(d, ".shiel-tmp-" + secrets.token_hex(6))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if mode is not None else 0o666)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if mode is not None:
                os.chmod(tmp, mode)
            blocked = self._protected_result(st, real)   # again, right before the swap (narrows TOCTOU)
            if blocked:
                os.unlink(tmp)
                return blocked
            os.replace(tmp, real)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return None

    def _preview_diff(self, st, name, args):
        if name not in ("edit_file", "write_file"):
            return None
        cwd = st.cwd
        path = _resolve_path(cwd, args.get("path"))
        if self._protected_reason(st, path) is not None:
            return None
        old_text = ""
        if os.path.isfile(path):
            try:
                if os.path.getsize(path) > MAX_EDIT_BYTES:
                    return None
                old_text = self._read_text(path)
            except OSError:
                old_text = ""
        if name == "write_file":
            new_text = str(args.get("content") or "")
        else:
            old_s = args.get("old_string")
            new_s = args.get("new_string")
            if not isinstance(old_s, str) or not isinstance(new_s, str):
                return None
            old_s, new_s = self._edit_strings(old_text, old_s, new_s)
            if not old_s or old_s not in old_text:
                return None
            new_text = old_text.replace(old_s, new_s) if args.get("replace_all") else old_text.replace(old_s, new_s, 1)
        return [{"type": "diff", "path": _short_path(cwd, path),
                 "oldText": self._display(old_text), "newText": self._display(new_text)}]

    @staticmethod
    def _intlike(v):
        if isinstance(v, bool):
            return False
        try:
            int(v)
            return True
        except (TypeError, ValueError):
            return False

    def _validate_tool_args(self, st, name, args):
        """None when a call can run, else the text that tells the model how to fix it. Runs before the
        permission prompt, so a call that cannot work never reaches the user's phone."""
        def text(key):
            v = args.get(key)
            return isinstance(v, str) and bool(v.strip())

        if name == "run_command":
            if not text("command"):
                return "run_command needs a non-empty `command` string."
            for key in ("timeout_s", "timeout"):
                if args.get(key) is not None and not self._intlike(args.get(key)):
                    return f"`{key}` must be a whole number of seconds."
            return None
        if name in ("read_file", "edit_file", "write_file"):
            if not text("path"):
                return f"{name} needs a non-empty `path` string."
            path = _resolve_path(st.cwd, args.get("path"))
            short = _short_path(st.cwd, path)
            if self._protected_reason(st, path) is not None:
                return self._protected_msg(st, path)
            if name == "write_file":
                if not isinstance(args.get("content"), str):
                    return "write_file needs a `content` string (the complete file contents)."
                if os.path.isdir(path):
                    return f"{short} is a directory; give a file path."
                return None
            if not os.path.isfile(path):
                what = "is a directory, not a file" if os.path.isdir(path) else "does not exist"
                return f"{short} {what}. Check the path (relative paths start at {st.cwd})."
            if name == "read_file":
                for key in ("offset", "limit"):
                    if args.get(key) is not None and not self._intlike(args.get(key)):
                        return f"`{key}` must be a whole number."
                return None
            old_s, new_s = args.get("old_string"), args.get("new_string")
            if not isinstance(old_s, str) or not old_s:
                return "old_string must be a non-empty string: the exact existing text to replace."
            if not isinstance(new_s, str):
                return "new_string must be a string (use an empty string to delete the text)."
            if old_s == new_s:
                return "old_string and new_string are identical, so nothing would change."
            try:
                if os.path.getsize(path) > MAX_EDIT_BYTES:
                    return f"{short} is larger than {MAX_EDIT_BYTES // (1024 * 1024)} MB; edit_file can't load it. Use run_command (sed, python) instead."
                body = self._read_text(path)
            except OSError as e:
                return f"can't read {short}: {e.strerror or e}"
            old_m, _ = self._edit_strings(body, old_s, new_s)
            count = body.count(old_m)
            if count == 0:
                return (f"old_string was not found in {short}. It must match the file exactly, including "
                        "whitespace and indentation. Use read_file to see the current text and copy it verbatim.")
            if count > 1 and not args.get("replace_all"):
                return (f"old_string matches {count} places in {short}. Add a few surrounding lines to "
                        "old_string so it matches exactly one place, or set replace_all=true to change every match.")
            return None
        if name == "ask_user":
            if not _format_questions(args.get("questions")):
                return "ask_user needs a non-empty `questions` list; each item is an object with a `question` string."
            return None
        if name in ("web_search", "fetch_url"):
            if not st.web_enabled:
                return f"{name} is disabled for this session."
            if name == "web_search":
                return None if text("query") else "web_search needs a non-empty `query` string."
            url = args.get("url")
            if not (isinstance(url, str) and url.strip().lower().startswith(("http://", "https://"))):
                return "fetch_url needs a `url` that starts with http:// or https://."
            return None
        names = ", ".join(t["function"]["name"] for t in self._tools_for(st))
        return f"unknown tool '{name}'. Available tools: {names}."

    def _request_permission(self, st, tc_id, name, args, intent, diff_content=None, ui=None):
        rid = "req-" + secrets.token_hex(6)
        ev = threading.Event()
        req = {"ev": ev, "allow": False, "answers": None, "reply": None}
        with st.lock:
            st.pending[rid] = req
        tool_info = {
            "id": tc_id,
            "kind": intent.kind,
            "name": name,
            "title": intent.title,
            "command": intent.command,
            "path": intent.paths[0] if intent.paths else None,
        }
        if diff_content:
            tool_info["content"] = diff_content
        asked = {"type": "permission", "rid": rid, "tool": tool_info, "intent": intent}
        if ui:
            asked["ui"] = ui
        self._emit(st, asked)
        while not ev.wait(0.25):
            if st.cancel_ev.is_set() or st.closed:
                break
        with st.lock:
            st.pending.pop(rid, None)
        allowed = bool(req["allow"]) and not st.cancel_ev.is_set() and not st.closed
        self._emit(st, {"type": "resolved", "rid": rid, "allowed": allowed})
        return allowed, req.get("answers"), req.get("reply")

    def _execute_tool_call(self, st, tc):
        tc_id = tc["id"]
        name = tc["name"]
        try:
            args = json.loads(tc["arguments"]) if tc["arguments"] else {}
            if not isinstance(args, dict):
                args = {}
        except ValueError as e:
            return f"Error: invalid JSON arguments: {e}"

        intent = self.normalize({"name": name, "arguments": args, "cwd": st.cwd})
        tool_base = {
            "type": "tool",
            "id": tc_id,
            "kind": intent.kind,
            "name": name,
            "title": intent.title,
            "command": intent.command,
            "path": intent.paths[0] if intent.paths else None,
        }
        self._emit(st, dict(tool_base, status="pending"))

        if name == "exit_plan_mode":   # its own checks (plan mode, plan text) come before any permission frame
            return self._exit_plan_mode(st, tc, tool_base, intent, args)

        # A call that can't work is refused before any permission frame (which would notify the user).
        bad =self._validate_tool_args(st, name, args)
        if bad:
            done = dict(tool_base, status="failed", content=[{"type": "text", "text": bad}])
            if bad.endswith(self._PROTECTED_TAIL):
                done["blocked"] = "Blocked: protected path"
            self._emit(st, done)
            return bad if bad.startswith("Error:") else "Error: " + bad

        diff_content = self._preview_diff(st, name, args)
        allowed, answers, _reply = self._request_permission(st, tc_id, name, args, intent, diff_content=diff_content)
        if not allowed:
            note = _denial_note(intent, st.cwd)
            self._emit(st, dict(tool_base, status="failed", content=[{"type": "text", "text": note}]))
            return f"Error: this action was not approved. {note}"

        if name == "ask_user":
            ans_text = json.dumps(answers or {}, ensure_ascii=False)
            self._emit(st, dict(tool_base, status="completed", content=[{"type": "text", "text": ans_text}]))
            return f"User answers: {ans_text}"

        self._emit(st, dict(tool_base, status="in_progress"))
        st.tool_progress = lambda text: self._emit(
            st, dict(tool_base, status="in_progress", content=[{"type": "text", "text": text}]), record=False)
        try:
            ok, text, extra_content, blocked = self._run_tool(st, name, args)
        finally:
            st.tool_progress = None
        frame_content = extra_content if extra_content is not None else [{"type": "text", "text": text[:16000]}]
        done_frame = dict(tool_base, status="completed" if ok else "failed", content=frame_content)
        if blocked:
            done_frame["blocked"] = blocked
        self._emit(st, done_frame)
        tc["ok"] = bool(ok)  # lets _run_turn tell a write that landed from one that failed
        return text

    def _exit_plan_mode(self, st, tc, tool_base, intent, args):
        """exit_plan_mode: shows the plan for approval. Approved: the session leaves plan mode (the bridge also
        sets the mode it picked; the reply's "mode" is used here too). Rejected: the reply's "feedback" goes back."""
        def fail(text):
            self._emit(st, dict(tool_base, status="failed", content=[{"type": "text", "text": text}]))
            return "Error: " + text

        if st.mode != "plan":
            return fail("exit_plan_mode only works in plan mode. The session isn't in plan mode, so go ahead with the task.")
        plan = args.get("plan")
        if not isinstance(plan, str) or not plan.strip():
            return fail("exit_plan_mode needs a non-empty `plan` string (the plan in markdown).")
        allowed, _answers, reply = self._request_permission(
            st, tc["id"], "exit_plan_mode", args, intent, ui={"kind": "plan", "plan": plan})
        reply = reply if isinstance(reply, dict) else {}
        if not allowed:
            said = str(reply.get("feedback") or "").strip()[:8000]
            text = (f"Plan not approved. The user said: {said}\nRevise the plan." if said else
                    "Plan not approved. Stay in plan mode and revise it or ask what to change.")
            self._emit(st, dict(tool_base, status="failed", content=[{"type": "text", "text": text}]))
            return text
        mode = reply.get("mode") if reply.get("mode") in code_policy.SESSION_MODES else "manual"
        if mode == "plan":
            mode = "manual"
        st.mode = mode
        st.announced["mode"] = mode   # the model gets it in this result, so no [Shiel: ...] line follows
        text = f"Plan approved. Permission mode is now {mode}. Carry out the plan."
        self._emit(st, dict(tool_base, status="completed", content=[{"type": "text", "text": text}]))
        tc["ok"] = True
        return text

    def _run_tool(self, st, name, args):
        """Executes a single approved tool. Returns (ok, result_text, frame_content_or_None, blocked_or_None)."""
        try:
            if code_native_mcp.is_mcp_name(name):
                ok, text = code_native_mcp.call_tool(st, name, args, self._mcp_factory, self._connectors_fn)
                return ok, _clip(text), None, None
            if name == "read_file":
                return self._tool_read_file(st, args)
            if name == "edit_file":
                return self._tool_edit_file(st, args)
            if name == "write_file":
                return self._tool_write_file(st, args)
            if name == "run_command":
                return self._tool_run_command(st, args)
            if name in ("web_search", "fetch_url"):
                if not st.web_enabled:
                    return False, f"Error: tool '{name}' is disabled for this session.", None, None
                res = self._web_call(name, args)
                parts = [c.get("text", "") for c in (res.get("content") or []) if isinstance(c, dict)]
                txt = _clip("\n".join(parts))
                return (not res.get("isError")), txt, None, None
            return False, f"Error: unknown tool '{name}'", None, None
        except Exception as e:  # noqa: BLE001
            return False, f"Error: {e}", None, None

    def _tool_read_file(self, st, args):
        cwd = st.cwd
        path = _resolve_path(cwd, args.get("path"))
        short = _short_path(cwd, path)
        blocked = self._protected_result(st, path)
        if blocked:
            return blocked
        if not os.path.isfile(path):
            return False, f"Error: file not found: {path}", None, None
        offset = max(1, int(args.get("offset") or 1))
        limit = max(1, min(1000, int(args.get("limit") or MAX_READ_LINES)))
        with open(path, "rb") as f:
            head = f.read(BINARY_PROBE_BYTES)
        if b"\0" in head:
            return False, f"Error: {short} looks like a binary file; read_file only reads text.", None, None
        formatted = []
        n = scanned = size = 0
        capped = byte_cut = False
        with open(path, encoding="utf-8", errors="replace") as f:
            cap = MAX_LINE_CHARS + 1
            while True:
                ln = f.readline(cap)         # a huge line is cut as it is read, never held whole
                if not ln:
                    break
                dropped = 0
                while len(ln) >= cap and not ln.endswith("\n"):
                    rest = f.readline(65536)
                    if not rest:
                        break
                    dropped += len(rest)
                    if rest.endswith("\n"):
                        break
                n += 1
                scanned += len(ln) + dropped
                if n >= offset and len(formatted) < limit and not byte_cut:
                    ln = ln.rstrip("\r\n")
                    if len(ln) > MAX_LINE_CHARS or dropped:
                        ln = ln[:MAX_LINE_CHARS] + "…"
                    formatted.append(f"{n:>5} | {ln}")
                    size += len(ln) + 9
                    byte_cut = size > MAX_READ_BYTES
                if n >= MAX_COUNT_LINES or scanned >= MAX_COUNT_BYTES:
                    capped = True            # counting the rest isn't cheap; report "N+"
                    break
        total = f"{n}+" if capped else str(n)
        if n == 0:
            return True, f"File: {short} (empty)", None, None
        if not formatted:
            return False, f"Error: offset {offset} is past the end of {short} ({total} lines).", None, None
        last = offset + len(formatted) - 1
        header = f"File: {short} (lines {offset}-{last} of {total})"
        if byte_cut and last < n:
            header += f"; stopped at {MAX_READ_BYTES // (1024 * 1024)} MB, continue with offset={last + 1}"
        return True, _clip(header + "\n" + "\n".join(formatted)), None, None

    def _tool_edit_file(self, st, args):
        cwd = st.cwd
        path = _resolve_path(cwd, args.get("path"))
        short = _short_path(cwd, path)
        blocked = self._protected_result(st, path)
        if blocked:
            return blocked
        if not os.path.isfile(path):
            return False, f"Error: file not found: {path}", None, None
        old_s = args.get("old_string")
        new_s = args.get("new_string")
        if not isinstance(old_s, str) or not old_s:
            return False, "Error: old_string must be a non-empty string.", None, None
        if not isinstance(new_s, str):
            return False, "Error: new_string must be a string.", None, None
        if os.path.getsize(path) > MAX_EDIT_BYTES:
            return False, (f"Error: {short} is larger than {MAX_EDIT_BYTES // (1024 * 1024)} MB; edit_file "
                           "can't load it. Use run_command (sed, python) instead."), None, None
        old_text = self._read_text(path)
        old_s, new_s = self._edit_strings(old_text, old_s, new_s)
        count = old_text.count(old_s)
        if count == 0:
            return False, (f"Error: old_string was not found in {short}. It must match the file exactly, "
                           "including whitespace and indentation; re-read the file and copy the text verbatim."), None, None
        replace_all = bool(args.get("replace_all"))
        if count > 1 and not replace_all:
            return False, (f"Error: old_string matches {count} places in {short}. Add surrounding lines so it "
                           "matches once, or set replace_all=true."), None, None
        new_text = old_text.replace(old_s, new_s) if replace_all else old_text.replace(old_s, new_s, 1)
        blocked = self._atomic_write(st, path, new_text)
        if blocked:
            return blocked
        diff = [{"type": "diff", "path": short, "oldText": self._display(old_text), "newText": self._display(new_text)}]
        return True, f"Edited {short} ({count if replace_all else 1} replacement).", diff, None

    def _tool_write_file(self, st, args):
        cwd = st.cwd
        path = _resolve_path(cwd, args.get("path"))
        short = _short_path(cwd, path)
        blocked = self._protected_result(st, path)
        if blocked:
            return blocked
        if os.path.isdir(path):
            return False, f"Error: {short} is a directory; give a file path.", None, None
        content = str(args.get("content") or "")
        old_text = ""
        if os.path.isfile(path):
            try:
                if os.path.getsize(path) <= MAX_EDIT_BYTES:
                    old_text = self._read_text(path)
            except OSError:
                pass
        blocked = self._atomic_write(st, path, content)
        if blocked:
            return blocked
        diff = [{"type": "diff", "path": short, "oldText": self._display(old_text), "newText": content}]
        return True, f"Wrote {_short_path(cwd, path)} ({len(content)} bytes).", diff, None

    @staticmethod
    def _stream_command(st, proc, timeout, progress):
        """Reads proc's merged output incrementally while it runs. Memory stays bounded: the first
        MAX_OUTPUT_CHARS//2 characters (head) plus a rolling tail of the same size. Calls progress(text) with
        the last 8000 characters at most every 0.4 s when new output arrived. Returns (state, text, omitted)
        where state is "done", "timeout" or "cancelled"; text is head + omitted marker + tail when output
        exceeded MAX_OUTPUT_CHARS, else the full output (as _clip would give)."""
        import codecs
        half = MAX_OUTPUT_CHARS // 2
        lock = threading.Lock()
        buf = {"head": "", "tail": "", "total": 0, "new": False}
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = proc.stdout.fileno()

        def add(chunk):
            if not chunk:
                return
            with lock:
                buf["total"] += len(chunk)
                room = half - len(buf["head"])
                if room > 0:
                    buf["head"] += chunk[:room]
                    chunk = chunk[room:]
                if chunk:
                    t = buf["tail"] + chunk
                    buf["tail"] = t[-2 * half:] if len(t) > 2 * half else t
                buf["new"] = True

        def read_loop():
            try:
                while True:
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    add(dec.decode(data))
                add(dec.decode(b"", final=True))
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=read_loop, daemon=True)
        reader.start()

        def snapshot(limit=None):
            with lock:
                head, tail, total = buf["head"], buf["tail"][-half:], buf["total"]
            if limit is not None:
                return (head + tail)[-limit:]
            omitted = total - len(head) - len(tail)
            if omitted <= 0:
                return head + tail, 0
            return f"{head}\n\n... [{omitted} characters omitted] ...\n\n{tail}", omitted

        deadline = time.monotonic() + timeout
        last_progress = 0.0
        exited_at = None
        state = "done"
        while True:
            reader.join(0.1)
            reader_done = not reader.is_alive()
            exited = proc.poll() is not None
            if reader_done and exited:
                break
            now = time.monotonic()
            if st.cancel_ev.is_set():
                hostos.terminate_process_tree(proc, force=True)
                state = "cancelled"
                break
            if now >= deadline:
                hostos.terminate_process_tree(proc, force=True)
                state = "timeout"
                break
            if exited and exited_at is None:
                exited_at = now
            if exited and not reader_done and now - exited_at > 1.0:
                # a background child still holds the pipe open: stop it rather than wait forever
                hostos.terminate_process_tree(proc, force=True)
                break
            if progress and now - last_progress >= 0.4:
                with lock:
                    fresh, buf["new"] = buf["new"], False
                if fresh:
                    last_progress = now
                    try:
                        progress(snapshot(8000))
                    except Exception:
                        pass
        reader.join(1.0)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.stdout.close()
        except OSError:
            pass
        text, omitted = snapshot()
        return state, text, omitted

    def _tool_run_command(self, st, args):
        # Live output contract: if `st.tool_progress` is set (a callable taking one str), it is called
        # repeatedly while the command runs with the latest output (last 8000 chars); the caller
        # (_execute_tool_call) turns that into `tool` frames with status "in_progress" and content. Optional.
        cmd_str = str(args.get("command") or "").strip()
        if not cmd_str:
            return False, "Error: command is required.", None, None
        raw_timeout = args.get("timeout_s")
        if raw_timeout is None:
            raw_timeout = args.get("timeout")
        timeout = max(1, min(MAX_CMD_TIMEOUT, int(raw_timeout or DEFAULT_CMD_TIMEOUT)))
        argv = hostos.shell_argv(cmd_str)

        env = {k: v for k, v in os.environ.items() if k in _CMD_ENV_PASS or k.startswith("LC_")}
        env["HOME"] = st.home_dir
        env.update(code_sandbox.temp_env(st.tmp))
        shim_dir = code_sandbox.install_shims(self.shims_dir)
        if shim_dir:
            env["PATH"] = shim_dir + os.pathsep + env.get("PATH", "")
        push = code_sandbox.push_access(st.owner, st.project)
        env.update(push.get("env") or {})

        plan = None
        relay = None
        if self.sandbox is not None and st.sandbox:
            path_dirs = [d for d in env.get("PATH", "").split(os.pathsep) if d]
            argv, plan, relay = self.sandbox.launch(
                argv, st.cwd, st.tmp, st.home_dir, self.homes_root,
                path_dirs=path_dirs, relay_dir=self.relays_dir,
            )

        try:
            proc = subprocess.Popen(
                argv, cwd=st.cwd, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, **hostos.popen_group_kwargs(),
            )
            st.active_proc = proc
            try:
                state, out, omitted = self._stream_command(
                    st, proc, timeout, getattr(st, "tool_progress", None))
            finally:
                st.active_proc = None
            if state == "timeout":
                return False, _clip(f"Command timed out after {timeout}s.\n{out}"), None, None
            if state == "cancelled":
                return False, _clip(f"Command cancelled.\n{out}"), None, None
        finally:
            if relay is not None:
                relay.close()

        rc = proc.returncode
        out = out or ""
        blocked = None
        if rc != 0 and self.sandbox is not None and st.sandbox and self.sandbox.active:
            blocked = code_sandbox.classify(out, command=cmd_str, network=self.sandbox.settings["network"], plan=plan)
        summary = f"Exit code: {rc}\n{out}".strip() if rc != 0 else (out.strip() or "(no output)")
        if blocked:
            summary = f"{blocked}\n\n{summary}"
        # output already clipped head+marker+tail by _stream_command: don't clip it a second time
        return rc == 0, (summary if omitted else _clip(summary)), None, blocked


def _parse_ctx_size(value):
    """A positive int from the X-Shiel-Context-Size header (or test hook), else 0."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _retry_after(value):
    """Seconds from a numeric Retry-After header (capped at API_RETRY_AFTER_CAP), else None."""
    try:
        n = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return min(max(n, 0.0), API_RETRY_AFTER_CAP)


class _Cancelled(Exception):
    pass
