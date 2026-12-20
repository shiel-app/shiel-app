"""Reader for Open WebUI (open-webui/open-webui). Returns an importer bundle (see importer.py).

What it reads:
- A chat export: Settings > Data Controls > Export Chats (a JSON array of chats), the NDJSON stream of
  /api/v1/chats/all, or an admin's Admin Panel > Settings > Database > Export All Chats. A one-person
  export has no people in it: everything goes to whoever imports it. An export holding several
  people's chats (user_id) lists them, by id only, for an admin to map.
- The data folder (DATA_DIR: webui.db + uploads/), as a zip or a server path, or webui.db on its own
  (Admin Panel > Settings > Database > Download Database). Tables and columns are checked, never
  versions. Only these columns of `user` are read: id, email, name, role. The `auth` table (password
  hashes), API keys, OAuth tokens, user settings and every secret in `config` are never read.

Chats are a tree in Open WebUI: messages {id: {parentId, childrenIds, role, content, ...}} and the
one on screen (history.currentId, or chat.current_message_id). Two storage layouts:
- older: the whole tree in chat.chat (JSON) under history.messages (very old: a plain messages list);
- newer: one chat_message row per message (id "<chat id>-<message id>", parent_id, role, content,
  output, files, sources, model_id, data = the rest of the message), chat.chat without history.
  A chat whose JSON still holds history (the version in between wrote both) is read from the JSON.
Tree -> Shiel: the main line is the path from the message on screen up to the first one. Other
replies to the same message (regenerations, answers from other models) become earlier versions of
the reply, labelled with their model; other versions of a user message (edits) become versions with
the messages that followed them (tail), nested as deep as they go. A reply version that was itself
continued, or a sibling of another kind, becomes a chat of its own "(branch)", so nothing is lost.
Broken trees (missing parents, loops, messages that can't be reached) are read as far as they go and
reported. Tool calls come from `output` (newer: function_call / function_call_output items) or from
<details type="tool_calls"> blocks in the text (older); reasoning from `output` reasoning items,
<details type="reasoning"> blocks or <think>-style tags. Neither is left in the reply text.

Everything else, by table: memory -> notes waiting for an OK; prompt -> slash commands waiting for an
OK ({{variables}} kept as written); skill -> skills waiting for an OK; config tool_server.connections
of type MCP -> servers added switched off, with the names of the keys they need but never the keys;
OpenAPI tool servers, tool, function (Python code) and model presets (their system prompts are
instructions) -> listed as not brought over; knowledge collections -> one chat per collection with its
files attached (the search index and vector_db are left behind: Shiel reads files itself); folders,
tags, archived -> kept on each chat's import record and reported; pinned -> pinned.

Scale: chats are streamed (importer's lazy chats): rows are read one at a time, nothing holds the
whole database or export, and a JSON export is parsed one chat at a time.
"""
import base64
import hashlib
import html
import json
import os
import re
import sqlite3

from shiel.importers import importer
from shiel.importers.importer import ImportProblem, clip, columns, open_sqlite, reraise_interrupt, tables

SOURCE = "openwebui"
LABEL = "Open WebUI"
SCRATCH = ".shiel-import"           # this reader's own scratch files inside root
SKIP_DIRS = {"vector_db", "cache", "functions", "tools", "docs", "models", "audit", "logs", "static",
             "pipelines", "node_modules", ".git", "venv", ".venv", "__pycache__", SCRATCH}
SKIP_NAMES = {"config.json", "package.json", "package-lock.json", "litellm_config.json", "secret_key", ".webui_secret_key"}
MAX_BRANCH_CHATS = 50               # per source chat
MAX_DEPTH = 20                      # versions nested inside versions
MAX_INLINE = 25 * 1024 * 1024       # an image kept inside the chat itself (data: URL)
MAX_CHAT_JSON = 64 * 1024 * 1024    # one chat's JSON in an export array, read into memory at once
MAX_TEXT = 4 * 1024 * 1024          # extracted text kept beside a file
REASONING_TAGS = [("<think>", "</think>"), ("<thinking>", "</thinking>"), ("<reason>", "</reason>"),
                  ("<reasoning>", "</reasoning>"), ("<thought>", "</thought>"), ("<Thought>", "</Thought>"),
                  ("<|begin_of_thought|>", "<|end_of_thought|>"), ("◁think▷", "◁/think▷")]
_DETAILS = re.compile(r'<details\s+type="(?P<type>[\w-]+)"(?P<attrs>[^>]*)>(?P<body>.*?)</details>\n?', re.S)
_ATTR = re.compile(r'([\w-]+)="([^"]*)"')
_SUMMARY = re.compile(r"<summary>.*?</summary>\n?", re.S)
_FILE_URL = re.compile(r"/files/([\w-]{8,})")
_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def _n(count, one, many=None):
    return f"{count:,} {one if count == 1 else (many or one + 's')}"


def _was(count, suffix=""):
    return ("was" if count == 1 else "were") + suffix


def wanted(rel):
    parts = rel.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return False
    if "uploads" in parts[:-1]:
        return True
    name = parts[-1].lower()
    if name in SKIP_NAMES:
        return False
    return bool(re.search(r"\.(db|sqlite|sqlite3)(-wal|-shm)?$|\.(json|ndjson|jsonl)$", name))


def prune(rel_dir):
    return rel_dir.rsplit("/", 1)[-1] in SKIP_DIRS


def optional(rel):
    """Uploaded files: left out (and listed) rather than failing an import that would be too large."""
    return "uploads" in rel.split("/")[:-1]


# ------------------------------------------------------------------ small helpers
def _ms(t):
    """ms epoch from Open WebUI's seconds (most columns and message timestamps), ms or ns."""
    if isinstance(t, str) and not re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", t):
        return importer.ms(t)
    try:
        t = float(t)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    if t > 1e17:
        return int(t / 1e6)
    if t > 1e14:
        return int(t / 1e3)
    return int(t if t > 1e11 else t * 1000)


def _j(v, default=None):
    if isinstance(v, (list, dict)):
        return v
    if isinstance(v, (str, bytes)) and v.strip():
        try:
            return json.loads(v)
        except ValueError:
            return default
    return default


def _text(c):
    """Plain text of a message's content: a string, or a list of parts (text / image / ...)."""
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, dict):
        c = [c]
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
                out.append(str(p.get("text") or ""))
        return "\n".join(x for x in out if x)
    return str(c)


def _args(a):
    """Tool call arguments: a dict when they're JSON (Open WebUI often double-encodes them)."""
    for _ in range(2):
        if isinstance(a, str):
            j = _j(a)
            if j is None:
                return a
            a = j
    return a if isinstance(a, (dict, str)) else (json.dumps(a, ensure_ascii=False) if a is not None else None)


