"""Import from other apps: chats, notes, skills, MCP servers and profiles brought into Shiel.

The pipeline has three parts, so a new source only needs a reader:

    upload / server path -> unpack()/copy_tree() into a scratch folder (safe, bounded)
        -> reader.read(root) -> a bundle (below; plain dicts, source-agnostic)
        -> Writer(...).run(bundle, write=False) the preview, then write=True the import

Everything imported is untrusted data. Chats come in as chats (searchable like any other). Notes go
to the "Waiting for your OK" queue (proposals, kind "memory"), never straight into memory. Skills and
commands wait there too (kind "skill"): nothing is installed or switched on until the person says OK.
MCP servers are added switched off and unchecked, nothing is started, and no secret is ever imported
(the names of the keys they need go to the server's `needs`). Scheduled prompts come in as routine
suggestions waiting for OK, switched off (proposals, kind "routine", flagged). Scheduled scripts and
commands are never imported. Code (Python, shell, plugins, tools) is never imported or run: readers
list it under "not brought over" with a reason.

Re-running an import is safe: import_map remembers what each source item became, with a hash of
what it was, so a second run only updates what changed and never duplicates. A chat the person has
since continued in Shiel is left as it is, and one they deleted isn't brought back.

READER CONTRACT (one module per source, registered in SOURCES below)
--------------------------------------------------------------------
    SOURCE = "hermes"                 # key, [a-z0-9_]
    LABEL = "Hermes Agent"            # shown to people
    def wanted(rel: str) -> bool      # which archive members / server files to unpack (rel uses "/")
    def prune(rel_dir: str) -> bool   # optional: True skips a whole folder when copying a server path
    def optional(rel: str) -> bool    # optional: files that are left out (and counted) rather than
                                      # failing the import when the copy would pass the size limits
    def read(root: str, limits: dict) -> dict   # the bundle; raise ImportProblem(plain words) if
                                                # root holds nothing this reader understands
root is a scratch folder only this import uses: the unpacked archive, the copied server folder, or a
single uploaded file under its own name. Open SQLite with open_sqlite() (read-only, a scratch copy,
untrusted schema off). Never execute anything found in root. limits: {"max_chats", "max_messages"}.
A reader may write its own scratch files (decoded images, text sidecars) under root/.shiel-import/.

Large sources: "chats" may be a lazy collection instead of a list: an object with __len__ (how many
chats it will yield, for progress) whose __iter__ streams chat dicts afresh each time it is iterated
(the preview and the import each iterate it once, possibly in different threads). It may add to
"attachments", "skipped" and "warnings" while it streams; the writer reads those when it finishes.

BUNDLE (what read() returns; every key optional except "source"; text is str, times are ms epoch)
---------------------------------------------------------------------------------------------------
{
  "source": "hermes", "label": "Hermes Agent",
  "users":    [{"id", "email"?, "name"?}],          # multi-user sources; [] or absent = one person
  "profiles": [{"id", "name", "default"?: bool, "user"?, "instructions"?}],
                # instructions are never applied (untrusted); they're listed as not brought over
  "chats": [{
      "id": str (stable source id), "ids"?: [every source id merged into it, e.g. a session chain],
      "title", "created", "updated", "pinned"?: bool, "archived"?: bool,
      "profile"?: profile id, "user"?: user id, "model"?: str, "branch_of"?: source chat id,
      "folder"?: str, "tags"?: [str],          # kept with the chat's import record (Shiel has neither yet)
      "messages": [Message, ...],
  }],
  "memories": [{"id", "text", "profile"?, "user"?, "file"?: where it came from}],
                # any length: the writer splits entries over 300 characters at sentence breaks
  "skills":   [{"id", "name", "description", "body": SKILL.md text (front matter optional),
                "files"?: {relative path: str (text files only)}, "hub"?: {"source", "identifier"},
                "profile"?, "user"?}],
  "commands": [{"id", "name", "description"?, "body", "user"?}],     # slash prompts
  "servers":  [{"id", "name", "url"? | "command"? + "args"?: [str], "transport"?: "http"|"sse"|"stdio",
                "needs"?: [names of headers / env vars it needs: never their values],
                "oauth"?: bool, "profile"?, "user"?}],
  "routines": [{"id", "name", "prompt", "schedule": a stored schedule (shiel/chat/routines.py) | None,
                "note"?: why the time needs choosing (when schedule is None), "tz"?: IANA zone name,
                "enabled_in_source": bool, "profile"?, "user"?, "warnings"?: [what was dropped, per job]}],
                # scheduled prompts only; each becomes a routine proposal, switched off until approved
  "attachments": {key: {"name", "mime"?, "data"?: bytes, "path"?: absolute path inside root,
                        "text_path"?: text the source app extracted from it (a sidecar inside root)}},
                # key: stable (content-derived like "sha256:<hex>", or the source's file id);
                # messages list keys. The sidecar is used when Shiel can't read the file itself.
  "skipped":  [{"kind", "name", "reason", "count"?: n}],   # seen but not importable, in plain words
  "warnings": [str],
}
Message = {"id": str, "role": "user"|"assistant", "at"?: ms,
           "text": str (user) | "content": str (assistant), "reasoning"?: str,
           "steps"?: [{"id", "name", "args"?: dict|str, "ok"?: bool, "output"?: str,
                       "sources"?: [{"title", "url"}]}],   # tool calls (sources: web pages it used)
           "files"?: [attachment key], "model"?: str,
           "alts"?: other versions. user: [{"text", "at"?, "files"?, "tail": [Message, ...]}]
                    (an edit: the messages that followed that version); assistant:
                    [{"content", "reasoning"?, "steps"?, "at"?, "model"?}] (regenerated replies, or
                    answers from other models),
           "n"?: this version's number; give it on the message and every alt (1..len(alts)+1, each
                 once) to keep the source's order, else the shown version is numbered last}

HTTP (per account; admins may also read a server path and map source users to accounts)
  GET  /api/import                      {sources, job, admin}
  POST /api/import/upload?source=KEY&tz=ZONE   raw body + X-File-Name -> 202 {job} (reads and previews)
  POST /api/import/path                 {source, path, tz?} admins only -> 202 {job}
  POST /api/import/start                {job, accounts?: {source user id: account email}, tz?} -> 202 {job}
  tz: the page's IANA zone (Intl...resolvedOptions().timeZone), for imported routines whose source
  didn't say which zone their times are in; an invalid one is ignored.
  (a job with no preview, e.g. stopped or interrupted while reading, is read again to a preview, not imported)
  POST /api/import/cancel               {job} stops a running job, or discards a finished one
"""
import errno
import hashlib
import importlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import threading
import time
import zipfile

from shiel.chat import profiles as profiles_mod
import hostos
from shiel.chat import routines as routines_mod
from shiel.chat import store as store_mod

SOURCES = {   # key -> (module, label); module None = not available yet (shown disabled)
    "hermes": ("shiel.importers.import_hermes", "Hermes Agent"),
    "openwebui": ("shiel.importers.import_openwebui", "Open WebUI"),
}

MAX_UPLOAD = 1024 ** 3              # one upload or one copied server folder
MAX_UNPACKED = 2 * 1024 ** 3        # what an archive may unpack to, in all
MAX_MEMBERS = 50000
MAX_RATIO = 200                     # a member that grows more than this from compressed is a bomb
MAX_CHATS = 20000
MAX_MESSAGES = 20000                # per chat
STEP_OUTPUT_CHARS = 4000
SKILL_BODY_CHARS = 60000
SKILL_FILES_BYTES = 400 * 1024
PREVIEW_ITEMS = 200                 # names listed per kind in a preview
KEEP_S = 86400                      # scratch folders and finished jobs are kept this long
CHUNK = 1024 * 1024


class NotAdmin(PermissionError):
    """The caller isn't an admin (the only thing handle() answers with 403)."""


class ImportProblem(Exception):
    """Something the person can act on, in plain words."""


# ------------------------------------------------------------------ small helpers for readers
def ms(t):
    """A time as ms epoch from seconds, ms, or an ISO string; None if unreadable."""
    if t is None or t == "":
        return None
    if isinstance(t, (int, float)):
        return int(t if t > 1e11 else t * 1000)
    try:
        return ms(float(t))
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def clip(s, n):
    s = s if isinstance(s, str) else ("" if s is None else str(s))
    return s if len(s) <= n else s[:n - 1] + "…"


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


SQLITE_DEADLINE = 2 * 3600          # one connection may run this long in all (a runaway query can't hold a slot)
_ctx = threading.local()            # the running job's stop test, so Stop reaches a query inside SQLite


def set_stop(fn):
    """Called by the job thread: connections opened on this thread abort their queries once fn() is true."""
    _ctx.stop = fn


