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

Subagents (the Code mode `agent` tool; shiel/code/code_subagents.py has the roles and budget): a session created
while the host passes cfg_fn and code_subagents.enabled(cfg) has the tool `agent` {role: scout|builder|checker, task,
brief} after the web tools, and a "Delegation" paragraph in its system prompt. That is decided once and saved as
"subagents" in messages.json; a session saved without it (made before subagents existed) never gets the tool or the
paragraph, so its prompt and tool list stay byte-identical. The launch is a tool frame {name "agent", title "Start a
<role> subagent: <task>", description <task>, delegate {type: role, isolation: null, background: false}} whose
permission intent carries subagent=<role>: code_policy approves a managed role by itself (plan mode: scout only; a
builder or checker launch in plan mode is refused before any prompt). The run is a _SubRun: its own history (never
saved), tools, system prompt (the role text, the sandbox note and AGENTS.md; fixed per session and role), live process
and response, round cap (SUB_MAX_ROUNDS) and cancel event; everything else is read through to the session, so the model
client, the tool code and the permission path are the main agent's. Tools: scout = read_file + list_files + search_files + web tools, with no shell at all (the two scan tools exist only
for sub-runs, so the lead's tool list and prompt are unchanged: list_files {path?, pattern?} lists a folder's entries or,
with a glob like **/*.py, the matching files below it; search_files {pattern, path?, glob?, ignore_case?} greps for a
LITERAL string (optional ignore_case via casefold; never a regex), one line at a time. They run in this process
(os.scandir, a non-backtracking glob matcher: * ? [..] within a part, ** as a whole part across parts, no braces; the
search text and globs are capped at SCAN_PATTERN_CHARS and a glob at SCAN_MAX_STARSTAR **; there is no regex
anywhere in them because re holds the interpreter and cannot be interrupted), skip .git,
node_modules, venv and binary files, cap their output (SCAN_MAX_ENTRIES entries, SCAN_MAX_CHARS characters, a time and
file budget; they say when they cut) and enforce what read_file enforces: _protected_reason's denials for the root and
every folder and file they enter (checked on real paths, symlinks never followed out of the searched folder), and the
permission path with a normalized intent of kind "search" (the folder in paths unless it is the project itself), which
code_policy judges like a read: approved by itself only inside the project, in full mode too); checker = read_file + run_command;
builder = those + edit_file + write_file + web tools. Never
agent, ask_user, exit_plan_mode or MCP tools, so runs do not nest. Frames of a run: every tool and permission frame has
"parent" = the launch's tool id and "agent" {name: role, depth: 1}, and its id is "<launch id>:<the run's id>" (ids
never collide between runs); its words stream as {"type": "sub_chunk", "parent", "text"} (unrecorded; the whole text is
journaled once as one sub_chunk when the run ends); thoughts and context frames are dropped (the context gauge stays the
main agent's) while usage frames count. Only the run's final text goes back to the lead as the tool result, and is the
launch frame's final content. Agent calls that follow each other in one assistant message run at once on daemon threads
(so exiting never waits for a run), code_subagents.max_parallel(cfg_fn(), cfg["upstream"]) at a time (reused for BUDGET_TTL s, probed outside any lock); other tools run one by
one, and results go back in call order. The turn waits for every run before turn_end. cancel / delete / reap / shutdown
set every live run's cancel event and stop its process and response; cancel_agent(sid, launch id) (the card's Stop,
reached through code_bridge.cancel_agent) stops just that run, whose result is SUB_STOPPED. Edits of a builder are
checkpointed under the turn's prompt id (Rewind covers them; checkpoints are taken one at a time), and edits of one file
wait for each other (a lock per file). Stop sets every cancel event and sweeps pending prompts before it kills
processes and cuts the sockets of every model request in flight, the lead's and each run's (_Inflight: shutdown then
close, registered while the connection is made, so a request still waiting for headers ends at once and the run
finishes "cancelled"); a launch still queued then returns "Cancelled by user." with no frame. A card's Stop
(cancel_agent) also releases that run's pending prompts. A run's words are coalesced into one sub_chunk frame per run
every SUB_FLUSH_SECONDS (or SUB_FLUSH_CHARS), flushed before the run's next other frame and before its final frame;
the edit locks (_path_lock) are keyed by (device, inode) for an existing file, so aliases of a file share a lock.

Sub-sessions (the Code mode `start_session` tool, shiel/code/code_subsessions.py): a session created while the host passes
sessions_fn has the tool (after the agent tool) and a short "Sessions" paragraph in its system prompt. That is decided
once and saved as "sessions" in messages.json (copied by fork); a session saved without it never gets either, so its
prompt and tool list stay byte-identical, and a session started by start_session is created without it (one level;
sub-runs never have it). In plan mode a call is refused before any permission frame. The launch is a tool frame {name
"start_session", description <title>, session {title, context}, detail <prompt>} (the permission frame's tool carries the
same); its permission intent has subagent "session", so code_policy asks, except in full access. After approval
sessions_fn(sid, args, stopped) -> (ok, text) runs on the turn's thread (a wait blocks the turn until the reply, or
until Stop), and the finished frame adds session.id read from the first line of the result.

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
import shlex
import shutil
import socket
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
from shiel.code import code_subagents
from shiel.code import code_subsessions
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

# Sessions created with subagents (messages.json "subagents": true) add this tool after the web tools. The text
# holds no runtime numbers (the parallel budget is the adapter's), so it never changes for a session.
AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "agent",
        "description": (
            "Hand one bounded piece of work to a subagent. It starts with an empty context, works on its own and "
            "returns only its final report. Roles: scout (read-only research: finds and reads code and answers "
            "one question with path:line evidence), builder (makes one bounded change and checks it; give each "
            "builder its own files), checker (runs tests, build or lint, or reviews a change, and reports a verdict; "
            "never edits). Delegate only work that is bounded and would take many steps or fill your context "
            "(a broad search, a change in a separate area, a long test run); do small things yourself. A "
            "subagent cannot see this conversation, so put everything it needs in `brief`: the goal, where to "
            "look, the files it may touch, how to verify, and what the report should contain. To run independent "
            "subagents in parallel, call this tool several times in ONE message. Subagents cannot start "
            "subagents or ask the user."),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": list(code_subagents.ROLE_NAMES),
                         "description": "scout (read-only research), builder (one bounded change) or checker (verify, never edits)."},
                "task": {"type": "string", "description": "Short title for the task (a few words)."},
                "brief": {"type": "string", "description": "Full instructions for the subagent."},
            },
            "required": ["role", "task", "brief"],
        },
    },
}

# Sessions created with sub-sessions (messages.json "sessions": true) add this tool after the agent tool (the text and
# schema are code_subsessions', fixed, so a session's tool list never changes).
SESSION_TOOL = {
    "type": "function",
    "function": {
        "name": code_subsessions.TOOL_NAME,
        "description": code_subsessions.DESCRIPTION,
        "parameters": code_subsessions.PARAMETERS,
    },
}

_SESSIONS = (
    "Sessions:\n"
    "- start_session starts a separate session the user can open and follow. Use it for separate work, not for a "
    "result you need to carry on now (that is what a subagent is for). It shares this folder, so give it its own "
    "files, and put in its prompt everything it needs: it can't see this conversation unless you fork it, and a "
    "fork lacks the turn that is running."
)

# Added to the system prompt of sessions that have the agent tool only (older sessions keep their prompt).
_DELEGATION = (
    "Delegation:\n"
    "- The agent tool hands a bounded piece of work to a scout (read-only research), a builder (one bounded "
    "change) or a checker (tests, build, lint; never edits). Each starts with an empty context and returns only "
    "its final report, so brief it completely.\n"
    "- Delegate only work that is bounded and would take many steps or fill your context; do small things "
    "yourself. Launch independent subagents in one message so they run in parallel, and give each builder its "
    "own files.\n"
    "- A subagent's report is a claim: read the changed files or run the check yourself before you tell the user "
    "it works."
)

SUB_MAX_ROUNDS = 30        # model rounds one subagent run may take
SUB_WRAP_UP_ROUNDS = 3     # rounds left when a subagent is told to wrap up
SUB_RESULT_CHARS = 24000   # longest report handed back to the lead
SUB_LIMIT_FALLBACK = ("Stopped after {n} steps before finishing; the work above may be incomplete. "
                      "Check what changed before relying on it.")
SUB_STOPPED = "Stopped: the user stopped this subagent before it finished."
SUB_FLUSH_SECONDS = 0.15   # a run's streamed words go out as one sub_chunk frame at most this often ...
SUB_FLUSH_CHARS = 2000     # ... or as soon as this much has piled up
BUDGET_TTL = 30.0          # seconds the parallel budget (code_subagents.max_parallel) is reused

_SUB_BASE = (
    "You are a Shiel Code subagent (the {role}) working in {cwd} for a lead agent. You cannot see the lead's "
    "conversation: your brief is your whole task. You cannot ask the user questions or start other subagents.\n\n"
    "Actions follow the session's permission mode and OS sandbox boundaries. If an action is declined or blocked, "
    "do not retry it as is; switch approach, or stop and say what you could not do.\n\n")

_SUB_ROLES = {
    "scout": (
        "You are read-only: you cannot change anything. Answer exactly the question in your brief and nothing else. "
        "You have no shell. Search broadly first (search_files for a literal piece of text, not a regular expression; "
        "list_files for a folder or a glob such as **/*.py), then read only what you need with read_file, and stop as soon as you can answer.\n\n"
        "Your final message is all the lead sees. Make it:\n"
        "- Answer: one to three sentences.\n"
        "- Evidence: bullets of `path:line` with a few words each. Quote code only when its exact text matters "
        "(5 lines at most).\n"
        "- Gaps: what you could not determine.\n"
        "Under 250 words. No preamble and no account of your process."),
    "builder": (
        "You make one bounded change for the lead.\n"
        "- Stay inside the files or area named in your brief. If you need to touch anything else, stop and say why.\n"
        "- Other builders may be editing other files in this same folder right now: do not commit, switch branches, "
        "change git config, or install packages.\n"
        "- Read a file before you edit it. Make the smallest change that satisfies the brief, in the style of the "
        "code around it. Run the narrowest check that proves it works (one test file, a type check, a quick "
        "script) when one exists.\n\n"
        "Your final message is all the lead sees. Make it:\n"
        "- Changed: each file with one line on what changed.\n"
        "- Verified: the check you ran and its result, or \"not run\" and why.\n"
        "- Open: anything the lead must decide or follow up.\n"
        "Under 200 words. Do not paste diffs."),
    "checker": (
        "You verify work for the lead and never edit files. Run the checks in your brief (tests, build, lint) with "
        "run_command, or read the change closely with read_file, and report facts.\n\n"
        "Your final message is all the lead sees. Make it:\n"
        "- Verdict: pass, fail, or unclear.\n"
        "- Evidence: the exact failing output trimmed to the relevant lines (15 at most), with path:line.\n"
        "- Cause: only if you are confident.\n"
        "Under 200 words."),
}

