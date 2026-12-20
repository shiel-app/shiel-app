"""A mutable view over one model request (Anthropic Messages or OpenAI Chat Completions), for the guard stages.

The stages (tokens, harness, budget, inject, steer, compact) never touch the raw JSON. They see:

  Conv          the request: .fmt ("anthropic" | "openai"), .system (text Parts), .turns, .tools
  Turn          one message: .role ("user" | "assistant" | "tool" | "system"), .parts, .calls
                ("system" only in Anthropic requests: Claude Code sends mid-conversation system messages)
  Part          one content block: .kind ("text" | "tool_result" | "image" | "thinking" | "other"), .text
                (get/set), and for tool results .call (the ToolCall it answers), .is_error
  ToolCall      an assistant tool call: .id, .name, .input (dict), .result (the tool_result Part, if any)

Writes go straight into Conv.doc, a deep copy of the request, so the caller just sends conv.doc. Conv.raw is
the request as it came; Turn.raw_index maps a turn back to raw["messages"] (None for turns a stage added).
Stages before compact.substitute only edit text: they never add or remove messages.

Formats, as the model server renders them (llama-server turns Anthropic requests into OpenAI messages, and
the Qwen template concatenates a message's text blocks with nothing between them):
- Anthropic: messages alternate user/assistant. A user message holds tool_result blocks (the answers to
  the previous assistant tool_use blocks) and/or text blocks (the person's words, or the harness's
  <system-reminder> notes). tool_result.content is a string or a list of text/image blocks.
- OpenAI: role "tool" messages answer assistant tool_calls (function.arguments is a JSON string).

Rule for every stage: the output must depend only on the request itself (never on time, randomness or
state outside it), and a message's rewrite may depend only on that message and the ones BEFORE it. Then
turn N+1's prompt starts with turn N's prompt, byte for byte, and the model server keeps its cache
(on a hybrid attention/SSM model like Qwen4 a change in the middle can cost a full re-read).

Standard library only.
"""
import copy
import hashlib
import json
import re

ANTHROPIC = "anthropic"
OPENAI = "openai"

CHARS_PER_TOKEN = 3.6
CJK = re.compile(r"[぀-ヿ㐀-鿿豈-﫿가-힯]")
IMAGE_TOKENS = 700
# Tempered bodies (never run past the next opening tag), so text full of unterminated tags stays linear time:
# a lazy [\s\S]*? from each of N unclosed openers would rescan to the end, O(N * length).
REMINDER_BODY = r"<system-reminder>(?:(?!</?system-reminder>)[\s\S])*</system-reminder>"
REMINDER = re.compile(REMINDER_BODY)
OWN = re.compile(r"<shiel_anchor>(?:(?!</?shiel_anchor>)[\s\S])*</shiel_anchor>"
                 r"|<shiel_context_summary>(?:(?!</?shiel_context_summary>)[\s\S])*</shiel_context_summary>"
                 r"|^\[Shiel: [^\n]*\]$", re.M)
REMOVED = "[Shiel: a harness note was removed here.]"


def _pos(seq, obj):
    """Index of obj in seq by identity (list.index compares by equality: two identical messages collide)."""
    for i, x in enumerate(seq):
        if x is obj:
            return i
    raise ValueError("not in list")


def text_tokens(s):
    """Rough token count of a string (the same estimate as shiel/chat/compaction.py)."""
    s = s or ""
    cjk = len(CJK.findall(s))
    return int(cjk + (len(s) - cjk) / CHARS_PER_TOKEN)


def human_text(s):
    """The part of a user text a person wrote: without the harness's <system-reminder> blocks and the guard's
    own anchors, summaries and [Shiel: ...] notes. (Harness prompts that aren't tagged, like Claude Code's
    compaction instruction, still count: steer.py filters those.)"""
    return OWN.sub("", REMINDER.sub("", s or "")).strip()


class Part:
    """One content block. .text is None for blocks without text (images, ...)."""

    __slots__ = ("kind", "turn", "_get", "_set", "call", "is_error", "raw")

    def __init__(self, kind, turn, get=None, set=None, raw=None):
        self.kind = kind
        self.turn = turn
        self._get = get
        self._set = set
        self.call = None        # tool_result: the ToolCall it answers (None if it can't be matched)
        self.is_error = False   # tool_result: the harness marked it as an error
        self.raw = raw          # the underlying block/message dict (read-only use: ids, extra fields)

    @property
    def text(self):
        return self._get() if self._get else None

    @text.setter
    def text(self, value):
        if not self._set:
            raise ValueError(f"a {self.kind} part has no text")
        self._set(value)

    @property
    def tokens(self):
        return IMAGE_TOKENS if self.kind == "image" else text_tokens(self.text)

    def __repr__(self):
        t = self.text
        return f"<Part {self.kind} {t[:40]!r}>" if t is not None else f"<Part {self.kind}>"