def reraise_interrupt(e):
    """Turn the error from an aborted query into a plain ImportProblem; any other error is returned."""
    if isinstance(e, sqlite3.OperationalError) and "interrupt" in str(e).lower():
        raise ImportProblem("This database took too long to read, or the import was stopped.") from None
    return e


def open_sqlite(path, stop=None, deadline=None):
    """An untrusted SQLite file, read-only. The file must already be a scratch copy (unpack/copy_tree
    made it): a WAL beside it is folded in first, which writes only to that copy. Views and triggers
    can't call functions with side effects (trusted_schema off) and nothing can be written. A progress
    handler aborts any query once `stop()` (default: the job thread's, see set_stop) is true or the
    deadline passes (SQLITE_DEADLINE s); the query then raises sqlite3.OperationalError ("interrupted")."""
    stop = stop or getattr(_ctx, "stop", None)
    limit = time.monotonic() + (SQLITE_DEADLINE if deadline is None else deadline)

    def abort():
        return 1 if time.monotonic() > limit or (stop is not None and stop()) else 0
    try:
        con = sqlite3.connect(path, isolation_level=None)
        con.execute("PRAGMA trusted_schema=OFF")
        if os.path.exists(path + "-wal"):
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("PRAGMA journal_mode=DELETE")
        con.close()
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA query_only=ON")
        con.row_factory = sqlite3.Row
        con.set_progress_handler(abort, 10000)
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return con
    except sqlite3.DatabaseError as e:
        raise ImportProblem(f"{os.path.basename(path)} isn't a database this can read ({e}).") from None


def tables(con):
    """Real tables only: a view can run any query (a recursive one never ends), so it can't stand in for one."""
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def columns(con, table):
    return {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}


# ------------------------------------------------------------------ archive safety
def safe_rel(name):
    """A member name as a safe relative path ("a/b.txt"), or None: absolute paths, drive letters,
    "..", empty parts and control characters are refused (zip-slip)."""
    if not isinstance(name, str) or not name or "\x00" in name or len(name) > 1024:
        return None
    name = name.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or any(ord(c) < 32 for c in p) for p in parts):
        return None
    return "/".join(parts)


def _copy_limited(src, dst_path, limit):
    """Streams src into a new file; returns bytes written. ImportProblem past limit."""
    n = 0
    with open(dst_path, "xb") as out:
        while True:
            chunk = src.read(CHUNK)
            if not chunk:
                break
            n += len(chunk)
            if n > limit:
                raise ImportProblem("This archive unpacks to far more than it says it holds, so it wasn't opened. "
                                    "Make a fresh export and try again.")
            out.write(chunk)
    return n


def _place(dest, rel):
    path = os.path.join(dest, *rel.split("/"))
    real = os.path.realpath(path)
    if not real.startswith(os.path.realpath(dest) + os.sep):
        return None
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    return path


def unpack(archive, dest, wanted=lambda rel: True, name=None, optional=lambda rel: False):
    """Unpacks a zip or tar(.gz) into dest, only members wanted() accepts, safely: no paths outside
    dest, no links or devices, bounded size and count. Members optional() accepts are left out (and
    counted in "left_out") instead of failing when they would pass the limits. Anything else is copied
    in as a single file under its own name. Returns {"files", "bytes", "refused": [(name, reason)],
    "left_out": n}."""
    os.makedirs(dest, mode=0o700, exist_ok=True)
    refused, files, total, left_out = [], 0, 0, 0
    base = os.path.basename(name or archive) or "upload"
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            infos = z.infolist()
            if len(infos) > MAX_MEMBERS * 10:
                raise ImportProblem(f"This archive holds more than {MAX_MEMBERS * 10} files. Export just the app's data folder.")
            want = [i for i in infos if not i.is_dir() and safe_rel(i.filename) and wanted(safe_rel(i.filename))]
            need = [i for i in want if not optional(safe_rel(i.filename))]
            if len(need) > MAX_MEMBERS:
                raise ImportProblem(f"This archive holds more than {MAX_MEMBERS} files. Export just the app's data folder.")
            if sum(i.file_size for i in need) > MAX_UNPACKED:
                raise ImportProblem("This archive is too large to unpack here (over 2 GB). Export just the app's data folder.")
            budget = MAX_UNPACKED - sum(i.file_size for i in need)   # what optional members may use
            count_left = MAX_MEMBERS - len(need)
            for i in infos:
                mode = (i.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    refused.append((i.filename, "link"))
                    continue
                if i.is_dir() or mode == stat.S_IFDIR:
                    continue
                rel = safe_rel(i.filename)
                if rel is None:
                    refused.append((i.filename, "unsafe path"))
                    continue
                if mode not in (0, stat.S_IFREG):
                    refused.append((i.filename, "not a plain file"))
                    continue
                if not wanted(rel):
                    continue
                if optional(rel):
                    if i.file_size > budget or count_left <= 0:
                        left_out += 1
                        continue
                    budget -= i.file_size
                    count_left -= 1
                if i.file_size > 1024 * 1024 and i.compress_size and i.file_size / i.compress_size > MAX_RATIO:
                    raise ImportProblem("This archive looks damaged or unsafe (a file inside grows far too much "
                                        "when unpacked), so it wasn't opened.")
                path = _place(dest, rel)
                if path is None or os.path.exists(path):
                    refused.append((i.filename, "unsafe path" if path is None else "duplicate"))
                    continue
                with z.open(i) as src:
                    total += _copy_limited(src, path, min(i.file_size, MAX_UNPACKED - total))
                files += 1
        return {"files": files, "bytes": total, "refused": refused, "left_out": left_out}
    try:
        tf = tarfile.open(archive, "r:*")
    except (tarfile.TarError, OSError):
        tf = None
    if tf is not None:
        with tf:
            count, kept = 0, 0
            packed, scanned = max(os.path.getsize(archive), 1), 0
            for m in tf:
                # Skipping a member still decompresses it, so every regular member counts, wanted or not.
                scanned += max(m.size, 0) if m.isreg() else 0
                if scanned > MAX_UNPACKED * 4 or (scanned > 1024 * 1024 and scanned / packed > MAX_RATIO):
                    raise ImportProblem("This archive unpacks to far more than it says it holds, so it wasn't opened. "
                                        "Export just the app's data folder.")
                count += 1
                if count > MAX_MEMBERS * 10:
                    raise ImportProblem(f"This archive holds more than {MAX_MEMBERS * 10} files. Export just the app's data folder.")
                if m.isdir():
                    continue
                if m.issym() or m.islnk():
                    refused.append((m.name, "link"))
                    continue
                if not m.isreg():
                    refused.append((m.name, "not a plain file"))
                    continue
                rel = safe_rel(m.name)
                if rel is None:
                    refused.append((m.name, "unsafe path"))
                    continue
                if not wanted(rel):
                    continue
                if optional(rel):   # may use up to 3/4 of the room, so what's needed still fits
                    if total + m.size > MAX_UNPACKED * 3 // 4 or kept >= MAX_MEMBERS * 3 // 4:
                        left_out += 1
                        continue
                elif total + m.size > MAX_UNPACKED:
                    raise ImportProblem("This archive is too large to unpack here (over 2 GB). Export just the app's data folder.")
                if kept >= MAX_MEMBERS:
                    raise ImportProblem(f"This archive holds more than {MAX_MEMBERS} files. Export just the app's data folder.")
                path = _place(dest, rel)
                if path is None or os.path.exists(path):
                    refused.append((m.name, "unsafe path" if path is None else "duplicate"))
                    continue
                src = tf.extractfile(m)
                if src is None:
                    continue
                with src:
                    total += _copy_limited(src, path, m.size)
                files += 1
                kept += 1
        return {"files": files, "bytes": total, "refused": refused, "left_out": left_out}
    rel = safe_rel(base) or "upload"
    path = _place(dest, rel)
    shutil.copyfile(archive, path)
    return {"files": 1, "bytes": os.path.getsize(path), "refused": [], "left_out": 0}


def copy_tree(src, dest, wanted=lambda rel: True, prune=lambda rel: False, optional=lambda rel: False):
    """Copies the wanted files of a server folder (or one file) into dest. Links are never followed
    or copied; a database is copied with its -wal and -shm so the copy is consistent. Files optional()
    accepts are copied last, while they fit the limits; the rest are counted in "left_out"."""
    src = os.path.abspath(src)
    try:
        src_st = os.lstat(src)
    except PermissionError:
        raise ImportProblem("Shiel doesn't have permission to read that path on the server.")
    except FileNotFoundError:
        raise ImportProblem("Nothing was found at that path on the server.")
    if stat.S_ISLNK(src_st.st_mode):
        raise ImportProblem("That path is a link. Give the folder itself.")
    os.makedirs(dest, mode=0o700, exist_ok=True)
    total, files, left_out = 0, 0, 0
    extra = []                      # optional files, copied after the needed ones while they fit
    if stat.S_ISREG(src_st.st_mode):
        pairs = [(src, os.path.basename(src))]
    elif stat.S_ISDIR(src_st.st_mode):
        pairs = []
        walk_perm_err = []

        def _on_err(err):
            if isinstance(err, PermissionError):
                walk_perm_err.append(err)

        for d, dirs, names in os.walk(src, followlinks=False, onerror=_on_err):
            reld = os.path.relpath(d, src).replace(os.sep, "/")
            reld = "" if reld == "." else reld
            dirs[:] = [x for x in dirs if not os.path.islink(os.path.join(d, x))
                       and not prune((reld + "/" if reld else "") + x)]
            for n in names:
                rel = (reld + "/" if reld else "") + n
                if wanted(rel) and not os.path.islink(os.path.join(d, n)):
                    if not optional(rel):
                        pairs.append((os.path.join(d, n), rel))
                    elif len(extra) < MAX_MEMBERS * 10:
                        extra.append((os.path.join(d, n), rel))
                    else:
                        left_out += 1
            if len(pairs) > MAX_MEMBERS:
                raise ImportProblem(f"That folder holds more than {MAX_MEMBERS} files to read.")
        if walk_perm_err and not pairs and not extra:
            raise ImportProblem("Shiel doesn't have permission to read that folder on the server.")
    else:
        raise ImportProblem("Nothing was found at that path on the server.")
    for path, rel in pairs + extra:
        is_extra = optional(rel)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            continue
        if is_extra and (total + st.st_size > MAX_UPLOAD or files >= MAX_MEMBERS):
            left_out += 1
            continue
        total += st.st_size
        if total > MAX_UPLOAD:
            raise ImportProblem("That folder holds more than 1 GB to import. Point at the app's data folder only.")
        out = _place(dest, safe_rel(rel) or "file")
        if out:
            shutil.copyfile(path, out, follow_symlinks=False)
            files += 1
    return {"files": files, "bytes": total, "refused": [], "left_out": left_out}


# ------------------------------------------------------------------ memory splitting
def split_note(text, limit=store_mod.MEMORY_CHARS):
    """A note as pieces of at most limit characters, broken at paragraphs, then sentences, then words."""
    text = re.sub(r"[ \t]+", " ", str(text or "")).strip()
    if not text:
        return []
    if len(re.sub(r"\s+", " ", text)) <= limit:
        return [re.sub(r"\s+", " ", text)]
    units = []
    for para in re.split(r"\n\s*\n|\n(?=\s*[-*•]\s)", text):
        para = re.sub(r"\s+", " ", para).strip()
        if not para:
            continue
        if len(para) <= limit:
            units.append(para)
            continue
        for sent in re.split(r"(?<=[.!?。！？])\s+", para):
            while len(sent) > limit:
                cut = sent.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                units.append(sent[:cut].strip())
                sent = sent[cut:].strip()
            if sent:
                units.append(sent)
    out = []
    for u in units:   # pack small units back together, up to the limit
        if out and len(out[-1]) + 1 + len(u) <= limit:
            out[-1] += " " + u
        else:
            out.append(u)
    return out


def _norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:store_mod.MEMORY_CHARS]


