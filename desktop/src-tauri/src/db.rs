use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

const INDEX_BODY_CHARS: usize = 20_000;

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MirrorStats {
    pub chats: i64,
    pub code_sessions: i64,
    pub gallery_items: i64,
    pub blob_count: i64,
    pub blob_bytes: i64,
    pub outbox_count: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchHit {
    pub kind: String, // "chat" | "code"
    pub id: String,
    pub title: String,
    pub subtitle: String,
    pub snippet: String,
    pub updated: f64,
    pub hash: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OutboxItem {
    pub id: i64,
    pub method: String,
    pub path: String,
    pub body_json: Option<String>,
    pub created_at: i64,
}

#[derive(Clone)]
pub struct MirrorDb {
    conn: Arc<Mutex<Connection>>,
    root: PathBuf,
    blobs_dir: PathBuf,
    max_blob_bytes: Arc<Mutex<u64>>,
    fts_enabled: bool,
}

impl MirrorDb {
    pub fn open(root: &Path, max_blob_mb: u64) -> Result<Self, String> {
        fs::create_dir_all(root).map_err(|e| format!("create mirror dir: {e}"))?;
        let blobs_dir = root.join("blobs");
        fs::create_dir_all(&blobs_dir).map_err(|e| format!("create blobs dir: {e}"))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(root, fs::Permissions::from_mode(0o700));
            let _ = fs::set_permissions(&blobs_dir, fs::Permissions::from_mode(0o700));
        }

        let db_path = root.join("mirror.db");
        let conn = Connection::open(&db_path).map_err(|e| format!("open sqlite: {e}"))?;
        conn.pragma_update(None, "journal_mode", "WAL").ok();
        conn.pragma_update(None, "busy_timeout", 5000).ok();
        conn.pragma_update(None, "synchronous", "NORMAL").ok();

        conn.execute_batch(
            "
            CREATE TABLE IF NOT EXISTS kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                profile TEXT,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0,
                rev INTEGER NOT NULL DEFAULT 0,
                doc_json TEXT NOT NULL,
                synced_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chats_updated ON chats(updated DESC);
            CREATE TABLE IF NOT EXISTS chat_msgs (
                rowid INTEGER PRIMARY KEY,
                chat_id TEXT NOT NULL,
                msg_id TEXT,
                role TEXT NOT NULL,
                at REAL,
                body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_msgs_chat ON chat_msgs(chat_id);
            CREATE TABLE IF NOT EXISTS memories (
                profile TEXT PRIMARY KEY,
                doc_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS code_sessions (
                id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                agent TEXT,
                title TEXT NOT NULL,
                updated_at TEXT,
                state_json TEXT,
                meta_json TEXT NOT NULL,
                epoch TEXT,
                last_n INTEGER NOT NULL DEFAULT 0,
                synced_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_code_sessions_updated ON code_sessions(updated_at DESC);
            CREATE TABLE IF NOT EXISTS code_frames (
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                frame_json TEXT NOT NULL,
                PRIMARY KEY (session_id, seq)
            );
            CREATE TABLE IF NOT EXISTS code_msgs (
                rowid INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_code_msgs_session ON code_msgs(session_id);
            CREATE TABLE IF NOT EXISTS image_gallery (
                id TEXT PRIMARY KEY,
                created REAL NOT NULL,
                meta_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_gallery_created ON image_gallery(created DESC);
            CREATE TABLE IF NOT EXISTS blobs (
                cache_key TEXT PRIMARY KEY,
                rel_path TEXT NOT NULL,
                mime TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                last_access INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_blobs_lru ON blobs(last_access ASC);
            CREATE TABLE IF NOT EXISTS drafts (
                scope_key TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                body_json TEXT,
                created_at INTEGER NOT NULL
            );
            ",
        )
        .map_err(|e| format!("init schema: {e}"))?;

        let fts_enabled = conn
            .execute_batch(
                "
                CREATE VIRTUAL TABLE IF NOT EXISTS chat_fts USING fts5(
                    body, content='chat_msgs', content_rowid='rowid', tokenize='trigram case_sensitive 0'
                );
                CREATE TRIGGER IF NOT EXISTS chat_msgs_ai AFTER INSERT ON chat_msgs BEGIN
                    INSERT INTO chat_fts(rowid, body) VALUES (new.rowid, new.body);
                END;
                CREATE TRIGGER IF NOT EXISTS chat_msgs_ad AFTER DELETE ON chat_msgs BEGIN
                    INSERT INTO chat_fts(chat_fts, rowid, body) VALUES ('delete', old.rowid, old.body);
                END;
                CREATE TRIGGER IF NOT EXISTS chat_msgs_au AFTER UPDATE ON chat_msgs BEGIN
                    INSERT INTO chat_fts(chat_fts, rowid, body) VALUES ('delete', old.rowid, old.body);
                    INSERT INTO chat_fts(rowid, body) VALUES (new.rowid, new.body);
                END;

                CREATE VIRTUAL TABLE IF NOT EXISTS code_fts USING fts5(
                    body, content='code_msgs', content_rowid='rowid', tokenize='trigram case_sensitive 0'
                );
                CREATE TRIGGER IF NOT EXISTS code_msgs_ai AFTER INSERT ON code_msgs BEGIN
                    INSERT INTO code_fts(rowid, body) VALUES (new.rowid, new.body);
                END;
                CREATE TRIGGER IF NOT EXISTS code_msgs_ad AFTER DELETE ON code_msgs BEGIN
                    INSERT INTO code_fts(code_fts, rowid, body) VALUES ('delete', old.rowid, old.body);
                END;
                CREATE TRIGGER IF NOT EXISTS code_msgs_au AFTER UPDATE ON code_msgs BEGIN
                    INSERT INTO code_fts(code_fts, rowid, body) VALUES ('delete', old.rowid, old.body);
                    INSERT INTO code_fts(rowid, body) VALUES (new.rowid, new.body);
                END;
                ",
            )
            .is_ok();

        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
            root: root.to_path_buf(),
            blobs_dir,
            max_blob_bytes: Arc::new(Mutex::new(max_blob_mb.saturating_mul(1024 * 1024))),
            fts_enabled,
        })
    }

    pub fn set_max_blob_mb(&self, mb: u64) {
        if let Ok(mut g) = self.max_blob_bytes.lock() {
            *g = mb.saturating_mul(1024 * 1024);
        }
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    // ------------------------------------------------------------ KV
    pub fn set_kv(&self, key: &str, value: &Value) {
        if let Ok(raw) = serde_json::to_string(value) {
            if let Ok(conn) = self.lock_conn() {
                let _ = conn.execute(
                    "INSERT INTO kv (key, value, updated_at) VALUES (?1, ?2, ?3)
                     ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    params![key, raw, now_ms()],
                );
            }
        }
    }

    pub fn get_kv(&self, key: &str) -> Option<Value> {
        let conn = self.lock_conn().ok()?;
        let raw: Option<String> = conn
            .query_row("SELECT value FROM kv WHERE key=?1", params![key], |r| r.get(0))
            .optional()
            .ok()?;
        raw.and_then(|s| serde_json::from_str(&s).ok())
    }

    // ------------------------------------------------------------ Memories
    pub fn set_memories(&self, profile: &str, doc: &Value) {
        if let Ok(raw) = serde_json::to_string(doc) {
            if let Ok(conn) = self.lock_conn() {
                let _ = conn.execute(
                    "INSERT INTO memories (profile, doc_json, updated_at) VALUES (?1, ?2, ?3)
                     ON CONFLICT(profile) DO UPDATE SET doc_json=excluded.doc_json, updated_at=excluded.updated_at",
                    params![profile, raw, now_ms()],
                );
            }
        }
    }

    pub fn get_memories(&self, profile: &str) -> Option<Value> {
        let conn = self.lock_conn().ok()?;
        let raw: Option<String> = conn
            .query_row("SELECT doc_json FROM memories WHERE profile=?1", params![profile], |r| r.get(0))
            .optional()
            .ok()?;
        raw.and_then(|s| serde_json::from_str(&s).ok())
    }

    // ------------------------------------------------------------ Chats
    pub fn upsert_chat(&self, doc: &Value) -> Result<(), String> {
        let id = doc
            .get("id")
            .and_then(Value::as_str)
            .ok_or_else(|| "chat missing id".to_string())?;
        let title = doc
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("Chat")
            .to_string();
        let profile = doc.get("profile").and_then(Value::as_str).map(str::to_string);
        let created = doc
            .get("created")
            .and_then(Value::as_f64)
            .unwrap_or_else(|| now_ms() as f64);
        let updated = doc
            .get("updated")
            .and_then(Value::as_f64)
            .unwrap_or(created);
        let pinned = if doc.get("pinned").and_then(Value::as_bool).unwrap_or(false) {
            1i64
        } else {
            0i64
        };
        let rev = doc.get("rev").and_then(Value::as_i64).unwrap_or(0);
        let raw = serde_json::to_string(doc).map_err(|e| e.to_string())?;
        let entries = extract_chat_index_entries(doc);

        let mut conn = self.lock_conn().map_err(|e| e.to_string())?;
        let tx = conn.transaction().map_err(|e| e.to_string())?;
        tx.execute(
            "INSERT INTO chats (id, title, profile, created, updated, pinned, rev, doc_json, synced_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
             ON CONFLICT(id) DO UPDATE SET
               title=excluded.title, profile=excluded.profile, created=excluded.created,
               updated=excluded.updated, pinned=excluded.pinned, rev=excluded.rev,
               doc_json=excluded.doc_json, synced_at=excluded.synced_at",
            params![id, title, profile, created, updated, pinned, rev, raw, now_ms()],
        )
        .map_err(|e| e.to_string())?;

        tx.execute("DELETE FROM chat_msgs WHERE chat_id=?1", params![id])
            .map_err(|e| e.to_string())?;
        {
            let mut stmt = tx
                .prepare("INSERT INTO chat_msgs (chat_id, msg_id, role, at, body) VALUES (?1, ?2, ?3, ?4, ?5)")
                .map_err(|e| e.to_string())?;
            for (mid, role, at, body) in entries {
                stmt.execute(params![id, mid, role, at, body])
                    .map_err(|e| e.to_string())?;
            }
        }
        tx.commit().map_err(|e| e.to_string())
    }

    pub fn list_chats(&self) -> Vec<Value> {
        let Ok(conn) = self.lock_conn() else {
            return vec![];
        };
        let Ok(mut stmt) = conn.prepare(
            "SELECT id, title, profile, created, updated, pinned, rev
             FROM chats ORDER BY pinned DESC, updated DESC",
        ) else {
            return vec![];
        };
        let Ok(rows) = stmt.query_map([], |r| {
            let id: String = r.get(0)?;
            let title: String = r.get(1)?;
            let profile: Option<String> = r.get(2)?;
            let created: f64 = r.get(3)?;
            let updated: f64 = r.get(4)?;
            let pinned: i64 = r.get(5)?;
            let rev: i64 = r.get(6)?;
            Ok(json!({
                "id": id,
                "title": title,
                "profile": profile,
                "created": created,
                "updated": updated,
                "pinned": pinned != 0,
                "rev": rev,
            }))
        }) else {
            return vec![];
        };
        rows.filter_map(Result::ok).collect()
    }

    pub fn chat_revs(&self) -> std::collections::HashMap<String, i64> {
        let mut out = std::collections::HashMap::new();
        let Ok(conn) = self.lock_conn() else {
            return out;
        };
        if let Ok(mut stmt) = conn.prepare("SELECT id, rev FROM chats") {
            if let Ok(rows) = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))) {
                for (id, rev) in rows.flatten() {
                    out.insert(id, rev);
                }
            }
        }
        out
    }

    pub fn get_chat(&self, id: &str) -> Option<Value> {
        let conn = self.lock_conn().ok()?;
        let raw: Option<String> = conn
            .query_row("SELECT doc_json FROM chats WHERE id=?1", params![id], |r| r.get(0))
            .optional()
            .ok()?;
        raw.and_then(|s| serde_json::from_str(&s).ok())
    }

    pub fn delete_chat(&self, id: &str) {
        if let Ok(mut conn) = self.lock_conn() {
            if let Ok(tx) = conn.transaction() {
                let _ = tx.execute("DELETE FROM chat_msgs WHERE chat_id=?1", params![id]);
                let _ = tx.execute("DELETE FROM chats WHERE id=?1", params![id]);
                let _ = tx.commit();
            }
        }
    }

    pub fn delete_all_chats(&self) {
        if let Ok(mut conn) = self.lock_conn() {
            if let Ok(tx) = conn.transaction() {
                let _ = tx.execute("DELETE FROM chat_msgs", []);
                let _ = tx.execute("DELETE FROM chats", []);
                let _ = tx.commit();
            }
        }
    }

    pub fn prune_chats(&self, keep: &HashSet<String>) {
        let existing: Vec<String> = self.chat_revs().into_keys().collect();
        for id in existing {
            if !keep.contains(&id) {
                self.delete_chat(&id);
            }
        }
    }

    // ------------------------------------------------------------ Code Sessions & Work History
    pub fn upsert_code_session_meta(&self, meta: &Value) {
        let Some(id) = meta.get("id").and_then(Value::as_str) else {
            return;
        };
        let project = meta.get("project").and_then(Value::as_str).unwrap_or("");
        let agent = meta.get("agent").and_then(Value::as_str);
        let title = meta
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("Code session");
        let updated_at = meta
            .get("updatedAt")
            .and_then(Value::as_str)
            .map(str::to_string)
            .or_else(|| meta.get("updatedAt").and_then(Value::as_i64).map(|v| v.to_string()));
        let Ok(raw) = serde_json::to_string(meta) else {
            return;
        };
        if let Ok(conn) = self.lock_conn() {
            let _ = conn.execute(
                "INSERT INTO code_sessions (id, project, agent, title, updated_at, meta_json, synced_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
                 ON CONFLICT(id) DO UPDATE SET
                   project=CASE WHEN excluded.project != '' THEN excluded.project ELSE code_sessions.project END,
                   agent=COALESCE(excluded.agent, code_sessions.agent),
                   title=excluded.title,
                   updated_at=COALESCE(excluded.updated_at, code_sessions.updated_at),
                   meta_json=excluded.meta_json,
                   synced_at=excluded.synced_at",
                params![id, project, agent, title, updated_at, raw, now_ms()],
            );
        }
    }

    pub fn list_code_sessions(&self, project_filter: Option<&str>) -> Vec<Value> {
        let Ok(conn) = self.lock_conn() else {
            return vec![];
        };
        let mut out = vec![];
        let sql = if project_filter.is_some() && project_filter != Some("all") {
            "SELECT meta_json FROM code_sessions WHERE project=?1 ORDER BY updated_at DESC"
        } else {
            "SELECT meta_json FROM code_sessions ORDER BY updated_at DESC"
        };
        let Ok(mut stmt) = conn.prepare(sql) else {
            return out;
        };
        let rows: Vec<String> = if let Some(p) = project_filter.filter(|p| *p != "all") {
            stmt.query_map(params![p], |r| r.get::<_, String>(0))
                .map(|it| it.flatten().collect())
                .unwrap_or_default()
        } else {
            stmt.query_map([], |r| r.get::<_, String>(0))
                .map(|it| it.flatten().collect())
                .unwrap_or_default()
        };
        for raw in rows {
            if let Ok(mut v) = serde_json::from_str::<Value>(&raw) {
                if let Some(obj) = v.as_object_mut() {
                    obj.insert("busy".into(), Value::Bool(false));
                    obj.insert("live".into(), Value::Bool(false));
                }
                out.push(v);
            }
        }
        out
    }

    pub fn code_session_sync_state(&self, sid: &str) -> Option<(Option<String>, Option<String>, i64)> {
        let conn = self.lock_conn().ok()?;
        conn.query_row(
            "SELECT updated_at, epoch, last_n FROM code_sessions WHERE id=?1",
            params![sid],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()
        .ok()?
    }

    pub fn delete_code_session(&self, sid: &str) {
        if let Ok(mut conn) = self.lock_conn() {
            if let Ok(tx) = conn.transaction() {
                let _ = tx.execute("DELETE FROM code_frames WHERE session_id=?1", params![sid]);
                let _ = tx.execute("DELETE FROM code_msgs WHERE session_id=?1", params![sid]);
                let _ = tx.execute("DELETE FROM code_sessions WHERE id=?1", params![sid]);
                let _ = tx.commit();
            }
        }
    }

    /// Lock the connection, recovering from a poisoned mutex: a panic in one call must not make
    /// every later chat, outbox and search call silently do nothing.
    fn lock_conn(&self) -> Result<std::sync::MutexGuard<'_, Connection>, String> {
        Ok(self.conn.lock().unwrap_or_else(|e| e.into_inner()))
    }

    /// Ids of every Code session in the mirror.
    pub fn code_session_ids(&self) -> Vec<String> {
        let Ok(conn) = self.lock_conn() else {
            return vec![];
        };
        conn.prepare("SELECT id FROM code_sessions")
            .and_then(|mut s| {
                let it = s.query_map([], |r| r.get::<_, String>(0))?;
                Ok(it.flatten().collect())
            })
            .unwrap_or_default()
    }

    /// Drop mirrored Code sessions (frames, messages, search rows) the server no longer lists.
    pub fn prune_code_sessions(&self, keep: &HashSet<String>) {
        for id in self.code_session_ids() {
            if !keep.contains(&id) {
                self.delete_code_session(&id);
            }
        }
    }

    pub fn save_code_history(
        &self,
        sid: &str,
        state: &Value,
        frames: &[Value],
        reset: bool,
    ) -> Result<(), String> {
        let state_raw = serde_json::to_string(state).map_err(|e| e.to_string())?;
        let epoch = state.get("epoch").and_then(Value::as_str).unwrap_or("");
        let project = state.get("project").and_then(Value::as_str).unwrap_or("");
        let agent = state.get("agent").and_then(Value::as_str);

        let mut conn = self.lock_conn().map_err(|e| e.to_string())?;
        let tx = conn.transaction().map_err(|e| e.to_string())?;

        // Ensure a code_sessions row exists even if opened before listing
        let exists: i64 = tx
            .query_row("SELECT COUNT(1) FROM code_sessions WHERE id=?1", params![sid], |r| r.get(0))
            .unwrap_or(0);
        if exists == 0 {
            let meta = json!({
                "id": sid,
                "project": project,
                "agent": agent,
                "title": "Code session",
                "updatedAt": chrono::Utc::now().to_rfc3339(),
                "busy": false,
                "live": false,
            });
            let _ = tx.execute(
                "INSERT INTO code_sessions (id, project, agent, title, updated_at, state_json, meta_json, epoch, last_n, synced_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, 0, ?9)",
                params![
                    sid,
                    project,
                    agent,
                    "Code session",
                    chrono::Utc::now().to_rfc3339(),
                    &state_raw,
                    serde_json::to_string(&meta).unwrap_or_else(|_| "{}".into()),
                    epoch,
                    now_ms()
                ],
            );
        }

        if reset {
            tx.execute("DELETE FROM code_frames WHERE session_id=?1", params![sid])
                .map_err(|e| e.to_string())?;
        }

        let mut max_n: i64 = tx
            .query_row(
                "SELECT COALESCE(MAX(seq), 0) FROM code_frames WHERE session_id=?1",
                params![sid],
                |r| r.get(0),
            )
            .unwrap_or(0);

        {
            let mut stmt = tx
                .prepare(
                    "INSERT INTO code_frames (session_id, seq, frame_json) VALUES (?1, ?2, ?3)
                     ON CONFLICT(session_id, seq) DO UPDATE SET frame_json=excluded.frame_json",
                )
                .map_err(|e| e.to_string())?;
            for f in frames {
                let seq = f.get("n").and_then(Value::as_i64).unwrap_or(max_n + 1);
                if seq > max_n {
                    max_n = seq;
                }
                let raw = serde_json::to_string(f).map_err(|e| e.to_string())?;
                stmt.execute(params![sid, seq, raw]).map_err(|e| e.to_string())?;
            }
        }

        tx.execute(
            "UPDATE code_sessions SET state_json=?2, epoch=?3, last_n=?4, synced_at=?5 WHERE id=?1",
            params![sid, state_raw, epoch, max_n, now_ms()],
        )
        .map_err(|e| e.to_string())?;

        // Re-index code_msgs for full-text search from all frames of this session. Skip it when
        // nothing changed: a state-only sync would otherwise re-parse the whole session.
        if !reset && frames.is_empty() {
            return tx.commit().map_err(|e| e.to_string());
        }
        let all_frames: Vec<Value> = {
            let mut stmt = tx
                .prepare("SELECT frame_json FROM code_frames WHERE session_id=?1 ORDER BY seq ASC")
                .map_err(|e| e.to_string())?;
            let rows = stmt
                .query_map(params![sid], |r| r.get::<_, String>(0))
                .map_err(|e| e.to_string())?;
            rows.flatten()
                .filter_map(|s| serde_json::from_str::<Value>(&s).ok())
                .collect()
        };
        let entries = extract_code_index_entries(&all_frames);
        tx.execute("DELETE FROM code_msgs WHERE session_id=?1", params![sid])
            .map_err(|e| e.to_string())?;
        {
            let mut stmt = tx
                .prepare("INSERT INTO code_msgs (session_id, kind, body) VALUES (?1, ?2, ?3)")
                .map_err(|e| e.to_string())?;
            for (kind, body) in entries {
                stmt.execute(params![sid, kind, body]).map_err(|e| e.to_string())?;
            }
        }

        tx.commit().map_err(|e| e.to_string())
    }

    pub fn get_code_replay(&self, sid: &str) -> Option<(Value, Vec<Value>)> {
        let conn = self.lock_conn().ok()?;
        let (state_json, meta_json, project, agent): (Option<String>, String, String, Option<String>) = conn
            .query_row(
                "SELECT state_json, meta_json, project, agent FROM code_sessions WHERE id=?1",
                params![sid],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()
            .ok()??;

        let mut state = state_json
            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
            .unwrap_or_else(|| {
                let _meta: Value = serde_json::from_str(&meta_json).unwrap_or_else(|_| json!({}));
                json!({
                    "id": sid,
                    "epoch": "offline",
                    "project": project,
                    "agent": agent,
                    "pending": [],
                })
            });
        if let Some(obj) = state.as_object_mut() {
            obj.insert("alive".into(), Value::Bool(false));
            obj.insert("busy".into(), Value::Bool(false));
            obj.insert("pending".into(), json!([]));
            obj.insert("offline".into(), Value::Bool(true));
        }

        let mut stmt = conn
            .prepare("SELECT frame_json FROM code_frames WHERE session_id=?1 ORDER BY seq ASC")
            .ok()?;
        let frames: Vec<Value> = stmt
            .query_map(params![sid], |r| r.get::<_, String>(0))
            .ok()?
            .flatten()
            .filter_map(|s| serde_json::from_str::<Value>(&s).ok())
            .collect();

        Some((state, frames))
    }

    // ------------------------------------------------------------ Image Gallery
    pub fn upsert_gallery_items(&self, items: &[Value]) {
        let Ok(mut conn) = self.lock_conn() else {
            return;
        };
        let Ok(tx) = conn.transaction() else {
            return;
        };
        if let Ok(mut stmt) = tx.prepare(
            "INSERT INTO image_gallery (id, created, meta_json) VALUES (?1, ?2, ?3)
             ON CONFLICT(id) DO UPDATE SET created=excluded.created, meta_json=excluded.meta_json",
        ) {
            for item in items {
                let Some(id) = item.get("id").and_then(Value::as_str) else {
                    continue;
                };
                let created = item
                    .get("created")
                    .and_then(Value::as_f64)
                    .unwrap_or_else(|| now_ms() as f64 / 1000.0);
                if let Ok(raw) = serde_json::to_string(item) {
                    let _ = stmt.execute(params![id, created, raw]);
                }
            }
        }
        let _ = tx.commit();
    }

    pub fn list_gallery(&self, before: Option<&str>, limit: usize) -> Value {
        let Ok(conn) = self.lock_conn() else {
            return json!({ "items": [], "more": false });
        };
        let lim = (limit.clamp(1, 200) + 1) as i64;
        let rows: Vec<String> = if let Some(b) = before {
            let before_ts: Option<f64> = conn
                .query_row("SELECT created FROM image_gallery WHERE id=?1", params![b], |r| r.get(0))
                .optional()
                .ok()
                .flatten();
            if let Some(ts) = before_ts {
                conn.prepare("SELECT meta_json FROM image_gallery WHERE created < ?1 ORDER BY created DESC LIMIT ?2")
                    .and_then(|mut s| {
                        let it = s.query_map(params![ts, lim], |r| r.get::<_, String>(0))?;
                        Ok(it.flatten().collect())
                    })
                    .unwrap_or_default()
            } else {
                vec![]
            }
        } else {
            conn.prepare("SELECT meta_json FROM image_gallery ORDER BY created DESC LIMIT ?1")
                .and_then(|mut s| {
                    let it = s.query_map(params![lim], |r| r.get::<_, String>(0))?;
                    Ok(it.flatten().collect())
                })
                .unwrap_or_default()
        };
        let more = rows.len() > limit;
        let items: Vec<Value> = rows
            .into_iter()
            .take(limit)
            .filter_map(|s| serde_json::from_str(&s).ok())
            .collect();
        json!({ "items": items, "more": more })
    }

    pub fn get_gallery_item(&self, id: &str) -> Option<Value> {
        let conn = self.lock_conn().ok()?;
        let raw: Option<String> = conn
            .query_row("SELECT meta_json FROM image_gallery WHERE id=?1", params![id], |r| r.get(0))
            .optional()
            .ok()?;
        raw.and_then(|s| serde_json::from_str(&s).ok())
    }

    /// Drop mirrored gallery rows the server no longer returns. `min_created` is the oldest
    /// `created` in a page that was cut short (`more`): older rows are outside the fetched window
    /// and are kept. `None` means the page was complete, so every row not in `keep` goes.
    pub fn prune_gallery(&self, keep: &HashSet<String>, min_created: Option<f64>) {
        let Ok(conn) = self.lock_conn() else {
            return;
        };
        let rows: Vec<(String, f64)> = conn
            .prepare("SELECT id, created FROM image_gallery")
            .and_then(|mut s| {
                let it = s.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))?;
                Ok(it.flatten().collect())
            })
            .unwrap_or_default();
        for (id, created) in rows {
            if keep.contains(&id) || min_created.map_or(false, |m| created < m) {
                continue;
            }
            let _ = conn.execute("DELETE FROM image_gallery WHERE id=?1", params![id]);
        }
    }

    pub fn delete_gallery_item(&self, id: &str) {
        if let Ok(conn) = self.lock_conn() {
            let _ = conn.execute("DELETE FROM image_gallery WHERE id=?1", params![id]);
        }
    }

    // ------------------------------------------------------------ Blobs (Attachments, Gallery Files, Proxied Images)
    pub fn put_blob(&self, cache_key: &str, mime: &str, bytes: &[u8]) {
        if bytes.is_empty() {
            return;
        }
        let max_bytes = self.max_blob_bytes.lock().map(|g| *g).unwrap_or(2 * 1024 * 1024 * 1024);
        if max_bytes == 0 || (bytes.len() as u64) > max_bytes {
            return;
        }
        let mut h = Sha256::new();
        h.update(cache_key.as_bytes());
        let name = hex::encode(h.finalize());
        let sub = &name[..2];
        let dir = self.blobs_dir.join(sub);
        if fs::create_dir_all(&dir).is_err() {
            return;
        }
        let rel = format!("{sub}/{name}");
        let full = self.blobs_dir.join(&rel);
        let tmp = self.blobs_dir.join(format!("{rel}.tmp"));
        if fs::write(&tmp, bytes).is_err() || fs::rename(&tmp, &full).is_err() {
            let _ = fs::remove_file(&tmp);
            return;
        }

        let mut doomed: Vec<PathBuf> = Vec::new();
        if let Ok(conn) = self.lock_conn() {
            let _ = conn.execute(
                "INSERT INTO blobs (cache_key, rel_path, mime, size_bytes, last_access)
                 VALUES (?1, ?2, ?3, ?4, ?5)
                 ON CONFLICT(cache_key) DO UPDATE SET
                   rel_path=excluded.rel_path, mime=excluded.mime,
                   size_bytes=excluded.size_bytes, last_access=excluded.last_access",
                params![cache_key, rel, mime, bytes.len() as i64, now_ms()],
            );
            // LRU eviction if over budget
            let total: i64 = conn
                .query_row("SELECT COALESCE(SUM(size_bytes), 0) FROM blobs", [], |r| r.get(0))
                .unwrap_or(0);
            if total as u64 > max_bytes {
                let mut excess = (total as u64) - max_bytes;
                if let Ok(mut stmt) = conn.prepare(
                    "SELECT cache_key, rel_path, size_bytes FROM blobs ORDER BY last_access ASC LIMIT 200",
                ) {
                    let victims: Vec<(String, String, i64)> = stmt
                        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
                        .map(|it| it.flatten().collect())
                        .unwrap_or_default();
                    for (k, rp, sz) in victims {
                        if k == cache_key {
                            continue;
                        }
                        doomed.push(self.blobs_dir.join(&rp));
                        let _ = conn.execute("DELETE FROM blobs WHERE cache_key=?1", params![k]);
                        let sz_u = sz.max(0) as u64;
                        if sz_u >= excess {
                            break;
                        }
                        excess -= sz_u;
                    }
                }
            }
        }
        // Delete evicted files after the DB lock is released.
        for path in doomed {
            let _ = fs::remove_file(path);
        }
    }

    pub fn has_blob(&self, cache_key: &str) -> bool {
        let Ok(conn) = self.lock_conn() else {
            return false;
        };
        let rel: Option<String> = conn
            .query_row("SELECT rel_path FROM blobs WHERE cache_key=?1", params![cache_key], |r| r.get(0))
            .optional()
            .ok()
            .flatten();
        rel.map(|r| self.blobs_dir.join(r).is_file()).unwrap_or(false)
    }

    pub fn get_blob(&self, cache_key: &str) -> Option<(String, Vec<u8>)> {
        let (rel, mime): (String, String) = {
            let conn = self.lock_conn().ok()?;
            conn.query_row(
                "SELECT rel_path, mime FROM blobs WHERE cache_key=?1",
                params![cache_key],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .ok()??
        };
        // Read the file without holding the shared DB lock.
        let data = fs::read(self.blobs_dir.join(&rel)).ok()?;
        if let Ok(conn) = self.lock_conn() {
            let _ = conn.execute(
                "UPDATE blobs SET last_access=?2 WHERE cache_key=?1",
                params![cache_key, now_ms()],
            );
        }
        Some((mime, data))
    }

    pub fn clear_blobs(&self) {
        if let Ok(conn) = self.lock_conn() {
            let _ = conn.execute("DELETE FROM blobs", []);
        }
        let _ = fs::remove_dir_all(&self.blobs_dir);
        let _ = fs::create_dir_all(&self.blobs_dir);
    }

    // ------------------------------------------------------------ Outbox & Drafts
    pub fn enqueue_outbox(&self, method: &str, path: &str, body_json: Option<&str>) {
        if let Ok(conn) = self.lock_conn() {
            let mut body: Option<String> = body_json.map(str::to_string);
            // Coalesce consecutive PUTs to the same path so only the latest state replays.
            if method == "PUT" {
                let old: Option<String> = conn
                    .query_row(
                        "SELECT body_json FROM outbox WHERE method='PUT' AND path=?1 ORDER BY id ASC LIMIT 1",
                        params![path],
                        |r| r.get::<_, Option<String>>(0),
                    )
                    .ok()
                    .flatten();
                if let (Some(old), Some(new)) = (old.as_deref(), body.as_deref()) {
                    body = Some(coalesce_put_body(path, old, new));
                }
                let _ = conn.execute(
                    "DELETE FROM outbox WHERE method='PUT' AND path=?1",
                    params![path],
                );
            }
            let _ = conn.execute(
                "INSERT INTO outbox (method, path, body_json, created_at) VALUES (?1, ?2, ?3, ?4)",
                params![method, path, body, now_ms()],
            );
        }
    }

    pub fn list_outbox(&self) -> Vec<OutboxItem> {
        let Ok(conn) = self.lock_conn() else {
            return vec![];
        };
        let Ok(mut stmt) = conn.prepare(
            "SELECT id, method, path, body_json, created_at FROM outbox ORDER BY id ASC",
        ) else {
            return vec![];
        };
        stmt.query_map([], |r| {
            Ok(OutboxItem {
                id: r.get(0)?,
                method: r.get(1)?,
                path: r.get(2)?,
                body_json: r.get(3)?,
                created_at: r.get(4)?,
            })
        })
        .map(|it| it.flatten().collect())
        .unwrap_or_default()
    }

    pub fn remove_outbox(&self, id: i64) {
        if let Ok(conn) = self.lock_conn() {
            let _ = conn.execute("DELETE FROM outbox WHERE id=?1", params![id]);
        }
    }

    pub fn save_draft(&self, scope_key: &str, text: &str) {
        if let Ok(conn) = self.lock_conn() {
            if text.trim().is_empty() {
                let _ = conn.execute("DELETE FROM drafts WHERE scope_key=?1", params![scope_key]);
            } else {
                let _ = conn.execute(
                    "INSERT INTO drafts (scope_key, text, updated_at) VALUES (?1, ?2, ?3)
                     ON CONFLICT(scope_key) DO UPDATE SET text=excluded.text, updated_at=excluded.updated_at",
                    params![scope_key, text, now_ms()],
                );
            }
        }
    }

    pub fn get_draft(&self, scope_key: &str) -> Option<String> {
        let conn = self.lock_conn().ok()?;
        conn.query_row("SELECT text FROM drafts WHERE scope_key=?1", params![scope_key], |r| r.get(0))
            .optional()
            .ok()
            .flatten()
    }

    // ------------------------------------------------------------ Stats
    pub fn stats(&self) -> MirrorStats {
        let Ok(conn) = self.lock_conn() else {
            return MirrorStats {
                chats: 0,
                code_sessions: 0,
                gallery_items: 0,
                blob_count: 0,
                blob_bytes: 0,
                outbox_count: 0,
            };
        };
        let q1 = |sql: &str| -> i64 {
            conn.query_row(sql, [], |r| r.get(0)).unwrap_or(0)
        };
        MirrorStats {
            chats: q1("SELECT COUNT(1) FROM chats"),
            code_sessions: q1("SELECT COUNT(1) FROM code_sessions"),
            gallery_items: q1("SELECT COUNT(1) FROM image_gallery"),
            blob_count: q1("SELECT COUNT(1) FROM blobs"),
            blob_bytes: q1("SELECT COALESCE(SUM(size_bytes), 0) FROM blobs"),
            outbox_count: q1("SELECT COUNT(1) FROM outbox"),
        }
    }

    // ------------------------------------------------------------ Unified Offline Search (Chats + Code)
    pub fn search_all(&self, raw_query: &str, limit: usize) -> Vec<SearchHit> {
        let q = raw_query.trim();
        let Ok(conn) = self.lock_conn() else {
            return vec![];
        };

        // Empty query: return most recent chats and code sessions
        if q.is_empty() {
            let mut hits = Vec::new();
            if let Ok(mut stmt) = conn.prepare(
                "SELECT id, title, profile, updated FROM chats ORDER BY pinned DESC, updated DESC LIMIT ?1",
            ) {
                if let Ok(rows) = stmt.query_map(params![limit.min(12) as i64], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, Option<String>>(2)?,
                        r.get::<_, f64>(3)?,
                    ))
                }) {
                    for (id, title, profile, updated) in rows.flatten() {
                        hits.push(SearchHit {
                            kind: "chat".into(),
                            hash: format!("#c={id}"),
                            subtitle: profile.unwrap_or_else(|| "Chat".into()),
                            snippet: String::new(),
                            id,
                            title,
                            updated,
                        });
                    }
                }
            }
            if let Ok(mut stmt) = conn.prepare(
                "SELECT id, title, project, updated_at FROM code_sessions ORDER BY updated_at DESC LIMIT ?1",
            ) {
                if let Ok(rows) = stmt.query_map(params![(limit / 2).max(4) as i64], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Option<String>>(3)?,
                    ))
                }) {
                    for (id, title, project, updated_at) in rows.flatten() {
                        let repo = project.rsplit('/').find(|s| !s.is_empty()).unwrap_or("Code");
                        hits.push(SearchHit {
                            kind: "code".into(),
                            hash: format!("#code={id}"),
                            subtitle: format!("Code · {repo}"),
                            snippet: String::new(),
                            id,
                            title,
                            updated: parse_iso_ms(updated_at.as_deref()),
                        });
                    }
                }
            }
            hits.truncate(limit);
            return hits;
        }

        let (long_terms, short_terms) = split_search_terms(q);
        let all_terms: Vec<String> = long_terms.iter().chain(short_terms.iter()).cloned().collect();
        let mut hits: Vec<SearchHit> = Vec::new();
        let mut seen: HashSet<(String, String)> = HashSet::new();

        // 1. Chat title matches
        let like_pat = format!("%{}%", q.to_lowercase());
        if let Ok(mut stmt) = conn.prepare(
            "SELECT id, title, profile, updated FROM chats WHERE lower(title) LIKE ?1 ORDER BY updated DESC LIMIT 12",
        ) {
            if let Ok(rows) = stmt.query_map(params![&like_pat], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, f64>(3)?,
                ))
            }) {
                for (id, title, profile, updated) in rows.flatten() {
                    if seen.insert(("chat".into(), id.clone())) {
                        hits.push(SearchHit {
                            kind: "chat".into(),
                            hash: format!("#c={id}"),
                            subtitle: profile.unwrap_or_else(|| "Chat".into()),
                            snippet: String::new(),
                            id,
                            title,
                            updated,
                        });
                    }
                }
            }
        }

        // 2. Chat body full-text search (FTS5 trigram when >=3 chars, else substring)
        if self.fts_enabled && !long_terms.is_empty() {
            let match_expr = long_terms
                .iter()
                .map(|t| format!("\"{}\"", t.replace('"', "")))
                .collect::<Vec<_>>()
                .join(" ");
            let sql = "
                SELECT m.chat_id, c.title, c.profile, c.updated, m.body
                FROM chat_fts f
                JOIN chat_msgs m ON m.rowid = f.rowid
                JOIN chats c ON c.id = m.chat_id
                WHERE chat_fts MATCH ?1
                ORDER BY bm25(chat_fts), c.updated DESC
                LIMIT 40
            ";
            if let Ok(mut stmt) = conn.prepare(sql) {
                if let Ok(rows) = stmt.query_map(params![match_expr], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, Option<String>>(2)?,
                        r.get::<_, f64>(3)?,
                        r.get::<_, String>(4)?,
                    ))
                }) {
                    for (id, title, profile, updated, body) in rows.flatten() {
                        let low = body.to_lowercase();
                        if !short_terms.iter().all(|s| low.contains(s)) {
                            continue;
                        }
                        if seen.insert(("chat".into(), id.clone())) {
                            hits.push(SearchHit {
                                kind: "chat".into(),
                                hash: format!("#c={id}"),
                                subtitle: profile.unwrap_or_else(|| "Chat".into()),
                                snippet: make_snippet(&body, &all_terms, 110),
                                id,
                                title,
                                updated,
                            });
                        }
                    }
                }
            }
        } else if !all_terms.is_empty() {
            if let Ok(mut stmt) = conn.prepare(
                "SELECT m.chat_id, c.title, c.profile, c.updated, m.body
                 FROM chat_msgs m JOIN chats c ON c.id = m.chat_id
                 WHERE lower(m.body) LIKE ?1
                 ORDER BY c.updated DESC LIMIT 30",
            ) {
                if let Ok(rows) = stmt.query_map(params![&like_pat], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, Option<String>>(2)?,
                        r.get::<_, f64>(3)?,
                        r.get::<_, String>(4)?,
                    ))
                }) {
                    for (id, title, profile, updated, body) in rows.flatten() {
                        if seen.insert(("chat".into(), id.clone())) {
                            hits.push(SearchHit {
                                kind: "chat".into(),
                                hash: format!("#c={id}"),
                                subtitle: profile.unwrap_or_else(|| "Chat".into()),
                                snippet: make_snippet(&body, &all_terms, 110),
                                id,
                                title,
                                updated,
                            });
                        }
                    }
                }
            }
        }

        // 3. Code session title/project matches
        if let Ok(mut stmt) = conn.prepare(
            "SELECT id, title, project, updated_at FROM code_sessions
             WHERE lower(title) LIKE ?1 OR lower(project) LIKE ?1
             ORDER BY updated_at DESC LIMIT 12",
        ) {
            if let Ok(rows) = stmt.query_map(params![&like_pat], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, Option<String>>(3)?,
                ))
            }) {
                for (id, title, project, updated_at) in rows.flatten() {
                    if seen.insert(("code".into(), id.clone())) {
                        let repo = project.rsplit('/').find(|s| !s.is_empty()).unwrap_or("Code");
                        hits.push(SearchHit {
                            kind: "code".into(),
                            hash: format!("#code={id}"),
                            subtitle: format!("Code · {repo}"),
                            snippet: String::new(),
                            id,
                            title,
                            updated: parse_iso_ms(updated_at.as_deref()),
                        });
                    }
                }
            }
        }

        // 4. Code session body/tool/diff FTS5 search
        if self.fts_enabled && !long_terms.is_empty() {
            let match_expr = long_terms
                .iter()
                .map(|t| format!("\"{}\"", t.replace('"', "")))
                .collect::<Vec<_>>()
                .join(" ");
            let sql = "
                SELECT m.session_id, s.title, s.project, s.updated_at, m.body
                FROM code_fts f
                JOIN code_msgs m ON m.rowid = f.rowid
                JOIN code_sessions s ON s.id = m.session_id
                WHERE code_fts MATCH ?1
                ORDER BY bm25(code_fts), s.updated_at DESC
                LIMIT 30
            ";
            if let Ok(mut stmt) = conn.prepare(sql) {
                if let Ok(rows) = stmt.query_map(params![match_expr], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Option<String>>(3)?,
                        r.get::<_, String>(4)?,
                    ))
                }) {
                    for (id, title, project, updated_at, body) in rows.flatten() {
                        let low = body.to_lowercase();
                        if !short_terms.iter().all(|s| low.contains(s)) {
                            continue;
                        }
                        if seen.insert(("code".into(), id.clone())) {
                            let repo = project.rsplit('/').find(|s| !s.is_empty()).unwrap_or("Code");
                            hits.push(SearchHit {
                                kind: "code".into(),
                                hash: format!("#code={id}"),
                                subtitle: format!("Code · {repo}"),
                                snippet: make_snippet(&body, &all_terms, 110),
                                id,
                                title,
                                updated: parse_iso_ms(updated_at.as_deref()),
                            });
                        }
                    }
                }
            }
        }

        hits.truncate(limit);
        hits
    }
}

