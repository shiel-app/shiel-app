"""Context guard: rewrites model requests from agent harnesses so a small local model stays safe, on task and
inside its window.

The API proxy (api_proxy.py) runs every model request through apply() before it reaches the model server,
and every reply through OutputFilter on the way back. Coding agents like Claude Code and Qwen Code fill the
prompt with tool output, their own reminders and long histories; a 3B-active model is far more easily
steered, distracted or overflowed by that than the frontier models those harnesses were written for.

Stages, in order (each module documents its own). Before them, tool definitions nested deeper than
core.MAX_TOOL_DEPTH are cut to {"type": "object"} (note "tools_pruned"), so hostile nesting can't push a
request into the neutralize-only fallback:
  tokens    literal special tokens in any text ("<|im_end|>", "<think>", ...) can't become real ones
  repeat    an earlier assistant reply that looped is collapsed to one copy (and proxy.ReplyFilter ends a
            streaming reply that starts looping)
  harness   the harness's own reminders: drop the harmful ones, de-duplicate, put the person's words last
  budget    cap one huge tool output (head + tail)
  compact   substitute stored summaries / masked observations for old turns (see "Window" below)
  inject    tool output that tries to give the model instructions gets a warning header
  steer     notes on repeated calls, shell commands re-run with other output filters, and error streaks, and
            periodic task anchors (goal, todos, files)
  notes     a short addendum to the system prompt that explains the above
  budget    max_tokens fits the window; if the prompt is over budget, a compaction Job is returned

Profiles (at the "full" level), after Microsoft's FreeHand study (arXiv 2612.02442), which found that preset
scaffolding is a crutch for weaker models and a cage for frontier ones:
  "guided"    (default) the crutches above: task anchors, loop and error-streak notes, batch masking, early
              summaries, a policy note.
  "freehand"  the decisions go back to the model: no anchors or loop notes, no masking or early summaries
              (only a last-resort summary when the window would overflow), a short descriptive runtime note,
              and, for Code mode sessions, the model's own context as a file it may edit (freehand.py).
Both get the safety stages and the per-turn status meter. "profiles" maps model ids (or fnmatch globs) to a
profile, and so do sources ("claude-code": "freehand"); the header X-Shiel-Profile: guided|freehand picks
one per request.

Levels: "off"; "safe" = tokens + inject (no visible change to normal requests); "full" = everything.
Which level a request gets depends on its source (detect_source): Claude Code, Qwen Code and other agent
traffic get "full", Shiel's own Chat and API clients "safe". A local caller can pick one per request with
the header X-Shiel-Guard: off|safe|full.

Cache rule: every rewrite is a pure function of the request, and a message's rewrite depends only on
earlier messages, so each turn's prompt extends the previous one and the model server keeps its cache.
The two exceptions (masking, summarizing) happen in rare batches, like a harness's own compaction.

Config: "context_guard" in api-proxy.json (merged over DEFAULTS); reloaded with the rest of that file.

Standard library only.
"""
import logging
import time

from shiel.guard.core import ANTHROPIC, OPENAI, Conv, limit_tool_depth  # noqa: F401  (re-exported)

log = logging.getLogger("shiel.guard")

LEVELS = ("off", "safe", "full")
PROFILES = ("guided", "freehand")

DEFAULTS = {
    "enabled": True,
    "levels": {"shiel-native": "full", "claude-code": "full", "qwen-code": "full", "agent": "full", "chat": "safe", "api": "safe"},
    "allow_header": True,
    # safe
    "neutralize": True,
    "flag_injections": True,
    # full
    "harness_cleanup": True,
    "repeat_guard": True,
    "profile": "guided",            # "guided" | "freehand" (see above)
    "profiles": {},                 # source ("claude-code", "qwen-code", ...) or model id / glob -> profile
    "meter": True,                  # a status line after each tool round (turn, context used, time)
    "self_manage": True,            # freehand: the model may edit its context file (needs a Code mode session)
    "self_manage_roots": [],        # extra folders a context file may live in (Code mode's own is always allowed)
    "freehand_tools": [],           # freehand: keep only these tools (empty = keep all)
    "tool_result_max_tokens": 12000,
    "loop_notes": True,
    "anchor_every": 12000,
    "system_notes": True,
    # window
    "window": 0,                    # tokens the model may use; 0 = the server's per-slot context, at most native
    "effective_window": 131072,     # quality holds up to about here: masking and compaction aim inside it
    # Each masking/summary event costs one full re-prefill. Simulated Claude Code sessions (E=131072): 0.5/0.2
    # masked every ~17.5k tokens of growth; 0.65/0.1 every ~37k, peaking near 96k, still inside E.
    "mask_at": 0.65,                # share of effective_window: mask old tool output in one batch
    "compact_at": 0.9,              # share of effective_window: summarize the middle of the conversation
    "keep_recent": 0.1,             # share of effective_window kept word for word
    "summary_max_tokens": 3000,
}


