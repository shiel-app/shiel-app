"""Everything one account keeps, in every store: moving it to another owner key and erasing it.

An owner key is a lowercased email, "local" (no sign-in) or "kept:<id>" (data of a removed account that
an admin chose to keep). Stores: app.db (every table with an `owner` column, plus code_projects and
code_meta), data/files, data/connectors, data/imports, jobs/, the private Obsidian vault, the image
gallery, snippets and LoRA ownership, Code journals, agent homes, worktrees and cloned repos,
data/activity.json, data/push-subs.json, api-keys.json and telemetry.

data/account-moves.json:
  {"pending": [{"op": "move", "from", "to", "full", "old_vault", "new_vault", "import": [memory ids]} | {"op": "purge", "owner"}
              | {"op": "claim", "to"}],
   "kept": {"kept:<id>": {"email", "at"}}}
An entry stays in "pending" until its work is done. resume() runs what a crash left; every step is safe
to run twice.

Nothing here overwrites: a move leaves whatever the target already has, and what can't be moved without
replacing something stays under the old key. A folder that is, or is reached through, a symlink is left alone.
"""
import hashlib
import json
import os
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

import hostos
from shiel.chat import vault as obsidian
from shiel.code import code_env, code_rewind, codemode
from shiel.image import imagegen
from shiel.mcp import connectors

LOCAL = "local"
KEPT = "kept:"
# Rows that are a person's own work, as opposed to settings a first visit writes.
CONTENT_TABLES = ("chats", "files", "memories", "proposals", "routines", "todos", "connector_servers",
                  "connector_skills", "code_sessions")


def _h(owner, n):
    return hashlib.sha256(owner.encode()).hexdigest()[:n]


def _log(msg):
    sys.stderr.write(f"account data: {msg}\n")


def _inside(base, *parts):
    """base/parts as a real folder or file strictly inside base, else None (missing, or a symlink on the way)."""
    root = os.path.realpath(base)
    path = os.path.join(root, *parts)
    if not parts or not os.path.lexists(path) or os.path.realpath(path) != path:
        return None
    return path


def _remove(base, *parts):
    path = _inside(base, *parts)
    if path is None:
        if os.path.lexists(os.path.join(os.path.realpath(base), *parts)):
            _log(f"left alone (symlink): {os.path.join(base, *parts)}")
        return
    if os.path.isdir(path):
        shutil.rmtree(path)      # never follows links inside the tree
    else:
        os.unlink(path)


def _merge_tree(src, dst):
    """Moves src's contents into dst without replacing anything."""
    if not os.path.isdir(src) or os.path.islink(src):
        return
    if not os.path.lexists(dst):
        os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
        os.rename(src, dst)
        return
    if not os.path.isdir(dst) or os.path.islink(dst):
        return
    for name in os.listdir(src):
        a, b = os.path.join(src, name), os.path.join(dst, name)
        if not os.path.lexists(b):
            os.rename(a, b)
        elif os.path.isdir(a) and not os.path.islink(a):
            _merge_tree(a, b)
    try:
        os.rmdir(src)
    except OSError:
        pass       # something stayed behind: the target had its own


def _move_in(base, old_parts, new_parts):
    src = _inside(base, *old_parts)
    if src is not None:
        _merge_tree(src, os.path.join(os.path.realpath(base), *new_parts))


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path, obj):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def claim_later(data_dir, email):
    """For the command line, which has no running stores: resume() does the first admin's take-over."""
    path = os.path.join(data_dir, "account-moves.json")
    d = _read_json(path)
    d = d if isinstance(d, dict) else {}
    d["pending"] = list(d.get("pending") or []) + [{"op": "claim", "to": email.strip().lower()}]
    os.makedirs(data_dir, mode=0o700, exist_ok=True)
    _write_json(path, d)


