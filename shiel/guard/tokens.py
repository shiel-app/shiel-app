"""Stage "tokens": text can't turn into real control tokens, and the marker we add never reaches the agent.

llama-server renders the chat template to a string and tokenizes it with special-token parsing, so a literal
"<|im_end|>", "<|im_start|>", "<think>", "<tool_call>", "<|image_pad|>", ... inside ANY message text (a file the
agent read, a web page, a tool description) becomes a real control token. A fake user turn planted in a tool
result worked 8 times out of 8. Inserting NEUTRAL (U+2063, INVISIBLE SEPARATOR) right after the first
character of each occurrence ("<|im_end|>" -> "<U+2063>|im_end|>") makes the tokenizer see plain text (0 of 8
attacks worked) and the model still reads it fine.

neutralize(conv, ctx)   every string the model server renders: system text, message text, tool results,
                        thinking, tool-call arguments (nested strings) and tool definitions. Counted as
                        conv.notes["tokens"].
Special                 which strings are control tokens for this model. Special.default() is the Qwen/ChatML
                        set plus any "<|...|>" and DeepSeek-style "<｜...｜>" token. Special.probe(tokenize)
                        asks the model server (tokenize(text) -> list of ids, or None) which of a list of
                        other families' control strings really are single tokens for this model, so plain
                        text that only looks special ("<s>", "[INST]", "<bos>") is left alone unless the
                        model treats it as special. ctx.special carries the result.
OutputFilter            the model copies NEUTRAL into edit arguments now and then, so replies must not carry
                        it back: feed() removes it from a byte stream (raw UTF-8 and the JSON escape
                        backslash-u2063), whatever way the stream is chunked; strip_text() does the same
                        for a decoded string.

Rules: a match is rewritten by inserting NEUTRAL after its first character; text that already has NEUTRAL
there no longer matches, so running the stage twice changes nothing. A string's rewrite depends on that
string only (a message's text blocks are joined the way the chat template joins them, so a token split across
two blocks is caught), which keeps the prompt prefix byte-stable from turn to turn.

Standard library only.
"""
import json
import re
from types import SimpleNamespace

from shiel.guard import core
from shiel.guard.core import ANTHROPIC, OPENAI  # noqa: F401

NEUTRAL = "⁣"
_NEUTRAL_UTF8 = NEUTRAL.encode("utf-8")           # E2 81 A3
_ESCAPE = b"\\u2063"

# Strings that are control tokens in Qwen/ChatML models (case-sensitive, like the tokenizer).
QWEN = (
    "<|im_start|>", "<|im_end|>", "<|endoftext|>", "<think>", "</think>", "<tool_call>", "</tool_call>",
    "<tool_response>", "</tool_response>", "<|vision_start|>", "<|vision_end|>", "<|vision_pad|>",
    "<|image_pad|>", "<|video_pad|>", "<|object_ref_start|>", "<|object_ref_end|>", "<|box_start|>",
    "<|box_end|>", "<|quad_start|>", "<|quad_end|>", "<|audio_start|>", "<|audio_end|>", "<|audio_pad|>",
    "<|fim_prefix|>", "<|fim_middle|>", "<|fim_suffix|>", "<|fim_pad|>", "<|repo_name|>", "<|file_sep|>",
)

