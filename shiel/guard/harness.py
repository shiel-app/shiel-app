"""Harness cleanup: undo the context injections of the agent harness that hurt a small model.

clean(conv, ctx) edits text inside messages and never adds or removes a message (compaction keys on message
indices). It does five things, each a pure function of the request where a turn's result depends only on
that turn and the ones before it (so the model server's prompt cache survives from one turn to the next):

1. Claude Code's first system block "x-anthropic-billing-header: ..." (a per-version hash the model can't use)
   is removed.
2. Harmful <system-reminder> blocks are dropped from user TEXT blocks (never from tool results: those are data
   the tool returned, and this stage does not look inside them):
   - the Read "consider whether it would be considered malware ... refuse to improve or augment the code"
     reminder (a 3B-active model starts refusing to edit ordinary code),
   - the TodoWrite / task tool nudges ("hasn't been used recently", "your todo list is currently empty"),
   - anything matching a regex in ctx.s["harness_drop"] (a list of strings, searched in the block).
   The whole block goes; text around it stays. A text block that held only that reminder is removed (the last
   block of a message is emptied instead).
3. Recency: in a user turn, a text block that only holds reminders but stands AFTER a block with the person's
   words moves in front of it, so the person's words are the last thing the model reads. Only text blocks
   move, within their run of text blocks: nothing crosses a tool_result. A block that mixes both is left as is.
4. De-duplication: a reminder block (more than 300 characters, whitespace-normalized) that is identical to
   one in an EARLIER user turn becomes "<system-reminder>(Same note as earlier in this conversation.)
   </system-reminder>". Tool results are never de-duplicated (their text is data).
5. Left alone: mid-conversation role "system" turns (Claude Code's environment and deferred-tools message),
   Claude Code's compaction instruction ("CRITICAL: Respond with TEXT ONLY ...") and its suggestion-mode
   prompt ("[SUGGESTION MODE ...").

Runs after compact.substitute, so `earlier` means a turn still in the request: a note whose first copy a stored
summary replaced stays in full.

Idempotent. conv.note("harness", n) counts every change.

Linear time: the guard re-runs on the whole history of every request inside a threaded proxy, and Python's re
holds the GIL, so a slow pattern stalls every request. Reminder blocks are found with str.find (an opener
followed by another opener before its closer is skipped, like core.REMINDER), not with a lazy regex that
rescans to the end of the text from each unterminated opener, and the one pattern that needs a window
(the "hasn't been used recently" nudge) is checked around its literal tail instead of scanned from every "todo".
Patterns a user adds in ctx.s["harness_drop"] run as written (they are the user's own, not data).

Standard library only.
"""
import re

from shiel.guard.core import REMINDER, human_text

BILLING = "x-anthropic-billing-header:"
SAME = "<system-reminder>(Same note as earlier in this conversation.)</system-reminder>"
DEDUPE_MIN = 300

# Block-level patterns (searched inside one <system-reminder> block, case-insensitive). Literal phrases only,
# so each is linear in the block; the nudge wording is checked in _harmful.
HARMFUL = [re.compile(p, re.I | re.S) for p in (
    r"consider whether it would be considered malware",
    r"refuse to improve or augment the code",
    r"todo list is currently empty",
)]
_NUDGE_TAIL = re.compile(r"(?:hasn|haven)['\u2019]t been used recently", re.I)
_NUDGE_HEAD = re.compile(r"todo|task", re.I)
_NUDGE_GAP = 160               # characters between "todo"/"task" and the tail (neither may be a "<" in between)

# Text that must stay exactly as the harness wrote it.
PROTECTED = ("CRITICAL: Respond with TEXT ONLY", "[SUGGESTION MODE")

_OPEN, _CLOSE = "<system-reminder>", "</system-reminder>"