class AccountData:
    """jobs: object with cancel(owner), purge(owner) and move(old, new) for chat reply jobs."""

    def __init__(self, store, data_dir, *, tele=None, notifier=None, api_keys=None, jobs=None, importer=None):
        self.store, self.data_dir = store, data_dir
        self.tele, self.notifier, self.api_keys, self.jobs, self.importer = tele, notifier, api_keys, jobs, importer
        self.path = os.path.join(data_dir, "account-moves.json")
        self.lock = threading.RLock()

    # ------------------------------------------------------------ state
    def _state(self):
        d = _read_json(self.path)
        d = d if isinstance(d, dict) else {}
        return {"pending": list(d.get("pending") or []), "kept": dict(d.get("kept") or {})}

    def _save(self, state):
        _write_json(self.path, state)

    def _begin(self, entry):
        state = self._state()
        same = lambda e: all(e.get(k) == entry.get(k) for k in ("op", "from", "to", "owner"))  # noqa: E731
        found = next((e for e in state["pending"] if same(e)), None)
        if found:
            return found      # a retry keeps what was true when it first started
        state["pending"].append(entry)
        self._save(state)
        return entry

    def _done(self, entry):
        state = self._state()
        state["pending"] = [e for e in state["pending"] if e != entry]
        self._save(state)

    def kept(self):
        with self.lock:
            return self._state()["kept"]

    def resume(self, account_exists=None):
        """Finishes what a crash or an error left. An erase is dropped, not run, when the email has an
        account again."""
        with self.lock:
            for e in self._state()["pending"]:
                try:
                    if e.get("op") == "claim":
                        self.claim_local(e["to"])
                        self._done(e)
                    elif e.get("op") == "move":
                        self._run_move(e)
                    elif e.get("op") == "purge":
                        if account_exists and account_exists(e["owner"]):
                            _log(f"not erasing {e['owner']}: it has an account again")
                            self._done(e)
                        else:
                            self.purge(e["owner"])
                except Exception as err:  # noqa: BLE001  (the server must still start)
                    _log(f"couldn't finish {e.get('op')}: {type(err).__name__}: {err}")

    # ------------------------------------------------------------ what an account has
    def _tables(self):
        with self.store.lock:
            names = [r[0] for r in self.store.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE 'CREATE VIRTUAL%'")]
            return [n for n in names if "owner" in [c[1] for c in self.store.db.execute(f"PRAGMA table_info({n})")]]

    def _count(self, table, owner):
        with self.store.lock:
            return self.store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE owner=?", (owner,)).fetchone()[0]

    def has_content(self, owner):
        tables = self._tables()
        if any(self._count(t, owner) for t in CONTENT_TABLES if t in tables):
            return True
        d = _inside(imagegen.GALLERY, _h(owner, 16))
        return bool(d) and any(n.endswith(".json") for n in os.listdir(d))

    def has_any(self, owner):
        return self.has_content(owner) or any(self._count(t, owner) for t in ("settings", "vaults"))

    # ------------------------------------------------------------ moving
    def claim_local(self, email):
        """The first admin takes over what was made with sign-in off. Only into an account that has nothing."""
        owner = email.strip().lower()
        with self.lock:
            if "@" not in owner or not self.has_any(LOCAL) or self.has_any(owner):
                return False
            self.move(LOCAL, owner, full=True)
            return True

    def restore(self, key, email):
        """Adds kept data (or what was made with sign-in off, key "local") to email's account. What the
        account already has stays as it is."""
        owner = email.strip().lower()
        with self.lock:
            if "@" not in owner or not (key == LOCAL or key in self._state()["kept"]):
                raise LookupError("There is no kept data by that name.")
            self.move(key, owner, full=key == LOCAL)
            state = self._state()
            if state["kept"].pop(key, None) is not None:
                self._save(state)

    def retire(self, email):
        """Sets a removed account's data aside, so a new account with the same email starts empty."""
        owner = email.strip().lower()
        with self.lock:
            if "@" not in owner or not (self.has_any(owner) or self._sids(owner)):
                return None
            self._stop(owner)
            key = KEPT + secrets.token_hex(8)
            state = self._state()
            state["kept"][key] = {"email": owner, "at": time.time()}
            self._save(state)
            self.move(owner, key)
            return key

    def move(self, old, new, *, full=False):
        """full: API keys and usage history go too (not for data being set aside or given back)."""
        with self.lock:
            with self.store.lock:
                have = {o: bool(self._count("vaults", o)) for o in (old, new)}
                # Chosen now, before anything moves: a database row of the side that has a vault is a stale copy.
                without = old if have[new] and not have[old] else new if have[old] and not have[new] else None
                ids = [r[0] for r in self.store.db.execute("SELECT id FROM memories WHERE owner=?", (without,))] \
                    if without else []
            self._run_move(self._begin({"op": "move", "from": old, "to": new, "full": bool(full),
                                        "old_vault": have[old], "new_vault": have[new], "import": ids}))

    def _run_move(self, e):
        old, new = e["from"], e["to"]
        _move_in(self.store.files_dir, [_h(old, 20)], [_h(new, 20)])
        _move_in(os.path.join(self.data_dir, "connectors"), [_h(old, 20)], [_h(new, 20)])
        self._move_vault(old, new, e)
        self._move_rows(old, new)
        self._move_code(old, new)
        self._move_images(old, new)
        self._move_imports(old, new)
        if self.jobs:
            self.jobs.move(old, new)
        if self.notifier:
            self.notifier.move_owner(old, new)
        if e.get("full"):
            if self.api_keys:
                self.api_keys.rename(old, new)
            if self.tele:
                self.tele.reassign(old, new)
        self._done(e)

    def _vault_parent(self):
        return self.store.vault_root.parent.resolve() / self.store.vault_root.name

    def _vault_doc(self, owner):
        with self.store.lock:
            row = self.store.db.execute("SELECT doc FROM vaults WHERE owner=?", (owner,)).fetchone()
        return json.loads(row[0]) if row else None

    def _move_vault(self, old, new, e):
        with self.store.lock:
            db = self.store.db
            doc, target = self._vault_doc(old), self._vault_doc(new)
            if doc and not target:
                # The private folder is named for its owner: rename it, so the old name is free again.
                if doc.get("mode") == "managed":
                    parent = self._vault_parent()
                    before, after = parent / _h(old, 32), parent / _h(new, 32)
                    if Path(doc["path"]) == before:
                        if _inside(parent, before.name) and not os.path.lexists(after):
                            os.rename(before, after)
                        if after.is_dir() and not before.exists():
                            doc = dict(doc, path=str(after))
                db.execute("UPDATE vaults SET owner=?, doc=? WHERE owner=?", (new, json.dumps(doc), old))
            elif doc and target and e.get("old_vault") and e.get("new_vault"):
                try:
                    self.store._copy_profiles(Path(doc["path"]), Path(target["path"]))
                except OSError as err:
                    _log(f"vault notes not copied: {err}")
            # Memories that only ever lived in the database (their side had no vault) go into the vault now in use.
            current = self._vault_doc(new)
            if current and e.get("import"):
                vault = obsidian.Vault(current)
                marks = ",".join("?" * len(e["import"]))
                for pid, mid, words, created in db.execute(
                        f"SELECT profile, id, text, created FROM memories WHERE id IN ({marks})", e["import"]).fetchall():
                    try:
                        vault.save_memory(pid, {"id": mid, "text": words, "created": created})
                    except FileExistsError:
                        pass
                    except (OSError, ValueError) as err:
                        _log(f"memory {mid} not copied to the vault: {err}")

    def _move_rows(self, old, new):
        with self.store.lock:
            db = self.store.db
            db.execute("BEGIN IMMEDIATE")
            try:
                mine = {r[0] for r in db.execute("SELECT id FROM chats WHERE owner=?", (new,))}
                clash = {r[0] for r in db.execute("SELECT id FROM chats WHERE owner=?", (old,))} & mine
                self._merge_settings(old, new)
                for table in self._tables():
                    if table in ("settings", "vaults", "code_projects"):
                        continue
                    if table in ("chat_msgs", "chat_index"):
                        keep = f" AND chat_id NOT IN ({','.join('?' * len(clash))})" if clash else ""
                        db.execute(f"UPDATE OR IGNORE {table} SET owner=? WHERE owner=?{keep}", (new, old, *clash))
                    else:
                        db.execute(f"UPDATE OR IGNORE {table} SET owner=? WHERE owner=?", (new, old))
                for path, rec in self.store.code_projects().items():
                    owner, shared = rec["owner"], rec["shared"]
                    if owner == old or old in shared:
                        self.store.set_code_project(path, new if owner == old else owner,
                                                    sorted({new if x == old else x for x in shared}))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def _merge_settings(self, old, new):
        db = self.store.db
        rows = dict(db.execute("SELECT owner, doc FROM settings WHERE owner IN (?,?)", (old, new)).fetchall())
        if old not in rows:
            return
        if new not in rows:
            db.execute("UPDATE settings SET owner=? WHERE owner=?", (new, old))
            return
        was, cur = json.loads(rows[old]), json.loads(rows[new])
        out = {**was, **cur}
        profiles = list(cur.get("profiles") or [])
        have = {p.get("id") for p in profiles if isinstance(p, dict)}
        profiles += [p for p in was.get("profiles") or [] if isinstance(p, dict) and p.get("id") not in have]
        if profiles:
            out["profiles"] = profiles
        db.execute("UPDATE settings SET doc=?, updated=? WHERE owner=?",
                   (json.dumps(out, ensure_ascii=False), time.time(), new))

    # Code state is keyed by the same owner, in folders each agent adapter names.
    def _code_state(self):
        return os.path.expanduser(codemode._cfg.get("code_agents_dir") or hostos.config_path("code-agents"))

    def _agents(self):
        state = self._code_state()
        return [n for n in os.listdir(state) if _inside(state, n)] if os.path.isdir(state) else []

    def _journals(self):
        """(folder, session id, meta) for every Code journal."""
        state = self._code_state()
        for agent in self._agents():
            folder = _inside(state, agent, "journal")
            for name in os.listdir(folder) if folder else []:
                if name.endswith(".json") and not name.endswith(".messages.json"):
                    meta = _read_json(os.path.join(folder, name))
                    if isinstance(meta, dict):
                        yield folder, name[:-len(".json")], meta

    def _sids(self, owner):
        with self.store.lock:
            sids = {r[0] for r in self.store.db.execute("SELECT session_id FROM code_sessions WHERE owner=?", (owner,))}
        return sids | {sid for _, sid, meta in self._journals() if meta.get("owner") == owner}

    def _move_code(self, old, new):
        state = self._code_state()
        for folder, sid, meta in list(self._journals()):
            if meta.get("owner") == old or (old == LOCAL and not meta.get("owner")):
                for name in (sid + ".json", sid + ".messages.json"):
                    path = os.path.join(folder, name)
                    doc = _read_json(path)
                    if isinstance(doc, dict):
                        doc["owner"] = new
                        _write_json(path, doc)
        for agent in self._agents():
            for sub in ("users", "homes"):
                _move_in(state, [agent, sub, _h(old, 16)], [agent, sub, _h(new, 16)])

    def _move_images(self, old, new):
        root, a, b = imagegen.GALLERY, _h(old, 16), _h(new, 16)
        if not os.path.isdir(root):
            return
        _move_in(root, [a], [b])
        src = _inside(root, "snippets", a + ".json")
        if src:
            dst = os.path.join(os.path.dirname(src), b + ".json")
            mine, was = _read_json(dst), _read_json(src)
            if not os.path.lexists(dst):
                os.rename(src, dst)
            elif isinstance(mine, list) and isinstance(was, list):
                have = {x.get("id") for x in mine if isinstance(x, dict)}
                _write_json(dst, mine + [x for x in was if isinstance(x, dict) and x.get("id") not in have])
                os.unlink(src)
        self._edit_loras(a, b)

    def _edit_loras(self, old_hash, new_hash=None):
        """Changes who has each LoRA. The files stay: they are model files in a shared folder."""
        with imagegen._owners_lock:
            d = imagegen._load_owners()
            changed = False
            for name, owners in d.items():
                if old_hash in owners:
                    d[name] = [x for x in owners if x != old_hash]
                    if new_hash and new_hash not in d[name]:
                        d[name].append(new_hash)
                    changed = True
            if changed:
                imagegen._save_owners(d)

    def _move_imports(self, old, new):
        root = os.path.join(self.data_dir, "imports")
        if self.importer:
            with self.importer.lock:
                self.importer.jobs.pop(old, None)
        src = _inside(root, _h(old, 20))
        for jid in os.listdir(src) if src else []:
            path = os.path.join(src, jid, "job.json")
            doc = _read_json(path)
            if isinstance(doc, dict):
                _write_json(path, dict(doc, owner=new))
        _move_in(root, [_h(old, 20)], [_h(new, 20)])

    # ------------------------------------------------------------ erasing
    def purge(self, email):
        """Erases everything kept for an account (or for one "kept:" set). Returns what couldn't be erased;
        while that list isn't empty the erase is tried again at the next start."""
        owner = email.strip().lower()
        if "@" not in owner and not owner.startswith(KEPT):
            raise ValueError("That isn't an account.")
        with self.lock:
            entry = self._begin({"op": "purge", "owner": owner})
            failed = []

            def step(name, fn):
                try:
                    fn()
                except Exception as e:  # noqa: BLE001  (the other stores must still be erased)
                    failed.append(name)
                    _log(f"erasing {name} failed: {type(e).__name__}: {e}")

            sids = self._sids(owner)
            step("running work", lambda: self._stop(owner))
            step("Code projects", lambda: self._purge_projects(owner))
            step("Code sessions", lambda: self._purge_code(owner, sids))
            step("memory vault", lambda: self._purge_vault(owner))
            step("chats and settings", lambda: self._purge_rows(owner, sids))
            step("uploads", lambda: _remove(self.store.files_dir, _h(owner, 20)))
            step("connectors", lambda: _remove(os.path.join(self.data_dir, "connectors"), _h(owner, 20)))
            step("imports", lambda: _remove(os.path.join(self.data_dir, "imports"), _h(owner, 20)))
            step("images", lambda: self._purge_images(owner))
            if self.jobs:
                step("saved replies", lambda: self.jobs.purge(owner))
            if self.notifier:
                step("notifications", lambda: self.notifier.forget_owner(owner))
            if self.api_keys:
                step("API key", lambda: self.api_keys.revoke(owner))
            if self.tele:
                step("usage history", lambda: self.tele.forget(owner))
            state = self._state()
            if state["kept"].pop(owner, None) is not None:
                self._save(state)
            if not failed:
                self._done(entry)
            return failed

    def _stop(self, owner):
        if self.jobs:
            self.jobs.cancel(owner)
        service = getattr(imagegen, "SERVICE", None)
        if service is not None:
            for j in list(service.jobs):
                if j.owner == owner and j.status in ("queued", "running"):
                    service.cancel(j.id, owner)
        if self.importer:
            with self.importer.lock:
                job = self.importer.jobs.pop(owner, None)
            if job is not None:
                job.stop.set()

    def _purge_projects(self, owner):
        """Repos Shiel cloned for this account alone are deleted. A folder on this computer is never
        deleted: it loses its owner and only admins, and whoever it was shared with, see it."""
        root = codemode.containers_root()
        account = "account-" + hashlib.sha256(owner.encode("utf-8")).hexdigest()
        for path, rec in list(self.store.code_projects().items()):
            shared = [x for x in rec["shared"] if x != owner]
            if rec["owner"] != owner:
                if shared != rec["shared"]:
                    self.store.set_code_project(path, rec["owner"], shared)
                continue
            # Not by the account's own folder name: data taken over or set aside keeps its first owner's folder
            if not shared and codemode.is_container(path) and os.path.realpath(path) == path \
                    and codemode.remove_repo(path):
                continue
            self.store.set_code_project(path, None, shared)
        theirs = _inside(root, account)
        if theirs and not any(p.startswith(theirs + os.sep) for p in self.store.code_projects()):
            _remove(root, account)

    def _purge_code(self, owner, sids):
        state = self._code_state()
        envs = codemode.envs() if sids else None
        code_rewind.purge(code_rewind.root_dir(codemode._cfg), sids)   # the copies Rewind made of their files
        for sid in sorted(sids):
            project = self.store.code_session_project(sid)
            try:
                codemode.hub().delete(sid, project or "")    # stops it, and the agent's own copy
            except Exception as e:  # noqa: BLE001  (the files below go either way)
                _log(f"Code session {sid}: {type(e).__name__}: {e}")
            rec = envs.get(sid)
            if rec and rec.get("kind") == "worktree" and rec.get("path") and envs.count_path(rec["path"]) <= 1:
                base = codemode.worktrees_root()
                real = os.path.realpath(rec["path"])
                if real.startswith(base + os.sep) and real == rec["path"]:
                    _remove(base, os.path.relpath(real, base))
                    if rec.get("project") and os.path.isdir(rec["project"]):
                        code_env.git(rec["project"], "worktree", "prune")
            envs.forget(sid)
            safe = "".join(c for c in sid if c.isascii() and (c.isalnum() or c in "-_"))
            if not safe or safe != sid:
                continue
            for agent in self._agents():
                for ext in (".json", ".jsonl", ".messages.json"):
                    _remove(state, agent, "journal", sid + ext)
                _remove(state, agent, "checkpoints", sid)
        for agent in self._agents():
            for sub in ("users", "homes"):
                _remove(state, agent, sub, _h(owner, 16))

    def _purge_vault(self, owner):
        """Deletes only the private vault Shiel made. A vault the person connected stays on disk."""
        parent = self._vault_parent()
        names = {_h(owner, 32)}
        doc = self._vault_doc(owner)
        if doc and doc.get("mode") == "managed" and Path(doc["path"]).parent == parent:
            names.add(Path(doc["path"]).name)
        with self.store.lock:
            others = [Path(json.loads(r[0])["path"]) for r in
                      self.store.db.execute("SELECT doc FROM vaults WHERE owner<>?", (owner,))]
        for name in names:
            path = parent / name
            if any(obsidian.overlaps(path, o) for o in others):
                continue
            _remove(parent, name)

    def _purge_rows(self, owner, sids):
        with self.store.lock:
            db = self.store.db
            db.execute("BEGIN IMMEDIATE")
            try:
                for sid in sids:
                    db.execute("DELETE FROM code_meta WHERE session_id=?", (sid,))
                for table in self._tables():
                    if table != "code_projects":
                        db.execute(f"DELETE FROM {table} WHERE owner=?", (owner,))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def _purge_images(self, owner):
        h = _h(owner, 16)
        if not os.path.isdir(imagegen.GALLERY):
            return
        _remove(imagegen.GALLERY, h)
        _remove(imagegen.GALLERY, "snippets", h + ".json")
        self._edit_loras(h)