def _zone(tz):
    """An IANA zone name that loads here, else None."""
    tz = tz.strip() if isinstance(tz, str) else ""
    return tz if tz and routines_mod.valid_zone(tz) else None


# ------------------------------------------------------------------ the writer
SCHEMA = """
CREATE TABLE IF NOT EXISTS import_map (
    owner TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL, source_id TEXT NOT NULL,
    hash TEXT, shiel_id TEXT, at REAL NOT NULL, PRIMARY KEY (owner, source, kind, source_id));
"""


def chat_id_for(source, sid):
    """A chat id that is the same every time the same source chat is imported (store.CHAT_ID rules)."""
    return "im" + hashlib.sha256(f"{source}\0{sid}".encode()).hexdigest()[:22]


def _msg_id(source, cid, mid):
    return "im" + hashlib.sha256(f"{source}\0{cid}\0{mid}".encode()).hexdigest()[:14]


class Writer:
    """Writes a bundle into one Shiel account (or, for an admin bulk import, the accounts the source
    users map to). run(write=False) is the preview: the same decisions, nothing written, so its counts
    are what the import will do."""

    def __init__(self, store, connectors, owner, email=None, can_stdio=False, can_private=False, ingest=None,
                 accounts=None, can_map=None, tz=None, account_exists=None):
        self.account_exists = account_exists   # optional email -> bool; None = can't tell, so no warnings
        self.st = store
        self.tz = _zone(tz)                 # the importing page's zone, for routines that don't name one
        self.cx = connectors
        self.owner = owner
        self.email = email
        self.can_stdio = can_stdio
        self.can_private = can_private
        self.ingest = ingest
        self.accounts = accounts            # source user id -> owner key (admin bulk import); None = not chosen
        self.can_map = accounts is not None if can_map is None else bool(can_map)   # an admin
        with store.lock:
            store.db.executescript(SCHEMA)

    # -- the map
    def _mapped(self, owner, source, kind, sid):
        with self.st.lock:
            r = self.st.db.execute("SELECT hash, shiel_id FROM import_map WHERE owner=? AND source=? AND kind=? "
                                   "AND source_id=?", (owner, source, kind, str(sid))).fetchone()
        return (r[0], r[1]) if r else (None, None)

    def _remember(self, owner, source, kind, sid, h, fid):
        with self.st.lock:
            self.st.db.execute("INSERT INTO import_map(owner, source, kind, source_id, hash, shiel_id, at) "
                               "VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner, source, kind, source_id) DO UPDATE SET "
                               "hash=excluded.hash, shiel_id=excluded.shiel_id, at=excluded.at",
                               (owner, source, kind, str(sid), h, None if fid is None else str(fid), time.time()))

    def _routes(self, bundle):
        """Where each source person's things go. None: a one-person source, all to this account. An admin
        maps people to accounts (by default each to the account with their email; unmapped people are
        skipped). Anyone else brings in only their own things: those of the person with their email, or
        of the only person in the source."""
        users = [u for u in bundle.get("users") or [] if isinstance(u, dict) and u.get("id") is not None]
        if not users:
            return None
        if self.can_map:
            acc = self.accounts if self.accounts is not None else \
                {str(u["id"]): store_mod.owner_key(u["email"]) for u in users if u.get("email")}
            self.unrouted = "No Shiel account was chosen for this person."
            return {str(k): v for k, v in acc.items() if v}
        mine = (self.email or "").strip().lower()
        self.unrouted = ("It belongs to someone else in the other app. Only an admin can bring in other "
                         "people's things.")
        return {str(u["id"]): self.owner for u in users
                if len(users) == 1 or (mine and str(u.get("email") or "").strip().lower() == mine)}

    def _flag_unknown_accounts(self, rep):
        """An admin's mapping may name an account that doesn't exist (a typo, or a different email in the
        other app). Not refused: the owner may sign up later, or Access may create accounts on first sign-in.
        Each mapped person gets "known" (True/False) and a warning lists the targets nobody has yet."""
        if not (self.can_map and self.route and self.account_exists):
            return
        seen = {}
        for t in set(self.route.values()):
            try:
                seen[t] = bool(self.account_exists(t))
            except Exception:  # noqa: BLE001
                return
        for u in rep["users"]:
            t = self.route.get(str(u.get("id")))
            if t is not None:
                u["known"] = seen.get(t, True)
        missing = sorted(t for t, ok in seen.items() if not ok)
        if missing:
            rep["warnings"].append("No account has this email yet: " + ", ".join(clip(t, 80) for t in missing[:10])
                                   + (" and more" if len(missing) > 10 else "")
                                   + ". Their data is kept and shows up when someone signs up with it; check for typos.")

    def owner_of(self, item):
        u = item.get("user") if isinstance(item, dict) else None
        if self.route is None or u is None:   # things that belong to no one person go to whoever imports
            return self.owner
        return self.route.get(str(u))

    # -- the whole run
    def run(self, bundle, write=False, progress=None, should_stop=None):
        src = str(bundle.get("source") or "import")
        label = str(bundle.get("label") or src)
        self.src, self.label, self.write = src, label, write
        self.bundle = bundle
        self.unrouted = "No Shiel account was chosen for this person."
        self.route = self._routes(bundle)
        rep = {"source": src, "label": label, "write": write, "counts": {}, "items": {}, "skipped": [],
               "warnings": [], "too_large": [], "profiles": [],
               "users": [{k: u.get(k) for k in ("id", "email", "name")} for u in bundle.get("users") or []
                         if isinstance(u, dict)]}
        self.rep = rep
        self._flag_unknown_accounts(rep)
        stages = [("profiles", bundle.get("profiles"), self._profile), ("chats", bundle.get("chats"), self._chat),
                  ("notes", bundle.get("memories"), self._memory), ("skills", bundle.get("skills"), self._skill),
                  ("commands", bundle.get("commands"), self._command), ("servers", bundle.get("servers"), self._server),
                  ("routines", bundle.get("routines"), self._routine)]
        total = sum(len(x or []) for _, x, _ in stages)
        done, stage_end = 0, 0
        self.profile_map = {}     # (owner, source profile id) -> shiel profile id
        self.file_seen = {}       # sha -> file ref (this run)
        self.file_dropped = set() # attachment keys already reported as left out
        self.full_files = 0       # attachments left out because storage was full
        self.memory_seen = set()
        more = 0                  # chats past the most one run writes
        for stage, items, fn in stages:   # streamed: a lazy "chats" is never held whole
            stage_end += len(items or [])
            for item in (x for x in (items or []) if isinstance(x, dict)):
                if should_stop and should_stop():
                    rep["stopped"] = True
                    return self._finish(rep)
                if stage == "chats" and self._written() >= MAX_CHATS:
                    more += 1     # chats already here don't count, so running it again brings in the rest
                else:
                    owner = self.owner_of(item)
                    if owner is None:
                        self._count(stage, "skipped", item.get("title") or item.get("name") or item.get("id"),
                                    self.unrouted)
                    else:
                        try:
                            fn(owner, item)
                        except ImportProblem as e:
                            self._count(stage, "skipped", item.get("title") or item.get("name") or item.get("id"), str(e))
                done += 1
                total = max(total, done)   # a lazy source may yield a few more than it counted
                if progress:
                    progress(stage, done, total)
                if write and done % 20 == 0:
                    time.sleep(0.005)   # let request threads at the store lock between items
            if done < stage_end:          # ... or a few less
                done = stage_end
                if progress:
                    progress(stage, done, total)
            stage_end = max(stage_end, done)
        if more:
            rep["skipped"].append({"kind": "chat", "name": f"{more} more chats",
                                   "reason": f"One import brings in at most {MAX_CHATS} chats. Run it again for the rest.",
                                   "count": more})
        return self._finish(rep)

    def _written(self):
        c = self.rep["counts"].get("chats", {})
        return c.get("new", 0) + c.get("updated", 0)

    def _finish(self, rep):
        # what the reader skipped or warned about, read now: a lazy source adds to them as it streams
        mine = rep["skipped"]
        rep["skipped"] = [{"kind": str(s.get("kind") or "other"), "name": clip(s.get("name") or "", 200),
                           "reason": clip(s.get("reason") or "", 400), "count": s.get("count")}
                          for s in self.bundle.get("skipped") or [] if isinstance(s, dict)] + mine
        full = ([f"Storage full: {self.full_files} attached file{'s were' if self.full_files != 1 else ' was'} "
                 "skipped. Delete old chats or files, then import again."] if self.full_files else [])
        rep["warnings"] = (full + [str(w) for w in self.bundle.get("warnings") or []] + rep["warnings"])[:50]
        c = rep["counts"]
        rep["summary"] = {
            "chats": c.get("chats", {}).get("new", 0) + c.get("chats", {}).get("updated", 0),
            "notes": c.get("notes", {}).get("new", 0),
            "skills": c.get("skills", {}).get("new", 0) + c.get("skills", {}).get("updated", 0)
            + c.get("commands", {}).get("new", 0) + c.get("commands", {}).get("updated", 0),
            "servers": c.get("servers", {}).get("new", 0) + c.get("servers", {}).get("updated", 0),
            "routines": c.get("routines", {}).get("new", 0) + c.get("routines", {}).get("updated", 0),
            "not_brought": sum(int(s.get("count") or 1) for s in rep["skipped"])
            + sum(v.get("skipped", 0) + v.get("too_large", 0) for v in c.values()),
        }
        return rep

    def _count(self, kind, status, name=None, reason=None, **extra):
        k = self.rep["counts"].setdefault(kind, {})
        k[status] = k.get(status, 0) + 1
        lst = self.rep["items"].setdefault(kind, [])
        if len(lst) < PREVIEW_ITEMS:
            lst.append({"name": clip(name or "", 120), "status": status, **({"reason": reason} if reason else {}),
                        **{x: v for x, v in extra.items() if v}})

    # -- profiles
    def _settings(self, owner):
        s = self.st.get_settings(owner)
        patch = profiles_mod.migrate(s)
        if patch:
            if not self.write:
                s.update(patch)
                return s
            s = self.st.put_settings(owner, patch)
        return s

    def _profile_for(self, owner, spid):
        """The Shiel profile a source profile's things go to (the account's default when unknown)."""
        if (owner, spid) in self.profile_map:
            return self.profile_map[(owner, spid)]
        s = self._settings(owner)
        return (s.get("defaults") or {}).get("profile") or profiles_mod.all_of(s)[0]["id"]

    def _profile(self, owner, p):
        spid = str(p.get("id") or "default")
        name = clip(str(p.get("name") or spid), profiles_mod.LIMITS["name"])
        s = self._settings(owner)
        have = profiles_mod.all_of(s)
        default = (s.get("defaults") or {}).get("profile") or have[0]["id"]
        if p.get("instructions"):
            self.rep["skipped"].append({"kind": "profile", "name": f"Instructions for {name}",
                                        "reason": "Shiel doesn't take instructions from imported files. Copy what you "
                                                  "want into the profile's instructions in Settings yourself."})
        _, fid = self._mapped(owner, self.src, "profile", spid)
        if fid and any(x["id"] == fid for x in have):
            self.profile_map[(owner, spid)] = fid
            return self._count("profiles", "unchanged", name)
        if p.get("default"):
            self.profile_map[(owner, spid)] = default
            if self.write:
                self._remember(owner, self.src, "profile", spid, None, default)
            return self._count("profiles", "matched", f"{name} → {next(x['name'] for x in have if x['id'] == default)}")
        same = next((x for x in have if x["name"].strip().lower() == name.strip().lower()), None)
        if same:
            self.profile_map[(owner, spid)] = same["id"]
            if self.write:
                self._remember(owner, self.src, "profile", spid, None, same["id"])
            return self._count("profiles", "matched", f"{name} → {same['name']}")
        planned = getattr(self, "_planned_profiles", {}).get(owner, 0)
        if len(have) + (0 if self.write else planned) >= profiles_mod.MAX_PROFILES:
            self.profile_map[(owner, spid)] = default
            dname = next(x["name"] for x in have if x["id"] == default)
            return self._count("profiles", "skipped", name,
                               f"Shiel keeps at most {profiles_mod.MAX_PROFILES} profiles, so its chats and notes go to {dname}.")
        taken = {x["id"] for x in have}
        base = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:20] or "imported"
        pid, i = base, 2
        while pid in taken:
            pid, i = f"{base[:20]}-{i}", i + 1
        self.profile_map[(owner, spid)] = pid
        if self.write:
            new = {"id": pid, "name": name, "lora": 0, "files": [], "memory": True, "review": True,
                   "about": "", "instructions": "", "notes": ""}
            self.st.put_settings(owner, {"profiles": profiles_mod.normalize(have + [new])})
            self._remember(owner, self.src, "profile", spid, None, pid)
        else:
            self._planned_profiles = {**getattr(self, "_planned_profiles", {}), owner: planned + 1}
        self.rep["profiles"].append(name)
        self._count("profiles", "new", name)

    # -- chats
    def _file_ref(self, owner, key):
        att = (self.bundle.get("attachments") or {}).get(key)
        if not isinstance(att, dict):
            return None
        data = att.get("data")
        if data is None and att.get("path"):
            name = clip(os.path.basename(str(att.get("name") or att["path"] or "file")), 200)
            why = None
            try:
                if os.path.getsize(att["path"]) > 25 * 1024 * 1024:
                    why = "Over 25 MB, so it wasn't brought over."
                else:
                    with open(att["path"], "rb") as f:
                        data = f.read()
            except OSError as e:
                why = f"Couldn't be read: {e.strerror or type(e).__name__}"
            if why:
                if key not in self.file_dropped:
                    self.file_dropped.add(key)
                    self._count("files", "skipped", name, why)
                return None
        if not isinstance(data, (bytes, bytearray)) or not data:
            return None
        sha = hashlib.sha256(data).hexdigest()
        if (owner, sha) in self.file_seen:
            return self.file_seen[(owner, sha)]
        _, fid = self._mapped(owner, "file", "sha256", sha)
        info = self.st.get_file(owner, fid) if fid else None
        name = clip(os.path.basename(str(att.get("name") or "file")), 200)
        if info:
            ref = {"id": info["id"], "name": info.get("name") or name, "kind": info.get("kind")}
            self._count("files", "unchanged", name)
        elif not self.write:
            ref = {"id": "planned", "name": name}
            self._count("files", "new", name)
        else:
            if self.ingest is None:
                return None
            side = self._sidecar(att)
            try:
                kind, mime, stored, text, meta = self.ingest(name, att.get("mime") or "", bytes(data))
            except Exception as e:  # noqa: BLE001  (media.MediaError and anything a broken file raises)
                if not side:
                    self._count("files", "skipped", name, f"Couldn't be read: {e}")
                    return None
                # Shiel can't read this kind of file, but the other app had pulled its text out
                kind, mime, stored, text, meta = "document", att.get("mime") or "application/octet-stream", \
                    bytes(data), side, {"note": "Its text was read by the app it came from."}
            if side and not (text or "").strip() and kind == "document":
                text = side
            try:
                info = self.st.save_file(owner, name, mime, kind, stored, meta, text)
            except store_mod.StorageFull:
                # the account's upload quota or the disk floor: keep importing the chat text, drop the file
                self.full_files += 1
                self._count("files", "skipped", name, "Storage full.")
                return None
            self._remember(owner, "file", "sha256", sha, sha, info["id"])
            ref = {"id": info["id"], "name": name, "kind": kind}
            if text is not None:
                ref["chars"] = len(text)
            self._count("files", "new", name)
        self.file_seen[(owner, sha)] = ref
        return ref

    @staticmethod
    def _sidecar(att):
        """The text the source app extracted from an attachment (a file inside root), or None."""
        p = att.get("text_path")
        if not p:
            return None
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read(8 * 1024 * 1024)
        except OSError:
            return None
        return text if text.strip() else None

    def _steps(self, steps, cid, mid):
        out = []
        for k, s in enumerate(steps or []):
            if not isinstance(s, dict):
                continue
            st = {"id": "is" + hashlib.sha256(f"{cid}\0{mid}\0{s.get('id') or k}".encode()).hexdigest()[:12],
                  "name": clip(str(s.get("name") or "tool"), 80), "imported": True}
            args = s.get("args")
            if isinstance(args, dict):
                st["args"] = {str(a): clip(v, 2000) if isinstance(v, str) else v for a, v in list(args.items())[:40]}
            elif isinstance(args, str) and args:
                st["args"] = {"input": clip(args, 2000)}
            if s.get("ok") is not None:
                st["ok"] = bool(s["ok"])
            out_text = s.get("output")
            if isinstance(out_text, str) and out_text:
                st["output"] = clip(out_text, STEP_OUTPUT_CHARS)
                first = out_text.strip().split("\n", 1)[0]
                if st.get("ok") is False:
                    st["error"] = clip(first, 200)
                else:
                    st["summary"] = clip(first, 80)
            srcs = [{"title": clip(str(x.get("title") or x["url"]), 200), "url": clip(str(x["url"]), 2000)}
                    for x in s.get("sources") or [] if isinstance(x, dict)
                    and re.match(r"^https?://", str(x.get("url") or ""), re.I)][:20]
            if srcs:
                st["sources"] = srcs
            out.append(st)
        return out

    @staticmethod
    def _numbers(m, alts):
        """Version numbers for alts, then for the shown message: the source's own when it gives a
        whole set (1..k+1, each once), else 1..k for the alts and k+1 for the shown one."""
        given = [a.get("n") for a in alts] + [m.get("n")]
        if all(isinstance(x, int) and not isinstance(x, bool) for x in given) and \
                sorted(given) == list(range(1, len(given) + 1)):
            return given
        return list(range(1, len(alts) + 2))

    def _messages(self, owner, msgs, cid, depth=0):
        out = []
        for m in (msgs or [])[:MAX_MESSAGES]:
            if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
                continue
            mid = _msg_id(self.src, cid, m.get("id") or len(out))
            if m["role"] == "user":
                fm = {"id": mid, "role": "user", "text": str(m.get("text") or "")}
                if m.get("at"):
                    fm["at"] = m["at"]
                files = [r for r in (self._file_ref(owner, k) for k in m.get("files") or []) if r]
                if files:
                    fm["files"] = files
                alts = [a for a in m.get("alts") or [] if isinstance(a, dict)]
                if alts and depth < 20:
                    fm["alts"] = []
                    nums = self._numbers(m, alts)
                    for n, a in zip(nums, alts):
                        v = {"n": n, "text": str(a.get("text") or ""), "edited": n > 1,
                             "tail": self._messages(owner, a.get("tail") or [], cid, depth + 1)}
                        if a.get("at"):
                            v["at"] = a["at"]
                        af = [r for r in (self._file_ref(owner, k) for k in a.get("files") or []) if r]
                        if af:
                            v["files"] = af
                        fm["alts"].append(v)
                    fm["n"] = nums[-1]
                    fm["edited"] = fm["n"] > 1
            else:
                fm = {"id": mid, "role": "assistant", "content": str(m.get("content") or ""),
                      "reasoning": str(m.get("reasoning") or ""), "streaming": False}
                steps = self._steps(m.get("steps"), cid, mid)
                if steps:
                    fm["steps"] = steps
                for k in ("at", "model"):
                    if m.get(k):
                        fm[k] = m[k]
                alts = [a for a in m.get("alts") or [] if isinstance(a, dict)]
                if alts:
                    fm["alts"] = []
                    nums = self._numbers(m, alts)
                    for n, a in zip(nums, alts):
                        v = {"n": n, "content": str(a.get("content") or ""), "reasoning": str(a.get("reasoning") or "")}
                        sv = self._steps(a.get("steps"), cid, f"{mid}:{n}")
                        if sv:
                            v["steps"] = sv
                        for k in ("at", "model"):
                            if a.get(k):
                                v[k] = a[k]
                        fm["alts"].append(v)
                    fm["n"] = nums[-1]
            out.append(fm)
        return out

    @staticmethod
    def _trim(doc):
        """Drops tool output, then reasoning, from a chat that is over the size cap."""
        for lst in store_mod.branch_lists(doc["messages"]):
            for m in lst:
                for st in m.get("steps") or []:
                    st.pop("output", None)
                for a in m.get("alts") or []:
                    for st in a.get("steps") or []:
                        st.pop("output", None)
        if len(json.dumps(doc, ensure_ascii=False)) <= store_mod.MAX_CHAT_BYTES:
            return "tool output"
        for m in store_mod.iter_messages(doc["messages"]):
            m.pop("reasoning", None)
            for a in m.get("alts") or []:
                a.pop("reasoning", None)
        return "tool output and thinking"

    def _chat(self, owner, c):
        sid = str(c.get("id") or "")
        title = clip(str(c.get("title") or "").strip() or "Imported chat", 200)
        if not sid:
            return self._count("chats", "skipped", title, "It has no id in the source.")
        h = digest({k: v for k, v in c.items() if k != "user"})
        old_h, fid = self._mapped(owner, self.src, "chat", sid)
        cid = fid or chat_id_for(self.src, sid)
        cur = self.st.get_chat(owner, cid)
        if old_h is not None and cur is None:
            return self._count("chats", "deleted", title, "You deleted it in Shiel, so it wasn't brought back.")
        if old_h == h and cur is not None:
            return self._count("chats", "unchanged", title)
        if cur is not None and not (isinstance(cur.get("import"), dict) and cur["import"].get("rev") == cur.get("rev")):
            if self.write:
                self._remember(owner, self.src, "chat", sid, h, cid)
            return self._count("chats", "kept", title, "You've continued it in Shiel, so your copy was kept as it is.")
        status = "updated" if cur is not None else "new"
        messages = self._messages(owner, c.get("messages"), sid)
        if not messages:
            return self._count("chats", "skipped", title, "It has no messages.")
        created = c.get("created") or (messages[0].get("at") if messages else None) or int(time.time() * 1000)
        doc = {"id": cid, "title": title, "created": created, "updated": c.get("updated") or created,
               "pinned": bool(c.get("pinned")), "profile": self._profile_for(owner, c.get("profile")),
               "messages": messages,
               "import": {"source": self.src, "label": self.label, "id": sid,
                          "ids": [str(x) for x in (c.get("ids") or [])][:200], "at": int(time.time() * 1000),
                          "rev": (cur["rev"] if cur else 0) + 1}}
        for k in ("model", "archived", "branch_of"):
            if c.get(k):
                doc["import"][k] = c[k]
        if c.get("folder"):
            doc["import"]["folder"] = clip(str(c["folder"]), 200)
        if isinstance(c.get("tags"), list) and c["tags"]:
            doc["import"]["tags"] = [clip(str(t), 60) for t in c["tags"][:30]]
        if len(json.dumps(doc, ensure_ascii=False)) > store_mod.MAX_CHAT_BYTES:
            what = self._trim(doc)
            if len(json.dumps(doc, ensure_ascii=False)) > store_mod.MAX_CHAT_BYTES:
                self.rep["too_large"].append(title)
                return self._count("chats", "too_large", title,
                                   f"It's over {store_mod.MAX_CHAT_BYTES // 1048576} MB even without tool output and thinking.")
            self.rep["warnings"].append(f"“{clip(title, 60)}” was very long: its {what} was left out to fit.")
        if self.write:
            try:
                self.st.put_chat(owner, doc, cur["rev"] if cur else 0)
            except store_mod.Conflict:
                return self._count("chats", "kept", title, "It changed in Shiel while importing; your copy was kept.")
            self._remember(owner, self.src, "chat", sid, h, cid)
        self._count("chats", status, title)

    # -- notes (memories) -> waiting for the person's OK
    def _memory(self, owner, m):
        sid = str(m.get("id") or digest(m.get("text"))[:16])
        h = digest(m.get("text"))
        old_h, _ = self._mapped(owner, self.src, "memory", sid)
        pieces = split_note(m.get("text"))
        name = clip(_norm(m.get("text")), 80)
        if not pieces:
            return self._count("notes", "skipped", name, "It's empty.")
        if (owner, sid) in self.memory_seen:
            return self._count("notes", "waiting", name, "The same note appears twice.")
        self.memory_seen.add((owner, sid))
        if old_h == h:
            return self._count("notes", "unchanged", name)
        prof = self._profile_for(owner, m.get("profile"))
        mems = {x["text"].lower() for x in self.st.list_memories(owner, prof)}
        waiting = {(p["text"] or "").lower() for p in self.st.list_proposals(owner, prof) if p["kind"] == "memory"}
        ids = []
        for i, piece in enumerate(pieces):
            key = (owner, prof, _norm(piece).lower())
            label = clip(_norm(piece), 80)
            if key[2] in mems:
                self._count("notes", "known", label, "Shiel already remembers this.")
                continue
            if key[2] in waiting or key in self.memory_seen:
                self._count("notes", "waiting", label, "Already pending review.")
                continue
            self.memory_seen.add(key)
            if self.write:
                origin = {"source": self.src, "label": self.label, "file": m.get("file")}
                if len(pieces) > 1:
                    origin["part"] = [i + 1, len(pieces)]
                p, how = self.st.add_proposal(owner, prof, "memory", {"text": piece, "origin": origin})
                if how == "new":
                    ids.append(p["id"])
            self._count("notes", "new", label)
        if self.write:
            self._remember(owner, self.src, "memory", sid, h, ",".join(map(str, ids)) or None)

    # -- skills and commands -> drafts waiting for the person's OK, never switched on before
    def _skill(self, owner, k, kind="skill"):
        stage = "skills" if kind == "skill" else "commands"
        sid = str(k.get("id") or k.get("name") or "")
        name = clip(str(k.get("name") or sid or kind), 64)
        body = str(k.get("body") or "")
        if not sid or not body.strip():
            return self._count(stage, "skipped", name, "It has no instructions.")
        if len(body) > SKILL_BODY_CHARS:
            return self._count(stage, "skipped", name, f"Its instructions are over {SKILL_BODY_CHARS} characters.")
        files, size = {}, 0
        for rel, text in sorted((k.get("files") or {}).items()):
            rel = safe_rel(rel)
            if rel and isinstance(text, str) and size + len(text) <= SKILL_FILES_BYTES:
                files[rel] = text
                size += len(text)
        h = digest({"name": name, "body": body, "files": files, "description": k.get("description")})
        old_h, fid = self._mapped(owner, self.src, kind, sid)
        if old_h == h:
            return self._count(stage, "unchanged", name)
        status = "updated" if old_h else "new"
        if self.write:
            desc = clip(str(k.get("description") or ""), 1024)
            payload = {"text": clip(f"{name}: {desc}" if desc else name, 300), "name": name, "description": desc,
                       "body": body, "files": files, "skill_kind": kind,
                       "origin": {"source": self.src, "label": self.label, "id": sid, **({"hub": k["hub"]} if k.get("hub") else {})}}
            prev = self.st.get_proposal(owner, int(fid)) if fid and str(fid).isdigit() else None
            if prev and prev["status"] == "pending":
                with self.st.lock:
                    self.st.db.execute("UPDATE proposals SET payload=? WHERE owner=? AND id=?",
                                       (json.dumps(payload, ensure_ascii=False), owner, prev["id"]))
                pid = prev["id"]
            else:
                p, _ = self.st.add_proposal(owner, None, "skill", payload)
                pid = p["id"]
            self._remember(owner, self.src, kind, sid, h, pid)
        self._count(stage, status, name)

    def _command(self, owner, k):
        return self._skill(owner, k, "command")

    # -- MCP servers -> added switched off, unchecked, without secrets
    def _server(self, owner, s):
        sid = str(s.get("id") or s.get("name") or "")
        name = clip(str(s.get("name") or sid or "server"), 60)
        url, command = s.get("url"), s.get("command")
        spec = {"url": url, "command": command, "args": [str(a) for a in s.get("args") or []][:40],
                "transport": s.get("transport"), "needs": sorted({str(n)[:64] for n in s.get("needs") or []})[:8]}
        h = digest(spec)
        old_h, fid = self._mapped(owner, self.src, "server", sid)
        cur = self.cx._server(owner, fid) if (self.cx and fid) else None
        if old_h == h and cur:
            return self._count("servers", "unchanged", name)
        if old_h and not cur:
            return self._count("servers", "deleted", name, "You removed it in Shiel, so it wasn't added again.")
        if cur and (cur.get("enabled") or cur.get("status") not in ("unchecked", "needs_auth")):
            if self.write:
                self._remember(owner, self.src, "server", sid, h, fid)
            return self._count("servers", "kept", name, "You've already set it up in Shiel, so it was left as it is.")
        if not self.cx:
            return self._count("servers", "skipped", name, "Connectors aren't available here.")
        if command and not url:
            if not self.can_stdio:
                return self._count("servers", "skipped", name, "It runs a program on the server computer. Only an admin "
                                   "can add that kind; ask them, or add a web address version of it in Connectors.")
            body = {"stdio": {"command": str(command), "args": spec["args"]}}
        elif url:
            from shiel.mcp import mcp_client
            try:
                mcp_client.check_url(url, self.can_private)
            except Exception as e:  # noqa: BLE001  (McpError: not https, or a private address)
                return self._count("servers", "skipped", name, f"{str(e).rstrip('.')}.")
            body = {"url": str(url), "transport": spec["transport"] if spec["transport"] in ("http", "sse") else None}
        else:
            return self._count("servers", "skipped", name, "It has neither a web address nor a command.")
        if not cur and len(self.cx._servers(owner)) >= 40:
            return self._count("servers", "skipped", name, "You already have the most servers Shiel allows (40).")
        body.update(title=name, id=name, ref=f"import:{self.src}", needs=spec["needs"],
                    description=f"Imported from {self.label}. Check it, then switch it on.")
        if self.write:
            if cur:
                self.cx.remove_server(owner, fid)
            try:
                doc = self.cx.add_server(owner, self.email, body, enabled=False)
            except Exception as e:  # noqa: BLE001  (ConnectorError, McpError)
                return self._count("servers", "skipped", name, str(e))
            self._remember(owner, self.src, "server", sid, h, doc["id"])
        self._count("servers", "updated" if cur else "new", name)

    # -- scheduled prompts -> routine suggestions waiting for the person's OK, switched off until then
    def _routine(self, owner, r):
        """One proposal of kind "routine" (flagged: imported text is untrusted) per source job. A changed
        job updates its suggestion while it waits; once the person has said OK or turned it down, it is
        left as it is."""
        sid = str(r.get("id") or "")
        prompt = str(r.get("prompt") or "").strip()
        title = routines_mod.clean_title(r.get("name")) or routines_mod.clean_title(prompt) or "Routine"
        if not sid or not prompt:
            return self._count("routines", "skipped", title, "It has no prompt.")
        warnings = [clip(str(w), 200) for w in r.get("warnings") or [] if w][:10]
        if len(prompt) > routines_mod.ROUTINE_TEXT_CHARS:
            prompt = prompt[:routines_mod.ROUTINE_TEXT_CHARS].rstrip()
            warnings.append(f"Its prompt was cut to {routines_mod.ROUTINE_TEXT_CHARS:,} characters.")
        sched, _ = routines_mod.validate(r["schedule"], "routine") if r.get("schedule") else (None, [])
        tz = _zone(r.get("tz")) or self.tz
        note = clip(str(r.get("note") or "").strip(), 200)
        if sched and routines_mod.next_after(sched, tz, time.time()) is None:
            sched, note = None, f"The time {self.label} had for this has passed. Choose a time"
        if sched is None and not note:
            note = f"{self.label} ran this on a schedule Shiel doesn't have. Choose a time"
        h = digest({k: r.get(k) for k in ("name", "prompt", "schedule", "note", "tz", "enabled_in_source", "warnings")})
        old_h, fid = self._mapped(owner, self.src, "routine", sid)
        if old_h == h:
            return self._count("routines", "unchanged", title)
        prev = self.st.get_proposal(owner, int(fid)) if fid and str(fid).isdigit() else None
        if old_h and not (prev and prev["status"] == "pending"):
            if prev and prev["status"] == "approved":
                return self._count("routines", "kept", title, "You've already started it in Shiel, so it was left as "
                                                              "it is.")
            return self._count("routines", "deleted", title, "You turned it down in Shiel, so it wasn't suggested again.")
        dedupe = f"{self.src}:{sid}"
        if prev is None:   # waiting from an earlier import the map doesn't know about
            prev = next((p for p in self.st.list_proposals(owner) if p["kind"] in ("routine", "reminder")
                         and isinstance(p["payload"], dict) and p["payload"].get("dedupe") == dedupe), None)
        describe = routines_mod.describe(sched, tz) if sched else "No time set"
        payload = {"kind": "routine", "title": title, "text": prompt, "schedule": sched, "tz": tz,
                   "mode": "balanced", "web": True, "quiet_ok": True, "problems": [note] if sched is None else [],
                   "describe": describe, "upcoming": [], "source": {"kind": "import", "from": self.src, "id": sid},
                   "enabled_in_source": r.get("enabled_in_source") is not False, "warnings": warnings,
                   "dedupe": dedupe}
        status = "updated" if prev and prev["status"] == "pending" else "new"
        if self.write:
            if status == "updated":
                with self.st.lock:
                    self.st.db.execute("UPDATE proposals SET payload=?, flagged=1 WHERE owner=? AND id=?",
                                       (json.dumps(payload, ensure_ascii=False), owner, prev["id"]))
                pid = prev["id"]
            else:
                prof = self._profile_for(owner, r["profile"]) if r.get("profile") else None
                p, _ = self.st.add_proposal(owner, prof, "routine", payload, flagged=True)
                pid = p["id"]
            self._remember(owner, self.src, "routine", sid, h, pid)
        self._count("routines", status, title, note if sched is None else None, describe=describe, warnings=warnings)