def _find_blocks(text):
    """[(start, end, pre, block, post)] for every <system-reminder>...</system-reminder> in text whose body holds
    no other reminder tag, in order. start/end include the newlines around the block (pre before, post after;
    the newlines after a block belong to it, not to the next one). Linear in len(text)."""
    out = []
    pos, floor, close = 0, 0, -1
    while True:
        i = text.find(_OPEN, pos)
        if i < 0:
            break
        if close < i + len(_OPEN):
            close = text.find(_CLOSE, i + len(_OPEN))
            if close < 0:
                break               # no closer left: no later opener can be closed either
        nxt = text.find(_OPEN, i + len(_OPEN), close)
        if nxt >= 0:
            pos = nxt               # another opener before the closer: this one is unterminated
            continue
        end = close + len(_CLOSE)
        s = i
        while s > floor and text[s - 1] == "\n":
            s -= 1
        e = end
        while e < len(text) and text[e] == "\n":
            e += 1
        out.append((s, e, text[s:i], text[i:end], text[end:e]))
        pos = floor = e
    return out


def _harmful(block):
    """True for a reminder that nudges the model about its todo/task tool."""
    if any(p.search(block) for p in HARMFUL):
        return True
    for m in _NUDGE_TAIL.finditer(block):
        seg = block[max(0, m.start() - _NUDGE_GAP - 4):m.start()]
        seg = seg[seg.rfind("<") + 1:]
        if _NUDGE_HEAD.search(seg):
            return True
    return False


def _norm(s):
    return " ".join(s.split())


def _extra(ctx):
    out = []
    for p in (getattr(ctx, "s", None) or {}).get("harness_drop") or []:
        try:
            out.append(re.compile(p, re.I | re.S))
        except (re.error, TypeError):
            continue
    return out


def _protected(text):
    t = text.lstrip()
    return any(m in text for m in PROTECTED[:1]) or t.startswith(PROTECTED[1])


def _is_reminder_only(text):
    return bool(text and text.strip()) and not human_text(text)


def _clean_text(text, drop, seen, dedupe):
    """-> (new text, number of changes). `seen` is the set of normalized reminder blocks of earlier turns."""
    n = 0
    out, last = [], 0
    for s, e, pre, block, post in _find_blocks(text):
        if _harmful(block) or any(p.search(block) for p in drop):
            n += 1
            rep = "" if s == 0 or e == len(text) else "\n\n"
        elif dedupe and block != SAME:
            norm = _norm(block)
            if len(norm) > DEDUPE_MIN and norm in seen:
                n += 1
                rep = pre + SAME + post
            else:
                continue
        else:
            continue
        out.append(text[last:s])
        out.append(rep)
        last = e
    if not n:
        return text, 0
    out.append(text[last:])
    return "".join(out), n


def _blocks(text):
    return [_norm(b[3]) for b in _find_blocks(text)]


def clean(conv, ctx):
    n = 0
    for p in list(conv.system):
        if (p.text or "").lstrip().startswith(BILLING):
            conv.remove_system(p)
            n += 1
    drop = _extra(ctx)
    seen = set()
    for t in conv.turns:
        if t.role not in ("user", "tool"):
            continue
        mine = []
        for p in list(t.parts):
            if p.kind != "text" or not p.text or "<system-reminder>" not in p.text or _protected(p.text):
                continue
            text = p.text
            mine += [b for b in _blocks(text) if len(b) > DEDUPE_MIN]
            new, k = _clean_text(text, drop, seen, True)
            if not k:
                continue
            n += k
            if not new.strip():
                t.remove_part(p)
            else:
                p.text = new
        seen.update(mine)
        n += _recency(t)
    conv.note("harness", n)


def _recency(t):
    """Move reminder-only text blocks that follow the person's text in front of it. Returns the move count."""
    content = t.msg.get("content")
    if t.role != "user" or not isinstance(content, list):
        return 0
    moved, i, parts = 0, 0, t.parts
    while i < len(parts):
        if parts[i].kind != "text":
            i += 1
            continue
        j = i
        while j < len(parts) and parts[j].kind == "text":
            j += 1
        run = parts[i:j]
        first = next((p for p in run if human_text(p.text)), None)
        if first is not None:
            for p in run[run.index(first) + 1:]:
                if _is_reminder_only(p.text) and p.raw in content and first.raw in content:
                    t.move_part(p, content.index(first.raw))
                    moved += 1
            parts = t.parts
        i = j
    return moved