# The scout's read-only tools. They exist for sub-runs only (never in TOOLS / CORE_TOOLS, so the lead's tool list and
# system prompt are what they always were) and run in this process, not in a shell: a scout has no run_command, so
# there is no command string to police.
SCAN_MAX_ENTRIES = 200        # most entries (list_files) or matching lines (search_files) one call returns
SCAN_MAX_CHARS = MAX_OUTPUT_CHARS   # ... and most characters
SCAN_MAX_FILES = 50000        # most files one call looks at
SCAN_MAX_FILE_BYTES = 4 * 1024 * 1024   # larger files are skipped by search_files
SCAN_LINE_CHARS = 400         # search_files looks at most this far into a line
SCAN_HIT_CHARS = 240          # a matching line is shown cut to this
SCAN_SECONDS = 25.0           # wall-clock budget of one call
SCAN_SKIP_DIRS = frozenset({".git", "node_modules", "venv", ".venv", "__pycache__"})
SCAN_PATTERN_CHARS = 200      # longest search text or glob
SCAN_MAX_STARSTAR = 4         # most ** wildcards in one glob

LIST_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": (
            "List files under a directory, read-only. Without `pattern`, lists the directory's own entries "
            "(folders end in /). With a glob `pattern` (for example **/*.py or src/*.js), lists every matching file "
            "below it. Glob syntax: * and ? match within one folder or file name, ** as a whole path part matches "
            "any number of folders, [abc] and [a-z] match one character from a set. No braces. Skips .git, "
            "node_modules and venv, binary-looking names are not filtered."),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory to list (default: the project folder)."},
                "pattern": {"type": "string", "description": "Glob such as **/*.py. A pattern without / matches file names at any depth."},
            },
        },
    },
}
SEARCH_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "search_files",
        "description": (
            "Search file contents for a literal piece of text (not a regular expression: every character, "
            "including . * ( [ and |, stands for itself), read-only. Returns path:line: text for each line that "
            "contains it. Skips .git, node_modules, venv and binary files; one line at a time (the first " + str(SCAN_LINE_CHARS) + " "
            "characters of it), so the text cannot span lines."),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Literal text to look for (up to " + str(SCAN_PATTERN_CHARS) + " characters)."},
                "path": {"type": "string", "description": "Directory or file to search (default: the project folder)."},
                "glob": {"type": "string", "description": "Only search files whose path matches this glob (for example *.py or src/**/*.ts; * and ? stay inside one folder, ** crosses folders)."},
                "ignore_case": {"type": "boolean", "description": "Match upper and lower case alike (default: exact case)."},
            },
            "required": ["pattern"],
        },
    },
}
SCOUT_TOOLS = (LIST_FILES_TOOL, SEARCH_FILES_TOOL)
_SCAN_NAMES = frozenset(t["function"]["name"] for t in SCOUT_TOOLS)


def _glob_tokens(seg):
    """One path part of a glob as tokens: ("c", ch), ("?",), ("*",) or ("[", negated, ((lo, hi), ...)). A run of
    stars is one star; ** inside a part (not the whole part) is the same as *."""
    out, i, n = [], 0, len(seg)
    while i < n:
        c = seg[i]
        if c == "*":
            if not out or out[-1] != ("*",):
                out.append(("*",))
        elif c == "?":
            out.append(("?",))
        elif c == "[" and seg.find("]", i + 2) > 0:
            j = seg.find("]", i + 2)
            body = seg[i + 1:j]
            neg = body[:1] in ("!", "^")
            body = body[1:] if neg else body
            ranges, k = [], 0
            while k < len(body):
                if k + 2 < len(body) and body[k + 1] == "-":
                    ranges.append((body[k], body[k + 2]))
                    k += 3
                else:
                    ranges.append((body[k], body[k]))
                    k += 1
            out.append(("[", neg, tuple(ranges)))
            i = j
        else:
            out.append(("c", c))
        i += 1
    return tuple(out)


def _glob_trouble(pattern):
    """None, or why a glob is refused: too long, no path part, or too many ** parts."""
    pat = pattern.strip()
    if len(pat) > SCAN_PATTERN_CHARS:
        return f"it is longer than {SCAN_PATTERN_CHARS} characters"
    if not [p for p in pat.split("/") if p and p != "."]:
        return "it names no file"
    if pat.count("**") > SCAN_MAX_STARSTAR:
        return f"it has more than {SCAN_MAX_STARSTAR} ** wildcards"
    return None


def _glob_compile(pattern):
    """(path parts, name_only) for a glob: * and ? stay inside one path part, a part that is exactly ** crosses
    parts (zero or more; at the end, one or more), [..] is a character class. A pattern without a slash matches
    the file name only. No regular expression is involved: _glob_match is a plain matcher whose worst case is
    polynomial in the pattern and the path, whatever the pattern says."""
    pat = pattern.strip()
    while pat.startswith("./"):
        pat = pat[2:]
    name_only = "/" not in pat
    parts = [p for p in pat.split("/") if p and p != "."]
    return tuple("**" if p == "**" else _glob_tokens(p) for p in parts), name_only


def _glob_class_has(tok, ch):
    return tok[1] != any(lo <= ch <= hi for lo, hi in tok[2])


def _glob_part_match(toks, name):
    """One path part against its tokens: the usual two-pointer wildcard match (remember the last star, retry one
    character further on), O(len(toks) * len(name)) at worst and no recursion."""
    t = n = 0
    star = mark = -1
    nt, nn = len(toks), len(name)
    while n < nn:
        tok = toks[t] if t < nt else None
        if tok is not None and tok[0] == "*":
            star, mark = t, n
            t += 1
        elif tok is not None and (tok[0] == "?" or (tok[0] == "c" and tok[1] == name[n])
                                  or (tok[0] == "[" and _glob_class_has(tok, name[n]))):
            t += 1
            n += 1
        elif star >= 0:
            mark += 1
            t, n = star + 1, mark
        else:
            return False
    while t < nt and toks[t][0] == "*":
        t += 1
    return t == nt