def approve_skill(connectors):
    """store.Store.approvers["skill"]: installs an imported skill or command the person said OK to."""
    def approve(owner, p):
        pl = p.get("payload") or {}
        kind = "command" if pl.get("skill_kind") == "command" else "skill"
        body = str(pl.get("body") or "")
        origin = pl.get("origin") if isinstance(pl.get("origin"), dict) else {}
        source = {"imported": {k: origin[k] for k in ("source", "label", "id", "hub") if origin.get(k)}}
        if kind == "skill":
            from shiel.mcp import connectors as cx_mod
            fields, rest = cx_mod.frontmatter(body)
            if not fields.get("name"):   # a SKILL.md needs front matter with a name and a description
                body = cx_mod.skill_md(cx_mod.slug(pl.get("name") or "skill", "skill"),
                                       pl.get("description") or "", rest or body)
        files = {("SKILL.md" if kind == "skill" else "COMMAND.md"): body.encode()}
        for rel, text in (pl.get("files") or {}).items():
            if safe_rel(rel) and isinstance(text, str):
                files[safe_rel(rel)] = text.encode()
        old = next((s for s in connectors._skills(owner) if s.get("source") == source), None)
        try:
            doc = connectors._write_skill(owner, {"source": source, "name": pl.get("name"),
                                                  "description": pl.get("description")}, files,
                                          kind=kind, replace_id=old["id"] if old else None)
        except Exception as e:  # noqa: BLE001  (ConnectorError)
            raise ValueError(str(e)) from None
        return connectors.public_skill(doc)
    return approve