def _out_text(v):
    if v is None:
        return ""
    if isinstance(v, str):
        j = _j(v) if v[:1] == '"' else None
        return j if isinstance(j, str) else v
    if isinstance(v, list) and all(isinstance(p, dict) for p in v):
        t = _text(v)
        if t:
            return t
    return json.dumps(v, ensure_ascii=False)


def _failed(text):
    t = (text or "").lstrip()[:300]
    return bool(re.match(r"^(error|traceback|exception)\b", t, re.I)) or t.startswith('{"error"')


def _collapse(s):
    return re.sub(r"\n{3,}", "\n\n", s).strip()


# ------------------------------------------------------------------ one message's text, reasoning and tool calls
def parse_content(text):
    """(reply text, reasoning, steps) from an assistant message's content as Open WebUI stores it:
    <details type="reasoning|tool_calls|code_interpreter"> blocks and <think>-style tags taken out."""
    text = text or ""
    reasoning, steps = [], []

    def block(m):
        kind, attrs, body = m.group("type"), dict(_ATTR.findall(m.group("attrs"))), m.group("body")
        attrs = {k: html.unescape(v) for k, v in attrs.items()}
        if kind == "reasoning":
            body = _SUMMARY.sub("", body, count=1)
            lines = [re.sub(r"^> ?", "", ln) for ln in body.strip("\n").split("\n")]
            reasoning.append("\n".join(lines).strip())
            return ""
        if kind == "tool_calls":
            st = {"id": attrs.get("id") or f"call{len(steps)}", "name": attrs.get("name") or "tool",
                  "args": _args(attrs.get("arguments"))}
            if attrs.get("done") != "false" and "result" in attrs:
                out = _out_text(_j(attrs["result"], attrs["result"]))
                st["output"], st["ok"] = out, not _failed(out)
            steps.append(st)
            return ""
        if kind == "code_interpreter":
            body = _SUMMARY.sub("", body, count=1)
            code = re.sub(r"^\s*```[\w+-]*\n?|\n?```\s*$", "", body.strip())
            st = {"id": f"code{len(steps)}", "name": "code_interpreter", "args": {"code": code}}
            out = _j(attrs.get("output"), attrs.get("output"))
            if isinstance(out, dict):
                err = out.get("stderr") or out.get("error")
                st["output"] = "\n".join(str(x) for x in (out.get("stdout"), out.get("result"), err) if x)
                st["ok"] = not err
            elif out:
                st["output"] = str(out)
            steps.append(st)
            return ""
        return m.group(0)    # a kind this doesn't know: left in the text, so nothing is lost
    text = _DETAILS.sub(block, text)
    for start, end in REASONING_TAGS:
        if start not in text:
            continue
        pat = re.compile(re.escape(start) + r"(.*?)" + re.escape(end), re.S)
        for m in pat.finditer(text):
            if m.group(1).strip():
                reasoning.append(m.group(1).strip())
        text = pat.sub("", text)
    return _collapse(text), "\n\n".join(r for r in reasoning if r), steps