# Control strings of other model families. Only the ones the model server proves special are used (probe).
CANDIDATES = (
    # Llama 3
    "<|begin_of_text|>", "<|end_of_text|>", "<|start_header_id|>", "<|end_header_id|>", "<|eot_id|>",
    "<|eom_id|>", "<|python_tag|>", "<|finetune_right_pad_id|>",
    # Gemma
    "<start_of_turn>", "<end_of_turn>", "<bos>", "<eos>", "<pad>", "<unused0>",
    # Mistral / Llama 2
    "[INST]", "[/INST]", "[TOOL_CALLS]", "[AVAILABLE_TOOLS]", "[/AVAILABLE_TOOLS]", "[TOOL_RESULTS]",
    "[/TOOL_RESULTS]", "[SYSTEM_PROMPT]", "[/SYSTEM_PROMPT]", "<s>", "</s>", "<<SYS>>", "<</SYS>>",
    # Phi
    "<|end|>", "<|user|>", "<|assistant|>", "<|system|>",
    # GLM
    "[gMASK]", "[MASK]", "<sop>", "<|observation|>",
    # Gemma 4
    "<|turn>", "<turn|>", "<|channel>", "<channel|>", "<|tool>", "<tool|>", "<|tool_call>", "<tool_call|>",
    "<|tool_response>", "<tool_response|>",
    # llama-server's default media marker
    "<__media__>",
    # Qwen and relatives
    "<tool_response>", "</tool_response>", "<|box_start|>", "<|quad_start|>", "<|object_ref_start|>",
    "<|audio_start|>", "<|im_sep|>",
    # others
    "<unk>", "<mask>", "<cls>", "<sep>", "<fim_prefix>", "<fim_middle>", "<fim_suffix>", "<|endoftext|>",
    "<|file_separator|>", "<|reserved_special_token_0|>", "<think>", "</think>", "<tool_call>", "</tool_call>",
    "<function_call>", "</function_call>", "<|tool_call|>", "<|tool_response|>",
)

_GENERIC = r"<\|[A-Za-z0-9_\-.:]{1,48}\|>"
_GENERIC_FW = "<｜[^｜<>\\n]{1,48}｜>"       # DeepSeek: <｜begin▁of▁sentence｜>
# The guard's own markers. The system notes tell the model that [Shiel: ...] notes and <shiel_anchor> /
# <shiel_context_summary> blocks come from the app, so text from a file or web page must not be able to fake
# one. Neutralizing runs before any stage adds the real ones, so only incoming copies are touched.
_OWN = r"(?i:\[\s*shiel\s*:|<\s*/?\s*shiel_[a-z_]{1,40}\s*>)"


class Special:
    """The control strings of one model, matched by a single compiled regex (.regex)."""

    def __init__(self, literals=(), generic=True):
        self.literals = tuple(sorted({s for s in literals if isinstance(s, str) and len(s) >= 2},
                                     key=lambda s: (-len(s), s)))
        self.generic = bool(generic)
        parts = [re.escape(s) for s in self.literals]
        if self.generic:
            parts += [_GENERIC, _GENERIC_FW]
        parts.append(_OWN)
        self.regex = re.compile("|".join(parts)) if parts else None

    @classmethod
    def default(cls):
        return _DEFAULT

    @classmethod
    def every(cls):
        """Every family's control strings, for Chat, which talks to whatever engine is configured without
        probing it: the added mark is invisible and Chat takes it out of replies, so a match the model
        would not have treated as special costs nothing."""
        return _EVERY

    @classmethod
    def probe(cls, tokenize, extra=()):
        """Special for a model server. tokenize(text) -> list of token ids (special tokens parsed), or None
        when the server can't be asked. A candidate counts when it is exactly one token. Strings in `extra`
        (e.g. llama-server's media marker) are kept the same way. The default set is always included."""
        found = []
        for s in tuple(CANDIDATES) + tuple(extra or ()):
            if not isinstance(s, str) or not s:
                continue
            try:
                ids = tokenize(s)
            except Exception:  # noqa: BLE001  (an unreachable server just means no extra strings)
                ids = None
            if isinstance(ids, (list, tuple)) and len(ids) == 1:
                found.append(s)
        return cls(tuple(QWEN) + tuple(found))

    def find(self, s):
        """Start offsets of the control strings in s (non-overlapping)."""
        return [m.start() for m in self.regex.finditer(s)] if self.regex and s else []

    def __repr__(self):
        return f"<Special {len(self.literals)} literals{' + generic' if self.generic else ''}>"


_DEFAULT = Special(QWEN)
_EVERY = Special(QWEN + CANDIDATES)


def _neutralize_group(texts, special):
    """Neutralize the strings of one rendered block. They are joined (the template concatenates a message's
    text blocks) so a token split across two of them is found; the mark goes into the string holding the
    token's first character. Returns (new list, count)."""
    texts = list(texts)
    total = 0
    for _ in range(3):
        joined = "".join(texts)
        starts = special.find(joined) if joined else []
        if not starts:
            break
        bounds, off = [], 0
        for t in texts:
            bounds.append((off, off + len(t)))
            off += len(t)
        marks = {}
        for st in starts:
            for i, (lo, hi) in enumerate(bounds):
                if lo <= st < hi:
                    marks.setdefault(i, []).append(st - lo + 1)
                    break
        for i, ats in marks.items():
            t = texts[i]
            out, prev = [], 0
            for a in sorted(ats):
                out.append(t[prev:a])
                out.append(NEUTRAL)
                prev = a
            out.append(t[prev:])
            texts[i] = "".join(out)
        total += len(starts)
    return texts, total