class ToolCall:
    __slots__ = ("id", "name", "input", "turn", "result", "_raw", "_fmt")

    def __init__(self, id, name, input, turn, raw, fmt):
        self.id = id
        self.name = name or ""
        self.input = input if isinstance(input, dict) else {}
        self.turn = turn
        self.result = None
        self._raw = raw
        self._fmt = fmt

    def set_input(self, new):
        """Replace the arguments (a dict)."""
        self.input = new
        if self._fmt == ANTHROPIC:
            self._raw["input"] = new
        else:
            self._raw.setdefault("function", {})["arguments"] = json.dumps(new, ensure_ascii=False)

    def signature(self):
        """Name and arguments, normalized: the same call made twice gives the same string."""
        return self.name + " " + json.dumps(_norm(self.input), sort_keys=True, ensure_ascii=False)

    def brief(self, limit=120):
        """A one-line restatement, like Read(file_path="src/app.py")."""
        bits = []
        for k, v in self.input.items():
            s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            s = " ".join(s.split())
            bits.append(f"{k}={json.dumps(s[:80] + ('…' if len(s) > 80 else ''), ensure_ascii=False)}")
        name = " ".join(str(self.name).split())[:60]
        out = f"{name}({', '.join(bits)})"
        return out if len(out) <= limit else out[:limit - 2] + "…)"


def _norm(v):
    if isinstance(v, str):
        return " ".join(v.split())
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


class Turn:
    __slots__ = ("conv", "msg", "role", "parts", "calls")

    def __init__(self, conv, msg, role):
        self.conv = conv
        self.msg = msg          # the message dict inside conv.doc
        self.role = role        # "user" | "assistant" | "tool" | "system" (mid-conversation, Anthropic)
        self.parts = []
        self.calls = []

    @property
    def index(self):
        return _pos(self.conv.turns, self)

    @property
    def raw_index(self):
        """Index of this message in the original request's messages, or None for a message a stage added."""
        return self.conv._raw_index.get(id(self.msg))

    def texts(self, kinds=("text",)):
        return [p for p in self.parts if p.kind in kinds and p.text is not None]

    def human(self):
        """What a person wrote in this turn (user text without harness reminders), or ""."""
        if self.role != "user":
            return ""
        return "\n".join(t for t in (human_text(p.text) for p in self.texts()) if t).strip()

    def results(self):
        return [p for p in self.parts if p.kind == "tool_result"]

    @property
    def tokens(self):
        n = sum(p.tokens for p in self.parts) + 4
        for c in self.calls:
            n += text_tokens(c.name) + text_tokens(json.dumps(c.input, ensure_ascii=False)) + 8
        return n

    def add_text(self, text, at="end"):
        """Add a text block to this user/assistant turn and return its Part. The text joins the others with
        nothing in between, so start it with its own separator (e.g. "\\n\\n")."""
        conv = self.conv
        if self.role == "tool":
            raise ValueError("add text to a tool turn with Part.text, or insert a user turn after it")
        content = self.msg.get("content")
        if content is None or isinstance(content, str):
            content = [{"type": "text", "text": content}] if content else []
            self.msg["content"] = content
        block = {"type": "text", "text": text}
        if at == "start":
            content.insert(0, block)
        else:
            content.append(block)
        part = conv._text_part(self, block, "text")
        if at == "start":
            self.parts.insert(0, part)
        else:
            self.parts.append(part)
        return part


    def remove_part(self, part):
        """Remove a text block from this turn. A message's last block can't go (empty text is invalid in the
        Anthropic API): it becomes a one-line note instead."""
        content = self.msg.get("content")
        if isinstance(content, list) and part.raw in content and len(content) > 1:
            content.remove(part.raw)
            self.parts.remove(part)
        elif part._set:
            part.text = REMOVED

    def move_part(self, part, pos):
        """Move a block to position `pos` among this turn's blocks (content list order)."""
        content = self.msg.get("content")
        if not isinstance(content, list) or part.raw not in content:
            return
        content.remove(part.raw)
        self.parts.remove(part)
        content.insert(pos, part.raw)
        self.parts.insert(min(pos, len(self.parts)), part)