def _glob_match(rx, rel):
    """True when the relative path `rel` ('/'-separated) matches a compiled glob (_glob_compile). Tracks the set
    of path-part positions reachable after each glob part, so a ** part never retries: O(glob parts * path parts)
    part matches."""
    segs, name_only = rx
    if not segs:
        return False
    names = rel.split("/")
    if name_only:
        names = names[-1:]
    total = len(names)
    cur = {0}
    for k, seg in enumerate(segs):
        if seg == "**":
            low = min(cur) + (1 if k == len(segs) - 1 else 0)
            nxt = set(range(low, total + 1))
        else:
            nxt = {j + 1 for j in cur if j < total and _glob_part_match(seg, names[j])}
        if not nxt:
            return False
        cur = nxt
    return total in cur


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
                 sandbox=True, web_enabled=True, agents_md="", subagents=False, sessions=False):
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
        self.subagents = bool(subagents)   # has the agent tool; fixed at creation and saved (like web_enabled)
        self.sessions = bool(sessions)     # has the start_session tool (code_subsessions); fixed and saved likewise
        self.agents_md = str(agents_md or "")
        self.messages = []           # OpenAI chat messages (excluding system prompt)
        self.events = queue.Queue()
        self.lock = threading.Lock()
        self.busy = False
        self.closed = False
        self.cancel_ev = threading.Event()
        self.pending = {}            # rid -> {"ev": Event, "allow": bool, "answers": dict|None, "reply": dict|None, "run": _SubRun|None}
        self.active_proc = None      # subprocess.Popen while run_command is executing
        self.active_resp = None      # http response while streaming
        self.inflight = None         # _Inflight: sockets of the model request being opened or read (abort shuts them)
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
        self.ckpt_lock = threading.Lock()   # subagents edit in parallel: one checkpoint at a time
        self.runs = []               # live _SubRun objects (subagents the running turn started)
        self.runs_lock = threading.Lock()
        self.path_locks = {}         # real path -> Lock: parallel builders read-modify-write one file one at a time
        self.path_locks_lock = threading.Lock()


class _Inflight:
    """The connections of one model request while it is being opened or read, so Stop can cut them from another
    thread. HTTPResponse.close() waits for a thread that is reading the same stream, and a server that accepted
    the connection but never answers leaves the opening thread inside getresponse(), so closing the response is not
    enough: abort() calls shutdown(SHUT_RDWR) and then close() on each socket, which makes the blocked read return
    or raise at once. `cancelled` says whether the owner was stopped; a socket added after that is cut at once
    (the stop may have come before the request had a socket)."""

    def __init__(self, cancelled):
        self._cancelled = cancelled
        self._lock = threading.Lock()
        self._items = []

    def add(self, item):
        """item: a socket, or an HTTPConnection (its socket, once it has one, is the one cut)."""
        with self._lock:
            self._items.append(item)
        if self._cancelled():
            self._cut(item)

    def reset(self):
        with self._lock:
            self._items = []

    def abort(self):
        with self._lock:
            items = list(self._items)
        for item in items:
            self._cut(item)

    @staticmethod
    def _cut(item):
        sock = item if isinstance(item, socket.socket) else getattr(item, "sock", None)
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass
        try:
            sock.close()
        except (OSError, ValueError):
            pass


def _tracked_connection(http_class, req):
    """http_class (HTTPConnection or HTTPSConnection) as a factory whose connections register with the request's
    _Inflight (req._shiel_inflight): the connection when it is made, and each socket before it connects, so a Stop
    reaches the request in every stage. A request without one gets the plain class."""
    track = getattr(req, "_shiel_inflight", None)
    if track is None:
        return http_class

    def create(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *_a, **_kw):
        # socket.create_connection, except that each socket is registered before connect() blocks
        host, port = address
        err = None
        for af, kind, proto, _name, sa in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
            sock = None
            try:
                sock = socket.socket(af, kind, proto)
                if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                track.add(sock)
                sock.connect(sa)
                return sock
            except OSError as e:
                err = e
                if sock is not None:
                    sock.close()
        raise err or OSError("getaddrinfo returned nothing")

    def make(host, **kw):
        conn = http_class(host, **kw)
        conn._create_connection = create
        track.add(conn)
        return conn

    return make


class _TrackedHTTPHandler(urllib.request.HTTPHandler):
    def do_open(self, http_class, req, **kw):
        return super().do_open(_tracked_connection(http_class, req), req, **kw)


class _TrackedHTTPSHandler(urllib.request.HTTPSHandler):
    def do_open(self, http_class, req, **kw):
        return super().do_open(_tracked_connection(http_class, req), req, **kw)


