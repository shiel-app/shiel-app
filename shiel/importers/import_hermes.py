"""Reader for Hermes Agent (NousResearch/hermes-agent): a ~/.hermes folder, zipped (`hermes backup`, or
the folder zipped by hand), a profile export (.tar.gz), a `hermes sessions export` JSONL file, or a
state.db on its own. Returns an importer bundle (see importer.py).

What it reads, per Hermes home (~/.hermes, and each named profile under profiles/<name>/):
- state.db: sessions + messages. Rows shown in Hermes are active=1 or compacted=1 (compaction
  archives with active=0, compacted=1); active=0, compacted=0 rows were undone, retried or replaced,
  and come in as earlier versions of the message that replaced them. _compressed_summary rows are the
  model's own summary of a compressed stretch and are left out. A session that ended with
  end_reason='compression' continues in its child (parent_session_id), unless the child is a branch,
  reset or delegate (model_config._branched_from / _reset_from / _delegate_from) or a tool run
  (source='tool'): the chain becomes one chat. Branches become chats of their own; delegate and tool
  runs (sub-agents) are listed as not brought over. Schema drift: columns are checked, not versions.
- *.jsonl from `hermes sessions export`: one session per line, the same rows with their flags.
- memories/MEMORY.md and USER.md: entries separated by "\\n§\\n".
- skills/<category>/<name>/SKILL.md: those listed in skills/.bundled_manifest (Hermes's own) are
  skipped; those in skills/.hub/lock.json are marked as installed from the hub. Text files beside
  SKILL.md come along; scripts and other code never do.
- config.yaml mcp_servers (a small YAML reader for that block: no YAML package is needed). Secret
  values (env, headers) are never read into the bundle, only their names.
- cron/jobs.json: scheduled prompts become "routines" (Shiel routine suggestions, waiting for OK and
  switched off). Hermes's schedule maps to Shiel's (shiel/chat/routines.py): cron `M H * * *` daily,
  `M H * * 1-5` / `d,d` weekly, `M H D * *` monthly, `M */N * * *` hourly; an interval of whole hours
  (1440 minutes: daily at next_run_at's time); a future `once`; an older plain-string schedule read as
  cron, `every Nh` or an ISO time. Anything else gets schedule None and a note asking for a time.
  repeat.times - repeat.completed becomes ends.after. The zone is the job's `timezone`, else
  config.yaml's `timezone`, else left to the importing page. deliver, origin, skills, model,
  provider, base_url, enabled_toolsets and reasoning_effort are dropped with a warning per job. Jobs
  with a script, workdir or no_agent run code and are listed as not brought over, as are finished ones.
  Routine ids are the job id (prefixed "<profile>:" in a named profile).
- quick_commands, plugins/ and SOUL.md are listed as not brought over.
"""
import hashlib
import json
import os
import re
import tempfile
import time

from shiel.chat import routines
from shiel.importers.importer import ImportProblem, clip, columns, ms, open_sqlite, tables

SOURCE = "hermes"
LABEL = "Hermes Agent"
MAX_IMAGE = 25 * 1024 * 1024          # one inline image; the importer refuses larger files anyway
MAX_IMAGES_TOTAL = 256 * 1024 * 1024  # all inline images of one read
JSON_PREFIX = "\x00json:"          # hermes-agent persistence: list/dict content is stored with this prefix
ENTRY_DELIMITER = "\n§\n"
TEXT_EXT = {".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".tsv", ".xml", ".html", ".css", ".toml", ".ini",
            ".cfg", ".rst", ".tex", ".svg"}
CODE_EXT = {".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php", ".ps1", ".bat",
            ".cmd", ".exe", ".so", ".dylib", ".dll", ".go", ".rs", ".c", ".cpp", ".java", ".jar", ".lua", ".r"}
SKIP_DIRS = {"hermes-agent", "node_modules", ".git", "venv", ".venv", "bin", "node", "checkpoints", "backups",
             "state-snapshots", "sessions", "logs", "cache", ".worktrees", ".hermes-runtime", "webapp",
             "quarantine", "index-cache", "__pycache__"}
_WANT = re.compile(r"(^|/)(state\.db(-wal|-shm)?|[^/]*\.jsonl|memories/(MEMORY|USER)\.md|config\.yaml|SOUL\.md"
                   r"|cron/jobs\.json|skills/.+|plugins/[^/]+(/plugin\.ya?ml)?)$")


def _n(count, one, many=None):
    return f"{count} {one if count == 1 else (many or one + 's')}"


def wanted(rel):
    parts = rel.split("/")
    return bool(_WANT.search(rel)) and not any(p in SKIP_DIRS for p in parts[:-1])


def prune(rel_dir):
    return rel_dir.rsplit("/", 1)[-1] in SKIP_DIRS


def _is_home(d):
    return any(os.path.exists(os.path.join(d, x)) for x in ("state.db", "config.yaml", "memories", "skills"))


def _homes(root):
    """[(profile name or None for the main home, path)]. The main home is the shallowest folder that
    looks like one (an archive may wrap it in a folder or two)."""
    main = None
    for d, dirs, _ in os.walk(root):
        depth = os.path.relpath(d, root).count(os.sep) if d != root else 0
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and x != "profiles") if depth < 3 else []
        if _is_home(d):
            main = d
            break
    if main is None and os.path.isdir(os.path.join(root, "profiles")):
        main = root
    out = [(None, main)] if main else []
    pdir = os.path.join(main or root, "profiles")
    if os.path.isdir(pdir):
        for name in sorted(os.listdir(pdir)):
            p = os.path.join(pdir, name)
            if not name.startswith(".") and os.path.isdir(p) and _is_home(p):
                out.append((name, p))
    return out