MAX_TOOL_DEPTH = 48     # tool definitions nest a few levels; deeper is hostile or broken


def _deeper_than(v, limit):
    """True if JSON value v nests more than `limit` containers deep. Iterative: hostile nesting can't recurse."""
    stack = [(v, 0)]
    while stack:
        x, d = stack.pop()
        if isinstance(x, dict):
            kids = x.values()
        elif isinstance(x, list):
            kids = x
        else:
            continue
        if d >= limit:
            return True
        stack.extend((k, d + 1) for k in kids)
    return False


def limit_tool_depth(doc, limit=MAX_TOOL_DEPTH):
    """(doc, n): `doc` with every too-deeply nested part of a tool definition (a schema, usually) replaced by
    {"type": "object"}. Copies only what it changes. Everything downstream copies and walks the request
    recursively, so hostile nesting would otherwise push the whole request into the neutralize-only fallback."""
    tools = doc.get("tools") if isinstance(doc, dict) else None
    if not isinstance(tools, list) or not _deeper_than(tools, limit):
        return doc, 0
    n = 0

    def fix(holder, depth):
        # cut each oversized child at the shallowest level, but descend into an OpenAI "function" body so its
        # name and description survive and only the oversized parameters go
        nonlocal n
        out = dict(holder)
        for k, v in holder.items():
            if not _deeper_than(v, depth):
                continue
            if k == "function" and isinstance(v, dict):
                out[k] = fix(v, depth - 1)
            else:
                out[k] = {"type": "object"}
                n += 1
        return out

    new = [fix(t, limit - 3) if isinstance(t, dict) and _deeper_than(t, limit) else t for t in tools]
    return {**doc, "tools": new}, n