// ------------------------------------------------------------ Indexing helpers

fn clip_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

/// Iterative walk matching shiel/chat/store.py's index_entries (handles nested alts/branch tails).
fn extract_chat_index_entries(doc: &Value) -> Vec<(Option<String>, String, Option<f64>, String)> {
    let mut out = Vec::new();
    let mut stack: Vec<&Vec<Value>> = Vec::new();
    if let Some(msgs) = doc.get("messages").and_then(Value::as_array) {
        stack.push(msgs);
    }
    while let Some(list) = stack.pop() {
        for m in list {
            let Some(obj) = m.as_object() else {
                continue;
            };
            let role = obj.get("role").and_then(Value::as_str).unwrap_or("");
            let mid = obj.get("id").and_then(Value::as_str).map(str::to_string);
            let at = obj.get("at").and_then(Value::as_f64);
            let key = match role {
                "user" => "text",
                "assistant" => {
                    if obj.get("streaming").and_then(Value::as_bool).unwrap_or(false) {
                        continue;
                    }
                    "content"
                }
                _ => continue,
            };
            if let Some(body) = obj.get(key).and_then(Value::as_str) {
                if !body.trim().is_empty() {
                    out.push((mid.clone(), role.to_string(), at, clip_chars(body, INDEX_BODY_CHARS)));
                }
            }
            if let Some(alts) = obj.get("alts").and_then(Value::as_array) {
                for a in alts {
                    if let Some(alt_body) = a.get(key).and_then(Value::as_str) {
                        if !alt_body.trim().is_empty() {
                            out.push((
                                mid.clone(),
                                role.to_string(),
                                a.get("at").and_then(Value::as_f64),
                                clip_chars(alt_body, INDEX_BODY_CHARS),
                            ));
                        }
                    }
                    if let Some(tail) = a.get("tail").and_then(Value::as_array) {
                        stack.push(tail);
                    }
                }
            }
        }
    }
    if let Some(gist) = doc.get("gist").and_then(Value::as_str) {
        if !gist.trim().is_empty() {
            out.push((None, "gist".into(), None, clip_chars(gist, INDEX_BODY_CHARS)));
        }
    }
    out
}