def neutralize_text(s, special=None):
    """(new text, number of strings neutralized). Idempotent: neutralize_text(new)[1] == 0."""
    if not isinstance(s, str) or not s:
        return s, 0
    out, n = _neutralize_group([s], special or _DEFAULT)
    return (out[0], n) if n else (s, 0)


def strip_text(s):
    """s without NEUTRAL, for a string already decoded."""
    return s.replace(NEUTRAL, "") if isinstance(s, str) else s


def _walk(v, special):
    """(new value, count): v with every nested string (and dict key) neutralized; v itself if unchanged.
    Iterative (a hostile MCP schema or tool input may nest thousands deep): copies v only when something in it
    changes."""
    if isinstance(v, str):
        return neutralize_text(v, special)
    if not isinstance(v, (list, dict)):
        return v, 0
    if not _needs(v, special):
        return v, 0
    v = json.loads(json.dumps(v, ensure_ascii=False))   # an independent copy (no recursion in Python)
    return v, _walk_inplace(v, special)


def _needs(v, special):
    """Does any string (or key) inside v hold a control string? Iterative."""
    stack = [v]
    while stack:
        x = stack.pop()
        if isinstance(x, str):
            if special.regex and special.regex.search(x):
                return True
        elif isinstance(x, list):
            stack.extend(x)
        elif isinstance(x, dict):
            stack.extend(x.values())
            stack.extend(k for k in x if isinstance(k, str))
    return False


def _walk_inplace(root, special):
    """Neutralize every string and key inside lists and dicts where they are (tool definitions). Iterative.
    Returns the count."""
    n = 0
    stack = [root]
    while stack:
        v = stack.pop()
        if isinstance(v, list):
            for i, x in enumerate(v):
                if isinstance(x, str):
                    y, k = neutralize_text(x, special)
                    if k:
                        v[i] = y
                        n += k
                elif isinstance(x, (list, dict)):
                    stack.append(x)
        elif isinstance(v, dict):
            renamed = False
            for key, x in list(v.items()):
                if isinstance(x, str):
                    y, k = neutralize_text(x, special)
                    if k:
                        v[key] = y
                        n += k
                elif isinstance(x, (list, dict)):
                    stack.append(x)
                if isinstance(key, str) and neutralize_text(key, special)[1]:
                    renamed = True
                    n += 1
            if renamed:   # rebuild in the same order with the new keys
                fresh = [(neutralize_text(k, special)[0] if isinstance(k, str) else k, x) for k, x in v.items()]
                v.clear()
                v.update(fresh)
    return n


def neutralize_json(doc, special=None):
    """Last resort when the request view can't be built (apply() failed): neutralize the request's JSON text
    itself and parse it back. Control strings never contain a quote or a backslash, so no match crosses a JSON
    string boundary, and the separator is a legal character inside a JSON string. Returns (doc, count); raises
    if the request can't be serialized (then the proxy refuses it rather than send it unchecked)."""
    special = special or _DEFAULT
    text = json.dumps(doc, ensure_ascii=False)
    out, n = _neutralize_group([text], special)
    return (json.loads(out[0]), n) if n else (doc, 0)


def neutralize_request(doc, special=None):
    """(doc, count): a chat-completions request with every string the model server renders neutralized,
    for Chat (server.py), which needs only this stage. `doc` is not changed. Falls back to the request's
    JSON text if the request view can't be built, and raises if neither works."""
    special = special or _EVERY
    try:
        small, _ = core.limit_tool_depth(doc)
        conv = core.Conv.load(small, OPENAI)
        n = neutralize(conv, SimpleNamespace(special=special))
        return (conv.doc, n) if n else (doc, 0)
    except Exception:  # noqa: BLE001  (never send it unchecked)
        return neutralize_json(doc, special)