class Conv:
    """See the module docstring. Build with Conv.load(doc, fmt); the original doc is never changed."""

    def __init__(self, doc, fmt):
        self.fmt = fmt
        self.raw = doc          # the request as it came (never changed): compaction keys on its messages
        self.doc = copy.deepcopy(doc)
        msgs = self.doc.get("messages")
        # copied message dict -> its index in raw["messages"]; survives _index() rebuilds and list surgery
        self._raw_index = {id(m): i for i, m in enumerate(msgs)} if isinstance(msgs, list) else {}
        self.system = []
        self.turns = []
        self.tools = self.doc.get("tools") if isinstance(self.doc.get("tools"), list) else []
        self.notes = {}         # stage -> count, for the report
        self._index()

    @classmethod
    def load(cls, doc, fmt):
        return cls(doc, fmt)

    def note(self, key, n=1):
        if n:
            self.notes[key] = self.notes.get(key, 0) + n

    # -- building the view
    def _text_part(self, turn, block, kind, key="text"):
        def get():
            v = block.get(key)
            return v if isinstance(v, str) else ""

        def set(v):
            block[key] = v
        return Part(kind, turn, get, set, raw=block)

    def _index(self):
        self.system = []
        self.turns = []
        doc = self.doc
        if self.fmt == ANTHROPIC:
            sysv = doc.get("system")
            if isinstance(sysv, str):
                doc["system"] = sysv = [{"type": "text", "text": sysv}]
            if isinstance(sysv, list):
                self.system = [self._text_part(None, b, "text") for b in sysv
                               if isinstance(b, dict) and b.get("type") == "text"]
        msgs = doc.get("messages")
        if not isinstance(msgs, list):
            doc["messages"] = msgs = []
        calls = {}
        for m in msgs:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if self.fmt == OPENAI and role in ("system", "developer"):
                self._openai_system(m)
                continue
            if self.fmt == OPENAI and role == "function":
                role = "tool"          # the legacy OpenAI name for a tool result
            if role not in ("user", "assistant", "tool") and not (self.fmt == ANTHROPIC and role == "system"):
                continue
            t = Turn(self, m, role)
            self.turns.append(t)
            if self.fmt == ANTHROPIC:
                self._anthropic_turn(t, calls)
            else:
                self._openai_turn(t, calls)

    def _openai_system(self, m):
        c = m.get("content")
        if isinstance(c, str):
            self.system.append(self._text_part(None, m, "text", key="content"))
        elif isinstance(c, list):
            self.system += [self._text_part(None, b, "text") for b in c
                            if isinstance(b, dict) and b.get("type") == "text"]

    def _anthropic_turn(self, t, calls):
        m = t.msg
        c = m.get("content")
        if isinstance(c, str):
            t.parts.append(self._text_part(t, m, "text", key="content"))
            return
        for b in c if isinstance(c, list) else []:
            if not isinstance(b, dict):
                continue
            typ = b.get("type")
            if typ == "text":
                t.parts.append(self._text_part(t, b, "text"))
            elif typ == "thinking":
                t.parts.append(self._text_part(t, b, "thinking", key="thinking"))
            elif typ == "tool_use" and t.role == "assistant":
                call = ToolCall(b.get("id"), b.get("name"), b.get("input"), t, b, ANTHROPIC)
                t.calls.append(call)
                if call.id is not None:     # results without a matching id stay unpaired
                    calls[call.id] = call
            elif typ == "tool_result":
                p = self._anthropic_result(t, b)
                p.is_error = bool(b.get("is_error"))
                p.call = calls.get(b.get("tool_use_id")) if b.get("tool_use_id") is not None else None
                if p.call is not None:
                    p.call.result = p
                t.parts.append(p)
            elif typ == "image":
                t.parts.append(Part("image", t, raw=b))
            else:
                t.parts.append(Part("other", t, raw=b))

    def _anthropic_result(self, t, b):
        """A tool_result's text, as one string. List content: the text blocks joined; writing replaces the
        first text block and empties the rest (images stay)."""
        def get():
            c = b.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return "".join(x.get("text") or "" for x in c if isinstance(x, dict) and x.get("type") == "text")
            return ""

        def set(v):
            c = b.get("content")
            if isinstance(c, list) and any(isinstance(x, dict) and x.get("type") != "text" for x in c):
                out, done = [], False
                for x in c:
                    if isinstance(x, dict) and x.get("type") == "text":
                        if not done:
                            out.append({**x, "text": v})
                            done = True
                    else:
                        out.append(x)
                if not done:
                    out.insert(0, {"type": "text", "text": v})
                b["content"] = out
            else:
                b["content"] = v
        return Part("tool_result", t, get, set, raw=b)

    def _openai_turn(self, t, calls):
        m = t.msg
        if t.role == "tool":
            p = self._text_part(t, m, "tool_result", key="content") if not isinstance(m.get("content"), list) \
                else self._openai_list_result(t, m)
            p.call = calls.get(m.get("tool_call_id")) if m.get("tool_call_id") is not None else None
            if p.call is not None:
                p.call.result = p
            t.parts.append(p)
            return
        c = m.get("content")
        if isinstance(c, str):
            t.parts.append(self._text_part(t, m, "text", key="content"))
        elif isinstance(c, list):
            for b in c:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    t.parts.append(self._text_part(t, b, "text"))
                elif b.get("type") in ("image_url", "input_image", "image"):
                    t.parts.append(Part("image", t, raw=b))
                else:
                    t.parts.append(Part("other", t, raw=b))
        if t.role == "assistant":
            for key in ("reasoning_content", "reasoning"):
                if isinstance(m.get(key), str):
                    t.parts.insert(0, self._text_part(t, m, "thinking", key=key))
                    break
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    raw_args = args
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except ValueError:
                        args = {"_raw": raw_args}
                    if not isinstance(args, dict):   # valid JSON but not an object: keep the text as sent
                        args = {"_raw": raw_args}
                call = ToolCall(tc.get("id"), fn.get("name"), args, t, tc, OPENAI)
                t.calls.append(call)
                if call.id is not None:
                    calls[call.id] = call

    def _openai_list_result(self, t, m):
        def get():
            return "".join(x.get("text") or "" for x in m["content"] if isinstance(x, dict) and x.get("type") == "text")

        def set(v):
            rest = [x for x in m["content"] if not (isinstance(x, dict) and x.get("type") == "text")]
            m["content"] = [{"type": "text", "text": v}] + rest
        return Part("tool_result", t, get, set, raw=m)

    # -- edits
    def add_system(self, text):
        """Append text to the system prompt (start it with its own separator, e.g. "\\n\\n")."""
        if self.fmt == ANTHROPIC:
            sysv = self.doc.get("system")
            if not isinstance(sysv, list):
                self.doc["system"] = sysv = []
            block = {"type": "text", "text": text}
            sysv.append(block)
            self.system.append(self._text_part(None, block, "text"))
            return
        msgs = self.doc["messages"]
        first = msgs[0] if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") in ("system", "developer") else None
        if first is None:
            first = {"role": "system", "content": text.lstrip()}
            msgs.insert(0, first)
            self.system.insert(0, self._text_part(None, first, "text", key="content"))
        elif isinstance(first.get("content"), list):
            block = {"type": "text", "text": text}
            first["content"].append(block)
            self.system.append(self._text_part(None, block, "text"))
        else:
            first["content"] = (first.get("content") or "") + text

    def remove_system(self, part):
        """Remove one text block of the system prompt (the whole prompt can't go: its text is emptied)."""
        holder = self.doc.get("system") if self.fmt == ANTHROPIC else None
        if isinstance(holder, list) and part.raw in holder and len(holder) > 1:
            holder.remove(part.raw)
            self.system.remove(part)
        else:
            part.text = REMOVED

    def insert_user(self, after, text):
        """Insert a new user turn holding `text` right after turn `after` and return it. Anthropic requests
        must alternate roles: there, add a text block to the next user turn instead (Turn.add_text)."""
        if self.fmt == ANTHROPIC:
            raise ValueError("Anthropic messages alternate roles: use Turn.add_text on a user turn")
        msgs = self.doc["messages"]
        m = {"role": "user", "content": text}
        msgs.insert(_pos(msgs, after.msg) + 1, m)
        t = Turn(self, m, "user")
        t.parts.append(self._text_part(t, m, "text", key="content"))
        self.turns.insert(_pos(self.turns, after) + 1, t)
        return t

    def replace_turns(self, start, end, new_msgs):
        """Replace turns[start:end] with raw messages (dicts) and rebuild the view. Used by compaction."""
        msgs = self.doc["messages"]
        lo = _pos(msgs, self.turns[start].msg) if start < len(self.turns) else len(msgs)
        hi = _pos(msgs, self.turns[end - 1].msg) + 1 if end > start else lo
        msgs[lo:hi] = new_msgs
        self._index()

    # -- reading
    def calls(self):
        return [c for t in self.turns for c in t.calls]

    def human_turns(self):
        return [t for t in self.turns if t.role == "user" and t.human()]

    def tokens(self):
        n = sum(p.tokens for p in self.system) + sum(t.tokens for t in self.turns)
        if self.tools:
            n += text_tokens(json.dumps(self.tools, ensure_ascii=False))
        return n

    def max_tokens(self):
        v = self.doc.get("max_tokens") or self.doc.get("max_completion_tokens")
        return v if isinstance(v, int) and v > 0 else None

    def set_max_tokens(self, n):
        key = "max_completion_tokens" if "max_completion_tokens" in self.doc and "max_tokens" not in self.doc \
            else "max_tokens"
        self.doc[key] = int(n)