def parse_output(items):
    """(reply text, reasoning, steps) from a newer message's `output` (Responses-style items)."""
    texts, reasoning, steps, calls = [], [], [], {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        t = it.get("type")
        if t == "message":
            c = it.get("content")
            texts.append(_text(c) if not isinstance(c, str) else c)
        elif t == "reasoning":
            parts = it.get("summary") or it.get("content") or []
            r = _text(parts) or "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
            if r.strip():
                reasoning.append(r.strip())
        elif t == "function_call":
            cid = str(it.get("call_id") or it.get("id") or f"call{len(steps)}")
            st = {"id": cid, "name": str(it.get("name") or "tool"), "args": _args(it.get("arguments"))}
            if it.get("status") in ("failed", "rejected"):
                st["ok"] = False
            calls[cid] = st
            steps.append(st)
        elif t == "function_call_output":
            cid = str(it.get("call_id") or "")
            st = calls.get(cid)
            if st is None:
                st = {"id": cid or f"call{len(steps)}", "name": "tool"}
                steps.append(st)
            out = _out_text(it.get("output"))
            st["output"] = out
            if "ok" not in st:
                st["ok"] = it.get("status") not in ("failed", "incomplete") and not it.get("error_type") and not _failed(out)
        elif isinstance(t, str) and t.endswith("_call"):    # web_search_call, code_interpreter_call, ...
            st = {"id": str(it.get("id") or f"{t}{len(steps)}"), "name": t[:-5]}
            a = it.get("action") if isinstance(it.get("action"), dict) else ({"code": it["code"]} if it.get("code") else None)
            if a:
                st["args"] = a
            if it.get("status") == "failed":
                st["ok"] = False
            steps.append(st)
    return _collapse("\n\n".join(x for x in texts if x)), "\n\n".join(reasoning), steps


def source_steps(sources):
    """Open WebUI's citations (`sources`) as steps: web pages with their links, documents by name."""
    web, docs = {}, {}
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        src = s.get("source") if isinstance(s.get("source"), dict) else {}
        metas = [m for m in s.get("metadata") or [] if isinstance(m, dict)] or [src]
        for md in metas:
            u = str(md.get("source") or md.get("url") or src.get("url") or "")
            title = str(md.get("title") or md.get("name") or src.get("name") or u)
            if re.match(r"^https?://", u, re.I):
                web.setdefault(u, title)
            elif title:
                docs.setdefault(title, True)
    out = []
    if web:
        out.append({"id": "sources-web", "name": "Web pages it used", "ok": True,
                    "output": "\n".join(list(web.values())[:20]),
                    "sources": [{"title": t, "url": u} for u, t in list(web.items())[:20]]})
    if docs:
        names = list(docs)
        out.append({"id": "sources-docs", "name": "Documents it used", "ok": True,
                    "output": ", ".join(names[:10]) + ("…" if len(names) > 10 else "")})
    return out


# ------------------------------------------------------------------ one pass over the chats
class _Pass:
    """What one pass over the chats found that isn't a chat: files left behind, broken trees, ...
    Published into the bundle's skipped / warnings as it goes (the writer reads them at the end)."""

    def __init__(self, src):
        self.src = src
        self.n = {}
        self.names = {}

    def add(self, what, k=1, name=None):
        self.n[what] = self.n.get(what, 0) + k
        if name:
            lst = self.names.setdefault(what, [])
            if len(lst) < 3 and name not in lst:
                lst.append(name)

    def _eg(self, what):
        lst = self.names.get(what) or []
        return f" ({', '.join(clip(x, 40) for x in lst)}{'…' if self.n[what] > len(lst) else ''})" if lst else ""

    def publish(self):
        n, out, warn = self.n, [], []
        if n.get("missing_export"):
            out.append({"kind": "file", "name": _n(n["missing_export"], "attached file") + self._eg("missing_export"),
                        "reason": "A chat export holds only the names of attached files, not the files. Each chat "
                                  "says which file was there. An admin can import the data folder to bring them.",
                        "count": n["missing_export"]})
        if n.get("missing_upload"):
            out.append({"kind": "file", "name": _n(n["missing_upload"], "attached file") + self._eg("missing_upload"),
                        "reason": "They weren't in the data folder's uploads (deleted, kept in cloud storage, or left "
                                  "out for size). Each chat says which file was there.", "count": n["missing_upload"]})
        if n.get("unreadable_image"):
            out.append({"kind": "file", "name": _n(n["unreadable_image"], "image") + " inside chats",
                        "reason": "They couldn't be read.", "count": n["unreadable_image"]})
        if n.get("collection"):
            out.append({"kind": "file", "name": _n(n["collection"], "knowledge collection") + " attached to chats"
                        + self._eg("collection"),
                        "reason": "Chats keep a note of which collection was attached; its files come over as "
                                  "chats of their own when the data folder is imported.", "count": n["collection"]})
        if n.get("shared"):
            out.append({"kind": "chat", "name": _n(n["shared"], "shared copy", "shared copies") + " of chats",
                        "reason": "Copies made for share links. The chats they copy came over.", "count": n["shared"]})
        if n.get("empty"):
            out.append({"kind": "chat", "name": _n(n["empty"], "empty chat"), "reason": "They have no messages.",
                        "count": n["empty"]})
        if n.get("lost"):
            out.append({"kind": "chat", "name": _n(n["lost"], "message") + " that lost their place",
                        "reason": "Their links to earlier messages were broken in Open WebUI (a loop, or a message "
                                  "that was removed), so they couldn't be put back in order.", "count": n["lost"]})
        if n.get("too_many_branches"):
            out.append({"kind": "chat", "name": _n(n["too_many_branches"], "branch", "branches") + " of very branched chats",
                        "reason": f"Each chat brings at most {MAX_BRANCH_CHATS} branches as chats of their own.",
                        "count": n["too_many_branches"]})
        if n.get("bad_line"):
            warn.append(f"{_n(n['bad_line'], 'line')} of the export couldn't be read and were skipped.")
        if n.get("broken_parent"):
            warn.append(f"{_n(n['broken_parent'], 'message')} pointed at an earlier message that wasn't there, so "
                        f"{'it starts' if n['broken_parent'] == 1 else 'they start'} {'its' if n['broken_parent'] == 1 else 'their'} "
                        "part of the chat instead.")
        if n.get("text_only"):
            wasnt = "wasn't" if n["text_only"] == 1 else "weren't"
            warn.append(f"{_n(n['text_only'], 'attached file')} {wasnt} in uploads, but Open WebUI "
                        "had kept the text: it came over as a .txt file instead.")
        if n.get("shortened"):
            warn.append(f"{_n(n['shortened'], 'very long chat')} kept only the latest messages, without earlier versions.")
        if n.get("folders"):
            warn.append(f"{_n(n['folders'], 'chat')} {'was in a folder' if n['folders'] == 1 else 'were in folders'}"
                        + (f" and {_n(n['tagged'], 'chat')} had tags" if n.get("tagged") else "")
                        + ". Shiel has no folders or tags yet: each chat keeps them on its import record.")
        elif n.get("tagged"):
            warn.append(f"{_n(n['tagged'], 'chat')} had tags. Shiel has no tags yet: each chat keeps them on its import record.")
        if n.get("archived"):
            warn.append(f"{_n(n['archived'], 'archived chat')} {'was' if n['archived'] == 1 else 'were'} imported with the rest (Shiel has no archive).")
        b = self.src.bundle
        b["skipped"] = list(self.src.static_skipped) + out
        b["warnings"] = list(self.src.static_warnings) + warn


class Files:
    """Attached files: from the data folder (the `file` table + uploads/) when there is one."""

    def __init__(self, src, con=None):
        self.src, self.con = src, con
        self.seen = {}
        self.fcols = columns(con, "file") if con is not None and "file" in tables(con) else set()

    def _scratch(self, *parts):
        p = os.path.join(self.src.root, SCRATCH, *parts)
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        return p

    def _inline(self, url, name, ps):
        m = re.match(r"^data:([\w/+.-]+);base64,(.+)$", url, re.S)
        if not m or len(m.group(2)) > MAX_INLINE * 4 // 3 + 8:
            ps.add("unreadable_image")
            return None
        try:
            data = base64.b64decode(m.group(2), validate=False)
        except ValueError:
            ps.add("unreadable_image")
            return None
        sha = hashlib.sha256(data).hexdigest()
        mime = m.group(1)
        path = self._scratch("inline", f"{sha}.{_MIME_EXT.get(mime, 'bin')}")
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(data)
        key = "sha256:" + sha
        self.src.bundle["attachments"].setdefault(key, {"name": name or f"image.{_MIME_EXT.get(mime, 'bin')}",
                                                         "mime": mime, "path": path})
        return key

    def _upload(self, fid, row):
        up = self.src.uploads
        if not up:
            return None
        cands = []
        if row.get("path"):
            cands.append(os.path.basename(str(row["path"]).replace("\\", "/")))
        if row.get("filename"):
            cands.append(f"{fid}_{row['filename']}")
        for c in cands:
            p = os.path.join(up, c)
            if c and os.path.isfile(p) and not os.path.islink(p):
                return p
        try:
            for fn in os.listdir(up):    # a renamed file still starts with its id
                if fn.startswith(f"{fid}_") and os.path.isfile(os.path.join(up, fn)):
                    return os.path.join(up, fn)
        except OSError:
            pass
        return None

    def _row(self, fid):
        if not self.fcols:
            return None
        want = [c for c in ("id", "filename", "path", "meta") if c in self.fcols]
        r = self.con.execute(f"SELECT {', '.join(want)} FROM file WHERE id=?", (fid,)).fetchone()
        return dict(r) if r else None

    def _text(self, fid):
        if "data" not in self.fcols:
            return None
        r = self.con.execute("SELECT data FROM file WHERE id=?", (fid,)).fetchone()
        d = _j(r[0], {}) if r else {}
        t = d.get("content") if isinstance(d, dict) else None
        if not isinstance(t, str) or not t.strip():
            return None
        path = self._scratch("text", f"{hashlib.sha256(fid.encode()).hexdigest()[:24]}.txt")
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(t[:MAX_TEXT])
        return path

    def by_id(self, fid, name, ps):
        """(attachment key or None, the file's name)."""
        if fid in self.seen:
            return self.seen[fid]
        row = self._row(fid)
        if row is None:
            ps.add("missing_export" if self.con is None else "missing_upload", name=name)
            self.seen[fid] = (None, name)
            return self.seen[fid]
        meta = _j(row.get("meta"), {}) or {}
        name = str(meta.get("name") or row.get("filename") or name or "file")
        path = self._upload(fid, row)
        text = self._text(fid)
        key = "file:" + fid
        if path:
            att = {"name": name, "mime": str(meta.get("content_type") or ""), "path": path}
            if text:
                att["text_path"] = text
        elif text:
            att = {"name": f"{name}.txt", "mime": "text/plain", "path": text}
            ps.add("text_only")
        else:
            ps.add("missing_upload", name=name)
            self.seen[fid] = (None, name)
            return self.seen[fid]
        self.src.bundle["attachments"][key] = att
        self.seen[fid] = (key, name)
        return self.seen[fid]

    def resolve(self, f, ps):
        """(attachment key or None, a note for the message or None) for one entry of message.files."""
        if not isinstance(f, dict):
            return None, None
        fo = f.get("file") if isinstance(f.get("file"), dict) else {}
        name = str(f.get("name") or fo.get("filename") or (fo.get("meta") or {}).get("name") or "").strip()
        ftype = str(f.get("type") or "")
        url = str(f.get("url") or "")
        if ftype == "collection":
            ps.add("collection", name=name or "a collection")
            return None, f"[Knowledge collection attached in Open WebUI: {name or 'unnamed'}]"
        if url.startswith("data:"):
            key = self._inline(url, name, ps)
            return key, None if key else f"[An image that couldn't be brought over{': ' + name if name else ''}]"
        fid = str(f.get("id") or fo.get("id") or "")
        if not fid and url:
            m = _FILE_URL.search(url)
            fid = m.group(1) if m else ""
        if not fid:
            if re.match(r"^https?://", url, re.I):
                return None, f"[Link attached in Open WebUI: {url}]"
            if not name:
                return None, None
            ps.add("missing_export", name=name)
            return None, f"[{name} was attached in Open WebUI; it wasn't brought over]"
        key, name = self.by_id(fid, name, ps)
        if key:
            return key, None
        return None, f"[{name or 'A file'} was attached in Open WebUI; it wasn't brought over]"


class Tree:
    """One Open WebUI chat (messages by id, the one on screen) as bundle chats: the chat itself, then
    any branches that don't fit as versions."""

    def __init__(self, src, chat, msgs, current, files, ps):
        self.src, self.chat, self.files, self.ps = src, chat, files, ps
        self.m = {str(k): v for k, v in (msgs or {}).items() if isinstance(v, dict)}
        self.parent, self.kids, self.roots = {}, {}, []
        self.order = order = {mid: i for i, mid in enumerate(self.m)}
        for mid, v in self.m.items():
            p = v.get("parentId", v.get("parent_id"))
            p = None if p in (None, "") else str(p)
            if p is not None and (p not in self.m or p == mid):
                ps.add("broken_parent")
                p = None
            self.parent[mid] = p
        for mid in self.m:
            p = self.parent[mid]
            (self.kids.setdefault(p, []) if p else self.roots).append(mid)
        for p, ks in list(self.kids.items()) + [(None, self.roots)]:
            listed = [str(x) for x in (self.m[p].get("childrenIds") or [])] if p else []
            pos = {c: i for i, c in enumerate(listed)}
            ks.sort(key=lambda c: (pos.get(c, len(pos)), _ms(self.m[c].get("timestamp")) or 0, order[c]))
        self.reach = set()
        stack = list(self.roots)
        while stack:
            x = stack.pop()
            if x in self.reach:
                continue
            self.reach.add(x)
            stack.extend(self.kids.get(x, []))
        if len(self.reach) < len(self.m):
            ps.add("lost", len(self.m) - len(self.reach))
        self.current = str(current) if current is not None and str(current) in self.reach else None
        self.branches = []

    def role(self, mid):
        return self.m[mid].get("role")

    def descend(self, mid):
        """mid, then the latest reply after it, and so on (what Open WebUI shows for that version)."""
        line, seen = [mid], {mid}
        while True:
            ks = [k for k in self.kids.get(line[-1], []) if k not in seen]
            if not ks:
                return line
            line.append(ks[-1])
            seen.add(ks[-1])

    def main_line(self):
        cur = self.current
        if cur is None:
            leaves = [x for x in self.reach if not self.kids.get(x)]
            if not leaves:
                return []
            cur = max(leaves, key=lambda x: (_ms(self.m[x].get("timestamp")) or 0, self.order[x]))
        up, seen = [], set()
        while cur is not None and cur not in seen:
            seen.add(cur)
            up.append(cur)
            cur = self.parent[cur]
        up.reverse()
        return up[:-1] + self.descend(up[-1]) if up else []

    def siblings(self, mid):
        p = self.parent[mid]
        return [x for x in (self.kids.get(p, []) if p else self.roots) if x in self.reach]

    # -- one message, without versions
    def msg(self, mid):
        v = self.m[mid]
        role = v.get("role")
        at = _ms(v.get("timestamp") or v.get("created_at"))
        if role == "user":
            notes, keys = [], []
            for f in v.get("files") or []:
                key, note = self.files.resolve(f, self.ps)
                if key and key not in keys:
                    keys.append(key)
                if note:
                    notes.append(note)
            out = {"id": mid, "role": "user", "text": "\n\n".join([_text(v.get("content")).strip()] + notes).strip()}
            if keys:
                out["files"] = keys
        elif role == "assistant":
            content, reasoning, steps = parse_content(_text(v.get("content")))
            if isinstance(v.get("output"), list) and v["output"]:
                oc, orr, ost = parse_output(v["output"])
                content = oc or content
                reasoning = orr or reasoning
                steps = ost or steps
            steps += source_steps(v.get("sources") or v.get("citations"))
            err = v.get("error")
            if not content and err:
                e = err.get("content") if isinstance(err, dict) else err
                content = f"[Open WebUI showed an error here: {clip(str(e), 300)}]"
            notes = []
            for f in v.get("files") or []:    # images a model made
                if isinstance(f, dict) and f.get("type") == "image":
                    notes.append("[An image made in Open WebUI wasn't brought over]")
            out = {"id": mid, "role": "assistant", "content": "\n\n".join([content] + notes).strip(),
                   "reasoning": reasoning}
            if steps:
                out["steps"] = steps
            model = v.get("modelName") or v.get("model") or v.get("model_id")
            if model:
                out["model"] = clip(str(model), 120)
        else:
            return None
        if at:
            out["at"] = at
        return out

    def plain(self, ids):
        return [m for m in (self.msg(x) for x in ids) if m]

    # -- a line of messages, with the versions beside each
    def build(self, line, prefix, depth=0, skip_first=False):
        out = []
        for i, mid in enumerate(line):
            m = self.msg(mid)
            if m is None:
                continue
            if skip_first and i == 0:
                out.append(m)
                continue
            role = m["role"]
            group = [x for x in self.siblings(mid) if self.role(x) == role]
            here = prefix + line[:i]
            alts = []
            for s in self.siblings(mid):
                if s == mid:
                    continue
                if self.role(s) != role or (role == "user" and depth >= MAX_DEPTH):
                    self.branch(here, self.descend(s), skip_first=True)
                    continue
                a = self.msg(s)
                if a is None:
                    continue
                n = group.index(s) + 1
                if role == "user":
                    alt = {"n": n, "text": a["text"], "tail": self.build(self.descend(s)[1:], here + [s], depth + 1)}
                    for k in ("at", "files"):
                        if a.get(k):
                            alt[k] = a[k]
                else:
                    alt = {"n": n, **{k: a[k] for k in ("content", "reasoning", "steps", "at", "model") if a.get(k)}}
                    alt.setdefault("content", "")
                    if self.kids.get(s):    # that reply was continued: the continuation is a chat of its own
                        self.branch(here + [s], self.descend(s)[1:])
                alts.append(alt)
            if alts:
                m["alts"] = alts
                m["n"] = group.index(mid) + 1
            out.append(m)
        return out

    def branch(self, prefix, line, skip_first=False):
        self.branches.append((prefix, line, skip_first))

    def chats(self, base):
        """The chat, then its branches as chats of their own."""
        limit = self.src.limits.get("max_messages", importer.MAX_MESSAGES)
        line = self.main_line()
        if len(self.m) > limit:      # too big to keep every version: the latest stretch of what was on screen
            self.ps.add("shortened")
            yield {**base, "messages": self.plain(line[-limit:])}
            return
        yield {**base, "messages": self.build(line, [])}
        done = 0
        while self.branches:
            prefix, bl, skip = self.branches.pop(0)
            if done >= MAX_BRANCH_CHATS:
                self.ps.add("too_many_branches", 1 + len(self.branches))
                self.branches = []
                break
            done += 1
            leaf = bl[-1] if bl else prefix[-1]
            msgs = self.plain(prefix) + self.build(bl, prefix, skip_first=skip)
            yield {**base, "id": f"{base['id']}/branch/{leaf}", "ids": [], "branch_of": base["id"],
                   "title": clip(f"{base['title']} (branch)", 200), "pinned": False, "messages": msgs}


# ------------------------------------------------------------------ the chats, streamed
def _history(chat):
    """(messages by id, current id) from a chat's JSON: history, or a very old plain list."""
    if not isinstance(chat, dict):
        return {}, None
    h = chat.get("history") if isinstance(chat.get("history"), dict) else {}
    msgs = h.get("messages") if isinstance(h.get("messages"), dict) else None
    if not msgs and isinstance(chat.get("messages"), list):
        msgs, prev = {}, None
        for i, m in enumerate(chat["messages"]):
            if isinstance(m, dict):
                mid = str(m.get("id") or i)
                msgs[mid] = {**m, "parentId": m.get("parentId") or prev}
                prev = mid
        return msgs, prev
    return msgs or {}, h.get("currentId") or chat.get("currentId")


class Chats:
    """importer's lazy chats: __len__ for progress, each iteration a fresh pass over the source."""

    def __init__(self, src, count, rows):
        self.src, self.count, self.rows = src, count, rows

    def __len__(self):
        return self.count

    def __iter__(self):
        ps = _Pass(self.src)
        try:
            for item in self.rows(ps):
                yield from item
                ps.publish()
        finally:
            ps.publish()


class Source:
    def __init__(self, root, limits, bundle):
        self.root, self.limits, self.bundle = root, limits, bundle
        self.uploads = None
        self.static_skipped, self.static_warnings = [], []
        self.multi = False            # several people: each chat says whose it is

    def chat(self, row, msgs, current, files, ps):
        """The bundle chats for one Open WebUI chat row (or export item)."""
        cid = str(row.get("id") or "")
        uid = str(row.get("user_id") or "")
        if uid.startswith("shared-"):
            ps.add("shared")
            return []
        chat = _j(row.get("chat"), {}) or {}
        hcur = None
        if not msgs:
            msgs, hcur = _history(chat)
        current = current or row.get("current_message_id") or hcur
        if not cid:
            return []
        if not any(isinstance(v, dict) and v.get("role") in ("user", "assistant") for v in (msgs or {}).values()):
            ps.add("empty")
            return []
        meta = _j(row.get("meta"), {}) or {}
        tags = [str(t) for t in (meta.get("tags") or chat.get("tags") or []) if isinstance(t, (str, int))]
        tags = [self.tag_names.get((uid, t), t) for t in tags] if getattr(self, "tag_names", None) else tags
        title = str(row.get("title") or chat.get("title") or "").strip() or "Open WebUI chat"
        models = chat.get("models") if isinstance(chat.get("models"), list) else []
        base = {"id": cid, "title": clip(title, 200), "created": _ms(row.get("created_at")),
                "updated": _ms(row.get("updated_at")),
                "pinned": row.get("pinned") in (1, True, "1", "true"),
                "archived": row.get("archived") in (1, True, "1", "true")}
        if models and isinstance(models[0], str):
            base["model"] = clip(models[0], 120)
        if self.multi and uid:
            base["user"] = uid
        folder = row.get("folder_id")
        if folder:
            base["folder"] = getattr(self, "folder_names", {}).get(str(folder), str(folder))
            ps.add("folders")
        if tags:
            base["tags"] = tags[:30]
            ps.add("tagged")
        if base["archived"]:
            ps.add("archived")
        return Tree(self, base, msgs, current, files, ps).chats(base)


# ------------------------------------------------------------------ chat exports (JSON / NDJSON)
def _json_array(path):
    """The items of a JSON array file, one at a time (bounded memory however large the file)."""
    dec = json.JSONDecoder()
    with open(path, encoding="utf-8", errors="replace") as f:
        buf, pos, eof, step = "", 0, False, 1024 * 1024

        def more(n):
            nonlocal buf, pos, eof
            if pos:
                buf, pos = buf[pos:], 0
            chunk = f.read(n)
            eof = not chunk
            buf += chunk

        def skip():
            nonlocal pos
            while True:
                while pos < len(buf) and buf[pos] in " \t\r\n,":
                    pos += 1
                if pos < len(buf) or eof:
                    return
                more(step)
        more(step)
        skip()
        if buf[pos:pos + 1] != "[":
            raise ValueError("not an array")
        pos += 1
        while True:
            skip()
            if pos >= len(buf):
                raise ValueError("the file ends early")
            if buf[pos] == "]":
                return
            try:
                obj, end = dec.raw_decode(buf, pos)
            except json.JSONDecodeError:
                if eof:
                    raise
                left = len(buf) - pos
                if left > MAX_CHAT_JSON:
                    raise ImportProblem("One chat in this export is over 64 MB, so the export can't be read.") from None
                # a big chat: read on, doubling, but never past the ceiling
                more(min(max(step, left), MAX_CHAT_JSON - left + 1))
                continue
            pos = end
            yield obj


def _sniff(path):
    with open(path, "rb") as f:
        head = f.read(4096).lstrip(b"\xef\xbb\xbf \t\r\n")
    return head[:1]


def _export_items(path, ps=None):
    """Chat dicts from an export file: a JSON array, NDJSON, or one chat."""
    first = _sniff(path)
    if first == b"[":
        for x in _json_array(path):
            if isinstance(x, dict):
                yield x
        return
    if first != b"{":
        return
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                x = json.loads(line)
            except ValueError:
                if ps is not None:
                    ps.add("bad_line")
                continue
            if isinstance(x, dict):
                yield x


def _is_chat(x):
    return isinstance(x, dict) and (isinstance(x.get("chat"), dict) or isinstance(x.get("history"), dict)) \
        and ("id" in x or isinstance(x.get("chat"), dict) and "id" in x["chat"])


def _as_row(x):
    """An export item (ChatResponse, or a bare chat) as a chat row."""
    if isinstance(x.get("chat"), dict):
        return x
    return {"id": x.get("id"), "title": x.get("title"), "chat": x, "created_at": x.get("timestamp")}


def _read_exports(src, paths):
    count, users = 0, {}
    for p in paths:
        try:
            for x in _export_items(p):
                if _is_chat(x):
                    count += 1
                    u = str(x.get("user_id") or "")
                    if u and len(users) < 10000:
                        users[u] = users.get(u, 0) + 1
        except (ValueError, UnicodeError):
            continue
    if not count:
        return False
    if len(users) > 1:       # an admin's export of everyone's chats: people known by id only
        src.multi = True
        src.bundle["users"] = [{"id": u, "name": f"Open WebUI person {u[:8]} ({_n(n, 'chat')})"}
                               for u, n in sorted(users.items(), key=lambda kv: -kv[1])]
    src.bundle["skipped"] = list(src.static_skipped)

    def rows(ps):
        files = Files(src)       # each pass afresh, so each counts what it leaves behind
        for p in paths:
            try:
                for x in _export_items(p, ps):
                    if _is_chat(x):
                        yield src.chat(_as_row(x), None, x.get("current_message_id"), files, ps)
            except (ValueError, UnicodeError):
                ps.add("bad_line")
    src.bundle["chats"] = Chats(src, count, rows)
    return True


# ------------------------------------------------------------------ the data folder (webui.db)
def _find_db(root):
    named, other = [], []
    for d, dirs, names in os.walk(root):
        depth = 0 if d == root else os.path.relpath(d, root).count(os.sep) + 1
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and x != "uploads") if depth < 4 else []
        for fn in sorted(names):
            if fn == "webui.db":
                named.append(os.path.join(d, fn))
            elif re.search(r"\.(db|sqlite|sqlite3)$", fn):
                other.append(os.path.join(d, fn))
    for p in named + other:
        try:
            con = open_sqlite(p)
        except ImportProblem:
            continue
        try:
            have = tables(con)
            if "chat" in have and {"id", "chat"} <= columns(con, "chat"):
                return p
        finally:
            con.close()
    return None