def _group_parts(parts, special):
    """Neutralize the text of Parts that render as one block. Returns the count."""
    parts = [p for p in parts if p.text is not None]
    if not parts:
        return 0
    old = [p.text for p in parts]
    new, n = _neutralize_group(old, special)
    if n:
        for p, a, b in zip(parts, old, new):
            if a != b:
                p.text = b
    return n


def neutralize(conv, ctx):
    """Neutralize every string of the request the model server renders (see the module docstring)."""
    special = getattr(ctx, "special", None) or _DEFAULT
    total = _group_parts(conv.system, special)
    for t in conv.turns:
        total += _group_parts([p for p in t.parts if p.kind == "text"], special)
        for p in t.parts:
            if p.kind in ("tool_result", "thinking"):
                total += _group_parts([p], special)
        for call in t.calls:
            total += _call(call, special)
    for tool in conv.tools:
        total += _walk_inplace(tool, special)
    conv.note("tokens", total)
    return total


def _call(call, special):
    n = 0
    raw = call._raw
    holder = raw.get("function") if call._fmt == OPENAI and isinstance(raw.get("function"), dict) else raw
    if isinstance(holder.get("name"), str):          # the template renders the name: <function=NAME>
        new, k = neutralize_text(holder["name"], special)
        if k:
            holder["name"] = new
            call.name = new
            n += k
    if call._fmt != OPENAI and "input" in raw and not isinstance(raw["input"], dict):
        new, k = _walk(raw["input"], special)       # a non-object input, rendered as JSON
        if k:
            raw["input"] = new
        return n + k
    return n + _call_args(call, special)


def _call_args(call, special):
    inp = call.input
    if call._fmt == OPENAI and isinstance(inp, dict) and set(inp) == {"_raw"} and isinstance(inp["_raw"], str):
        fn = call._raw.get("function")   # arguments that weren't JSON: keep them as the agent wrote them
        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
            new, n = neutralize_text(fn["arguments"], special)
            if n:
                fn["arguments"] = new
            return n
        return 0
    new, n = _walk(inp, special)
    if n:
        call.set_input(new)
    return n


class OutputFilter:
    """Removes NEUTRAL from model replies on their way back to the agent.

    feed(bytes) -> bytes and flush() -> bytes work on any chunking of a stream (an SSE stream, or a whole JSON
    body in one piece). Removed: the UTF-8 bytes E2 81 A3 anywhere, and the JSON escape backslash-u2063 when
    its backslash starts an escape (an odd number of backslashes in a row ends at it: with an even number the
    backslash is itself escaped and the text is a literal "u2063"). Nothing else changes. Only the few last
    bytes that might begin one of those are held back until the next chunk (flush() releases them)."""

    _SPECIAL = re.compile(rb"[\xe2\\]")

    def __init__(self):
        self._held = b""
        self._run = 0       # backslashes in a row just before the held bytes

    def feed(self, data):
        buf = self._held + (data or b"")
        run = self._run
        self._held = b""
        out = []
        i, n = 0, len(buf)
        while i < n:
            m = self._SPECIAL.search(buf, i)
            if not m:
                out.append(buf[i:])
                run = 0
                break
            j = m.start()
            if j > i:
                out.append(buf[i:j])
                run = 0
            i = j
            if buf[i] == 0x5C:
                chunk = buf[i:i + 6]
                if (run + 1) % 2 == 1:
                    if chunk == _ESCAPE:
                        i += 6
                        run = 0
                        continue
                    if len(chunk) < 6 and _ESCAPE.startswith(chunk):   # may continue in the next chunk
                        self._held, self._run = buf[i:], run
                        break
                out.append(b"\\")
                run += 1
                i += 1
            else:
                chunk = buf[i:i + 3]
                if chunk == _NEUTRAL_UTF8:
                    i += 3
                    run = 0
                    continue
                if len(chunk) < 3 and _NEUTRAL_UTF8.startswith(chunk):
                    self._held, self._run = buf[i:], run
                    break
                out.append(b"\xe2")
                run = 0
                i += 1
        return b"".join(out)

    def flush(self):
        """The bytes still held back (they turned out not to start a marker), and reset."""
        out, self._held, self._run = self._held, b"", 0
        return out