def canonical(msg):
    """A message as stable JSON, for hashing: without cache_control marks (harnesses move them every turn)."""
    def strip(v):
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items() if k != "cache_control"}
        if isinstance(v, list):
            return [strip(x) for x in v]
        return v
    return json.dumps(strip(msg), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def prefix_hashes(messages):
    """Rolling sha256 over the raw messages: out[i] identifies messages[:i+1]."""
    h = hashlib.sha256()
    out = []
    for m in messages:
        h.update(canonical(m).encode())
        h.update(b"\x00")
        out.append(h.hexdigest())
    return out


def render(turns, limit=None):
    """Plain-text transcript of turns, for a summary request: roles, tool calls and results."""
    lines = []
    for t in turns:
        if t.role == "assistant":
            for p in t.parts:
                if p.kind == "text" and p.text.strip():
                    lines.append(f"[assistant]\n{p.text.strip()}")
            for c in t.calls:
                lines.append(f"[assistant called] {c.brief(400)}")
        else:
            for p in t.parts:
                if p.kind == "tool_result":
                    who = p.call.brief(160) if p.call else "a tool"
                    err = " (error)" if p.is_error else ""
                    lines.append(f"[result of {who}{err}]\n{p.text.strip()}")
                elif p.kind == "text" and p.text.strip():
                    lines.append(f"[{'user' if human_text(p.text) else 'harness note'}]\n{p.text.strip()}")
                elif p.kind == "image":
                    lines.append("[image]")
    out = "\n\n".join(lines)
    if limit and len(out) > limit:
        out = out[: limit // 2] + "\n\n[…]\n\n" + out[-limit // 2:]
    return out