def _find_uploads(root, db):
    near = os.path.join(os.path.dirname(db), "uploads")
    if os.path.isdir(near):
        return near
    for d, dirs, _ in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        if os.path.basename(d) == "uploads":
            return d
    return None


def _rows(con, sql, args=()):
    try:
        return [dict(r) for r in con.execute(sql, args)]
    except sqlite3.OperationalError as e:
        reraise_interrupt(e)    # a stopped or runaway query ends the import; other errors are a layout we don't know
        return []
    except Exception:   # noqa: BLE001  (sqlite3 errors from an unfamiliar layout)
        return []


def _cols(con, table, want):
    have = columns(con, table)
    return [c for c in want if c in have]


def _read_db(src, path):
    b = src.bundle
    con = open_sqlite(path)
    try:
        have = tables(con)
        ccols = columns(con, "chat")
        src.multi = True
        msg_layout = "chat_message" in have and {"chat_id", "role"} <= columns(con, "chat_message")
        mcols = _cols(con, "chat_message", ["id", "parent_id", "role", "content", "output", "model_id", "files",
                                            "sources", "error", "data", "created_at"]) if msg_layout else []
        want_c = [c for c in ("id", "user_id", "title", "chat", "created_at", "updated_at", "archived", "pinned",
                              "meta", "folder_id", "current_message_id") if c in ccols]
        order = "updated_at DESC, id" if "updated_at" in ccols else "rowid"
        where = "WHERE user_id IS NULL OR user_id NOT LIKE 'shared-%'" if "user_id" in ccols else ""
        count = con.execute(f"SELECT count(*) FROM chat {where}").fetchone()[0]
        shared = con.execute("SELECT count(*) FROM chat WHERE user_id LIKE 'shared-%'").fetchone()[0] \
            if "user_id" in ccols else 0

        # people: only the columns that say who they are, never anything that lets someone sign in
        owners = set()
        for t in ("chat", "memory", "prompt", "skill", "knowledge"):
            if t in have and "user_id" in columns(con, t):
                owners |= {r[0] for r in con.execute(f'SELECT DISTINCT user_id FROM "{t}"') if r[0]}
        if "user" in have:
            ucols = _cols(con, "user", ["id", "email", "name", "role"])
            if "id" in ucols:
                for r in _rows(con, f'SELECT {", ".join(ucols)} FROM "user"'):
                    if str(r["id"]) in owners:
                        b["users"].append({"id": str(r["id"]), "email": str(r.get("email") or "").strip() or None,
                                           "name": str(r.get("name") or r.get("email") or r["id"])})
        known = {u["id"] for u in b["users"]}
        for u in sorted(x for x in owners if x not in known and not str(x).startswith("shared-")):
            b["users"].append({"id": str(u), "name": f"Open WebUI person {str(u)[:8]}"})

        src.folder_names = {}
        if "folder" in have and {"id", "name"} <= columns(con, "folder"):
            src.folder_names = {str(r["id"]): str(r["name"]) for r in _rows(con, "SELECT id, name FROM folder")}
        src.tag_names = {}
        if "tag" in have and {"id", "name", "user_id"} <= columns(con, "tag"):
            src.tag_names = {(str(r["user_id"]), str(r["id"])): str(r["name"])
                             for r in _rows(con, "SELECT id, name, user_id FROM tag")}

        _read_memories(src, con, have)
        _read_prompts(src, con, have)
        _read_skills(src, con, have)
        _read_config(src, con, have)
        _list_code_and_presets(src, con, have)
        knowledge = _knowledge(con, have)
    finally:
        con.close()
    if shared:
        src.static_skipped.append({"kind": "chat", "name": _n(shared, "shared copy", "shared copies") + " of chats",
                                   "reason": "Copies made for share links. The chats they copy came over.",
                                   "count": shared})
    b["skipped"] = list(src.static_skipped)
    b["warnings"] = list(src.static_warnings)

    def rows(ps):
        c = open_sqlite(path)     # each pass its own connection: the preview and the import run in different threads
        try:
            files = Files(src, c)
            cur = c.cursor()
            cur.execute(f"SELECT {', '.join(want_c)} FROM chat {where} ORDER BY {order}")
            for row in cur:
                row = dict(row)
                msgs = None
                chat = _j(row.get("chat"), {}) or {}
                hist = chat.get("history") if isinstance(chat, dict) and isinstance(chat.get("history"), dict) else {}
                if not hist.get("messages") and msg_layout:
                    msgs = {}
                    pre = f"{row['id']}-"
                    sel = ", ".join(mcols)
                    for r in c.execute(f"SELECT {sel} FROM chat_message WHERE chat_id=? ORDER BY "
                                       f"{'created_at, ' if 'created_at' in mcols else ''}id", (row["id"],)):
                        m = _message_row(dict(r), pre)
                        msgs[m["id"]] = m
                row["chat"] = chat
                yield src.chat(row, msgs or None, row.get("current_message_id"), files, ps)
            for k in knowledge:
                yield _knowledge_chat(src, k, files, ps)
        finally:
            c.close()
    b["chats"] = Chats(src, count + len(knowledge), rows)