/// Coalesce streamed Shiel Code frames into searchable chunks (user prompts, replies, commands, paths, diffs).
fn extract_code_index_entries(frames: &[Value]) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let mut cur_kind: Option<&str> = None;
    let mut cur_buf = String::new();

    let flush = |kind: &mut Option<&str>, buf: &mut String, out: &mut Vec<(String, String)>| {
        if let Some(k) = kind.take() {
            if !buf.trim().is_empty() {
                out.push((k.to_string(), clip_chars(buf, INDEX_BODY_CHARS)));
            }
            buf.clear();
        }
    };

    for f in frames {
        let ftype = f.get("type").and_then(Value::as_str).unwrap_or("");
        match ftype {
            "user_chunk" => {
                if cur_kind != Some("user") {
                    flush(&mut cur_kind, &mut cur_buf, &mut out);
                    cur_kind = Some("user");
                }
                if let Some(t) = f.get("text").and_then(Value::as_str) {
                    cur_buf.push_str(t);
                }
            }
            "message_chunk" => {
                if cur_kind != Some("assistant") {
                    flush(&mut cur_kind, &mut cur_buf, &mut out);
                    cur_kind = Some("assistant");
                }
                if let Some(t) = f.get("text").and_then(Value::as_str) {
                    cur_buf.push_str(t);
                }
            }
            "tool" => {
                flush(&mut cur_kind, &mut cur_buf, &mut out);
                let mut parts = Vec::new();
                for k in ["title", "command", "path", "description"] {
                    if let Some(s) = f.get(k).and_then(Value::as_str) {
                        if !s.trim().is_empty() {
                            parts.push(s.to_string());
                        }
                    }
                }
                if let Some(content) = f.get("content").and_then(Value::as_array) {
                    for c in content {
                        if let Some(p) = c.get("path").and_then(Value::as_str) {
                            parts.push(p.to_string());
                        }
                        if let Some(t) = c.get("newText").and_then(Value::as_str) {
                            parts.push(clip_chars(t, 2000));
                        }
                    }
                }
                let joined = parts.join(" ");
                if !joined.trim().is_empty() {
                    out.push(("tool".into(), clip_chars(&joined, INDEX_BODY_CHARS)));
                }
            }
            _ => {}
        }
    }
    flush(&mut cur_kind, &mut cur_buf, &mut out);
    out
}