def settings(cfg):
    """DEFAULTS with api-proxy.json's "context_guard" over them."""
    out = dict(DEFAULTS)
    user = (cfg or {}).get("context_guard")
    if isinstance(user, dict):
        for k, v in user.items():
            out[k] = {**DEFAULTS[k], **v} if isinstance(DEFAULTS.get(k), dict) and isinstance(v, dict) else v
    elif user is False:
        out["enabled"] = False
    return out


def detect_source(headers, doc=None):
    """Who sent the request: "shiel-native", "claude-code", "qwen-code", "chat", "agent" or "api"."""
    h = {k.lower(): v for k, v in (headers or {}).items()}
    ua = (h.get("user-agent") or "").lower()
    if h.get("x-shiel-chat-id") or h.get("x-shiel-job-id"):
        return "chat"
    if ua.startswith("shiel-native"):
        return "shiel-native"
    if ua.startswith("claude-cli") or h.get("x-app") == "cli" or "claude-code" in ua:
        return "claude-code"
    if "qwen" in ua and "code" in ua:
        return "qwen-code"
    if isinstance(doc, dict) and doc.get("tools") and _has_tool_results(doc):
        return "agent"
    return "api"


def _has_tool_results(doc):
    for m in doc.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool":
            return True
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return True
    return False


def profile_for(model, headers, s, source=None):
    """The profile for a request: the X-Shiel-Profile header, else "profiles" by source ("claude-code",
    "qwen-code", ...), else "profiles" by model id or glob, else "profile"."""
    import fnmatch
    want = next((v for k, v in (headers or {}).items() if k.lower() == "x-shiel-profile"), "")
    if want.strip().lower() in PROFILES:
        return want.strip().lower()
    by = s.get("profiles") or {}
    if source and by.get(source) in PROFILES:
        return by[source]
    for pat, prof in by.items():
        if prof in PROFILES and isinstance(model, str) and fnmatch.fnmatchcase(model, pat):
            return prof
    return s.get("profile") if s.get("profile") in PROFILES else "guided"


def level_for(source, headers, s):
    if not s.get("enabled"):
        return "off"
    if s.get("allow_header"):
        want = next((v for k, v in (headers or {}).items() if k.lower() == "x-shiel-guard"), "")
        if want.strip().lower() in LEVELS:
            return want.strip().lower()
    lv = (s.get("levels") or {}).get(source, "safe")
    return lv if lv in LEVELS else "safe"


class Ctx:
    """What apply() knows besides the request."""

    def __init__(self, level="full", source="api", s=None, n_ctx=0, store=None, special=None, profile="guided",
                 session=None):
        self.level = level
        self.source = source
        self.s = s or dict(DEFAULTS)
        self.n_ctx = n_ctx            # the model server's context per slot, if known
        self.store = store            # compact.Store: summaries and masks made earlier
        self.special = special        # tokens.Special for this model (None = the built-in list)
        self.profile = profile        # "guided" | "freehand"
        self.session = session        # freehand: {"id": str, "dir": checked folder for the context file} or None


class Result:
    def __init__(self, doc, level, notes=None, job=None, error=None):
        self.doc = doc                # the request to send
        self.level = level
        self.notes = notes or {}      # stage -> count of changes, for the log
        self.job = job                # compact.Job when the prompt is over budget (run it, then apply again)
        self.error = error            # a stage raised: doc is the original request
        self.over = None              # (tokens, limit): too long even for max_tokens 1024; answer an error
        self.reject = False           # the request couldn't be checked at all: refuse it
        self.ms = 0

    @property
    def changed(self):
        return bool(self.notes)