def _message_row(r, pre):
    """A chat_message row in the shape of chat.history.messages (as Open WebUI rebuilds it)."""
    mid = str(r.get("id") or "")
    m = {"id": mid[len(pre):] if mid.startswith(pre) else mid}
    for col, key in (("parent_id", "parentId"), ("role", "role"), ("model_id", "model"), ("created_at", "timestamp")):
        if r.get(col) is not None:
            m[key] = r[col]
    for col in ("content", "output", "files", "sources", "error"):   # JSON columns: stored as JSON text
        v = r.get(col)
        if v is not None:
            m[col] = _j(v, v) if isinstance(v, (str, bytes)) else v
    data = _j(r.get("data"), {}) or {}
    if isinstance(data, dict):
        for k, v in data.items():
            if k not in ("id", "user_id", "output"):
                m[k] = v
    return m


def _read_memories(src, con, have):
    if "memory" not in have or "content" not in columns(con, "memory"):
        return
    cols = _cols(con, "memory", ["id", "user_id", "content"])
    for r in _rows(con, f"SELECT {', '.join(cols)} FROM memory"):
        if str(r.get("content") or "").strip():
            src.bundle["memories"].append({"id": f"memory:{r.get('id')}", "text": str(r["content"]),
                                           "user": str(r.get("user_id") or "") or None, "file": "Open WebUI memory"})