fn is_cjk(c: char) -> bool {
    matches!(c as u32,
        0x2E80..=0x9FFF | 0xAC00..=0xD7AF | 0xF900..=0xFAFF | 0x20000..=0x2FA1F
    )
}

fn split_search_terms(query: &str) -> (Vec<String>, Vec<String>) {
    let mut long_terms = Vec::new();
    let mut short_terms = Vec::new();
    for raw in query.split(|c: char| {
        c.is_whitespace()
            || matches!(
                c,
                '"' | '\'' | ',' | '.' | '!' | '?' | ';' | ':' | '(' | ')' | '[' | ']' | '{' | '}' | '<' | '>' | '*' | '^' | '+' | '-' | '|' | '/' | '\\' | '~' | '，' | '。' | '、' | '！' | '？' | '；' | '：'
            )
    }) {
        let w = raw.trim().to_lowercase();
        if w.is_empty() {
            continue;
        }
        let chars: Vec<char> = w.chars().collect();
        if chars.iter().any(|&c| is_cjk(c)) && chars.len() > 4 {
            for win in chars.windows(3).take(8) {
                long_terms.push(win.iter().collect());
            }
        } else if chars.len() >= 3 {
            long_terms.push(w);
        } else {
            short_terms.push(w);
        }
        if long_terms.len() + short_terms.len() >= 16 {
            break;
        }
    }
    (long_terms, short_terms)
}

