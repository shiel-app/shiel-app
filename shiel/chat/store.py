"""Per-account storage for Shiel: settings, chats, uploaded files and memories.

An account is the Cloudflare Access email of the request ("local" when Access is off).
Everything lives under ./data: app.db (sqlite) and files/<account-hash>/<file-id>.

Chats are stored as whole JSON documents with a revision counter. A write must name
the revision it was based on; a stale write is refused so one device never silently
overwrites another's changes (the caller gets the current document back instead).
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from shiel.chat import vault as obsidian

CHAT_ID = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
FILE_ID = re.compile(r"^[A-Za-z0-9_-]{8,40}$")
MAX_CHAT_BYTES = 24 * 1024 * 1024
FILE_QUOTA_BYTES = 2 * 1024 ** 3      # uploads one account may keep (Store.file_quota; 0 = no limit)
MIN_FREE_BYTES = 256 * 1024 ** 2      # uploads are refused once the data disk has less than this free
MAX_SETTINGS_BYTES = 256 * 1024
MEMORY_CHARS = 300
MAX_MEMORIES = 200
OLD_UNFILTERED_ID = "uncensored"   # the Unfiltered profile's id before the rename; Store moves it once

# Cross-chat recall: every chat's words (user text, finished replies, the gist) as rows of chat_msgs,
# searched through the full-text index chat_fts. Bump INDEX_VERSION when index_entries changes: the
# startup backfill then indexes every chat again.
INDEX_VERSION = "1"
INDEX_BODY_CHARS = 20000           # per row; the rest of a very long reply isn't searchable
SEARCH_CHATS = 5
SEARCH_SNIPPETS = 2
SEARCH_OUT_CHARS = 1200
WINDOW_CHARS = 1500
CJK = re.compile(r"[⺀-鿿가-힯豈-﫿\U00020000-\U0002fa1f]")


def branch_walk(messages):
    """(message list, path) for each of a chat's message lists: `messages` (the path on screen), then
    the tails kept with each earlier version of an edited user message (m["alts"][k]["tail"]), at any
    depth. path is the version switches that show that list: [{"id": message id, "n": version}].
    Iterative, so a deeply branched chat can't hit the recursion limit; anything malformed is skipped."""
    todo = [(messages, [])]
    while todo:
        lst, path = todo.pop()
        if not isinstance(lst, list):
            continue
        yield lst, path
        for m in lst:
            if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("alts"), list):
                todo.extend((a["tail"], path + [{"id": m.get("id"), "n": a.get("n")}]) for a in m["alts"]
                            if isinstance(a, dict) and isinstance(a.get("tail"), list))


def branch_lists(messages):
    for lst, _ in branch_walk(messages):
        yield lst


def iter_messages(messages):
    """Every message in a chat, including those in the hidden tails of earlier branches."""
    for lst in branch_lists(messages):
        for m in lst:
            if isinstance(m, dict):
                yield m


ARCHIVE_SNIPPET_CHARS = 280


def _plain(text):
    """Markdown to one line of plain words (code fences dropped, link text kept)."""
    t = re.sub(r"```.*?(```|$)", " ", str(text or ""), flags=re.S)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"^[#>\-*+\s]+", "", t, flags=re.M)
    t = re.sub(r"[*_`~|]+", "", t)
    return re.sub(r"\s+", " ", t).strip()


def index_entries(doc):
    """What of a chat is searchable: [(msg id, role, at, body, path)]. The user's words and the finished
    replies (on screen, earlier versions of a message, and in hidden branch tails), plus the chat's gist.
    Never reasoning, tool calls or tool output."""
    out = []

    def add(mid, role, at, body, path):
        if isinstance(body, str) and body.strip():
            out.append((mid if isinstance(mid, str) else None, role,
                        at if isinstance(at, (int, float)) else None, body[:INDEX_BODY_CHARS], path))
    for lst, path in branch_walk(doc.get("messages")):
        for m in lst:
            if not isinstance(m, dict):
                continue
            role, mid = m.get("role"), m.get("id")
            key = "text" if role == "user" else "content" if role == "assistant" else None
            if not key or (role == "assistant" and m.get("streaming")):
                continue
            add(mid, role, m.get("at"), m.get(key), path)
            for a in m.get("alts") or []:   # earlier versions of this message (their own words)
                if isinstance(a, dict) and a.get(key) != m.get(key):
                    add(mid, role, a.get("at"), a.get(key), path + [{"id": mid, "n": a.get("n")}])
    if isinstance(doc.get("gist"), str):
        add(None, "gist", None, doc["gist"], [])
    return out


def search_terms(query):
    """(terms for the trigram index, short terms for a plain substring match) from what the model asked.
    Each term is matched as a quoted string, so nothing in the query can be read as search syntax.
    A long run of Chinese/Japanese/Korean (written without spaces) is split into overlapping 3-character
    pieces, so a phrase still finds the words it shares with a chat."""
    words = re.findall(r"[^\s\"'“”‘’`,，、。.!?！？;；:：()（）\[\]{}<>《》*^+\-|/\\~]+", str(query or ""))
    long_, short = [], []
    for w in words[:16]:
        if CJK.search(w) and len(w) > 4:
            long_ += [w[i:i + 3] for i in range(0, len(w) - 2)][:8]
        elif len(w) >= 3:
            long_.append(w)
        else:
            short.append(w)
    dedupe = lambda xs: list(dict.fromkeys(x.lower() for x in xs))[:16]  # noqa: E731
    return dedupe(long_), dedupe(short)


def _snippet(body, terms, width=80):
    """About `width` characters of body around the first term it contains, on one line."""
    flat = re.sub(r"\s+", " ", body).strip()
    low = flat.lower()
    hits = [i for i in (low.find(t) for t in terms) if i >= 0]
    at = min(hits) if hits else 0
    start = max(0, at - width // 3)
    end = min(len(flat), start + width)
    start = max(0, end - width)
    return ("…" if start else "") + flat[start:end].strip() + ("…" if end < len(flat) else "")


def _day(ms):
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ms) / 1000))
    except (TypeError, ValueError, OverflowError, OSError):
        return "date unknown"


def chat_profile(doc):
    """The profile id a chat belongs to. Chats from before profiles had a per-reply Unfiltered
    switch: they count as "unfiltered" if their latest finished reply used it, else the first profile (None)."""
    if isinstance(doc.get("profile"), str):
        return doc["profile"]
    replies = [m for m in doc.get("messages") or [] if isinstance(m, dict) and m.get("role") == "assistant"
               and not m.get("streaming")]
    return "unfiltered" if replies and replies[-1].get("lora") else None


class Conflict(Exception):
    def __init__(self, current):
        self.current = current


class Gone(Exception):
    """put_chat: the client edited a saved chat (base_rev > 0) that no longer exists (deleted elsewhere)."""


def owner_key(email):
    return (email or "local").strip().lower()


def _archived_at(doc):
    """When (ms) a chat doc was archived: a positive number, else 0."""
    at = doc.get("archived")
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0 else 0.0


class StorageFull(ValueError):
    """An upload would take an account past its storage allowance, or the disk is nearly full.
    The message is for the person."""