class _SubRun:
    """State of one subagent run: what the single-slot fields of _NativeSession are for the main agent, but
    private to the run (its own history, tool list, system prompt, live process and response, live-output
    callback, context size, cancel event). Everything else (cwd, mode, sandbox, lock, pending requests, event
    queue, MCP and image caches ...) is read through to the session, so the model client and the tools take a
    _SubRun wherever they take a _NativeSession. Writes always stay on the run. Its history is never saved.

    cancel_ev is the run's own: NativeAdapter.cancel / delete / reap / shutdown set it for every live run, and
    cancel_agent sets just one (stopped = True)."""

    def __init__(self, parent, launch_id, role, task, system, tools, slot=0):
        self._parent = parent
        self.parent_id = launch_id        # id of the agent tool call that started this run
        self.role = role
        self.task = task
        self.system = system
        self.tools = tools
        self.tool_names = frozenset(t["function"]["name"] for t in tools)
        self.slot = slot                  # keeps concurrent runs' relay sockets apart (bwrap)
        self.sessions = False             # a subagent never starts a session
        self.messages = []
        self.cancel_ev = threading.Event()
        self.stopped = False              # stopped by its own card's Stop, not by the session's
        self.active_proc = None
        self.active_resp = None
        self.inflight = None              # like the session's: this run's own model request
        self.tool_progress = None
        self.ctx_size = 0
        self.say = []                     # the run's streamed words, journaled once when it ends
        self.pend = []                    # words not yet sent as a sub_chunk frame (_emit coalesces them)
        self.pend_len = 0
        self.pend_at = 0.0                # time.monotonic() of the last sub_chunk frame sent
        self.changed = False              # a file edit of this run landed

    def __getattr__(self, name):          # only for what the run doesn't hold itself
        if name == "_parent":
            raise AttributeError(name)
        return getattr(self._parent, name)

    def frame_id(self, tid):
        """A tool id as the UI sees it: unique across runs even when the model reuses ids like call_0."""
        return f"{self.parent_id}:{tid}"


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
                 pool=None, connectors_fn=None, mcp_factory=None, cfg_fn=None, sessions_fn=None):
        """
        connectors_fn: callable(owner) -> {"mcp_servers": {...}, "skills": [...]} (code_native_mcp); new sessions
                     freeze the enabled servers' tools and a skills index from it.
        mcp_factory: optional test hook(server key, config) -> client with list_tools/call_tool/close.
        cfg_fn:      callable() -> the webui.json dict. With it, a new session gets the agent tool when
                     code_subagents.enabled(cfg) (saved with the session); without it no session has subagents.
                     Its "upstream" and "code_subagents" keys give the parallel budget (code_subagents.max_parallel).
        sessions_fn: callable(parent session id, arguments, stopped) -> (ok, text): the start_session tool
                     (code_subsessions). With it a new session has the tool (saved with the session); without it none does.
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
        self._cfg_fn = cfg_fn
        self._sessions_fn = sessions_fn
        self._budget = None                 # (limit, expires): code_subagents.max_parallel, which may probe the server
        self._budget_lock = threading.Lock()   # guards _budget and _budget_probing only; the probe runs outside it
        self._budget_probing = False
        self._shim_lock = threading.Lock()  # install_shims writes a file; parallel commands must not race on it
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
            return {"on": False, "backend": None, "label": "Not sandboxed",
                    "detail": "Sandbox is not configured for this session."}
        with self._lock:
            st = self._sessions.get(sid) if sid else None
        if st is not None and not st.sandbox:
            return {"on": False, "backend": self.sandbox.have, "label": "Not sandboxed",
                    "detail": "Sandbox was turned off for this session; only approvals restrict it."}
        return self.sandbox.describe()

    # -- subagent settings
    def _cfg(self):
        try:
            cfg = self._cfg_fn() if self._cfg_fn else None
        except Exception:  # noqa: BLE001
            cfg = None
        return cfg if isinstance(cfg, dict) else {}

    def _subagents_enabled(self):
        """Whether a new session gets the agent tool: only when the host passed cfg_fn and did not turn
        code_subagents off."""
        return self._cfg_fn is not None and code_subagents.enabled(self._cfg())

    def _parallel_limit(self):
        """How many subagents run at once (code_subagents.max_parallel). It may probe the model server (a second or
        more), so the answer is reused for BUDGET_TTL seconds and the probe never runs under _budget_lock: a
        session that finds a probe in flight gets the last answer (or the default), and a stale answer is
        refreshed in the background."""
        now = time.monotonic()
        with self._budget_lock:
            cur = self._budget
            if cur is not None and cur[1] >= now:
                return cur[0]
            if self._budget_probing:
                return cur[0] if cur is not None else code_subagents.DEFAULT_SLOTS
            self._budget_probing = True
        if cur is not None:          # stale: answer now, refresh off this thread
            threading.Thread(target=self._probe_budget, daemon=True, name="native-budget").start()
            return cur[0]
        return self._probe_budget()

    def _probe_budget(self):
        cfg = self._cfg()
        try:
            limit = int(code_subagents.max_parallel(cfg, cfg.get("upstream")))
        except Exception:  # noqa: BLE001
            limit = code_subagents.DEFAULT_SLOTS
        limit = max(1, limit)
        with self._budget_lock:
            self._budget = (limit, time.monotonic() + BUDGET_TTL)
            self._budget_probing = False
        return limit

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
            "subagents": st.subagents,
            "sessions": st.sessions,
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
        subs = prefs.get("subagents") if isinstance(prefs.get("subagents"), bool) else self._subagents_enabled()
        sess = prefs.get("sessions") if isinstance(prefs.get("sessions"), bool) else self._sessions_fn is not None
        amd = _load_agents_md(cwd) if agents_md is None else str(agents_md)
        st = _NativeSession(
            sid, project, cwd, owner, tmp, hdir,
            model=model, effort=effort, mode=mode, sandbox=sbx,
            web_enabled=web_on, agents_md=amd, subagents=subs, sessions=sess,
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
        load_prefs["subagents"] = saved.get("subagents") is True   # a session saved before subagents never has them
        load_prefs["sessions"] = saved.get("sessions") is True     # nor one saved before sub-sessions the tool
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
        if isinstance(st, _SubRun):
            run = st
            if frame.get("type") != "message_chunk":
                self._flush_sub(run)         # words held back go out before any other frame of the run
            frame = self._sub_frame(run, frame)
            if frame is None:
                return
            if frame["type"] == "sub_chunk":
                # Streamed live and unrecorded (the whole text is journaled once when the run ends). A model streams
                # tens of chunks a second, and the session buffer holds a few thousand frames shared by every run,
                # so the words are coalesced: one frame per run every SUB_FLUSH_SECONDS, or per SUB_FLUSH_CHARS.
                run.pend.append(frame["text"])
                run.pend_len += len(frame["text"])
                if run.pend_len >= SUB_FLUSH_CHARS or time.monotonic() - run.pend_at >= SUB_FLUSH_SECONDS:
                    self._flush_sub(run)
                return
            st = run._parent
        if record and frame.get("type") not in ("usage", "context", "session_end"):
            to_save = dict(frame)
            if isinstance(to_save.get("intent"), code_policy.Intent):
                to_save["intent"] = to_save["intent"].as_dict()
            if not st.closed:
                self.journal.append(st.id, to_save)
        st.last_active = time.time()
        st.events.put(frame)

    def _flush_sub(self, run):
        """Sends the words a run has held back as one sub_chunk frame (none when nothing is waiting)."""
        if not run.pend:
            return
        text = "".join(run.pend)
        run.pend, run.pend_len, run.pend_at = [], 0, time.monotonic()
        parent = run._parent
        parent.last_active = time.time()
        parent.events.put({"type": "sub_chunk", "parent": run.parent_id, "text": text})

    @staticmethod
    def _sub_frame(run, f):
        """A frame a subagent run emits, as the session's UI gets it: its words become sub_chunk frames, its
        thoughts and context size are dropped (the context gauge is the main agent's), and every tool or
        permission frame names the launch (parent) and the role (agent) and gets a run-unique id."""
        t = f.get("type")
        if t in ("thought_chunk", "context"):
            return None
        if t == "message_chunk":
            text = str(f.get("text") or "")
            run.say.append(text)
            return {"type": "sub_chunk", "parent": run.parent_id, "text": text}
        who = {"name": run.role, "depth": 1}
        if t == "tool":
            return dict(f, id=run.frame_id(f.get("id")), parent=run.parent_id, agent=who)
        if t == "permission" and isinstance(f.get("tool"), dict):
            tool = dict(f["tool"], id=run.frame_id(f["tool"].get("id")), parent=run.parent_id, agent=who)
            return dict(f, tool=tool)
        return f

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
        self._abort_active(st)
        return True

    def _abort_active(self, st):
        """Stops what the session is running right now. Order matters: first every cancel event (the session's and
        each live subagent run's) and the sweep of pending permission prompts, so nothing approved from now on can
        start; only then each shell command is killed and each model response closed (see _abort_one)."""
        st.cancel_ev.set()
        with st.runs_lock:
            runs = list(st.runs)
        for run in runs:
            run.cancel_ev.set()
        with st.lock:
            for req in st.pending.values():
                req["allow"] = False
                req["ev"].set()
        for run in runs:
            self._abort_one(run)
        self._abort_one(st)

    @staticmethod
    def _close_quietly(resp):
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def _abort_one(cls, st):
        """Kills st's shell command, cuts the sockets of its model request (_Inflight.abort: the blocked read
        raises or ends at once, even before the server sent headers) and closes its response. HTTPResponse.close()
        waits for a thread that is reading the same stream, so the close runs on its own thread: one stalled stream
        must not hold up the others' abort."""
        proc = st.active_proc
        if proc is not None and proc.poll() is None:
            hostos.terminate_process_tree(proc)
        track = st.inflight
        if track is not None:
            track.abort()       # first: it frees a thread blocked in a read, which the close below would wait for
        resp = st.active_resp
        if resp is not None:
            threading.Thread(target=cls._close_quietly, args=(resp,), daemon=True, name="native-abort-close").start()

    def cancel_agent(self, sid, tool_id):
        """Stops the one subagent the agent tool call tool_id started (the card's Stop): its run ends and the
        lead gets a "stopped" result; the main agent and the other runs go on. False when no such run is live."""
        with self._lock:
            st = self._sessions.get(sid)
        if not st:
            return False
        with st.runs_lock:
            run = next((r for r in st.runs if r.parent_id == tool_id), None)
        if run is None:
            return False
        run.stopped = True
        run.cancel_ev.set()
        with st.lock:               # its pending approvals end now, as a stop does (not as a denial)
            for req in st.pending.values():
                if req.get("run") is run:
                    req["allow"] = False
                    req["ev"].set()
        self._abort_one(run)
        return True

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
        """Depends only on what is fixed for the session (cwd, AGENTS.md, whether the sandbox note applies,
        whether it has the agent tool), never on the mode, so toggling mode or sandbox keeps the KV cache. The
        sandbox note is decided on the first call and saved with the messages. A subagent run has its own
        (st.system, built by _sub_system)."""
        if isinstance(st, _SubRun):
            return st.system
        if st.sandbox_note is None:
            s_note = ""
            if self.sandbox and self.sandbox.active and st.sandbox:
                s_note = self.sandbox.note(st.tmp) or ""
            st.sandbox_note = s_note
        parts = [_SYSTEM_BASE.format(cwd=st.cwd)]
        if st.subagents:
            parts.append(_DELEGATION)
        if st.sessions:
            parts.append(_SESSIONS)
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
        if isinstance(st, _SubRun):
            return st.tools
        base = TOOLS if st.web_enabled else CORE_TOOLS
        if st.subagents:
            base = base + [AGENT_TOOL]
        if st.sessions:
            base = base + [SESSION_TOOL]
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
                did, cancelled = self._run_tool_calls(st, tool_calls, created)
                changed = changed or did
                if cancelled:
                    reason = "cancelled"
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

    def _run_tool_calls(self, st, tool_calls, created):
        """Runs one assistant message's tool calls in order and appends each result to the history. Calls to
        the agent tool that follow each other run at the same time (_run_agents); every other call runs on its
        own. Returns (changed, cancelled): whether a file edit landed, and whether the turn was cancelled."""
        changed = False
        i = 0
        while i < len(tool_calls):
            if st.cancel_ev.is_set() or st.closed:
                return changed, True
            j = i + 1
            if self._is_agent_call(st, tool_calls[i]):
                while j < len(tool_calls) and self._is_agent_call(st, tool_calls[j]):
                    j += 1
                batch = tool_calls[i:j]
                texts = self._run_agents(st, batch)
            else:
                batch = tool_calls[i:j]
                tc = batch[0]
                if tc["name"] == "write_file":
                    _note_created(st, tc, created)
                texts = [self._execute_tool_call(st, tc)]
            for tc, text in zip(batch, texts):
                if tc.get("changed") or (tc.get("ok") and tc["name"] in ("write_file", "edit_file")):
                    changed = True
                st.messages.append({"role": "tool", "tool_call_id": tc["id"], "name": tc["name"], "content": text})
            self._save_messages(st)
            i = j
        return changed, False

    @staticmethod
    def _is_agent_call(st, tc):
        return tc["name"] == "agent" and st.subagents

    def _run_agents(self, st, batch):
        """Runs agent tool calls (one assistant message's consecutive ones) at once, at most the parallel budget
        (_parallel_limit) at a time; the rest wait for a free place. Returns their results in call order. It
        returns only when every run has ended, so no frame of a run follows the turn's turn_end. The workers are
        daemon threads (a pool's workers are joined at interpreter exit, which would make a shutdown wait for live
        runs of up to 30 rounds); shutdown still cancels the runs, which ends the workers. A launch that was still
        queued when the turn was stopped never starts: it returns "Cancelled by user." without a frame."""
        def one(tc):
            if st.cancel_ev.is_set() or st.closed:
                tc["ok"] = False
                return "Cancelled by user."
            try:
                return self._execute_tool_call(st, tc)
            except Exception as e:  # noqa: BLE001  (one failed launch must not lose the others' reports)
                return f"Error: {str(e) or e.__class__.__name__}"

        if len(batch) == 1:
            return [one(batch[0])]
        results = [None] * len(batch)
        todo = queue.Queue()
        for i in range(len(batch)):
            todo.put(i)

        def work():
            while True:
                try:
                    i = todo.get_nowait()
                except queue.Empty:
                    return
                results[i] = one(batch[i])

        workers = max(1, min(len(batch), self._parallel_limit()))
        threads = [threading.Thread(target=work, daemon=True, name=f"native-sub-{st.id[:8]}-{n}")
                   for n in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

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
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _TrackedHTTPHandler, _TrackedHTTPSHandler)
        return opener.open(req, timeout=timeout)

    def _stream_sse(self, st, url, headers, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")

        def gone():
            return st.cancel_ev.is_set() or st.closed

        # Stop cuts this request's sockets from another thread (_abort_one): a read blocked on a server that never
        # answers returns at once, and whatever it raises or ends with is a stop, not an error.
        track = _Inflight(gone)
        req._shiel_inflight = track
        st.inflight = track
        resp = None
        try:
            attempt = 0
            while True:
                if gone():
                    raise _Cancelled()
                retry_after = None
                track.reset()
                try:
                    resp = self._open(req, 300)
                    break
                except urllib.error.HTTPError as e:
                    detail = ""
                    try:
                        detail = e.read().decode("utf-8", errors="replace")[:400]
                    except Exception:  # noqa: BLE001
                        pass
                    if gone():
                        raise _Cancelled() from None
                    if e.code not in RETRY_STATUSES or attempt >= MAX_API_RETRIES:
                        raise RuntimeError(f"Model API returned HTTP {e.code}: {detail or e.reason}") from None
                    reason = f"HTTP {e.code}"
                    retry_after = _retry_after(e.headers.get("Retry-After") if e.headers else None)
                except (urllib.error.URLError, ConnectionResetError, TimeoutError, http.client.RemoteDisconnected) as e:
                    if gone():
                        raise _Cancelled() from None
                    why = getattr(e, "reason", None) or str(e) or e.__class__.__name__
                    if attempt >= MAX_API_RETRIES:
                        raise code_agents.AgentDown(f"Can't reach model API at {url}: {why}") from None
                    reason = str(why)
                except (OSError, http.client.HTTPException):
                    if gone():
                        raise _Cancelled() from None
                    raise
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
                    if gone():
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
                if gone():       # a cut socket ends the stream like a server that closed it
                    raise _Cancelled()
            except _Cancelled:
                raise
            except Exception:  # noqa: BLE001
                if gone():
                    raise _Cancelled() from None
                raise
        finally:
            st.active_resp = None
            if st.inflight is track:
                st.inflight = None
            if resp is not None:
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
        for the format). Best effort: a failure here never stops the edit. Parallel subagents edit through the same
        turn, so one checkpoint runs at a time (a second edit of a file waits until its first backup exists)."""
        with st.ckpt_lock:
            self._checkpoint_locked(st, real)

    def _checkpoint_locked(self, st, real):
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

    def rewind_paths(self, sid, pid):
        """The files a Rewind to pid with files would write or delete (from the turns' backups)."""
        st = self._get(sid)
        i = next((k for k, t in enumerate(st.turns) if t["pid"] == pid), -1)
        if i < 0:
            return []
        return [e["path"] for t in st.turns[i:] for e in self._read_manifest(self._ckpt_dir(sid, t["pid"]))]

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
                                                "subagents", "sessions", "agents_md", "mcp_tools", "mcp_map",
                                                "skills_index")}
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
        if name in _SCAN_NAMES:
            # A listing or a search looks around a folder: kind "search", judged by code_policy like a read (plan mode
            # included). The folder is named in paths unless it is the project itself, which code_policy would
            # count as outside the project's files.
            p = _resolve_path(cwd, args.get("path"))
            project = raw_tool.get("project")
            here = bool(project) and os.path.realpath(p) == os.path.realpath(project)
            where = "the project" if here else _short_path(cwd, p)
            what = " ".join(str(args.get("pattern") or "").split())[:60]
            title = f"Search {where} for {what}" if name == "search_files" else \
                f"List files in {where}" + (f" ({what})" if what else "")
            return code_policy.Intent(kind="search", paths=[] if here else [p], title=title, tool=name)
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
            return code_policy.Intent(kind="fetch", query=q, title=f"Web search: {q[:80]}", tool=name)
        if name == "fetch_url":
            u = str(args.get("url") or "")
            return code_policy.Intent(kind="fetch", url=u, title=f"Fetch {u[:2000]}", tool=name)
        if name == "ask_user":
            qs = _format_questions(args.get("questions"))
            title = qs[0]["question"] if qs else "Question"
            return code_policy.Intent(kind="other", title=title, tool=name, questions=qs or None)
        if name == "exit_plan_mode":
            return code_policy.Intent(kind="other", ask="plan", title="Plan ready for review", tool=name)
        if name == "agent":
            role = args.get("role") if args.get("role") in code_subagents.ROLE_NAMES else None
            what = " ".join(str(args.get("task") or "").split())[:120]
            title = f"Start a {role} subagent" if role else "Start a subagent"
            # code_policy approves a launch of Shiel's own role (plan mode: scout only); its own requests come back here
            return code_policy.Intent(kind="other", title=f"{title}: {what}" if what else title, tool=name,
                                      subagent=role)
        if name == code_subsessions.TOOL_NAME:
            # code_policy asks the user (full access: goes ahead); plan mode is refused before this is asked
            return code_policy.Intent(kind="other", title=code_subsessions.intent_title(args), tool=name,
                                      subagent=code_subsessions.INTENT)
        return code_policy.Intent(kind="other", title=name or "tool", tool=name)

    # -- file tool guards
    _PROTECTED_TAIL = "is protected by the sandbox and can't be read or changed here."

    def _protected_reason(self, st, path):
        """None, or a short reason when the sandbox would hide path from run_command, so the in-process
        file tools must not touch it either. Applies only while the shell sandbox is on for the session.
        The deny list is the one code_sandbox.plan() hands the OS sandbox (SENSITIVE home paths, Shiel's
        data/config, other Code projects, other accounts' agent homes) plus the native state folder; the
        session's own agent home and temp folder stay open. Symlinks are resolved like code_policy does."""
        rules = self._protection_rules(st)
        if rules is None:
            return None
        return self._denied_real(rules, code_policy._resolve(path))

    def _protection_rules(self, st):
        """(open folders, denied folders) _protected_reason judges by, or None when nothing is protected. Built once
        per call so a directory walk (list_files, search_files) does not rebuild the sandbox plan for every file."""
        box = self.sandbox
        if box is None or not box.active or not st.sandbox:
            return None
        keep = [os.path.realpath(x) for x in (st.home_dir, st.tmp) if x]
        p = code_sandbox.plan(st.project, st.tmp, st.home_dir, box.settings, protect=box.protect,
                              others=box.others(st.project), agents_root=self.homes_root, ports=box.ports)
        return keep, list(p.deny) + [os.path.realpath(self.native_dir)]

    @staticmethod
    def _denied_real(rules, real):
        """"protected path" when the real (symlink-free) path is under a denied folder and not under an open one."""
        keep, deny = rules
        if any(code_sandbox._inside_exact(real, k) for k in keep):
            return None
        for d in deny:
            if code_sandbox._inside(real, d):
                return "protected path"
        return None

    _OUTSIDE_TAIL = ("is outside this project. While the sandbox is on, file tools read only the project and "
                     "the folders an admin allowed.")

    def _outside_reason(self, st, path):
        """None, or why a file tool may not read path: with the sandbox on for the session (and outside full access)
        only the project, the session folder, the session's own agent home and temp folder, and code_sandbox's
        "read"/"write" folders are readable. Symlinks and ".." are resolved first."""
        box = self.sandbox
        if box is None or not box.active or not st.sandbox or st.mode == "full":
            return None
        real = code_policy._resolve(path)
        roots = [st.project, st.cwd, st.home_dir, st.tmp,
                 *(box.settings.get("read") or []), *(box.settings.get("write") or [])]
        for root in roots:
            if root and code_sandbox._inside_exact(real, os.path.realpath(os.path.expanduser(root))):
                return None
        return "outside the project"

    def _outside_msg(self, st, path):
        return f"{_short_path(st.cwd, path)} {self._OUTSIDE_TAIL}"

    def _read_block(self, st, path):
        """The tool result tuple for a path a file tool may not read, or None."""
        blocked = self._protected_result(st, path)
        if blocked:
            return blocked
        if self._outside_reason(st, path) is None:
            return None
        return False, "Error: " + self._outside_msg(st, path), None, "Blocked: outside the project"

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

        if isinstance(st, _SubRun) and name not in st.tool_names:   # a subagent has only the tools its role gets
            names = ", ".join(t["function"]["name"] for t in st.tools)
            return f"unknown tool '{name}'. Available tools: {names}."
        if name in _SCAN_NAMES and isinstance(st, _SubRun):    # a scout's read-only tools; the lead falls to "unknown tool"
            return self._validate_scan_args(st, name, args)
        if name == "agent" and st.subagents:
            if args.get("role") not in code_subagents.ROLE_NAMES:
                return "agent needs a `role`: one of " + ", ".join(code_subagents.ROLE_NAMES) + "."
            if not text("task"):
                return "agent needs a non-empty `task`: a short title."
            if not text("brief"):
                return "agent needs a non-empty `brief`: the full instructions, since the subagent can't see this conversation."
            if st.mode == "plan" and args["role"] != "scout":
                return "In plan mode only a scout subagent can run (it is read-only). Plan first, then delegate once the plan is approved."
            return None
        if name == code_subsessions.TOOL_NAME and st.sessions:
            if st.mode == "plan":
                return code_subsessions.PLAN_MODE
            return code_subsessions.validate(args)[1]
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
            if name == "read_file" and self._outside_reason(st, path) is not None:
                return self._outside_msg(st, path)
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

    def _request_permission(self, st, tc_id, name, args, intent, diff_content=None, ui=None, extra=None):
        rid = "req-" + secrets.token_hex(6)
        ev = threading.Event()
        req = {"ev": ev, "allow": False, "answers": None, "reply": None,
               "run": st if isinstance(st, _SubRun) else None}   # whose prompt: cancel_agent releases just that run's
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
        if extra:
            tool_info.update(extra)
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

        intent = self.normalize({"name": name, "arguments": args, "cwd": st.cwd, "project": st.project})
        tool_base = {
            "type": "tool",
            "id": tc_id,
            "kind": intent.kind,
            "name": name,
            "title": intent.title,
            "command": intent.command,
            "path": intent.paths[0] if intent.paths else None,
        }
        if name == "agent" and st.subagents and intent.subagent and not isinstance(st, _SubRun):   # the launch card: role, task, and where it works (no card for a call to a tool the session lacks)
            tool_base["description"] = " ".join(str(args.get("task") or "").split())[:120]
            tool_base["delegate"] = {"type": intent.subagent, "isolation": None, "background": False}
        extra = None
        if name == code_subsessions.TOOL_NAME and st.sessions and not isinstance(st, _SubRun):
            extra = code_subsessions.frame_fields(args)   # the card: title, whether it forks, the prompt
            tool_base.update(extra)
        self._emit(st, dict(tool_base, status="pending"))

        if name == "exit_plan_mode" and not isinstance(st, _SubRun):   # its own checks (plan mode, plan text) come before any permission frame
            return self._exit_plan_mode(st, tc, tool_base, intent, args)

        # A call that can't work is refused before any permission frame (which would notify the user).
        bad =self._validate_tool_args(st, name, args)
        if bad:
            done = dict(tool_base, status="failed", content=[{"type": "text", "text": bad}])
            if bad.endswith(self._PROTECTED_TAIL):
                done["blocked"] = "Blocked: protected path"
            elif bad.endswith(self._OUTSIDE_TAIL):
                done["blocked"] = "Blocked: outside the project"
            self._emit(st, done)
            return bad if bad.startswith("Error:") else "Error: " + bad

        diff_content = self._preview_diff(st, name, args)
        allowed, answers, _reply = self._request_permission(st, tc_id, name, args, intent, diff_content=diff_content,
                                                            extra=extra)
        if not allowed and (st.cancel_ev.is_set() or st.closed):   # Stop (or a delete) ended the wait: not a denial
            self._emit(st, dict(tool_base, status="failed", content=[{"type": "text", "text": "Cancelled by user."}]))
            return "Cancelled by user."
        if not allowed:
            note = _denial_note(intent, st.cwd)
            self._emit(st, dict(tool_base, status="failed", content=[{"type": "text", "text": note}]))
            return f"Error: this action was not approved. {note}"

        if name == "ask_user":
            ans_text = json.dumps(answers or {}, ensure_ascii=False)
            self._emit(st, dict(tool_base, status="completed", content=[{"type": "text", "text": ans_text}]))
            return f"User answers: {ans_text}"

        self._emit(st, dict(tool_base, status="in_progress"))
        if name == "agent":   # the run reports through its own frames; agent calls in parallel share no progress slot
            return self._launch_agent(st, tc, tool_base, args)
        if extra is not None:
            return self._start_session(st, tc, tool_base, args)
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

    def _start_session(self, st, tc, tool_base, args):
        """Runs an approved start_session call (code_subsessions.start through the host's sessions_fn). With
        wait it returns when the sub-session's first reply is in, or when this turn is stopped."""
        stopped = lambda: st.cancel_ev.is_set() or st.closed   # noqa: E731
        try:
            ok, text = self._sessions_fn(st.id, args, stopped) if self._sessions_fn else (False, "Sub-sessions aren't available here.")
        except Exception as e:  # noqa: BLE001
            ok, text = False, f"Couldn't start the sub-session: {e}"
        done = dict(tool_base, status="completed" if ok else "failed", content=[{"type": "text", "text": text[:16000]}])
        sid = code_subsessions.session_id_from(text) if ok else None
        if sid:
            done["session"] = dict(done.get("session") or {}, id=sid)
        self._emit(st, done)
        tc["ok"] = bool(ok)
        return text if ok else "Error: " + text

    # -- subagents
    def _sub_tools(self, st, role):
        """The tool schemas a subagent of this role gets. Never agent, ask_user or exit_plan_mode, and no MCP
        tools. scout: read_file, list_files and search_files (read-only, in-process: no shell) and the session's
        web tools. checker: run_command and read_file. builder: those, edit_file and write_file, and the web
        tools."""
        by = {t["function"]["name"]: t for t in TOOLS}
        by.update({t["function"]["name"]: t for t in SCOUT_TOOLS})
        names = {"scout": ["read_file", "list_files", "search_files"],
                 "checker": ["run_command", "read_file"],
                 "builder": ["run_command", "read_file", "edit_file", "write_file"]}[role]
        if role != "checker" and st.web_enabled:
            names = names + ["web_search", "fetch_url"]
        return [by[n] for n in names]

    @staticmethod
    def _sub_system(st, role):
        """A subagent's system prompt: fixed for the session and role (parallel runs of one role share a
        cached prefix). It carries the sandbox note and AGENTS.md, like the main agent's."""
        parts = [_SUB_BASE.format(role=role, cwd=st.cwd) + _SUB_ROLES[role]]
        if st.sandbox_note:
            parts.append(st.sandbox_note)
        if st.agents_md:
            parts.append(f"Project instructions (AGENTS.md):\n{st.agents_md}")
        return "\n\n".join(parts)

    def _new_run(self, st, launch_id, role, task, brief):
        """Registers a subagent run on the session. A cancel that happened before this call ends it at once."""
        with st.runs_lock:
            taken = {r.slot for r in st.runs}
            slot = next(n for n in range(len(taken) + 1) if n not in taken)
            run = _SubRun(st, launch_id, role, task, self._sub_system(st, role), self._sub_tools(st, role),
                          slot=slot)
            run.messages.append({"role": "user", "content": f"Task: {task}\n\n{brief}"})
            run.ctx_size = st.ctx_size
            st.runs.append(run)
        if st.cancel_ev.is_set() or st.closed:
            run.cancel_ev.set()
        return run

    def _launch_agent(self, st, tc, tool_base, args):
        """Runs the subagent an approved agent call asks for, and returns its final report as the tool result.
        The launch's frame goes completed (the report is its content) or failed (stopped, cancelled, error)."""
        role, task = args["role"], tool_base["description"]
        run = self._new_run(st, tc["id"], role, task, args["brief"].strip())
        state, ok = "completed", True
        try:
            text = self._run_subagent(run)
        except _Cancelled:
            ok = False
            text = "Cancelled by user." if (st.cancel_ev.is_set() or st.closed) else SUB_STOPPED
        except Exception as e:  # noqa: BLE001
            ok = False
            text = f"Error: the {role} subagent failed: {str(e) or e.__class__.__name__}"
        finally:
            with st.runs_lock:
                if run in st.runs:
                    st.runs.remove(run)
        self._flush_sub(run)   # the run's last words go out before its final frame
        said = "".join(run.say)
        if said and not st.closed:   # the words were streamed unrecorded; history keeps them once
            self.journal.append(st.id, {"type": "sub_chunk", "parent": tc["id"], "text": said})
        text = _clip(text, SUB_RESULT_CHARS)
        if not ok:
            state = "failed"
        self._emit(st, dict(tool_base, status=state, content=[{"type": "text", "text": text[:16000]}]))
        tc["ok"], tc["changed"] = ok, run.changed
        return text

    def _run_subagent(self, run):
        """The subagent's own turn loop: model call, tool calls, until it answers without tools (its final
        text is returned) or SUB_MAX_ROUNDS rounds have passed. Raises _Cancelled when the run is stopped."""
        for rnd in range(SUB_MAX_ROUNDS):
            if run.cancel_ev.is_set() or run.closed:
                raise _Cancelled()
            assistant_msg, tool_calls = self._call_model(run)
            if run.cancel_ev.is_set() or run.closed:
                raise _Cancelled()
            run.messages.append(assistant_msg)
            if not tool_calls:
                return (assistant_msg.get("content") or "").strip() or "(the subagent returned no report)"
            for tc in tool_calls:
                if run.cancel_ev.is_set() or run.closed:
                    raise _Cancelled()
                text = self._execute_tool_call(run, tc)
                if tc.get("ok") and tc["name"] in ("write_file", "edit_file"):
                    run.changed = True
                run.messages.append({"role": "tool", "tool_call_id": tc["id"], "name": tc["name"], "content": text})
            if rnd == SUB_MAX_ROUNDS - SUB_WRAP_UP_ROUNDS - 1:
                _append_to_last_tool(run, (
                    f"\n\n[Shiel: {SUB_WRAP_UP_ROUNDS} steps left. Finish the current step, then stop calling "
                    "tools and give your final report.]"))
        _append_to_last_tool(run, (
            "\n\n[Shiel: step limit reached. Do not call tools. Write your final report now: what you did, "
            "what you found or changed, and what is left undone.]"))
        if run.cancel_ev.is_set() or run.closed:
            raise _Cancelled()
        try:
            assistant_msg, _ = self._call_model(run)
        except _Cancelled:
            raise
        except Exception:  # noqa: BLE001
            if run.cancel_ev.is_set() or run.closed:
                raise _Cancelled() from None
            assistant_msg = {"content": None}
        if run.cancel_ev.is_set() or run.closed:
            raise _Cancelled()
        return (assistant_msg.get("content") or "").strip() or SUB_LIMIT_FALLBACK.format(n=SUB_MAX_ROUNDS)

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
            if name in _SCAN_NAMES and isinstance(st, _SubRun) and name in st.tool_names:
                return self._tool_list_files(st, args) if name == "list_files" else self._tool_search_files(st, args)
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
        blocked = self._read_block(st, path)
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

    # -- a scout's read-only tools (list_files, search_files)
    def _validate_scan_args(self, st, name, args):
        """None, or what is wrong with a list_files / search_files call. Runs before the permission prompt."""
        raw = args.get("path")
        if raw is not None and not isinstance(raw, str):
            return "`path` must be a string."
        path = _resolve_path(st.cwd, raw)
        short = _short_path(st.cwd, path)
        if self._protected_reason(st, path) is not None:
            return self._protected_msg(st, path)
        if self._outside_reason(st, path) is not None:
            return self._outside_msg(st, path)
        if not os.path.exists(path):
            return f"{short} does not exist. Check the path (relative paths start at {st.cwd})."
        for key in ("pattern", "glob"):
            if args.get(key) is not None and not isinstance(args.get(key), str):
                return f"`{key}` must be a string."
        if name == "list_files":
            if not os.path.isdir(path) and not os.path.isfile(path):
                return f"{short} is neither a folder nor a file."
            if args.get("pattern") is not None and not str(args["pattern"]).strip():
                return "`pattern` is a glob such as **/*.py; leave it out to list the folder's own entries."
            why = _glob_trouble(args["pattern"]) if args.get("pattern") is not None else None
            return f"`pattern` was not run: {why}. Use a shorter glob." if why else None
        pat = args.get("pattern")
        if not isinstance(pat, str) or not pat:
            return "search_files needs a non-empty `pattern` (the literal text to look for)."
        if len(pat) > SCAN_PATTERN_CHARS:
            return f"`pattern` is longer than {SCAN_PATTERN_CHARS} characters. Search for a shorter piece of it."
        if "\n" in pat or "\r" in pat:
            return "`pattern` is matched one line at a time and cannot contain a line break."
        if args.get("ignore_case") is not None and not isinstance(args.get("ignore_case"), bool):
            return "`ignore_case` must be true or false."
        if isinstance(args.get("glob"), str):
            if not args["glob"].strip():
                return "`glob` is a pattern such as *.py; leave it out to search every file."
            why = _glob_trouble(args["glob"])
            if why:
                return f"`glob` was not run: {why}. Use a shorter glob."
        return None

    def _scan_files(self, st, real_top, rules, stats, deadline):
        """Yields (relative path, path to open) for each regular text-candidate file under real_top (a real folder),
        in name order. Symlinks are never followed: a link to a file inside real_top is yielded as its target, any
        other link is skipped. A folder or file the sandbox would hide (rules, see _protection_rules) is skipped,
        and so are SCAN_SKIP_DIRS below the top. stats counts what was left out; stats["stop"] says why a walk ended
        early ("files", "time", "stopped")."""
        def entries(rel_dir, real_dir):
            try:
                with os.scandir(real_dir) as it:
                    return sorted(it, key=lambda e: e.name)
            except OSError:
                return []

        stack = [(entries("", real_top), 0, "", real_top)]
        while stack:
            ents, i, rel_dir, real_dir = stack.pop()
            while i < len(ents):
                e = ents[i]
                i += 1
                if st.cancel_ev.is_set() or st.closed:
                    stats["stop"] = "stopped"
                    return
                if time.monotonic() > deadline:
                    stats["stop"] = "time"
                    return
                rel = rel_dir + e.name
                real = os.path.join(real_dir, e.name)
                try:
                    link = e.is_symlink()
                    is_dir = e.is_dir(follow_symlinks=False)
                    is_file = e.is_file(follow_symlinks=False)
                except OSError:
                    continue
                if link:
                    try:
                        target = os.path.realpath(real)
                        ok = (code_sandbox._inside_exact(target, real_top) and os.path.isfile(target)
                              and not (rules and self._denied_real(rules, target)))
                    except OSError:
                        ok = False
                    if not ok:
                        stats["links"] += 1
                        continue
                    real, is_file = target, True
                elif is_dir:
                    if e.name in SCAN_SKIP_DIRS:
                        continue
                    if rules and self._denied_real(rules, real):
                        stats["protected"] += 1
                        continue
                    stack.append((ents, i, rel_dir, real_dir))
                    stack.append((entries(rel + "/", real), 0, rel + "/", real))
                    break
                if not is_file:
                    continue
                if rules and self._denied_real(rules, real):
                    stats["protected"] += 1
                    continue
                stats["files"] += 1
                if stats["files"] > SCAN_MAX_FILES:
                    stats["stop"] = "files"
                    return
                yield rel, real

    @staticmethod
    def _scan_notes(stats):
        notes = []
        if stats.get("secret"):
            notes.append(f"{stats['secret']} secret file(s) skipped; search one by its path")
        if stats.get("protected"):
            notes.append(f"{stats['protected']} protected path(s) skipped")
        if stats.get("links"):
            notes.append(f"{stats['links']} symlink(s) not followed")
        if stats.get("binary"):
            notes.append(f"{stats['binary']} binary file(s) skipped")
        if stats.get("big"):
            notes.append(f"{stats['big']} file(s) over {SCAN_MAX_FILE_BYTES // (1024 * 1024)} MB skipped")
        stop = stats.get("stop")
        if stop == "time":
            notes.append(f"stopped after {int(SCAN_SECONDS)} s; narrow the path or glob")
        elif stop == "files":
            notes.append(f"stopped after {SCAN_MAX_FILES} files; narrow the path or glob")
        elif stop == "stopped":
            notes.append("stopped")
        return notes

    def _scan_root(self, st, args):
        """(real path, path as given, rules, None) of the folder or file a scout call looks at, or (None, None, None,
        error result tuple)."""
        path = _resolve_path(st.cwd, args.get("path"))
        blocked = self._read_block(st, path)
        if blocked:
            return None, None, None, blocked
        if not os.path.exists(path):
            return None, None, None, (False, f"Error: not found: {path}", None, None)
        return os.path.realpath(path), path, self._protection_rules(st), None

    def _tool_list_files(self, st, args):
        real_top, base, rules, err = self._scan_root(st, args)
        if err:
            return err
        short = _short_path(st.cwd, base)
        isfile = os.path.isfile(real_top)

        def shown(rel):   # relative to the session folder, so the model can hand it to read_file as it is
            return short if isfile else _short_path(st.cwd, os.path.join(base, rel))

        pattern = args.get("pattern")
        pattern = pattern.strip() if isinstance(pattern, str) and pattern.strip() else None
        stats = {"files": 0, "protected": 0, "links": 0, "stop": None}
        deadline = time.monotonic() + SCAN_SECONDS
        out, size, cut = [], 0, False

        def add(line):
            nonlocal size, cut
            if len(out) >= SCAN_MAX_ENTRIES or size + len(line) + 1 > SCAN_MAX_CHARS:
                cut = True
                return False
            out.append(line)
            size += len(line) + 1
            return True

        if os.path.isfile(real_top):
            add(short)
        elif pattern is None:   # the folder's own entries, like ls
            try:
                with os.scandir(real_top) as it:
                    ents = sorted(it, key=lambda e: e.name)
            except OSError as e:
                return False, f"Error: can't list {short}: {e.strerror or e}", None, None
            for e in ents:
                if st.cancel_ev.is_set() or st.closed:   # skipped entries never reach add(), so check here
                    stats["stop"] = "stopped"
                    break
                if time.monotonic() > deadline:
                    stats["stop"] = "time"
                    break
                real = os.path.join(real_top, e.name)
                try:
                    link, is_dir = e.is_symlink(), e.is_dir(follow_symlinks=False)
                    if not link and not is_dir and not e.is_file(follow_symlinks=False):
                        continue
                    if link:
                        target = os.path.realpath(real)
                        if not code_sandbox._inside_exact(target, real_top) or (rules and self._denied_real(rules, target)):
                            stats["links"] += 1
                            continue
                        real = target
                    elif is_dir and e.name in SCAN_SKIP_DIRS:
                        continue
                except OSError:
                    continue
                if rules and self._denied_real(rules, real):
                    stats["protected"] += 1
                    continue
                if not add(e.name + ("@" if link else "/" if is_dir else "")):
                    break
        else:
            rx = _glob_compile(pattern)
            for rel, _real in self._scan_files(st, real_top, rules, stats, deadline):
                if _glob_match(rx, rel) and not add(shown(rel)):
                    break
        label = f"{short} matching {pattern}" if pattern else short
        head = f"{len(out)} entr{'y' if len(out) == 1 else 'ies'} in {label}"
        notes = self._scan_notes(stats)
        if cut:
            notes.insert(0, f"truncated at {len(out)} entries; narrow the path or pattern")
        text = head + ("\n" + "\n".join(out) if out else "") + ("\n[" + "; ".join(notes) + "]" if notes else "")
        return True, text, None, None

    def _tool_search_files(self, st, args):
        real_top, base, rules, err = self._scan_root(st, args)
        if err:
            return err
        short = _short_path(st.cwd, base)
        isfile = os.path.isfile(real_top)

        def shown(rel):   # relative to the session folder, so the model can hand it to read_file as it is
            return short if isfile else _short_path(st.cwd, os.path.join(base, rel))

        pat = args["pattern"]
        fold = bool(args.get("ignore_case"))
        needle = pat.casefold() if fold else pat
        glob = args.get("glob")
        grx = _glob_compile(glob) if isinstance(glob, str) and glob.strip() else None
        stats = {"files": 0, "protected": 0, "links": 0, "binary": 0, "big": 0, "stop": None}
        deadline = time.monotonic() + SCAN_SECONDS
        hits, size, files_hit, cut = [], 0, set(), False
        if os.path.isfile(real_top):
            if rules and self._denied_real(rules, real_top):
                return self._protected_result(st, real_top) or (False, "Error: protected path", None, None)
            source = iter([(os.path.basename(real_top), real_top)])
        else:
            source = self._scan_files(st, real_top, rules, stats, deadline)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        scanned = 0
        for rel, real in source:
            if grx is not None and not _glob_match(grx, rel):
                continue
            # a folder search never prints a secret file's lines: naming the file asks first (code_policy)
            if not isfile and (code_policy.secret_path(rel) or code_policy.secret_name(os.path.basename(real))):
                stats["secret"] = stats.get("secret", 0) + 1
                continue
            try:
                fd = os.open(real, flags)
            except OSError:
                continue
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    os.close(fd)
                    continue
                if info.st_size > SCAN_MAX_FILE_BYTES:
                    os.close(fd)
                    stats["big"] += 1
                    continue
                fp = os.fdopen(fd, "rb")
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                continue
            with fp:
                try:
                    if b"\0" in fp.read(BINARY_PROBE_BYTES):
                        stats["binary"] += 1
                        continue
                    fp.seek(0)
                    scanned += 1
                    n = 0
                    while True:
                        raw = fp.readline(SCAN_LINE_CHARS + 1)
                        if not raw:
                            break
                        n += 1
                        if len(raw) > SCAN_LINE_CHARS and not raw.endswith(b"\n"):
                            while True:   # the rest of a long line is read and dropped, never matched
                                rest = fp.readline(65536)
                                if not rest or rest.endswith(b"\n"):
                                    break
                        if time.monotonic() > deadline or st.cancel_ev.is_set() or st.closed:
                            stats["stop"] = "stopped" if (st.cancel_ev.is_set() or st.closed) else "time"
                            break
                        line = raw[:SCAN_LINE_CHARS].decode("utf-8", errors="replace").rstrip("\r\n")
                        if needle in (line.casefold() if fold else line):
                            snip = line.strip()
                            if len(snip) > SCAN_HIT_CHARS:
                                snip = snip[:SCAN_HIT_CHARS] + "…"
                            row = f"{shown(rel)}:{n}: {snip}"
                            if len(hits) >= SCAN_MAX_ENTRIES or size + len(row) + 1 > SCAN_MAX_CHARS:
                                cut = True
                                break
                            hits.append(row)
                            size += len(row) + 1
                            files_hit.add(rel)
                except OSError:
                    continue
            if cut or stats["stop"]:
                break
        notes = self._scan_notes(stats)
        if cut:
            notes.insert(0, f"truncated at {len(hits)} matches; narrow the path, glob or pattern")
        where = short if not glob else f"{short} (files matching {glob})"
        if not hits:
            head = f"No matches for {pat!r} in {scanned} file(s) under {where}"
        else:
            head = (f"{len(hits)} matching line{'s' if len(hits) != 1 else ''} in {len(files_hit)} "
                    f"file{'s' if len(files_hit) != 1 else ''} under {where}")
        text = head + ("\n" + "\n".join(hits) if hits else "") + ("\n[" + "; ".join(notes) + "]" if notes else "")
        return True, _clip(text), None, None

    @staticmethod
    def _path_lock(st, path):
        """The session's lock for one file. Parallel builders edit through the same session, and an edit reads the
        file, changes it and swaps it in: without this, two edits of different lines of one file lose one of them
        while both report success. An existing file is keyed by (device, inode), so every name for it (a symlink, a
        hard link, a spelling that differs only in case on a case-insensitive disk) shares one lock; a file that
        does not exist yet by its normalized real path. A new file's lock is also kept under that path, so the
        edit that creates it and one that finds it there a moment later wait for each other."""
        real = os.path.normcase(os.path.realpath(path))
        if hostos.IS_MAC or hostos.IS_WINDOWS:
            real = real.casefold()       # new files too: these disks usually ignore case
        try:
            info = os.stat(path)
            key = ("file", info.st_dev, info.st_ino) if stat.S_ISREG(info.st_mode) else None
        except OSError:
            key = None
        with st.path_locks_lock:
            lock = st.path_locks.get(key) if key else None
            if lock is None:
                lock = st.path_locks.get(real)
            if lock is None:
                lock = threading.Lock()
            st.path_locks[real] = lock
            if key:
                st.path_locks[key] = lock
            return lock

    def _tool_edit_file(self, st, args):
        path = _resolve_path(st.cwd, args.get("path"))
        with self._path_lock(st, path):
            return self._edit_file_locked(st, args, path)

    def _edit_file_locked(self, st, args, path):
        cwd = st.cwd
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
        path = _resolve_path(st.cwd, args.get("path"))
        with self._path_lock(st, path):
            return self._write_file_locked(st, args, path)

    def _write_file_locked(self, st, args, path):
        cwd = st.cwd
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
        with self._shim_lock:
            shim_dir = code_sandbox.install_shims(self.shims_dir)
        if shim_dir:
            env["PATH"] = shim_dir + os.pathsep + env.get("PATH", "")
        push = code_sandbox.push_access(st.owner, st.project)
        env.update(push.get("env") or {})

        plan = None
        relay = None
        if self.sandbox is not None and st.sandbox:
            path_dirs = [d for d in env.get("PATH", "").split(os.pathsep) if d]
            # the relay socket is named after the temp folder, which parallel subagents share: one folder each
            relay_dir = os.path.join(self.relays_dir, f"sub{st.slot}") if isinstance(st, _SubRun) else self.relays_dir
            argv, plan, relay = self.sandbox.launch(
                argv, st.cwd, st.tmp, st.home_dir, self.homes_root,
                path_dirs=path_dirs, relay_dir=relay_dir,
            )
            if relay is not None:
                relay.on_notice(lambda text: self._emit(st, {"type": "notice", "text": text}))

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