fn make_snippet(body: &str, terms: &[String], width: usize) -> String {
    let flat: String = body.split_whitespace().collect::<Vec<_>>().join(" ");
    let chars: Vec<char> = flat.chars().collect();
    if chars.len() <= width {
        return flat;
    }
    // Lowercasing can change a character's byte length (and even its char count), so map each
    // lowercased byte offset back to the char index in `flat` instead of slicing `flat` with it.
    let mut low = String::with_capacity(flat.len());
    let mut starts: Vec<(usize, usize)> = Vec::with_capacity(chars.len());
    for (ci, ch) in chars.iter().enumerate() {
        starts.push((low.len(), ci));
        low.extend(ch.to_lowercase());
    }
    let hit_byte = terms.iter().filter_map(|t| low.find(t.as_str())).min().unwrap_or(0);
    let hit_char = match starts.binary_search_by(|(b, _)| b.cmp(&hit_byte)) {
        Ok(i) => starts[i].1,
        Err(i) => starts[i.saturating_sub(1)].1,
    };
    let start = hit_char.saturating_sub(width / 3);
    let end = (start + width).min(chars.len());
    let start = end.saturating_sub(width);
    let slice: String = chars[start..end].iter().collect();
    format!(
        "{}{}{}",
        if start > 0 { "…" } else { "" },
        slice.trim(),
        if end < chars.len() { "…" } else { "" }
    )
}