class Store:
    def __init__(self, root, *, vault_root=None):
        self.root = root
        self.file_quota = FILE_QUOTA_BYTES   # bytes of uploads per account; the server sets it from "upload_quota_mb"
        self._owner_locks = {}               # owner -> RLock held while that account's vault folder is read or written
        self._owner_locks_guard = threading.Lock()
        self.vault_root = Path(vault_root) if vault_root else Path(root) / "vaults"
        self._vault_failed = {}   # owner -> when ensure_vault last failed (retried after 5 minutes)
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.umask(0o077)  # chats and uploads are private to this user account
        self.files_dir = os.path.join(root, "files")
        os.makedirs(self.files_dir, mode=0o700, exist_ok=True)
        self.lock = threading.RLock()
        # kind -> fn(owner, proposal) -> result: what approving a proposal of another kind does (an
        # imported skill is installed by importer.approve_skill). ValueError: a message for the user.
        self.approvers = {}
        self.db = sqlite3.connect(os.path.join(root, "app.db"), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                owner TEXT PRIMARY KEY, doc TEXT NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS chats (
                owner TEXT NOT NULL, id TEXT NOT NULL, doc TEXT NOT NULL, title TEXT,
                created REAL, updated REAL, pinned INTEGER DEFAULT 0, rev INTEGER NOT NULL,
                PRIMARY KEY (owner, id));
            CREATE TABLE IF NOT EXISTS files (
                owner TEXT NOT NULL, id TEXT NOT NULL, name TEXT, mime TEXT, kind TEXT,
                size INTEGER, created REAL, meta TEXT, PRIMARY KEY (owner, id));
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, profile TEXT NOT NULL,
                text TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS memories_owner ON memories(owner, profile);
            CREATE TABLE IF NOT EXISTS vaults (
                owner TEXT PRIMARY KEY, doc TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS code_installs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, at REAL NOT NULL,
                session TEXT, command TEXT, target TEXT, outcome TEXT);
            CREATE TABLE IF NOT EXISTS code_sessions (
                session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT, created REAL NOT NULL,
                agent TEXT NOT NULL DEFAULT 'qwen', parent TEXT);
            CREATE INDEX IF NOT EXISTS code_sessions_owner ON code_sessions(owner);
            -- what a person did to a Code session in the sidebar (the agent keeps its own title and
            -- history): pinned, renamed (title), archived (when, ms; 0 = not)
            CREATE TABLE IF NOT EXISTS code_meta (
                session_id TEXT PRIMARY KEY, pinned INTEGER NOT NULL DEFAULT 0, title TEXT,
                archived REAL NOT NULL DEFAULT 0);
            -- Who may use a Code project (a folder in projects.json): its owner, and shared: a JSON
            -- list of account emails, or ["*"] for everyone ("group:<name>" entries are reserved for
            -- groups later). A project with no row is from before owners: everyone may use it.
            CREATE TABLE IF NOT EXISTS code_projects (
                path TEXT PRIMARY KEY, owner TEXT, shared TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_msgs (
                rowid INTEGER PRIMARY KEY, owner TEXT NOT NULL, profile TEXT, chat_id TEXT NOT NULL,
                msg_id TEXT, role TEXT NOT NULL, at REAL, body TEXT NOT NULL, path TEXT);
            CREATE INDEX IF NOT EXISTS chat_msgs_chat ON chat_msgs(owner, chat_id);
            CREATE TABLE IF NOT EXISTS chat_index (
                owner TEXT NOT NULL, chat_id TEXT NOT NULL, hash TEXT, PRIMARY KEY (owner, chat_id));
            -- Things Shiel (or later an import, or a team library) suggests keeping, waiting for a
            -- person's OK. kind is open-ended (memory | forget | skill | ...), payload is JSON for it,
            -- target_id what it acts on (a memory id for forget). flagged: it came up while outside
            -- material (web pages, apps) was in play, so it may carry a planted instruction.
            CREATE TABLE IF NOT EXISTS proposals (
                id INTEGER PRIMARY KEY, owner TEXT NOT NULL, profile TEXT, kind TEXT NOT NULL,
                payload TEXT NOT NULL, target_id TEXT, source_chat TEXT, source_msg TEXT,
                flagged INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', created REAL NOT NULL, decided REAL);
            CREATE INDEX IF NOT EXISTS proposals_owner ON proposals(owner, status);
            -- Routines and reminders (shiel/chat/routines.py). doc is the routine document; enabled and
            -- next_at are copied out for the scheduler. A once reminder that has fired keeps its row,
            -- enabled 0 and last.status done, so Settings can list it under Earlier.
            CREATE TABLE IF NOT EXISTS routines (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, doc TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1, next_at REAL, created REAL NOT NULL, updated REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS routines_due ON routines(enabled, next_at);
            CREATE INDEX IF NOT EXISTS routines_owner ON routines(owner);
            -- The to-do list, per account. done: when it was checked off (ms), NULL while open.
            CREATE TABLE IF NOT EXISTS todos (
                id INTEGER PRIMARY KEY, owner TEXT NOT NULL, text TEXT NOT NULL, done REAL,
                created REAL NOT NULL, source_chat TEXT);
            CREATE INDEX IF NOT EXISTS todos_owner ON todos(owner, done);
        """)
        self.fts = self._make_fts()
        if "profile" not in [r[1] for r in self.db.execute("PRAGMA table_info(chats)")]:
            self.db.execute("ALTER TABLE chats ADD COLUMN profile TEXT")
        # archived: when (ms) the chat was put away, 0 while it is in the sidebar
        if "archived" not in [r[1] for r in self.db.execute("PRAGMA table_info(chats)")]:
            # one transaction (DDL is transactional in SQLite): killed midway, the column is gone too and
            # the migration runs again, instead of leaving it present with the backfill half done
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("ALTER TABLE chats ADD COLUMN archived REAL NOT NULL DEFAULT 0")
                for owner, cid, raw in self.db.execute("SELECT owner, id, doc FROM chats").fetchall():
                    try:
                        at = json.loads(raw).get("archived")
                    except ValueError:
                        continue
                    if isinstance(at, (int, float)) and at > 0:
                        self.db.execute("UPDATE chats SET archived=? WHERE owner=? AND id=?", (at, owner, cid))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        # Code sessions from before other agents: all Qwen Code's
        if "agent" not in [r[1] for r in self.db.execute("PRAGMA table_info(code_sessions)")]:
            self.db.execute("ALTER TABLE code_sessions ADD COLUMN agent TEXT NOT NULL DEFAULT 'qwen'")
        # the session that started a sub-session (code_subsessions); NULL for every other session
        if "parent" not in [r[1] for r in self.db.execute("PRAGMA table_info(code_sessions)")]:
            self.db.execute("ALTER TABLE code_sessions ADD COLUMN parent TEXT")
        # chats from before profiles: file them under the profile they'll continue with
        for owner, cid, raw in self.db.execute("SELECT owner, id, doc FROM chats WHERE profile IS NULL").fetchall():
            try:
                pid = chat_profile(json.loads(raw))
            except ValueError:
                continue
            if pid:
                self.db.execute("UPDATE chats SET profile=? WHERE owner=? AND id=?", (pid, owner, cid))
        self._rename_profile(OLD_UNFILTERED_ID, "unfiltered")

    def _make_fts(self):
        """The full-text index over chat_msgs.body, kept in step by triggers. Tokenizer: trigram (any
        3 characters in a row), because users write in Chinese as well as English: unicode61 would read
        a whole unspaced Chinese sentence as one word, and porter stemming is English-only. Trigram finds
        any word of 3+ characters in any script, and substrings ("invoice" in "invoices"); terms of 1-2
        characters fall back to a plain substring match (search_chats). Without FTS5 trigram support
        (SQLite < 3.34) search still works by substring alone."""
        try:
            self.db.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS chat_fts USING fts5(
                    body, content='chat_msgs', content_rowid='rowid', tokenize='trigram case_sensitive 0');
                CREATE TRIGGER IF NOT EXISTS chat_msgs_ai AFTER INSERT ON chat_msgs BEGIN
                    INSERT INTO chat_fts(rowid, body) VALUES (new.rowid, new.body); END;
                CREATE TRIGGER IF NOT EXISTS chat_msgs_ad AFTER DELETE ON chat_msgs BEGIN
                    INSERT INTO chat_fts(chat_fts, rowid, body) VALUES ('delete', old.rowid, old.body); END;
                CREATE TRIGGER IF NOT EXISTS chat_msgs_au AFTER UPDATE ON chat_msgs BEGIN
                    INSERT INTO chat_fts(chat_fts, rowid, body) VALUES ('delete', old.rowid, old.body);
                    INSERT INTO chat_fts(rowid, body) VALUES (new.rowid, new.body); END;
            """)
            return True
        except sqlite3.OperationalError as e:
            import sys
            sys.stderr.write(f"store: no full-text index ({e}); chat search uses substring matching\n")
            return False

    def _rename_profile(self, old, new):
        """Moves settings, chats and memories filed under profile id old to new (once; then a no-op)."""
        with self.lock:
            for owner, raw in self.db.execute("SELECT owner, doc FROM settings WHERE doc LIKE ?",
                                              (f'%"{old}"%',)).fetchall():
                try:
                    doc = json.loads(raw)
                except ValueError:
                    continue
                for p in doc.get("profiles") or []:
                    if isinstance(p, dict) and p.get("id") == old:
                        p["id"] = new
                        if p.get("name") == old.capitalize():
                            p["name"] = new.capitalize()
                d = doc.get("defaults")
                if isinstance(d, dict) and d.get("profile") == old:
                    d["profile"] = new
                self.db.execute("UPDATE settings SET doc=? WHERE owner=?", (json.dumps(doc, ensure_ascii=False), owner))
            for owner, cid, raw in self.db.execute("SELECT owner, id, doc FROM chats WHERE profile=?", (old,)).fetchall():
                try:
                    doc = json.loads(raw)
                except ValueError:
                    doc = None
                if isinstance(doc, dict) and doc.get("profile") == old:
                    doc["profile"] = new
                    raw = json.dumps(doc, ensure_ascii=False)
                self.db.execute("UPDATE chats SET profile=?, doc=? WHERE owner=? AND id=?", (new, raw, owner, cid))
            self.db.execute("UPDATE memories SET profile=? WHERE profile=?", (new, old))
            self.db.execute("UPDATE chat_msgs SET profile=? WHERE profile=?", (new, old))

    # ------------------------------------------------------------ settings
    def get_settings(self, owner):
        with self.lock:
            row = self.db.execute("SELECT doc, updated FROM settings WHERE owner=?", (owner,)).fetchone()
        doc = json.loads(row[0]) if row else {}
        doc["_updated"] = row[1] if row else 0
        return doc

    def put_settings(self, owner, patch):
        """Merges top-level keys of patch into the stored settings (a None value deletes the key)."""
        with self.lock:
            cur = self.get_settings(owner)
            cur.pop("_updated", None)
            for k, v in patch.items():
                if k.startswith("_"):
                    continue
                if v is None:
                    cur.pop(k, None)
                else:
                    cur[k] = v
            raw = json.dumps(cur, ensure_ascii=False)
            if len(raw) > MAX_SETTINGS_BYTES:
                raise ValueError("settings are too large")
            now = time.time()
            self.db.execute("INSERT INTO settings(owner, doc, updated) VALUES(?,?,?) "
                            "ON CONFLICT(owner) DO UPDATE SET doc=excluded.doc, updated=excluded.updated",
                            (owner, raw, now))
        cur["_updated"] = now
        return cur

    # ------------------------------------------------------------ chats
    def list_chats(self, owner):
        with self.lock:
            # replied: it has a finished reply somewhere (from the search index), so it can be saved as a skill
            rows = self.db.execute("SELECT id, title, created, updated, pinned, rev, profile, EXISTS(SELECT 1 FROM "
                                   "chat_msgs m WHERE m.owner=chats.owner AND m.chat_id=chats.id AND m.role='assistant'), archived "
                                   "FROM chats WHERE owner=? ORDER BY updated DESC", (owner,)).fetchall()
        return [{"id": r[0], "title": r[1], "created": r[2], "updated": r[3], "pinned": bool(r[4]), "rev": r[5],
                 "profile": r[6], "replied": bool(r[7]), "archived": r[8] or 0} for r in rows]

    def archive_digest(self, owner):
        """{chat id: {"turns": messages the person sent, "snippet": a plain-text taste of it}} for the
        archived chats, for the Archive page's cards. The snippet is the first reply (else the first
        message), with markdown marks taken out."""
        with self.lock:
            ids = [r[0] for r in self.db.execute("SELECT id FROM chats WHERE owner=? AND archived>0", (owner,))]
        out = {}
        for cid in ids:      # one chat at a time: a chat can be megabytes and an account can have hundreds
            with self.lock:
                row = self.db.execute("SELECT doc FROM chats WHERE owner=? AND id=? AND archived>0", (owner, cid)).fetchone()
            if not row:
                continue
            try:
                doc = json.loads(row[0])
            except ValueError:
                continue
            del row
            msgs = [m for m in (doc.get("messages") or []) if isinstance(m, dict)]
            users = [m for m in msgs if m.get("role") == "user"]
            first = next((m.get("content") for m in msgs if m.get("role") == "assistant" and isinstance(m.get("content"), str)
                          and m["content"].strip()), None) or next((m.get("text") for m in users if isinstance(m.get("text"), str)), "")
            out[doc.get("id")] = {"turns": len(users), "snippet": _plain(first)[:ARCHIVE_SNIPPET_CHARS]}
        return out

    def get_chat(self, owner, chat_id):
        with self.lock:
            row = self.db.execute("SELECT doc, rev FROM chats WHERE owner=? AND id=?", (owner, chat_id)).fetchone()
        if not row:
            return None
        doc = json.loads(row[0])
        doc["rev"] = row[1]
        return doc

    def _write(self, owner, doc, rev):
        doc["rev"] = rev
        raw = json.dumps(doc, ensure_ascii=False)
        if len(raw) > MAX_CHAT_BYTES:
            raise ValueError("this chat is too large to save")
        self.db.execute(
            "INSERT INTO chats(owner, id, doc, title, created, updated, pinned, rev, profile, archived) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(owner, id) DO UPDATE SET doc=excluded.doc, title=excluded.title, "
            "updated=excluded.updated, pinned=excluded.pinned, rev=excluded.rev, profile=excluded.profile, "
            "archived=excluded.archived",
            (owner, doc["id"], raw, doc.get("title"), doc.get("created"), doc.get("updated"),
             1 if doc.get("pinned") else 0, rev, chat_profile(doc), _archived_at(doc)))
        self.index_chat(owner, doc)
        return doc

    def put_chat(self, owner, doc, base_rev):
        """Saves a client's version of a chat. base_rev is the revision it was edited from
        (None/0 for a new chat). Raises Conflict(current) when the stored chat has moved on, and Gone when
        base_rev says the client had saved it but it was deleted since (it is not silently recreated)."""
        if not isinstance(doc, dict) or not CHAT_ID.match(str(doc.get("id", ""))):
            raise ValueError("bad chat id")
        if not isinstance(doc.get("messages"), list):
            raise ValueError("chat has no message list")
        doc = {k: v for k, v in doc.items() if k not in ("rev", "named")}
        doc.setdefault("created", time.time() * 1000)
        doc["updated"] = doc.get("updated") or time.time() * 1000
        with self.lock:
            cur = self.get_chat(owner, doc["id"])
            if cur is None and (base_rev or 0) > 0:
                raise Gone()
            # behind only by the server naming the chat: not a change from another device
            if cur is not None and (base_rev or 0) != cur["rev"] and not self._only_named_since(cur, base_rev or 0):
                raise Conflict(cur)
            # a page that hasn't seen the server's title yet still has its placeholder: keep the server's
            if cur is not None and doc.get("autoTitle") and not cur.get("autoTitle") and cur.get("title"):
                doc["title"] = cur["title"]
                del doc["autoTitle"]
            return self._write(owner, doc, (cur["rev"] if cur else 0) + 1)

    @staticmethod
    def _only_named_since(cur, rev):
        """doc["named"] = [first, last]: the revisions after `first` up to `last` only set the title and
        gist (update_chat with naming=True)."""
        named = cur.get("named")
        return isinstance(named, list) and named[1] == cur["rev"] and 0 < named[0] <= rev < cur["rev"]

    def update_chat(self, owner, chat_id, fn, naming=False):
        """Server-side change: fn(doc) edits the stored chat in place. Returns the new doc or None.
        naming: fn only sets the title and gist, so a page one step behind may still save over it."""
        with self.lock:
            cur = self.get_chat(owner, chat_id)
            if cur is None:
                return None
            if fn(cur) is False:
                return cur
            if naming:
                since = cur.get("named")
                first = since[0] if isinstance(since, list) and since[1] == cur["rev"] else cur["rev"]
                cur["named"] = [first, cur["rev"] + 1]
            return self._write(owner, cur, cur["rev"] + 1)

    def delete_chat(self, owner, chat_id):
        """Deletes a chat, and the uploads only it used (a file another chat, a profile or a routine
        still refers to is kept)."""
        with self.lock:
            row = self.db.execute("SELECT doc FROM chats WHERE owner=? AND id=?", (owner, chat_id)).fetchone()
            mine = self._files_in(owner, row[0]) if row else []
            self.db.execute("DELETE FROM chats WHERE owner=? AND id=?", (owner, chat_id))
            self.db.execute("DELETE FROM chat_msgs WHERE owner=? AND chat_id=?", (owner, chat_id))
            self.db.execute("DELETE FROM chat_index WHERE owner=? AND chat_id=?", (owner, chat_id))
            for fid in mine:
                if not self._file_in_use(owner, fid):
                    self.delete_file(owner, fid)

    def delete_all_chats(self, owner):
        """Deletes every chat of the account and its uploads, except files a profile or routine uses."""
        with self.lock:
            self.db.execute("DELETE FROM chats WHERE owner=?", (owner,))
            self.db.execute("DELETE FROM chat_msgs WHERE owner=?", (owner,))
            self.db.execute("DELETE FROM chat_index WHERE owner=?", (owner,))
            for (fid,) in self.db.execute("SELECT id FROM files WHERE owner=?", (owner,)).fetchall():
                if not self._file_in_use(owner, fid):
                    self.delete_file(owner, fid)

    def _files_in(self, owner, raw):
        """The ids of this account's uploads that the JSON text raw mentions."""
        ids = [r[0] for r in self.db.execute("SELECT id FROM files WHERE owner=?", (owner,))]
        return [fid for fid in ids if fid in raw]

    def _file_in_use(self, owner, fid):
        """True if a chat, the settings (profile files) or a routine of the account still names the upload."""
        for sql in ("SELECT 1 FROM chats WHERE owner=? AND instr(doc, ?)>0 LIMIT 1",
                    "SELECT 1 FROM settings WHERE owner=? AND instr(doc, ?)>0 LIMIT 1",
                    "SELECT 1 FROM routines WHERE owner=? AND instr(doc, ?)>0 LIMIT 1"):
            if self.db.execute(sql, (owner, fid)).fetchone():
                return True
        return False

    def delete_file(self, owner, fid):
        """Removes an upload's row and its bytes and extracted text from disk. True if it existed."""
        if not FILE_ID.match(fid or ""):
            return False
        with self.lock:
            cur = self.db.execute("DELETE FROM files WHERE owner=? AND id=?", (owner, fid))
        d = self._owner_dir(owner)
        for name in (fid, fid + ".txt"):
            try:
                os.unlink(os.path.join(d, name))
            except OSError:
                pass
        return cur.rowcount > 0

    # ------------------------------------------------------------ cross-chat search
    def index_chat(self, owner, doc):
        """Brings a chat's rows in chat_msgs (and so chat_fts) up to date with doc. Skipped when the
        searchable text and profile are unchanged since the last time (a hash), so the many saves that
        only touch titles, pins, steps or streaming state cost one small lookup. Never raises: search
        is a convenience and must not stop a chat from saving (the backfill retries a failed one)."""
        cid = doc.get("id")
        try:
            entries = index_entries(doc)
            prof = chat_profile(doc)
            digest = INDEX_VERSION + ":" + hashlib.sha1(json.dumps(
                [prof, entries], ensure_ascii=False, default=str).encode()).hexdigest()
            with self.lock:
                row = self.db.execute("SELECT hash FROM chat_index WHERE owner=? AND chat_id=?", (owner, cid)).fetchone()
                if row and row[0] == digest:
                    return False
                self.db.execute("SAVEPOINT idx")
                try:
                    self.db.execute("DELETE FROM chat_msgs WHERE owner=? AND chat_id=?", (owner, cid))
                    self.db.executemany(
                        "INSERT INTO chat_msgs(owner, profile, chat_id, msg_id, role, at, body, path) VALUES(?,?,?,?,?,?,?,?)",
                        [(owner, prof, cid, mid, role, at, body, json.dumps(path) if path else None)
                         for mid, role, at, body, path in entries])
                    self.db.execute("INSERT INTO chat_index(owner, chat_id, hash) VALUES(?,?,?) "
                                    "ON CONFLICT(owner, chat_id) DO UPDATE SET hash=excluded.hash", (owner, cid, digest))
                    self.db.execute("RELEASE idx")
                except BaseException:
                    self.db.execute("ROLLBACK TO idx")
                    self.db.execute("RELEASE idx")
                    raise
            return True
        except Exception as e:  # noqa: BLE001
            import sys
            sys.stderr.write(f"store: couldn't index chat {cid}: {type(e).__name__}: {e}\n")
            return False

    def backfill_index(self, batch=25, pause=0.05, should_stop=None):
        """Indexes chats that aren't yet (or were by an older INDEX_VERSION), a batch at a time with the
        lock let go in between, so it can run in a thread at startup without holding up requests. Each
        chat is indexed in one transaction: interrupted, it starts again where it was. Returns how many."""
        done = 0
        stale = INDEX_VERSION + ":%"
        while not (should_stop and should_stop()):
            with self.lock:
                rows = self.db.execute(
                    "SELECT c.owner, c.id FROM chats c LEFT JOIN chat_index i ON i.owner=c.owner AND i.chat_id=c.id "
                    "WHERE i.hash IS NULL OR i.hash NOT LIKE ? LIMIT ?", (stale, batch)).fetchall()
            if not rows:
                break
            progressed = False
            for owner, cid in rows:
                with self.lock:
                    try:
                        doc = self.get_chat(owner, cid)
                    except ValueError:   # a row whose JSON can't be read: mark it and move on
                        self.db.execute("INSERT INTO chat_index(owner, chat_id, hash) VALUES(?,?,?) ON CONFLICT(owner, chat_id) "
                                        "DO UPDATE SET hash=excluded.hash", (owner, cid, INDEX_VERSION + ":failed"))
                        done += 1
                        continue
                    if doc is None:
                        continue
                    if self.index_chat(owner, doc):
                        progressed = True
                    else:   # unreadable: mark it so the loop moves on (a later save indexes it)
                        self.db.execute("INSERT INTO chat_index(owner, chat_id, hash) VALUES(?,?,?) ON CONFLICT(owner, chat_id) "
                                        "DO UPDATE SET hash=excluded.hash", (owner, cid, INDEX_VERSION + ":failed"))
                done += 1
            if pause:
                time.sleep(pause)
            if not progressed and len(rows) < batch:
                break
        return done

    def _scope_sql(self, profiles):
        """WHERE clause for chats of a profile. profiles: (profile id, is the account's first profile,
        all profile ids). Chats filed under no profile, or one since deleted, continue with the first."""
        if profiles is None:      # every profile of the account (the sidebar search)
            return "1=1", []
        pid, first, known = profiles
        if not first:
            return "m.profile = ?", [pid]
        known = [k for k in known if k] or [pid]
        return (f"(m.profile = ? OR m.profile IS NULL OR m.profile NOT IN ({','.join('?' * len(known))}))",
                [pid, *known])

    def search_chats(self, owner, profiles, query, exclude_chat=None, limit=None, per_chat=None):
        """The chats of one owner and profile (profiles None: every profile) that best match query, ranked
        by bm25: up to `limit` (SEARCH_CHATS) of {"id", "title", "date", "updated", "hits": [{"msg", "role",
        "path", "snippet"}]} (`per_chat`, SEARCH_SNIPPETS, each)."""
        limit, per_chat = limit or SEARCH_CHATS, per_chat or SEARCH_SNIPPETS
        long_, short = search_terms(query)
        if not long_ and not short:
            return []
        scope, sargs = self._scope_sql(profiles)
        base = ("FROM chat_msgs m JOIN chats c ON c.owner=m.owner AND c.id=m.chat_id "
                f"WHERE m.owner=? AND {scope} AND m.chat_id != ?")
        args = [owner, *sargs, exclude_chat or ""]
        rows = []
        with self.lock:
            if long_ and self.fts:
                # each term quoted (a " inside doubled), joined by OR: no user text is read as FTS syntax
                match = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_)
                rows = self.db.execute(
                    "SELECT m.chat_id, m.msg_id, m.role, m.body, m.path, c.title, c.updated "
                    f"FROM chat_fts JOIN chat_msgs m ON m.rowid = chat_fts.rowid "
                    f"JOIN chats c ON c.owner=m.owner AND c.id=m.chat_id "
                    f"WHERE chat_fts MATCH ? AND m.owner=? AND {scope} AND m.chat_id != ? "
                    "ORDER BY bm25(chat_fts) LIMIT 200", [match, *args]).fetchall()
            # short words (two Chinese characters, "AI") are too short for the trigram index; without
            # the index at all, every word goes this way
            terms = short if self.fts else long_ + short
            if not rows and terms:
                like = " OR ".join("m.body LIKE ? ESCAPE '\\'" for _ in terms)
                esc = ["%" + re.sub(r"([\\%_])", r"\\\1", t) + "%" for t in terms]
                rows = self.db.execute(f"SELECT m.chat_id, m.msg_id, m.role, m.body, m.path, c.title, c.updated "
                                       f"{base} AND ({like}) ORDER BY c.updated DESC LIMIT 200", args + esc).fetchall()
        terms = long_ + short
        out, by_id = [], {}
        for cid, mid, role, body, path, title, updated in rows:
            hit = by_id.get(cid)
            if hit is None:
                if len(out) >= limit:
                    continue
                hit = by_id[cid] = {"id": cid, "title": title or "Untitled chat", "date": _day(updated),
                                    "updated": updated, "hits": []}
                out.append(hit)
            if len(hit["hits"]) < per_chat and all(h["msg"] != mid or h["role"] != role for h in hit["hits"]):
                hit["hits"].append({"msg": mid, "role": role, "path": json.loads(path) if path else [],
                                    "snippet": _snippet(body, terms)})
        return out

    def chat_window(self, owner, profiles, chat_id, around_msg=None, chars=WINDOW_CHARS):
        """About `chars` characters of one chat of this owner and profile, around message around_msg
        (else from the start), in the branch that holds it. None if there's no such chat for them."""
        scope, sargs = self._scope_sql(profiles)
        with self.lock:
            ok = self.db.execute(f"SELECT 1 FROM chats m WHERE m.owner=? AND m.id=? AND {scope}",
                                 [owner, chat_id, *sargs]).fetchone()
            doc = self.get_chat(owner, chat_id) if ok else None
        if doc is None:
            return None
        lists = list(branch_walk(doc.get("messages")))
        lst, path = lists[0] if lists else ([], [])
        if around_msg:
            lst, path = next(((l, p) for l, p in lists if any(isinstance(m, dict) and m.get("id") == around_msg for m in l)),
                             (lst, path))
        entries = [(m.get("id"), m.get("role"), m.get("text") if m.get("role") == "user" else m.get("content"))
                   for m in lst if isinstance(m, dict) and m.get("role") in ("user", "assistant") and not m.get("streaming")]
        entries = [(i, r, re.sub(r"\n{3,}", "\n\n", t).strip()) for i, r, t in entries if isinstance(t, str) and t.strip()]
        at = next((k for k, e in enumerate(entries) if e[0] == around_msg), 0)
        each = max(200, chars // 3)
        clip = lambda t: t if len(t) <= each else t[:each - 1].rstrip() + "…"  # noqa: E731
        line = lambda e: f"[{'user' if e[1] == 'user' else 'you (assistant)'}, msg={e[0]}] {clip(e[2])}"  # noqa: E731
        lo = hi = at
        picked = [line(entries[at])] if entries else []
        used = len(picked[0]) if picked else 0
        while entries and (lo > 0 or hi < len(entries) - 1):
            grew = False
            for side in (1, -1):
                k = hi + 1 if side > 0 else lo - 1
                if 0 <= k < len(entries):
                    t = line(entries[k])
                    if used + len(t) > chars:
                        continue
                    used += len(t)
                    grew = True
                    if side > 0:
                        hi = k
                        picked.append(t)
                    else:
                        lo = k
                        picked.insert(0, t)
            if not grew:
                break
        return {"id": chat_id, "title": doc.get("title") or "Untitled chat", "date": _day(doc.get("updated")),
                "path": path, "msg": around_msg if around_msg and entries and entries[at][0] == around_msg else None,
                "gist": doc.get("gist") if isinstance(doc.get("gist"), str) else None,
                "text": "\n".join(picked), "more_before": lo > 0, "more_after": hi < len(entries) - 1}

    # ------------------------------------------------------------ Obsidian vault connections
    def vault(self, owner):
        with self.lock:
            row = self.db.execute("SELECT doc FROM vaults WHERE owner=?", (owner,)).fetchone()
        return obsidian.Vault(json.loads(row[0])) if row else None

    def connect_vault(self, owner, *, mode, path=None, folders=None, instructions=""):
        """Bind one host directory to this account. Import existing memories before activating it."""
        if mode not in ("managed", "existing"):
            raise obsidian.VaultError("Choose whether to create or connect an Obsidian vault.")
        if not isinstance(folders, list) or len(folders) > 32:
            raise obsidian.VaultError("Choose up to 32 read folders.")
        folders = list(dict.fromkeys(obsidian.relative(p, root=True).as_posix() for p in folders))
        if instructions:
            instructions = obsidian.relative(instructions).as_posix()
        with self.lock:
            current = self.vault(owner)
            # The private vault every account starts with can give way to one the user already keeps:
            # its Shiel/Profiles notes are copied across, and the private folder stays on disk.
            moving = bool(current) and current.doc["mode"] == "managed" and mode == "existing"
            if current and current.doc["mode"] != mode and not moving:
                raise obsidian.VaultError("This account already has a vault. You can update its read access here.")
            try:
                base = Path(self.root).resolve()
                parent = self.vault_root.parent.resolve() / self.vault_root.name
                if mode == "managed":
                    root = parent / hashlib.sha256(owner.encode()).hexdigest()[:32]
                    if not current:
                        if (parent / ".obsidian").exists():
                            raise obsidian.VaultError("The private vault location is already an Obsidian vault.")
                        for directory in (parent, root, root / ".obsidian"):
                            if directory.resolve() != directory:
                                raise obsidian.VaultError("The private vault directory has been redirected.")
                            directory.mkdir(mode=0o700, exist_ok=True)
                    folders = ["."]
                else:
                    if not isinstance(path, str) or not path.strip() or len(path) > 4096 or "\x00" in path:
                        raise obsidian.VaultError("Enter the existing vault folder on the Shiel host.")
                    root = Path(path).expanduser()
                    if not root.is_absolute():
                        raise obsidian.VaultError("Enter an absolute path on the Shiel host.")
                    root = root.resolve(strict=True)
                    if not root.is_dir() or obsidian.overlaps(root, base) or obsidian.overlaps(root, parent):
                        raise obsidian.VaultError("Select an existing vault outside Shiel's data and private vault folders.")
                if current and not moving:
                    if current.root != root:
                        raise obsidian.VaultError("This account already has a vault. You can update its read access here.")
                    current.check_available()
                for (raw,) in self.db.execute("SELECT doc FROM vaults WHERE owner<>?", (owner,)):
                    if obsidian.overlaps(root, Path(json.loads(raw)["path"])):
                        raise obsidian.VaultError("This directory overlaps another account's vault.")
                doc = {"mode": mode, "path": str(root), "folders": folders, "instructions": instructions}
                opened = obsidian.Vault(doc)
                opened.validate()
                if not current:
                    for pid, mid, words, created in self.db.execute(
                            "SELECT profile, id, text, created FROM memories WHERE owner=?", (owner,)):
                        try:
                            opened.save_memory(pid, {"id": mid, "text": words, "created": created})
                        except FileExistsError:
                            if not any(m["id"] == mid and m["text"] == words for m in opened.memories(pid)):
                                raise obsidian.VaultError("A vault memory conflicts with an existing Shiel memory.") from None
                if moving:
                    self._copy_profiles(current.root, root)
                self.db.execute("INSERT INTO vaults(owner, doc) VALUES(?, ?) ON CONFLICT(owner) "
                                "DO UPDATE SET doc=excluded.doc", (owner, json.dumps(doc)))
            except (OSError, RuntimeError, UnicodeError) as exc:
                raise obsidian.VaultError("Shiel could not open or create this vault on the host.") from exc
        return opened

    @staticmethod
    def _copy_profiles(old_root, new_root):
        """Copies Shiel/Profiles/**/*.md from one vault to another, keeping any note already there."""
        src = Path(old_root) / obsidian.MANAGED
        if not src.is_dir() or src.is_symlink():
            return
        for folder, dirs, files in os.walk(src):
            dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(folder) / d).is_symlink()]
            rel = Path(folder).relative_to(old_root)
            for name in files:
                source = Path(folder) / name
                if not name.endswith(".md") or name.startswith(".") or source.is_symlink() or not source.is_file():
                    continue
                target = Path(new_root) / rel / name
                if target.exists() or target.is_symlink():
                    continue
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with source.open("rb") as a, target.open("xb") as b:
                    b.write(a.read())

    def ensure_vault(self, owner):
        """The account's vault, creating its private one first if it has none. Profile information is kept
        there by default; on a host where that fails, None (settings and the database keep it instead)."""
        vault = self.vault(owner)
        if vault:
            return vault
        failed = self._vault_failed.get(owner)
        if failed and time.time() - failed < 300:
            return None
        try:
            return self.connect_vault(owner, mode="managed", folders=[])
        except obsidian.VaultError:
            self._vault_failed[owner] = time.time()
            return None

    # ------------------------------------------------------------ memories (per account and profile)
    def _owner_lock(self, owner):
        """The lock that serializes one account's reads and writes of its vault folder. Never taken
        while waiting for self.lock inside it, so a vault on a stalled disk holds up only its own
        account, not every request."""
        with self._owner_locks_guard:
            return self._owner_locks.setdefault(owner, threading.RLock())

    def list_memories(self, owner, profile):
        vault = self.vault(owner)
        if vault:
            with self._owner_lock(owner):
                return vault.memories(profile)[:MAX_MEMORIES]
        with self.lock:
            rows = self.db.execute("SELECT id, text, created FROM memories WHERE owner=? AND profile=? ORDER BY id",
                                   (owner, profile)).fetchall()
        return [{"id": r[0], "text": r[1], "created": r[2]} for r in rows]

    def get_memory(self, owner, profile, mid):
        if self.vault(owner):
            return next((m for m in self.list_memories(owner, profile) if m["id"] == mid), None)
        with self.lock:
            r = self.db.execute("SELECT id, text, created FROM memories WHERE owner=? AND profile=? AND id=?",
                                (owner, profile, mid)).fetchone()
        return {"id": r[0], "text": r[1], "created": r[2]} if r else None

    def add_memory(self, owner, profile, text):
        """Saves a note (an existing one with the same words is returned instead). ValueError if empty or full."""
        text = re.sub(r"\s+", " ", str(text or "")).strip()[:MEMORY_CHARS]
        if not text:
            raise ValueError("the memory is empty")
        key = text.lower()
        vault = self.vault(owner)
        if vault:
            with self._owner_lock(owner):
                mems = vault.memories(profile)[:MAX_MEMORIES]
                for m in mems:
                    if m["text"].lower() == key:
                        return m
                if len(mems) >= MAX_MEMORIES:
                    raise ValueError(f"memory is full ({MAX_MEMORIES} notes); forget something first")
                memory = {"id": (1 << 48) + secrets.randbits(48), "text": text, "created": time.time()}
                try:
                    vault.save_memory(profile, memory)
                except FileExistsError:
                    raise obsidian.VaultError("A conflicting memory was saved. Please try again.") from None
                return memory
        with self.lock:
            mems = self.list_memories(owner, profile)
            for m in mems:
                if m["text"].lower() == key:
                    return m
            if len(mems) >= MAX_MEMORIES:
                raise ValueError(f"memory is full ({MAX_MEMORIES} notes); forget something first")
            now = time.time()
            cur = self.db.execute("INSERT INTO memories(owner, profile, text, created) VALUES(?,?,?,?)",
                                  (owner, profile, text, now))
        return {"id": cur.lastrowid, "text": text, "created": now}

    def delete_memory(self, owner, profile, mid):
        vault = self.vault(owner)
        removed = False
        if vault:
            with self._owner_lock(owner):
                removed = vault.remove_memory(profile, mid)
        with self.lock:
            cur = self.db.execute("DELETE FROM memories WHERE owner=? AND profile=? AND id=?", (owner, profile, mid))
        return removed or cur.rowcount > 0

    def clear_memories(self, owner, profile):
        vault = self.vault(owner)
        if vault:
            with self._owner_lock(owner):
                for memory in vault.memories(profile):
                    vault.remove_memory(profile, memory["id"])
        with self.lock:
            self.db.execute("DELETE FROM memories WHERE owner=? AND profile=?", (owner, profile))

    # ------------------------------------------------------------ proposals (waiting for the user's OK)
    def _proposal(self, r):
        try:
            payload = json.loads(r[4] or "{}")
        except ValueError:
            payload = {}
        return {"id": r[0], "owner": r[1], "profile": r[2], "kind": r[3], "payload": payload,
                "text": payload.get("text") if isinstance(payload, dict) else None, "target_id": r[5],
                "source_chat": r[6], "source_msg": r[7], "flagged": bool(r[8]), "status": r[9],
                "created": r[10], "decided": r[11], "source_title": r[12] if len(r) > 12 else None}

    _P_COLS = ("p.id, p.owner, p.profile, p.kind, p.payload, p.target_id, p.source_chat, p.source_msg, "
               "p.flagged, p.status, p.created, p.decided, c.title")
    _P_FROM = "FROM proposals p LEFT JOIN chats c ON c.owner=p.owner AND c.id=p.source_chat"

    def add_proposal(self, owner, profile, kind, payload, target_id=None, source_chat=None, source_msg=None,
                     flagged=False):
        """Queues a suggestion for the user's OK. Returns (proposal, how) where how is "new", "pending"
        (the same suggestion is already waiting: that one is returned, flagged if either was) or
        "exists" (a memory with these words is already kept: proposal is that memory, nothing is queued)."""
        payload = dict(payload or {})
        if kind in ("routine", "reminder"):   # their own document; the same one waiting is found by "dedupe"
            with self.lock:
                key = payload.get("dedupe")
                for p in self.list_proposals(owner) if key else ():
                    if p["kind"] in ("routine", "reminder") and p["payload"].get("dedupe") == key:
                        return p, "pending"
                cur = self.db.execute(
                    "INSERT INTO proposals(owner, profile, kind, payload, target_id, source_chat, source_msg, flagged, "
                    "status, created) VALUES(?,?,?,?,?,?,?,?, 'pending', ?)",
                    (owner, profile, kind, json.dumps(payload, ensure_ascii=False), target_id, source_chat, source_msg,
                     1 if flagged else 0, time.time()))
                return self.get_proposal(owner, cur.lastrowid), "new"
        if "text" in payload:
            payload["text"] = re.sub(r"\s+", " ", str(payload["text"] or "")).strip()[:MEMORY_CHARS]
            if not payload["text"] and kind == "memory":
                raise ValueError("the memory is empty")
        target = None if target_id is None else str(target_id)
        with self.lock:
            if kind == "memory":
                key = payload["text"].lower()
                same = next((m for m in self.list_memories(owner, profile) if m["text"].lower() == key), None)
                if same:
                    return same, "exists"
            for p in self.list_proposals(owner, profile):
                if p["kind"] == kind and (p["target_id"] == target if kind == "forget"
                                          else (p["text"] or "").lower() == (payload.get("text") or "").lower()):
                    # a real suggestion to forget replaces one that was only there to be checked
                    if kind == "forget" and p["payload"].get("suggest") and not payload.get("suggest"):
                        del p["payload"]["suggest"]
                        self.db.execute("UPDATE proposals SET payload=? WHERE id=?",
                                        (json.dumps(p["payload"], ensure_ascii=False), p["id"]))
                    if flagged and not p["flagged"]:
                        self.db.execute("UPDATE proposals SET flagged=1 WHERE id=?", (p["id"],))
                        p["flagged"] = True
                    return p, "pending"
            cur = self.db.execute(
                "INSERT INTO proposals(owner, profile, kind, payload, target_id, source_chat, source_msg, flagged, "
                "status, created) VALUES(?,?,?,?,?,?,?,?, 'pending', ?)",
                (owner, profile, kind, json.dumps(payload, ensure_ascii=False), target, source_chat, source_msg,
                 1 if flagged else 0, time.time()))
            return self.get_proposal(owner, cur.lastrowid), "new"

    def get_proposal(self, owner, pid):
        with self.lock:
            r = self.db.execute(f"SELECT {self._P_COLS} {self._P_FROM} WHERE p.owner=? AND p.id=?", (owner, pid)).fetchone()
        return self._proposal(r) if r else None

    def list_proposals(self, owner, profile=None, status="pending"):
        """An owner's proposals with this status (oldest first), for one profile or all of them."""
        q, args = f"SELECT {self._P_COLS} {self._P_FROM} WHERE p.owner=? AND p.status=?", [owner, status]
        if profile is not None:
            q += " AND p.profile=?"
            args.append(profile)
        with self.lock:
            return [self._proposal(r) for r in self.db.execute(q + " ORDER BY p.id", args).fetchall()]

    def count_proposals(self, owner):
        """{profile id: how many are waiting}."""
        with self.lock:
            return dict(self.db.execute("SELECT profile, count(*) FROM proposals WHERE owner=? AND status='pending' "
                                        "GROUP BY profile", (owner,)).fetchall())

    def _decide(self, owner, pid, status):
        self.db.execute("UPDATE proposals SET status=?, decided=? WHERE owner=? AND id=?", (status, time.time(), owner, pid))

    def approve_proposal(self, owner, pid, text=None, edit=None):
        """Does what a waiting proposal suggests and marks it approved. text: the user's edited words for a
        memory; edit: the user's changes to another kind (a routine's card), passed to its approver as
        p["edit"]. Returns (proposal, result). LookupError if there's no such waiting proposal; ValueError with
        a message for the user if it can't be done (too long, memory full), leaving it waiting. An approver
        may change p["payload"] (what was finally kept); it is saved."""
        with self.lock:
            p = self.get_proposal(owner, pid)
            if not p or p["status"] != "pending":
                raise LookupError("That suggestion isn't waiting any more.")
            if p["kind"] == "memory":
                words = re.sub(r"\s+", " ", str(p["text"] if text is None else text)).strip()
                if not words:
                    raise ValueError("The note is empty. Write something to remember, or choose Not now.")
                if len(words) > MEMORY_CHARS:
                    raise ValueError(f"That's {len(words)} characters; a memory can be at most {MEMORY_CHARS}. "
                                     "Shorten it and try again.")
                try:
                    result = self.add_memory(owner, p["profile"], words)
                except ValueError as e:
                    if "full" in str(e):
                        raise ValueError(f"Memory is full ({MAX_MEMORIES} notes). Forget something you no longer "
                                         "need in Settings, then try again.") from None
                    raise
                if words != p["text"]:
                    p["payload"]["text"] = p["text"] = words
                    self.db.execute("UPDATE proposals SET payload=? WHERE id=?",
                                    (json.dumps(p["payload"], ensure_ascii=False), pid))
            elif p["kind"] == "forget":
                mid = int(p["target_id"]) if str(p["target_id"] or "").isdigit() else None
                gone = self.get_memory(owner, p["profile"], mid) if mid is not None else None
                result = {"forgotten": bool(gone and self.delete_memory(owner, p["profile"], mid)),
                          "text": gone["text"] if gone else p["text"]}
            elif p["kind"] in self.approvers:
                before = json.dumps(p["payload"], sort_keys=True)
                p["edit"] = edit if isinstance(edit, dict) else None
                result = self.approvers[p["kind"]](owner, p)
                p.pop("edit", None)
                if json.dumps(p["payload"], sort_keys=True) != before:
                    self.db.execute("UPDATE proposals SET payload=? WHERE id=?",
                                    (json.dumps(p["payload"], ensure_ascii=False), pid))
                    p["text"] = p["payload"].get("text") if isinstance(p["payload"], dict) else None
            else:
                raise ValueError("This kind of suggestion can't be approved here yet.")
            self._decide(owner, pid, "approved")
            p["status"] = "approved"
            return p, result

    def decide_proposals(self, owner, decisions):
        """Answers many remember/forget suggestions at once. decisions: [(id, keep, edited text or None)],
        keep meaning the note is in memory afterwards. Deletions run first, to make room. Returns
        (done, failed, gone): done is [(proposal, "approved"|"dismissed", approve result or None)],
        failed [{"id", "error"}] (still waiting), gone the ids that weren't waiting."""
        done, failed, gone, todo, seen = [], [], [], [], set()
        with self.lock:
            for pid, keep, text in decisions:
                if pid in seen:
                    continue
                seen.add(pid)
                p = self.get_proposal(owner, pid)
                if not p or p["status"] != "pending" or p["kind"] not in ("memory", "forget"):
                    gone.append(pid)
                    continue
                todo.append((p, bool(keep) == (p["kind"] == "memory"), text))
            for p, approve, text in sorted(todo, key=lambda t: not (t[1] and t[0]["kind"] == "forget")):
                try:
                    if approve:
                        p, result = self.approve_proposal(owner, p["id"], text)
                        done.append((p, "approved", result))
                    else:
                        self.dismiss_proposal(owner, p["id"])
                        done.append((p, "dismissed", None))
                except ValueError as e:   # too long, empty, memory full, vault unavailable
                    failed.append({"id": p["id"], "error": str(e)})
        order = {pid: i for i, (pid, _, _) in enumerate(decisions)}
        done.sort(key=lambda d: order[d[0]["id"]])
        return done, failed, gone

    def dismiss_proposal(self, owner, pid):
        """Sets a waiting proposal aside. False if there's no such waiting proposal."""
        with self.lock:
            cur = self.db.execute("UPDATE proposals SET status='dismissed', decided=? WHERE owner=? AND id=? "
                                  "AND status='pending'", (time.time(), owner, pid))
        return cur.rowcount > 0

    def clear_proposals(self, owner, profile):
        """Drops a profile's waiting proposals (the profile is being deleted)."""
        with self.lock:
            self.db.execute("UPDATE proposals SET status='dismissed', decided=? WHERE owner=? AND profile=? "
                            "AND status='pending'", (time.time(), owner, profile))

    # ------------------------------------------------------------ routines and reminders
    def _routine_row(self, doc):
        return (1 if doc.get("enabled") else 0, doc.get("next_at") if doc.get("enabled") else None)

    def add_routine(self, owner, doc):
        """Stores a new routine or reminder document (it carries its own id)."""
        now = time.time()
        doc = dict(doc, created=doc.get("created") or now, updated=now)
        enabled, next_at = self._routine_row(doc)
        with self.lock:
            self.db.execute("INSERT INTO routines(id, owner, kind, doc, enabled, next_at, created, updated) "
                            "VALUES(?,?,?,?,?,?,?,?)", (doc["id"], owner, doc["kind"], json.dumps(doc, ensure_ascii=False),
                                                         enabled, next_at, doc["created"], now))
        return doc

    def get_routine(self, owner, rid):
        with self.lock:
            r = self.db.execute("SELECT doc FROM routines WHERE owner=? AND id=?", (owner, str(rid))).fetchone()
        return json.loads(r[0]) if r else None

    def list_routines(self, owner, kind=None):
        q, args = "SELECT doc FROM routines WHERE owner=?", [owner]
        if kind:
            q += " AND kind=?"
            args.append(kind)
        with self.lock:
            rows = self.db.execute(q + " ORDER BY created", args).fetchall()
        return [json.loads(r[0]) for r in rows]

    def count_routines(self, owner, kind, enabled=True):
        with self.lock:
            return self.db.execute("SELECT count(*) FROM routines WHERE owner=? AND kind=? AND enabled=?",
                                   (owner, kind, 1 if enabled else 0)).fetchone()[0]

    def update_routine(self, owner, rid, fn):
        """fn(doc) edits the stored document in place (False: no change). Returns the doc or None."""
        with self.lock:
            doc = self.get_routine(owner, rid)
            if doc is None:
                return None
            if fn(doc) is False:
                return doc
            doc["updated"] = time.time()
            enabled, next_at = self._routine_row(doc)
            self.db.execute("UPDATE routines SET doc=?, enabled=?, next_at=?, updated=? WHERE owner=? AND id=?",
                            (json.dumps(doc, ensure_ascii=False), enabled, next_at, doc["updated"], owner, doc["id"]))
            return doc

    def delete_routine(self, owner, rid):
        with self.lock:
            return self.db.execute("DELETE FROM routines WHERE owner=? AND id=?", (owner, str(rid))).rowcount > 0

    def due_routines(self, now):
        """[(owner, doc)] enabled and due by now, earliest first (the scheduler's query)."""
        with self.lock:
            rows = self.db.execute("SELECT owner, doc FROM routines WHERE enabled=1 AND next_at IS NOT NULL AND next_at<=? "
                                   "ORDER BY next_at", (now,)).fetchall()
        return [(o, json.loads(d)) for o, d in rows]

    def all_routines(self):
        """[(owner, doc)] every account's routines and reminders."""
        with self.lock:
            rows = self.db.execute("SELECT owner, doc FROM routines").fetchall()
        return [(o, json.loads(d)) for o, d in rows]

    def routine_chats(self, owner):
        """{chat id: routine id} for the account's routines that have a chat."""
        return {d["chat"]: d["id"] for d in self.list_routines(owner, "routine") if d.get("chat")}

    # ------------------------------------------------------------ to-dos
    @staticmethod
    def _todo(r):
        return {"id": r[0], "text": r[1], "done": r[2], "created": r[3], "source_chat": r[4]}

    def list_todos(self, owner, keep_done_s=30 * 86400):
        """{"open": oldest first, "done": checked in the last keep_done_s, newest first}."""
        cutoff = (time.time() - keep_done_s) * 1000
        with self.lock:
            rows = self.db.execute("SELECT id, text, done, created, source_chat FROM todos WHERE owner=? AND "
                                   "(done IS NULL OR done>=?) ORDER BY id", (owner, cutoff)).fetchall()
        items = [self._todo(r) for r in rows]
        return {"open": [t for t in items if t["done"] is None],
                "done": sorted((t for t in items if t["done"] is not None), key=lambda t: -t["done"])}

    def get_todo(self, owner, tid):
        with self.lock:
            r = self.db.execute("SELECT id, text, done, created, source_chat FROM todos WHERE owner=? AND id=?",
                                (owner, tid)).fetchone()
        return self._todo(r) if r else None

    def add_todos(self, owner, texts, source_chat=None, limit=500):
        """Adds items (already cleaned). ValueError when the list would pass limit."""
        with self.lock:
            n = self.db.execute("SELECT count(*) FROM todos WHERE owner=?", (owner,)).fetchone()[0]
            if n + len(texts) > limit:
                raise ValueError(f"The to-do list is full ({limit} items). Clear checked items first.")
            now = time.time() * 1000
            ids = [self.db.execute("INSERT INTO todos(owner, text, done, created, source_chat) VALUES(?,?,NULL,?,?)",
                                   (owner, t, now, source_chat)).lastrowid for t in texts]
        return [self.get_todo(owner, i) for i in ids]

    def set_todo(self, owner, tid, done=None, text=None):
        """done: True/False checks or unchecks; text renames. Returns the item or None."""
        with self.lock:
            cur = self.get_todo(owner, tid)
            if cur is None:
                return None
            if done is not None:
                cur["done"] = (cur["done"] or time.time() * 1000) if done else None
            if text is not None:
                cur["text"] = text
            self.db.execute("UPDATE todos SET done=?, text=? WHERE owner=? AND id=?", (cur["done"], cur["text"], owner, tid))
        return cur

    def delete_todo(self, owner, tid):
        with self.lock:
            return self.db.execute("DELETE FROM todos WHERE owner=? AND id=?", (owner, tid)).rowcount > 0

    def clear_done_todos(self, owner):
        with self.lock:
            return self.db.execute("DELETE FROM todos WHERE owner=? AND done IS NOT NULL", (owner,)).rowcount

    def prune_todos(self, keep_done_s=30 * 86400):
        """Drops items checked off more than keep_done_s ago, for every account."""
        with self.lock:
            return self.db.execute("DELETE FROM todos WHERE done IS NOT NULL AND done<?",
                                   ((time.time() - keep_done_s) * 1000,)).rowcount

    def delete_routines_and_todos(self, owner):
        with self.lock:
            self.db.execute("DELETE FROM routines WHERE owner=?", (owner,))
            self.db.execute("DELETE FROM todos WHERE owner=?", (owner,))

    # ------------------------------------------------------------ Code mode installs
    def add_install(self, owner, session, command, target, outcome):
        """Records an answered install request in Code mode (what, when, which session, allowed or not)."""
        with self.lock:
            self.db.execute("INSERT INTO code_installs(owner, at, session, command, target, outcome) VALUES(?,?,?,?,?,?)",
                            (owner, time.time(), session, str(command)[:2000], str(target)[:300], outcome))

    def list_installs(self, owner, limit=100):
        with self.lock:
            rows = self.db.execute("SELECT at, session, command, target, outcome FROM code_installs WHERE owner=? "
                                   "ORDER BY id DESC LIMIT ?", (owner, int(limit))).fetchall()
        return [dict(zip(("at", "session", "command", "target", "outcome"), r)) for r in rows]

    # ------------------------------------------------------------ Code mode session owners
    # A Code session belongs to the account that created it. Kept here, not in memory, so it
    # survives restarts; a later "share" feature can add a grants table keyed by session_id.
    def code_session_owner(self, sid):
        with self.lock:
            r = self.db.execute("SELECT owner FROM code_sessions WHERE session_id=?", (sid,)).fetchone()
        return r[0] if r else None

    def code_session_owners(self, sids):
        """{session id: owner} for those of sids that have one (one indexed lookup per batch)."""
        sids = [s for s in dict.fromkeys(sids) if isinstance(s, str)]
        out = {}
        with self.lock:
            for i in range(0, len(sids), 500):
                part = sids[i:i + 500]
                out.update(self.db.execute("SELECT session_id, owner FROM code_sessions WHERE session_id IN (%s)"
                                           % ",".join("?" * len(part)), part).fetchall())
        return out

    def claim_code_session(self, sid, owner, project=None, agent="qwen", parent=None):
        """Records owner (and the coding agent it runs on, and the session that started it) for sid unless it
        already has an owner. Returns the owner now on record."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO code_sessions(session_id, owner, project, created, agent, parent) "
                            "VALUES(?,?,?,?,?,?)", (sid, owner_key(owner), project, time.time(), agent or "qwen",
                                                    parent if isinstance(parent, str) and parent else None))
            return self.code_session_owner(sid)

    def code_session_parents(self, sids):
        """{session id: parent session id} for those of sids that a session started."""
        sids = [s for s in dict.fromkeys(sids) if isinstance(s, str)]
        out = {}
        with self.lock:
            for i in range(0, len(sids), 500):
                part = sids[i:i + 500]
                out.update(self.db.execute("SELECT session_id, parent FROM code_sessions WHERE parent IS NOT NULL "
                                           "AND session_id IN (%s)" % ",".join("?" * len(part)), part).fetchall())
        return out

    def code_session_children(self, parent):
        """Ids of the sessions `parent` started, oldest first."""
        with self.lock:
            return [r[0] for r in self.db.execute(
                "SELECT session_id FROM code_sessions WHERE parent=? ORDER BY created, rowid", (parent,)).fetchall()]

    def code_session_project(self, sid):
        with self.lock:
            r = self.db.execute("SELECT project FROM code_sessions WHERE session_id=?", (sid,)).fetchone()
        return r[0] if r else None

    def code_session_agent(self, sid):
        """The coding agent a session runs on ("qwen" for sessions from before agents were recorded), or None."""
        with self.lock:
            r = self.db.execute("SELECT agent FROM code_sessions WHERE session_id=?", (sid,)).fetchone()
        return r[0] if r else None

    def code_projects(self):
        """{path: {"owner": account or None, "shared": [emails] or ["*"]}} for projects with a row."""
        with self.lock:
            rows = self.db.execute("SELECT path, owner, shared FROM code_projects").fetchall()
        out = {}
        for path, owner, shared in rows:
            try:
                sh = json.loads(shared)
            except ValueError:
                sh = []
            out[path] = {"owner": owner, "shared": [x for x in sh if isinstance(x, str)] if isinstance(sh, list) else []}
        return out

    def set_code_project(self, path, owner, shared):
        with self.lock:
            self.db.execute("INSERT INTO code_projects(path, owner, shared, created) VALUES(?,?,?,?) "
                            "ON CONFLICT(path) DO UPDATE SET owner=excluded.owner, shared=excluded.shared",
                            (path, owner_key(owner) if owner else None, json.dumps(list(shared)), time.time()))

    def forget_code_project(self, path):
        with self.lock:
            self.db.execute("DELETE FROM code_projects WHERE path=?", (path,))

    def forget_code_session(self, sid):
        with self.lock:
            self.db.execute("DELETE FROM code_sessions WHERE session_id=?", (sid,))
            self.db.execute("DELETE FROM code_meta WHERE session_id=?", (sid,))

    def code_meta(self, sids):
        """{session id: {"pinned", "title", "archived"}} for those of sids a person has pinned, renamed or archived."""
        sids = [s for s in dict.fromkeys(sids) if isinstance(s, str)]
        out = {}
        with self.lock:
            for i in range(0, len(sids), 500):
                part = sids[i:i + 500]
                for sid, pinned, title, archived in self.db.execute(
                        "SELECT session_id, pinned, title, archived FROM code_meta WHERE session_id IN (%s)"
                        % ",".join("?" * len(part)), part).fetchall():
                    out[sid] = {"pinned": bool(pinned), "title": title, "archived": archived or 0}
        return out

    def set_code_meta(self, sid, pinned=None, title=None, archived=None):
        """Changes what is recorded for a Code session; None leaves a field as it is, title "" clears the rename."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO code_meta(session_id) VALUES(?)", (sid,))
            if pinned is not None:
                self.db.execute("UPDATE code_meta SET pinned=? WHERE session_id=?", (1 if pinned else 0, sid))
            if title is not None:
                self.db.execute("UPDATE code_meta SET title=? WHERE session_id=?", (title.strip()[:120] or None, sid))
            if archived is not None:
                self.db.execute("UPDATE code_meta SET archived=? WHERE session_id=?", (float(archived or 0), sid))
            self.db.execute("DELETE FROM code_meta WHERE session_id=? AND pinned=0 AND title IS NULL AND archived=0", (sid,))
        return self.code_meta([sid]).get(sid, {"pinned": False, "title": None, "archived": 0})

    def set_auto_code_title(self, sid, title):
        """Names a Code session unless a person already has (a rename wins). True if it was set."""
        title = (title or "").strip()[:120]
        if not title:
            return False
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO code_meta(session_id) VALUES(?)", (sid,))
            cur = self.db.execute("UPDATE code_meta SET title=? WHERE session_id=? AND title IS NULL", (title, sid))
            return cur.rowcount > 0

    # ------------------------------------------------------------ files
    def _owner_dir(self, owner):
        d = os.path.join(self.files_dir, hashlib.sha256(owner.encode()).hexdigest()[:20])
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    def save_file(self, owner, name, mime, kind, data, meta=None, text=None):
        """Stores an upload. StorageFull (a ValueError with a message for the person) if it would take the
        account past file_quota or leave the disk under MIN_FREE_BYTES."""
        if self.file_quota:
            with self.lock:
                used = self.db.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE owner=?", (owner,)).fetchone()[0]
            if used + len(data) > self.file_quota:
                raise StorageFull("Storage full. Delete old chats to free space.")
        try:
            free = shutil.disk_usage(self.files_dir).free
        except OSError:
            free = None
        if free is not None and free - len(data) < MIN_FREE_BYTES:
            raise StorageFull("The server is almost out of disk space. Try again later.")
        fid = secrets.token_urlsafe(12)
        d = self._owner_dir(owner)
        with open(os.path.join(d, fid), "wb") as f:
            f.write(data)
        if text is not None:
            with open(os.path.join(d, fid + ".txt"), "w", encoding="utf-8") as f:
                f.write(text)
        info = {"id": fid, "name": name, "mime": mime, "kind": kind, "size": len(data),
                "created": time.time(), **(meta or {})}
        with self.lock:
            self.db.execute("INSERT INTO files(owner, id, name, mime, kind, size, created, meta) "
                            "VALUES(?,?,?,?,?,?,?,?)",
                            (owner, fid, name, mime, kind, len(data), info["created"], json.dumps(meta or {})))
        return info

    def get_file(self, owner, fid):
        if not FILE_ID.match(fid or ""):
            return None
        with self.lock:
            r = self.db.execute("SELECT id, name, mime, kind, size, created, meta FROM files "
                                "WHERE owner=? AND id=?", (owner, fid)).fetchone()
        if not r:
            return None
        info = {"id": r[0], "name": r[1], "mime": r[2], "kind": r[3], "size": r[4], "created": r[5],
                **json.loads(r[6] or "{}")}
        info["path"] = os.path.join(self._owner_dir(owner), fid)
        return info

    def file_text(self, owner, fid):
        f = self.get_file(owner, fid)
        if not f:
            return None
        try:
            with open(f["path"] + ".txt", encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return None

    def read_file_bytes(self, owner, fid):
        f = self.get_file(owner, fid)
        if not f:
            return None, None
        with open(f["path"], "rb") as fh:
            return f, fh.read()