# ------------------------------------------------------------------ messages
def _content(c):
    """(text, attachments [(name, mime, bytes)], notes) from a stored content value."""
    if isinstance(c, str) and c.startswith(JSON_PREFIX):
        try:
            c = json.loads(c[len(JSON_PREFIX):])
        except ValueError:
            c = c[len(JSON_PREFIX):]
    if isinstance(c, str) or c is None:
        return c or "", [], []
    parts = c if isinstance(c, list) else [c]
    text, atts, notes = [], [], []
    import base64
    for p in parts:
        if isinstance(p, str):
            text.append(p)
        elif isinstance(p, dict):
            t = p.get("type")
            if t in ("text", "input_text", "output_text"):
                text.append(str(p.get("text") or ""))
            elif t in ("image_url", "input_image", "image"):
                url = p.get("image_url")
                url = url.get("url") if isinstance(url, dict) else url or p.get("url") or ""
                m = re.match(r"^data:([\w/+.-]+);base64,(.+)$", str(url), re.S)
                if m:
                    if len(m.group(2)) * 3 // 4 > MAX_IMAGE:   # don't decode what the writer would refuse anyway
                        notes.append("[an image that couldn't be brought over]")
                        continue
                    try:
                        atts.append((f"image-{len(atts) + 1}.{m.group(1).split('/')[-1][:5]}", m.group(1),
                                     base64.b64decode(m.group(2), validate=False)))
                        continue
                    except ValueError:
                        pass
                notes.append("[an image that couldn't be brought over]")
            else:
                notes.append(f"[{clip(str(t or 'attachment'), 40)} not brought over]")
    return "\n".join(x for x in text if x), atts, notes


def _json(v, default=None):
    if isinstance(v, (list, dict)):
        return v
    if isinstance(v, str) and v.strip():
        try:
            return json.loads(v)
        except ValueError:
            return default
    return default


def _tool_ok(text):
    t = (text or "").lstrip()[:400]
    if re.match(r"^(error|traceback|exception)\b", t, re.I):
        return False
    j = _json(text) if t.startswith("{") else None
    if isinstance(j, dict) and (j.get("success") is False or (j.get("error") and not j.get("result"))):
        return False
    return True