def _read_prompts(src, con, have):
    if "prompt" not in have or not {"command", "content"} <= columns(con, "prompt"):
        return
    cols = _cols(con, "prompt", ["id", "command", "user_id", "name", "title", "content", "is_active"])
    for r in _rows(con, f"SELECT {', '.join(cols)} FROM prompt"):
        cmd = re.sub(r"[^\w-]+", "-", str(r.get("command") or "").strip().lstrip("/")).strip("-")[:64]
        if not cmd or not str(r.get("content") or "").strip():
            continue
        src.bundle["commands"].append({"id": f"prompt:{r.get('id') or r.get('command')}", "name": cmd,
                                       "description": clip(str(r.get("name") or r.get("title") or ""), 200),
                                       "body": str(r["content"]), "user": str(r.get("user_id") or "") or None})


def _read_skills(src, con, have):
    if "skill" not in have or not {"name", "content"} <= columns(con, "skill"):
        return
    cols = _cols(con, "skill", ["id", "user_id", "name", "description", "content"])
    for r in _rows(con, f"SELECT {', '.join(cols)} FROM skill"):
        if str(r.get("content") or "").strip():
            src.bundle["skills"].append({"id": f"skill:{r.get('id') or r.get('name')}", "name": str(r["name"]),
                                         "description": str(r.get("description") or ""), "body": str(r["content"]),
                                         "user": str(r.get("user_id") or "") or None})