fn parse_iso_ms(s: Option<&str>) -> f64 {
    let Some(raw) = s else {
        return 0.0;
    };
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(raw) {
        return dt.timestamp_millis() as f64;
    }
    raw.parse::<f64>().unwrap_or(0.0)
}

/// Merge a newly queued PUT body into the one it replaces.
/// `/api/settings` bodies are partial patches, so their keys are merged (newer wins, null kept: it
/// means "delete"). `/api/chats/<id>` bodies are whole documents, but the queued body's `rev` must
/// stay the revision the server last saw: the gateway acknowledges offline saves with rev+1, so the
/// page's later saves carry revisions the server never issued and would replay as a conflict.
fn coalesce_put_body(path: &str, old: &str, new: &str) -> String {
    let (Ok(old_v), Ok(mut new_v)) = (
        serde_json::from_str::<Value>(old),
        serde_json::from_str::<Value>(new),
    ) else {
        return new.to_string();
    };
    if path == "/api/settings" {
        if let (Some(o), Some(n)) = (old_v.as_object(), new_v.as_object()) {
            let mut merged = o.clone();
            for (k, v) in n {
                merged.insert(k.clone(), v.clone());
            }
            return Value::Object(merged).to_string();
        }
    } else if path.starts_with("/api/chats/") {
        if let (Some(rev), Some(n)) = (old_v.get("rev").cloned(), new_v.as_object_mut()) {
            n.insert("rev".into(), rev);
            return new_v.to_string();
        }
    }
    new.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn make_snippet_survives_length_changing_lowercase() {
        let body = format!("\u{130}{} \u{65e5}\u{672c}\u{8a9e}xyz tail", "a".repeat(120));
        let out = make_snippet(&body, &["\u{65e5}\u{672c}\u{8a9e}".to_string()], 110);
        assert!(out.contains("\u{65e5}\u{672c}\u{8a9e}"), "{out}");
    }

    #[test]
    fn poisoned_lock_recovers() {
        let dir = tempfile::tempdir().unwrap();
        let db = MirrorDb::open(dir.path(), 16).unwrap();
        let c = db.conn.clone();
        let _ = std::thread::spawn(move || {
            let _g = c.lock().unwrap();
            panic!("poison");
        })
        .join();
        assert!(db.lock_conn().is_ok());
    }

    #[test]
    fn prune_code_sessions_and_gallery_drop_server_deleted_rows() {
        let dir = tempdir().unwrap();
        let db = MirrorDb::open(dir.path(), 16).unwrap();
        db.upsert_code_session_meta(&json!({"id": "a", "project": "p", "title": "A", "updatedAt": "1"}));
        db.upsert_code_session_meta(&json!({"id": "b", "project": "p", "title": "B", "updatedAt": "2"}));
        let keep: HashSet<String> = ["a".to_string()].into_iter().collect();
        db.prune_code_sessions(&keep);
        let ids = db.code_session_ids();
        assert_eq!(ids, vec!["a".to_string()]);

        let items: Vec<Value> = (1..=5).map(|i| json!({"id": format!("g{i}"), "created": i as f64 * 10.0})).collect();
        db.upsert_gallery_items(&items);
        // Window cut at created=30: g1,g2 are older than it and survive; g3 is missing and goes.
        let keep: HashSet<String> = ["g4", "g5"].iter().map(|s| s.to_string()).collect();
        db.prune_gallery(&keep, Some(30.0));
        assert!(db.get_gallery_item("g3").is_none());
        assert!(db.get_gallery_item("g1").is_some() && db.get_gallery_item("g4").is_some());
        // Complete page: everything not returned goes.
        db.prune_gallery(&keep, None);
        assert!(db.get_gallery_item("g1").is_none() && db.get_gallery_item("g5").is_some());
    }

    #[test]
    fn outbox_coalescing_keeps_base_rev_and_merges_settings() {
        let dir = tempdir().unwrap();
        let db = MirrorDb::open(dir.path(), 16).unwrap();
        db.enqueue_outbox("PUT", "/api/chats/a", Some(r#"{"chat":{"title":"one"},"rev":5}"#));
        db.enqueue_outbox("PUT", "/api/chats/a", Some(r#"{"chat":{"title":"two"},"rev":6}"#));
        let items = db.list_outbox();
        assert_eq!(items.len(), 1);
        let v: Value = serde_json::from_str(items[0].body_json.as_deref().unwrap()).unwrap();
        assert_eq!(v["rev"], 5);
        assert_eq!(v["chat"]["title"], "two");

        db.enqueue_outbox("PUT", "/api/settings", Some(r#"{"theme":"dark"}"#));
        db.enqueue_outbox("PUT", "/api/settings", Some(r#"{"defaults":{"x":1},"k":null}"#));
        db.enqueue_outbox("PUT", "/api/settings", Some(r#"{"theme":"light"}"#));
        let items: Vec<_> = db.list_outbox().into_iter().filter(|i| i.path == "/api/settings").collect();
        assert_eq!(items.len(), 1);
        let v: Value = serde_json::from_str(items[0].body_json.as_deref().unwrap()).unwrap();
        assert_eq!(v["theme"], "light");
        assert_eq!(v["defaults"]["x"], 1);
        assert!(v["k"].is_null() && v.as_object().unwrap().contains_key("k"));
    }

    #[test]
    fn chats_branches_and_cjk_fts_search() {
        let dir = tempdir().unwrap();
        let db = MirrorDb::open(dir.path(), 16).unwrap();

        let chat = json!({
            "id": "chat_abc1",
            "title": "Architecture notes",
            "profile": "normal",
            "created": 1700000000000.0,
            "updated": 1700000005000.0,
            "pinned": true,
            "rev": 3,
            "messages": [
                {
                    "id": "m1",
                    "role": "user",
                    "text": "How does Tauri offline mirroring work?",
                    "alts": [
                        {
                            "n": 1,
                            "text": "Earlier branch mentioning量子力学",
                            "tail": [
                                {"id": "m2_old", "role": "assistant", "content": "Hidden branch answer about sqlite trigram"}
                            ]
                        }
                    ]
                },
                {
                    "id": "m2",
                    "role": "assistant",
                    "content": "It mirrors chats and Code sessions into mirror.db locally."
                }
            ]
        });
        db.upsert_chat(&chat).unwrap();

        let listed = db.list_chats();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0]["rev"], 3);

        // Body search
        let hits = db.search_all("mirror.db", 10);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].id, "chat_abc1");
        assert!(hits[0].snippet.contains("mirror.db"));

        // Hidden branch + CJK search
        let cjk_hits = db.search_all("量子力学", 10);
        assert_eq!(cjk_hits.len(), 1);
        assert_eq!(cjk_hits[0].id, "chat_abc1");

        let branch_hits = db.search_all("trigram", 10);
        assert_eq!(branch_hits.len(), 1);
        assert_eq!(branch_hits[0].id, "chat_abc1");
    }

    #[test]
    fn code_session_replay_and_search() {
        let dir = tempdir().unwrap();
        let db = MirrorDb::open(dir.path(), 16).unwrap();

        db.upsert_code_session_meta(&json!({
            "id": "sess_12345678",
            "project": "/Users/me/myapp",
            "agent": "qwen",
            "title": "Fix offline sync",
            "updatedAt": "2026-12-06T12:00:00Z"
        }));
        let state = json!({"id": "sess_12345678", "epoch": "ep1", "project": "/Users/me/myapp", "alive": true, "busy": true});
        let frames = vec![
            json!({"n": 1, "type": "user_chunk", "text": "Refactor cargo workspace"}),
            json!({"n": 2, "type": "tool", "id": "t1", "command": "cargo test --offline", "path": "src/db.rs"}),
            json!({"n": 3, "type": "message_chunk", "text": "All tests pass now."}),
        ];
        db.save_code_history("sess_12345678", &state, &frames, true).unwrap();

        let (replayed_state, replayed_frames) = db.get_code_replay("sess_12345678").unwrap();
        assert_eq!(replayed_state["alive"], false);
        assert_eq!(replayed_state["offline"], true);
        assert_eq!(replayed_frames.len(), 3);

        let hits = db.search_all("cargo test", 10);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].kind, "code");
        assert_eq!(hits[0].hash, "#code=sess_12345678");
    }

    #[test]
    fn blob_cache_lru_eviction() {
        let dir = tempdir().unwrap();
        let db = MirrorDb::open(dir.path(), 1).unwrap();
        db.set_max_blob_mb(1); // 1 MiB cap
        let chunk = vec![42u8; 600 * 1024]; // 600 KiB
        db.put_blob("k1", "image/png", &chunk);
        std::thread::sleep(std::time::Duration::from_millis(5));
        db.put_blob("k2", "image/png", &chunk);
        // k1 should be evicted to stay <= 1 MiB
        assert!(!db.has_blob("k1"));
        assert!(db.has_blob("k2"));
        let (mime, data) = db.get_blob("k2").unwrap();
        assert_eq!(mime, "image/png");
        assert_eq!(data.len(), chunk.len());
    }
}