class _Turns:
    """Folds Hermes rows (user / assistant with tool_calls / tool results) into bundle messages: one
    assistant message per stretch of assistant and tool rows, its tool calls as steps."""

    def __init__(self, bundle, cid):
        self.b, self.cid, self.out, self.asst = bundle, cid, [], None

    def _attach(self, atts):
        """Writes each image to a scratch file and refers to it by path, so decoded bytes never pile up in
        memory. Returns (keys, dropped): dropped counts images left out once the total passes MAX_IMAGES_TOTAL."""
        keys, dropped = [], 0
        st = self.b.setdefault("_hermes", {})
        for name, mime, data in atts:
            key = "sha256:" + hashlib.sha256(data).hexdigest()
            if key not in self.b["attachments"]:
                if st.get("bytes", 0) + len(data) > MAX_IMAGES_TOTAL:
                    dropped += 1
                    if not st.get("warned"):
                        st["warned"] = True
                        self.b["warnings"].append("Some pictures in the chats were left out to keep the import small.")
                    continue
                if "dir" not in st:
                    st["dir"] = tempfile.mkdtemp(prefix="hermes-images-")
                path = os.path.join(st["dir"], key.split(":")[1])
                with open(path, "wb") as f:
                    f.write(data)
                st["bytes"] = st.get("bytes", 0) + len(data)
                self.b["attachments"][key] = {"name": name, "mime": mime, "path": path}
            keys.append(key)
        return keys, dropped

    def add(self, r):
        role = r.get("role")
        text, atts, notes = _content(r.get("content"))
        at = ms(r.get("timestamp"))
        if role == "user":
            self.asst = None
            m = {"id": str(r.get("id")), "role": "user", "text": "\n".join([text] + notes).strip(), "at": at}
            keys, dropped = self._attach(atts)
            if dropped:
                m["text"] = "\n".join([m["text"]] + ["[an image that couldn't be brought over]"] * dropped).strip()
            if keys:
                m["files"] = keys
            self.out.append(m)
        elif role == "assistant":
            if self.asst is None:
                self.asst = {"id": str(r.get("id")), "role": "assistant", "content": "", "reasoning": "", "steps": [],
                             "at": at}
                self.out.append(self.asst)
            a = self.asst
            body = "\n".join([text] + notes).strip()
            if body:
                a["content"] = (a["content"] + "\n\n" + body) if a["content"] else body
            why = r.get("reasoning") or r.get("reasoning_content")
            if isinstance(why, str) and why.strip():
                a["reasoning"] = (a["reasoning"] + "\n\n" + why.strip()) if a["reasoning"] else why.strip()
            for k, tc in enumerate(_json(r.get("tool_calls"), []) or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                args = fn.get("arguments")
                args = _json(args, args) if isinstance(args, str) else args
                a["steps"].append({"id": str(tc.get("id") or f"{r.get('id')}:{k}"), "name": str(fn.get("name") or "tool"),
                                   "args": args if isinstance(args, (dict, str)) else None})
        elif role == "tool":
            if self.asst is None:   # a result with no call before it (a trimmed transcript)
                self.asst = {"id": str(r.get("id")), "role": "assistant", "content": "", "reasoning": "", "steps": [],
                             "at": at}
                self.out.append(self.asst)
            out = "\n".join([text] + notes)
            st = next((s for s in self.asst["steps"] if s["id"] == str(r.get("tool_call_id")) and "output" not in s), None)
            if st is None:
                st = {"id": str(r.get("tool_call_id") or r.get("id")), "name": str(r.get("tool_name") or "tool")}
                self.asst["steps"].append(st)
            st["output"] = clip(out, 4000)
            st["ok"] = _tool_ok(out)


def _fold(bundle, cid, rows):
    t = _Turns(bundle, cid)
    for r in rows:
        t.add(r)
    for m in t.out:
        if m["role"] == "assistant" and not m["steps"]:
            del m["steps"]
    return t.out


def _session_messages(bundle, cid, rows, stats):
    """Bundle messages for the rows of a (merged) session: shown rows in order; runs of undone rows
    (active=0, compacted=0) become earlier versions of the turn that replaced them."""
    shown, pending_runs, cur_run = [], [], []
    for r in rows:
        if r.get("_compressed_summary") in (1, True, "1"):
            continue
        if r.get("role") not in ("user", "assistant", "tool"):
            stats["system"] += 1
            continue
        if str(r.get("display_kind") or "") == "hidden":
            continue
        active = r.get("active")
        visible = active is None or active in (1, True, "1") or r.get("compacted") in (1, True, "1")
        if visible:
            if cur_run:
                pending_runs.append((len(shown), cur_run))
                cur_run = []
            shown.append(r)
        else:
            cur_run.append(r)
    if cur_run:
        pending_runs.append((len(shown), cur_run))
    msgs = _fold(bundle, cid, shown)
    # map row index -> message index (first message folded from a row at or after it)
    first_row_ids = {}
    for i, r in enumerate(shown):
        first_row_ids.setdefault(str(r.get("id")), i)
    idx_of = {}
    for k, m in enumerate(msgs):
        idx_of.setdefault(first_row_ids.get(m["id"], -1), k)
    for at_row, run in pending_runs:
        old = _fold(bundle, cid, run)
        if not old:
            continue
        nxt = next((idx_of[i] for i in range(at_row, len(shown)) if i in idx_of), None)
        target = msgs[nxt] if nxt is not None else None
        if target and old[0]["role"] == "user" and target["role"] == "user":
            target.setdefault("alts", []).append({"text": old[0]["text"], "at": old[0].get("at"),
                                                  "files": old[0].get("files") or [], "tail": old[1:]})
        elif target and old[0]["role"] == "assistant" and target["role"] == "assistant":
            for o in old:
                if o["role"] == "assistant":
                    target.setdefault("alts", []).append({k: o.get(k) for k in ("content", "reasoning", "steps", "at")
                                                          if o.get(k)})
        else:
            stats["undone_tail"] += len(old)
    return msgs


# ------------------------------------------------------------------ sessions
def _mc(s):
    return _json(s.get("model_config"), {}) or {}


def _kind(s):
    """chain | branch | helper for a session with a parent; root otherwise."""
    if not s.get("parent_session_id"):
        return "root"
    mc = _mc(s)
    if mc.get("_branched_from"):
        return "branch"
    if mc.get("_delegate_from") or str(s.get("source") or "") == "tool":
        return "helper"
    if mc.get("_reset_from"):
        return "root"
    return "chain"


def _chats(bundle, sessions, rows_of, profile, stats, limits):
    """sessions: {id: session dict}; rows_of(id) -> rows in order. Adds chats to the bundle."""
    by_parent = {}
    for s in sessions.values():
        if s.get("parent_session_id"):
            by_parent.setdefault(s["parent_session_id"], []).append(s)
    continues = set()
    for s in sessions.values():
        p = sessions.get(s.get("parent_session_id"))
        if p and str(p.get("end_reason") or "") == "compression" and _kind(s) == "chain":
            continues.add(s["id"])
    for s in sorted(sessions.values(), key=lambda x: ms(x.get("started_at")) or 0):
        if s["id"] in continues:
            continue
        kind = _kind(s)
        if kind == "helper":
            stats["helpers"] += 1
            continue
        if s.get("hidden") in (1, True):
            stats["hidden"] += 1
            continue
        chain, cur, seen = [s], s, {s["id"]}
        while str(cur.get("end_reason") or "") == "compression":
            kids = sorted((k for k in by_parent.get(cur["id"], []) if k["id"] in continues and k["id"] not in seen),
                          key=lambda x: ms(x.get("started_at")) or 0)
            if not kids:
                break
            cur = kids[0]
            seen.add(cur["id"])
            chain.append(cur)
        rows, seen_uids, recent = [], set(), []
        for seg_i, seg in enumerate(chain):
            for r in rows_of(seg["id"]):
                uid = r.get("message_uid")
                if uid and uid in seen_uids:
                    continue
                key = (r.get("role"), str(r.get("content"))[:2000], r.get("tool_call_id"))
                if seg_i and key in recent:   # a compressed continuation repeats the tail it kept
                    continue
                if uid:
                    seen_uids.add(uid)
                rows.append(r)
            recent = {(r.get("role"), str(r.get("content"))[:2000], r.get("tool_call_id")) for r in rows[-60:]}
        if len(rows) > limits.get("max_messages", 20000) * 3:
            rows = rows[-limits.get("max_messages", 20000) * 3:]
            bundle["warnings"].append("A very long Hermes session was shortened to its latest messages.")
        msgs = _session_messages(bundle, s["id"], rows, stats)
        if not any(m["role"] in ("user", "assistant") for m in msgs):
            stats["empty"] += 1
            continue
        first_user = next((m.get("text") for m in msgs if m["role"] == "user" and m.get("text")), "")
        title = chain[-1].get("title") or s.get("title") or s.get("display_name") or \
            clip(re.sub(r"\s+", " ", first_user).strip(), 60) or "Hermes chat"
        ats = [m.get("at") for m in msgs if m.get("at")]
        c = {"id": s["id"], "ids": [x["id"] for x in chain], "title": str(title), "profile": profile,
             "created": ms(s.get("started_at")) or (min(ats) if ats else None),
             "updated": max(ats) if ats else ms(chain[-1].get("ended_at") or chain[-1].get("last_activity_at")),
             "pinned": any(x.get("pinned") in (1, True) for x in chain),
             "archived": any(x.get("archived") in (1, True) for x in chain),
             "model": chain[-1].get("model"), "messages": msgs}
        if kind == "branch":
            c["branch_of"] = s.get("parent_session_id")
            c["title"] = f"{c['title']} (branch)" if "(branch)" not in c["title"] else c["title"]
        bundle["chats"].append(c)


def _read_db(bundle, path, profile, stats, limits):
    con = open_sqlite(path)
    try:
        have = tables(con)
        if "sessions" not in have or "messages" not in have:
            bundle["warnings"].append("A state.db without Hermes sessions was skipped.")
            return
        scols, mcols = columns(con, "sessions"), columns(con, "messages")
        if not {"id"} <= scols or not {"session_id", "role"} <= mcols:
            bundle["warnings"].append("A state.db with an unfamiliar layout was skipped.")
            return
        want_s = [c for c in ("id", "source", "parent_session_id", "model", "model_config", "started_at", "ended_at",
                              "end_reason", "title", "display_name", "pinned", "archived", "hidden",
                              "last_activity_at") if c in scols]
        sessions = {r["id"]: dict(r) for r in con.execute(f"SELECT {', '.join(want_s)} FROM sessions")}
        want_m = [c for c in ("id", "role", "content", "tool_call_id", "tool_calls", "tool_name", "timestamp",
                              "reasoning", "reasoning_content", "active", "compacted", "_compressed_summary",
                              "display_kind", "message_uid") if c in mcols]
        order = ", ".join(c for c in ("timestamp", "id") if c in mcols) or "rowid"

        def rows_of(sid):
            return [dict(r) for r in con.execute(f"SELECT {', '.join(want_m)} FROM messages WHERE session_id=? "
                                                 f"ORDER BY {order}", (sid,))]
        _chats(bundle, sessions, rows_of, profile, stats, limits)
    finally:
        con.close()


def _read_jsonl(bundle, path, profile, stats, limits):
    sessions, msgs = {}, {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                s = json.loads(line)
            except ValueError:
                bundle["warnings"].append(f"Line {n + 1} of {os.path.basename(path)} couldn't be read and was skipped.")
                continue
            if not isinstance(s, dict) or not isinstance(s.get("messages"), list) or not s.get("id"):
                continue
            sid = str(s["id"])
            sessions[sid] = {k: v for k, v in s.items() if k != "messages"}
            sessions[sid]["id"] = sid
            rows = [m for m in s["messages"] if isinstance(m, dict)]
            for k, m in enumerate(rows):
                m.setdefault("id", f"{sid}:{k}")
                if m.get("_compressed_summary") is True:
                    m["_compressed_summary"] = 1
            msgs[sid] = sorted(rows, key=lambda m: (ms(m.get("timestamp")) or 0, m.get("id") or 0))
    if not sessions:
        return False
    _chats(bundle, sessions, lambda sid: msgs.get(sid, []), profile, stats, limits)
    return True


# ------------------------------------------------------------------ memories, skills, config
def _read_memories(bundle, home, profile):
    for fname in ("USER.md", "MEMORY.md"):
        p = os.path.join(home, "memories", fname)
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read(2 * 1024 * 1024)
        for entry in text.replace("\r\n", "\n").split(ENTRY_DELIMITER):
            entry = entry.strip()
            if entry:
                bundle["memories"].append({"id": f"{profile or 'default'}:{fname}:{hashlib.sha256(entry.encode()).hexdigest()[:16]}",
                                           "text": entry, "profile": profile or "default", "file": fname})


def _front(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text, re.S)
    fields = {}
    if m:
        for line in m.group(1).splitlines():
            mm = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
            if mm:
                fields[mm.group(1).lower()] = mm.group(2).strip().strip("'\"")
    return fields


def _read_skills(bundle, home, profile):
    sdir = os.path.join(home, "skills")
    if not os.path.isdir(sdir):
        return
    bundled = set()
    try:
        with open(os.path.join(sdir, ".bundled_manifest"), encoding="utf-8", errors="replace") as f:
            bundled = {ln.split(":", 1)[0].strip() for ln in f if ln.strip()}
    except OSError:
        pass
    hub = {}
    try:
        with open(os.path.join(sdir, ".hub", "lock.json"), encoding="utf-8") as f:
            hub = (json.load(f) or {}).get("installed") or {}
    except (OSError, ValueError, AttributeError):
        pass
    skipped_builtin, code_files = 0, []
    for d, dirs, names in os.walk(sdir):
        rel_d = os.path.relpath(d, sdir).replace(os.sep, "/")
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS)
        if "SKILL.md" not in names:
            continue
        dirs[:] = []   # a skill's own folders are its files
        with open(os.path.join(d, "SKILL.md"), encoding="utf-8", errors="replace") as f:
            body = f.read(200000)
        fields = _front(body)
        name = fields.get("name") or os.path.basename(d)
        if name in bundled or os.path.basename(d) in bundled:
            skipped_builtin += 1
            continue
        files = {}
        for fd, _, fnames in os.walk(d):
            for fn in sorted(fnames):
                full = os.path.join(fd, fn)
                rel = os.path.relpath(full, d).replace(os.sep, "/")
                if rel == "SKILL.md" or os.path.islink(full):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext in TEXT_EXT and os.path.getsize(full) <= 200 * 1024:
                    try:
                        with open(full, encoding="utf-8") as f:
                            files[rel] = f.read()
                        continue
                    except (UnicodeDecodeError, OSError):
                        pass
                code_files.append(f"{name}/{rel}")
        k = {"id": f"{profile or 'default'}:{rel_d}", "name": name, "description": fields.get("description") or "",
             "body": body, "files": files, "profile": profile or "default"}
        h = hub.get(name) or hub.get(os.path.basename(d))
        if isinstance(h, dict):
            k["hub"] = {"source": clip(h.get("source") or "", 80), "identifier": clip(h.get("identifier") or "", 200)}
        bundle["skills"].append(k)
    if skipped_builtin:
        bundle["skipped"].append({"kind": "skill", "name": _n(skipped_builtin, "built-in Hermes skill"),
                                  "reason": "They come with Hermes itself; Shiel has its own.", "count": skipped_builtin})
    if code_files:
        bundle["skipped"].append({"kind": "skill", "name": _n(len(code_files), "script or code file") + " in skills "
                                  f"({', '.join(code_files[:3])}{'…' if len(code_files) > 3 else ''})",
                                  "reason": "Shiel never imports executable code from another app. The skills' instructions "
                                            "were imported; scripts they call won't run.", "count": len(code_files)})


def _yaml_scalar(v):
    v = v.strip()
    if not v or v in ("~", "null", "Null", "NULL"):
        return None
    if v[0] in "\"'" and v[-1:] == v[0] and len(v) >= 2:
        return v[1:-1].replace('\\"', '"') if v[0] == '"' else v[1:-1].replace("''", "'")
    if v in ("true", "True", "yes", "on"):
        return True
    if v in ("false", "False", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if v.startswith("[") and v.endswith("]"):
        items, buf, q = [], "", None
        for ch in v[1:-1]:
            if q:
                buf += ch
                q = None if ch == q else q
            elif ch in "\"'":
                q, buf = ch, buf + ch
            elif ch == ",":
                items.append(buf)
                buf = ""
            else:
                buf += ch
        if buf.strip():
            items.append(buf)
        return [_yaml_scalar(x) for x in items]
    if v.startswith("{") and v.endswith("}"):
        out = {}
        for part in v[1:-1].split(","):
            if ":" in part:
                k, val = part.split(":", 1)
                out[k.strip().strip("'\"")] = _yaml_scalar(val)
        return out
    return v


def _strip_comment(line):
    q = None
    for i, ch in enumerate(line):
        if q:
            q = None if ch == q else q
        elif ch in "\"'":
            q = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def parse_yaml_block(lines):
    """A small, safe reader for the block-style YAML in a config section: nested mappings, lists of
    scalars or mappings, quoted strings, flow [..] and {..}. Anchors, tags and multi-line scalars are
    read as plain text. Returns dict/list/scalar."""
    toks = []
    for raw in lines:
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raw = raw.replace("\t", "  ")
        s = _strip_comment(raw)
        if s.strip():
            toks.append((len(s) - len(s.lstrip()), s.strip()))

    def block(i, ind):
        if i >= len(toks):
            return None, i
        if toks[i][1].startswith("- ") or toks[i][1] == "-":
            out = []
            while i < len(toks) and toks[i][0] == ind and (toks[i][1].startswith("- ") or toks[i][1] == "-"):
                rest = toks[i][1][1:].strip()
                if not rest:
                    val, i = block(i + 1, toks[i + 1][0]) if i + 1 < len(toks) and toks[i + 1][0] > ind else (None, i + 1)
                    out.append(val)
                elif re.match(r"^[^\[{\"'][^:]*:(\s|$)", rest):
                    # "- key: v" starts a mapping whose other keys sit at the dash's indent + 2
                    sub = [(ind + 2, rest)]
                    j = i + 1
                    while j < len(toks) and toks[j][0] > ind:
                        sub.append(toks[j])
                        j += 1
                    saved = toks[:]
                    toks[i:j] = sub
                    val, _ = block(i, ind + 2)
                    toks[:] = saved
                    out.append(val)
                    i = j
                else:
                    out.append(_yaml_scalar(rest))
                    i += 1
            return out, i
        out = {}
        while i < len(toks) and toks[i][0] == ind:
            m = re.match(r"^(\"[^\"]*\"|'[^']*'|[^:]+?):(?:\s+(.*))?$", toks[i][1])
            if not m:
                i += 1
                continue
            key = m.group(1).strip().strip("\"'")
            val = (m.group(2) or "").strip()
            if val in ("|", ">", "|-", ">-"):
                j, buf = i + 1, []
                while j < len(toks) and toks[j][0] > ind:
                    buf.append(toks[j][1])
                    j += 1
                out[key] = "\n".join(buf)
                i = j
            elif val:
                out[key] = _yaml_scalar(val)
                i += 1
            elif i + 1 < len(toks) and toks[i + 1][0] > ind:
                out[key], i = block(i + 1, toks[i + 1][0])
            elif i + 1 < len(toks) and toks[i + 1][0] == ind and toks[i + 1][1].startswith("- "):
                out[key], i = block(i + 1, ind)
            else:
                out[key] = None
                i += 1
        return out, i
    if not toks:
        return None
    val, _ = block(0, toks[0][0])
    return val


def yaml_section(text, key):
    """The value of a top-level key of a YAML file (parse_yaml_block on just its lines)."""
    lines = text.replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        m = re.match(rf"^{re.escape(key)}:(.*)$", line)
        if not m:
            continue
        inline = _strip_comment(m.group(1)).strip()
        if inline:
            return _yaml_scalar(inline)
        body = []
        for nxt in lines[i + 1:]:
            if nxt.strip() and not nxt[:1].isspace() and not nxt.startswith("#") and not nxt.startswith("- "):
                break
            body.append(nxt)
        return parse_yaml_block(body)
    return None


def _read_config(bundle, home, profile):
    p = os.path.join(home, "config.yaml")
    if not os.path.isfile(p):
        return
    with open(p, encoding="utf-8", errors="replace") as f:
        text = f.read(1024 * 1024)
    try:
        servers = yaml_section(text, "mcp_servers")
    except (RecursionError, IndexError, ValueError):
        servers = None
        bundle["warnings"].append("The MCP servers in config.yaml couldn't be read; add them in Connectors yourself.")
    for name, conf in (servers or {}).items() if isinstance(servers, dict) else []:
        if not isinstance(conf, dict):
            continue
        s = {"id": f"{profile or 'default'}:{name}", "name": str(name), "profile": profile or "default"}
        if conf.get("url"):
            s["url"] = str(conf["url"])
            t = str(conf.get("transport") or "").lower()
            s["transport"] = "sse" if t == "sse" or s["url"].rstrip("/").endswith("/sse") else "http"
            s["needs"] = sorted(str(k) for k in (conf.get("headers") or {}) if isinstance(conf.get("headers"), dict))
            s["oauth"] = str(conf.get("auth") or "").lower() == "oauth"
        elif conf.get("command"):
            s["command"] = str(conf["command"])
            args = conf.get("args")
            s["args"] = [str(a) for a in args] if isinstance(args, list) else ([str(args)] if args else [])
            s["transport"] = "stdio"
            s["needs"] = sorted(str(k) for k in (conf.get("env") or {}) if isinstance(conf.get("env"), dict))
        else:
            continue
        if conf.get("enabled") is False:
            s["off_in_source"] = True
        bundle["servers"].append(s)
    qc = yaml_section(text, "quick_commands")
    if isinstance(qc, dict) and qc:
        bundle["skipped"].append({"kind": "command", "name": _n(len(qc), "quick command") + f" ({', '.join(list(qc)[:3])})",
                                  "reason": "Quick commands run shell snippets on the computer. Shiel never imports "
                                            "executable code from another app.", "count": len(qc)})


# ------------------------------------------------------------------ scheduled jobs -> routines
MAX_JOBS = 100                      # per Hermes home
_DOW = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_CRON_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")   # cron 0 and 7 are Sunday
_EVERY = re.compile(r"^every\s+(\d+)\s*(m|mins?|minutes?|h|hrs?|hours?|d|days?)$", re.I)
_DROPPED = (("skills", "The skills it loaded in Hermes aren't attached; routines use Shiel's own."),
            ("model", "It used a model chosen in Hermes; Shiel answers with its own."),
            ("enabled_toolsets", "The tools it was limited to in Hermes aren't kept; Shiel picks a routine's tools."),
            ("reasoning_effort", "Its reasoning setting isn't kept; it answers in Balanced mode."))


def _cron_jobs(data):
    """The job list from cron/jobs.json: {"jobs": [...]}, a bare list, or a map of id -> job."""
    if isinstance(data, dict) and isinstance(data.get("jobs"), (list, dict)):
        data = data["jobs"]
    if isinstance(data, dict):
        return [dict(v, id=v.get("id") or k) for k, v in data.items() if isinstance(v, dict)]
    return [j for j in data if isinstance(j, dict)] if isinstance(data, list) else []


def _cron_field(v, lo, hi):
    return int(v) if re.fullmatch(r"\d{1,2}", v) and lo <= int(v) <= hi else None


def _cron_days(field):
    """"1-5", "mon,wed", "0,6", "MON-FRI" -> ["mon", ...] (Shiel's names), or None."""
    out = set()
    for part in field.lower().split(","):
        ends = part.split("-")
        if len(ends) > 2:
            return None
        nums = []
        for e in ends:
            n = _DOW.get(e[:3]) if e[:1].isalpha() else _cron_field(e, 0, 7)
            if n is None:
                return None
            nums.append(n % 7)
        a, b = nums[0], nums[-1]
        if len(nums) == 2 and b == 0 and a > 0:   # "1-7", "mon-sun": up to Sunday
            b = 7
        if b < a:
            return None
        out.update(_CRON_DAYS[n % 7] for n in range(a, b + 1))
    return out or None


def _from_cron(expr):
    """A 5-field cron expression -> a Shiel schedule, or None for a shape Shiel doesn't have."""
    f = str(expr or "").split()
    if len(f) != 5:
        return None
    mi, hr, dom, mon, dow = f
    m = _cron_field(mi, 0, 59)
    if m is None or mon != "*":
        return None
    hm = re.fullmatch(r"(\*|0)/(\d{1,2})|\*", hr)
    if hm and dom == "*" and dow == "*":       # 0 */N * * *  (and M */N, M *)
        n = int(hm.group(2)) if hm.group(2) else 1
        if not 1 <= n <= 24:
            return None
        s = {"repeat": "hourly", "every": n}
        if m:
            s["from"] = f"00:{m:02d}"
        return s
    h = _cron_field(hr, 0, 23)
    if h is None:
        return None
    at = f"{h:02d}:{m:02d}"
    if dom == "*" and dow == "*":
        return {"repeat": "daily", "time": at}
    if dom == "*":
        days = _cron_days(dow)
        if not days:
            return None
        if len(days) == 7:
            return {"repeat": "daily", "time": at}
        return {"repeat": "weekly", "days": [d for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun") if d in days],
                "time": at, "every": 1}
    if dow == "*":
        d = _cron_field(dom, 1, 31)
        return {"repeat": "monthly", "day": d, "time": at} if d else None
    return None


def _iso(s):
    """An ISO date-time -> (aware or naive datetime, epoch seconds), or (None, None)."""
    from datetime import datetime
    s = str(s or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}", s):
        return None, None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    return dt, dt.timestamp()   # naive: read as this computer's time, like Hermes does


def _from_interval(minutes, next_run):
    """Minutes between runs -> hourly / daily, lined up with Hermes's next run when it's known."""
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return None
    if minutes <= 0 or minutes % 60 or minutes > 1440:
        return None
    nxt, _ = _iso(next_run)
    if minutes == 1440:
        return {"repeat": "daily", "time": f"{nxt.hour:02d}:{nxt.minute:02d}"} if nxt else None
    n = minutes // 60
    s = {"repeat": "hourly", "every": n}
    if nxt and (nxt.hour % n or nxt.minute):
        s["from"] = f"{nxt.hour % n:02d}:{nxt.minute:02d}"
    return s


def _from_once(run_at, now):
    dt, ts = _iso(run_at)
    if dt is None or ts <= now:
        return None
    return {"repeat": "once", "date": dt.date().isoformat(), "time": f"{dt.hour:02d}:{dt.minute:02d}"}


def _job_schedule(j, now):
    """(Shiel schedule | None, how Hermes showed it) for a job's schedule (structured, or the older
    plain string)."""
    s = j.get("schedule")
    if isinstance(s, dict):
        kind = str(s.get("kind") or "").lower()
        shown = s.get("display") or j.get("schedule_display") or s.get("expr") or s.get("run_at") or \
            (f"every {s.get('minutes')}m" if s.get("minutes") else kind)
        if kind == "cron":
            return _from_cron(s.get("expr")), shown
        if kind == "interval":
            return _from_interval(s.get("minutes"), j.get("next_run_at")), shown
        if kind == "once":
            return _from_once(s.get("run_at") or j.get("next_run_at"), now), shown
        return None, shown
    shown = str(s or j.get("schedule_display") or "").strip()
    if not shown:
        return None, ""
    if len(shown.split()) == 5:
        return _from_cron(shown), shown
    m = _EVERY.match(shown)
    if m:
        unit = m.group(2)[0].lower()
        return _from_interval(int(m.group(1)) * {"m": 1, "h": 60, "d": 1440}[unit], j.get("next_run_at")), shown
    return _from_once(shown, now), shown


def _job_warnings(j):
    out = []
    deliver = j.get("deliver")
    if deliver or j.get("origin"):
        # only the platform's name: "telegram:123456789" -> "telegram" (never a chat id)
        where = deliver.split(":", 1)[0].strip().lower() if isinstance(deliver, str) else ""
        origin = j.get("origin") if isinstance(j.get("origin"), dict) else {}
        if where in ("", "origin"):
            where = str(origin.get("platform") or "").strip().lower()
        if where == "local":
            out.append("Hermes kept its results in files; Shiel puts each run in the routine's own chat and sends "
                       "it to this account's devices.")
        else:
            out.append(f"Hermes delivered its results{f' to {clip(where, 30)}' if where else ''}; Shiel sends them "
                       "to this account's devices instead.")
    for key, msg in _DROPPED:
        if j.get(key) or (key == "skills" and j.get("skill")) or \
                (key == "model" and (j.get("provider") or j.get("base_url"))):
            out.append(msg)
    return out


def _read_cron(bundle, home, profile, tz=None):
    """cron/jobs.json: scheduled prompts become routines (suggestions waiting for OK, switched off);
    jobs that run a script or command, and finished ones, are listed as not brought over."""
    p = os.path.join(home, "cron", "jobs.json")
    if not os.path.isfile(p):
        return
    where = f" (profile {profile})" if profile else ""
    try:
        with open(p, encoding="utf-8") as f:
            jobs = _cron_jobs(json.load(f))
    except (OSError, ValueError):
        bundle["warnings"].append(f"The scheduled jobs in cron/jobs.json{where} couldn't be read.")
        return
    if len(jobs) > MAX_JOBS:
        bundle["warnings"].append(f"Only the first {MAX_JOBS} of {len(jobs)} scheduled jobs{where} were read.")
    now = time.time()
    for j in jobs[:MAX_JOBS]:
        prompt = str(j.get("prompt") or "").strip()
        name = str(j.get("name") or "").strip()
        label = clip(re.sub(r"\s+", " ", name or prompt or str(j.get("id") or "") or "A scheduled job"), 120) + where
        rep = j.get("repeat")
        times, completed = (rep.get("times"), rep.get("completed")) if isinstance(rep, dict) else (rep, 0)
        times = times if isinstance(times, int) and not isinstance(times, bool) and times > 0 else None
        completed = completed if isinstance(completed, int) and not isinstance(completed, bool) else 0
        if j.get("script") or j.get("workdir") or j.get("no_agent") is True:
            bundle["skipped"].append({"kind": "scheduled", "name": label,
                                      "reason": "It runs a script or command on the computer. Shiel never imports "
                                                "executable code from another app."})
            continue
        if str(j.get("state") or "").lower() == "completed" or (times is not None and completed >= times):
            bundle["skipped"].append({"kind": "scheduled", "name": label, "reason": "It had finished in Hermes."})
            continue
        if not prompt:
            bundle["skipped"].append({"kind": "scheduled", "name": label, "reason": "It has no prompt to run."})
            continue
        sched, shown = _job_schedule(j, now)
        if sched and times is not None and sched["repeat"] != "once":
            sched["ends"] = {"after": min(times - completed, 1000)}
        if sched:
            sched, _ = routines.validate(sched, "routine")
        sid = str(j.get("id") or hashlib.sha256(f"{name}\0{prompt}".encode()).hexdigest()[:12])
        r = {"id": f"{profile}:{sid}" if profile else sid, "name": name or clip(re.sub(r"\s+", " ", prompt), 60),
             "prompt": prompt, "schedule": sched, "enabled_in_source": j.get("enabled") is not False
             and str(j.get("state") or "").lower() != "paused", "profile": profile or "default",
             "warnings": _job_warnings(j)}
        if not sched:
            r["note"] = (f"Hermes ran this on a schedule Shiel doesn't have (`{clip(str(shown), 60)}`). Choose a time"
                         if shown else "Hermes had no time for this. Choose a time")
        zone = j.get("timezone") or tz
        if isinstance(zone, str) and routines.valid_zone(zone):
            r["tz"] = zone
        bundle["routines"].append(r)


def _config_tz(home):
    """config.yaml's top-level `timezone` (an IANA name Hermes runs its schedules in), or None."""
    p = os.path.join(home, "config.yaml")
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            v = yaml_section(f.read(1024 * 1024), "timezone")
    except (OSError, RecursionError, IndexError, ValueError):
        return None
    return v.strip() if isinstance(v, str) and v.strip() else None


def _read_other(bundle, home, profile):
    where = f" (profile {profile})" if profile else ""
    _read_cron(bundle, home, profile, _config_tz(home))
    pd = os.path.join(home, "plugins")
    plugs = sorted(x for x in os.listdir(pd) if not x.startswith(".")) if os.path.isdir(pd) else []
    if plugs:
        bundle["skipped"].append({"kind": "plugin", "name": _n(len(plugs), "plugin") + f" ({', '.join(plugs[:3])}){where}",
                                  "reason": "Plugins are executable code. Shiel never imports code from another app; look "
                                            "for a matching app in Connectors.", "count": len(plugs)})
    soul = os.path.join(home, "SOUL.md")
    if os.path.isfile(soul) and os.path.getsize(soul) > 0:
        bundle["skipped"].append({"kind": "profile", "name": f"Personality (SOUL.md){where}",
                                  "reason": "Shiel doesn't take instructions from imported files. Copy what you want "
                                            "into the profile's instructions in Settings yourself."})


def read(root, limits=None):
    limits = limits or {}
    scratch = os.path.join(root, ".shiel-images") if os.path.isdir(root) else None
    bundle = {"source": SOURCE, "label": LABEL, "users": [], "profiles": [], "chats": [], "memories": [],
              "skills": [], "commands": [], "servers": [], "routines": [], "attachments": {}, "skipped": [],
              "warnings": []}
    if scratch:   # inside the import's own folder, so it is deleted with the job
        os.makedirs(scratch, exist_ok=True)
        bundle["_hermes"] = {"dir": scratch}
    stats = {"helpers": 0, "hidden": 0, "empty": 0, "system": 0, "undone_tail": 0}
    homes = _homes(root)
    found = False
    for profile, home in homes:
        bundle["profiles"].append({"id": profile or "default", "name": profile or "Hermes",
                                   **({} if profile else {"default": True})})
        db = os.path.join(home, "state.db")
        if os.path.isfile(db):
            _read_db(bundle, db, profile or "default", stats, limits)
            found = True
        for d in (home, os.path.join(home, "session-exports")):
            for fn in sorted(os.listdir(d)) if os.path.isdir(d) else []:
                if fn.endswith(".jsonl") and not os.path.isfile(db):
                    found = _read_jsonl(bundle, os.path.join(d, fn), profile or "default", stats, limits) or found
        _read_memories(bundle, home, profile)
        _read_skills(bundle, home, profile)
        _read_config(bundle, home, profile)
        _read_other(bundle, home, profile)
        found = found or bool(bundle["memories"] or bundle["skills"] or bundle["servers"] or bundle["routines"])
    if not homes:   # a single file: an export (.jsonl) or a state.db
        bundle["profiles"].append({"id": "default", "name": "Hermes", "default": True})
        for d, _, names in os.walk(root):
            for fn in sorted(names):
                p = os.path.join(d, fn)
                if fn.endswith(".jsonl"):
                    found = _read_jsonl(bundle, p, "default", stats, limits) or found
                elif fn.endswith(".db") and not fn.endswith(("-wal", "-shm")):
                    _read_db(bundle, p, "default", stats, limits)
                    found = found or bool(bundle["chats"])
    if not found:
        raise ImportProblem("This doesn't look like Hermes data: no chats, memories or skills were found in it. "
                            "Choose the zip of your .hermes folder or the .jsonl file from hermes sessions export.")
    bundle.pop("_hermes", None)
    if stats["helpers"]:
        bundle["skipped"].append({"kind": "chat", "name": _n(stats["helpers"], "helper run") + " (sub-agents)",
                                  "reason": "Work Hermes handed to helpers; what they found is already in the chat "
                                            "that started them.", "count": stats["helpers"]})
    if stats["hidden"]:
        bundle["skipped"].append({"kind": "chat", "name": _n(stats["hidden"], "hidden session"),
                                  "reason": "Hermes kept them out of its own list.", "count": stats["hidden"]})
    if stats["empty"]:
        bundle["skipped"].append({"kind": "chat", "name": _n(stats["empty"], "empty session"),
                                  "reason": "They have no messages.", "count": stats["empty"]})
    if stats["undone_tail"]:
        bundle["skipped"].append({"kind": "chat", "name": _n(stats["undone_tail"], "undone message"),
                                  "reason": "Messages you undid at the end of a chat in Hermes, with nothing after them.",
                                  "count": stats["undone_tail"]})
    return bundle