# ------------------------------------------------------------------ jobs
def reader(key):
    mod, _ = SOURCES.get(key, (None, None))
    if not mod:
        raise ImportProblem("Importing from that app isn't available yet.")
    return importlib.import_module(mod)


class Job:
    def __init__(self, jid, owner, source, folder):
        self.id, self.owner, self.source, self.folder = jid, owner, source, folder
        self.state = "reading"        # reading | ready | importing | done | error | stopped
        self.progress = {"stage": "reading", "done": 0, "total": 0}
        self.preview = self.result = self.error = None
        self.file_name = None
        self.upload = None            # the received file (kept so the job can be read again)
        self.server_path = None
        self.accounts = None          # source user id -> account, once an admin chose; None = not chosen
        self.tz = None                # the page's zone, for imported routines that don't name one
        self.stop = threading.Event()
        self.bundle = None
        self.created = self.changed = time.time()

    def public(self):
        return {"id": self.id, "source": self.source, "label": SOURCES.get(self.source, (None, self.source))[1],
                "state": self.state, "progress": self.progress, "preview": self.preview, "result": self.result,
                "error": self.error, "file": self.file_name, "created": self.created, "changed": self.changed}

    def save(self):
        self.changed = time.time()
        try:
            with open(os.path.join(self.folder, "job.json"), "w") as f:
                json.dump({**self.public(), "owner": self.owner, "upload": self.upload, "server_path": self.server_path,
                           "accounts": self.accounts, "tz": self.tz}, f)
        except OSError:
            pass