def _tool_servers(con, have):
    """tool_server.connections from `config`: per-key rows (newer) or the one JSON blob (older). Only
    that one key is read."""
    if "config" not in have:
        return []
    cc = columns(con, "config")
    val = None
    if {"key", "value"} <= cc:
        r = con.execute("SELECT value FROM config WHERE key='tool_server.connections'").fetchone()
        val = _j(r[0]) if r else None
    elif "data" in cc:
        r = con.execute(f"SELECT data FROM config ORDER BY {'id' if 'id' in cc else 'rowid'} DESC LIMIT 1").fetchone()
        blob = _j(r[0], {}) if r else {}
        val = (blob.get("tool_server") or {}).get("connections") if isinstance(blob, dict) else None
    return [c for c in val if isinstance(c, dict)] if isinstance(val, list) else []


def _read_config(src, con, have):
    openapi = []
    for i, c in enumerate(_tool_servers(con, have)):
        info = c.get("info") if isinstance(c.get("info"), dict) else {}
        url = str(c.get("url") or "").strip()
        name = str(info.get("name") or info.get("id") or re.sub(r"^https?://", "", url).split("/")[0] or f"server {i + 1}")
        if str(c.get("type") or "openapi").lower() != "mcp":
            openapi.append(name)
            continue
        if not url:
            continue
        auth = str(c.get("auth_type") or "bearer").lower()
        needs = []
        if auth == "bearer" and c.get("key"):
            needs.append("Authorization")
        h = c.get("headers")
        h = _j(h, {}) if isinstance(h, str) else h
        if isinstance(h, dict):
            needs += [str(k) for k in h][:8]
        src.bundle["servers"].append({"id": f"tool_server:{info.get('id') or url}", "name": clip(name, 60), "url": url,
                                      "transport": "http", "needs": sorted(set(needs)),
                                      "oauth": "oauth" in auth})
    if openapi:
        src.static_skipped.append({"kind": "server", "name": _n(len(openapi), "OpenAPI tool server") + f" ({', '.join(openapi[:3])})",
                                   "reason": "Shiel connects MCP servers only. Look for an MCP version of it in Connectors.",
                                   "count": len(openapi)})