def apply(doc, fmt, ctx):
    """Run the stages for ctx.level over a request (never changes `doc`, never raises).

    Each stage runs on its own: one that fails is skipped (Result.errors names it) and the rest still run. If
    the request view can't be built at all, or neutralizing fails, the whole request's JSON text is
    neutralized instead (tokens.neutralize_json), so a broken stage never lets control tokens through; if even
    that fails, Result.reject is set and the proxy refuses the request rather than send it unchecked."""
    if ctx.level == "off" or not isinstance(doc, dict):
        return Result(doc, ctx.level)
    from shiel.guard import budget, compact, freehand, harness, inject, notes, repeat, steer, tokens
    t0 = time.monotonic()
    errors = []

    def run(name, fn, *args):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001  (a guard bug must not take the agent down)
            log.exception("context guard stage %s failed; skipped", name)
            errors.append(f"{name}: {e.__class__.__name__}: {e}")
            return None

    try:
        doc, pruned = limit_tool_depth(doc)
        conv = Conv.load(doc, fmt)
    except Exception as e:  # noqa: BLE001
        return _fallback(doc, ctx, t0, f"view: {e.__class__.__name__}: {e}")
    conv.note("tools_pruned", pruned)
    free = ctx.profile == "freehand"
    if free:   # no masking or early summary: only the last-resort one when the window would overflow
        ctx.s = {**ctx.s, "mask_at": 99.0, "compact_at": 99.0}
    s = ctx.s
    if s.get("neutralize", True):
        try:
            tokens.neutralize(conv, ctx)
        except Exception as e:  # noqa: BLE001
            return _fallback(doc, ctx, t0, f"tokens: {e.__class__.__name__}: {e}")
    if ctx.level == "full":
        if s.get("repeat_guard", True):
            run("repeat", repeat.clean, conv, ctx)
        run("cap", budget.cap_results, conv, ctx)
        run("substitute", compact.substitute, conv, ctx)
        if s.get("harness_cleanup", True):    # after substitute: "Same note as earlier" must point at a surviving turn
            run("harness", harness.clean, conv, ctx)
        if free and s.get("self_manage", True) and ctx.session:
            run("adopt", freehand.adopt, conv, ctx)      # the model's edits to its context file become overlays
            run("self", freehand.substitute, conv, ctx)
            run("write", freehand.write, conv, ctx)      # the context as the model sees it, before our notes
    if s.get("flag_injections", True):
        run("inject", inject.flag, conv, ctx)
    job = None
    if ctx.level == "full":
        if not free:
            if s.get("loop_notes", True):
                run("loops", steer.loops, conv, ctx)
            if s.get("anchor_every"):
                run("anchors", steer.anchors, conv, ctx)
        if s.get("meter", True):
            run("meter", freehand.meter, conv, ctx)
        if s.get("system_notes", True):
            run("notes", notes.add, conv, ctx)
        if free and s.get("freehand_tools"):
            run("tools", freehand.restrict_tools, conv, ctx)
        job = run("plan", compact.plan, conv, ctx)
    run("max_tokens", budget.fit_max_tokens, conv, ctx)
    res = Result(conv.doc, ctx.level, conv.notes, job, error="; ".join(errors) or None)
    res.over = run("over", budget.over_window, conv, ctx)
    res.ms = int((time.monotonic() - t0) * 1000)
    return res


def _fallback(doc, ctx, t0, why):
    """apply() couldn't work on the request: neutralize its JSON text, or refuse it."""
    from shiel.guard import tokens
    log.warning("context guard: %s; neutralizing the raw request instead", why)
    try:
        new, n = tokens.neutralize_json(doc, getattr(ctx, "special", None))
    except Exception as e:  # noqa: BLE001
        res = Result(doc, ctx.level, error=f"{why}; fallback: {e.__class__.__name__}: {e}")
        res.reject = True
    else:
        res = Result(new, ctx.level, {"tokens_fallback": n} if n else {}, error=why)
    res.ms = int((time.monotonic() - t0) * 1000)
    return res