class Importer:
    """Import jobs, one at a time per account, each in its own thread. Scratch under data/imports."""

    def __init__(self, store, connectors, data_dir, is_admin, ingest=None, account_exists=None):
        self.st, self.cx, self.is_admin, self.ingest = store, connectors, is_admin, ingest
        self.account_exists = account_exists   # optional email -> bool, to flag mapping targets nobody has
        self.root = os.path.join(data_dir, "imports")
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        self.jobs = {}                # owner -> Job (the latest)
        self.lock = threading.Lock()
        self.slots = threading.Semaphore(2)   # imports running at once on this server
        with store.lock:
            store.db.executescript(SCHEMA)
        if hasattr(store, "approvers") and connectors is not None:
            store.approvers["skill"] = approve_skill(connectors)
        self._load()

    def _load(self):
        """Jobs from before a restart: finished ones are shown again, running ones as interrupted."""
        now = time.time()
        for owner_dir in os.listdir(self.root):
            od = os.path.join(self.root, owner_dir)
            for jid in os.listdir(od) if os.path.isdir(od) else []:
                folder = os.path.join(od, jid)
                try:
                    with open(os.path.join(folder, "job.json")) as f:
                        d = json.load(f)
                except (OSError, ValueError):
                    d = None
                if not d or now - d.get("changed", 0) > KEEP_S:
                    shutil.rmtree(folder, ignore_errors=True)
                    continue
                j = Job(d["id"], d["owner"], d["source"], folder)
                j.state, j.preview, j.result, j.error = d["state"], d.get("preview"), d.get("result"), d.get("error")
                j.progress, j.file_name, j.created = d.get("progress") or j.progress, d.get("file"), d.get("created", now)
                j.upload, j.server_path, j.accounts = d.get("upload"), d.get("server_path"), d.get("accounts")
                j.tz = _zone(d.get("tz"))
                if j.state in ("reading", "importing"):
                    j.state = "interrupted"
                    j.error = ("The server restarted during this import. Start it again: what was already brought in "
                               "is kept and skipped.")
                old = self.jobs.get(j.owner)
                if not old or old.created < j.created:
                    self.jobs[j.owner] = j

    def _owner_dir(self, owner):
        d = os.path.join(self.root, hashlib.sha256(owner.encode()).hexdigest()[:20])
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    def _expire(self):
        """Drop jobs that aren't running and haven't changed for KEEP_S, with their scratch folders (an
        upload and its unpacked copy can be gigabytes). Runs on status checks and new imports, not just
        at startup."""
        now = time.time()
        with self.lock:
            for owner, j in list(self.jobs.items()):
                if j.state not in ("reading", "importing") and now - j.changed > KEEP_S:
                    self.jobs.pop(owner, None)
                    shutil.rmtree(j.folder, ignore_errors=True)

    def current(self, owner):
        self._expire()
        with self.lock:
            return self.jobs.get(owner)

    def _new_job(self, owner, source):
        reader(source)
        self._expire()
        with self.lock:
            old = self.jobs.get(owner)
            if old and old.state in ("reading", "importing"):
                raise ImportProblem("An import is already running for your account. Wait for it to finish, or stop it.")
            if old:
                shutil.rmtree(old.folder, ignore_errors=True)
            jid = hashlib.sha256(os.urandom(16)).hexdigest()[:16]
            folder = os.path.join(self._owner_dir(owner), jid)
            os.makedirs(folder, mode=0o700)
            j = self.jobs[owner] = Job(jid, owner, source, folder)
        return j

    def from_upload(self, owner, email, source, name, stream, length, tz=None):
        if length <= 0:
            raise ImportProblem("The file was empty. Choose the export file again.")
        if length > MAX_UPLOAD:
            raise ImportProblem("That file is over 1 GB. Export just the app's data folder, or ask an admin to "
                                "import it from the server.")
        try:
            free = shutil.disk_usage(self.root).free
        except OSError:
            free = None
        if free is not None and free < length + min(2 * length, MAX_UNPACKED):
            raise ImportProblem("Not enough free disk space on the server for this import. Free some space, or "
                                "export just the app's data folder.")
        j = self._new_job(owner, source)
        j.file_name = clip(os.path.basename(str(name or "upload").replace("\\", "/")), 200) or "upload"
        j.tz = _zone(tz)
        j.upload = os.path.join(j.folder, "upload.bin")
        left = length
        try:
            with open(j.upload, "xb") as f:
                while left > 0:
                    chunk = stream.read(min(CHUNK, left))
                    if not chunk:
                        raise ImportProblem("The upload stopped before the whole file arrived. Try again.")
                    f.write(chunk)
                    left -= len(chunk)
        except (ImportProblem, OSError) as e:
            with self.lock:
                self.jobs.pop(owner, None)
            shutil.rmtree(j.folder, ignore_errors=True)
            if isinstance(e, OSError):
                raise ImportProblem("The server ran out of disk space, so the upload couldn't be saved."
                                    if e.errno == errno.ENOSPC else
                                    "The server couldn't save the upload. Check its disk and folder permissions.") from None
            raise
        self._spawn(j, email, write=False)
        return j

    def from_path(self, owner, email, source, path, tz=None):
        if not self.is_admin(email):
            raise NotAdmin
        path = str(path or "").strip()
        if not path or not os.path.isabs(os.path.expanduser(path)):
            raise ImportProblem("Give the full path of the folder on the server, starting with / (or ~).")
        j = self._new_job(owner, source)
        j.server_path = os.path.expanduser(path)
        j.tz = _zone(tz)
        j.file_name = clip(j.server_path, 200)
        self._spawn(j, email, write=False)
        return j

    def start(self, owner, email, jid, accounts=None, tz=None):
        with self.lock:
            j = self.jobs.get(owner)
            if not j or j.id != jid:
                raise LookupError("That import isn't here any more. Choose the file again.")
            if j.state not in ("ready", "interrupted", "stopped", "done"):
                raise ImportProblem("This import can't be started right now." if j.state != "importing"
                                    else "This import is already running.")
            if accounts is not None:
                if not self.is_admin(email):
                    raise NotAdmin
                j.accounts = {str(k): store_mod.owner_key(v) for k, v in accounts.items()
                              if isinstance(v, str) and v.strip()}
            j.tz = _zone(tz) or j.tz
            j.stop.clear()
            if j.preview is None and j.result is None:
                # Interrupted or stopped while still reading: nothing was previewed or confirmed, so read
                # again and return to the preview instead of writing with the default mapping.
                j.state, j.error = "reading", None
                j.progress = {"stage": "reading", "done": 0, "total": 0}
                j.save()
                read_only = True
            else:
                read_only = False
                j.state, j.error = "importing", None
                j.progress = {"stage": "starting", "done": 0, "total": 0}
                j.save()
        self._spawn(j, email, write=not read_only)
        return j

    def cancel(self, owner, jid):
        with self.lock:
            j = self.jobs.get(owner)
            if not j or j.id != jid:
                return None
            if j.state in ("reading", "importing"):
                j.stop.set()
                return j
            self.jobs.pop(owner, None)
        shutil.rmtree(j.folder, ignore_errors=True)
        return None

    def _spawn(self, j, email, write):
        threading.Thread(target=self._run, args=(j, email, write), daemon=True, name=f"import-{j.id}").start()

    def _read(self, j):
        r = reader(j.source)
        root = os.path.join(j.folder, "root")
        shutil.rmtree(root, ignore_errors=True)
        wanted = getattr(r, "wanted", lambda rel: True)
        optional = getattr(r, "optional", lambda rel: False)
        if j.server_path:
            stats = copy_tree(j.server_path, root, wanted, getattr(r, "prune", lambda rel: False), optional)
        else:
            stats = unpack(j.upload, root, wanted, name=j.file_name, optional=optional)
        if not stats["files"]:
            raise ImportProblem(f"Nothing in that file looks like {SOURCES[j.source][1]} data. Check you chose the "
                                "right file (see the steps above), then try again.")
        bundle = r.read(root, {"max_chats": MAX_CHATS, "max_messages": MAX_MESSAGES})
        bundle.setdefault("source", j.source)
        bundle.setdefault("label", SOURCES[j.source][1])
        if stats.get("left_out"):
            bundle.setdefault("warnings", []).append(
                f"{stats['left_out']} attached file(s) were left out to keep this import under the size limits; "
                "chats that used them say so.")
        if stats["refused"]:
            bundle.setdefault("warnings", []).append(
                f"{len(stats['refused'])} item(s) in the archive were skipped for safety (links or paths outside the folder).")
        return bundle

    def _writer(self, j, email):
        can_admin = bool(self.is_admin(email))
        return Writer(self.st, self.cx, j.owner, email,
                      can_stdio=bool(self.cx and self.cx.can_stdio(email)),
                      can_private=bool(self.cx and self.cx.can_private(email)),
                      ingest=self.ingest, accounts=j.accounts if can_admin else None, can_map=can_admin, tz=j.tz,
                      account_exists=self.account_exists)

    def _run(self, j, email, write):
        with self.slots:
            set_stop(j.stop.is_set)

            def progress(stage, done, total):
                j.progress = {"stage": stage, "done": done, "total": total}
            try:
                try:
                    if j.bundle is None:
                        j.progress = {"stage": "reading", "done": 0, "total": 0}
                        j.bundle = self._read(j)
                    rep = self._writer(j, email).run(j.bundle, write=write, progress=progress,
                                                     should_stop=j.stop.is_set)
                except sqlite3.OperationalError as e:
                    raise reraise_interrupt(e) from None
                if write:
                    j.result = rep
                    j.state = "stopped" if rep.get("stopped") else "done"
                    j.bundle = None   # done with it; a later run reads the file again
                else:
                    stopped = j.stop.is_set() or bool(rep.get("stopped"))
                    if not stopped:
                        j.preview = rep   # a partial preview is never kept: Import again would trust it
                    j.state = "stopped" if stopped else "ready"
            except ImportProblem as e:
                if j.stop.is_set() and "took too long" in str(e):
                    j.state, j.error = "stopped", None
                else:
                    j.state, j.error = "error", str(e)
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"import {j.id}: {type(e).__name__}: {e}\n")
                j.state, j.error = "error", ("Something went wrong while reading this file, so nothing more was "
                                             "imported. Make a fresh export and try again; what was already "
                                             "brought in is kept.")
            j.save()

    # ---------------------------------------------------------------- HTTP
    def handle(self, h, method, path, email, owner, json_body):
        if not path.startswith("/api/import"):
            return False
        try:
            self._route(h, method, path, email, owner, json_body)
        except ImportProblem as e:
            h._json(400, {"error": str(e)})
        except NotAdmin:
            h._json(403, {"error": "Only an admin can do that."})
        except PermissionError:
            h._json(400, {"error": "The server couldn't read or write a file it needs. Check its folder permissions."})
        except LookupError as e:
            h._json(404, {"error": str(e)})
        return True

    def _route(self, h, method, path, email, owner, json_body):
        import urllib.parse
        if method == "GET" and path == "/api/import":
            j = self.current(owner)
            return h._json(200, {"sources": [{"key": k, "label": lbl, "available": bool(mod)}
                                             for k, (mod, lbl) in SOURCES.items()],
                                 "job": j.public() if j else None, "admin": bool(self.is_admin(email)),
                                 "host": hostos.host_kind()})
        if method != "POST":
            return h._json(405, {"error": "Not allowed."})
        if path == "/api/import/upload":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query)
            source = (q.get("source") or [""])[0]
            try:
                length = int(h.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            name = urllib.parse.unquote(h.headers.get("X-File-Name") or "upload")
            if length > MAX_UPLOAD or length <= 0:
                h.close_connection = True
            try:
                j = self.from_upload(owner, email, source, name, h.rfile, length, (q.get("tz") or [None])[0])
            except ImportProblem:
                h.close_connection = True   # the body may be unread; don't reuse the connection
                raise
            return h._json(202, {"job": j.public()})
        body = json_body(16384)
        if body is None:
            return
        body = body if isinstance(body, dict) else {}
        if path == "/api/import/path":
            j = self.from_path(owner, email, str(body.get("source") or ""), body.get("path"), body.get("tz"))
            return h._json(202, {"job": j.public()})
        if path == "/api/import/start":
            acc = body.get("accounts") if isinstance(body.get("accounts"), dict) else None
            j = self.start(owner, email, str(body.get("job") or ""), acc, body.get("tz"))
            return h._json(202, {"job": j.public()})
        if path == "/api/import/cancel":
            j = self.cancel(owner, str(body.get("job") or ""))
            return h._json(200, {"job": j.public() if j else None})
        return h._json(404, {"error": "Not found."})