def _list_code_and_presets(src, con, have):
    sk = src.static_skipped
    if "tool" in have and "name" in columns(con, "tool"):
        names = [str(r[0]) for r in con.execute("SELECT name FROM tool")]
        if names:
            sk.append({"kind": "plugin", "name": _n(len(names), "tool") + f" ({', '.join(names[:3])}{'…' if len(names) > 3 else ''})",
                       "reason": "Open WebUI tools are Python code. Shiel never imports executable code from another app; look "
                                 "for a matching app in Connectors.", "count": len(names)})
    if "function" in have and "name" in columns(con, "function"):
        has_type = "type" in columns(con, "function")
        rows = list(con.execute(f"SELECT name{', type' if has_type else ''} FROM function"))
        if rows:
            kinds = sorted({str(r[1]) for r in rows if has_type and r[1]})
            sk.append({"kind": "plugin", "name": _n(len(rows), "function") + (f" ({', '.join(kinds)})" if kinds else ""),
                       "reason": "Functions (pipes, filters, actions) are Python code. Shiel never imports executable code "
                                 "from another app.", "count": len(rows)})
    if "model" in have and {"id", "params"} <= columns(con, "model"):
        cols = _cols(con, "model", ["id", "name", "base_model_id", "params", "meta"])
        presets = []
        for r in _rows(con, f"SELECT {', '.join(cols)} FROM model"):
            params, meta = _j(r.get("params"), {}) or {}, _j(r.get("meta"), {}) or {}
            system = str(params.get("system") or "").strip() if isinstance(params, dict) else ""
            kn = meta.get("knowledge") if isinstance(meta, dict) and isinstance(meta.get("knowledge"), list) else []
            if not (r.get("base_model_id") or system or kn):
                continue
            bits = [x for x in ("its system prompt" if system else "",
                                _n(len(kn), "knowledge collection") if kn else "") if x]
            presets.append((str(r.get("name") or r["id"]), bits))
        for name, bits in presets[:40]:
            sk.append({"kind": "profile", "name": f"Model “{clip(name, 80)}”" + (f" ({' and '.join(bits)})" if bits else ""),
                       "reason": "Shiel doesn't import instructions from external files. To use it, create a profile in "
                                 "Settings and copy its system prompt there."})
        if len(presets) > 40:
            sk.append({"kind": "profile", "name": _n(len(presets) - 40, "more model"), "count": len(presets) - 40,
                       "reason": "Shiel doesn't import instructions from external files."})
    for t, what in (("note", "Open WebUI note"), ("channel", "channel")):
        if t in have:
            n = con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            if n:
                sk.append({"kind": "other", "name": _n(n, what), "count": n,
                           "reason": "Shiel has nothing like these yet." if t == "channel"
                           else "Shiel has no notes pages yet. Open them in Open WebUI and copy what you need."})
    sk.append({"kind": "other", "name": "Open WebUI's search index (vector_db)",
               "reason": "Shiel reads attached files itself, so the index isn't needed."})


def _knowledge(con, have):
    """[(id, user, name, description, [file ids])] of knowledge collections."""
    if "knowledge" not in have:
        return []
    cols = _cols(con, "knowledge", ["id", "user_id", "name", "description", "data", "created_at", "updated_at"])
    out = []
    linked = {}
    if "knowledge_file" in have and {"knowledge_id", "file_id"} <= columns(con, "knowledge_file"):
        for r in con.execute("SELECT knowledge_id, file_id FROM knowledge_file"):
            linked.setdefault(str(r[0]), []).append(str(r[1]))
    for r in _rows(con, f"SELECT {', '.join(cols)} FROM knowledge"):
        d = _j(r.get("data"), {}) or {}
        fids = linked.get(str(r["id"])) or ([str(x) for x in (d.get("file_ids") or [])] if isinstance(d, dict) else [])
        out.append({**r, "file_ids": list(dict.fromkeys(fids))[:500]})
    return out


def _knowledge_chat(src, k, files, ps):
    keys, missing = [], []
    for fid in k["file_ids"]:
        key, name = files.by_id(fid, None, ps)
        (keys.append(key) if key else missing.append(name or fid))
    name = str(k.get("name") or "Knowledge")
    if not keys and not missing:
        return []
    text = f"Files from the Open WebUI knowledge collection “{name}”."
    if k.get("description"):
        text += f"\n\n{k['description']}"
    if missing:
        text += "\n\nNot brought over: " + ", ".join(clip(str(x), 80) for x in missing[:20])
    c = {"id": f"knowledge:{k['id']}", "title": clip(f"Knowledge: {name}", 200), "created": _ms(k.get("created_at")),
         "updated": _ms(k.get("updated_at")),
         "messages": [{"id": "files", "role": "user", "text": text, "files": keys,
                       **({"at": _ms(k.get("created_at"))} if k.get("created_at") else {})}]}
    if k.get("user_id"):
        c["user"] = str(k["user_id"])
    return [c]


# ------------------------------------------------------------------ entry point
def read(root, limits=None):
    limits = limits or {}
    bundle = {"source": SOURCE, "label": LABEL, "users": [], "profiles": [], "chats": [], "memories": [],
              "skills": [], "commands": [], "servers": [], "attachments": {}, "skipped": [], "warnings": []}
    src = Source(root, limits, bundle)
    db = _find_db(root)
    if db:
        src.uploads = _find_uploads(root, db)
        if not src.uploads:
            src.static_warnings.append("There was no uploads folder beside webui.db, so attached files are listed "
                                       "instead of brought over. Import the whole data folder to bring them.")
        _read_db(src, db)
        return bundle
    exports = []
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        exports += [os.path.join(d, fn) for fn in sorted(names) if re.search(r"\.(json|ndjson|jsonl)$", fn, re.I)
                    and fn.lower() not in SKIP_NAMES]
    if exports and _read_exports(src, exports[:50]):
        return bundle
    raise ImportProblem("This doesn't look like Open WebUI data: no chats were found in it. Choose the file from "
                        "Settings > Data Controls > Export Chats, or (admins) the data folder holding webui.db.")
